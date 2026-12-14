"""Audio requests run on the session the gateway assigns.

A session ID sent in the request body or form is not used.
"""

import os
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/test_db",
)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.api.v1.audio import index as audio_index  # noqa: E402
from src.dependencies import get_api_key_user, get_current_api_key  # noqa: E402

ASSIGNED = "0x" + "cd" * 32
SENT = "0x" + "ab" * 32


def _user() -> MagicMock:
    user = MagicMock()
    user.id = 7
    return user


def _api_key() -> MagicMock:
    key = MagicMock()
    key.id = 3
    return key


@asynccontextmanager
async def _db():
    yield MagicMock()


def _response(content_type: str, content: bytes = b"audio", payload=None) -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.headers = {"content-type": content_type}
    response.content = content
    response.text = content.decode()
    response.json.return_value = payload if payload is not None else {}
    return response


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(audio_index.router)
    # The audio routes are switched off by this dependency; the handlers are kept.
    app.dependency_overrides[audio_index.audio_unavailable] = lambda: None
    app.dependency_overrides[get_api_key_user] = _user
    app.dependency_overrides[get_current_api_key] = _api_key
    return TestClient(app)


@pytest.fixture
def routing():
    with patch.object(
        audio_index.session_routing_service, "route_request", AsyncMock(return_value=ASSIGNED)
    ) as route_request, patch.object(
        audio_index.session_routing_service, "release_session", AsyncMock()
    ) as release_session, patch.object(audio_index, "get_db", _db):
        yield route_request, release_session


def test_speech_uses_the_assigned_session(api, routing):
    route_request, release_session = routing
    with patch.object(
        audio_index.proxy_router_service, "audio_speech", AsyncMock(return_value=_response("audio/mpeg"))
    ) as audio_speech:
        response = api.post("/audio/speech", json={"input": "hello", "session_id": SENT})

    assert response.status_code == 200
    route_request.assert_awaited_once()
    assert audio_speech.await_args.kwargs["session_id"] == ASSIGNED
    assert release_session.await_args.args[1] == ASSIGNED


def test_transcription_uses_the_assigned_session(api, routing):
    route_request, release_session = routing
    with patch.object(
        audio_index.proxy_router_service,
        "audio_transcription",
        AsyncMock(return_value=_response("application/json", b"{}", {"text": "hello"})),
    ) as audio_transcription:
        response = api.post(
            "/audio/transcriptions",
            data={"session_id": SENT},
            files={"file": ("a.wav", b"RIFF", "audio/wav")},
        )

    assert response.status_code == 200
    route_request.assert_awaited_once()
    assert audio_transcription.await_args.kwargs["session_id"] == ASSIGNED
    assert release_session.await_args.args[1] == ASSIGNED
