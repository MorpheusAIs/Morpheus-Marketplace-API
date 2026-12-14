"""
Coinbase Business Checkouts API service.

Provides operations for creating, listing, retrieving, and deactivating
checkouts via the Coinbase Business REST API.

API Reference: https://docs.cdp.coinbase.com/api-reference/business-api/rest-api/checkouts/introduction
"""
import re
from typing import Optional, Dict, Any

import httpx

from src.services.coinbase_auth import get_auth_headers, CDP_API_BASE_URL, CDP_PATH_PREFIX
from src.core.logging_config import get_core_logger

logger = get_core_logger()

# Checkouts API base path (includes /sandbox prefix when CDP_SANDBOX=true)
CHECKOUTS_PATH = f"{CDP_PATH_PREFIX}/api/v1/checkouts"

# Default timeout for API calls (seconds)
DEFAULT_TIMEOUT = 30.0

# A checkout ID is one path segment of the Checkouts API route.
CHECKOUT_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_CHECKOUT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class InvalidCheckoutIdError(Exception):
    """The value is not a well-formed checkout ID."""


def _checkout_id(value: Any) -> str:
    """Return the checkout ID, or raise when it is not well-formed."""
    if not isinstance(value, str) or not _CHECKOUT_ID_RE.fullmatch(value):
        raise InvalidCheckoutIdError("Invalid checkout ID")
    return value


class CoinbaseCheckoutsService:
    """
    Service for managing Coinbase Business Checkouts.

    Checkouts are single-use USDC payment URLs that can be shared
    with customers. Once paid, a webhook is fired and the checkout status
    transitions to COMPLETED.
    """

    async def create_checkout(
        self,
        amount: str,
        currency: str = "USDC",
        metadata: Optional[Dict[str, Any]] = None,
        description: Optional[str] = None,
        success_redirect_url: Optional[str] = None,
        failure_redirect_url: Optional[str] = None,
        expires_at: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Create a new checkout.

        Args:
            amount: Payment amount as a string (e.g., "100.00")
            currency: Currency code (currently only USDC supported)
            metadata: Optional key-value pairs passed through the payment flow
            description: Optional description shown on the payment page
            success_redirect_url: HTTPS URL to redirect on success
            failure_redirect_url: HTTPS URL to redirect on failure
            expires_at: ISO 8601 timestamp when the link expires (default: 1 year)
            idempotency_key: Optional idempotency key for the request

        Returns:
            Checkout response dict with id, url, status, etc.

        Raises:
            httpx.HTTPStatusError: On API error responses
            ValueError: If CDP credentials are not configured
        """
        path = CHECKOUTS_PATH
        headers = get_auth_headers("POST", path)

        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key

        body: Dict[str, Any] = {
            "amount": amount,
            "currency": currency,
        }

        if metadata:
            body["metadata"] = metadata
        if description:
            body["description"] = description
        if success_redirect_url:
            body["successRedirectUrl"] = success_redirect_url
        if failure_redirect_url:
            body["failRedirectUrl"] = failure_redirect_url
        if expires_at:
            body["expiresAt"] = expires_at

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            response = await client.post(
                f"{CDP_API_BASE_URL}{path}",
                headers=headers,
                json=body,
            )
            response.raise_for_status()

        result = response.json()
        logger.info(
            "Created Coinbase Checkout",
            checkout_id=result.get("id"),
            checkout_url=result.get("url"),
            amount=amount,
            currency=currency,
        )
        return result

    async def list_checkouts(
        self,
        page_size: int = 20,
        page_token: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        List checkouts with optional filtering and pagination.

        Args:
            page_size: Max results per page (default 20, max 100)
            page_token: Pagination token from a previous response's nextPageToken
            status: Filter by status (ACTIVE, COMPLETED, EXPIRED, DEACTIVATED)

        Returns:
            Paginated response ({"paymentLinks": [...], "nextPageToken": ...})
        """
        path = CHECKOUTS_PATH
        headers = get_auth_headers("GET", path)

        params: Dict[str, Any] = {"pageSize": page_size}
        if page_token:
            params["pageToken"] = page_token
        if status:
            params["status"] = status

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            response = await client.get(
                f"{CDP_API_BASE_URL}{path}",
                headers=headers,
                params=params,
            )
            response.raise_for_status()

        data = response.json()
        # Coinbase list envelope key is "checkouts"; keep the public "paymentLinks" alias
        return {
            "paymentLinks": data.get("checkouts", []),
            "nextPageToken": data.get("nextPageToken"),
        }

    async def get_checkout(self, id: str) -> Dict[str, Any]:
        """
        Retrieve a single checkout by ID.

        Args:
            id: The checkout ID

        Returns:
            Checkout details
        """
        path = f"{CHECKOUTS_PATH}/{_checkout_id(id)}"
        headers = get_auth_headers("GET", path)

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            response = await client.get(
                f"{CDP_API_BASE_URL}{path}",
                headers=headers,
            )
            response.raise_for_status()

        return response.json()

    async def deactivate_checkout(self, id: str) -> Dict[str, Any]:
        """
        Deactivate a checkout (prevents further payments).

        Args:
            id: The checkout ID

        Returns:
            Updated checkout with DEACTIVATED status
        """
        path = f"{CHECKOUTS_PATH}/{_checkout_id(id)}/deactivate"
        headers = get_auth_headers("POST", path)

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            response = await client.post(
                f"{CDP_API_BASE_URL}{path}",
                headers=headers,
            )
            response.raise_for_status()

        result = response.json()
        logger.info(
            "Deactivated Coinbase Checkout",
            checkout_id=id,
            new_status=result.get("status"),
        )
        return result


# Singleton instance
coinbase_checkouts_service = CoinbaseCheckoutsService()
