"""
Billing service layer for credit operations.
Implements business logic for holds, finalization, voiding, staking refresh, and refunds.
"""
from typing import Optional, Tuple
from datetime import datetime, date, timedelta
from decimal import Decimal
import uuid

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from src.db.models import CreditLedger, CreditAccountBalance, LedgerStatus, LedgerEntryType
from src.crud import credits as credits_crud
from src.schemas.billing import (
    UsageHoldRequest, UsageHoldResponse, FixedHoldRequest,
    SessionOpenFeeResponse,
    UsageFinalizeRequest, UsageFinalizeResponse,
    UsageVoidRequest, UsageVoidResponse,
    RefundRequest, RefundResponse,
    BalanceResponse, PaidBalanceInfo, StakingBalanceInfo,
    StakingRefreshResponse,
)
from src.services.pricing import get_pricing_service, PricingService
from src.core.config import settings
from src.core.logging_config import get_core_logger

logger = get_core_logger()

# unit_type of a session start fee line on the ledger (units = 1 open)
SESSION_OPEN_UNIT_TYPE = "session_open"


def session_open_fee_entry_id(usage_entry_id: uuid.UUID) -> uuid.UUID:
    """The ledger entry ID of the session start fee that belongs to a usage hold."""
    return uuid.uuid5(usage_entry_id, SESSION_OPEN_UNIT_TYPE)


class BillingService:
    """
    Service layer for credit/billing operations.
    All methods requiring atomicity perform ledger + cache updates in a single transaction.
    
    Use billing_service.pricing for cost calculations:
        cost = await billing_service.pricing.calculate_cost(...)
        estimate = await billing_service.pricing.estimate_usage(...)
    """
    
    def __init__(self, pricing_service: Optional[PricingService] = None):
        """
        Initialize the billing service.
        
        Args:
            pricing_service: Optional pricing service instance. Defaults to global singleton.
        """
        self.pricing = pricing_service or get_pricing_service()
    
    # === Balance Operations ===
    
    async def get_balance(self, db: AsyncSession, user_id: int, client_ip: Optional[str] = None) -> BalanceResponse:
        """
        Get the current balance for an account.
        """
        balance = await credits_crud.get_or_create_balance(db, user_id, client_ip=client_ip)
        
        paid_info = PaidBalanceInfo(
            posted_balance=balance.paid_posted_balance or Decimal("0"),
            pending_holds=balance.paid_pending_holds or Decimal("0"),
            available=balance.paid_available,
        )
        
        staking_info = StakingBalanceInfo(
            daily_amount=balance.staking_daily_amount or Decimal("0"),
            refresh_date=balance.staking_refresh_date,
            available=balance.staking_available or Decimal("0"),
        )
        
        return BalanceResponse(
            paid=paid_info,
            staking=staking_info,
            total_available=balance.total_available,
            is_staker=balance.is_staker,
            allow_overage=balance.allow_overage,
            currency="USD",
        )
    
    async def reconcile_balance(self, db: AsyncSession, user_id: int) -> BalanceResponse:
        """
        Reconcile the cached balance against the ledger (source of truth).
        Fixes drift in paid_pending_holds caused by partial transaction failures.
        
        Returns the corrected balance.
        """
        balance = await credits_crud.reconcile_all_balances(db, user_id)
        
        paid_info = PaidBalanceInfo(
            posted_balance=balance.paid_posted_balance or Decimal("0"),
            pending_holds=balance.paid_pending_holds or Decimal("0"),
            available=balance.paid_available,
        )
        
        staking_info = StakingBalanceInfo(
            daily_amount=balance.staking_daily_amount or Decimal("0"),
            refresh_date=balance.staking_refresh_date,
            available=balance.staking_available or Decimal("0"),
        )
        
        return BalanceResponse(
            paid=paid_info,
            staking=staking_info,
            total_available=balance.total_available,
            is_staker=balance.is_staker,
            allow_overage=balance.allow_overage,
            currency="USD",
        )
    
    # === Staking Operations ===
    
    async def refresh_staking(
        self, 
        db: AsyncSession, 
        user_id: int
    ) -> StakingRefreshResponse:
        """
        Perform idempotent daily staking refresh.
        Only refreshes if not already refreshed today.
        """
        today = date.today()
        balance = await credits_crud.get_or_create_balance(db, user_id)
        
        # Check if already refreshed today
        if balance.staking_refresh_date == today:
            logger.info(
                "Staking already refreshed today",
                user_id=user_id,
                refresh_date=str(today),
            )
            return StakingRefreshResponse(
                credits_added=Decimal("0"),
                new_balance=StakingBalanceInfo(
                    daily_amount=balance.staking_daily_amount or Decimal("0"),
                    refresh_date=balance.staking_refresh_date,
                    available=balance.staking_available or Decimal("0"),
                ),
                already_refreshed=True,
                message="Staking already refreshed today",
            )
        
        # Create idempotency key for today's refresh
        idempotency_key = f"staking:{user_id}:{today.isoformat()}"
        
        # Check if ledger entry already exists (double-check idempotency)
        existing_entry = await credits_crud.get_ledger_entry_by_idempotency_key(db, idempotency_key)
        if existing_entry:
            logger.info(
                "Staking refresh ledger entry already exists",
                user_id=user_id,
                idempotency_key=idempotency_key,
            )
            return StakingRefreshResponse(
                credits_added=Decimal("0"),
                new_balance=StakingBalanceInfo(
                    daily_amount=balance.staking_daily_amount or Decimal("0"),
                    refresh_date=balance.staking_refresh_date,
                    available=balance.staking_available or Decimal("0"),
                ),
                already_refreshed=True,
                message="Staking already refreshed today",
            )
        
        # Perform refresh
        daily_amount = balance.staking_daily_amount or Decimal("0")
        
        # Create ledger entry for staking refresh
        await credits_crud.create_ledger_entry(
            db=db,
            user_id=user_id,
            entry_type=LedgerEntryType.staking_refresh,
            status=LedgerStatus.posted,
            idempotency_key=idempotency_key,
            amount_paid=Decimal("0"),
            amount_staking=daily_amount,  # Positive for credit
            description=f"Daily staking refresh for {today.isoformat()}",
        )
        
        # Update balance cache - reset staking to daily amount
        # Note: This resets (doesn't accumulate) per requirement that staking doesn't roll over
        balance.staking_available = daily_amount
        balance.staking_refresh_date = today
        balance.updated_at = datetime.utcnow()
        
        await db.commit()
        await db.refresh(balance)
        
        logger.info(
            "Staking refreshed successfully",
            user_id=user_id,
            daily_amount=str(daily_amount),
            refresh_date=str(today),
        )
        
        return StakingRefreshResponse(
            credits_added=daily_amount,
            new_balance=StakingBalanceInfo(
                daily_amount=balance.staking_daily_amount or Decimal("0"),
                refresh_date=balance.staking_refresh_date,
                available=balance.staking_available or Decimal("0"),
            ),
            already_refreshed=False,
            message="Staking refreshed successfully",
        )
    
    # === Spending Split Logic ===
    
    @staticmethod
    def _compute_spending_split(
        balance: "CreditAccountBalance",
        amount: Decimal,
        staking_reserved: Decimal = Decimal("0"),
    ) -> Tuple[Decimal, Decimal, Decimal]:
        """
        Determine how to split a charge/hold between staking and paid buckets,
        and what the effective available balance is for sufficiency checks.
        
        Rules:
            - No staking at all (not is_staker AND no daily amount): entire amount from paid.
            - Has staking with allow_overage: staking first, paid for remainder.
            - Has staking without allow_overage: staking only, nothing from paid.
        
        Args:
            balance: The current cached balance row.
            amount: The total amount to split.
            staking_reserved: Staking credits already held for THIS transaction
                (e.g. from a pending hold being finalized). These are added back
                to staking_available so the split sees the full pot that belongs
                to this request.
        
        Returns:
            (available, staking_amount, paid_amount)
            - available: effective balance to check sufficiency against
            - staking_amount: portion of `amount` to debit from staking
            - paid_amount: portion of `amount` to debit from paid
        """
        is_staker = balance.is_staker
        has_staking = (balance.staking_daily_amount or Decimal("0")) > 0
        staking_available = (balance.staking_available or Decimal("0")) + staking_reserved
        
        if not is_staker and not has_staking:
            # No staking credits at all — use paid balance only
            return balance.paid_available, Decimal("0"), amount
        
        if balance.allow_overage:
            # Staking first, paid covers the rest
            staking_part = min(amount, staking_available)
            paid_part = amount - staking_part
            return balance.total_available + staking_reserved, staking_part, paid_part
        
        # Staking only — no paid fallback
        return staking_available, min(amount, staking_available), Decimal("0")
    
    @staticmethod
    def _hold_in_staking_period(
        hold_created_at: datetime,
        refresh_date: Optional[date],
        reset_at: Optional[datetime],
    ) -> bool:
        """
        Whether a hold was placed after the last daily staking reset.

        Args:
            refresh_date: the balance's staking_refresh_date (last reset day).
            reset_at: when that reset ran (credits_crud.get_staking_reset_at).
                Without it only a hold from a later day than the reset counts.
        """
        if refresh_date is None:
            return True
        if reset_at is not None:
            return hold_created_at >= reset_at
        return hold_created_at.date() > refresh_date

    # === Usage Hold/Finalize/Void Operations ===

    async def _existing_hold(
        self,
        db: AsyncSession,
        user_id: int,
        request_id: str,
        ledger_entry_id: uuid.UUID,
    ) -> Optional[UsageHoldResponse]:
        """Idempotency by entry ID: the response for a hold that already exists, else None."""
        existing = await credits_crud.get_ledger_entry_by_id(db, ledger_entry_id)
        if not existing:
            return None
        logger.info(
            "Usage hold already exists",
            user_id=user_id,
            request_id=request_id,
            ledger_entry_id=str(ledger_entry_id),
        )
        return UsageHoldResponse(
            ledger_entry_id=existing.id,
            hold_amount=existing.amount_paid,
            success=True,
        )
    
    async def _place_hold(
        self,
        db: AsyncSession,
        user_id: int,
        request_id: str,
        ledger_entry_id: uuid.UUID,
        amount: Decimal,
        entry_fields: dict,
        log_fields: Optional[dict] = None,
        companion_of: Optional[CreditLedger] = None,
    ) -> UsageHoldResponse:
        """
        Lock the balance, check sufficiency, split the hold between staking and
        paid, then write the pending usage_hold row and the balance cache in one
        transaction.
        
        entry_fields are the usage columns stored on the ledger row
        (model, endpoint, tokens or units...). Shared by token and fixed holds.
        
        companion_of: a ledger row (loaded in this session) whose
        related_entry_id is pointed at the new hold in the same transaction.
        """
        # FOR UPDATE: lock the balance row to prevent concurrent workers from
        # both passing the sufficiency check and creating holds that exceed
        # available funds.  The lock is held until the commit at the end.
        balance = await credits_crud.get_or_create_balance(db, user_id, for_update=True)
        
        available, staking_hold, paid_hold = self._compute_spending_split(balance, amount)
        
        if available < amount:
            logger.warning(
                "Insufficient balance for usage hold",
                event_type="insufficient_balance",
                user_id=user_id,
                request_id=request_id,
                ledger_entry_id=str(ledger_entry_id),
                available=str(available),
                estimated_cost=str(amount),
                is_staker=balance.is_staker,
                allow_overage=balance.allow_overage,
                **(log_fields or {}),
            )
            return UsageHoldResponse(
                success=False,
                error="insufficient_balance",
                estimated_cost=amount,
                available_balance=available,
            )
        
        # Hold amounts are negative (debit)
        hold_amount = -abs(amount)
        
        # Create ledger entry and update balance in a single transaction
        # Both operations use auto_commit=False, then we commit once at the end
        entry = await credits_crud.create_ledger_entry(
            db=db,
            user_id=user_id,
            entry_type=LedgerEntryType.usage_hold,
            status=LedgerStatus.pending,
            entry_id=ledger_entry_id,
            amount_paid=-paid_hold,  # Negative for hold
            amount_staking=-staking_hold,  # Negative for hold
            request_id=request_id,
            auto_commit=False,
            **entry_fields,
        )
        if companion_of is not None:
            companion_of.related_entry_id = entry.id
        
        # Update balance cache - deduct hold from appropriate buckets
        await credits_crud.update_balance(
            db=db,
            user_id=user_id,
            paid_holds_delta=-paid_hold,  # Negative (reduces paid_available)
            staking_delta=-staking_hold,  # Negative (reduces staking_available)
            auto_commit=False,
            ensure_exists=False,   # row already locked above (for_update)
            return_balance=False,  # result is discarded
        )
        
        # Commit both ledger entry and balance update atomically
        await db.commit()
        await db.refresh(entry)
        
        logger.info(
            "Created usage hold",
            event_type="billing_hold_created",
            user_id=user_id,
            request_id=request_id,
            hold_amount=str(hold_amount),
            paid_hold=str(paid_hold),
            staking_hold=str(staking_hold),
            estimated_cost=str(amount),
            ledger_entry_id=str(entry.id),
            **(log_fields or {}),
        )
        
        return UsageHoldResponse(
            ledger_entry_id=entry.id,
            hold_amount=hold_amount,
            estimated_cost=amount,
            available_balance=available,
            success=True,
        )
    
    async def create_usage_hold(
        self,
        db: AsyncSession,
        user_id: int,
        request: UsageHoldRequest,
    ) -> UsageHoldResponse:
        """
        Create a usage hold at the start of a request.
        
        This method:
        1. Estimates cost using pricing service
        2. Checks if user has sufficient balance
        3. Creates a hold if balance is sufficient
        
        The ledger entry ID is provided by the caller for easy tracking.
        Returns UsageHoldResponse with success=False and error if insufficient balance.
        """
        # Check for existing hold (idempotency by entry ID)
        existing = await self._existing_hold(db, user_id, request.request_id, request.ledger_entry_id)
        if existing:
            return existing
        
        # Estimate cost using pricing service
        estimate = await self.pricing.estimate_usage(
            estimated_input_tokens=request.estimated_input_tokens,
            estimated_output_tokens=request.estimated_output_tokens,
            model_name=request.model_name,
            model_id=request.model_id,
            db=db,
        )
        
        return await self._place_hold(
            db,
            user_id,
            request_id=request.request_id,
            ledger_entry_id=request.ledger_entry_id,
            amount=estimate.estimated_total_cost,
            entry_fields=dict(
                api_key_id=request.api_key_id,
                model_name=request.model_name,
                model_id=request.model_id,
                input_price_per_million=estimate.input_price_per_million,
                output_price_per_million=estimate.output_price_per_million,
                tokens_input=request.estimated_input_tokens,
                tokens_output=request.estimated_output_tokens,
                tokens_total=request.estimated_input_tokens + request.estimated_output_tokens,
                endpoint=request.endpoint,
            ),
        )
    
    async def create_fixed_hold(
        self,
        db: AsyncSession,
        user_id: int,
        request: FixedHoldRequest,
    ) -> UsageHoldResponse:
        """
        Hold an exact, already-priced amount (a video clip) before the work starts.
        
        Same balance locking, staking/paid split and idempotency (by ledger
        entry ID) as create_usage_hold, but there is no estimate: the hold is
        request.amount, and settle_fixed_hold later charges exactly that.
        Returns UsageHoldResponse with success=False and error
        "insufficient_balance" when the balance does not cover it.
        """
        existing = await self._existing_hold(db, user_id, request.request_id, request.ledger_entry_id)
        if existing:
            return existing
        
        return await self._place_hold(
            db,
            user_id,
            request_id=request.request_id,
            ledger_entry_id=request.ledger_entry_id,
            amount=request.amount,
            entry_fields=dict(
                api_key_id=request.api_key_id,
                model_name=request.model_name,
                model_id=request.model_id,
                endpoint=request.endpoint,
                unit_type=request.unit_type,
                units=request.units,
                unit_price=request.unit_price,
                usage_metadata=request.usage_metadata,
            ),
            log_fields=dict(
                endpoint=request.endpoint,
                unit_type=request.unit_type,
                units=str(request.units),
            ),
        )
    
    # === Session start fee ===

    async def reserve_session_open_fee(
        self,
        db: AsyncSession,
        user_id: int,
        usage_ledger_entry_id: uuid.UUID,
    ) -> SessionOpenFeeResponse:
        """
        Hold the session start fee for a request that is about to open a new
        on-chain session. Call it after the open gates pass and before the open.
        
        The fee is its own pending hold (unit_type "session_open"), linked to
        the request's usage hold in both directions by related_entry_id. It
        then follows the usage hold: finalize_usage charges it, void_usage
        gives it back. So it is charged once per billed request, and never for
        a request that fails.
        
        No hold is placed when the fee is disabled (SESSION_OPEN_FEE_USD = 0)
        or the account's recent usage waives it. Idempotent per usage hold.
        
        Returns success=False with error "insufficient_balance" when the
        balance cannot cover the fee; the caller must then not open.
        """
        fee = settings.SESSION_OPEN_FEE_USD
        if fee <= 0:
            return SessionOpenFeeResponse(success=True)
        
        if await self._session_open_fee_waived(db, user_id):
            logger.info(
                "Session start fee waived",
                event_type="session_open_fee_waived",
                user_id=user_id,
                usage_ledger_entry_id=str(usage_ledger_entry_id),
            )
            return SessionOpenFeeResponse(success=True, waived=True)
        
        # FOR UPDATE: the link below must not race a finalize or void of the
        # same hold. Lock order is ledger row then balance, as in finalize/void.
        usage_hold = await credits_crud.get_ledger_entry_by_id(db, usage_ledger_entry_id, for_update=True)
        if (
            not usage_hold
            or usage_hold.user_id != user_id
            or usage_hold.status != LedgerStatus.pending
            or usage_hold.entry_type != LedgerEntryType.usage_hold
        ):
            # Nothing to attach the fee to: do not charge an unlinked fee.
            logger.error(
                "No pending usage hold for session start fee",
                event_type="session_open_fee_no_hold",
                user_id=user_id,
                usage_ledger_entry_id=str(usage_ledger_entry_id),
            )
            return SessionOpenFeeResponse(success=True)
        
        if usage_hold.related_entry_id is not None:
            return SessionOpenFeeResponse(
                success=True,
                charged=True,
                ledger_entry_id=usage_hold.related_entry_id,
                fee=fee,
            )
        
        hold = await self._place_hold(
            db,
            user_id,
            request_id=usage_hold.request_id,
            ledger_entry_id=session_open_fee_entry_id(usage_hold.id),
            amount=fee,
            entry_fields=dict(
                api_key_id=usage_hold.api_key_id,
                model_name=usage_hold.model_name,
                model_id=usage_hold.model_id,
                endpoint=usage_hold.endpoint,
                unit_type=SESSION_OPEN_UNIT_TYPE,
                units=Decimal("1"),
                unit_price=fee,
                related_entry_id=usage_hold.id,
                description="Session start fee",
            ),
            log_fields=dict(
                endpoint=usage_hold.endpoint,
                unit_type=SESSION_OPEN_UNIT_TYPE,
                model_name=usage_hold.model_name,
            ),
            companion_of=usage_hold,
        )
        if not hold.success:
            return SessionOpenFeeResponse(
                success=False,
                error=hold.error,
                fee=fee,
                available_balance=hold.available_balance,
            )
        
        return SessionOpenFeeResponse(
            success=True,
            charged=True,
            ledger_entry_id=hold.ledger_entry_id,
            fee=fee,
            available_balance=hold.available_balance,
        )
    
    async def _session_open_fee_waived(self, db: AsyncSession, user_id: int) -> bool:
        """Whether the account's posted usage over the waiver window reaches the threshold."""
        threshold = settings.SESSION_OPEN_FEE_WAIVER_SPEND_USD
        if threshold <= 0:
            return False
        since = datetime.utcnow() - timedelta(days=settings.SESSION_OPEN_FEE_WAIVER_WINDOW_DAYS)
        spend = await credits_crud.get_usage_spend_since(
            db, user_id, since, exclude_unit_type=SESSION_OPEN_UNIT_TYPE
        )
        return spend >= threshold
    
    @staticmethod
    def _session_open_fee_id(usage_entry: CreditLedger) -> Optional[uuid.UUID]:
        """The fee hold linked to a usage row, if any. A fee row has no fee of its own."""
        if getattr(usage_entry, "unit_type", None) == SESSION_OPEN_UNIT_TYPE:
            return None
        return getattr(usage_entry, "related_entry_id", None)
    
    async def _close_session_open_fee(
        self,
        db: AsyncSession,
        user_id: int,
        usage_entry: CreditLedger,
        charge: bool,
        failure_code: Optional[str] = None,
        failure_reason: Optional[str] = None,
    ) -> None:
        """
        Charge (usage was billed) or give back (usage was voided) the session
        start fee linked to a usage row. No-op when the row has no fee.
        
        Runs in its own transaction after the usage row is committed, and never
        raises: a failure here must not undo the usage charge or void. A fee
        hold left pending is voided by the stale-hold cleanup.
        """
        fee_id = self._session_open_fee_id(usage_entry)
        if fee_id is None:
            return
        try:
            fee_entry = await credits_crud.get_ledger_entry_by_id(db, fee_id)
            if not fee_entry or fee_entry.unit_type != SESSION_OPEN_UNIT_TYPE:
                return
            if charge:
                settled = await self.settle_fixed_hold(db, user_id, fee_id)
                logger.info(
                    "Session start fee charged" if settled.success else "Session start fee not charged",
                    event_type="session_open_fee_charged" if settled.success else "session_open_fee_not_charged",
                    user_id=user_id,
                    ledger_entry_id=str(fee_id),
                    usage_ledger_entry_id=str(usage_entry.id),
                    request_id=fee_entry.request_id,
                    model_name=fee_entry.model_name,
                    amount_total=str(settled.amount_total),
                    error=settled.error,
                )
            else:
                await self.void_usage(
                    db,
                    user_id,
                    UsageVoidRequest(
                        ledger_entry_id=fee_id,
                        failure_code=failure_code,
                        failure_reason=failure_reason,
                    ),
                )
        except Exception as e:
            logger.error(
                "Error closing session start fee",
                event_type="session_open_fee_error",
                user_id=user_id,
                ledger_entry_id=str(fee_id),
                charge=charge,
                error=str(e),
                exc_info=True,
            )
            try:
                await db.rollback()
            except Exception:
                pass
    
    async def finalize_usage(
        self,
        db: AsyncSession,
        user_id: int,
        request: UsageFinalizeRequest,
    ) -> UsageFinalizeResponse:
        """
        Finalize usage by converting a hold to a posted charge.
        Updates the SAME ledger row and adjusts the balance cache.
        Implements staking-first spending strategy.
        """
        # Find the hold entry by ID (FOR UPDATE to prevent concurrent finalize/void)
        hold_entry = await credits_crud.get_ledger_entry_by_id(db, request.ledger_entry_id, for_update=True)
        
        if not hold_entry:
            logger.error(
                "Usage hold not found for finalization",
                user_id=user_id,
                ledger_entry_id=str(request.ledger_entry_id),
            )
            return UsageFinalizeResponse(
                ledger_entry_id=request.ledger_entry_id,
                amount_paid=Decimal("0"),
                amount_staking=Decimal("0"),
                amount_total=Decimal("0"),
                success=False,
                error="Hold not found",
            )
        
        # Check if already finalized
        if hold_entry.status == LedgerStatus.posted and hold_entry.entry_type == LedgerEntryType.usage_charge:
            logger.info(
                "Usage already finalized",
                user_id=user_id,
                ledger_entry_id=str(request.ledger_entry_id),
            )
            await self._close_session_open_fee(db, user_id, hold_entry, charge=True)
            return UsageFinalizeResponse(
                ledger_entry_id=hold_entry.id,
                amount_paid=hold_entry.amount_paid,
                amount_staking=hold_entry.amount_staking,
                amount_total=hold_entry.amount_total,
                success=True,
            )
        
        # Get pricing from pricing service
        model_name = request.model_name or hold_entry.model_name
        model_id = request.model_id or hold_entry.model_id
        usage_cost = await self.pricing.calculate_cost(
            input_tokens=request.tokens_input,
            output_tokens=request.tokens_output,
            model_name=model_name,
            model_id=model_id,
            db=db,
        )
        
        total_cost = usage_cost.total_cost
        input_price_per_million = usage_cost.input_price_per_million
        output_price_per_million = usage_cost.output_price_per_million
        
        # Store the original hold amounts for cache adjustment (both are negative)
        original_hold_paid = hold_entry.amount_paid  # Negative
        original_hold_staking = hold_entry.amount_staking  # Negative
        
        # Get current balance for spending split logic.
        # The hold already drained staking_available, so we pass the held
        # staking amount back so the split sees the full pot reserved for
        # THIS transaction and doesn't shift everything to paid.
        balance = await credits_crud.get_or_create_balance(db, user_id)
        staking_reserved = abs(original_hold_staking)
        _available, staking_charge, paid_charge = self._compute_spending_split(
            balance, total_cost, staking_reserved=staking_reserved
        )
        
        # Update the ledger entry and balance in a single transaction
        hold_entry = await credits_crud.update_ledger_entry(
            db=db,
            entry=hold_entry,
            status=LedgerStatus.posted,
            entry_type=LedgerEntryType.usage_charge,
            amount_paid=-paid_charge,  # Negative for charge
            amount_staking=-staking_charge,  # Negative for charge
            tokens_input=request.tokens_input,
            tokens_output=request.tokens_output,
            tokens_total=request.tokens_total,
            input_price_per_million=input_price_per_million,
            output_price_per_million=output_price_per_million,
            model_name=model_name,
            model_id=request.model_id,
            endpoint=request.endpoint or hold_entry.endpoint,
            auto_commit=False,
        )
        
        # Update balance cache:
        # 1. Remove the old paid hold from pending_holds
        # 2. Apply the paid charge to posted_balance
        # 3. Release the old staking hold and apply staking charge
        #    Net staking delta = release_hold (-original_hold_staking) + charge (-staking_charge)
        await credits_crud.update_balance(
            db=db,
            user_id=user_id,
            paid_holds_delta=-original_hold_paid,  # Remove paid hold (add back the negative)
            paid_posted_delta=-paid_charge,  # Apply paid charge (negative)
            staking_delta=-original_hold_staking - staking_charge,  # Release staking hold + apply staking charge
            auto_commit=False,
            ensure_exists=False,   # row ensured above; UPDATE locks it
            return_balance=False,  # result is discarded
        )
        
        # Commit both ledger update and balance update atomically
        await db.commit()
        await db.refresh(hold_entry)
        
        logger.info(
            "Finalized usage",
            user_id=user_id,
            ledger_entry_id=str(hold_entry.id),
            total_cost=str(total_cost),
            paid_charge=str(paid_charge),
            staking_charge=str(staking_charge),
        )
        
        # The request was billed: charge its session start fee, if it has one
        await self._close_session_open_fee(db, user_id, hold_entry, charge=True)
        
        return UsageFinalizeResponse(
            ledger_entry_id=hold_entry.id,
            amount_paid=-paid_charge,
            amount_staking=-staking_charge,
            amount_total=-total_cost,
            success=True,
        )
    
    async def settle_fixed_hold(
        self,
        db: AsyncSession,
        user_id: int,
        ledger_entry_id: uuid.UUID,
        commit: bool = True,
    ) -> UsageFinalizeResponse:
        """
        Convert a fixed hold (create_fixed_hold) into a posted charge of exactly
        the held amount: no re-pricing and no re-split between buckets.
        
        Idempotent: an already-posted charge is a success. A voided hold is
        refused with error "hold_voided".
        
        Args:
            commit: If False, the ledger and balance updates are flushed but not
                committed, so the caller can commit them atomically with its own
                row update (e.g. the video job it holds FOR UPDATE).
        """
        # FOR UPDATE to prevent a concurrent settle/void of the same hold
        hold_entry = await credits_crud.get_ledger_entry_by_id(db, ledger_entry_id, for_update=True)
        
        if not hold_entry or hold_entry.user_id != user_id:
            logger.error(
                "Fixed hold not found for settlement",
                user_id=user_id,
                ledger_entry_id=str(ledger_entry_id),
            )
            return UsageFinalizeResponse(
                ledger_entry_id=ledger_entry_id,
                amount_paid=Decimal("0"),
                amount_staking=Decimal("0"),
                amount_total=Decimal("0"),
                success=False,
                error="Hold not found",
            )
        
        if hold_entry.status == LedgerStatus.posted and hold_entry.entry_type == LedgerEntryType.usage_charge:
            logger.info(
                "Fixed hold already settled",
                user_id=user_id,
                ledger_entry_id=str(ledger_entry_id),
            )
            return UsageFinalizeResponse(
                ledger_entry_id=hold_entry.id,
                amount_paid=hold_entry.amount_paid,
                amount_staking=hold_entry.amount_staking,
                amount_total=hold_entry.amount_total,
                success=True,
            )
        
        if hold_entry.status == LedgerStatus.voided:
            logger.warning(
                "Refusing to settle a voided hold",
                user_id=user_id,
                ledger_entry_id=str(ledger_entry_id),
                failure_code=hold_entry.failure_code,
            )
            return UsageFinalizeResponse(
                ledger_entry_id=hold_entry.id,
                amount_paid=Decimal("0"),
                amount_staking=Decimal("0"),
                amount_total=Decimal("0"),
                success=False,
                error="hold_voided",
            )
        
        if hold_entry.status != LedgerStatus.pending or hold_entry.entry_type != LedgerEntryType.usage_hold:
            logger.error(
                "Ledger entry is not a pending hold",
                user_id=user_id,
                ledger_entry_id=str(ledger_entry_id),
                status=hold_entry.status.value,
                entry_type=hold_entry.entry_type.value,
            )
            return UsageFinalizeResponse(
                ledger_entry_id=hold_entry.id,
                amount_paid=Decimal("0"),
                amount_staking=Decimal("0"),
                amount_total=Decimal("0"),
                success=False,
                error="Not a pending hold",
            )
        
        # The charge is the hold, bucket for bucket (both are negative)
        held_paid = hold_entry.amount_paid
        held_staking = hold_entry.amount_staking
        
        hold_entry = await credits_crud.update_ledger_entry(
            db=db,
            entry=hold_entry,
            status=LedgerStatus.posted,
            entry_type=LedgerEntryType.usage_charge,
            auto_commit=False,
        )
        
        # Balance cache: move the paid hold from pending_holds to posted_balance.
        # The staking part was already taken from staking_available at hold time,
        # and releasing it + charging it again nets to zero.
        await credits_crud.update_balance(
            db=db,
            user_id=user_id,
            paid_holds_delta=-held_paid,  # Remove paid hold (add back the negative)
            paid_posted_delta=held_paid,  # Apply the same amount as a posted charge
            auto_commit=False,
            ensure_exists=False,   # hold creation already ensured the row
            return_balance=False,  # result is discarded
        )
        
        if commit:
            await db.commit()
            await db.refresh(hold_entry)
        
        logger.info(
            "Settled fixed hold",
            event_type="billing_fixed_hold_settled",
            user_id=user_id,
            ledger_entry_id=str(hold_entry.id),
            request_id=hold_entry.request_id,
            amount_paid=str(held_paid),
            amount_staking=str(held_staking),
        )
        
        return UsageFinalizeResponse(
            ledger_entry_id=hold_entry.id,
            amount_paid=held_paid,
            amount_staking=held_staking,
            amount_total=held_paid + held_staking,
            success=True,
        )
    
    async def void_usage(
        self,
        db: AsyncSession,
        user_id: int,
        request: UsageVoidRequest,
        commit: bool = True,
    ) -> UsageVoidResponse:
        """
        Void a usage hold when a request fails before producing billable output.
        
        Args:
            commit: If False, the updates are flushed but not committed, so the
                caller can commit them with its own row update.
        """
        # Find the hold entry by ID (FOR UPDATE to prevent concurrent void/finalize)
        hold_entry = await credits_crud.get_ledger_entry_by_id(db, request.ledger_entry_id, for_update=True)
        
        if not hold_entry:
            logger.warning(
                "Usage hold not found for void",
                user_id=user_id,
                ledger_entry_id=str(request.ledger_entry_id),
            )
            return UsageVoidResponse(
                ledger_entry_id=request.ledger_entry_id,
                voided=False,
                error="Hold not found",
            )
        
        # Check if already voided or finalized
        if hold_entry.status == LedgerStatus.voided:
            if commit:
                await self._close_session_open_fee(
                    db, user_id, hold_entry, charge=False,
                    failure_code=request.failure_code, failure_reason=request.failure_reason,
                )
            return UsageVoidResponse(
                ledger_entry_id=hold_entry.id,
                voided=True,
            )
        
        if hold_entry.status == LedgerStatus.posted:
            return UsageVoidResponse(
                ledger_entry_id=hold_entry.id,
                voided=False,
                error="Cannot void a posted entry",
            )
        
        # Store original hold amounts for cache adjustment (both are negative)
        original_hold_paid = hold_entry.amount_paid  # Negative
        original_hold_staking = hold_entry.amount_staking  # Negative

        # The staking part goes back only to the staking period it was taken
        # from. A daily reset sets staking_available to the full daily amount
        # without counting pending holds, so for a hold placed before the last
        # reset it is already back. The balance is locked so a reset cannot
        # land between this check and the update below.
        staking_release = -original_hold_staking
        if original_hold_staking:
            balance = await credits_crud.get_or_create_balance(db, user_id, for_update=True)
            refresh_date = balance.staking_refresh_date
            reset_at = None
            if refresh_date is not None:
                reset_at = await credits_crud.get_staking_reset_at(db, user_id, refresh_date)
            if not self._hold_in_staking_period(hold_entry.created_at, refresh_date, reset_at):
                staking_release = Decimal("0")

        # Update the ledger entry and balance in a single transaction
        hold_entry = await credits_crud.update_ledger_entry(
            db=db,
            entry=hold_entry,
            status=LedgerStatus.voided,
            amount_paid=Decimal("0"),  # Zero out
            amount_staking=Decimal("0"),
            failure_code=request.failure_code,
            failure_reason=request.failure_reason,
            auto_commit=False,
        )
        
        # Update balance cache - release the hold from both buckets
        await credits_crud.update_balance(
            db=db,
            user_id=user_id,
            paid_holds_delta=-original_hold_paid,  # Release paid hold (add back the negative)
            staking_delta=staking_release,  # Release staking hold, if still in its period
            auto_commit=False,
            ensure_exists=False,   # hold creation already ensured/locked the row
            return_balance=False,  # result is discarded
        )

        # Commit both ledger update and balance update atomically
        if commit:
            await db.commit()
            await db.refresh(hold_entry)

        logger.info(
            "Voided usage hold",
            user_id=user_id,
            ledger_entry_id=str(hold_entry.id),
            paid_released=str(-original_hold_paid),
            staking_released=str(staking_release),
            staking_kept_by_reset=staking_release != -original_hold_staking,
        )
        
        # The request was not billed: give its session start fee back, if it
        # has one. Only when this call owns the transaction (chat/embeddings);
        # a caller that commits later has no fee hold.
        if commit:
            await self._close_session_open_fee(
                db, user_id, hold_entry, charge=False,
                failure_code=request.failure_code, failure_reason=request.failure_reason,
            )
        
        return UsageVoidResponse(
            ledger_entry_id=hold_entry.id,
            voided=True,
        )
    
    # === Refund Operations ===
    
    async def create_refund(
        self,
        db: AsyncSession,
        user_id: int,
        request: RefundRequest,
    ) -> RefundResponse:
        """
        Create a refund for a previous usage charge.
        """
        idempotency_key = f"refund:{request.request_id}:{request.reason}"
        
        # Check for existing refund (idempotency)
        existing = await credits_crud.get_ledger_entry_by_idempotency_key(db, idempotency_key)
        if existing:
            logger.info(
                "Refund already exists",
                user_id=user_id,
                request_id=request.request_id,
            )
            return RefundResponse(
                ledger_entry_id=existing.id,
                amount_refunded=existing.amount_paid + existing.amount_staking,
                success=True,
            )
        
        # Find the original charge
        original_entry = await credits_crud.get_ledger_entry_by_request_id(db, user_id, request.request_id)
        
        if not original_entry:
            return RefundResponse(
                ledger_entry_id=uuid.uuid4(),
                amount_refunded=Decimal("0"),
                success=False,
                error="Original charge not found",
            )
        
        # Refund amount is positive (credit back to account)
        refund_amount = abs(request.amount)
        
        # Proportionally split between paid and staking based on original charge
        original_total = abs(original_entry.amount_paid) + abs(original_entry.amount_staking)
        if original_total > 0:
            paid_ratio = abs(original_entry.amount_paid) / original_total
            staking_ratio = abs(original_entry.amount_staking) / original_total
        else:
            paid_ratio = Decimal("1")
            staking_ratio = Decimal("0")
        
        refund_paid = refund_amount * paid_ratio
        refund_staking = refund_amount * staking_ratio
        
        # Create refund ledger entry and update balance in a single transaction
        entry = await credits_crud.create_ledger_entry(
            db=db,
            user_id=user_id,
            entry_type=LedgerEntryType.refund,
            status=LedgerStatus.posted,
            idempotency_key=idempotency_key,
            amount_paid=refund_paid,  # Positive for credit
            amount_staking=refund_staking,  # Positive for credit
            related_entry_id=original_entry.id,
            request_id=request.request_id,
            description=f"Refund: {request.reason}",
            auto_commit=False,
        )
        
        # Update balance cache
        await credits_crud.update_balance(
            db=db,
            user_id=user_id,
            paid_posted_delta=refund_paid,
            staking_delta=refund_staking,
            auto_commit=False,
        )
        
        # Commit both atomically
        await db.commit()
        await db.refresh(entry)
        
        logger.info(
            "Created refund",
            user_id=user_id,
            request_id=request.request_id,
            refund_amount=str(refund_amount),
            ledger_entry_id=str(entry.id),
        )
        
        return RefundResponse(
            ledger_entry_id=entry.id,
            amount_refunded=refund_amount,
            success=True,
        )
    
    # === Manual Credit Adjustment ===
    
    async def adjust_credits(
        self,
        db: AsyncSession,
        user_id: int,
        amount: Decimal,
        description: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[CreditLedger, Decimal, bool]:
        """
        Adjust credits for an account (add or subtract).

        Args:
            amount: Positive to add credits, negative to subtract credits
            idempotency_key: Optional caller-supplied deduplication key.
                When provided, a replay with the same key returns the original
                ledger entry without crediting again. Namespaced with "adjust:"
                so it cannot collide with webhook idempotency keys.

        Returns (ledger_entry, new_paid_balance, created) — ``created`` is False
        when the entry already existed for the supplied idempotency key.
        """
        # Determine entry type based on amount sign
        if amount >= 0:
            entry_type = LedgerEntryType.purchase
            default_description = "Manual credit top-up"
        else:
            entry_type = LedgerEntryType.adjustment
            default_description = "Manual credit adjustment (deduction)"

        if idempotency_key:
            ledger_key = f"adjust:{idempotency_key}"
            existing = await credits_crud.get_ledger_entry_by_idempotency_key(db, ledger_key)
            if existing:
                balance = await credits_crud.get_or_create_balance(db, user_id)
                logger.info(
                    "Credit adjustment replay detected — returning existing entry",
                    user_id=user_id,
                    idempotency_key=ledger_key,
                    ledger_entry_id=str(existing.id),
                    event_type="credit_adjust_idempotent_replay",
                )
                return existing, balance.paid_posted_balance, False
        else:
            # No caller key: legacy behavior, every call posts a new entry.
            ledger_key = f"adjust:{user_id}:{datetime.utcnow().isoformat()}:{uuid.uuid4()}"

        try:
            # Create ledger entry and update balance in a single transaction
            entry = await credits_crud.create_ledger_entry(
                db=db,
                user_id=user_id,
                entry_type=entry_type,
                status=LedgerStatus.posted,
                idempotency_key=ledger_key,
                amount_paid=amount,  # Positive for credit, negative for debit
                amount_staking=Decimal("0"),  # Adjustments only affect paid bucket
                description=description or default_description,
                auto_commit=False,
            )

            # Update balance cache
            balance = await credits_crud.update_balance(
                db=db,
                user_id=user_id,
                paid_posted_delta=amount,
                auto_commit=False,
            )

            # Commit both atomically
            await db.commit()
        except IntegrityError:
            # Concurrent replay raced past the pre-insert lookup; the unique
            # constraint on credits_ledger.idempotency_key is the backstop.
            await db.rollback()
            existing = await credits_crud.get_ledger_entry_by_idempotency_key(db, ledger_key)
            if existing is None:
                raise
            balance = await credits_crud.get_or_create_balance(db, user_id)
            logger.info(
                "Credit adjustment replay caught by unique constraint",
                user_id=user_id,
                idempotency_key=ledger_key,
                ledger_entry_id=str(existing.id),
                event_type="credit_adjust_idempotent_replay",
            )
            return existing, balance.paid_posted_balance, False

        await db.refresh(entry)
        await db.refresh(balance)

        action = "Added" if amount >= 0 else "Subtracted"
        logger.info(
            f"{action} credits",
            user_id=user_id,
            amount=str(amount),
            new_balance=str(balance.paid_posted_balance),
            ledger_entry_id=str(entry.id),
        )

        return entry, balance.paid_posted_balance, True
    
    # Alias for backward compatibility
    async def add_credits(
        self,
        db: AsyncSession,
        user_id: int,
        amount: Decimal,
        description: Optional[str] = None,
    ) -> Tuple[CreditLedger, Decimal]:
        """Alias for adjust_credits (backward compatibility)."""
        entry, new_balance, _created = await self.adjust_credits(db, user_id, abs(amount), description)
        return entry, new_balance
    
    # === Automated Hold Reconciliation ===
    
    async def reconcile_stale_holds(
        self,
        db: AsyncSession,
        max_age_seconds: int,
    ) -> dict:
        """
        Void all usage_hold entries that have been pending longer than
        *max_age_seconds* and reconcile balances for affected users.

        Returns a summary dict with voided_count and affected_users.
        """
        voided_count, affected_user_ids = await credits_crud.void_stale_holds(
            db, max_age_seconds
        )

        if voided_count == 0:
            return {"voided_count": 0, "affected_users": 0}

        for user_id in affected_user_ids:
            try:
                await credits_crud.reconcile_all_balances(db, user_id)
            except Exception as e:
                logger.error(
                    "Failed to reconcile balance after stale hold cleanup",
                    user_id=user_id,
                    error=str(e),
                )

        logger.info(
            "Stale hold reconciliation complete",
            voided_count=voided_count,
            affected_users=len(affected_user_ids),
        )

        return {
            "voided_count": voided_count,
            "affected_users": len(affected_user_ids),
        }


# Singleton instance
billing_service = BillingService()

