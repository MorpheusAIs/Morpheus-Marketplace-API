"""
Coinbase Business Payment Link billing endpoints.
Authenticated user endpoints for creating payment links and checking status.
"""
import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, status

from ....db.models import User
from ....dependencies import get_current_user
from ....schemas.payment_link import (
    CreatePaymentLinkRequest,
    PaymentLinkResponse,
)
from ....core.logging_config import get_api_logger
from ....utils.error_sanitizer import sanitize_error_message
from ....services.coinbase_checkouts_service import CHECKOUT_ID_PATTERN, coinbase_checkouts_service

logger = get_api_logger()

router = APIRouter(prefix="/coinbase", tags=["Coinbase Billing"])


@router.post("/payment-links", response_model=PaymentLinkResponse)
async def create_payment_link(
    request: CreatePaymentLinkRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Create a Coinbase Business Payment Link for the authenticated user.

    Creates a USDC payment link via the Coinbase Business API.
    The user_id is automatically added to metadata so the webhook
    can credit the correct account.
    """
    try:
        metadata = request.metadata or {}
        metadata["user_id"] = current_user.cognito_user_id

        result = await coinbase_checkouts_service.create_checkout(
            amount=request.amount,
            currency=request.currency,
            metadata=metadata,
            description=request.description,
            success_redirect_url=request.success_redirect_url,
            failure_redirect_url=request.failure_redirect_url,
            expires_at=request.expires_at,
        )

        logger.info(
            "Payment link created",
            user_id=current_user.id,
            payment_link_id=result.get("id"),
            amount=request.amount,
            currency=request.currency,
            event_type="coinbase_payment_link_created",
        )

        return result
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
        )
    except Exception as e:
        logger.error(
            "Error creating payment link",
            error=str(e),
            error_type=type(e).__name__,
            event_type="coinbase_payment_link_error",
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error_message(f"Error creating payment link: {str(e)}"),
        )


@router.get("/payment-links/{payment_link_id}", response_model=PaymentLinkResponse)
async def get_payment_link(
    payment_link_id: str = Path(..., pattern=CHECKOUT_ID_PATTERN, description="Payment link ID"),
    current_user: User = Depends(get_current_user),
):
    """
    Get a specific Coinbase Business Payment Link by ID.

    The lookup is scoped to the authenticated caller: the link's
    ``metadata.user_id`` (stamped at creation) must match the caller's
    Cognito user id. Requests for links the caller does not own return 404,
    identical to a link that does not exist, so ownership cannot be probed
    by enumerating ids.
    """
    try:
        result = await coinbase_checkouts_service.get_checkout(payment_link_id)

        owner_id = (result.get("metadata") or {}).get("user_id")
        if owner_id != current_user.cognito_user_id:
            logger.warning(
                "Blocked cross-user payment link access",
                payment_link_id=payment_link_id,
                requester_user_id=current_user.id,
                event_type="coinbase_payment_link_forbidden",
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment link not found",
            )

        return result
    except HTTPException:
        raise
    except httpx.HTTPStatusError as e:
        if e.response is not None and e.response.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment link not found",
            )
        logger.error(
            "Upstream error getting payment link",
            payment_link_id=payment_link_id,
            status_code=e.response.status_code if e.response is not None else None,
            error_type=type(e).__name__,
            event_type="coinbase_payment_link_get_error",
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Error getting payment link",
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
        )
    except Exception as e:
        logger.error(
            "Error getting payment link",
            payment_link_id=payment_link_id,
            error=str(e),
            error_type=type(e).__name__,
            event_type="coinbase_payment_link_get_error",
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error getting payment link",
        )


coinbase_billing_router = router
