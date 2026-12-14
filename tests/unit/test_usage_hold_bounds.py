"""A usage hold reserves credit: its estimate and its amount are never negative.

The hold is sized from the request's max_tokens. The request schema, the
token estimator and the billing service each keep the value non-negative.
"""

import os
import sys
import uuid
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/test_db",
)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from src.api.v1.chat.chat_models import ChatCompletionRequest  # noqa: E402
from src.schemas.billing import UsageHoldRequest  # noqa: E402
from src.services import billing_service as billing_module  # noqa: E402
from src.services.billing_service import BillingService  # noqa: E402
from src.services.pricing.types import ModelPricing  # noqa: E402
from src.services.token_estimation_service import DEFAULT_MAX_TOKENS, TokenEstimationService  # noqa: E402

USER_ID = 7
MESSAGES = [{"role": "user", "content": "hello"}]


# ---------------------------------------------------------------------------
# Request schema
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("max_tokens", [-1, -100, -10_000_000])
def test_chat_request_refuses_a_negative_max_tokens(max_tokens):
    with pytest.raises(ValidationError):
        ChatCompletionRequest(messages=MESSAGES, max_tokens=max_tokens)


@pytest.mark.parametrize("max_tokens", [None, 0, 1, 4096])
def test_chat_request_accepts_a_max_tokens_that_is_not_negative(max_tokens):
    request = ChatCompletionRequest(messages=MESSAGES, max_tokens=max_tokens)

    assert request.max_tokens == max_tokens


# ---------------------------------------------------------------------------
# Token estimate
# ---------------------------------------------------------------------------


def test_estimate_uses_a_positive_max_tokens():
    estimate = TokenEstimationService().estimate({"messages": MESSAGES, "max_tokens": 300}, model_type="LLM")

    assert estimate.output_tokens == 300


@pytest.mark.parametrize("max_tokens", [None, 0, -1, -10_000_000, True, "500", 12.5, [5]])
def test_estimate_falls_back_to_the_default_output_estimate(max_tokens):
    estimate = TokenEstimationService().estimate({"messages": MESSAGES, "max_tokens": max_tokens}, model_type="LLM")

    assert estimate.output_tokens == DEFAULT_MAX_TOKENS["LLM"]
    assert estimate.input_tokens >= 1


# ---------------------------------------------------------------------------
# Hold request and hold amount
# ---------------------------------------------------------------------------


def _hold_request(**overrides):
    fields = dict(
        ledger_entry_id=uuid.uuid4(), request_id="req-1",
        estimated_input_tokens=100, estimated_output_tokens=500,
        model_name="glm-5.3", model_id="0xmodel", endpoint="/v1/chat/completions",
    )
    fields.update(overrides)
    return UsageHoldRequest(**fields)


@pytest.mark.parametrize("field", ["estimated_input_tokens", "estimated_output_tokens"])
def test_hold_request_refuses_a_negative_token_estimate(field):
    with pytest.raises(ValidationError):
        _hold_request(**{field: -1})


class FakeBalance:
    def __init__(self, paid):
        self.paid_posted_balance = paid
        self.paid_pending_holds = Decimal("0")
        self.staking_daily_amount = Decimal("0")
        self.staking_available = Decimal("0")
        self.staking_refresh_date = None
        self.is_staker = False
        self.allow_overage = True

    @property
    def paid_available(self):
        return self.paid_posted_balance + self.paid_pending_holds

    @property
    def total_available(self):
        return self.paid_available + self.staking_available


class FakeCredits:
    """In-memory stand-in for src.crud.credits (one user)."""

    def __init__(self, balance):
        self.balance = balance
        self.entries = {}

    async def get_ledger_entry_by_id(self, db, entry_id, for_update=False):
        return self.entries.get(entry_id)

    async def get_or_create_balance(self, db, user_id, for_update=False, **_):
        return self.balance

    async def create_ledger_entry(self, db, user_id, entry_type, status, entry_id=None,
                                  amount_paid=Decimal("0"), amount_staking=Decimal("0"),
                                  auto_commit=True, **fields):
        entry = SimpleNamespace(
            id=entry_id or uuid.uuid4(), user_id=user_id, entry_type=entry_type, status=status,
            amount_paid=amount_paid, amount_staking=amount_staking, created_at=datetime.utcnow(), **fields,
        )
        self.entries[entry.id] = entry
        return entry

    async def update_balance(self, db, user_id, paid_posted_delta=Decimal("0"),
                             paid_holds_delta=Decimal("0"), staking_delta=Decimal("0"), **_):
        self.balance.paid_posted_balance += paid_posted_delta
        self.balance.paid_pending_holds += paid_holds_delta
        self.balance.staking_available += staking_delta


def _pricing(estimated_total_cost):
    pricing = MagicMock()
    pricing.estimate_usage = AsyncMock(return_value=SimpleNamespace(
        estimated_total_cost=estimated_total_cost,
        input_price_per_million=Decimal("1"), output_price_per_million=Decimal("2"),
    ))
    return pricing


@pytest.fixture
def db():
    return MagicMock(commit=AsyncMock(), refresh=AsyncMock(), rollback=AsyncMock())


async def test_a_hold_with_a_negative_amount_is_refused_and_changes_nothing(db):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing(Decimal("-380")))

    with patch.object(billing_module, "credits_crud", credits):
        held = await service.create_usage_hold(db, USER_ID, _hold_request())

    assert not held.success
    assert held.error == "invalid_hold_amount"
    assert credits.entries == {}
    assert credits.balance.paid_pending_holds == Decimal("0")
    assert credits.balance.total_available == Decimal("1")


async def test_a_hold_reserves_its_amount_from_the_balance(db):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing(Decimal("0.25")))

    with patch.object(billing_module, "credits_crud", credits):
        held = await service.create_usage_hold(db, USER_ID, _hold_request())

    assert held.success
    assert credits.balance.paid_pending_holds == Decimal("-0.25")
    assert credits.balance.total_available == Decimal("0.75")


async def test_a_hold_larger_than_the_balance_is_insufficient(db):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing(Decimal("1.5")))

    with patch.object(billing_module, "credits_crud", credits):
        held = await service.create_usage_hold(db, USER_ID, _hold_request())

    assert not held.success
    assert held.error == "insufficient_balance"
    assert credits.balance.total_available == Decimal("1")


# ---------------------------------------------------------------------------
# From the request body to the hold: the estimate that prices it
# ---------------------------------------------------------------------------


def test_a_priced_estimate_is_never_negative():
    """The hold cost of any max_tokens the estimator can be given is at least the input cost."""
    pricing = ModelPricing(
        model_name="glm-5.3", model_id="0xmodel",
        input_price_per_million=Decimal("5"), output_price_per_million=Decimal("38"),
    )
    for max_tokens in (-10_000_000, -1, 0, 1, 2048):
        estimate = TokenEstimationService().estimate({"messages": MESSAGES, "max_tokens": max_tokens})
        cost = pricing.calculate_input_cost(estimate.input_tokens) + pricing.calculate_output_cost(estimate.output_tokens)
        assert cost > 0
