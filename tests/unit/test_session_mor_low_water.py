"""Tests for warm-model MOR low-water mark (wallet MOR plus pool available stake)."""
import os
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.services.proxy_router_service import ProxyRouterServiceError
from src.services.session_routing_service import (
    POOL_FUNDING_CAPABILITY,
    SessionMorReservedError,
    SessionRoutingService,
)


@pytest.fixture
def mock_db():
    db = AsyncMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


@pytest.fixture
def service():
    return SessionRoutingService()


def _patch_get_db(db):
    @asynccontextmanager
    async def _fake_get_db():
        yield db
    return patch("src.services.session_routing_service.get_db", _fake_get_db)


def _json_response(payload):
    resp = MagicMock()
    resp.json.return_value = payload
    return resp


def test_parse_mor_balance_wei():
    assert SessionRoutingService._parse_mor_balance_wei("30000000000000000000000") == pytest.approx(30000.0)
    assert SessionRoutingService._parse_mor_balance_wei(10**18) == pytest.approx(1.0)
    assert SessionRoutingService._parse_mor_balance_wei(None) is None
    assert SessionRoutingService._parse_mor_balance_wei("not-a-number") is None


async def test_watermark_zero_skips_check(service):
    with patch(
        "src.services.session_routing_service.settings"
    ) as mock_settings:
        mock_settings.SESSION_MOR_LOW_WATER_MARK_MOR = 0
        mock_settings.SESSION_PREFERRED_MODELS = ""
        service._get_liquid_mor_balance = AsyncMock(
            side_effect=AssertionError("should not read balance when disabled")
        )
        await service._ensure_mor_low_water_allows_open("0xcold")


async def test_warm_model_allowed_below_watermark(service):
    with patch(
        "src.services.session_routing_service.settings"
    ) as mock_settings:
        mock_settings.SESSION_MOR_LOW_WATER_MARK_MOR = 30000
        mock_settings.SESSION_PREFERRED_MODELS = "0xwarm"
        service._get_liquid_mor_balance = AsyncMock(
            side_effect=AssertionError("warm models skip balance read")
        )
        await service._ensure_mor_low_water_allows_open("0xwarm")


# The floor applies to stakeable MOR: wallet MOR plus what the wallet's
# delegate-staking pool can draw now. The pool is read only when the wallet
# alone is at/below the floor.
@pytest.mark.parametrize(
    "balance, pool, refused",
    [
        pytest.param(35000.0, None, False, id="wallet above watermark, pool not read"),
        pytest.param(25000.0, 10000.0, False, id="pool lifts stakeable MOR above watermark"),
        pytest.param(25000.0, 5000.0, True, id="wallet plus pool at watermark"),
    ],
)
async def test_non_warm_low_water_counts_pool(service, balance, pool, refused):
    service._get_liquid_mor_balance = AsyncMock(return_value=balance)
    service._get_pool_available_mor = AsyncMock(
        return_value=pool,
        side_effect=None if pool is not None else AssertionError("pool read not needed"),
    )

    with patch(
        "src.services.session_routing_service.settings"
    ) as mock_settings:
        mock_settings.SESSION_MOR_LOW_WATER_MARK_MOR = 30000
        mock_settings.SESSION_PREFERRED_MODELS = "0xwarm"
        if not refused:
            await service._ensure_mor_low_water_allows_open("0xcold")
            return
        with pytest.raises(SessionMorReservedError) as exc_info:
            await service._ensure_mor_low_water_allows_open("0xcold")

    err = exc_info.value
    assert (err.model_id, err.balance_mor, err.pool_available_mor) == ("0xcold", balance, pool)


# The pool counts only on a router that spends it for an open on its own
# (session-funding-auto-v1). A failed read counts as 0: one that will not
# change soon (501, no Stage 1 cut) is held, a transient one is retried soon.
@pytest.mark.parametrize(
    "capabilities, pool_call, expected, pool_reads",
    [
        pytest.param([POOL_FUNDING_CAPABILITY], dict(return_value=_json_response({"availableStake": str(12_000 * 10**18)})), 12000.0, 1, id="router funds from the pool"),
        pytest.param(["delegate-staking-pool-v1"], dict(), 0.0, 0, id="router without automatic funding"),
        pytest.param([POOL_FUNDING_CAPABILITY], dict(side_effect=ProxyRouterServiceError("HTTP 501", status_code=501)), 0.0, 1, id="no Stage 1 cut is held"),
        pytest.param([POOL_FUNDING_CAPABILITY], dict(side_effect=ProxyRouterServiceError("HTTP 500", status_code=500)), 0.0, 2, id="transient failure is retried"),
    ],
)
async def test_get_pool_available_mor(service, capabilities, pool_call, expected, pool_reads):
    clock = [0.0]
    with patch(
        "src.services.session_routing_service.proxy_router_service.getProxyRouterConfig",
        new_callable=AsyncMock,
        return_value=_json_response({"GatewayCapabilities": capabilities}),
    ), patch(
        "src.services.session_routing_service.proxy_router_service.getBlockchainPool",
        new_callable=AsyncMock,
        **pool_call,
    ) as mock_pool, patch(
        "src.services.session_routing_service.settings"
    ) as mock_settings, patch(
        "src.services.session_routing_service.time", SimpleNamespace(monotonic=lambda: clock[0])
    ):
        mock_settings.SESSION_MOR_BALANCE_CACHE_SECONDS = 15
        first = await service._get_pool_available_mor()
        clock[0] = 3.0  # past the transient retry, inside every other hold
        second = await service._get_pool_available_mor()

    assert (first, second) == (pytest.approx(expected), pytest.approx(expected))
    assert mock_pool.await_count == pool_reads


async def test_balance_fetch_failure_fail_open(service):
    service._get_liquid_mor_balance = AsyncMock(return_value=None)

    with patch(
        "src.services.session_routing_service.settings"
    ) as mock_settings:
        mock_settings.SESSION_MOR_LOW_WATER_MARK_MOR = 30000
        mock_settings.SESSION_PREFERRED_MODELS = ""
        await service._ensure_mor_low_water_allows_open("0xcold")


async def test_get_liquid_mor_balance_parses_and_caches(service):
    with patch(
        "src.services.session_routing_service.proxy_router_service.getBlockchainBalance",
        new_callable=AsyncMock,
        return_value=_json_response({"mor": str(30_000 * 10**18), "eth": "0"}),
    ) as mock_bal, patch(
        "src.services.session_routing_service.settings"
    ) as mock_settings:
        mock_settings.SESSION_MOR_BALANCE_CACHE_SECONDS = 15
        first = await service._get_liquid_mor_balance()
        second = await service._get_liquid_mor_balance()

    assert first == pytest.approx(30000.0)
    assert second == pytest.approx(30000.0)
    mock_bal.assert_awaited_once()


async def test_route_request_idle_claim_skips_low_water(service, mock_db):
    """Idle claims must succeed even when below the watermark."""
    service._claim_idle_session = AsyncMock(return_value="0xidle")
    service._open_session_for_model = AsyncMock()
    service._ensure_mor_low_water_allows_open = AsyncMock(
        side_effect=AssertionError("should not low-water-check on idle claim")
    )
    service._ensure_soft_cap_allows_open = AsyncMock(
        side_effect=AssertionError("should not soft-cap-check on idle claim")
    )

    with _patch_get_db(mock_db), patch(
        "src.services.session_routing_service.model_router.get_target_model",
        new_callable=AsyncMock,
        return_value="0xcold",
    ):
        session_id = await service.route_request(user_id=1, requested_model="m")

    assert session_id == "0xidle"
    service._open_session_for_model.assert_not_awaited()


async def test_route_request_refuses_non_warm_open_at_watermark(service, mock_db):
    service._claim_idle_session = AsyncMock(return_value=None)
    service._ensure_soft_cap_allows_open = AsyncMock()
    service._ensure_mor_low_water_allows_open = AsyncMock(
        side_effect=SessionMorReservedError(
            "reserved",
            model_id="0xcold",
            balance_mor=20000.0,
            low_water_mark_mor=30000,
        )
    )
    service._open_session_for_model = AsyncMock()

    with _patch_get_db(mock_db), patch(
        "src.services.session_routing_service.model_router.get_target_model",
        new_callable=AsyncMock,
        return_value="0xcold",
    ):
        with pytest.raises(SessionMorReservedError):
            await service.route_request(user_id=1, requested_model="m")

    service._open_session_for_model.assert_not_awaited()
