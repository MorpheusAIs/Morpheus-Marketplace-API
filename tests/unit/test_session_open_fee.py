"""Session start fee: a small charge when a request makes the gateway open a session.

The fee is added to the request's usage hold just before a request-path open
(never on reuse of an idle session). It is charged as part of the same ledger
row when the request's usage is billed (token cost + fee), and given back when
the hold is voided. An account whose recent usage reaches the waiver threshold
pays nothing.

The ledger and balance are an in-memory fake of src.crud.credits, so the hold,
charge and void arithmetic runs through the real BillingService.
"""

import os
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/test_db",
)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.api.v1.chat import index as chat_index  # noqa: E402
from src.api.v1.chat.chat_exceptions import InsufficientBalanceError, SessionCreationError  # noqa: E402
from src.db.models import LedgerEntryType, LedgerStatus  # noqa: E402
from src.schemas.billing import (  # noqa: E402
    SessionOpenFeeResponse,
    UsageFinalizeRequest,
    UsageHoldRequest,
    UsageVoidRequest,
)
from src.services import billing_service as billing_module  # noqa: E402
from src.services.billing_service import SESSION_OPEN_UNIT_TYPE, BillingService  # noqa: E402
from src.services.session_routing_service import SessionPoolBusyError, SessionRoutingService  # noqa: E402

USER_ID = 7
FEE = Decimal("0.01")
HOLD_ESTIMATE = Decimal("0.002")  # what the usage hold reserves
USAGE_COST = Decimal("0.0015")  # what the finished request costs

LEDGER_FIELDS = (
    "related_entry_id", "request_id", "api_key_id", "model_name", "model_id", "endpoint",
    "tokens_input", "tokens_output", "tokens_total", "input_price_per_million",
    "output_price_per_million", "unit_type", "units", "unit_price", "usage_metadata",
    "failure_code", "failure_reason", "description",
)


class FakeBalance:
    def __init__(self, paid=Decimal("0"), staking_daily=Decimal("0"), staking=Decimal("0"),
                 is_staker=False, allow_overage=True):
        self.paid_posted_balance = paid
        self.paid_pending_holds = Decimal("0")
        self.staking_daily_amount = staking_daily
        self.staking_available = staking
        self.staking_refresh_date = None
        self.is_staker = is_staker
        self.allow_overage = allow_overage

    @property
    def paid_available(self):
        return self.paid_posted_balance + self.paid_pending_holds

    @property
    def total_available(self):
        return self.paid_available + self.staking_available


class FakeEntry(SimpleNamespace):
    @property
    def amount_total(self):
        return self.amount_paid + self.amount_staking


class FakeCredits:
    """In-memory stand-in for src.crud.credits (one user)."""

    def __init__(self, balance: FakeBalance, recent_spend=Decimal("0")):
        self.balance = balance
        self.recent_spend = recent_spend
        self.entries = {}
        self.spend_queries = []

    async def get_ledger_entry_by_id(self, db, entry_id, for_update=False):
        return self.entries.get(entry_id)

    async def get_or_create_balance(self, db, user_id, for_update=False, **_):
        return self.balance

    async def get_staking_reset_at(self, db, user_id, refresh_date):
        return None

    async def get_usage_spend_since(self, db, user_id, since, fee_unit_type=None):
        self.spend_queries.append((since, fee_unit_type))
        return self.recent_spend

    async def create_ledger_entry(self, db, user_id, entry_type, status, entry_id=None,
                                  amount_paid=Decimal("0"), amount_staking=Decimal("0"),
                                  auto_commit=True, **fields):
        entry = FakeEntry(
            id=entry_id or uuid.uuid4(), user_id=user_id, entry_type=entry_type, status=status,
            amount_paid=amount_paid, amount_staking=amount_staking, created_at=datetime.utcnow(),
            **{name: fields.get(name) for name in LEDGER_FIELDS},
        )
        assert entry.id not in self.entries, "duplicate ledger entry id"
        self.entries[entry.id] = entry
        return entry

    async def update_ledger_entry(self, db, entry, auto_commit=True, **changes):
        for name, value in changes.items():
            if value is not None:
                setattr(entry, name, value)
        return entry

    async def update_balance(self, db, user_id, paid_posted_delta=Decimal("0"),
                             paid_holds_delta=Decimal("0"), staking_delta=Decimal("0"), **_):
        self.balance.paid_posted_balance += paid_posted_delta
        self.balance.paid_pending_holds += paid_holds_delta
        self.balance.staking_available += staking_delta

    # helpers for assertions
    def with_fee(self):
        return [e for e in self.entries.values() if e.unit_type == SESSION_OPEN_UNIT_TYPE]


def _pricing():
    pricing = MagicMock()
    pricing.estimate_usage = AsyncMock(return_value=SimpleNamespace(
        estimated_total_cost=HOLD_ESTIMATE,
        input_price_per_million=Decimal("1"), output_price_per_million=Decimal("2"),
    ))
    pricing.calculate_cost = AsyncMock(return_value=SimpleNamespace(
        total_cost=USAGE_COST,
        input_price_per_million=Decimal("1"), output_price_per_million=Decimal("2"),
    ))
    return pricing


@pytest.fixture
def db():
    return MagicMock(commit=AsyncMock(), refresh=AsyncMock(), rollback=AsyncMock())


@pytest.fixture
def fee_settings():
    with patch.object(billing_module, "settings") as mock_settings:
        mock_settings.SESSION_OPEN_FEE_USD = FEE
        mock_settings.SESSION_OPEN_FEE_WAIVER_SPEND_USD = Decimal("5")
        mock_settings.SESSION_OPEN_FEE_WAIVER_WINDOW_DAYS = 30
        yield mock_settings


def _use(credits: FakeCredits):
    return patch.object(billing_module, "credits_crud", credits)


async def _usage_hold(service, db) -> uuid.UUID:
    """Place the request's usage hold, as the chat endpoint does before routing."""
    entry_id = uuid.uuid4()
    held = await service.create_usage_hold(db, USER_ID, UsageHoldRequest(
        ledger_entry_id=entry_id, request_id="req-1",
        estimated_input_tokens=100, estimated_output_tokens=500,
        api_key_id=3, model_name="glm-5.3", model_id="0xmodel", endpoint="/v1/chat/completions",
    ))
    assert held.success
    return entry_id


async def _finalize(service, db, entry_id):
    return await service.finalize_usage(db, USER_ID, UsageFinalizeRequest(
        ledger_entry_id=entry_id, tokens_input=100, tokens_output=200, tokens_total=300,
        model_name="glm-5.3", model_id="0xmodel", endpoint="/v1/chat/completions",
    ))


# ---------------------------------------------------------------------------
# Adding the fee to the usage hold
# ---------------------------------------------------------------------------


async def test_fee_is_added_to_the_request_usage_hold(db, fee_settings):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        fee = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    assert fee.success and fee.charged and not fee.waived
    assert fee.ledger_entry_id == usage_id
    # One row for the request: the hold grew by the fee and records it
    (entry,) = credits.entries.values()
    assert entry.entry_type == LedgerEntryType.usage_hold
    assert entry.status == LedgerStatus.pending
    assert entry.amount_paid == -(HOLD_ESTIMATE + FEE) and entry.amount_staking == 0
    assert (entry.unit_type, entry.units, entry.unit_price) == (SESSION_OPEN_UNIT_TYPE, 1, FEE)
    assert entry.related_entry_id is None
    assert credits.balance.paid_available == Decimal("1") - HOLD_ESTIMATE - FEE
    assert credits.balance.paid_posted_balance == Decimal("1")


async def test_fee_disabled_changes_nothing_and_runs_no_query(db, fee_settings):
    fee_settings.SESSION_OPEN_FEE_USD = Decimal("0")
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        fee = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    assert fee.success and not fee.charged and not fee.waived
    assert credits.with_fee() == []
    assert credits.entries[usage_id].amount_paid == -HOLD_ESTIMATE
    assert credits.spend_queries == []


@pytest.mark.parametrize(
    "recent_spend, waived",
    [
        (Decimal("5"), True),        # at the threshold
        (Decimal("163.20"), True),   # a heavy regular
        (Decimal("4.99"), False),    # just under
        (Decimal("1"), False),       # the whole signup bonus spent
        (Decimal("0"), False),
    ],
)
async def test_waiver_follows_recent_usage(db, fee_settings, recent_spend, waived):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")), recent_spend=recent_spend)
    service = BillingService(pricing_service=_pricing())
    before = datetime.utcnow()
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        fee = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    assert fee.success
    assert fee.waived is waived
    assert fee.charged is (not waived)
    assert len(credits.with_fee()) == (0 if waived else 1)
    assert credits.entries[usage_id].amount_paid == -HOLD_ESTIMATE - (Decimal("0") if waived else FEE)
    # Usage over the trailing 30 days, with recorded fees left out of the total
    (since, fee_unit_type), = credits.spend_queries
    assert before - timedelta(days=30) <= since <= datetime.utcnow() - timedelta(days=30)
    assert fee_unit_type == SESSION_OPEN_UNIT_TYPE


async def test_waiver_threshold_zero_waives_nobody(db, fee_settings):
    fee_settings.SESSION_OPEN_FEE_WAIVER_SPEND_USD = Decimal("0")
    credits = FakeCredits(FakeBalance(paid=Decimal("1")), recent_spend=Decimal("500"))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        fee = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    assert fee.charged and not fee.waived
    assert credits.spend_queries == []


async def test_fee_refused_when_balance_cannot_cover_it(db, fee_settings):
    # Enough for the usage hold, not for the hold plus the fee
    credits = FakeCredits(FakeBalance(paid=Decimal("0.008")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        fee = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    assert not fee.success and fee.error == "insufficient_balance"
    assert not fee.charged
    assert Decimal(str(fee.available_balance)) == Decimal("0.006")
    # The hold is untouched, so voiding it gives back exactly what it took
    entry = credits.entries[usage_id]
    assert entry.amount_paid == -HOLD_ESTIMATE and entry.unit_type is None
    assert credits.balance.paid_available == Decimal("0.006")


async def test_reserving_twice_adds_one_fee(db, fee_settings):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        first = await service.reserve_session_open_fee(db, USER_ID, usage_id)
        second = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    assert first.charged and second.success and second.charged
    assert Decimal(str(second.fee)) == FEE
    assert credits.entries[usage_id].amount_paid == -(HOLD_ESTIMATE + FEE)
    assert credits.balance.paid_available == Decimal("1") - HOLD_ESTIMATE - FEE


async def test_no_fee_without_a_pending_usage_hold(db, fee_settings):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        missing = await service.reserve_session_open_fee(db, USER_ID, uuid.uuid4())
        # A hold that is already billed is not reopened for a fee
        usage_id = await _usage_hold(service, db)
        await _finalize(service, db, usage_id)
        late = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    assert missing.success and not missing.charged
    assert late.success and not late.charged
    assert credits.with_fee() == []
    assert credits.balance.paid_posted_balance == Decimal("1") - USAGE_COST


# ---------------------------------------------------------------------------
# Staking credit: the fee is USD and uses the same split as usage
# ---------------------------------------------------------------------------


async def test_staker_fee_comes_from_the_staking_allowance_first(db, fee_settings):
    credits = FakeCredits(FakeBalance(
        paid=Decimal("2"), staking_daily=Decimal("0.72"), staking=Decimal("0.72"), is_staker=True,
    ))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        await service.reserve_session_open_fee(db, USER_ID, usage_id)
        held = (credits.entries[usage_id].amount_staking, credits.entries[usage_id].amount_paid)
        await _finalize(service, db, usage_id)

    assert held == (-(HOLD_ESTIMATE + FEE), 0)
    entry = credits.entries[usage_id]
    assert (entry.amount_staking, entry.amount_paid) == (-(USAGE_COST + FEE), 0)
    assert credits.balance.staking_available == Decimal("0.72") - USAGE_COST - FEE
    assert credits.balance.paid_posted_balance == Decimal("2")


async def test_staker_with_overage_pays_the_rest_of_the_fee_from_paid_credit(db, fee_settings):
    credits = FakeCredits(FakeBalance(
        paid=Decimal("2"), staking_daily=Decimal("0.006"), staking=Decimal("0.006"), is_staker=True,
    ))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)  # takes 0.002 of the allowance
        await service.reserve_session_open_fee(db, USER_ID, usage_id)
        held = (credits.entries[usage_id].amount_staking, credits.entries[usage_id].amount_paid)
        await _finalize(service, db, usage_id)

    # Hold: 0.002 + 0.004 of the fee from staking, the other 0.006 of the fee from paid
    assert held == (Decimal("-0.006"), Decimal("-0.006"))
    # Charge of 0.0115: the 0.006 allowance first, the rest from paid credit
    entry = credits.entries[usage_id]
    assert (entry.amount_staking, entry.amount_paid) == (Decimal("-0.006"), Decimal("-0.0055"))
    assert credits.balance.staking_available == 0
    assert credits.balance.paid_posted_balance == Decimal("2") - Decimal("0.0055")
    assert credits.balance.paid_pending_holds == 0


async def test_staker_without_overage_is_refused_when_the_allowance_is_short(db, fee_settings):
    credits = FakeCredits(FakeBalance(
        paid=Decimal("2"), staking_daily=Decimal("0.006"), staking=Decimal("0.006"),
        is_staker=True, allow_overage=False,
    ))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        fee = await service.reserve_session_open_fee(db, USER_ID, usage_id)

    # Paid credit is not touched when overage is off
    assert not fee.success and fee.error == "insufficient_balance"
    assert credits.with_fee() == []
    assert credits.balance.paid_available == Decimal("2")


# ---------------------------------------------------------------------------
# Charged on success as one line, given back on failure
# ---------------------------------------------------------------------------


async def test_billed_request_is_one_line_of_token_cost_plus_fee(db, fee_settings):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        await service.reserve_session_open_fee(db, USER_ID, usage_id)
        finalized = await _finalize(service, db, usage_id)

    assert finalized.success
    assert Decimal(str(finalized.amount_total)) == -(USAGE_COST + FEE)
    (entry,) = credits.entries.values()
    assert entry.entry_type == LedgerEntryType.usage_charge
    assert entry.status == LedgerStatus.posted
    assert entry.amount_paid == -(USAGE_COST + FEE)  # e.g. 0.0015 + 0.01 = 0.0115
    # The fee stays readable on the row, beside the token counts and prices
    assert (entry.unit_type, entry.units, entry.unit_price) == (SESSION_OPEN_UNIT_TYPE, 1, FEE)
    assert (entry.tokens_input, entry.tokens_output) == (100, 200)
    assert credits.balance.paid_posted_balance == Decimal("1") - USAGE_COST - FEE
    assert credits.balance.paid_pending_holds == 0


async def test_fee_is_given_back_when_the_request_fails(db, fee_settings):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        await service.reserve_session_open_fee(db, USER_ID, usage_id)
        voided = await service.void_usage(db, USER_ID, UsageVoidRequest(
            ledger_entry_id=usage_id, failure_code="502", failure_reason="Request failed",
        ))

    assert voided.voided
    (entry,) = credits.entries.values()
    assert entry.status == LedgerStatus.voided
    assert entry.entry_type == LedgerEntryType.usage_hold
    assert entry.amount_paid == 0
    assert entry.failure_code == "502"
    assert credits.balance.paid_posted_balance == Decimal("1")
    assert credits.balance.paid_pending_holds == 0


async def test_staker_gets_the_fee_back_to_the_allowance_when_the_request_fails(db, fee_settings):
    credits = FakeCredits(FakeBalance(
        paid=Decimal("0"), staking_daily=Decimal("0.72"), staking=Decimal("0.72"), is_staker=True,
    ))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        await service.reserve_session_open_fee(db, USER_ID, usage_id)
        await service.void_usage(db, USER_ID, UsageVoidRequest(ledger_entry_id=usage_id))

    assert credits.balance.staking_available == Decimal("0.72")


async def test_finalizing_twice_charges_the_fee_once(db, fee_settings):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        await service.reserve_session_open_fee(db, USER_ID, usage_id)
        await _finalize(service, db, usage_id)
        again = await _finalize(service, db, usage_id)

    assert Decimal(str(again.amount_total)) == -(USAGE_COST + FEE)
    assert credits.balance.paid_posted_balance == Decimal("1") - USAGE_COST - FEE
    assert credits.balance.paid_pending_holds == 0


async def test_request_that_reused_a_session_is_charged_tokens_only(db, fee_settings):
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        finalized = await _finalize(service, db, usage_id)

    (entry,) = credits.entries.values()
    assert Decimal(str(finalized.amount_total)) == -USAGE_COST
    assert entry.amount_paid == -USAGE_COST and entry.unit_type is None
    assert credits.balance.paid_posted_balance == Decimal("1") - USAGE_COST


async def test_a_unit_priced_row_of_another_kind_is_not_charged_a_fee(db, fee_settings):
    """Only unit_type "session_open" adds to the token cost at finalize."""
    credits = FakeCredits(FakeBalance(paid=Decimal("1")))
    service = BillingService(pricing_service=_pricing())
    with _use(credits):
        usage_id = await _usage_hold(service, db)
        entry = credits.entries[usage_id]
        entry.unit_type, entry.units, entry.unit_price = "video_second", Decimal("5"), Decimal("0.10")
        await _finalize(service, db, usage_id)

    assert credits.entries[usage_id].amount_paid == -USAGE_COST


# ---------------------------------------------------------------------------
# Waiver spend query
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "charged, fees, spend",
    [
        (Decimal("-5.51"), Decimal("0.02"), Decimal("5.49")),  # two fees taken out
        (Decimal("-5.00"), None, Decimal("5.00")),             # no row carries a fee
        (None, None, Decimal("0")),                            # no usage at all
    ],
)
async def test_spend_query_leaves_recorded_fees_out(charged, fees, spend):
    from sqlalchemy.dialects import postgresql
    from src.crud import credits as credits_crud

    result = MagicMock()
    result.one.return_value = SimpleNamespace(charged=charged, fees=fees)
    db = MagicMock(execute=AsyncMock(return_value=result))
    since = datetime(2026, 11, 11)

    total = await credits_crud.get_usage_spend_since(db, USER_ID, since, fee_unit_type=SESSION_OPEN_UNIT_TYPE)

    assert total == spend
    sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "FILTER (WHERE credits_ledger.unit_type =" in sql
    assert "credits_ledger.created_at >=" in sql
    assert "credits_ledger.status =" in sql and "credits_ledger.entry_type =" in sql


# ---------------------------------------------------------------------------
# route_request: the hook runs only when this request opens a session
# ---------------------------------------------------------------------------


@pytest.fixture
def routing():
    service = SessionRoutingService()
    service._ensure_allowlist_allows_open = AsyncMock()
    service._ensure_max_bid_pps_allows_open = AsyncMock()
    service._ensure_soft_cap_allows_open = AsyncMock()
    service._ensure_mor_low_water_allows_open = AsyncMock()
    service._ensure_premium_budget_allows_open = AsyncMock()
    service._open_session_for_model = AsyncMock(return_value="0xnew")

    @asynccontextmanager
    async def _fake_get_db():
        yield AsyncMock()

    with patch("src.services.session_routing_service.get_db", _fake_get_db), patch(
        "src.services.session_routing_service.model_router.get_target_model",
        new_callable=AsyncMock,
        return_value="0xmodel",
    ):
        yield service


async def test_reusing_an_idle_session_does_not_run_the_hook(routing):
    routing._claim_idle_session = AsyncMock(return_value="0xidle")
    before_open = AsyncMock()

    session_id = await routing.route_request(user_id=1, requested_model="m", before_open=before_open)

    assert session_id == "0xidle"
    before_open.assert_not_awaited()
    routing._open_session_for_model.assert_not_awaited()


async def test_hook_runs_after_the_gates_and_before_the_open(routing):
    routing._claim_idle_session = AsyncMock(return_value=None)
    order = []
    routing._ensure_premium_budget_allows_open.side_effect = lambda *_: order.append("gates")
    routing._open_session_for_model.side_effect = lambda **_: order.append("open") or "0xnew"

    async def before_open():
        order.append("fee")

    session_id = await routing.route_request(user_id=1, requested_model="m", before_open=before_open)

    assert session_id == "0xnew"
    assert order == ["gates", "fee", "open"]


async def test_a_refused_open_does_not_run_the_hook(routing):
    routing._claim_idle_session = AsyncMock(return_value=None)
    routing._ensure_soft_cap_allows_open.side_effect = SessionPoolBusyError(
        "busy", model_id="0xmodel", soft_cap=15, open_count=15, retry_after=5,
    )
    before_open = AsyncMock()

    with pytest.raises(SessionPoolBusyError):
        await routing.route_request(user_id=1, requested_model="m", before_open=before_open)

    before_open.assert_not_awaited()
    routing._open_session_for_model.assert_not_awaited()


async def test_hook_failure_stops_the_open(routing):
    routing._claim_idle_session = AsyncMock(return_value=None)
    before_open = AsyncMock(side_effect=InsufficientBalanceError(message="no credit"))

    with pytest.raises(InsufficientBalanceError):
        await routing.route_request(user_id=1, requested_model="m", before_open=before_open)

    routing._open_session_for_model.assert_not_awaited()


async def test_open_without_a_hook_is_unchanged(routing):
    """Failover, session renewal and warm scale-up open without a fee."""
    routing._claim_idle_session = AsyncMock(return_value=None)

    assert await routing.route_request(user_id=1, requested_model="m") == "0xnew"


# ---------------------------------------------------------------------------
# Chat endpoint wiring
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _chat_db():
    yield MagicMock()


async def test_chat_holds_the_fee_through_the_route_hook():
    ledger_entry_id = uuid.uuid4()
    reserve = AsyncMock(return_value=SessionOpenFeeResponse(success=True, charged=True, fee=FEE))

    async def route_request(**kwargs):
        await kwargs["before_open"]()  # the request has to open a session
        return "0xnew"

    with patch.object(chat_index, "get_db", _chat_db), \
            patch.object(chat_index.billing_service, "reserve_session_open_fee", reserve), \
            patch.object(chat_index.session_routing_service, "route_request", route_request):
        session_id = await chat_index._resolve_session(
            db_api_key=MagicMock(id=3), user=MagicMock(id=USER_ID), requested_model="glm-5.3",
            chat_logger=MagicMock(), request_id="req-1", ledger_entry_id=ledger_entry_id,
        )

    assert session_id == "0xnew"
    reserve.assert_awaited_once()
    assert reserve.await_args.args[1:] == (USER_ID, ledger_entry_id)


async def test_chat_returns_402_when_the_fee_is_not_covered():
    reserve = AsyncMock(return_value=SessionOpenFeeResponse(
        success=False, error="insufficient_balance", fee=FEE, available_balance=Decimal("0.004"),
    ))
    opened = AsyncMock()

    async def route_request(**kwargs):
        await kwargs["before_open"]()
        await opened()
        return "0xnew"

    with patch.object(chat_index, "get_db", _chat_db), \
            patch.object(chat_index.billing_service, "reserve_session_open_fee", reserve), \
            patch.object(chat_index.session_routing_service, "route_request", route_request):
        with pytest.raises(InsufficientBalanceError) as exc_info:
            await chat_index._resolve_session(
                db_api_key=MagicMock(id=3), user=MagicMock(id=USER_ID), requested_model="glm-5.3",
                chat_logger=MagicMock(), request_id="req-1", ledger_entry_id=uuid.uuid4(),
            )

    err = exc_info.value
    assert err.status_code == 402 and err.error_type == "insufficient_balance"
    assert not isinstance(err, SessionCreationError)
    assert err.details == {"available": "0.004", "estimated_cost": "0.01"}
    opened.assert_not_awaited()
