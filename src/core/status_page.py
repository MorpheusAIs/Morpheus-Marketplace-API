"""
Status page handler for Morpheus Inference API.

Provides probe logic, HTML rendering, and response construction.
"""

import os
import asyncio
import html
import time
from typing import List, Optional, Tuple

from starlette.responses import Response

from src.core.status_page_assets import STYLE, MARK_SVG, OK_ICON, BAD_ICON

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

STATUS_PAGE_CSP = (
    "default-src 'none'; "
    "style-src 'sha256-PJtcc0uo2aUfobyZi5Z225/JFJmOdeyANJYTHZkYDus='; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": STATUS_PAGE_CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Cache-Control": "no-store",
}

_DEFAULT_LINKS = [
    "https://app.mor.org",
    "https://apidocs.mor.org",
    "https://active.mor.org",
    "https://tech.mor.org",
    "https://mor.org",
]

# ---------------------------------------------------------------------------
# Link parsing
# ---------------------------------------------------------------------------

def parse_status_page_links(raw: str | None) -> List[str]:
    """
    Parse the STATUS_PAGE_LINKS environment variable.

    Returns a list of exactly 5 HTTPS URLs.
    None or empty/whitespace-only ``raw`` yields the default production list.

    Raises ValueError if the input does not conform to the expected format.
    """
    if raw is None or raw.strip() == '':
        return list(_DEFAULT_LINKS)

    parts = raw.split(',')
    if len(parts) != 5:
        raise ValueError("STATUS_PAGE_LINKS must contain exactly 5 comma-separated URLs")

    for part in parts:
        if not part:
            raise ValueError("STATUS_PAGE_LINKS URLs must not be empty")
        if not part.startswith("https://"):
            raise ValueError("STATUS_PAGE_LINKS URLs must start with https://")
        # Check for disallowed characters
        for ch in part:
            if ch in (" ", "\t", "\n", "\r", "\f", "\v", "'", '"', '<', '>', '\\'):
                raise ValueError("STATUS_PAGE_LINKS URLs contain invalid characters")
            if ord(ch) < 32 or ord(ch) == 127:
                raise ValueError("STATUS_PAGE_LINKS URLs contain invalid characters")
        # Check non-empty host
        rest = part[8:]  # after "https://"
        if not rest or rest.startswith('/') or rest.startswith('?') or rest.startswith('#'):
            raise ValueError("STATUS_PAGE_LINKS URLs must have a non-empty host")

    return parts

# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------

_RENDER_LINK_TEXTS = [
    ("API docs", 1),
    ("Active models", 2),
    ("Tech", 3),
    ("mor.org", 4),
]

def render_status_page(
    healthy: bool,
    version: str,
    model_count: Optional[int],
    links: List[str],
) -> str:
    """
    Build the status page HTML.

    All server-held values are HTML-escaped.  Links are expected to be a list
    of exactly 5 strings (possibly empty); empty slots are omitted from the
    output.
    """
    esc = html.escape

    # ensure we always have 5 slots
    if len(links) < 5:
        links = links + [""] * (5 - len(links))

    app_link = links[0] if links[0] else ""
    link_slots = {
        1: links[1] if links[1] else "",
        2: links[2] if links[2] else "",
        3: links[3] if links[3] else "",
        4: links[4] if links[4] else "",
    }

    # status-dependent content
    if healthy:
        title = "Operational"
        status_class = "status-ok"
        status_icon = OK_ICON
        status_text = "Operational"
        lede = "This is the Morpheus Inference API."
    else:
        title = "Service unavailable"
        status_class = "status-bad"
        status_icon = BAD_ICON
        status_text = "Service unavailable"
        lede = "Please try again later."

    version_escaped = esc(version, quote=True)
    version_item = (
        f'<div class="meta-item"><dt>Version</dt>'
        f'<dd class="mono">{version_escaped}</dd></div>'
    )

    model_item = ""
    if healthy and model_count is not None:
        count_escaped = esc(str(model_count), quote=True)
        model_item = (
            f'<div class="meta-item"><dt>Models</dt>'
            f'<dd class="mono">{count_escaped}</dd></div>\n'
        )

    # actions: button + list of links
    button_html = ""
    if app_link:
        button_html = (
            f'<a class="button" href="{esc(app_link, quote=True)}">'
            f"Set up your account</a>\n"
        )

    list_items = []
    for text, idx in _RENDER_LINK_TEXTS:
        href = link_slots.get(idx)
        if href:
            list_items.append(
                f'<li><a href="{esc(href, quote=True)}">{text}</a></li>'
            )
    links_html = ""
    if list_items:
        links_html = '<ul class="links">\n' + "\n".join(list_items) + "\n</ul>\n"

    if button_html or links_html:
        actions = f'<div class="actions">\n{button_html}{links_html}</div>'
    else:
        actions = ""

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{title} — Morpheus Inference API</title>\n"
        f"<style>{STYLE}</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="page">\n'
        '<div class="card">\n'
        '<div class="brand">\n'
        f"{MARK_SVG}\n"
        '<h1 class="wordmark">Morpheus</h1>\n'
        "</div>\n"
        f'<p class="status {status_class}" role="status">'
        f"{status_icon}{status_text}</p>\n"
        f"<p class=\"lede\">{lede}</p>\n"
        '<dl class="meta">\n'
        f"{version_item}\n"
        f"{model_item}"
        "</dl>\n"
        f"{actions}\n"
        "</div>\n"
        "</main>\n"
        "</body>\n\n"
        "</html>\n"
    )

# ---------------------------------------------------------------------------
# Probe (health + caching)
# ---------------------------------------------------------------------------

class StatusProbe:
    """
    Cached health-check probe with single‑flight lock.

    Injected callables (all async):
      * ``db_check()``          – raise on failure
      * ``cache_check()``       – returns dict with key ``"status"``
      * ``model_count()``       – returns ``int`` (or raises)
    """

    def __init__(
        self,
        db_check,
        cache_check,
        model_count,
        ttl: float = 5.0,
        timeout: float = 2.0,
        clock=time.monotonic,
    ):
        self._db_check = db_check
        self._cache_check = cache_check
        self._model_count = model_count
        self._ttl = ttl
        self._timeout = timeout
        self._clock = clock
        self._lock = asyncio.Lock()
        self._cache = None  # (healthy, model_count, timestamp)
        self._has_cache = False

    async def get(self) -> Tuple[bool, Optional[int]]:
        """Return ``(healthy, model_count)``, using cached result when possible."""
        now = self._clock()
        if self._has_cache and (now - self._cache[2] < self._ttl):
            return self._cache[0], self._cache[1]

        async with self._lock:
            # double‑check while holding the lock, against a fresh clock reading
            now = self._clock()
            if self._has_cache and (now - self._cache[2] < self._ttl):
                return self._cache[0], self._cache[1]

            healthy = True
            model_count_val: Optional[int] = None

            # 1) DB check
            try:
                await asyncio.wait_for(self._db_check(), timeout=self._timeout)
            except Exception:
                healthy = False

            # 2) Cache check (only if DB passed)
            if healthy:
                try:
                    cache_status = await asyncio.wait_for(
                        self._cache_check(), timeout=self._timeout
                    )
                    if cache_status.get("status") not in ("healthy", "disabled"):
                        healthy = False
                except Exception:
                    healthy = False

            # 3) Model count (only when healthy so far)
            if healthy:
                try:
                    model_count_val = await asyncio.wait_for(
                        self._model_count(), timeout=self._timeout
                    )
                except Exception:
                    model_count_val = None

            self._cache = (healthy, model_count_val, self._clock())
            self._has_cache = True
            return healthy, model_count_val

# ---------------------------------------------------------------------------
# Response construction
# ---------------------------------------------------------------------------

def build_status_response(
    healthy: bool,
    version: str,
    model_count: Optional[int],
    links: List[str],
    head: bool,
) -> Response:
    """Build a Starlette/FastAPI response for the status page."""
    status_code = 200 if healthy else 503
    if head:
        content = b""
    else:
        body = render_status_page(healthy, version, model_count, links)
        content = body.encode("utf-8")
    return Response(
        content=content,
        status_code=status_code,
        headers=dict(_HEADERS),
        media_type="text/html; charset=utf-8",
    )

# ---------------------------------------------------------------------------
# Convenience helper for route handlers
# ---------------------------------------------------------------------------

async def serve_status_page(
    probe: StatusProbe,
    version: str,
    links: List[str],
    head: bool,
) -> Response:
    """Fetch probe result and return a response."""
    healthy, model_count = await probe.get()
    return build_status_response(healthy, version, model_count, links, head)

# ---------------------------------------------------------------------------
# Module‑level configuration (evaluated once at process start)
# ---------------------------------------------------------------------------

STATUS_PAGE_LINKS_CONFIG = parse_status_page_links(os.getenv("STATUS_PAGE_LINKS"))
