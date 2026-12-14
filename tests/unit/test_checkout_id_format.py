"""A checkout ID is one path segment of the Checkouts API route.

The service and the two routes that take a payment link ID accept a
well-formed ID only.
"""

import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/test_db",
)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.api.v1.billing import admin as admin_api  # noqa: E402
from src.api.v1.billing import coinbase as coinbase_api  # noqa: E402
from src.dependencies import get_current_user  # noqa: E402
from src.services import coinbase_checkouts_service as checkouts_module  # noqa: E402
from src.services.coinbase_checkouts_service import (  # noqa: E402
    InvalidCheckoutIdError,
    coinbase_checkouts_service,
)

GOOD_IDS = ["6a54d6b6ec41fe24d35f3c43", "chk_123", "A-b_9"]

# Values that are not a checkout ID.
BAD_IDS = ["", "..", "a.b", "a b", "a?b", "a#b", "a%2fb", "a\\b", "a/b", "x" * 65, None]


def _user() -> MagicMock:
    user = MagicMock()
    user.id = 1
    user.cognito_user_id = "owner-sub-123"
    return user


def _http_client(payload):
    response = MagicMock()
    response.json.return_value = payload
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    client.post = AsyncMock(return_value=response)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    return client, context


@pytest.mark.parametrize("checkout_id", GOOD_IDS)
async def test_service_requests_a_well_formed_id(checkout_id):
    client, context = _http_client({"id": checkout_id})
    with patch.object(checkouts_module, "get_auth_headers", return_value={}), patch.object(
        checkouts_module.httpx, "AsyncClient", return_value=context
    ):
        assert await coinbase_checkouts_service.get_checkout(checkout_id) == {"id": checkout_id}
        await coinbase_checkouts_service.deactivate_checkout(checkout_id)

    assert client.get.await_args.args[0].endswith(f"/checkouts/{checkout_id}")
    assert client.post.await_args.args[0].endswith(f"/checkouts/{checkout_id}/deactivate")


@pytest.mark.parametrize("checkout_id", BAD_IDS)
async def test_service_refuses_an_id_that_is_not_well_formed(checkout_id):
    client, context = _http_client({})
    with patch.object(checkouts_module, "get_auth_headers", return_value={}), patch.object(
        checkouts_module.httpx, "AsyncClient", return_value=context
    ):
        with pytest.raises(InvalidCheckoutIdError):
            await coinbase_checkouts_service.get_checkout(checkout_id)
        with pytest.raises(InvalidCheckoutIdError):
            await coinbase_checkouts_service.deactivate_checkout(checkout_id)

    client.get.assert_not_awaited()
    client.post.assert_not_awaited()


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(coinbase_api.router)
    app.include_router(admin_api.admin_router)
    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[admin_api.verify_billing_admin_secret] = lambda: True
    return TestClient(app)


def test_routes_pass_a_well_formed_id_to_the_service(api):
    link = {"id": "chk_123", "status": "ACTIVE", "metadata": {"user_id": "owner-sub-123"}}
    with patch.object(
        coinbase_checkouts_service, "get_checkout", AsyncMock(return_value=link)
    ) as get_checkout, patch.object(
        coinbase_checkouts_service, "deactivate_checkout", AsyncMock(return_value=link)
    ) as deactivate_checkout:
        read = api.get("/coinbase/payment-links/chk_123")
        deactivated = api.post("/payment-links/chk_123/deactivate")

    assert read.status_code == 200
    assert deactivated.status_code == 200
    get_checkout.assert_awaited_once_with("chk_123")
    deactivate_checkout.assert_awaited_once_with("chk_123")


@pytest.mark.parametrize("payment_link_id", ["a.b", "a%20b", "a%3Fb", "..", "x" * 65])
def test_routes_refuse_an_id_that_is_not_well_formed(api, payment_link_id):
    with patch.object(
        coinbase_checkouts_service, "get_checkout", AsyncMock()
    ) as get_checkout, patch.object(
        coinbase_checkouts_service, "deactivate_checkout", AsyncMock()
    ) as deactivate_checkout:
        read = api.get(f"/coinbase/payment-links/{payment_link_id}")
        deactivated = api.post(f"/payment-links/{payment_link_id}/deactivate")

    assert read.status_code in (404, 422)
    assert deactivated.status_code in (404, 422)
    get_checkout.assert_not_awaited()
    deactivate_checkout.assert_not_awaited()
