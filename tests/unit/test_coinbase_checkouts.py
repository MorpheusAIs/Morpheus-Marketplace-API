"""Unit tests for Coinbase checkouts webhook API."""
import asyncio
import hashlib
import hmac
import importlib
import inspect
import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest
import sqlalchemy.exc
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from src.api.v1.webhooks import coinbase as webhook_api
from src.services.coinbase_webhook_service import coinbase_webhook_service, CoinbaseWebhookService
from src.services import coinbase_webhook_service as webhook_service_module


# ── Helper to build Coinbase Payment Link signatures ──────────────────────


def sign(
    secret: str,
    body: bytes,
    ts: int | None = None,
    header_names: str = "content-type",
    header_values: str | None = None,
) -> str:
    """Build a Coinbase Payment Link webhook signature (t=...,h=...,v1=...)."""
    if ts is None:
        ts = int(time.time())
    if header_values is None:
        header_values = "application/json"
    body_str = body.decode("utf-8")
    signed_payload = f"{ts}.{header_names}.{header_values}.{body_str}"
    sig = hmac.new(
        secret.encode("utf-8"),
        signed_payload.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()
    return f"t={ts},h={header_names},v1={sig}"


# ── Patches for shared CRUD ──────────────────────────────────────────────


@pytest.fixture(autouse=True)
def patch_crud():
    """Patch credits_crud functions used by the webhook service."""
    with (
        patch.object(
            webhook_service_module.credits_crud,
            "get_ledger_entry_by_idempotency_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            webhook_service_module.credits_crud,
            "get_ledger_entry_by_external_transaction",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            webhook_service_module.credits_crud,
            "create_ledger_entry",
            new=AsyncMock(return_value=MagicMock(id=1)),
        ),
        patch.object(
            webhook_service_module.credits_crud,
            "update_balance",
            new=AsyncMock(),
        ),
        patch.object(
            webhook_service_module.user_crud,
            "get_user_by_cognito_id",
            new=AsyncMock(return_value=MagicMock(id=7)),
        ),
    ):
        yield


# ── Fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture
def settings():
    """Patch settings used by the coinbase webhook module."""
    with patch.object(webhook_api.settings, "COINBASE_PAYMENT_LINK_WEBHOOK_SECRET", "test-secret"):
        yield


@pytest.fixture
def valid_body():
    return json.dumps({
        "id": "chk_123",
        "eventType": "checkout.payment.success",
        "amount": "10.00",
        "currency": "USDC",
        "status": "COMPLETED",
        "network": "base",
        "metadata": {"user_id": "cog-1"},
    }).encode()


# =====================================================================
# A. Signature Selection & Verification
# =====================================================================


class TestSignatureSelection:
    """Tests for _select_signature_header and verify_payment_link_signature."""

    def test_both_headers_present_selects_x_webhook(self, settings):
        """Both headers present and non-empty -> selects 'X-Webhook-Signature'."""
        headers = {
            "X-Webhook-Signature": "t=1,h=content-type,v1=abc",
            "X-Hook0-Signature": "t=1,h=content-type,v1=def",
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        result = webhook_api._select_signature_header(request)
        assert result == ("X-Webhook-Signature", "t=1,h=content-type,v1=abc")

    def test_x_webhook_empty_falls_to_x_hook0(self, settings):
        """X-Webhook-Signature empty/whitespace, X-Hook0-Signature present -> selects X-Hook0-Signature."""
        headers = {
            "X-Webhook-Signature": "   ",
            "X-Hook0-Signature": "t=1,h=content-type,v1=abc",
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        result = webhook_api._select_signature_header(request)
        assert result == ("X-Hook0-Signature", "t=1,h=content-type,v1=abc")

    @pytest.mark.asyncio
    async def test_neither_header_present(self, settings):
        """Neither -> None, and verify raises HTTPException 400."""
        headers = {"content-type": "application/json"}
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        result = webhook_api._select_signature_header(request)
        assert result is None
        with pytest.raises(HTTPException) as exc_info:
            await webhook_api.verify_payment_link_signature(request, b"{}")
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_valid_signature_x_webhook(self, settings, valid_body):
        """Valid signature in X-Webhook-Signature -> verify returns without raising."""
        ts = int(time.time())
        sig = sign("test-secret", valid_body, ts=ts)
        headers = {
            "X-Webhook-Signature": sig,
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        # Should not raise
        await webhook_api.verify_payment_link_signature(request, valid_body)

    @pytest.mark.asyncio
    async def test_valid_signature_x_hook0(self, settings, valid_body):
        """Valid signature only in X-Hook0-Signature -> passes."""
        ts = int(time.time())
        sig = sign("test-secret", valid_body, ts=ts)
        headers = {
            "X-Hook0-Signature": sig,
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        await webhook_api.verify_payment_link_signature(request, valid_body)

    @pytest.mark.asyncio
    async def test_no_fallback_invalid_x_webhook_valid_x_hook0(self, settings, valid_body):
        """NO FALLBACK: invalid X-Webhook-Signature + VALID X-Hook0-Signature -> raises 400."""
        ts = int(time.time())
        valid_sig = sign("test-secret", valid_body, ts=ts)
        headers = {
            "X-Webhook-Signature": "t=1,h=content-type,v1=invalid",
            "X-Hook0-Signature": valid_sig,
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        with pytest.raises(HTTPException) as exc_info:
            await webhook_api.verify_payment_link_signature(request, valid_body)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_stale_timestamp(self, settings, valid_body):
        """Stale timestamp (now - 10 minutes) with otherwise valid signature -> 400."""
        stale_ts = int(time.time()) - 600  # 10 minutes
        sig = sign("test-secret", valid_body, ts=stale_ts)
        headers = {
            "X-Webhook-Signature": sig,
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        with pytest.raises(HTTPException) as exc_info:
            await webhook_api.verify_payment_link_signature(request, valid_body)
        assert exc_info.value.status_code == 400

    def test_detect_webhook_format_payment_link(self, settings):
        """_detect_webhook_format returns 'payment_link' for X-Webhook-Signature only."""
        headers = {
            "X-Webhook-Signature": "t=1,h=content-type,v1=abc",
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        result = webhook_api._detect_webhook_format(request)
        assert result == "payment_link"

    def test_detect_webhook_format_x_cc_only_is_unknown(self, settings):
        """x-cc-webhook-signature alone is not a supported format -> 'unknown'."""
        headers = {
            "x-cc-webhook-signature": "some_sig",
            "content-type": "application/json",
        }
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        result = webhook_api._detect_webhook_format(request)
        assert result == "unknown"

    def test_detect_webhook_format_unknown(self, settings):
        """No signature headers -> 'unknown'."""
        headers = {"content-type": "application/json"}
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/coinbase",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })
        result = webhook_api._detect_webhook_format(request)
        assert result == "unknown"


# =====================================================================
# B. HEAD Route
# =====================================================================


class TestHeadRoute:
    """Tests for the HEAD /coinbase endpoint."""

    def test_head_coinsbase_no_params(self, settings):
        """HEAD handler has no parameters."""
        sig = inspect.signature(webhook_api.coinbase_webhook_head)
        assert len(sig.parameters) == 0

    @pytest.mark.asyncio
    async def test_head_coinsbase_returns_200_empty(self, settings):
        """HEAD returns 200 with empty body."""
        response = await webhook_api.coinbase_webhook_head()
        assert response.status_code == 200
        assert response.body == b""

    def test_head_via_testclient_no_db(self, settings):
        """HEAD via TestClient returns 200 and verify mock wasn't awaited."""
        app = FastAPI()
        app.include_router(webhook_api.router)
        with patch.object(webhook_api, "verify_payment_link_signature", new=AsyncMock()) as mock_verify:
            client = TestClient(app)
            response = client.head("/coinbase")
            assert response.status_code == 200
            assert response.content == b""
            # verify should not have been awaited on HEAD
            mock_verify.assert_not_awaited()
            mock_verify.assert_not_called()


class TestCommerceRemoved:
    """The Commerce charge webhook path is gone; its requests get a 400."""

    def test_x_cc_only_post_returns_400(self, settings):
        app = FastAPI()
        app.include_router(webhook_api.router)
        db = AsyncMock()
        app.dependency_overrides[webhook_api.get_db_session] = lambda: db
        body = json.dumps({"id": "d1", "event": {"id": "e1", "type": "charge:confirmed", "data": {}}})
        with (
            patch.object(webhook_api, "verify_payment_link_signature", new=AsyncMock()) as mock_verify,
            patch.object(webhook_api, "_handle_payment_link_webhook", new=AsyncMock()) as mock_handle,
        ):
            response = TestClient(app).post(
                "/coinbase",
                content=body,
                headers={"content-type": "application/json", "x-cc-webhook-signature": "abc"},
            )
        assert response.status_code == 400
        assert response.json() == {"detail": "Missing webhook signature header"}
        mock_verify.assert_not_awaited()
        mock_handle.assert_not_awaited()
        assert db.method_calls == []

    def test_commerce_symbols_removed(self):
        from src.core.config import Settings
        assert not hasattr(webhook_api, "verify_legacy_commerce_signature")
        assert not hasattr(webhook_api, "_handle_legacy_commerce_webhook")
        assert not hasattr(CoinbaseWebhookService, "handle_charge_confirmed")
        assert not hasattr(CoinbaseWebhookService, "EVENT_TYPE_CHARGE_CONFIRMED")
        assert "COINBASE_COMMERCE_WEBHOOK_SECRET" not in Settings.model_fields


# =====================================================================
# C. Dispatch in _handle_payment_link_webhook
# =====================================================================


class TestDispatch:
    """Tests for _handle_payment_link_webhook dispatching."""

    @pytest.mark.asyncio
    async def test_dispatch_checkout_payment_success(self, settings):
        """checkout.payment.success -> handle_payment_success awaited."""
        with (
            patch.object(coinbase_webhook_service, "handle_payment_success", new=AsyncMock(return_value=(True, "ok"))) as mock_success,
            patch.object(coinbase_webhook_service, "handle_payment_failed", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_payment_expired", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_refund_event", new=AsyncMock()),
        ):
            payload = {"id": "chk_1", "eventType": "checkout.payment.success"}
            db = AsyncMock()
            result = await webhook_api._handle_payment_link_webhook(payload, db)
            assert result == {"received": True}
            mock_success.assert_awaited_once_with(db=db, payload=payload, event_type="checkout.payment.success")

    @pytest.mark.asyncio
    async def test_dispatch_checkout_payment_failed(self, settings):
        """checkout.payment.failed -> handle_payment_failed awaited, success not awaited."""
        with (
            patch.object(coinbase_webhook_service, "handle_payment_success", new=AsyncMock()) as mock_success,
            patch.object(coinbase_webhook_service, "handle_payment_failed", new=AsyncMock(return_value=(True, "ok"))) as mock_failed,
            patch.object(coinbase_webhook_service, "handle_payment_expired", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_refund_event", new=AsyncMock()),
        ):
            payload = {"id": "chk_1", "eventType": "checkout.payment.failed"}
            db = AsyncMock()
            result = await webhook_api._handle_payment_link_webhook(payload, db)
            assert result == {"received": True}
            mock_failed.assert_awaited_once()
            mock_success.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dispatch_checkout_payment_expired(self, settings):
        """checkout.payment.expired -> handle_payment_expired awaited, success not awaited."""
        with (
            patch.object(coinbase_webhook_service, "handle_payment_success", new=AsyncMock()) as mock_success,
            patch.object(coinbase_webhook_service, "handle_payment_failed", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_payment_expired", new=AsyncMock(return_value=(True, "ok"))) as mock_expired,
            patch.object(coinbase_webhook_service, "handle_refund_event", new=AsyncMock()),
        ):
            payload = {"id": "chk_1", "eventType": "checkout.payment.expired"}
            db = AsyncMock()
            result = await webhook_api._handle_payment_link_webhook(payload, db)
            assert result == {"received": True}
            mock_expired.assert_awaited_once()
            mock_success.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dispatch_checkout_refund_success(self, settings):
        """checkout.refund.success -> handle_refund_event awaited, success not awaited."""
        with (
            patch.object(coinbase_webhook_service, "handle_payment_success", new=AsyncMock()) as mock_success,
            patch.object(coinbase_webhook_service, "handle_payment_failed", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_payment_expired", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_refund_event", new=AsyncMock(return_value=(True, "ok"))) as mock_refund,
        ):
            payload = {"id": "chk_1", "eventType": "checkout.refund.success"}
            db = AsyncMock()
            result = await webhook_api._handle_payment_link_webhook(payload, db)
            assert result == {"received": True}
            mock_refund.assert_awaited_once()
            mock_success.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dispatch_success_returns_false_raises_500(self, settings):
        """Success handler returning (False, 'x') -> HTTPException 500."""
        with (
            patch.object(coinbase_webhook_service, "handle_payment_success", new=AsyncMock(return_value=(False, "error"))) as mock_success,
            patch.object(coinbase_webhook_service, "handle_payment_failed", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_payment_expired", new=AsyncMock()),
            patch.object(coinbase_webhook_service, "handle_refund_event", new=AsyncMock()),
        ):
            payload = {"id": "chk_1", "eventType": "checkout.payment.success"}
            db = AsyncMock()
            with pytest.raises(HTTPException) as exc_info:
                await webhook_api._handle_payment_link_webhook(payload, db)
            assert exc_info.value.status_code == 500


# =====================================================================
# D. Service handle_payment_success
# =====================================================================


class TestServiceHandlePaymentSuccess:
    """Tests for CoinbaseWebhookService.handle_payment_success."""

    def _make_payload(self, **overrides):
        base = {
            "id": "chk_123",
            "eventType": "checkout.payment.success",
            "amount": "10.00",
            "currency": "USDC",
            "status": "COMPLETED",
            "network": "base",
            "metadata": {"user_id": "cog-1"},
        }
        base.update(overrides)
        return base

    @pytest.mark.asyncio
    async def test_credit_on_checkout_success(self, patch_crud, settings):
        """Credit on checkout success: create_purchase_entry called with correct args."""
        service = CoinbaseWebhookService()
        with patch.object(service, "_create_purchase_entry", new=AsyncMock(return_value=MagicMock(id=1))) as mock_create:
            payload = self._make_payload()
            db = AsyncMock()
            result = await service.handle_payment_success(db, payload, event_type="checkout.payment.success")
            assert result == (True, "Credits added successfully")
            mock_create.assert_awaited_once()
            call_kwargs = mock_create.await_args[1] if len(mock_create.await_args) > 1 else mock_create.await_args[0]
            # check idempotency_key
            assert call_kwargs["idempotency_key"] == "coinbase:chk_123:payment.success"
            assert call_kwargs["event_type"] == "checkout.payment.success"
            payment_metadata = call_kwargs["payment_metadata"]
            assert payment_metadata["type"] == "checkout"
            assert payment_metadata["checkout_id"] == "chk_123"
            assert payment_metadata["payment_link_id"] == "chk_123"

    @pytest.mark.asyncio
    async def test_credit_on_payment_link_success(self, patch_crud, settings):
        """Payment Link success uses same shared key and type 'payment_link'."""
        service = CoinbaseWebhookService()
        with patch.object(service, "_create_purchase_entry", new=AsyncMock(return_value=MagicMock(id=1))) as mock_create:
            payload = self._make_payload(eventType="payment_link.payment.success")
            db = AsyncMock()
            result = await service.handle_payment_success(db, payload, event_type="payment_link.payment.success")
            assert result == (True, "Credits added successfully")
            call_kwargs = mock_create.await_args[1] if len(mock_create.await_args) > 1 else mock_create.await_args[0]
            assert call_kwargs["idempotency_key"] == "coinbase:chk_123:payment.success"
            payment_metadata = call_kwargs["payment_metadata"]
            assert payment_metadata["type"] == "payment_link"

    @pytest.mark.asyncio
    async def test_dedupe_shared_key(self, patch_crud, settings):
        """Dedupe hit on shared key -> Already processed."""
        with patch.object(
            webhook_service_module.credits_crud,
            "get_ledger_entry_by_idempotency_key",
            new=AsyncMock(side_effect=lambda db, key: MagicMock(id=1) if key == "coinbase:chk_123:payment.success" else None),
        ):
            service = CoinbaseWebhookService()
            with patch.object(service, "_create_purchase_entry", new=AsyncMock()) as mock_create:
                payload = self._make_payload()
                db = AsyncMock()
                result = await service.handle_payment_success(db, payload, event_type="checkout.payment.success")
                assert result == (True, "Already processed")
                mock_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dedupe_legacy_pl_key(self, patch_crud, settings):
        """Dedupe hit on legacy key 'coinbase:chk_123:payment_link.payment.success'."""
        legacy_key = "coinbase:chk_123:payment_link.payment.success"
        with patch.object(
            webhook_service_module.credits_crud,
            "get_ledger_entry_by_idempotency_key",
            new=AsyncMock(side_effect=lambda db, key: MagicMock(id=1) if key == legacy_key else None),
        ):
            service = CoinbaseWebhookService()
            with patch.object(service, "_create_purchase_entry", new=AsyncMock()) as mock_create:
                payload = self._make_payload()
                db = AsyncMock()
                result = await service.handle_payment_success(db, payload, event_type="checkout.payment.success")
                assert result == (True, "Already processed")
                mock_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dedupe_legacy_co_key(self, patch_crud, settings):
        """Dedupe hit on legacy key 'coinbase:chk_123:checkout.payment.success'."""
        legacy_key = "coinbase:chk_123:checkout.payment.success"
        with patch.object(
            webhook_service_module.credits_crud,
            "get_ledger_entry_by_idempotency_key",
            new=AsyncMock(side_effect=lambda db, key: MagicMock(id=1) if key == legacy_key else None),
        ):
            service = CoinbaseWebhookService()
            with patch.object(service, "_create_purchase_entry", new=AsyncMock()) as mock_create:
                payload = self._make_payload()
                db = AsyncMock()
                result = await service.handle_payment_success(db, payload, event_type="checkout.payment.success")
                assert result == (True, "Already processed")
                mock_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dedupe_external_transaction(self, patch_crud, settings):
        """Dedupe hit on external transaction lookup -> Already processed."""
        with patch.object(
            webhook_service_module.credits_crud,
            "get_ledger_entry_by_external_transaction",
            new=AsyncMock(return_value=MagicMock(id=1)),
        ):
            service = CoinbaseWebhookService()
            with patch.object(service, "_create_purchase_entry", new=AsyncMock()) as mock_create:
                payload = self._make_payload()
                db = AsyncMock()
                result = await service.handle_payment_success(db, payload, event_type="checkout.payment.success")
                assert result == (True, "Already processed")
                mock_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_integrity_error_path(self, patch_crud, settings):
        """IntegrityError with a duplicate present after rollback -> Already processed."""
        service = CoinbaseWebhookService()
        async def failing_create(**kwargs):
            raise sqlalchemy.exc.IntegrityError("stmt", {}, Exception("dup"))
        dedupe = AsyncMock(side_effect=[None, MagicMock(id=99)])
        with patch.object(service, "_create_purchase_entry", new=failing_create), \
                patch.object(service, "_check_payment_success_duplicate", new=dedupe):
            db = AsyncMock()
            payload = self._make_payload()
            result = await service.handle_payment_success(db, payload, event_type="checkout.payment.success")
            assert result == (True, "Already processed")
            db.rollback.assert_awaited_once()
            assert dedupe.await_count == 2

    @pytest.mark.asyncio
    async def test_integrity_error_without_duplicate_returns_failure(self, patch_crud, settings):
        """IntegrityError with no duplicate after rollback -> failure so the route returns 500 and Coinbase retries."""
        service = CoinbaseWebhookService()
        async def failing_create(**kwargs):
            raise sqlalchemy.exc.IntegrityError("stmt", {}, Exception("fk"))
        dedupe = AsyncMock(return_value=None)
        with patch.object(service, "_create_purchase_entry", new=failing_create), \
                patch.object(service, "_check_payment_success_duplicate", new=dedupe):
            db = AsyncMock()
            payload = self._make_payload()
            result = await service.handle_payment_success(db, payload, event_type="checkout.payment.success")
            assert result == (False, "Integrity error processing payment")
            db.rollback.assert_awaited_once()
            assert dedupe.await_count == 2

    @pytest.mark.asyncio
    async def test_concurrency_cross_family(self, patch_crud, settings):
        """Concurrent calls for same id result in single entry."""
        rows: dict = {}
        async def fake_create(**kwargs):
            await asyncio.sleep(0)
            key = kwargs["idempotency_key"]
            if key in rows:
                raise sqlalchemy.exc.IntegrityError("stmt", {}, Exception("dup"))
            rows[key] = 1
            return MagicMock(id=len(rows))

        async def fake_dedupe(db, resource_id, log_context):
            return MagicMock(id=1) if rows else None

        service = CoinbaseWebhookService()
        with patch.object(service, "_create_purchase_entry", new=fake_create), \
                patch.object(service, "_check_payment_success_duplicate", new=fake_dedupe):
            payload = self._make_payload()
            db = AsyncMock()
            results = await asyncio.gather(
                service.handle_payment_success(db, payload, event_type="payment_link.payment.success"),
                service.handle_payment_success(db, payload, event_type="checkout.payment.success"),
            )
            assert sorted(r[1] for r in results) == ["Already processed", "Credits added successfully"]
            assert all(r[0] for r in results)
            # Only one entry created because both calls share the same idempotency_key
            assert len(rows) == 1

    @pytest.mark.asyncio
    async def test_handle_payment_failed(self, patch_crud, settings):
        """handle_payment_failed returns True and doesn't touch db commit/add."""
        service = CoinbaseWebhookService()
        db = AsyncMock()
        payload = self._make_payload(eventType="checkout.payment.failed")
        result = await service.handle_payment_failed(db, payload, event_type="checkout.payment.failed")
        assert result == (True, "Failed payment logged")
        db.commit.assert_not_awaited()
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_payment_expired(self, patch_crud, settings):
        """handle_payment_expired returns True and doesn't touch db commit/add."""
        service = CoinbaseWebhookService()
        db = AsyncMock()
        payload = self._make_payload(eventType="checkout.payment.expired")
        result = await service.handle_payment_expired(db, payload, event_type="checkout.payment.expired")
        assert result == (True, "Expired payment logged")
        db.commit.assert_not_awaited()
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_refund_event(self, patch_crud, settings):
        """handle_refund_event returns True and doesn't touch db commit/add."""
        service = CoinbaseWebhookService()
        db = AsyncMock()
        payload = self._make_payload(eventType="checkout.refund.success")
        result = await service.handle_refund_event(db, payload, event_type="checkout.refund.success")
        assert result == (True, "Refund event acknowledged")
        assert db.method_calls == []
        db.commit.assert_not_awaited()
        db.add.assert_not_called()


# =====================================================================
# E. Outbound Service
# =====================================================================


class TestOutboundService:
    """Tests for coinbase checkouts service configuration."""

    def test_checkouts_path_sandbox(self):
        """CDP_SANDBOX=True -> CHECKOUTS_PATH contains /sandbox."""
        with patch("src.services.coinbase_auth.settings.CDP_SANDBOX", True):
            importlib.reload(webhook_service_module)
            importlib.reload(__import__("src.services.coinbase_auth", fromlist=[""]))
            importlib.reload(__import__("src.services.coinbase_checkouts_service", fromlist=[""]))
            try:
                from src.services.coinbase_checkouts_service import CHECKOUTS_PATH
                assert CHECKOUTS_PATH == "/sandbox/api/v1/checkouts"
            finally:
                importlib.reload(__import__("src.services.coinbase_auth", fromlist=[""]))
                importlib.reload(__import__("src.services.coinbase_checkouts_service", fromlist=[""]))

    def test_checkouts_path_production(self):
        """CDP_SANDBOX=False -> CHECKOUTS_PATH is /api/v1/checkouts."""
        with patch("src.services.coinbase_auth.settings.CDP_SANDBOX", False):
            importlib.reload(__import__("src.services.coinbase_auth", fromlist=[""]))
            importlib.reload(__import__("src.services.coinbase_checkouts_service", fromlist=[""]))
            try:
                from src.services.coinbase_checkouts_service import CHECKOUTS_PATH
                assert CHECKOUTS_PATH == "/api/v1/checkouts"
            finally:
                importlib.reload(__import__("src.services.coinbase_auth", fromlist=[""]))
                importlib.reload(__import__("src.services.coinbase_checkouts_service", fromlist=[""]))

    @pytest.mark.asyncio
    async def test_list_checkouts_maps_response(self):
        """list_checkouts maps 'checkouts' to 'paymentLinks' and preserves nextPageToken."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json = MagicMock(return_value={"checkouts": [{"id": "a"}], "nextPageToken": "n"})
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.get = AsyncMock(return_value=mock_response)

        import src.services.coinbase_checkouts_service as checkouts_module

        with (
            patch.object(checkouts_module, "get_auth_headers", return_value={}),
            patch.object(checkouts_module.httpx, "AsyncClient", return_value=mock_client),
        ):
            result = await checkouts_module.coinbase_checkouts_service.list_checkouts()
        assert result == {"paymentLinks": [{"id": "a"}], "nextPageToken": "n"}


@pytest.mark.asyncio
async def test_non_string_event_type_rejected_with_400():
    """A non-string eventType is rejected as an invalid payload (400), not a 500."""
    with patch.object(coinbase_webhook_service, "handle_payment_success", new=AsyncMock()) as mock_success:
        with pytest.raises(HTTPException) as exc_info:
            await webhook_api._handle_payment_link_webhook({"id": "chk_123", "eventType": 123}, AsyncMock())
        assert exc_info.value.status_code == 400
        mock_success.assert_not_awaited()
