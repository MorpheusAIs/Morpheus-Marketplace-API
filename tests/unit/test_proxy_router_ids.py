"""IDs placed in a proxy-router URL path.

A model, bid or session ID is one path segment of a fixed route, so it is
checked to be a 32-byte hex ID before a request is built. The rated-bids
route applies the same rule to its query parameter.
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

from src.api.v1.models.index import router as models_router  # noqa: E402
from src.services import proxy_router_service  # noqa: E402
from src.services.proxy_router_service import ProxyRouterServiceError  # noqa: E402

MODEL_ID = "0x" + "ab" * 32
ROUTER_URL = "http://router.test:8082"

# Values that are not a 32-byte hex ID.
BAD_IDS = [
    "",
    "0x",
    "0x1234",
    "ab" * 31,
    "0x" + "ab" * 33,
    "0x" + "zz" * 32,
    "..",
    "../other",
    "other?",
    "other#",
    "a%2fb",
    "a\\b",
    "user",
    MODEL_ID + "/session",
    MODEL_ID + "?x=1",
    MODEL_ID + "\n",
    " " + MODEL_ID,
]


class _Resp:
    status_code = 200
    text = "[]"

    def json(self):
        return []

    def raise_for_status(self):
        return None


def _http_client():
    """A stand-in for the shared HTTP client that records each request."""
    client = MagicMock()
    client.request = AsyncMock(return_value=_Resp())
    return client


def _use_client(client):
    return patch.object(proxy_router_service, "get_http_client", AsyncMock(return_value=client))


def _router_settings():
    settings = patch.object(proxy_router_service, "settings")
    mock_settings = settings.start()
    mock_settings.PROXY_ROUTER_URL = ROUTER_URL
    mock_settings.PROXY_ROUTER_USERNAME = "user"
    mock_settings.PROXY_ROUTER_PASSWORD = "pass"
    return settings


@pytest.fixture
def client():
    settings = _router_settings()
    http = _http_client()
    with _use_client(http):
        yield http
    settings.stop()


# ---------------------------------------------------------------------------
# The service functions that place an ID in the path
# ---------------------------------------------------------------------------


async def test_rated_bids_requests_the_model_route(client):
    await proxy_router_service.getRatedBids(MODEL_ID)

    client.request.assert_awaited_once()
    method, url = client.request.await_args.args[:2]
    assert method == "GET"
    assert url == f"{ROUTER_URL}/blockchain/models/{MODEL_ID}/bids/rated"


async def test_an_id_without_the_0x_prefix_is_accepted(client):
    await proxy_router_service.getRatedBids("AB" * 32)

    assert client.request.await_args.args[1] == f"{ROUTER_URL}/blockchain/models/{'AB' * 32}/bids/rated"


@pytest.mark.parametrize("bad_id", BAD_IDS)
async def test_rated_bids_refuses_an_id_that_is_not_hex32(client, bad_id):
    with pytest.raises(ProxyRouterServiceError) as raised:
        await proxy_router_service.getRatedBids(bad_id)

    assert raised.value.status_code == 400
    assert raised.value.error_type == "validation_error"
    client.request.assert_not_awaited()


@pytest.mark.parametrize("bad_id", ["other?", "user", MODEL_ID + "/close", None])
async def test_every_id_in_a_path_is_checked(client, bad_id):
    calls = [
        lambda: proxy_router_service.openSession(target_model="0x" + (bad_id or "")),
        lambda: proxy_router_service.closeSession(bad_id),
        lambda: proxy_router_service.getSessionStatus(bad_id),
        lambda: proxy_router_service.getBidDetails(bad_id),
        lambda: proxy_router_service.createBidSession(bid_id=bad_id, session_data={"sessionDuration": 60}, user_id=7),
        lambda: proxy_router_service.openSessionByBid(bid_id="0x" + (bad_id or "")),
    ]
    for call in calls:
        with pytest.raises(ProxyRouterServiceError) as raised:
            await call()
        assert raised.value.status_code == 400

    client.request.assert_not_awaited()


# ---------------------------------------------------------------------------
# The request helper: a last check on the path itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "endpoint",
    [
        "",
        "/",
        "healthcheck?x=1",
        "healthcheck#",
        "blockchain/models/../providers",
        "blockchain/./models",
        "blockchain//models",
        "blockchain/models/",
        "blockchain/models/%2e%2e/providers",
        "blockchain\\models",
        "blockchain/models /x",
        "blockchain/models/x\r\ny",
    ],
)
async def test_request_helper_refuses_a_malformed_path(client, endpoint):
    with pytest.raises(ProxyRouterServiceError) as raised:
        await proxy_router_service._execute_request("GET", endpoint)

    assert raised.value.status_code == 400
    client.request.assert_not_awaited()


@pytest.mark.parametrize(
    "endpoint, path",
    [
        ("healthcheck", "healthcheck"),
        ("/v1/models", "v1/models"),
        ("blockchain/models", "blockchain/models"),
        ("v1/video/jobs/vjob_0123abcd", "v1/video/jobs/vjob_0123abcd"),
    ],
)
async def test_request_helper_passes_a_plain_path(client, endpoint, path):
    await proxy_router_service._execute_request("GET", endpoint, params={"limit": 5})

    assert client.request.await_args.args[1] == f"{ROUTER_URL}/{path}"
    assert client.request.await_args.kwargs["params"] == {"limit": 5}


# ---------------------------------------------------------------------------
# GET /models/ratedbids
# ---------------------------------------------------------------------------


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(models_router, prefix="/api/v1")
    return TestClient(app)


def test_rated_bids_route_returns_the_bids_of_a_model(api):
    with patch.object(proxy_router_service, "getRatedBids", AsyncMock(return_value=_Resp())) as rated:
        response = api.get("/api/v1/models/ratedbids", params={"model_id": MODEL_ID})

    assert response.status_code == 200
    assert response.json() == []
    rated.assert_awaited_once_with(MODEL_ID)


@pytest.mark.parametrize("bad_id", BAD_IDS)
def test_rated_bids_route_refuses_an_id_that_is_not_hex32(api, bad_id):
    with patch.object(proxy_router_service, "getRatedBids", AsyncMock(return_value=_Resp())) as rated:
        response = api.get("/api/v1/models/ratedbids", params={"model_id": bad_id})

    assert response.status_code == 422
    rated.assert_not_awaited()
