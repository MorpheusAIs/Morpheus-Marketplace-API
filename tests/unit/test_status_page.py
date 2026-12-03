"""
Unit tests for the status page module (src.core.status_page).
"""

import asyncio
import os
import base64
import hashlib
import re
from typing import List, Optional
from unittest.mock import AsyncMock

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/test_db",
)

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.core.status_page import (
    parse_status_page_links,
    render_status_page,
    StatusProbe,
    build_status_response,
    serve_status_page,
    STATUS_PAGE_CSP,
    _DEFAULT_LINKS,
)
from src.core.status_page_assets import STYLE, OK_ICON, BAD_ICON

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakeProbe:
    """Controllable probe for route tests."""
    def __init__(self, healthy: bool = True, model_count: Optional[int] = 42):
        self.healthy = healthy
        self.model_count = model_count

    async def get(self):
        return self.healthy, self.model_count


def _build_test_client(probe, links=None) -> TestClient:
    """Create a minimal FastAPI app that uses the given probe and returns a TestClient."""
    if links is None:
        links = list(_DEFAULT_LINKS)

    app = FastAPI()

    @app.api_route("/index.html", methods=["GET", "HEAD"])
    async def status_page(request: Request):
        return await serve_status_page(probe, "0.0.0", links, request.method == "HEAD")

    return TestClient(app, base_url="https://testserver")


# ======================== parse_status_page_links ===========================

class TestParseLinks:
    def test_default_when_none(self):
        assert parse_status_page_links(None) == _DEFAULT_LINKS

    def test_default_when_empty(self):
        assert parse_status_page_links("") == _DEFAULT_LINKS

    def test_default_when_whitespace(self):
        assert parse_status_page_links("   \t  ") == _DEFAULT_LINKS

    def test_valid_five_urls(self):
        raw = "https://a.org,https://b.org,https://c.org,https://d.org,https://e.org"
        expected = [
            "https://a.org",
            "https://b.org",
            "https://c.org",
            "https://d.org",
            "https://e.org"
        ]
        assert parse_status_page_links(raw) == expected

    def test_valid_dev_example(self):
        raw = (
            "https://app.dev.mor.org,"
            "https://active.dev.mor.org,"
            "https://dev.mor.org,"
            "https://foo.org,"
            "https://bar.org"
        )
        result = parse_status_page_links(raw)
        assert len(result) == 5
        assert all(u.startswith("https://") for u in result)

    def test_four_slots_raises(self):
        raw = "https://a.org,https://b.org,https://c.org,https://d.org"
        with pytest.raises(ValueError) as excinfo:
            parse_status_page_links(raw)
        assert "5" in str(excinfo.value)

    def test_six_slots_raises(self):
        raw = "https://a.org,https://b.org,https://c.org,https://d.org,https://e.org,https://f.org"
        with pytest.raises(ValueError) as excinfo:
            parse_status_page_links(raw)
        assert "5" in str(excinfo.value)

    def test_empty_slot_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://a.org,,https://c.org,https://d.org,https://e.org"
            )

    def test_http_rejected(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "http://a.org,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_non_https_rejected(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "ftp://a.org,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_space_in_url_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://a .org,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_tab_in_url_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://a\t.org,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_quote_in_url_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://a'org,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_angle_bracket_in_url_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://a<org,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_backslash_in_url_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://a\\\\org,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_control_char_in_url_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://a\norg,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_empty_host_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https://,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_no_host_path_only_raises(self):
        with pytest.raises(ValueError):
            parse_status_page_links(
                "https:///path,https://b.org,https://c.org,https://d.org,https://e.org"
            )

    def test_error_message_no_raw(self):
        raw = "https://bad.org"
        try:
            parse_status_page_links(raw)
        except ValueError as e:
            msg = str(e)
            assert "https://bad.org" not in msg
        else:
            pytest.fail("Expected ValueError")

    def test_error_message_no_raw_count(self):
        raw = "https://a.org,https://b.org"
        try:
            parse_status_page_links(raw)
        except ValueError as e:
            assert raw not in str(e)
        else:
            pytest.fail("Expected ValueError")


# =========================== render_status_page =============================

class TestRender:
    def _render(self, healthy=True, version="v1", model_count=42,
                links=None) -> str:
        if links is None:
            links = list(_DEFAULT_LINKS)
        return render_status_page(healthy, version, model_count, links)

    def test_healthy(self):
        html = self._render(healthy=True, model_count=7)
        assert "Operational" in html
        assert "Service unavailable" not in html
        assert "7" in html
        assert OK_ICON in html
        assert BAD_ICON not in html
        assert 'class="status status-ok"' in html
        assert "This is the Morpheus Inference API." in html
        # links present
        for url in _DEFAULT_LINKS:
            assert url in html
        assert "Set up your account" in html

    def test_unhealthy(self):
        html = self._render(healthy=False, model_count=None)
        assert "Service unavailable" in html
        assert "Operational" not in html
        assert "Please try again later." in html
        assert BAD_ICON in html
        assert OK_ICON not in html
        # no model count
        assert "Models" not in html
        # version still shown
        assert "v1" in html

    def test_escapes_version(self):
        version = '<script>alert("xss")</script>'
        html = self._render(version=version)
        assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html
        assert "<script>" not in html

    def test_escapes_links(self):
        links = ['https://app.mor.org?p="val"', "https://apidocs.mor.org",
                 "https://active.mor.org", "https://tech.mor.org", "https://mor.org"]
        html = self._render(links=links)
        assert 'href="https://app.mor.org?p=&quot;val&quot;"' in html

    def test_model_count_none(self):
        html = self._render(healthy=True, model_count=None)
        assert "Models" not in html

    def test_no_script_or_event_handlers(self):
        html = self._render()
        assert "<script" not in html
        assert not re.search(r'\s+on\w+=', html)

    def test_empty_links_omitted(self):
        links = ["", "", "", "", ""]
        html = self._render(links=links)
        assert "Set up your account" not in html
        assert "<li>" not in html
        assert "class=\"actions\"" not in html  # no actions div at all

    def test_button_omitted_when_app_link_empty(self):
        links = ["", "https://apidocs.mor.org", "https://active.mor.org",
                 "https://tech.mor.org", "https://mor.org"]
        html = self._render(links=links)
        assert "Set up your account" not in html
        assert '<a class="button"' not in html
        # other links still present
        assert "https://apidocs.mor.org" in html


# ============================= StatusProbe ==================================

class TestProbe:
    # ---- helpers to create async callables with counters ----
    @staticmethod
    def _make_db(delay=0, fail=False, fail_on_call=None):
        call_count = 0

        async def check():
            nonlocal call_count
            call_count += 1
            if fail or (fail_on_call is not None and call_count == fail_on_call):
                raise Exception("db error")
            if delay:
                await asyncio.sleep(delay)
        return check, lambda: call_count

    @staticmethod
    def _make_cache(status="healthy", delay=0, fail=False):
        call_count = 0

        async def check():
            nonlocal call_count
            call_count += 1
            if fail:
                raise Exception("cache error")
            if delay:
                await asyncio.sleep(delay)
            return {"status": status}
        return check, lambda: call_count

    @staticmethod
    def _make_model_count(value=42, delay=0, fail=False):
        call_count = 0

        async def count():
            nonlocal call_count
            call_count += 1
            if fail:
                raise Exception("model error")
            if delay:
                await asyncio.sleep(delay)
            return value
        return count, lambda: call_count

    # ---- tests ----

    def test_basic_healthy(self):
        db, db_c = self._make_db()
        ca, ca_c = self._make_cache()
        mo, mo_c = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=0)

        async def run():
            h, c = await probe.get()
            assert h is True
            assert c == 42
            assert db_c() == 1
            assert ca_c() == 1
            assert mo_c() == 1
        asyncio.run(run())

    def test_caching_with_ttl(self):
        clock = [0.0]
        def fake_clock():
            return clock[0]

        db, db_c = self._make_db()
        ca, ca_c = self._make_cache()
        mo, mo_c = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=5.0, timeout=2.0, clock=fake_clock)

        async def run():
            h1, c1 = await probe.get()
            assert h1 and c1 == 42
            assert db_c() == 1

            # second call within TTL
            h2, c2 = await probe.get()
            assert h2 and c2 == 42
            assert db_c() == 1   # not called again

            # advance past TTL
            clock[0] += 6.0
            h3, c3 = await probe.get()
            assert h3 and c3 == 42
            assert db_c() == 2   # refreshed
        asyncio.run(run())

    def test_caches_unhealthy_until_ttl(self):
        clock = [0.0]
        def fake_clock():
            return clock[0]

        db_fail = True
        async def failing_db():
            if db_fail:
                raise Exception("db down")

        ca, ca_c = self._make_cache()
        mo, mo_c = self._make_model_count()
        probe = StatusProbe(failing_db, ca, mo, ttl=5.0, timeout=2.0, clock=fake_clock)

        async def run():
            nonlocal db_fail
            h, c = await probe.get()
            assert h is False
            assert c is None

            db_fail = False   # DB now works
            # still within TTL – unhealthy cached
            h2, c2 = await probe.get()
            assert h2 is False

            clock[0] += 6.0   # expire TTL
            h3, c3 = await probe.get()
            assert h3 is True
            assert c3 == 42
        asyncio.run(run())

    def test_single_flight(self):
        db, db_c = self._make_db(delay=0.3)   # slow enough for concurrency
        ca, ca_c = self._make_cache()
        mo, mo_c = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=10.0, timeout=5.0)

        async def run():
            # fire five concurrent gets
            async def getter():
                return await probe.get()
            results = await asyncio.gather(*[getter() for _ in range(5)])
            for h, c in results:
                assert h is True and c == 42
            # only one round of probes
            assert db_c() == 1
            assert ca_c() == 1
            assert mo_c() == 1
        asyncio.run(run())

    def test_db_exception(self):
        db, db_c = self._make_db(fail=True)
        ca, ca_c = self._make_cache()
        mo, mo_c = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=0)

        async def run():
            h, c = await probe.get()
            assert h is False
            assert c is None
            assert db_c() == 1
            assert ca_c() == 0   # skipped
            assert mo_c() == 0
        asyncio.run(run())

    def test_db_timeout(self):
        db, _ = self._make_db(delay=10)  # longer than timeout
        ca, _ = self._make_cache()
        mo, _ = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=0, timeout=0.05)

        async def run():
            h, c = await probe.get()
            assert h is False
            assert c is None
        asyncio.run(run())

    def test_cache_degraded_fails(self):
        db, _ = self._make_db()
        ca, _ = self._make_cache(status="degraded")
        mo, _ = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=0)

        async def run():
            h, c = await probe.get()
            assert h is False
            assert c is None
        asyncio.run(run())

    def test_cache_disabled_ok(self):
        db, _ = self._make_db()
        ca, _ = self._make_cache(status="disabled")
        mo, _ = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=0)

        async def run():
            h, c = await probe.get()
            assert h is True
            assert c == 42
        asyncio.run(run())

    def test_cache_timeout(self):
        db, _ = self._make_db()
        ca, _ = self._make_cache(delay=10)
        mo, _ = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=0, timeout=0.05)

        async def run():
            h, c = await probe.get()
            assert h is False
            assert c is None
        asyncio.run(run())

    def test_model_count_failure_still_healthy(self):
        db, _ = self._make_db()
        ca, _ = self._make_cache()
        mo, mo_c = self._make_model_count(fail=True)
        probe = StatusProbe(db, ca, mo, ttl=0)

        async def run():
            h, c = await probe.get()
            assert h is True
            assert c is None
            assert mo_c() == 1
        asyncio.run(run())

    def test_unhealthy_skips_model_count(self):
        db, _ = self._make_db(fail=True)
        ca, ca_c = self._make_cache()
        mo, mo_c = self._make_model_count()
        probe = StatusProbe(db, ca, mo, ttl=0)

        async def run():
            h, c = await probe.get()
            assert h is False
            assert c is None
            assert ca_c() == 0   # cache check skipped
            assert mo_c() == 0   # model count skipped
        asyncio.run(run())


# ====================== Route tests (isolated app) ==========================

class TestRoute:
    def test_get_healthy(self):
        probe = FakeProbe(healthy=True, model_count=5)
        client = _build_test_client(probe)
        resp = client.get("/index.html")
        assert resp.status_code == 200
        assert "Operational" in resp.text
        assert "5" in resp.text
        # headers
        assert resp.headers["content-type"] == "text/html; charset=utf-8"
        assert resp.headers["content-security-policy"] == STATUS_PAGE_CSP
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert resp.headers["cache-control"] == "no-store"

    def test_get_unhealthy(self):
        probe = FakeProbe(healthy=False, model_count=None)
        client = _build_test_client(probe)
        resp = client.get("/index.html")
        assert resp.status_code == 503
        assert "Service unavailable" in resp.text
        assert "Models" not in resp.text
        # headers same as healthy
        assert resp.headers["content-security-policy"] == STATUS_PAGE_CSP

    def test_head_healthy(self):
        probe = FakeProbe(healthy=True, model_count=10)
        client = _build_test_client(probe)
        resp = client.head("/index.html")
        assert resp.status_code == 200
        assert resp.text == ""   # empty body
        # headers present
        assert resp.headers["content-type"] == "text/html; charset=utf-8"

    def test_head_unhealthy(self):
        probe = FakeProbe(healthy=False)
        client = _build_test_client(probe)
        resp = client.head("/index.html")
        assert resp.status_code == 503
        assert resp.text == ""

    def test_csp_hash_matches_style(self):
        expected_hash = base64.b64encode(
            hashlib.sha256(STYLE.encode()).digest()
        ).decode()
        assert expected_hash in STATUS_PAGE_CSP

        probe = FakeProbe()
        client = _build_test_client(probe)
        resp = client.get("/index.html")
        assert expected_hash in resp.headers["content-security-policy"]

    def test_no_reflection(self):
        probe = FakeProbe()
        client = _build_test_client(probe)
        marker = "<script>alert(1)</script>"

        # query parameter
        resp = client.get(f"/index.html?x={marker}")
        assert marker not in resp.text

        # custom header
        resp = client.get("/index.html", headers={"X-Test": marker})
        assert marker not in resp.text

    def test_no_script_elements(self):
        probe = FakeProbe()
        client = _build_test_client(probe)
        resp = client.get("/index.html")
        assert "<script" not in resp.text
        assert not re.search(r'\s+on\w+=', resp.text)


# ====================== Real application smoke test =========================

class TestMainApp:
    """The real app serves the page at /index.html and leaves the JSON root alone."""

    def test_main_routes(self, monkeypatch):
        from src import main as main_module

        class FakeProbe:
            async def get(self):
                return True, 42

        monkeypatch.setattr(main_module, "status_probe", FakeProbe())
        client = TestClient(main_module.app, base_url="https://testserver")

        resp = client.get("/index.html?x=<script>alert(1)</script>")
        assert resp.status_code == 200
        assert "Operational" in resp.text
        assert "alert(1)" not in resp.text

        resp_head = client.head("/index.html")
        assert resp_head.status_code == 200
        assert resp_head.text == ""
        for h in ["content-type", "cache-control", "content-security-policy"]:
            assert resp_head.headers[h] == resp.headers[h]

        resp_root = client.get("/")
        assert resp_root.status_code == 200
        data = resp_root.json()
        for key in ("name", "version", "description", "documentation"):
            assert key in data

    def test_unhealthy_probe_gives_503_on_the_real_app(self, monkeypatch):
        from src import main as main_module

        class FakeProbe:
            async def get(self):
                return False, None

        monkeypatch.setattr(main_module, "status_probe", FakeProbe())
        client = TestClient(main_module.app, base_url="https://testserver")
        assert client.get("/index.html").status_code == 503
        assert client.head("/index.html").status_code == 503

    def test_status_page_has_no_security_in_openapi(self):
        from src import main as main_module

        schema = main_module.app.openapi()
        for operation in schema["paths"]["/index.html"].values():
            assert "security" not in operation
