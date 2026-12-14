"""
Session Routing Service

This service implements intelligent session routing with automatic scaling:
1. Routes authorized inference requests to open sessions
2. Opens new sessions when no sessions exist or all are utilized
3. Runs an automated activity loop for preferred model management

Key concepts:
- Model: identifier (e.g., "llama-3.3-70b" or modelID hex)
- Session: connection slot to a provider for a model
- Open session: session in state OPEN
- Utilized session: session with active_requests > 0
- Preferred model: configured list for automatic session pre-warming
"""

import asyncio
import random
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional, Dict, Any, List, Set, Tuple

from sqlalchemy import select, update, func, and_, or_, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import RoutedSession, SessionState
from ..db.database import get_db, advisory_xact_lock
from ..core.config import settings
from ..core.direct_model_service import direct_model_service
from ..core.model_routing import model_router
from ..core.session_routing_policy import get_session_routing_policy
from ..core.logging_config import get_api_logger
from ..services import proxy_router_service

logger = get_api_logger()

# routed_sessions.endpoint of a session opened for one video clip
# (open_session_for_quote). Such a session belongs to its clip until the clip
# is terminal: idle claim and automation never pick it, and it is closed with
# close_session_now. A provider withholds an undelivered clip when its session
# closes more than 60 s before EndsAt.
VIDEO_JOBS_ENDPOINT = "/v1/video/jobs"
# A video session left CLOSING this long was abandoned by its closer (a crash
# between the claim and the outcome write): close_session_now claims it again,
# and the video sweeper looks for such rows every pass.
VIDEO_CLOSE_ABANDONED_SECONDS = 600
# close_session_now gives its on-chain close (120 s, behind the wallet
# throttle queue) and the daylock read after it this long from its claim,
# then puts the row back to OPEN. Well under VIDEO_CLOSE_ABANDONED_SECONDS,
# so a row is claimed again only once its first closer has stopped.
VIDEO_CLOSE_DEADLINE_SECONDS = 240
# close_session_now leaves a session this close to expires_at to the expiry
# cleanup, which closes OPEN rows without a claim: a claim taken just before
# expiry then cannot commit after the cleanup has read the row OPEN.
VIDEO_CLOSE_EXPIRY_MARGIN_SECONDS = 30

# OpenSessionByBid failures where the next cheapest healthy bid may succeed.
# Deliberately excludes nonce conflicts (wallet throttle handles those) and
# stake/policy/auth errors (walking peers will not help).
_OPEN_BID_WALK_RETRYABLE_PATTERNS = (
    "no capacity",
    "out of capacity",
    "at capacity",
    "capacity",
    "overloaded",
    "rate limit",
    "rate_limit",
    "too many requests",
    "service unavailable",
    "provider not found",
    "failed to connect",
    "connection refused",
    "connection reset",
    "timed out",
    "timeout",
    "temporarily unavailable",
)


class SessionRoutingError(Exception):
    """Base exception for session routing errors."""
    
    def __init__(self, message: str, model_id: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.model_id = model_id


class NoSessionAvailableError(SessionRoutingError):
    """Raised when no session can be acquired for a request."""
    pass


class SessionOpenError(SessionRoutingError):
    """Raised when session opening fails."""
    pass


class SessionPoolBusyError(SessionRoutingError):
    """Raised when the per-model OPEN soft cap is reached and no idle session exists."""

    def __init__(
        self,
        message: str,
        model_id: Optional[str] = None,
        retry_after: int = 15,
        soft_cap: int = 0,
        open_count: int = 0,
    ):
        super().__init__(message, model_id=model_id)
        self.retry_after = retry_after
        self.soft_cap = soft_cap
        self.open_count = open_count


# Shared off-ramp copy for hosted-gateway capacity / price refusals (503).
P2P_OFFRAMP_HINT = (
    "For higher volume or the full marketplace catalog, run a self-custody node: "
    "https://nodedocs.mor.org/consumers/quickstart"
)

# A proxy-router that lists this capability funds an open from its wallet's
# delegate-staking pool on its own when the pool covers the stake; only then
# does the pool count toward the MOR low-water mark.
POOL_FUNDING_CAPABILITY = "session-funding-auto-v1"
# How long a pool or capability answer that will not change soon is held,
# and how soon any other failed read is retried.
POOL_PROBE_STEADY_SECONDS = 300.0
POOL_PROBE_RETRY_SECONDS = 2.0


class SessionGatewayCapacityError(SessionRoutingError):
    """Hosted-gateway capacity / price refusal (HTTP 503 model_unavailable)."""

    def __init__(
        self,
        message: str,
        model_id: Optional[str] = None,
        category: str = "capacity",
    ):
        super().__init__(message, model_id=model_id)
        self.category = category  # warm_reserve | price_gate | premium_budget | stake_fuse


class SessionMorReservedError(SessionGatewayCapacityError):
    """Raised when stakeable MOR is at/below the warm-model low-water mark.

    Stakeable MOR is the wallet's own MOR (balance_mor) plus the stake its
    delegate-staking pool can draw now (pool_available_mor).
    """

    def __init__(
        self,
        message: str,
        model_id: Optional[str] = None,
        balance_mor: Optional[float] = None,
        low_water_mark_mor: float = 0,
        pool_available_mor: float = 0,
    ):
        super().__init__(message, model_id=model_id, category="warm_reserve")
        self.balance_mor = balance_mor
        self.low_water_mark_mor = low_water_mark_mor
        self.pool_available_mor = pool_available_mor


class SessionPriceGateError(SessionGatewayCapacityError):
    """Raised when max rated-bid PPS exceeds the standard-lane hard gate."""

    def __init__(
        self,
        message: str,
        model_id: Optional[str] = None,
        max_pps: Optional[float] = None,
        gate_pps: float = 0,
    ):
        super().__init__(message, model_id=model_id, category="price_gate")
        self.max_pps = max_pps
        self.gate_pps = gate_pps


class SessionPremiumBudgetError(SessionGatewayCapacityError):
    """Raised when the UTC-day premium showcase daylock budget is exhausted."""

    def __init__(
        self,
        message: str,
        model_id: Optional[str] = None,
        spent_mor: float = 0,
        budget_mor: float = 0,
        holds_mor: float = 0,
    ):
        super().__init__(message, model_id=model_id, category="premium_budget")
        self.spent_mor = spent_mor
        self.budget_mor = budget_mor
        self.holds_mor = holds_mor


class SessionAllowlistError(SessionGatewayCapacityError):
    """Raised when model_id is outside SESSION_ALLOWED_MODEL_IDS."""

    def __init__(self, message: str, model_id: Optional[str] = None):
        super().__init__(message, model_id=model_id, category="allowlist")


class SessionStakeFuseError(SessionGatewayCapacityError):
    """Raised when the cheapest openable bid stake exceeds max_stake_mor."""

    def __init__(
        self,
        message: str,
        model_id: Optional[str] = None,
        stake_mor: float = 0,
        max_stake_mor: float = 0,
        bid_id: Optional[str] = None,
    ):
        super().__init__(message, model_id=model_id, category="stake_fuse")
        self.stake_mor = stake_mor
        self.max_stake_mor = max_stake_mor
        self.bid_id = bid_id


class SessionRoutingService:
    """
    Service for routing requests to sessions and managing session lifecycle.
    
    Thread-safety:
    - On-chain session ops use an ADAPTIVE wallet throttle per replica: they run
      concurrently on the happy path, and serialize on a single wallet lock only
      after a nonce conflict is observed (see _run_onchain)
    - Database operations use row-level locking where needed
    """

    def __init__(self):
        # Adaptive on-chain wallet throttle (per replica). The single consumer
        # wallet has NO nonce lock in the C-Node (it fetches PendingNonceAt per
        # tx), so a simultaneous BURST of txs (a failover storm: many open+close
        # at once across models) collides on nonce ("replacement transaction
        # underpriced") — while normal, time-staggered load sequences fine.
        # So we do NOT serialize on the happy path; instead, when a nonce
        # conflict is observed we open a short THROTTLED window during which all
        # on-chain ops serialize on this lock (draining the burst in nonce
        # order). See _run_onchain / _is_throttled.
        self._wallet_lock = asyncio.Lock()
        # Monotonic deadline; while time.monotonic() < this, the wallet is
        # throttled (serialized). Each new nonce conflict slides it forward.
        self._throttle_until = 0.0
        self._throttle_cooldown = settings.SESSION_ONCHAIN_THROTTLE_COOLDOWN_SECONDS

        # Automation loop control
        self._automation_task: Optional[asyncio.Task] = None
        self._shutdown_event = asyncio.Event()

        # Strong refs to fire-and-forget close tasks (event loop keeps only
        # weak refs; an unreferenced task can be GC'd before it runs).
        self._background_close_tasks: set = set()

        # Short-lived per-model "is this an expensive model?" cache. The tier
        # decision needs the model's highest rated-bid price (an on-chain read
        # via the proxy-router); cache it so neither the open path nor the
        # per-tick automation loop hammers that lookup. Keyed by model_id ->
        # (monotonic_expiry, is_expensive). Per-replica and deterministic from
        # the cutoff + price, so no cross-replica coordination is needed.
        self._expensive_tier_cache: Dict[str, tuple] = {}
        self._expensive_tier_cache_ttl = 300.0

        # Short-lived liquid MOR balance cache for the low-water mark gate.
        # (monotonic_expiry, balance_mor). Per-replica; fail-open on miss/error.
        self._mor_balance_cache: Optional[tuple] = None
        # Same for the stake the wallet's delegate-staking pool can draw now.
        # (monotonic_expiry, pool_mor). A failed read is cached as 0.
        self._pool_stake_cache: Optional[tuple] = None
        # Whether the proxy-router funds opens from that pool on its own.
        # (monotonic_expiry, supported).
        self._pool_funding_cache: Optional[tuple] = None
        # Consecutive transient failures of those two reads, for the backoff;
        # only a pool answer resets it.
        self._pool_probe_failures = 0

        # Per-replica fallback for premium daylock counters when Redis is down.
        # Keyed by UTC date string -> spent MOR. Prefer Redis in multi-replica.
        self._premium_daylock_local: Dict[str, float] = {}

        # Per-replica open-capacity cool-off: model_id:provider -> monotonic expiry.
        # After InitiateSession returns no_capacity / unreachable, skip that
        # provider for SESSION_OPEN_PROVIDER_COOLDOWN_SECONDS so we keep moving
        # down the cheapest-healthy list instead of re-hitting a full host.
        self._provider_open_cooldown: Dict[str, float] = {}

        logger.info("SessionRoutingService initialized",
                   event_type="session_routing_service_init")
    
    def _get_preferred_models(self) -> set:
        """Get the set of preferred model IDs from configuration."""
        if not settings.SESSION_PREFERRED_MODELS:
            return set()
        return set(m.strip() for m in settings.SESSION_PREFERRED_MODELS.split(",") if m.strip())

    def _get_premium_models(self) -> set:
        """Showcase model IDs exempt from PPS gate, limited by daily daylock budget."""
        raw = settings.SESSION_PREMIUM_MODEL_IDS or ""
        return {m.strip() for m in raw.split(",") if m.strip()}

    def _get_allowed_models(self) -> set:
        """Curated APIGW allowlist. Empty means disabled (full catalog)."""
        raw = getattr(settings, "SESSION_ALLOWED_MODEL_IDS", "") or ""
        return {m.strip() for m in raw.split(",") if m.strip()}

    def _is_warm_model(self, model_id: str) -> bool:
        """True if model_id is in SESSION_PREFERRED_MODELS (warm pool)."""
        return model_id in self._get_preferred_models()

    def _is_premium_model(self, model_id: str) -> bool:
        """True if model_id is in SESSION_PREMIUM_MODEL_IDS (showcase lane)."""
        return model_id in self._get_premium_models()

    async def _ensure_allowlist_allows_open(self, model_id: str) -> None:
        """Refuse opens/claims when curated allowlist is set and ID is absent."""
        allowed = self._get_allowed_models()
        if not allowed:
            return
        if model_id in allowed:
            return
        logger.warning(
            "Model outside hosted-gateway allowlist; refusing open",
            model_id=model_id,
            event_type="session_allowlist_refuse",
        )
        raise SessionAllowlistError(
            f"This model is not available on the hosted gateway. {P2P_OFFRAMP_HINT}",
            model_id=model_id,
        )

    def _soft_cap_for_model(self, model_id: str) -> int:
        """Per-model OPEN soft cap. 0 means unlimited (cap disabled)."""
        if self._is_warm_model(model_id):
            return max(0, int(settings.SESSION_SOFT_CAP_WARM))
        return max(0, int(settings.SESSION_SOFT_CAP_DEFAULT))

    @staticmethod
    def _utc_day_key(when: Optional[datetime] = None) -> str:
        dt = when or datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")

    async def _count_open_sessions(self, db: AsyncSession, model_id: str) -> int:
        """Count OPEN sessions for a model (utilized + idle)."""
        result = await db.execute(
            select(func.count())
            .select_from(RoutedSession)
            .where(
                RoutedSession.model_id == model_id,
                RoutedSession.state == SessionState.OPEN,
            )
        )
        return int(result.scalar_one() or 0)

    async def _ensure_soft_cap_allows_open(self, model_id: str, opening: int = 0) -> None:
        """Raise SessionPoolBusyError when OPEN count is at/above the soft cap.

        Soft by design: checked just before open; multi-replica races may briefly
        overshoot. Cap 0 disables the check entirely.

        opening: opens on their way that have no row yet (video clips accepted
        but not opened), counted as OPEN. Chat passes none.
        """
        soft_cap = self._soft_cap_for_model(model_id)
        if soft_cap <= 0:
            return

        async with get_db() as db:
            open_count = await self._count_open_sessions(db, model_id) + opening

        if open_count >= soft_cap:
            retry_after = max(1, int(settings.SESSION_SOFT_CAP_RETRY_AFTER_SECONDS))
            logger.warning(
                "Session soft cap reached; refusing open",
                model_id=model_id,
                open_count=open_count,
                soft_cap=soft_cap,
                retry_after=retry_after,
                event_type="session_soft_cap_busy",
            )
            raise SessionPoolBusyError(
                f"Model session pool is at capacity ({open_count}/{soft_cap} open). "
                f"Retry after {retry_after} seconds.",
                model_id=model_id,
                retry_after=retry_after,
                soft_cap=soft_cap,
                open_count=open_count,
            )

    @staticmethod
    def _parse_mor_balance_wei(raw) -> Optional[float]:
        """Parse proxy-router ``mor`` field (wei string/int) to MOR float."""
        if raw is None:
            return None
        try:
            wei = int(str(raw).strip().strip('"'))
            return wei / 1e18
        except (ValueError, TypeError):
            return None

    async def _get_liquid_mor_balance(self) -> Optional[float]:
        """Liquid consumer-wallet MOR, or None on failure (callers fail-open).

        Uses a short per-replica TTL cache so open bursts don't hammer
        GET /blockchain/balance.
        """
        now = time.monotonic()
        cached = self._mor_balance_cache
        if cached is not None:
            expiry, balance = cached
            if now < expiry:
                return balance

        try:
            response = await proxy_router_service.getBlockchainBalance()
            payload = response.json()
            if not isinstance(payload, dict):
                logger.warning(
                    "Unexpected blockchain balance payload; fail-open",
                    event_type="mor_balance_parse_error",
                )
                return None
            balance = self._parse_mor_balance_wei(payload.get("mor"))
            if balance is None:
                logger.warning(
                    "Could not parse mor field from blockchain balance; fail-open",
                    mor_raw=payload.get("mor"),
                    event_type="mor_balance_parse_error",
                )
                return None
            ttl = max(0.0, float(settings.SESSION_MOR_BALANCE_CACHE_SECONDS))
            self._mor_balance_cache = (now + ttl, balance)
            return balance
        except Exception as e:
            logger.warning(
                "Failed to read blockchain MOR balance; fail-open",
                error=str(e),
                event_type="mor_balance_read_error",
            )
            return None

    def _pool_probe_failure_ttl(self, error: Exception) -> float:
        """How long a failed pool or config read is held.

        403 (missing permission), 404 (router without the route) and 501
        (Diamond without the Stage 1 cut) will not change soon. Any other
        failure is retried after a moment, so one hiccup does not refuse
        opens the pool could fund; the wait doubles while it keeps failing.
        """
        if getattr(error, "status_code", None) in (403, 404, 501):
            return POOL_PROBE_STEADY_SECONDS
        self._pool_probe_failures += 1
        return min(POOL_PROBE_RETRY_SECONDS * 2 ** (self._pool_probe_failures - 1), POOL_PROBE_STEADY_SECONDS)

    async def _router_funds_from_pool(self) -> bool:
        """Whether the proxy-router draws a stake from the wallet's pool on its own.

        Only such a router (session-funding-auto-v1) spends the pool for an
        open the gateway sends, so only there does the pool count toward the
        low-water mark. A failed GET /config counts as no.
        """
        cached = self._pool_funding_cache
        if cached is not None:
            expiry, supported = cached
            if time.monotonic() < expiry:
                return supported

        supported, ttl = False, POOL_PROBE_STEADY_SECONDS
        try:
            response = await proxy_router_service.getProxyRouterConfig()
            payload = response.json()
            capabilities = payload.get("GatewayCapabilities") if isinstance(payload, dict) else None
            supported = isinstance(capabilities, list) and POOL_FUNDING_CAPABILITY in capabilities
            # A yes is held only as long as a balance, so a router rolled back
            # to a build without the capability stops counting the pool soon.
            if supported:
                ttl = max(0.0, float(settings.SESSION_MOR_BALANCE_CACHE_SECONDS))
        except Exception as e:
            ttl = self._pool_probe_failure_ttl(e)
            logger.info(
                "Proxy-router capabilities not readable; not counting the pool",
                error=str(e),
                event_type="mor_pool_capability_read_error",
            )
        self._pool_funding_cache = (time.monotonic() + ttl, supported)
        return supported

    async def _get_pool_available_mor(self) -> float:
        """Stake (MOR) the wallet's delegate-staking pool can draw now.

        0 unless the proxy-router funds opens from the pool on its own. A
        pool that cannot be read counts as 0, so the gate is never looser
        than with the wallet alone. An answer is cached like the balance; a
        failure for _pool_probe_failure_ttl.
        """
        cached = self._pool_stake_cache
        if cached is not None:
            expiry, pool_mor = cached
            if time.monotonic() < expiry:
                return pool_mor

        if not await self._router_funds_from_pool():
            return 0.0

        pool_mor = 0.0
        ttl = max(0.0, float(settings.SESSION_MOR_BALANCE_CACHE_SECONDS))
        try:
            response = await proxy_router_service.getBlockchainPool()
            payload = response.json()
            raw = payload.get("availableStake") if isinstance(payload, dict) else None
            parsed = self._parse_mor_balance_wei(raw)
            self._pool_probe_failures = 0
            if parsed is None:
                logger.warning(
                    "Could not parse availableStake from blockchain pool; counting 0",
                    available_stake_raw=raw,
                    event_type="mor_pool_parse_error",
                )
            else:
                pool_mor = parsed
        except Exception as e:
            ttl = self._pool_probe_failure_ttl(e)
            logger.info(
                "Delegate-staking pool not readable; counting 0",
                error=str(e),
                event_type="mor_pool_read_error",
            )
        self._pool_stake_cache = (time.monotonic() + ttl, pool_mor)
        return pool_mor

    async def _ensure_mor_low_water_allows_open(self, model_id: str) -> None:
        """Raise SessionMorReservedError for non-warm opens at/below the MOR floor.

        The floor applies to stakeable MOR: the wallet's own MOR plus the
        stake its delegate-staking pool can draw now, since a proxy-router
        with session-funding-auto-v1 funds a session from the pool when the
        pool covers the stake. The pool is read only when the wallet alone is
        at/below the floor.

        Warm (preferred) models skip this gate. Watermark 0 disables it.
        Balance read failure fails open (allow the open).
        """
        watermark = float(settings.SESSION_MOR_LOW_WATER_MARK_MOR or 0)
        if watermark <= 0:
            return
        if self._is_warm_model(model_id):
            return

        balance = await self._get_liquid_mor_balance()
        if balance is None:
            return
        if balance > watermark:
            return

        pool_mor = await self._get_pool_available_mor()
        if balance + pool_mor <= watermark:
            logger.warning(
                "MOR low-water mark reached; refusing non-warm open",
                model_id=model_id,
                balance_mor=balance,
                pool_available_mor=pool_mor,
                low_water_mark_mor=watermark,
                event_type="session_mor_low_water_reserved",
            )
            raise SessionMorReservedError(
                "Hosted capacity is reserved for priority (warm) models right now. "
                + P2P_OFFRAMP_HINT,
                model_id=model_id,
                balance_mor=balance,
                low_water_mark_mor=watermark,
                pool_available_mor=pool_mor,
            )

    async def _ensure_max_bid_pps_allows_open(self, model_id: str) -> None:
        """Refuse standard-lane models whose max rated bid PPS is at/above the gate.

        Warm and premium showcase models skip this gate. Gate 0 disables it.
        Missing price (lookup failure / no bids) fails open so we don't brick
        routing when the C-Node bid read is unavailable — soft-cap / open will
        still fail naturally if there is no usable bid.

        Prefer SESSION_ROUTING_POLICY_JSON.max_stake_mor (chosen-bid fuse).
        This PPS gate remains as an optional legacy backup.
        """
        gate = float(settings.SESSION_MAX_BID_PPS_MOR or 0)
        if gate <= 0:
            return
        if self._is_warm_model(model_id) or self._is_premium_model(model_id):
            return

        max_pps = await self._get_model_max_price_per_second(model_id)
        if max_pps is None:
            return
        if max_pps >= gate:
            logger.warning(
                "Max-bid PPS gate refusing model",
                model_id=model_id,
                max_pps=max_pps,
                gate_pps=gate,
                event_type="session_max_bid_pps_refused",
            )
            raise SessionPriceGateError(
                "This model is too expensive for the hosted API Gateway right now. "
                + P2P_OFFRAMP_HINT,
                model_id=model_id,
                max_pps=max_pps,
                gate_pps=gate,
            )

    def _session_duration_for_open(self, is_expensive: bool) -> int:
        if is_expensive:
            return int(settings.SESSION_EXPENSIVE_DEFAULT_DURATION_SECONDS)
        return int(settings.SESSION_DEFAULT_DURATION_SECONDS)

    def _stake_mor_for_pps(self, pps_mor: float, session_duration: int) -> float:
        factor = float(settings.SESSION_STAKE_FACTOR or 338)
        return float(pps_mor) * float(session_duration) * factor

    def _max_mor_per_hour_for_fuse(
        self, max_stake_mor: float, session_duration: int
    ) -> float:
        """Hosted fuse as MOR/hr — same unit as active.mor.org bid table.

        stake = pps × session_duration × SESSION_STAKE_FACTOR
        ⇒ max_pps = max_stake / (duration × factor)
        ⇒ max_mor_per_hour = max_pps × 3600
        """
        factor = float(settings.SESSION_STAKE_FACTOR or 338)
        duration = float(session_duration or 0)
        if max_stake_mor <= 0 or duration <= 0 or factor <= 0:
            return 0.0
        return float(max_stake_mor) * 3600.0 / (duration * factor)

    async def _list_rated_bids_cheapest_first(
        self,
        model_id: str,
        omit_provider: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Rated bids for model, cheapest PPS first (proxy rates by score, not price).

        Only bids that active.mor.org marks ``healthy`` in ``bidDetail`` are
        eligible. On-chain rated lists still include ghost/outdated hosts;
        knocking on those doors is what trips session-creation alarms.
        """
        try:
            response = await proxy_router_service.getRatedBids(model_id)
            result = response.json()
            if isinstance(result, dict):
                bids = result.get("bids", []) or []
            elif isinstance(result, list):
                bids = result
            else:
                bids = []
        except Exception as e:
            logger.warning(
                "Rated-bid list failed for cheapest-bid selection",
                model_id=model_id,
                error=str(e),
                event_type="cheapest_bid_lookup_error",
            )
            return []

        healthy_ids = await direct_model_service.get_healthy_bid_ids_for_model(model_id)
        if not healthy_ids:
            logger.warning(
                "No active.mor.org healthy bids for model; refusing rated-bid open",
                model_id=model_id,
                rated_bid_count=len(bids) if isinstance(bids, list) else 0,
                event_type="cheapest_bid_no_active_healthy",
            )
            return []

        omit = (omit_provider or "").strip().lower()
        parsed: List[Dict[str, Any]] = []
        skipped_unhealthy = 0
        for bid in bids:
            if not isinstance(bid, dict):
                continue
            inner = bid.get("Bid") if isinstance(bid.get("Bid"), dict) else bid
            if not isinstance(inner, dict):
                continue
            bid_id = inner.get("Id") or inner.get("ID") or bid.get("ID") or bid.get("Id")
            pps_raw = inner.get("PricePerSecond")
            provider = inner.get("Provider") or ""
            if not bid_id or pps_raw is None:
                continue
            bid_id_l = str(bid_id).strip().lower()
            if bid_id_l not in healthy_ids:
                skipped_unhealthy += 1
                continue
            if omit and str(provider).strip().lower() == omit:
                continue
            try:
                pps = int(str(pps_raw)) / 1e18
            except (ValueError, TypeError):
                continue
            parsed.append(
                {
                    "bid_id": str(bid_id),
                    "pps": pps,
                    "provider": str(provider) if provider else None,
                    "score": bid.get("Score"),
                }
            )
        if skipped_unhealthy:
            logger.info(
                "Filtered rated bids not healthy on active.mor.org",
                model_id=model_id,
                skipped_unhealthy=skipped_unhealthy,
                kept=len(parsed),
                active_healthy=len(healthy_ids),
                event_type="cheapest_bid_unhealthy_filtered",
            )
        parsed.sort(key=lambda b: b["pps"])
        return parsed

    def _provider_cooldown_key(self, model_id: str, provider: str) -> str:
        return f"{(model_id or '').strip().lower()}:{(provider or '').strip().lower()}"

    def _mark_provider_open_cooldown(self, model_id: str, provider: Optional[str]) -> None:
        """Cool off a provider after a capacity/unreachable open failure."""
        if not provider:
            return
        ttl = float(getattr(settings, "SESSION_OPEN_PROVIDER_COOLDOWN_SECONDS", 0) or 0)
        if ttl <= 0:
            return
        key = self._provider_cooldown_key(model_id, provider)
        self._provider_open_cooldown[key] = time.monotonic() + ttl
        # Opportunistic prune of expired entries so the dict cannot grow without bound.
        now = time.monotonic()
        expired = [k for k, until in self._provider_open_cooldown.items() if until <= now]
        for k in expired:
            self._provider_open_cooldown.pop(k, None)

    def _provider_on_open_cooldown(self, model_id: str, provider: Optional[str]) -> bool:
        if not provider:
            return False
        key = self._provider_cooldown_key(model_id, provider)
        until = self._provider_open_cooldown.get(key)
        if until is None:
            return False
        if until <= time.monotonic():
            self._provider_open_cooldown.pop(key, None)
            return False
        return True

    def _video_cooldown_redis_key(self, model_id: str, provider: str) -> str:
        return f"apigw:video_bid_cooldown:{self._provider_cooldown_key(model_id, provider)}"

    async def _mark_video_bid_cooldown(self, model_id: str, provider: Optional[str]) -> None:
        """The open cool-off of a video bid, in Redis so every replica sees it
        and any replica can clear it; the per-replica dict when Redis is down."""
        if not provider:
            return
        ttl = float(getattr(settings, "SESSION_OPEN_PROVIDER_COOLDOWN_SECONDS", 0) or 0)
        if ttl <= 0:
            return
        from .cache_service import cache_service
        try:
            redis = await cache_service._acquire_redis()
            if redis is not None:
                await redis.set(self._video_cooldown_redis_key(model_id, provider), "1",
                                ex=max(1, int(ttl)))
                return
        except Exception as e:
            # Trip the cache breaker: the next checks go local, not into another timeout
            cache_service._note_op_error(e)
            logger.warning(
                "Video bid cool-off Redis write failed; using local fallback",
                error=str(e),
                event_type="video_bid_cooldown_redis_error",
            )
        self._mark_provider_open_cooldown(model_id, provider)

    async def video_bid_on_cooldown(self, model_id: str, provider: Optional[str]) -> bool:
        """Whether a video open skips this provider for the model (open cool-off).

        The per-replica dict counts too: it holds a cool-off marked while
        Redis was down."""
        if not provider:
            return False
        if self._provider_on_open_cooldown(model_id, provider):
            return True
        from .cache_service import cache_service
        try:
            redis = await cache_service._acquire_redis()
            if redis is not None:
                return bool(await redis.exists(self._video_cooldown_redis_key(model_id, provider)))
        except Exception as e:
            # Trip the cache breaker, so a POST does not wait out a Redis
            # timeout for every candidate bid
            cache_service._note_op_error(e)
            logger.warning(
                "Video bid cool-off Redis read failed; using local fallback",
                error=str(e),
                event_type="video_bid_cooldown_redis_error",
            )
        return False

    async def _clear_video_bid_cooldown(self, model_id: str, provider: Optional[str]) -> None:
        """A closed video session freed its provider's slot: end the cool-off."""
        if not provider:
            return
        self._provider_open_cooldown.pop(self._provider_cooldown_key(model_id, provider), None)
        from .cache_service import cache_service
        try:
            redis = await cache_service._acquire_redis()
            if redis is not None:
                await redis.delete(self._video_cooldown_redis_key(model_id, provider))
        except Exception as e:
            cache_service._note_op_error(e)
            logger.warning(
                "Video bid cool-off Redis clear failed",
                error=str(e),
                event_type="video_bid_cooldown_redis_error",
            )

    @staticmethod
    def _is_open_bid_walk_retryable(exc: BaseException) -> bool:
        """True when InitiateSession failure may succeed on the next peer bid."""
        if proxy_router_service.is_nonce_error(str(exc)):
            return False
        message = str(exc).lower()
        if any(p in message for p in _OPEN_BID_WALK_RETRYABLE_PATTERNS):
            return True
        if isinstance(exc, proxy_router_service.ProxyRouterServiceError):
            if exc.error_type in ("network_error", "timeout_error"):
                return True
            if exc.status_code in (429, 503):
                return True
        return False

    async def _list_bids_under_fuse(
        self,
        model_id: str,
        session_duration: int,
        omit_provider: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Rated healthy bids under max_stake_mor, cheapest PPS first.

        max_stake_mor 0 disables the fuse (returns all rated healthy bids).
        Raises SessionStakeFuseError when every rated bid is over the fuse.
        Raises SessionOpenError when no rated bids are available.
        """
        policy = get_session_routing_policy()
        max_stake = float(policy.max_stake_mor or 0)
        bids = await self._list_rated_bids_cheapest_first(
            model_id, omit_provider=omit_provider
        )
        if not bids:
            raise SessionOpenError(
                "No rated bids available for model",
                model_id=model_id,
            )

        under: List[Dict[str, Any]] = []
        for bid in bids:
            stake = self._stake_mor_for_pps(bid["pps"], session_duration)
            row = {**bid, "stake_mor": stake, "session_duration": session_duration}
            if max_stake <= 0 or stake <= max_stake:
                under.append(row)

        if not under:
            cheapest = bids[0]
            stake = self._stake_mor_for_pps(cheapest["pps"], session_duration)
            raise self._stake_fuse_error(
                model_id=model_id,
                bid_id=str(cheapest["bid_id"]),
                stake_mor=stake,
                max_stake_mor=max_stake,
                session_duration=session_duration,
            )
        return under

    def _stake_fuse_error(
        self,
        *,
        model_id: str,
        bid_id: str,
        stake_mor: float,
        max_stake_mor: float,
        session_duration: int,
    ) -> SessionStakeFuseError:
        """Log and build the refusal for a cheapest bid over max_stake_mor."""
        logger.warning(
            "Cheapest rated bid exceeds max stake fuse",
            model_id=model_id,
            bid_id=bid_id,
            stake_mor=round(stake_mor, 6),
            max_stake_mor=max_stake_mor,
            session_duration=session_duration,
            event_type="session_stake_fuse_refused",
        )
        mor_hr = self._max_mor_per_hour_for_fuse(max_stake_mor, session_duration)
        return SessionStakeFuseError(
            "We couldn't open a session — the lowest usable bid for this model "
            f"is above the hosted gateway limit of ~{mor_hr:.2f} MOR/hr "
            "(compare the MOR/hr column on https://active.mor.org). "
            + P2P_OFFRAMP_HINT,
            model_id=model_id,
            stake_mor=stake_mor,
            max_stake_mor=max_stake_mor,
            bid_id=bid_id,
        )

    def _quote_candidates_under_fuse(
        self,
        model_id: str,
        candidates: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Video quote entries as open candidates under max_stake_mor, order kept.

        Each entry is opened for its own session_seconds, so its stake is
        pps × session_seconds × SESSION_STAKE_FACTOR. Entries without a bid,
        a price or a positive session_seconds are dropped. The fuse is the
        smaller positive of max_stake_mor and VIDEO_MAX_STAKE_MOR; neither
        positive: no fuse.

        Raises SessionOpenError when no entry is usable and
        SessionStakeFuseError when every usable entry is over the fuse.
        """
        policy = get_session_routing_policy()
        limits = [
            limit
            for limit in (float(policy.max_stake_mor or 0), float(settings.VIDEO_MAX_STAKE_MOR or 0))
            if limit > 0
        ]
        max_stake = min(limits) if limits else 0.0

        priced: List[Dict[str, Any]] = []
        for candidate in candidates:
            if not isinstance(candidate, dict) or not candidate.get("bid_id"):
                continue
            try:
                pps = int(str(candidate.get("price_per_second_wei"))) / 1e18
                session_seconds = int(candidate.get("session_seconds") or 0)
            except (TypeError, ValueError):
                continue
            if session_seconds <= 0:
                continue
            priced.append(
                {
                    **candidate,
                    "pps": pps,
                    "stake_mor": self._stake_mor_for_pps(pps, session_seconds),
                    "session_duration": session_seconds,
                }
            )

        if not priced:
            raise SessionOpenError(
                "No quoted bids available for model",
                model_id=model_id,
            )

        under = [
            row for row in priced
            if max_stake <= 0 or row["stake_mor"] <= max_stake
        ]
        if not under:
            first = priced[0]
            raise self._stake_fuse_error(
                model_id=model_id,
                bid_id=str(first["bid_id"]),
                stake_mor=first["stake_mor"],
                max_stake_mor=max_stake,
                session_duration=first["session_duration"],
            )
        return under

    async def _select_cheapest_bid_under_fuse(
        self,
        model_id: str,
        session_duration: int,
        omit_provider: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pick cheapest rated bid whose implied stake is under max_stake_mor."""
        under = await self._list_bids_under_fuse(
            model_id=model_id,
            session_duration=session_duration,
            omit_provider=omit_provider,
        )
        chosen = under[0]
        policy = get_session_routing_policy()
        max_stake = float(policy.max_stake_mor or 0)
        logger.info(
            "Selected cheapest rated bid under stake fuse",
            model_id=model_id,
            bid_id=chosen["bid_id"],
            pps=chosen["pps"],
            stake_mor=round(float(chosen["stake_mor"]), 6),
            max_stake_mor=max_stake,
            candidate_count=len(under),
            event_type="cheapest_bid_selected",
        )
        return chosen

    async def _get_premium_daylock_spent(self) -> Optional[float]:
        """UTC-day premium daylock spent (MOR), or None if unreadable."""
        day = self._utc_day_key()
        try:
            from .cache_service import cache_service
            redis = await cache_service._acquire_redis()
            if redis is not None:
                raw = await redis.get(f"apigw:premium_daylock:{day}")
                if raw is None:
                    return 0.0
                return float(raw)
        except Exception as e:
            logger.warning(
                "Premium daylock Redis read failed; using local fallback",
                error=str(e),
                event_type="premium_daylock_redis_read_error",
            )
        return float(self._premium_daylock_local.get(day, 0.0))

    async def _add_premium_daylock_spent(self, amount_mor: float) -> None:
        """Add used/daylocked MOR to today's premium counter (close path)."""
        if amount_mor <= 0:
            return
        day = self._utc_day_key()
        self._premium_daylock_local[day] = (
            float(self._premium_daylock_local.get(day, 0.0)) + amount_mor
        )
        try:
            from .cache_service import cache_service
            redis = await cache_service._acquire_redis()
            if redis is not None:
                key = f"apigw:premium_daylock:{day}"
                await redis.incrbyfloat(key, amount_mor)
                # Expire a bit after the UTC day rolls (48h safety).
                await redis.expire(key, 48 * 3600)
        except Exception as e:
            logger.warning(
                "Premium daylock Redis write failed; local counter only",
                error=str(e),
                amount_mor=amount_mor,
                event_type="premium_daylock_redis_write_error",
            )

    async def _sum_premium_open_stake_mor(self) -> float:
        """SUM(stake_mor) for premium sessions still OPEN or CLOSING (holds)."""
        premium_ids = list(self._get_premium_models())
        if not premium_ids:
            return 0.0
        try:
            async with get_db() as db:
                result = await db.execute(
                    select(func.coalesce(func.sum(RoutedSession.stake_mor), 0))
                    .where(
                        RoutedSession.model_id.in_(premium_ids),
                        RoutedSession.state.in_(
                            [SessionState.OPEN.value, SessionState.CLOSING.value]
                        ),
                    )
                )
                raw = result.scalar_one()
                return float(raw or 0.0)
        except Exception as e:
            logger.warning(
                "Premium open-stake hold sum failed",
                error=str(e),
                event_type="premium_daylock_holds_sum_error",
            )
            return 0.0

    async def _ensure_premium_budget_allows_open(self, model_id: str) -> None:
        """Refuse new premium opens when actual + open holds exhaust the budget.

        Non-premium models skip. Budget 0 disables the premium lane check
        (premium IDs would still need to pass PPS unless also warm).
        Holds = SUM(stake_mor) on OPEN/CLOSING premium rows (max possible
        daylock still in flight). Actual = Redis close-truth counter.
        """
        if not self._is_premium_model(model_id):
            return
        budget = float(settings.SESSION_PREMIUM_DAILY_BUDGET_MOR or 0)
        if budget <= 0:
            return

        spent = await self._get_premium_daylock_spent()
        if spent is None:
            # Cannot meter — fail closed for premium to protect the bank.
            raise SessionPremiumBudgetError(
                "Daily premium showcase capacity on the hosted gateway is unavailable. "
                + P2P_OFFRAMP_HINT,
                model_id=model_id,
                spent_mor=0,
                budget_mor=budget,
            )
        holds = await self._sum_premium_open_stake_mor()
        committed = float(spent) + float(holds)
        if committed >= budget:
            logger.warning(
                "Premium daily daylock budget exhausted; refusing open",
                model_id=model_id,
                spent_mor=spent,
                holds_mor=holds,
                committed_mor=committed,
                budget_mor=budget,
                event_type="session_premium_budget_exhausted",
            )
            raise SessionPremiumBudgetError(
                "Daily premium showcase capacity on the hosted gateway is exhausted. "
                + P2P_OFFRAMP_HINT,
                model_id=model_id,
                spent_mor=spent,
                budget_mor=budget,
                holds_mor=holds,
            )

    @staticmethod
    def _parse_session_stake_mor(status: Any) -> Optional[float]:
        """Stake from getSessionStatus body in MOR, or None."""
        if not isinstance(status, dict):
            return None
        session = status.get("session") or status.get("Session") or status
        if not isinstance(session, dict):
            return None
        raw = session.get("Stake", session.get("stake"))
        if raw is None:
            return None
        try:
            wei = int(str(raw).strip().strip('"'))
            return wei / 1e18
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_session_unix(status: Any, *keys: str) -> Optional[int]:
        """First positive unix timestamp found under session for the given keys."""
        if not isinstance(status, dict):
            return None
        session = status.get("session") or status.get("Session") or status
        if not isinstance(session, dict):
            return None
        for key in keys:
            raw = session.get(key)
            if raw is None:
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return None

    @staticmethod
    def _daylock_prorata_mor(
        stake_mor: float,
        opened_at: Optional[int],
        ends_at: Optional[int],
        closed_at: Optional[int],
    ) -> float:
        """Pro-rata daylock proxy matching on-chain used-stipend split.

        Early close (closedAt < endsAt): unused returns immediately; used ≈
        stake × lived / sched and day-locks until next UTC day.

        At/after endsAt: unused ≈ 0, so daylock ≈ full stake. (Closing a few
        seconds after endsAt — the EXPIRED cleanup path — must NOT meter 0.)
        """
        if stake_mor <= 0:
            return 0.0
        if not opened_at or not ends_at or ends_at <= opened_at:
            return 0.0
        end = closed_at if closed_at and closed_at > 0 else int(
            datetime.now(timezone.utc).timestamp()
        )
        # Full schedule lived → entire escrow is the used/daylocked slice.
        if end >= ends_at:
            return float(stake_mor)
        lived = max(0, end - opened_at)
        sched = max(1, ends_at - opened_at)
        daylock = stake_mor * (lived / sched)
        return max(0.0, min(stake_mor, daylock))

    def _extract_close_tx_hash(self, close_result: Any) -> Optional[str]:
        if not isinstance(close_result, dict):
            return None
        for key in ("tx", "Tx", "txHash", "TxHash", "hash"):
            raw = close_result.get(key)
            if isinstance(raw, str) and raw.startswith("0x") and len(raw) >= 66:
                return raw
        return None

    async def _daylock_from_close_receipt(
        self, tx_hash: str, stake_mor: float
    ) -> Optional[float]:
        """daylock = stake − MOR Transfer(to=consumer) on the close tx, or None."""
        token = (settings.MOR_TOKEN_ADDRESS or "").strip()
        consumer = (settings.SESSION_CONSUMER_WALLET_ADDRESS or "").strip()
        rpc = (settings.WEB3_PROVIDER_URL or "").strip()
        if not token or not consumer or not rpc or stake_mor <= 0:
            return None

        def _decode() -> Optional[float]:
            from web3 import Web3

            w3 = Web3(Web3.HTTPProvider(rpc))
            receipt = w3.eth.get_transaction_receipt(tx_hash)
            if receipt is None:
                return None
            status = int(receipt.get("status", 0) if hasattr(receipt, "get") else receipt["status"])
            if status != 1:
                return None
            transfer_topic = Web3.keccak(text="Transfer(address,address,uint256)")
            transfer_topic_hex = Web3.to_hex(transfer_topic).lower()
            token_addr = Web3.to_checksum_address(token)
            consumer_addr = Web3.to_checksum_address(consumer)
            returned_wei = 0
            for log in receipt["logs"]:
                if Web3.to_checksum_address(log["address"]) != token_addr:
                    continue
                topics = log["topics"]
                if not topics or len(topics) < 3:
                    continue
                if Web3.to_hex(topics[0]).lower() != transfer_topic_hex:
                    continue
                to_addr = Web3.to_checksum_address(
                    "0x" + Web3.to_hex(topics[2])[-40:]
                )
                if to_addr != consumer_addr:
                    continue
                data = log["data"]
                if isinstance(data, (bytes, bytearray)):
                    returned_wei += int.from_bytes(data, "big")
                else:
                    returned_wei += int(str(data), 16)
            returned_mor = returned_wei / 1e18
            return max(0.0, stake_mor - returned_mor)

        try:
            return await asyncio.to_thread(_decode)
        except Exception as e:
            logger.warning(
                "Close-tx daylock decode failed; will fallback",
                tx_hash=tx_hash,
                error=str(e),
                event_type="daylock_receipt_decode_error",
            )
            return None

    async def _record_daylock_on_close(
        self,
        session: RoutedSession,
        close_result: Any = None,
    ) -> None:
        """Persist daylock_mor for any session; Redis-meter premium actuals.

        Prefer close-tx Transfer truth (stake − returned). Fallback: pro-rata
        stake × lived / sched from getSession / row timestamps.

        Idempotent: if daylock_mor is already > 0, skip so Redis premium
        actual is not double-incremented on retry paths.
        """
        try:
            metered = await self._read_daylock_on_close(session, close_result=close_result)
            if metered is None:
                return
            daylock, stake_mor, source = metered
            session.daylock_mor = daylock
            if session.stake_mor is None and stake_mor > 0:
                session.stake_mor = stake_mor
            await self._count_daylock_on_close(session, daylock, stake_mor, source)
        except Exception as e:
            logger.warning(
                "Daylock meter failed",
                session_id=getattr(session, "id", None),
                error=str(e),
                event_type="daylock_meter_error",
            )

    async def _read_daylock_on_close(
        self,
        session: Any,
        close_result: Any = None,
    ) -> Optional[Tuple[float, float, str]]:
        """The daylock of a closed session, read without writing anything.

        Returns (daylock_mor, stake_mor, source), or None when the row is
        already metered or the on-chain close is not confirmed yet. Raises
        only on a malformed row: the status and receipt reads are best effort.
        """
        prior = getattr(session, "daylock_mor", None)
        if prior is not None and float(prior) > 0:
            return None

        status = None
        try:
            status = await proxy_router_service.getSessionStatus(session.id)
        except Exception as e:
            logger.warning(
                "getSessionStatus for daylock meter failed",
                session_id=session.id,
                error=str(e),
                event_type="daylock_meter_status_error",
            )

        stake_mor = self._parse_session_stake_mor(status)
        if stake_mor is None and session.stake_mor is not None:
            stake_mor = float(session.stake_mor)
        if stake_mor is None or stake_mor < 0:
            stake_mor = 0.0

        opened_at = self._parse_session_unix(
            status, "OpenedAt", "openedAt"
        )
        ends_at = self._parse_session_unix(status, "EndsAt", "endsAt")
        closed_at = self._parse_session_unix(
            status, "ClosedAt", "closedAt"
        )

        daylock: Optional[float] = None
        source = "prorata"
        tx_hash = self._extract_close_tx_hash(close_result)
        if tx_hash and stake_mor > 0:
            daylock = await self._daylock_from_close_receipt(tx_hash, stake_mor)
            if daylock is not None:
                source = "receipt"

        if daylock is None:
            # Do not invent daylock while the session is still open on-chain
            # (EXPIRED cleanup / invalidate may call us after a failed close).
            if (not closed_at or closed_at <= 0) and not tx_hash:
                logger.info(
                    "Skip daylock meter; on-chain close not confirmed yet",
                    session_id=session.id,
                    event_type="daylock_meter_skipped_not_closed",
                )
                return None
            if (not closed_at or closed_at <= 0) and tx_hash:
                # Close tx returned but status lag — treat as just closed.
                closed_at = int(datetime.now(timezone.utc).timestamp())
            if opened_at is None and session.created_at is not None:
                created = session.created_at
                if created.tzinfo is not None:
                    created = created.replace(tzinfo=None)
                opened_at = int(created.replace(tzinfo=timezone.utc).timestamp())
            if ends_at is None and session.expires_at is not None:
                exp = session.expires_at
                if exp.tzinfo is not None:
                    exp = exp.replace(tzinfo=None)
                # expires_at includes SESSION_EXPIRY_BUFFER; still OK as sched proxy
                ends_at = int(exp.replace(tzinfo=timezone.utc).timestamp())
            daylock = self._daylock_prorata_mor(
                stake_mor, opened_at, ends_at, closed_at
            )
            source = "prorata"

        return max(0.0, float(daylock or 0.0)), stake_mor, source

    async def _count_daylock_on_close(
        self,
        session: Any,
        daylock: float,
        stake_mor: float,
        source: str,
    ) -> None:
        """Add a recorded daylock to today's premium counter (premium models only)."""
        is_premium = self._is_premium_model(session.model_id)
        budget = float(settings.SESSION_PREMIUM_DAILY_BUDGET_MOR or 0)
        if is_premium and budget > 0 and daylock > 0:
            await self._add_premium_daylock_spent(daylock)

        logger.info(
            "Recorded session daylock on close",
            session_id=session.id,
            model_id=session.model_id,
            stake_mor=round(stake_mor, 6),
            daylock_mor=round(daylock, 6),
            meter_source=source,
            premium=is_premium,
            event_type="daylock_recorded",
        )

    # =========================================================================
    # EXPENSIVE-MODEL TIER
    # =========================================================================

    async def _get_model_max_price_per_second(self, model_id: str) -> Optional[float]:
        """Highest rated-bid price for a model in MOR/sec, or None on failure.

        The MAX (not min) matters: sessions can fail over between the model's
        providers, so the stake exposure is bounded by the priciest peer, not
        the cheapest. A cheap underbidder must not demote a model whose other
        bids are premium-priced.

        Best-effort: never raises. A price lookup must never block (or fail) a
        session open — callers treat None as "not expensive" and fall back to
        the global session settings. Bid PricePerSecond is in wei (1e18 = 1 MOR).
        """
        try:
            response = await proxy_router_service.getRatedBids(model_id)
            result = response.json()
            if isinstance(result, dict):
                bids = result.get("bids", []) or []
            elif isinstance(result, list):
                bids = result
            else:
                bids = []

            prices: List[float] = []
            for bid in bids:
                if not isinstance(bid, dict):
                    continue
                # /bids/rated wraps each entry as {"ID":..., "Bid": {...,
                # "PricePerSecond": ...}, "Score": ...}. Read the nested Bid,
                # falling back to the flat shape for robustness.
                inner = bid.get("Bid") if isinstance(bid.get("Bid"), dict) else bid
                pps = inner.get("PricePerSecond")
                if pps is None:
                    continue
                try:
                    prices.append(int(str(pps)) / 1e18)
                except (ValueError, TypeError):
                    continue

            return max(prices) if prices else None
        except Exception as e:
            logger.warning("Rated-bid price lookup failed; treating model as non-expensive",
                           model_id=model_id,
                           error=str(e),
                           event_type="expensive_tier_price_lookup_error")
            return None

    async def _is_expensive_model(self, model_id: str) -> bool:
        """True if ANY of the model's rated bids is >= the expensive cutoff,
        i.e. max(bid.PricePerSecond) >= cutoff.

        Returns False when the tier is disabled (cutoff <= 0) or the price
        cannot be determined. Result is cached per model for a short TTL so the
        on-chain bid read is not repeated on every open / automation tick.
        """
        cutoff = settings.SESSION_EXPENSIVE_CUTOFF_MOR_PER_SECOND
        if cutoff <= 0:
            return False

        cached = self._expensive_tier_cache.get(model_id)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]

        price = await self._get_model_max_price_per_second(model_id)
        is_expensive = price is not None and price >= cutoff
        self._expensive_tier_cache[model_id] = (
            time.monotonic() + self._expensive_tier_cache_ttl,
            is_expensive,
        )
        return is_expensive

    # =========================================================================
    # ADAPTIVE ON-CHAIN WALLET THROTTLE
    # =========================================================================

    def _is_throttled(self) -> bool:
        """True while the wallet is in its post-nonce-conflict cooldown window."""
        return time.monotonic() < self._throttle_until

    def _engage_throttle(self) -> None:
        """(Re)open the THROTTLED window; sustained conflicts keep sliding it."""
        self._throttle_until = time.monotonic() + self._throttle_cooldown

    async def _run_onchain(
        self,
        op_factory: Callable[[], Awaitable[Any]],
        *,
        op_name: str,
        op_logger,
    ) -> Any:
        """
        Run a single on-chain wallet op (open/close) with adaptive throttling.

        The consumer wallet has no nonce lock in the C-Node, so a simultaneous
        burst collides on nonce while normal/staggered load is fine. Therefore:

        - Happy path (not throttled): run the op directly, fully concurrent.
        - While throttled: acquire the wallet lock so the burst drains in nonce
          order.
        - On a nonce conflict (not yet throttled): open the THROTTLED window so
          subsequent ops serialize, then retry THIS op once under the lock (a
          serialized retry lands on a fresh, uncontended nonce).

        op_factory must build a fresh awaitable on each call (it may be retried).
        Only the on-chain call belongs inside op_factory — never a DB connection,
        so a throttled queue can grow without pinning the DB pool.
        """
        if self._is_throttled():
            async with self._wallet_lock:
                return await op_factory()

        try:
            return await op_factory()
        except proxy_router_service.ProxyRouterServiceError as e:
            if not proxy_router_service.is_nonce_error(str(e)):
                raise
            # Burst detected: throttle subsequent ops and retry this one once,
            # serialized, after a brief jittered settle so the prior tx registers.
            self._engage_throttle()
            op_logger.warning(
                "On-chain nonce conflict; throttling wallet and retrying serialized",
                op=op_name,
                cooldown_s=self._throttle_cooldown,
                event_type="onchain_nonce_throttle",
            )
            await asyncio.sleep(0.2 + random.random() * 0.3)
            async with self._wallet_lock:
                return await op_factory()

    # =========================================================================
    # REQUEST PATH: Route requests to sessions
    # =========================================================================
    
    async def route_request(
        self,
        user_id: int,
        requested_model: Optional[str] = None,
        model_type: str = "LLM",
        omit_provider: Optional[str] = None,
        before_open: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> str:
        """
        Route an authorized request to an appropriate session.

        Main entry point for the request path. Sessions are shared across
        users - user_id is only used for private key lookup when opening a new
        session.

        Manages its own short-lived DB connections and holds NO DB connection
        while waiting on the wallet lock / the slow on-chain openSession call.
        This means any number of concurrent requests can queue for an open
        without pinning the DB pool (the wallet lock itself is the queue).

        Args:
            omit_provider: Provider address (0x hex) to avoid — set by
                failover after a prompt failure. Idle sessions on that
                provider are skipped and a newly opened session excludes it
                from the proxy-router's bid selection.
            before_open: Awaited only when this request has to open a new
                session (no idle one to claim), after the soft-cap / MOR
                low-water / premium-budget gates pass and before the on-chain
                open. Billing uses it to hold the session start fee. If it
                raises, no session is opened and the exception propagates.
                Never awaited when an idle session is reused.

        Returns:
            str: Session ID to use for the request

        Raises:
            NoSessionAvailableError: If no session could be acquired
            SessionOpenError: If session opening failed
            SessionPoolBusyError: If OPEN soft cap is reached with no idle session
            SessionMorReservedError: If non-warm open is blocked by MOR low-water mark
        """
        route_logger = logger.bind(
            user_id=user_id,
            requested_model=requested_model,
            model_type=model_type,
            omit_provider=omit_provider,
        )

        # Resolve model to blockchain ID (aliases + allowlist enforced in router)
        model_id = await model_router.get_target_model(requested_model, type=model_type)
        route_logger = route_logger.bind(model_id=model_id)

        route_logger.info("Routing request to session",
                         event_type="route_request_start")

        # Defense in depth for automation / direct open paths; also blocks
        # idle claim of leftover sessions after an allowlist shrink.
        await self._ensure_allowlist_allows_open(model_id)

        # Standard-lane max-bid PPS gate runs before idle claim so leftover
        # over-gate sessions are not reused after the gate is enabled.
        await self._ensure_max_bid_pps_allows_open(model_id)

        # FAST PATH (lock-free): atomically claim an idle OPEN session for this
        # model with a single UPDATE ... FOR UPDATE SKIP LOCKED on its own
        # short-lived connection. The DB row lock (not an in-process lock) hands
        # a session to exactly one request, correct across replicas, and the
        # connection is released immediately (never held across the open below).
        async with get_db() as db:
            claimed_id = await self._claim_idle_session(db, model_id, omit_provider=omit_provider)
        if claimed_id is not None:
            route_logger.info("Routed to idle session (atomic claim)",
                             session_id=claimed_id,
                             event_type="route_to_unutilized")
            return claimed_id

        # OPEN PATH: no idle session -> open a new paid on-chain session, unless
        # soft-capped (429), MOR low-water / PPS / premium budget (503). Checks
        # run before the wallet-serialized open so we don't burn a nonce on a
        # session we refuse to keep. The session is created already assigned
        # (active_requests=1), so it is never momentarily visible as idle
        # between insert and use.
        await self._ensure_soft_cap_allows_open(model_id)
        await self._ensure_mor_low_water_allows_open(model_id)
        await self._ensure_premium_budget_allows_open(model_id)

        route_logger.info("No idle session for model, opening a new one",
                         event_type="no_idle_session")
        if before_open is not None:
            await before_open()
        return await self._open_session_for_model(
            model_id=model_id,
            model_name=requested_model,
            model_type=model_type,
            user_id=user_id,
            initial_active_requests=1,
            omit_provider=omit_provider,
        )

    async def release_session(self, db: AsyncSession, session_id: str) -> None:
        """
        Release a session after request completion.
        
        Decrements active_requests counter atomically.
        
        Args:
            db: Database session
            session_id: Session ID to release
        """
        release_logger = logger.bind(session_id=session_id)
        
        try:
            # Atomic decrement of active_requests (never go below 0)
            await db.execute(
                update(RoutedSession)
                .where(
                    RoutedSession.id == session_id,
                    RoutedSession.active_requests > 0
                )
                .values(
                    active_requests=RoutedSession.active_requests - 1,
                    updated_at=datetime.now(timezone.utc).replace(tzinfo=None)
                )
            )
            await db.commit()
            
            release_logger.debug("Session released",
                               event_type="session_released")
            
        except Exception as e:
            release_logger.error("Error releasing session",
                               error=str(e),
                               event_type="session_release_error",
                               exc_info=True)
            await db.rollback()
    
    async def invalidate_session(
        self,
        db: AsyncSession,
        session_id: str,
        reason: str,
        state: SessionState = SessionState.FAILED,
    ) -> bool:
        """
        Mark a session FAILED (provider failover) or EXPIRED (session
        renewal) so it is never routed to again, and close it on the proxy
        router in the background (best-effort).

        Marking matters in both cases: the row's DB expires_at can lie in
        the future (on-chain endsAt may pass earlier), so a released-only
        row would keep being re-picked by route_request.

        Unlike _close_session this works while the session is still
        utilized (the failing request itself holds an assignment) and never
        blocks the caller on the on-chain close transaction.

        Returns True if this call transitioned the session out of OPEN.
        """
        invalidate_logger = logger.bind(session_id=session_id, target_state=state.value)
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        try:
            result = await db.execute(
                update(RoutedSession)
                .where(
                    RoutedSession.id == session_id,
                    RoutedSession.state == SessionState.OPEN.value,
                )
                .values(
                    state=state.value,
                    error_reason=f"recovery: {reason}"[:500],
                    updated_at=now,
                )
            )
            await db.commit()
        except Exception as e:
            invalidate_logger.error("Error invalidating session",
                                    error=str(e),
                                    event_type="session_invalidate_error",
                                    exc_info=True)
            await db.rollback()
            return False

        transitioned = (getattr(result, "rowcount", 0) or 0) > 0
        if transitioned:
            invalidate_logger.warning("Session invalidated after prompt failure",
                                      reason=reason,
                                      event_type="session_invalidated")
            # Close on-chain in the background: close needs a (possibly
            # failing) provider-report RPC plus a blockchain tx — too slow
            # to block the user's retry on. closeSession tolerates
            # already-closed sessions. Daylock is metered after close lands.
            task = asyncio.create_task(self._close_invalidated_session(session_id))
            self._background_close_tasks.add(task)
            task.add_done_callback(self._background_close_tasks.discard)
        return transitioned

    async def _close_invalidated_session(self, session_id: str) -> None:
        """Best-effort proxy-router close for an invalidated session."""
        close_result = None
        try:
            # Same wallet/nonce sequence as opens -> route through the adaptive
            # throttle so a storm's closes don't collide with its opens.
            close_result = await self._run_onchain(
                lambda: proxy_router_service.closeSession(session_id),
                op_name="closeSession",
                op_logger=logger,
            )
            logger.info("Invalidated session closed on proxy router",
                        session_id=session_id,
                        event_type="invalidated_session_closed")
        except Exception as e:
            # The proxy-router's SessionExpiryHandler will close it after
            # EndsAt anyway; losing this close only delays stake recovery.
            # Still try to meter below if the chain already shows ClosedAt.
            logger.warning("Best-effort close of invalidated session failed",
                           session_id=session_id,
                           error=str(e),
                           event_type="invalidated_session_close_error")

        try:
            async with get_db() as db:
                row = await db.execute(
                    select(RoutedSession).where(RoutedSession.id == session_id)
                )
                session_row = row.scalar_one_or_none()
                if session_row is not None:
                    await self._record_daylock_on_close(
                        session_row, close_result=close_result
                    )
                    await db.commit()
        except Exception as e:
            logger.warning(
                "Daylock meter on invalidate close failed",
                session_id=session_id,
                error=str(e),
                event_type="daylock_invalidate_meter_error",
            )

    @asynccontextmanager
    async def session_context(
        self,
        user_id: int,
        requested_model: Optional[str] = None,
        model_type: str = "LLM"
    ):
        """
        Context manager for session routing with automatic release.
        
        Usage:
            async with session_routing_service.session_context(user_id, model) as session_id:
                # Use session_id for request
                ...
            # Session automatically released on exit
        """
        session_id = await self.route_request(
            user_id, requested_model, model_type
        )

        try:
            yield session_id
        finally:
            async with get_db() as db:
                await self.release_session(db, session_id)
    
    # =========================================================================
    # SESSION LIFECYCLE: Open and close sessions
    # =========================================================================
    
    @staticmethod
    def _parse_onchain_ends_at(status: Any) -> Optional[int]:
        """Extract the on-chain endsAt (unix seconds) from a getSessionStatus body.

        The C-Node serialises its Session struct with Go field names (no json
        tags), so the field is ``EndsAt`` nested under ``session``. Accept a few
        shapes/casings defensively and return None if absent/invalid so callers
        can fall back rather than raise.
        """
        if not isinstance(status, dict):
            return None
        session = status.get("session") or status.get("Session") or status
        if not isinstance(session, dict):
            return None
        raw = session.get("EndsAt", session.get("endsAt"))
        if raw is None:
            return None
        try:
            ends_at = int(raw)
        except (TypeError, ValueError):
            return None
        return ends_at if ends_at > 0 else None

    @staticmethod
    def _parse_provider_address(status: Any) -> Optional[str]:
        """Extract the provider address (0x hex) from a getSessionStatus body.

        Same defensive shape handling as _parse_onchain_ends_at. Returns None
        when absent/invalid — provider tracking is best-effort and must never
        block a session open.
        """
        if not isinstance(status, dict):
            return None
        session = status.get("session") or status.get("Session") or status
        if not isinstance(session, dict):
            return None
        raw = session.get("Provider", session.get("provider"))
        if not isinstance(raw, str):
            return None
        raw = raw.strip()
        if len(raw) == 42 and raw.startswith("0x"):
            return raw
        return None

    async def _fetch_session_status(self, session_id: str, open_logger) -> Optional[Any]:
        """Best-effort read of the freshly-opened session's on-chain status."""
        try:
            return await proxy_router_service.getSessionStatus(session_id)
        except Exception as e:
            open_logger.warning(
                "Could not read session status from proxy router",
                error=str(e),
                event_type="expires_at_read_error",
            )
            return None

    def _resolve_expires_at(
        self, status: Any, fallback: datetime, open_logger
    ) -> datetime:
        """Return expires_at anchored to the on-chain endsAt (+ configured buffer).

        Parses the session's on-chain endsAt from ``status`` and adds
        SESSION_EXPIRY_BUFFER_SECONDS so the cleanup sweep does not close a
        few seconds BEFORE endsAt when a session rides to natural expiry.
        Best-effort: any failure returns ``fallback`` (the call-start
        estimate) so a session open is never blocked on this read.
        """
        ends_at = self._parse_onchain_ends_at(status)

        if ends_at is None:
            open_logger.warning(
                "on-chain endsAt missing/invalid; using estimated expiry",
                event_type="expires_at_missing",
            )
            return fallback

        expires_at = datetime.fromtimestamp(ends_at, tz=timezone.utc).replace(
            tzinfo=None
        ) + timedelta(seconds=settings.SESSION_EXPIRY_BUFFER_SECONDS)
        open_logger.info(
            "Anchored expires_at to on-chain endsAt",
            onchain_ends_at=ends_at,
            buffer_seconds=settings.SESSION_EXPIRY_BUFFER_SECONDS,
            event_type="expires_at_onchain",
        )
        return expires_at

    async def _open_session_for_model(
        self,
        model_id: str,
        model_name: Optional[str] = None,
        model_type: str = "LLM",
        user_id: Optional[int] = None,
        initial_active_requests: int = 0,
        omit_provider: Optional[str] = None,
    ) -> str:
        """
        Open a new on-chain session for a model and persist its row.

        Sessions are shared across users. The user_id is only used for private
        key lookup when calling the proxy router.

        Holds NO DB connection while it waits on the wallet lock / the slow
        on-chain openSession call - the row insert uses its own short-lived
        connection afterwards. This lets any number of concurrent openers queue
        on the wallet lock without pinning the DB pool.

        DB row is only created after a successful open (no OPENING state).

        Args:
            model_id: Blockchain model ID (hex string)
            model_name: Human-readable model name
            model_type: Type of model
            user_id: Optional user ID for private key lookup (uses fallback if not provided)
            initial_active_requests: active_requests to create the row with. The
                request path passes 1 so the session is created already assigned
                to its caller (never momentarily idle / claimable by another
                request between insert and use); the automation path passes 0 to
                create an idle, pre-warmed session.
            omit_provider: Optional provider to seed the omit set (chat HA
                failover). Open-time capacity walk accumulates further
                providers into that set so we never ping-pong within one open.

        Returns:
            str: The blockchain session id of the newly opened session.

        Raises:
            SessionOpenError: If session opening fails
            SessionPoolBusyError: If OPEN soft cap is reached
            SessionMorReservedError: If non-warm open is blocked by MOR low-water
        """
        open_logger = logger.bind(
            model_id=model_id,
            model_name=model_name
        )

        open_logger.info("Opening new session for model",
                        event_type="session_open_start")

        # Soft-cap + lane gates (request path also checks before calling here;
        # automation / preferred scale-up enters directly). Cap/watermark/
        # PPS/budget 0 = disabled for that gate. Warm skips LWM + PPS; premium
        # skips PPS but is limited by daily daylock budget. Empty allowlist
        # disables curated-catalog refusal. Stake fuse runs on the chosen bid
        # immediately before open (all lanes).
        await self._ensure_allowlist_allows_open(model_id)
        await self._ensure_soft_cap_allows_open(model_id)
        await self._ensure_mor_low_water_allows_open(model_id)
        await self._ensure_max_bid_pps_allows_open(model_id)
        await self._ensure_premium_budget_allows_open(model_id)

        # Expensive models open with a shorter duration so the amplified
        # on-chain stake pulled per session stays small (more concurrent
        # premium sessions before the shared wallet is exhausted). Best-effort:
        # if the tier is disabled or the price can't be read, use the global
        # default duration.
        is_expensive = await self._is_expensive_model(model_id)
        session_duration = self._session_duration_for_open(is_expensive)
        # Frozen cheapest-first candidate list (healthy + under stake fuse).
        # Walk with an accumulating omit set so capacity failures never
        # ping-pong A↔B within one open; cool-off spans subsequent opens.
        candidates = await self._list_bids_under_fuse(
            model_id=model_id,
            session_duration=session_duration,
            omit_provider=omit_provider,
        )
        open_logger = open_logger.bind(
            expensive_tier=is_expensive,
            session_duration=session_duration,
            candidate_count=len(candidates),
        )

        endpoint = "/v1/chat/completions"
        if model_type == "EMBEDDINGS":
            endpoint = "/v1/embeddings"
        elif model_type == "AUTOMATION":
            endpoint = ""

        session_id, _ = await self._open_bid_walk(
            model_id=model_id,
            model_name=model_name,
            candidates=candidates,
            endpoint=endpoint,
            initial_active_requests=initial_active_requests,
            open_logger=open_logger,
            user_id=user_id,
            omit_provider=omit_provider,
            session_duration=session_duration,
        )
        return session_id

    async def _open_bid_walk(
        self,
        *,
        model_id: str,
        model_name: Optional[str],
        candidates: List[Dict[str, Any]],
        endpoint: str,
        initial_active_requests: int,
        open_logger,
        user_id: Optional[int] = None,
        omit_provider: Optional[str] = None,
        session_duration: Optional[int] = None,
        expiry_fallback_after_open: bool = False,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Open a session on the first candidate bid that takes one, then persist its row.

        Shared by the chat open (_open_session_for_model) and the video open
        (open_session_for_quote). Candidates are walked in the given order
        with an accumulating omit set, the per-provider open cool-off (per
        replica for chat; shared in Redis for VIDEO_JOBS_ENDPOINT), at most
        SESSION_OPEN_BID_WALK_MAX_ATTEMPTS opens, and the adaptive wallet
        throttle. Only capacity/unreachable failures move to the next peer.

        Each candidate needs ``bid_id`` and ``stake_mor``, and may carry
        ``provider``. It is opened for ``session_duration`` when given, else
        for its own ``session_duration``.

        Holds NO DB connection across the on-chain open; the row is inserted
        on its own short-lived connection afterwards, with
        ``initial_active_requests`` and ``endpoint``.

        expires_at is the on-chain endsAt + SESSION_EXPIRY_BUFFER_SECONDS.
        When the status read fails it falls back to the walk start + duration
        (chat), or, with ``expiry_fallback_after_open``, to the time the open
        returned + duration + SESSION_EXPIRY_BUFFER_SECONDS: an upper bound on
        endsAt, so expiry cleanup never closes the session before endsAt.

        Returns:
            (session_id, chosen candidate)

        Raises:
            SessionOpenError: If no candidate opened
        """
        # Fallback ONLY. The authoritative expiry is the actual on-chain endsAt,
        # read back after the open (see below). This call-start estimate is used
        # solely if that read fails, because it is systematically too short: it
        # ignores how long the open tx takes to mine, so the on-chain
        # openedAt (== mine time) is later and the true endsAt is later still.
        # Closing at this estimate can land a few seconds BEFORE endsAt under
        # load. Prefer the on-chain endsAt below when available.
        walk_started_at = datetime.now(timezone.utc).replace(tzinfo=None)

        omitted: Set[str] = set()
        if omit_provider:
            omitted.add(omit_provider.strip().lower())
        max_attempts = max(
            1, int(getattr(settings, "SESSION_OPEN_BID_WALK_MAX_ATTEMPTS", 3) or 3)
        )
        attempts = 0
        last_proxy_error: Optional[BaseException] = None
        skipped_cooldown = 0
        video = endpoint == VIDEO_JOBS_ENDPOINT

        for chosen_bid in candidates:
            provider = (chosen_bid.get("provider") or "").strip()
            provider_l = provider.lower()
            if provider_l and provider_l in omitted:
                continue
            cooling = (
                await self.video_bid_on_cooldown(model_id, provider)
                if video
                else self._provider_on_open_cooldown(model_id, provider)
            )
            if cooling:
                skipped_cooldown += 1
                continue
            if attempts >= max_attempts:
                break

            attempts += 1
            bid_id = str(chosen_bid["bid_id"])
            duration = int(
                session_duration
                if session_duration is not None
                else chosen_bid["session_duration"]
            )
            estimated_expires_at = walk_started_at + timedelta(seconds=duration)
            bid_logger = open_logger.bind(
                bid_id=bid_id,
                provider=provider or None,
                session_duration=duration,
                selected_stake_mor=round(float(chosen_bid["stake_mor"]), 6),
                walk_attempt=attempts,
                walk_max_attempts=max_attempts,
            )
            try:
                # Open the specific cheapest-under-fuse bid (not model-level open,
                # which ranks by proxy score and can pick an expensive peer).
                bid_logger.info(
                    "Calling proxy router to open session by bid",
                    user_id=user_id,
                    event_type="proxy_open_session_start",
                )

                # Adaptive throttle: open concurrently on the happy path; serialize
                # on the wallet lock only while throttled (after a nonce conflict).
                # No DB connection is held across this call (the row insert below
                # uses its own short-lived session), so a throttled queue can grow
                # without exhausting the DB pool.
                response = await self._run_onchain(
                    lambda bid=bid_id, seconds=duration: proxy_router_service.openSessionByBid(
                        bid_id=bid,
                        session_duration=seconds,
                    ),
                    op_name="openSessionByBid",
                    op_logger=bid_logger,
                )
                if expiry_fallback_after_open:
                    # The open tx is mined by now, so openedAt <= now and
                    # endsAt <= now + duration.
                    estimated_expires_at = datetime.now(timezone.utc).replace(
                        tzinfo=None
                    ) + timedelta(
                        seconds=duration + settings.SESSION_EXPIRY_BUFFER_SECONDS
                    )

                blockchain_session_id = response.get("sessionID")

                if not blockchain_session_id:
                    raise SessionOpenError(
                        "No session ID returned from proxy router",
                        model_id=model_id,
                    )

                # Read the session's on-chain status once and use it for both the
                # authoritative expiry and the provider address. Best-effort: any
                # failure falls back to the call-start expiry estimate and a NULL
                # provider, so an open is never blocked on this read.
                status = await self._fetch_session_status(
                    blockchain_session_id, bid_logger
                )

                # Anchor expires_at to the REAL on-chain endsAt (+ small buffer) so
                # natural-expiry cleanup does not close a few seconds early.
                expires_at = self._resolve_expires_at(
                    status, estimated_expires_at, bid_logger
                )

                # Provider serving this session — lets failover exclude it later
                # (omitProvider) instead of possibly reopening on the same
                # impaired provider.
                provider_address = self._parse_provider_address(status)
                stake_mor = self._parse_session_stake_mor(status)

                # Create session record only after successful open
                now = datetime.now(timezone.utc).replace(tzinfo=None)

                # Persist on a fresh short-lived connection. Create the row already
                # assigned (active_requests=initial_active_requests) so a request-path
                # session (1) is never visible as idle - and thus claimable by a
                # concurrent request via _claim_idle_session - between insert and use.
                async with get_db() as db:
                    session = RoutedSession(
                        id=blockchain_session_id,
                        model_id=model_id,
                        model_name=model_name,
                        state=SessionState.OPEN,
                        expires_at=expires_at,
                        active_requests=initial_active_requests,
                        created_at=now,
                        updated_at=now,
                        endpoint=endpoint,
                        provider_address=provider_address,
                        stake_mor=stake_mor,
                    )
                    db.add(session)
                    await db.commit()

                bid_logger.info(
                    "Session opened successfully",
                    session_id=blockchain_session_id,
                    event_type="session_opened",
                )
                return blockchain_session_id, chosen_bid

            except SessionOpenError:
                # Domain error after a successful proxy response (e.g. missing
                # session id) — not a peer-capacity case; do not walk further.
                raise
            except proxy_router_service.ProxyRouterServiceError as e:
                last_proxy_error = e
                bid_logger.error(
                    "Proxy router error opening session",
                    error=str(e),
                    event_type="session_open_proxy_error",
                )
                if not self._is_open_bid_walk_retryable(e):
                    raise SessionOpenError(
                        f"Failed to open session: {e.message}",
                        model_id=model_id,
                    ) from e
                if provider_l:
                    omitted.add(provider_l)
                if video:
                    await self._mark_video_bid_cooldown(model_id, provider)
                else:
                    self._mark_provider_open_cooldown(model_id, provider)
                bid_logger.warning(
                    "Open bid walk: capacity/unreachable; trying next peer",
                    omitted_providers=sorted(omitted),
                    event_type="session_open_bid_walk_retry",
                )
                continue
            except Exception as e:
                open_logger.error(
                    "Error opening session",
                    error=str(e),
                    event_type="session_open_error",
                    exc_info=True,
                )
                raise SessionOpenError(
                    f"Failed to open session: {str(e)}",
                    model_id=model_id,
                ) from e

        if attempts == 0 and skipped_cooldown:
            open_logger.warning(
                "All open candidates on short cool-off after capacity failures",
                skipped_cooldown=skipped_cooldown,
                event_type="session_open_bid_walk_cooled",
            )
            raise SessionOpenError(
                "No provider capacity available for model right now",
                model_id=model_id,
            )

        if last_proxy_error is not None:
            open_logger.error(
                "Open bid walk exhausted without a session",
                attempts=attempts,
                omitted_providers=sorted(omitted),
                event_type="session_open_bid_walk_exhausted",
            )
            raise SessionOpenError(
                f"Failed to open session: {getattr(last_proxy_error, 'message', str(last_proxy_error))}",
                model_id=model_id,
            ) from last_proxy_error

        raise SessionOpenError(
            "No rated bids available for model",
            model_id=model_id,
        )

    async def open_session_for_quote(
        self,
        *,
        model_id: str,
        model_name: Optional[str],
        candidates: List[Dict[str, Any]],
        user_id: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Open a session for one video clip on the first quoted bid that takes it.

        ``candidates`` are POST v1/video/quote entries the caller already
        filtered (no error, healthy bid) and ordered (cheapest first). They are
        walked in that order, each opened for its own ``session_seconds``.

        Gates as chat: allowlist, soft cap, MOR low-water, premium budget, and
        the stake fuse on each entry's own session. The max-bid PPS gate is
        skipped: it is calibrated for LLM prices.

        The row is created assigned (active_requests=1) with endpoint
        VIDEO_JOBS_ENDPOINT, so idle claim and automation never pick it. The
        caller closes it with close_session_now once the clip is terminal,
        never on a client disconnect or timeout.

        Returns:
            (session_id, chosen): chosen is the candidate as given, plus
            ``pps`` (MOR/s), ``stake_mor`` and ``session_duration``.

        Raises:
            SessionAllowlistError, SessionPoolBusyError, SessionMorReservedError,
            SessionPremiumBudgetError, SessionStakeFuseError, SessionOpenError
        """
        open_logger = logger.bind(
            model_id=model_id,
            model_name=model_name,
            endpoint=VIDEO_JOBS_ENDPOINT,
        )
        open_logger.info("Opening session for video quote",
                         quoted_count=len(candidates),
                         event_type="video_session_open_start")

        await self._ensure_allowlist_allows_open(model_id)
        await self._ensure_soft_cap_allows_open(model_id)
        await self._ensure_mor_low_water_allows_open(model_id)
        await self._ensure_premium_budget_allows_open(model_id)

        under = self._quote_candidates_under_fuse(model_id, candidates)
        open_logger = open_logger.bind(candidate_count=len(under))

        return await self._open_bid_walk(
            model_id=model_id,
            model_name=model_name,
            candidates=under,
            endpoint=VIDEO_JOBS_ENDPOINT,
            initial_active_requests=1,
            open_logger=open_logger,
            user_id=user_id,
            expiry_fallback_after_open=True,
        )

    async def close_session_now(self, session_id: str, reason: str = "") -> bool:
        """
        Close one session now, whatever its active_requests (video clip sessions).

        Claims the row atomically (OPEN -> CLOSING, active_requests=0) so the
        GET refresh and the sweeper never close it twice. The claim stamps
        updated_at, and every later write of this call is fenced on that stamp
        (state CLOSING, updated_at unchanged): once another call has claimed
        the row again, this one writes nothing and answers False.

        Then it closes on chain through the adaptive throttle and reads the
        daylock, with no DB connection held and bounded by
        VIDEO_CLOSE_DEADLINE_SECONDS from the claim, marks the row CLOSED with
        that daylock, and only after the mark adds it to the premium counter
        and ends the open cool-off of the session's provider for its model
        (the provider has freed the slot).

        On an on-chain close error, the deadline, or a cancel mid-close, the
        row goes back to OPEN with active_requests=0 and error_reason set,
        so a later call tries again and expiry cleanup still closes it at
        expires_at. That is safe for a video session: idle claim and
        automation skip VIDEO_JOBS_ENDPOINT rows.

        An OPEN row within VIDEO_CLOSE_EXPIRY_MARGIN_SECONDS of expires_at is
        left to the expiry cleanup, which closes OPEN rows without a claim. A
        video row left CLOSING for VIDEO_CLOSE_ABANDONED_SECONDS (its closer
        died, or lost the row before writing the outcome) is claimed again,
        expired or not: its first closer is past its deadline by then, and a
        repeated close of a closed session answers already-closed.

        Returns:
            True when this call closed the session and marked its row CLOSED
            (an already-closed session on chain counts). False when the row was
            not claimed (closing, closed, expired, failed, unknown, or due for
            the expiry cleanup), when the on-chain close failed or ran past the
            deadline (the session may still be open), or when the row could not
            be marked CLOSED. get_session_state tells them apart.

        Raises:
            asyncio.CancelledError: cancelled; the row is back to OPEN.
        """
        close_logger = logger.bind(session_id=session_id, close_reason=reason or None)

        async with get_db() as db:
            # The claim time is taken once a connection is checked out: a slow
            # pool wait must not age the expiry guard past the expiry cleanup.
            await db.connection()
            started = time.monotonic()
            claimed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            abandoned_before = claimed_at - timedelta(seconds=VIDEO_CLOSE_ABANDONED_SECONDS)
            expiry_due = claimed_at + timedelta(seconds=VIDEO_CLOSE_EXPIRY_MARGIN_SECONDS)
            result = await db.execute(
                update(RoutedSession)
                .where(
                    RoutedSession.id == session_id,
                    or_(
                        and_(
                            RoutedSession.state == SessionState.OPEN.value,
                            RoutedSession.expires_at > expiry_due,
                        ),
                        and_(
                            RoutedSession.state == SessionState.CLOSING.value,
                            RoutedSession.endpoint == VIDEO_JOBS_ENDPOINT,
                            RoutedSession.updated_at < abandoned_before,
                        ),
                    ),
                )
                .values(
                    state=SessionState.CLOSING.value,
                    active_requests=0,
                    updated_at=claimed_at,
                )
                .returning(RoutedSession.id)
            )
            claimed_id = result.scalar_one_or_none()
            await db.commit()

        if claimed_id is None:
            close_logger.info("Session not OPEN, or left to the expiry cleanup; nothing to close",
                              event_type="session_close_now_skipped")
            return False

        close_logger.info("Closing session now",
                          event_type="session_close_start")
        try:
            session_row, metered = await asyncio.wait_for(
                self._close_now_on_chain(session_id, close_logger),
                timeout=VIDEO_CLOSE_DEADLINE_SECONDS - (time.monotonic() - started),
            )
        except asyncio.TimeoutError:
            close_logger.error("Session close ran past its deadline; left OPEN for a retry",
                               deadline_seconds=VIDEO_CLOSE_DEADLINE_SECONDS,
                               event_type="session_close_timeout")
            await self._reopen_closing_session(
                session_id, claimed_at, "Close failed: deadline passed", close_logger
            )
            return False
        except Exception as e:
            close_logger.error("Error closing session; left OPEN for a retry",
                               error=str(e),
                               event_type="session_close_error")
            await self._reopen_closing_session(
                session_id, claimed_at, f"Close failed: {str(e)}", close_logger
            )
            return False
        except BaseException:
            # Cancelled (shutdown, a sweeper close timeout): the close may or
            # may not have reached the chain. Back to OPEN, never stuck
            # CLOSING: a later call or the expiry cleanup finishes it.
            close_logger.warning("Session close interrupted; left OPEN for a retry",
                                 event_type="session_close_interrupted")
            await self._reopen_closing_session(
                session_id, claimed_at, "Close failed: interrupted", close_logger
            )
            raise

        # The session is closed on chain from here on. A failure to mark the
        # row is logged, not raised, and answers False: the row stays CLOSING
        # until it counts as abandoned, and a retry or the sweeper then claims
        # it again (the chain answers already-closed).
        values: Dict[str, Any] = {
            "state": SessionState.CLOSED.value,
            "updated_at": datetime.now(timezone.utc).replace(tzinfo=None),
        }
        if metered is not None:
            daylock, stake_mor, _ = metered
            values["daylock_mor"] = daylock
            if session_row.stake_mor is None and stake_mor > 0:
                values["stake_mor"] = stake_mor
        try:
            async with get_db() as db:
                result = await db.execute(
                    update(RoutedSession)
                    .where(*self._close_claim_fence(session_id, claimed_at))
                    .values(**values)
                    .returning(RoutedSession.id)
                )
                marked = result.scalar_one_or_none() is not None
                await db.commit()
        except Exception as e:
            close_logger.error("Session closed on chain but its row was not marked CLOSED",
                               error=str(e),
                               event_type="session_close_record_error")
            return False
        except BaseException:
            # Cancelled mid-mark: back to OPEN unless the mark landed (the
            # fence then matches nothing), so a retry records the close
            await self._reopen_closing_session(
                session_id, claimed_at, "Close failed: interrupted", close_logger
            )
            raise
        if not marked:
            close_logger.warning("Session row was claimed again mid-close; nothing recorded",
                                 event_type="session_close_claim_lost")
            return False

        if metered is not None:
            try:
                await self._count_daylock_on_close(session_row, *metered)
            except Exception as e:
                close_logger.warning("Daylock meter failed",
                                     error=str(e),
                                     event_type="daylock_meter_error")
        if session_row is not None and session_row.endpoint == VIDEO_JOBS_ENDPOINT:
            await self._clear_video_bid_cooldown(session_row.model_id, session_row.provider_address)
        close_logger.info("Session closed successfully",
                          event_type="session_closed")
        return True

    async def _close_now_on_chain(
        self, session_id: str, close_logger
    ) -> Tuple[Optional[RoutedSession], Optional[Tuple[float, float, str]]]:
        """close_session_now's bounded part: the on-chain close, then the
        daylock read. Writes nothing.

        Returns:
            (the row as read after the close or None, the daylock reading or
            None when there is nothing to meter)

        Raises:
            Whatever the on-chain close or the row read raised.
        """
        close_result = await self._run_onchain(
            lambda: proxy_router_service.closeSession(session_id),
            op_name="closeSession",
            op_logger=close_logger,
        )
        async with get_db() as db:
            row = await db.execute(
                select(RoutedSession).where(RoutedSession.id == session_id)
            )
            session_row = row.scalar_one_or_none()
        if session_row is None:
            return None, None
        try:
            return session_row, await self._read_daylock_on_close(
                session_row, close_result=close_result
            )
        except Exception as e:
            close_logger.warning("Daylock meter failed",
                                 error=str(e),
                                 event_type="daylock_meter_error")
            return session_row, None

    @staticmethod
    def _close_claim_fence(session_id: str, claimed_at: datetime) -> Tuple[Any, ...]:
        """WHERE of a close_session_now write: the row is still under that call's claim."""
        return (
            RoutedSession.id == session_id,
            RoutedSession.state == SessionState.CLOSING.value,
            RoutedSession.updated_at == claimed_at,
        )

    async def _reopen_closing_session(
        self, session_id: str, claimed_at: datetime, error_reason: str, close_logger
    ) -> None:
        """Best effort: put a row this call still holds (its claim) back to OPEN."""
        try:
            async with get_db() as db:
                result = await db.execute(
                    update(RoutedSession)
                    .where(*self._close_claim_fence(session_id, claimed_at))
                    .values(
                        state=SessionState.OPEN.value,
                        active_requests=0,
                        error_reason=error_reason[:500],
                        updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    )
                    .returning(RoutedSession.id)
                )
                reopened = result.scalar_one_or_none() is not None
                await db.commit()
        except Exception as db_error:
            close_logger.error("Could not reopen session row after close error",
                               error=str(db_error),
                               event_type="session_close_reopen_error")
            return
        if not reopened:
            close_logger.warning("Session row was claimed again mid-close; left as it is",
                                 event_type="session_close_claim_lost")

    async def list_abandoned_video_closes(self, limit: int) -> List[str]:
        """Video sessions left CLOSING for VIDEO_CLOSE_ABANDONED_SECONDS, oldest first.

        close_session_now claims each of them again. The video sweeper reaches
        through this the ones no video_jobs row retries (a submit that lost its
        row), which would otherwise stay CLOSING and count as premium holds.
        """
        abandoned_before = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=VIDEO_CLOSE_ABANDONED_SECONDS
        )
        async with get_db() as db:
            result = await db.execute(
                select(RoutedSession.id)
                .where(
                    RoutedSession.endpoint == VIDEO_JOBS_ENDPOINT,
                    RoutedSession.state == SessionState.CLOSING.value,
                    RoutedSession.updated_at < abandoned_before,
                )
                .order_by(RoutedSession.updated_at.asc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def get_session_state(self, session_id: str) -> Optional[str]:
        """The routed_sessions state of one session (SessionState value), or None when unknown."""
        async with get_db() as db:
            result = await db.execute(
                select(RoutedSession.state).where(RoutedSession.id == session_id)
            )
            state = result.scalar_one_or_none()
        if state is None:
            return None
        return state.value if isinstance(state, SessionState) else str(state)

    async def _close_session(
        self,
        db: AsyncSession,
        session: RoutedSession
    ) -> bool:
        """
        Close a session safely.
        
        Args:
            db: Database session
            session: Session to close
            
        Returns:
            bool: True if closed successfully
        """
        close_logger = logger.bind(session_id=session.id, model_id=session.model_id)
        
        # Safety check: don't close utilized sessions
        if session.is_utilized:
            close_logger.warning("Cannot close utilized session",
                               active_requests=session.active_requests,
                               event_type="close_utilized_session_rejected")
            return False
        
        # Mark as CLOSING
        session.state = SessionState.CLOSING
        session.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await db.commit()
        
        close_logger.info("Closing session",
                         event_type="session_close_start")
        
        try:
            # Close on-chain via the adaptive throttle (shared wallet/nonce
            # with every other on-chain session op on this replica).
            close_result = await self._run_onchain(
                lambda: proxy_router_service.closeSession(session.id),
                op_name="closeSession",
                op_logger=close_logger,
            )

            # Meter daylock after the close lands (receipt truth / pro-rata).
            await self._record_daylock_on_close(session, close_result=close_result)

            # Mark as CLOSED
            session.state = SessionState.CLOSED
            session.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await db.commit()
            
            close_logger.info("Session closed successfully",
                            event_type="session_closed")
            return True
            
        except proxy_router_service.ProxyRouterServiceError as e:
            # Mark as FAILED but leave the error reason
            session.state = SessionState.FAILED
            session.error_reason = f"Close failed: {str(e)}"
            session.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await db.commit()
            
            close_logger.error("Error closing session",
                             error=str(e),
                             event_type="session_close_error")
            return False
        
        except Exception as e:
            # Mark as FAILED
            session.state = SessionState.FAILED
            session.error_reason = f"Close failed: {str(e)}"
            session.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await db.commit()
            
            close_logger.error("Unexpected error closing session",
                             error=str(e),
                             event_type="session_close_unexpected_error",
                             exc_info=True)
            return False
    
    async def _claim_idle_session(
        self,
        db: AsyncSession,
        model_id: str,
        omit_provider: Optional[str] = None,
    ) -> Optional[str]:
        """
        Atomically claim one idle (active_requests == 0), OPEN, non-expired
        session for a model and increment its active_requests in a single round
        trip.

        Implemented as
            UPDATE routed_sessions SET active_requests = active_requests + 1
            WHERE id = (SELECT id ... FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id
        so that:
        - a given idle session is claimed by exactly one request, even across
          processes/replicas (the row lock, not an in-process asyncio.Lock,
          provides the mutual exclusion);
        - concurrent claimers SKIP each other's locked rows instead of blocking
          or double-assigning the same "unutilized" session (the old read-all +
          Python-pick + separate UPDATE could double-assign across replicas);
        - routing the common case costs one statement served by
          idx_routed_sessions_model_state, with no lock held across I/O.

        When ``omit_provider`` is set (failover), idle sessions known to belong
        to that provider are skipped so the retry doesn't land on a sibling
        session of the same impaired provider. Rows with an unknown (NULL)
        provider stay claimable — optimistic, matches pre-tracking behavior.

        Video clip sessions (endpoint VIDEO_JOBS_ENDPOINT) are never claimed:
        each belongs to its clip until close_session_now.

        Returns the claimed session id, or None when no idle session exists.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        stmt = text(
            """
            UPDATE routed_sessions
            SET active_requests = active_requests + 1,
                last_used_at = :now,
                updated_at = :now
            WHERE id = (
                SELECT id FROM routed_sessions
                WHERE model_id = :model_id
                  AND state = :open_state
                  AND active_requests = 0
                  AND expires_at > :now
                  AND endpoint IS DISTINCT FROM :video_endpoint
                  AND (
                        CAST(:omit_provider AS VARCHAR) IS NULL
                        OR provider_address IS NULL
                        OR lower(provider_address) != lower(:omit_provider)
                      )
                ORDER BY last_used_at ASC NULLS FIRST
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            RETURNING id
            """
        )
        try:
            result = await db.execute(
                stmt,
                {
                    "now": now,
                    "model_id": model_id,
                    "open_state": SessionState.OPEN.value,
                    "omit_provider": omit_provider,
                    "video_endpoint": VIDEO_JOBS_ENDPOINT,
                },
            )
            claimed_id = result.scalar_one_or_none()
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        return claimed_id

    # =========================================================================
    # QUERY HELPERS
    # =========================================================================
    
    async def _get_open_sessions_for_model(
        self,
        db: AsyncSession,
        model_id: str
    ) -> List[RoutedSession]:
        """Get all OPEN and non-expired sessions for a model."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        result = await db.execute(
            select(RoutedSession)
            .where(
                RoutedSession.model_id == model_id,
                RoutedSession.state == SessionState.OPEN,
                RoutedSession.expires_at > now  # Filter out expired sessions
            )
            .order_by(RoutedSession.last_used_at.asc().nullsfirst())
        )
        return list(result.scalars().all())
    
    async def _get_all_open_sessions(
        self,
        db: AsyncSession
    ) -> List[RoutedSession]:
        """Get all OPEN and non-expired sessions across all models."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        result = await db.execute(
            select(RoutedSession)
            .where(
                RoutedSession.state == SessionState.OPEN
            )
        )
        return list(result.scalars().all())
    
    async def _get_sessions_by_model(
        self,
        db: AsyncSession
    ) -> Dict[str, List[RoutedSession]]:
        """Get all OPEN sessions grouped by model_id."""
        sessions = await self._get_all_open_sessions(db)
        
        by_model: Dict[str, List[RoutedSession]] = {}
        for session in sessions:
            if session.model_id not in by_model:
                by_model[session.model_id] = []
            by_model[session.model_id].append(session)
        
        return by_model
    
    # =========================================================================
    # AUTOMATED ACTIVITY LOOP
    # =========================================================================
    
    async def start_automation_loop(self) -> None:
        """Start the automated activity loop."""
        if self._automation_task is not None:
            logger.warning("Automation loop already running",
                          event_type="automation_loop_already_running")
            return
        
        self._shutdown_event.clear()
        self._automation_task = asyncio.create_task(self._automation_loop())
        
        logger.info("Automation loop started",
                   interval_seconds=settings.SESSION_AUTOMATION_INTERVAL_SECONDS,
                   event_type="automation_loop_started")
    
    async def stop_automation_loop(self) -> None:
        """Stop the automated activity loop."""
        if self._automation_task is None:
            return
        
        self._shutdown_event.set()
        self._automation_task.cancel()
        
        try:
            await self._automation_task
        except asyncio.CancelledError:
            pass
        
        self._automation_task = None
        logger.info("Automation loop stopped",
                   event_type="automation_loop_stopped")
    
    async def _automation_loop(self) -> None:
        """
        Automated activity loop for session management.
        
        Runs periodically and applies scaling logic based on:
        - Preferred models: Keep at least one idle session, scale up if all utilized
        - Non-preferred models: Close idle sessions to free resources
        """
        auto_logger = logger.bind(component="automation_loop")
        
        auto_logger.info("Automation loop starting",
                        event_type="automation_loop_start")
        
        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(settings.SESSION_AUTOMATION_INTERVAL_SECONDS)
                
                if self._shutdown_event.is_set():
                    break
                
                auto_logger.debug("Running automation cycle",
                                event_type="automation_cycle_start")
                
                # Leader election: only one replica runs the scaling cycle per
                # tick. Without this, every replica's loop wakes on the same
                # shared state and can open/close duplicate paid blockchain
                # sessions (see efficiency audit H15/H16).
                async with advisory_xact_lock("session_automation") as is_leader:
                    if not is_leader:
                        auto_logger.debug(
                            "Skipping automation cycle - another replica holds the leader lock",
                            event_type="automation_cycle_skipped_not_leader")
                        continue
                    
                    async with get_db() as db:
                        await self._run_automation_cycle(db)
                
            except asyncio.CancelledError:
                break
            except Exception as e:
                auto_logger.error("Error in automation cycle",
                                error=str(e),
                                event_type="automation_cycle_error",
                                exc_info=True)
    
    async def _run_automation_cycle(self, db: AsyncSession) -> None:
        """
        Run one cycle of the automation loop.
        
        For each model with open sessions:
        - If preferred: ensure at least one idle, scale up if all utilized
        - If not preferred: close idle sessions
        """
        auto_logger = logger.bind(component="automation_cycle")
        
        preferred_models = self._get_preferred_models()
        sessions_by_model = await self._get_sessions_by_model(db)
        
        # Also check for expired sessions
        await self._cleanup_expired_sessions(db)
        
        # Process each model
        for model_id, sessions in sessions_by_model.items():
            is_preferred = model_id in preferred_models
            
            await self._process_model_sessions(
                db, model_id, sessions, is_preferred
            )
        
        # For preferred models with no sessions, open one
        for model_id in preferred_models:
            if model_id not in sessions_by_model:
                auto_logger.info("Preferred model has no sessions, opening one",
                               model_id=model_id,
                               event_type="preferred_model_open_session")
                
                try:
                    await self._open_session_for_model(
                        model_id=model_id,
                        model_name=None,
                        model_type="AUTOMATION",
                    )
                    auto_logger.info("Opened session for preferred model",
                                   model_id=model_id,
                                   event_type="preferred_model_session_opened")
                except SessionPoolBusyError as e:
                    auto_logger.info(
                        "Preferred model at soft cap; skipping bootstrap open",
                        model_id=model_id,
                        soft_cap=e.soft_cap,
                        open_count=e.open_count,
                        event_type="preferred_model_soft_cap",
                    )
                except Exception as e:
                    auto_logger.error("Failed to open session for preferred model",
                                    model_id=model_id,
                                    error=str(e),
                                    event_type="preferred_model_session_open_error")
    
    async def _process_model_sessions(
        self,
        db: AsyncSession,
        model_id: str,
        sessions: List[RoutedSession],
        is_preferred: bool
    ) -> None:
        """
        Process sessions for a model according to automation rules.
        
        Preferred model rules:
        - If all utilized -> open another session
        - If unutilized_count > 1 -> close one
        - If unutilized_count == 1 -> do nothing
        
        Non-preferred model rules:
        - If any unutilized -> close one

        Video clip sessions (endpoint VIDEO_JOBS_ENDPOINT) are left out: they
        close when their clip is terminal, and must not drive a scale-up.
        """
        sessions = [s for s in sessions if s.endpoint != VIDEO_JOBS_ENDPOINT]
        if not sessions:
            return

        process_logger = logger.bind(
            model_id=model_id,
            is_preferred=is_preferred,
            session_count=len(sessions)
        )
        
        # Separate utilized and unutilized
        utilized = [s for s in sessions if s.is_utilized]
        unutilized = [s for s in sessions if not s.is_utilized]
        
        # Filter unutilized by idle grace period. Expensive models use their own
        # grace (typically also short). Under SessionRouter day-lock, unused
        # stake returns on close; used (wall-clock) stipend is held until the
        # next UTC day — so prefer grace < duration and early-close idle
        # sessions. Falls back to the global grace when the tier is disabled
        # or the price is unknown.
        idle_grace_seconds = settings.SESSION_IDLE_GRACE_SECONDS
        if await self._is_expensive_model(model_id):
            idle_grace_seconds = settings.SESSION_EXPENSIVE_IDLE_GRACE_SECONDS
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        grace_threshold = now - timedelta(seconds=idle_grace_seconds)
        
        idle_long_enough = [
            s for s in unutilized
            if (s.last_used_at or s.created_at) < grace_threshold
        ]
        
        process_logger.debug("Model session status",
                           utilized_count=len(utilized),
                           unutilized_count=len(unutilized),
                           idle_long_enough=len(idle_long_enough),
                           event_type="model_session_status")
        
        if is_preferred:
            # Preferred model logic
            if len(unutilized) == 0:
                # All utilized - scale up by opening another session (soft-capped)
                process_logger.info("All sessions utilized for preferred model, opening another",
                                  event_type="preferred_all_utilized")
                try:
                    await self._open_session_for_model(
                        model_id=model_id,
                        model_name=None,
                        model_type="LLM",
                        user_id=0  # Use fallback private key
                    )
                    process_logger.info("Opened additional session for preferred model",
                                      model_id=model_id,
                                      event_type="preferred_model_scaled_up")
                except SessionPoolBusyError as e:
                    process_logger.info(
                        "Preferred model at soft cap; not scaling up",
                        model_id=model_id,
                        soft_cap=e.soft_cap,
                        open_count=e.open_count,
                        event_type="preferred_model_soft_cap",
                    )
                except Exception as e:
                    process_logger.error("Failed to open additional session for preferred model",
                                       model_id=model_id,
                                       error=str(e),
                                       event_type="preferred_model_scale_up_error")
            elif len(idle_long_enough) > 1:
                # More than one idle - close the most idle
                to_close = max(
                    idle_long_enough,
                    key=lambda s: (now - (s.last_used_at or s.created_at)).total_seconds()
                )
                process_logger.info("Closing excess idle session for preferred model",
                                  session_id=to_close.id,
                                  event_type="preferred_close_excess")
                await self._close_session(db, to_close)
        else:
            # Non-preferred model logic
            if idle_long_enough:
                # Close the most idle session
                to_close = max(
                    idle_long_enough,
                    key=lambda s: (now - (s.last_used_at or s.created_at)).total_seconds()
                )
                process_logger.info("Closing idle session for non-preferred model",
                                  session_id=to_close.id,
                                  event_type="non_preferred_close_idle")
                await self._close_session(db, to_close)
    
    async def _cleanup_expired_sessions(self, db: AsyncSession) -> None:
        """Mark expired sessions and attempt to close them.

        Video clip sessions too: close_session_now leaves an OPEN one near or
        past expires_at to this cleanup, so the two never close it together.
        A video session closed here ends its provider's open cool-off for the
        model, as close_session_now does; a failed close keeps it.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        
        result = await db.execute(
            select(RoutedSession)
            .where(
                RoutedSession.state == SessionState.OPEN,
                RoutedSession.expires_at < now
            )
        )
        expired_sessions = result.scalars().all()
        
        for session in expired_sessions:
            logger.info("Closing expired session",
                       session_id=session.id,
                       expired_at=session.expires_at.isoformat(),
                       event_type="closing_expired_session")

            # Mark as EXPIRED rather than going through the idle CLOSE flow.
            # Still close on-chain and meter daylock — full-duration expires
            # daylock ≈ stake (unused Transfer is 0).
            session.state = SessionState.EXPIRED
            session.updated_at = now

            close_result = None
            closed = False
            try:
                close_result = await self._run_onchain(
                    lambda sid=session.id: proxy_router_service.closeSession(sid),
                    op_name="closeSession",
                    op_logger=logger,
                )
                closed = True
            except Exception as e:
                # Proxy SessionExpiryHandler may already have closed it (or
                # will). Meter from getSessionStatus / pro-rata anyway so
                # EXPIRED rows are not left with daylock_mor=0.
                logger.warning("Error closing expired session on proxy",
                             session_id=session.id,
                             error=str(e),
                             event_type="expired_session_close_error")

            await self._record_daylock_on_close(
                session, close_result=close_result
            )
            if closed and session.endpoint == VIDEO_JOBS_ENDPOINT:
                await self._clear_video_bid_cooldown(session.model_id, session.provider_address)
        
        if expired_sessions:
            await db.commit()
            logger.info("Cleaned up expired sessions",
                       count=len(expired_sessions),
                       event_type="expired_sessions_cleaned")
    
    # =========================================================================
    # SESSION INFO
    # =========================================================================
    
    async def get_session_info(
        self,
        db: AsyncSession,
        session_id: str
    ) -> Optional[RoutedSession]:
        """Get information about a specific session."""
        result = await db.execute(
            select(RoutedSession).where(RoutedSession.id == session_id)
        )
        return result.scalar_one_or_none()
    
    async def get_model_sessions_summary(
        self,
        db: AsyncSession,
        model_id: str
    ) -> Dict[str, Any]:
        """Get a summary of sessions for a model."""
        sessions = await self._get_open_sessions_for_model(db, model_id)
        
        return {
            "model_id": model_id,
            "total_open": len(sessions),
            "utilized": len([s for s in sessions if s.is_utilized]),
            "unutilized": len([s for s in sessions if not s.is_utilized]),
            "total_active_requests": sum(s.active_requests for s in sessions),
            "sessions": [
                {
                    "id": s.id,
                    "state": s.state.value,
                    "active_requests": s.active_requests,
                    "last_used_at": s.last_used_at.isoformat() if s.last_used_at else None,
                    "expires_at": s.expires_at.isoformat()
                }
                for s in sessions
            ]
        }


# Singleton instance
session_routing_service = SessionRoutingService()

