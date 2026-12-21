from __future__ import annotations

import asyncio
import json
import io
import re
from httpx import Request
from contextlib import asynccontextmanager
from typing import AsyncIterator, Dict, Optional, Any, List, Tuple

import httpx
from ..core.config import settings
from ..core.logging_config import get_proxy_logger
from ..utils.error_sanitizer import sanitize_error_message
import base64

logger = get_proxy_logger()

# Singleton HTTP client for connection pooling
_http_client: Optional[httpx.AsyncClient] = None
_client_lock = asyncio.Lock()


async def get_http_client() -> httpx.AsyncClient:
    """
    Get or create singleton HTTP client with connection pooling.
    
    This prevents creating a new HTTP client for every request, which:
    - Reduces connection overhead
    - Enables connection keep-alive and pooling
    - Prevents socket exhaustion on rapid requests
    - Improves performance through connection reuse
    """
    global _http_client
    
    if _http_client is None:
        async with _client_lock:
            if _http_client is None:
                _http_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        timeout=180.0,  # Overall timeout increased for large token responses
                        connect=10.0,   # Connection timeout
                        read=180.0,     # Read timeout for streaming large responses
                        write=30.0      # Write timeout
                    ),
                    limits=httpx.Limits(
                        max_connections=100,        # Total connection pool
                        max_keepalive_connections=20,  # Keep 20 connections alive
                        keepalive_expiry=30.0       # Keep connections alive for 30s
                    ),
                    http2=True,  # Enable HTTP/2 for better performance (requires httpx[http2])
                    follow_redirects=True,
                )
                logger.info("Initialized singleton HTTP client for proxy router",
                           max_connections=100,
                           max_keepalive=20,
                           timeout=180.0,
                           event_type="http_client_initialized")
    
    return _http_client


async def close_http_client():
    """
    Close singleton HTTP client.
    Should be called on application shutdown.
    """
    global _http_client
    if _http_client is not None:
        logger.info("Closing singleton HTTP client", event_type="http_client_closing")
        await _http_client.aclose()
        _http_client = None
        logger.info("Singleton HTTP client closed", event_type="http_client_closed")


class ProxyRouterServiceError(Exception):
    """Custom exception for proxy router service errors.

    node_error_body (video routes only): the error body was the node's own
    ``{"error": "..."}`` JSON, so the node itself answered. False for a body
    from something in between (a reverse proxy page, an empty body).
    """

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        error_type: str = "unknown",
        node_error_body: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.message = message
        self.node_error_body = node_error_body
    
    def get_http_status_code(self) -> int:
        """Get the appropriate HTTP status code for this error."""
        # If we have a specific status code from the proxy router, use it
        if self.status_code:
            return self.status_code
        
        # Otherwise, map based on error type
        error_type_mapping = {
            "authentication_error": 401,
            "authorization_error": 403,
            "validation_error": 400,
            "not_found_error": 404,
            "client_error": 400,
            "rate_limit_error": 429,
            "provider_error": 502,
            "server_error": 503,
            "network_error": 503,
            "timeout_error": 504,
            "unknown": 500
        }
        
        return error_type_mapping.get(self.error_type, 500)


# Error substrings from the proxy router that indicate permanent failures
# where retrying the same request will never succeed.
NON_RETRIABLE_ERROR_PATTERNS = [
    "llm tee verification failed",
    "p-node tee attestation failed"
]


def _is_non_retriable_error(response_text: str) -> bool:
    """Return True if the response body contains a known non-retriable error."""
    text_lower = response_text.lower()
    return any(pattern in text_lower for pattern in NON_RETRIABLE_ERROR_PATTERNS)


# On-chain nonce-conflict signatures from the proxy-router signer. Mirror of the
# proxy-router's internal/lib/nonce_manager.go IsNonceError patterns. A burst of
# concurrent on-chain txs from the single consumer wallet collides on nonce; the
# gateway reacts by throttling the wallet (see SessionRoutingService._run_onchain).
NONCE_ERROR_PATTERNS = [
    "nonce too low",
    "nonce too high",
    "replacement transaction underpriced",
    "transaction underpriced",
    "already known",
    "invalid nonce",
    "incorrect nonce",
    "nonce error",
]


def is_nonce_error(message: str) -> bool:
    """Return True if a proxy-router error indicates an on-chain nonce conflict."""
    if not message:
        return False
    text_lower = message.lower()
    return any(pattern in text_lower for pattern in NONCE_ERROR_PATTERNS)


# Backend statuses inside a providerModelError that mean the PROVIDER is
# misconfigured or broken (its own credentials/model config for the backend),
# not the gateway client. Surfacing them as-is would mislead clients — e.g. a
# passed-through 401 makes an OpenAI SDK believe its own gateway API key is
# invalid — so they are remapped to 502 Bad Gateway (upstream failure), which
# also makes them failover-eligible like any other impaired-provider error.
PROVIDER_CONFIG_ERROR_STATUSES = {401, 403, 404}


def remap_provider_upstream_error(status_code: int, response_text: str):
    """Remap provider-backend config failures to (502, "provider_error").

    Applies only to providerModelError bodies (the provider reached its model
    backend and the backend rejected the PROVIDER'S request). Other statuses,
    including 429 (propagated as-is for client backoff) and 400/422 (the
    client's request may genuinely be malformed), are left untouched.

    Returns (status_code, error_type) or None when no remap applies.
    """
    if status_code in PROVIDER_CONFIG_ERROR_STATUSES and "providermodelerror" in response_text.lower():
        return 502, "provider_error"
    return None




# A model, bid or session ID is a 32-byte hex value.
_HEX32_ID_RE = re.compile(r"(?:0x)?[0-9a-fA-F]{64}")

# Characters that have no place in an endpoint path: a query or fragment
# marker, an escape, a backslash, whitespace or a control character.
_NON_PATH_CHARS_RE = re.compile(r"[?#%\\\s\x00-\x1f\x7f]")


def _hex32_path_id(value: Any, name: str) -> str:
    """Return value when it is a 32-byte hex ID, else refuse it with a 400."""
    if not isinstance(value, str) or not _HEX32_ID_RE.fullmatch(value):
        raise ProxyRouterServiceError(
            f"Invalid {name}: expected a 32-byte hex ID",
            status_code=400,
            error_type="validation_error",
        )
    return value


def _checked_endpoint(endpoint: str) -> str:
    """Return the endpoint path without its leading slash, or refuse a malformed one.

    The path is fixed by the calling function and query values go through
    params, so a well-formed path has plain segments only.
    """
    path = endpoint.lstrip("/") if isinstance(endpoint, str) else ""
    segments = path.split("/")
    if (
        not path
        or _NON_PATH_CHARS_RE.search(path)
        or any(segment in ("", ".", "..") for segment in segments)
    ):
        raise ProxyRouterServiceError(
            "Invalid proxy router endpoint",
            status_code=400,
            error_type="validation_error",
        )
    return path


async def _execute_request(
    method: str,
    endpoint: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json_data: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    files: Optional[List] = None,
    data: Optional[Dict[str, Any]] = None,
    timeout: float = 120.0,  # INCREASED from 30s for large token responses
    max_retries: int = 3,
    request_id: Optional[str] = None,
) -> httpx.Response:
    """
    Execute a request to the proxy router with retry logic and authentication.
    
    Args:
        method: HTTP method (GET, POST, etc.)
        endpoint: Endpoint path (without base URL)
        headers: Additional request headers
        json_data: Request body as JSON
        params: Query parameters
        files: List of files for multipart/form-data [(field, (filename, file, content_type))]
        data: Form data for multipart/form-data
        timeout: Request timeout
        max_retries: Maximum number of retry attempts
        
    Returns:
        httpx.Response: The response object
        
    Raises:
        ProxyRouterServiceError: If the request fails after all retries
    """
    req_logger = logger.bind(request_id=request_id)
    endpoint_path = _checked_endpoint(endpoint)
    req_logger.info("Executing proxy router request",
                    method=method,
                    endpoint=endpoint,
                    event_type="proxy_request_start")
    
    # Build headers with authentication
    request_headers = headers or {}
        
    # Set up basic auth
    auth = (settings.PROXY_ROUTER_USERNAME, settings.PROXY_ROUTER_PASSWORD)
    
    # Build full URL
    base_url = settings.PROXY_ROUTER_URL.rstrip('/')
    url = f"{base_url}/{endpoint_path}"
    req_logger.debug("Proxy router request URL", url=url)
    
    if json_data:
        # Don't log the body itself (prompts/tool args are user data);
        # top-level shape is enough for debugging.
        req_logger.debug("Proxy router request body",
                         request_body_keys=sorted(json_data.keys()) if isinstance(json_data, dict) else type(json_data).__name__)
    
    # Use singleton HTTP client for connection pooling and performance
    client = await get_http_client()
    
    for attempt in range(max_retries):
        try:
            req_logger.debug("Making proxy router request attempt",
                        method=method,
                        attempt=attempt+1,
                        max_retries=max_retries)
            
            # Build request kwargs
            request_kwargs = {
                "headers": request_headers,
                "auth": auth,
                "timeout": timeout
            }
            
            # Add body based on type
            if json_data is not None:
                request_kwargs["json"] = json_data
            if params is not None:
                request_kwargs["params"] = params
            if files is not None:
                request_kwargs["files"] = files
            if data is not None:
                request_kwargs["data"] = data
            
            response = await client.request(
                method,
                url,
                **request_kwargs
            )
            
            req_logger.debug("Proxy router response received",
                        status_code=response.status_code,
                        event_type="proxy_response")
            
            # For successful responses, return immediately
            if response.status_code < 400:
                return response
            
            # For client/server errors, raise for status
            response.raise_for_status()
            
        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            if not status_code:
                status_code = response.status_code
            req_logger.warning("HTTP error on proxy router request",
                          attempt=attempt+1,
                          status_code=status_code,
                          url=e.response.url,
                          method=method,
                          error = response.text,
                          event_type="proxy_http_error")
            
            error_type = "http_error"
            if status_code >= 500:
                error_type = "server_error"
            elif status_code == 429:
                # Provider's model backend rate-limited the request; keep it
                # distinguishable from genuine client errors so failover logic
                # and clients can react appropriately.
                error_type = "rate_limit_error"
            elif status_code >= 400:
                error_type = "client_error"

            # Provider-side backend config failures (401/403/404 with a
            # providerModelError body) are the provider's fault, not the
            # client's — surface them as 502 so clients don't mistake them
            # for their own auth/request errors. The original status stays
            # visible in the message body (statusCode).
            remapped = remap_provider_upstream_error(status_code, response.text)
            if remapped:
                req_logger.warning("Remapping provider upstream config error to 502",
                              original_status_code=status_code,
                              event_type="provider_upstream_error_remap")
                status_code, error_type = remapped
            
            # Nonce conflicts are non-retriable HERE: re-sending the identical
            # request never fixes a nonce race. Surfacing it immediately lets the
            # gateway's adaptive wallet throttle engage and do a serialized retry
            # (SessionRoutingService._run_onchain) instead of amplifying the
            # storm with blind backoff retries of a colliding tx.
            non_retriable = _is_non_retriable_error(response.text) or is_nonce_error(response.text)
            if non_retriable:
                req_logger.error(
                    "Non-retriable error detected, skipping remaining retries",
                    status_code=status_code,
                    url=e.response.url,
                    method=method,
                    error=response.text,
                    event_type="proxy_non_retriable_error")
                raise ProxyRouterServiceError(
                    sanitize_error_message(f"HTTP {status_code}: {response.text}"),
                    status_code=status_code,
                    error_type=error_type
                )
            
            if attempt == max_retries - 1:
                req_logger.error("Proxy router request failed after all retries",
                            max_retries=max_retries,
                            url=e.response.url,
                            method=method,
                            error=response.text,
                            status_code=status_code,
                            event_type="proxy_request_failed")
                raise ProxyRouterServiceError(
                    sanitize_error_message(f"HTTP {status_code}: {response.text}"),
                    status_code=status_code,
                    error_type=error_type
                )
            
            # Wait with exponential backoff before retrying
            backoff_time = 1 * (attempt + 1)  # 1, 2, 3... seconds
            req_logger.info("HTTP error, retrying with backoff",
                       backoff_time=backoff_time,
                       attempt=attempt+1,
                       event_type="proxy_retry_backoff")
            await asyncio.sleep(backoff_time)
            
        except httpx.RequestError as e:
            req_logger.warning("Request error on proxy router attempt",
                          attempt=attempt+1,
                          url=url,
                          method=method,
                          error=str(e),
                          event_type="proxy_request_error")
            
            if attempt == max_retries - 1:
                # If this was the last attempt, raise the error
                req_logger.error("Proxy router request failed after all attempts",
                            max_retries=max_retries,
                            error=str(e),
                            event_type="proxy_request_failed")
                raise ProxyRouterServiceError(
                    sanitize_error_message(f"Request failed after {max_retries} attempts: {str(e)}"),
                    error_type="network_error"
                )
            
            # Wait with exponential backoff before retrying
            backoff_time = 1 * (attempt + 1)  # 1, 2, 3... seconds
            req_logger.info("Request error, retrying with backoff",
                       backoff_time=backoff_time,
                       attempt=attempt+1,
                       event_type="proxy_retry_backoff")
            await asyncio.sleep(backoff_time)
    
    # Should never reach here, but just in case
    raise ProxyRouterServiceError(f"Request failed after {max_retries} attempts")


async def openSession(
    *,
    target_model: str,
    session_duration: int = 3600,
    failover: bool = False,
    direct_payment: bool = False,
    omit_provider: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Open a new session with the proxy router.
    
    Args:
        target_model: Blockchain ID of the model (hex string starting with 0x)
        session_duration: Session duration in seconds
        user_id: User ID for logging
        failover: Whether to enable failover
        direct_payment: Whether to use direct payment
        omit_provider: Provider address (0x hex) to exclude from bid
            selection — used by failover to avoid reopening on the provider
            that just failed. Requires a proxy-router that supports the
            omitProvider field (older ones ignore unknown JSON fields).
        
    Returns:
        Dict containing session information including sessionID
        
    Raises:
        ProxyRouterServiceError: If session creation fails
    """
    logger.info("Opening proxy router session",
               target_model=target_model,
               omit_provider=omit_provider,
               event_type="session_open_start")
    
    # Validate model format
    if not target_model.startswith("0x"):
        raise ProxyRouterServiceError(
            f"Invalid blockchain ID format: {target_model}. Expected hex string starting with '0x'",
            status_code=400,
            error_type="validation_error"
        )
    _hex32_path_id(target_model, "model ID")
    
    session_data = {
        "sessionDuration": session_duration,
        "failover": failover,
        "directPayment": direct_payment
    }
    if omit_provider:
        session_data["omitProvider"] = omit_provider
    
    headers = {"Content-Type": "application/json"}
    
    try:
        response = await _execute_request(
            "POST",
            f"blockchain/models/{target_model}/session",
            headers=headers,
            json_data=session_data,
            max_retries=3
        )
        
        result = response.json()
        logger.info("Session created successfully",
                   target_model=target_model,
                   session_id=result.get("sessionID"),
                   event_type="session_created")
        return result
        
    except Exception as e:
        logger.error("Error creating session",
                    target_model=target_model,
                    error=str(e),
                    event_type="session_creation_error")
        raise ProxyRouterServiceError(f"Failed to create session: {str(e)}")


def is_session_already_closed_error(error_message: str) -> bool:
    """
    Check if an error message indicates the session is already closed.
    
    Args:
        error_message: The error message from the proxy router
        
    Returns:
        bool: True if the error indicates session is already closed
    """
    already_closed_indicators = [
        "SessionAlreadyClosed",
        "session already closed",
        "session is already closed",
    ]
    error_lower = error_message.lower()
    return any(indicator.lower() in error_lower for indicator in already_closed_indicators)


async def closeSession(session_id: str) -> Dict[str, Any]:
    """
    Close an existing session.
    
    Args:
        session_id: ID of the session to close
        
    Returns:
        Dict containing closure response. Returns {"success": True, "already_closed": True}
        if the session was already closed.
        
    Raises:
        ProxyRouterServiceError: If session closure fails (except for already-closed sessions)
    """
    _hex32_path_id(session_id, "session ID")
    logger.info("Closing proxy router session",
               session_id=session_id,
               event_type="session_close_start")
    
    try:
        # Use max_retries=1 to avoid unnecessary retries on already-closed sessions
        # If it fails, we check the error and handle SessionAlreadyClosed gracefully
        response = await _execute_request(
            "POST",
            f"blockchain/sessions/{session_id}/close",
            max_retries=1
        )
        
        # Handle successful closure
        if response.status_code == 200:
            try:
                result = response.json()
                logger.info("Session closed successfully with JSON response",
                           session_id=session_id,
                           response_data=result,
                           event_type="session_closed_json")
                return result
            except json.JSONDecodeError:
                # Some endpoints may not return JSON
                logger.info("Session closed successfully (no JSON response)",
                           session_id=session_id,
                           event_type="session_closed_no_json")
                return {"success": True}
        elif response.status_code == 204:
            logger.info("Session closed successfully (204 No Content)",
                       session_id=session_id,
                       event_type="session_closed_no_content")
            return {"success": True}
        else:
            raise ProxyRouterServiceError(
                f"Unexpected response status: {response.status_code}",
                status_code=response.status_code,
                error_type="server_error" if response.status_code >= 500 else "client_error"
            )
        
    except ProxyRouterServiceError as e:
        # Check if this is a "session already closed" error
        if is_session_already_closed_error(str(e)):
            logger.info("Session was already closed on blockchain",
                       session_id=session_id,
                       event_type="session_already_closed")
            return {"success": True, "already_closed": True}
        
        logger.error("Error closing session",
                    session_id=session_id,
                    error=str(e),
                    event_type="session_close_error")
        raise
        
    except Exception as e:
        # Check if this is a "session already closed" error
        error_str = str(e)
        if is_session_already_closed_error(error_str):
            logger.info("Session was already closed on blockchain",
                       session_id=session_id,
                       event_type="session_already_closed")
            return {"success": True, "already_closed": True}
        
        logger.error("Error closing session",
                    session_id=session_id,
                    error=error_str,
                    event_type="session_close_error")
        raise ProxyRouterServiceError(f"Failed to close session: {error_str}")


async def getSessionStatus(session_id: str) -> Dict[str, Any]:
    """
    Get the status of a session.
    
    Args:
        session_id: ID of the session to check
        
    Returns:
        Dict containing session status information
        
    Raises:
        ProxyRouterServiceError: If status check fails
    """
    _hex32_path_id(session_id, "session ID")
    logger.info("Getting session status",
               session_id=session_id,
               event_type="session_status_check_start")
    
    try:
        response = await _execute_request(
            "GET",
            f"blockchain/sessions/{session_id}",
            max_retries=2
        )
        
        result = response.json()
        logger.info("Session status retrieved successfully",
                   session_id=session_id,
                   status_data=result,
                   event_type="session_status_retrieved")
        return result
        
    except Exception as e:
        logger.error("Error getting session status",
                    session_id=session_id,
                    error=str(e),
                    event_type="session_status_error")
        raise ProxyRouterServiceError(f"Failed to get session status: {str(e)}")


async def getBidDetails(bid_id: str) -> Dict[str, Any]:
    """
    Get details of a specific bid.
    
    Args:
        bid_id: ID of the bid to get details for
        
    Returns:
        Dict containing bid details
        
    Raises:
        ProxyRouterServiceError: If getting bid details fails
    """
    _hex32_path_id(bid_id, "bid ID")
    logger.info("Getting bid details",
               bid_id=bid_id,
               event_type="bid_details_fetch_start")
    
    try:
        response = await _execute_request(
            "GET",
            f"blockchain/bids/{bid_id}",
            max_retries=2
        )
        
        result = response.json()
        logger.info("Bid details retrieved successfully",
                   bid_id=bid_id,
                   bid_data=result,
                   event_type="bid_details_retrieved")
        return result
        
    except Exception as e:
        logger.error("Error getting bid details",
                    bid_id=bid_id,
                    error=str(e),
                    event_type="bid_details_error")
        raise ProxyRouterServiceError(f"Failed to get bid details: {str(e)}")


async def createBidSession(
    *,
    bid_id: str,
    session_data: Dict[str, Any],
    user_id: int,
    chain_id: Optional[str] = None,
    contract_address: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a session for a specific bid.
    
    Args:
        bid_id: ID of the bid to create session for
        session_data: Session configuration data
        user_id: User ID for logging
        chain_id: Blockchain chain ID (optional)
        contract_address: Contract address (optional)
        
    Returns:
        Dict containing session information including sessionID
        
    Raises:
        ProxyRouterServiceError: If session creation fails
    """
    _hex32_path_id(bid_id, "bid ID")
    logger.info("Creating bid session",
               bid_id=bid_id,
               user_id=user_id,
               event_type="bid_session_creation_start")
    
    # Build headers with additional blockchain info
    headers = {"Content-Type": "application/json"}
    if chain_id:
        headers["X-Chain-ID"] = chain_id
    if contract_address:
        headers["X-Contract-Address"] = contract_address
    
    try:
        response = await _execute_request(
            "POST",
            f"blockchain/bids/{bid_id}/session",
            headers=headers,
            json_data=session_data,
            max_retries=3
        )
        
        result = response.json()
        logger.info("Bid session created successfully",
                   bid_id=bid_id,
                   session_id=result.get("sessionID"),
                   event_type="bid_session_created")
        return result
        
    except Exception as e:
        logger.error("Error creating bid session",
                    bid_id=bid_id,
                    error=str(e),
                    event_type="bid_session_creation_error")
        raise ProxyRouterServiceError(f"Failed to create bid session: {str(e)}")


async def openSessionByBid(
    *,
    bid_id: str,
    session_duration: int = 3600,
) -> Dict[str, Any]:
    """Open a session on a specific bid (cheapest-bid path for APIGW)."""
    if not bid_id or not str(bid_id).startswith("0x"):
        raise ProxyRouterServiceError(
            f"Invalid bid ID format: {bid_id}. Expected hex string starting with '0x'",
            status_code=400,
            error_type="validation_error",
        )

    _hex32_path_id(bid_id, "bid ID")

    logger.info(
        "Opening proxy router session by bid",
        bid_id=bid_id,
        session_duration=session_duration,
        event_type="bid_session_open_start",
    )
    try:
        response = await _execute_request(
            "POST",
            f"blockchain/bids/{bid_id}/session",
            headers={"Content-Type": "application/json"},
            json_data={"sessionDuration": session_duration},
            timeout=settings.PROXY_ROUTER_SESSION_OPEN_TIMEOUT,
            max_retries=3,
        )
        result = response.json()
        logger.info(
            "Bid session opened successfully",
            bid_id=bid_id,
            session_id=result.get("sessionID"),
            event_type="bid_session_opened",
        )
        return result
    except Exception as e:
        logger.error(
            "Error opening session by bid",
            bid_id=bid_id,
            error=str(e),
            event_type="bid_session_open_error",
        )
        raise ProxyRouterServiceError(f"Failed to open bid session: {str(e)}")


async def getModels(headers: Optional[Dict[str, str]] = None) -> httpx.Response:
    """Call the proxy router /v1/models endpoint and return the response.

    Uses the new retry logic and authentication system.
    """
    logger.info("Getting available models from proxy router",
               event_type="proxy_models_fetch_start")
    
    try:
        response = await _execute_request(
            "GET",
            "v1/models",
            headers=headers,
            timeout=5.0,
            max_retries=2
        )
        return response
    except Exception as e:
        logger.error("Error getting models from proxy router",
                    error=str(e),
                    event_type="proxy_models_fetch_error")
        raise ProxyRouterServiceError(f"Failed to get models: {str(e)}")


def _basic_auth_header_from_settings() -> Dict[str, str]:
    auth_str = f"{settings.PROXY_ROUTER_USERNAME}:{settings.PROXY_ROUTER_PASSWORD}"
    auth_b64 = base64.b64encode(auth_str.encode("ascii")).decode("ascii")
    return {"authorization": f"Basic {auth_b64}"}


async def chatCompletions(
    *,
    session_id: str,
    messages: list,
    request_id: str = None,
    **kwargs
) -> httpx.Response:
    """
    Send a non-streaming chat completions request to the proxy router.
    
    Args:
        session_id: Session ID for the chat request
        messages: List of chat messages
        **kwargs: Additional parameters for the chat completion
        
    Returns:
        httpx.Response: The response object (non-streaming)
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    req_logger = logger.bind(request_id=request_id, session_id=session_id)
    req_logger.info("Chat completions request",
               message_count=len(messages),
               event_type="chat_completions_start")
    
    # Build the request payload
    payload = {
        "messages": messages,
        "stream": False,
        **kwargs
    }
    
    # Build headers
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "session_id": session_id,
    }
    if request_id:
        headers["X-Request-Id"] = request_id
    
    # Add basic auth
    auth_str = f"{settings.PROXY_ROUTER_USERNAME}:{settings.PROXY_ROUTER_PASSWORD}"
    auth_b64 = base64.b64encode(auth_str.encode("ascii")).decode("ascii")
    headers["authorization"] = f"Basic {auth_b64}"
    
    try:
        # For non-streaming requests, use the standard retry logic
        # Increased timeout for large token responses (user experiencing issues at ~7K tokens)
        response = await _execute_request(
            "POST",
            f"v1/chat/completions",
            headers=headers,
            json_data=payload,
            timeout=settings.PROXY_ROUTER_CHAT_TIMEOUT,
            max_retries=1,   # Reduced retries since timeout is longer,
            request_id=request_id,
        )
        return response
            
    except Exception as e:
        req_logger.error("Chat completions error",
                    error=str(e),
                    event_type="chat_completions_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to send chat completions: {str(e)}"))


@asynccontextmanager
async def chatCompletionsStream(
    *,
    session_id: str,
    messages: list,
    request_id: str = None,
    **kwargs
) -> AsyncIterator[httpx.Response]:
    """
    Create a streaming chat completions request.
    
    Args:
        session_id: Session ID for the chat request
        messages: List of chat messages
        **kwargs: Additional parameters for the chat completion
        
    Yields:
        httpx.Response: The streaming response object
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    req_logger = logger.bind(request_id=request_id, session_id=session_id)
    req_logger.info("Chat completions stream request",
               message_count=len(messages),
               event_type="chat_completions_stream_start")
    
    # Build the request payload
    payload = {
        "messages": messages,
        "stream": True,
        **kwargs
    }
    
    # Build headers
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "session_id": session_id,
    }
    if request_id:
        headers["X-Request-Id"] = request_id
    
    # Add basic auth
    auth_str = f"{settings.PROXY_ROUTER_USERNAME}:{settings.PROXY_ROUTER_PASSWORD}"
    auth_b64 = base64.b64encode(auth_str.encode("ascii")).decode("ascii")
    headers["authorization"] = f"Basic {auth_b64}"
    
    # Build URL with session_id parameter
    url = f"{settings.PROXY_ROUTER_URL.rstrip('/')}/v1/chat/completions"
    
    try:
        async with httpx.AsyncClient() as client:
            async with client.stream(
                "POST",
                url,
                json=payload,
                headers=headers,
                timeout=settings.PROXY_ROUTER_STREAM_TIMEOUT,
            ) as response:
                # Check for errors
                if response.status_code >= 400:
                    # Read the error response body to get detailed error information
                    error_body = await response.aread()
                    error_text = error_body.decode("utf-8", errors="replace")
                    status_code = response.status_code
                    if status_code >= 500:
                        error_type = "server_error"
                    elif status_code == 429:
                        error_type = "rate_limit_error"
                    else:
                        error_type = "client_error"
                    remapped = remap_provider_upstream_error(status_code, error_text)
                    if remapped:
                        req_logger.warning("Remapping provider upstream config error to 502",
                                      original_status_code=status_code,
                                      event_type="provider_upstream_error_remap")
                        status_code, error_type = remapped
                    raise ProxyRouterServiceError(
                        sanitize_error_message(f"HTTP {status_code}: {error_text}"),
                        status_code=status_code,
                        error_type=error_type
                    )
                yield response
                
    except Exception as e:
        req_logger.error("Chat completions stream error",
                    error=str(e),
                    event_type="chat_completions_stream_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to create chat completions stream: {str(e)}"))


async def embeddings(
    *,
    session_id: str,
    input_data: Any,
    encoding_format: Optional[str] = "float",
    dimensions: Optional[int] = None,
    user: Optional[str] = None
) -> httpx.Response:
    """
    Send an embeddings request to the proxy router.
    
    Args:
        session_id: Session ID for the embeddings request
        input_data: Text input(s) to embed (string or list of strings)
        encoding_format: Encoding format for embeddings
        dimensions: Number of dimensions (optional)
        user: User identifier (optional)
        
    Returns:
        httpx.Response: The response object
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    logger.info("Embeddings request",
               session_id=session_id,
               event_type="embeddings_request_start")
    
    # Build the request payload
    payload = {
        "input": input_data,
        "encoding_format": encoding_format
    }
    
    if dimensions:
        payload["dimensions"] = dimensions
    if user:
        payload["user"] = user
    
    # Build headers
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "session_id": session_id,
    }
    
    try:
        response = await _execute_request(
            "POST",
            "v1/embeddings",
            headers=headers,
            json_data=payload,
            timeout=60.0,
            max_retries=3
        )
        return response
            
    except Exception as e:
        logger.error("Embeddings request error",
                    session_id=session_id,
                    error=str(e),
                    event_type="embeddings_request_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to send embeddings request: {str(e)}"))


async def audio_transcription(
    *,
    session_id: str,
    file: Optional[Any] = None,
    s3_presigned_url: Optional[str] = None,
    prompt: Optional[str] = None,
    temperature: Optional[float] = None,
    language: Optional[str] = None,
    response_format: Optional[str] = "json",
    timestamp_granularities: Optional[List[str]] = None,
    output_content: Optional[str] = None,
    enable_diarization: Optional[bool] = False
) -> httpx.Response:
    """
    Send an audio transcription request to the proxy router.
    
    Args:
        session_id: Session ID for the transcription request
        file: Audio file to transcribe (UploadFile object)
        s3_presigned_url: Pre-signed URL for secure file access
        prompt: Optional text to guide the transcription
        temperature: Temperature for sampling (0.0 - 1.0)
        language: Language of the audio (ISO-639-1 format)
        response_format: Response format (json, text, srt, verbose_json, vtt)
        timestamp_granularities: List of timestamp granularities (word, segment)
        output_content: Output content type
        enable_diarization: Enable speaker diarization
        
    Returns:
        httpx.Response: The response object
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    logger.info("Audio transcription request",
               session_id=session_id,
               response_format=response_format,
               event_type="audio_transcription_request_start")
    
    headers = {
        "session_id": session_id,
    }
    
    # Prepare multipart form data
    files = {}
    data = {}
    
    if file:
        # Handle file upload
        files["file"] = (file.filename, file.file, file.content_type)
    
    if s3_presigned_url:
        data["s3_presigned_url"] = s3_presigned_url
    
    if prompt:
        data["prompt"] = prompt
    
    if temperature is not None:
        data["temperature"] = str(temperature)
    
    if language:
        data["language"] = language
    
    if response_format:
        data["response_format"] = response_format
    
    if timestamp_granularities:
        for granularity in timestamp_granularities:
            data["timestamp_granularities[]"] = granularity
    
    if output_content:
        data["output_content"] = output_content
    
    if enable_diarization is not None:
        data["enable_diarization"] = str(enable_diarization).lower()
    
    try:
        # Prepare multipart files
        multipart_files = []
        
        if file:
            multipart_files.append(("file", (file.filename, file.file, file.content_type)))
        else:
            multipart_files.append(("_multipart", ("", io.BytesIO(b""), "application/octet-stream")))
        
        # Use _execute_request for retry logic and error handling
        response = await _execute_request(
            "POST",
            "v1/audio/transcriptions",
            headers=headers,
            files=multipart_files,
            data=data,
            timeout=120.0,
            max_retries=3
        )
        
        logger.info("Audio transcription response received",
                   status_code=response.status_code,
                   event_type="audio_transcription_response_received")
        
        return response
            
    except Exception as e:
        logger.error("Audio transcription request error",
                    session_id=session_id,
                    error=str(e),
                    event_type="audio_transcription_request_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to send audio transcription request: {str(e)}"))


async def audio_speech(
    *,
    session_id: str,
    input: str,
    voice: Optional[str] = None,
    response_format: Optional[str] = None,
    speed: Optional[float] = None
) -> httpx.Response:
    """
    Send an audio speech (TTS) request to the proxy router.
    
    Args:
        session_id: Session ID for the speech request
        input: Text to convert to speech
        voice: Voice to use for speech generation (optional)
        response_format: Audio format (mp3, opus, aac, flac, wav, pcm) (optional)
        speed: Speech speed (0.25 - 4.0) (optional)
        
    Returns:
        httpx.Response: The response object with binary audio data
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    logger.info("Audio speech request",
               session_id=session_id,
               response_format=response_format,
               voice=voice,
               speed=speed,
               event_type="audio_speech_request_start")
    
    # Build the request payload with only required field
    payload = {
        "input": input
    }
    
    # Add optional parameters if provided
    if voice:
        payload["voice"] = voice
    if response_format:
        payload["response_format"] = response_format
    if speed is not None:
        payload["speed"] = speed

    # Build headers
    headers = {
        "Content-Type": "application/json",
        "session_id": session_id,
    }
    
    try:
        # Use _execute_request for retry logic and error handling
        response = await _execute_request(
            "POST",
            "v1/audio/speech",
            headers=headers,
            json_data=payload,
            timeout=120.0,
            max_retries=3
        )
        
        logger.info("Audio speech response received",
                   status_code=response.status_code,
                   event_type="audio_speech_response_received")
        
        return response
            
    except Exception as e:
        logger.error("Audio speech request error",
                    session_id=session_id,
                    error=str(e),
                    event_type="audio_speech_request_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to send audio speech request: {str(e)}"))


# Node video job ids are "vjob_<hex>". Anything else (empty, a slash) could
# reach GET v1/video/jobs, the node's list of every gateway user's jobs.
_VIDEO_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_HTTP_STATUS_PREFIX_RE = re.compile(r"^HTTP \d{3}: ")

# The node's quote does not decode the image: a placeholder prices a clip with
# a first frame without sending the image twice.
VIDEO_QUOTE_IMAGE_PLACEHOLDER = "first-frame"


def _node_video_error(message: str) -> Tuple[str, bool]:
    """The error text out of an _execute_request message, and whether the
    body was the node's own ``{"error": "..."}`` JSON (every node video
    route answers its errors so)."""
    body = _HTTP_STATUS_PREFIX_RE.sub("", message or "", count=1).strip()
    try:
        parsed = json.loads(body)
    except ValueError:
        return body, False
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, str):
            return (error.strip() or body), True
        if isinstance(error, dict):
            error = error.get("message")
            if isinstance(error, str) and error.strip():
                return error.strip(), False
    return body, False


def _video_proxy_error(e: ProxyRouterServiceError) -> ProxyRouterServiceError:
    """Same status_code and error_type, with the node's own error text as
    message and node_error_body set when the node itself answered.

    Network errors (no status_code) keep their message.
    """
    message, node_error_body = e.message, False
    if e.status_code:
        message, node_error_body = _node_video_error(e.message)
    return ProxyRouterServiceError(
        message,
        status_code=e.status_code,
        error_type=e.error_type,
        node_error_body=node_error_body,
    )


def _video_job_body(request: Dict[str, Any]) -> Dict[str, Any]:
    """Node CreateRequest fields with None values left out."""
    return {k: v for k, v in request.items() if v is not None}


async def videoQuote(
    *,
    model_id: str,
    request: Dict[str, Any],
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Price a video clip: POST v1/video/quote.

    Args:
        model_id: Blockchain ID of the video model (hex string starting with 0x)
        request: Node job fields (prompt, duration_seconds, aspect_ratio,
            resolution, generate_audio, image_url, image_b64). Not mutated;
            image_b64 is sent as a placeholder.
        request_id: Request ID for tracing

    Returns:
        Dict: ``{"object": "list", "data": [quote, ...]}`` in rating order.

    Raises:
        ProxyRouterServiceError: If the request fails. Node errors keep their
            status_code; the message is the node's error text.
    """
    req_logger = logger.bind(request_id=request_id, model_id=model_id)
    req_logger.info("Video quote request",
                    event_type="video_quote_start")

    payload = _video_job_body(request)
    if payload.get("image_b64"):
        payload["image_b64"] = VIDEO_QUOTE_IMAGE_PLACEHOLDER
    payload["model"] = model_id

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if request_id:
        headers["X-Request-Id"] = request_id

    try:
        response = await _execute_request(
            "POST",
            "v1/video/quote",
            headers=headers,
            json_data=payload,
            timeout=30.0,
            max_retries=2,
            request_id=request_id,
        )
        result = response.json()
        if not isinstance(result, dict):
            raise ProxyRouterServiceError(
                "Unexpected video quote response from proxy router",
                error_type="server_error",
            )
        data = result.get("data")
        req_logger.info("Video quote received",
                        quote_count=len(data) if isinstance(data, list) else 0,
                        event_type="video_quote_received")
        return result

    except ProxyRouterServiceError as e:
        req_logger.error("Video quote error",
                         status_code=e.status_code,
                         error=str(e),
                         event_type="video_quote_error")
        raise _video_proxy_error(e) from e
    except Exception as e:
        req_logger.error("Video quote error",
                         error=str(e),
                         event_type="video_quote_error")
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to get video quote: {str(e)}"))


async def createVideoJob(
    *,
    session_id: str,
    request: Dict[str, Any],
    request_id: Optional[str] = None,
    timeout: float = 300.0,
) -> Dict[str, Any]:
    """
    Submit a video clip on an open session: POST v1/video/jobs.

    Sent ONCE (max_retries=1): the node already resends to the provider with
    the same job id, and a second submit would start a second render.

    Args:
        session_id: Session opened for this clip (hex32)
        request: Node job fields; a ``model`` key is dropped (the job takes
            its model from the session)
        request_id: Request ID for tracing, sent as X-Request-Id
        timeout: Request timeout in seconds. The node's worst case is about
            2 x 60 s plus TEE attestation; callers pass
            settings.PROXY_ROUTER_VIDEO_SUBMIT_TIMEOUT.

    Returns:
        Dict: the node Job. An empty vendor_task_id means the provider was
        unreachable and the node resends the job itself.

    Raises:
        ProxyRouterServiceError: On any failure. Node errors keep their
            status_code (400, 404, 422, 502, 503); the message is the node's
            error text, and node_error_body is True only when the node itself
            answered (a reverse proxy's 502 page is not a node refusal). A
            timeout or network error has no status_code.
    """
    req_logger = logger.bind(request_id=request_id, session_id=session_id)
    req_logger.info("Video job create request",
                    event_type="video_job_create_start")

    payload = _video_job_body(request)
    payload.pop("model", None)

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "session_id": session_id,
    }
    if request_id:
        headers["X-Request-Id"] = request_id

    try:
        response = await _execute_request(
            "POST",
            "v1/video/jobs",
            headers=headers,
            json_data=payload,
            timeout=timeout,
            max_retries=1,
            request_id=request_id,
        )
        job = response.json()
        if not isinstance(job, dict) or not job.get("id"):
            raise ProxyRouterServiceError(
                "Unexpected video job response from proxy router",
                error_type="server_error",
            )
        req_logger.info("Video job created",
                        node_job_id=job.get("id"),
                        status=job.get("status"),
                        vendor_confirmed=bool(job.get("vendor_task_id")),
                        event_type="video_job_created")
        return job

    except ProxyRouterServiceError as e:
        req_logger.error("Video job create error",
                         status_code=e.status_code,
                         error=str(e),
                         event_type="video_job_create_error")
        raise _video_proxy_error(e) from e
    except Exception as e:
        req_logger.error("Video job create error",
                         error=str(e),
                         event_type="video_job_create_error")
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to create video job: {str(e)}"))


async def getVideoJob(job_id: str) -> Dict[str, Any]:
    """
    Read one video job: GET v1/video/jobs/{id}.

    A node-local read (the node polls the provider itself). The returned Job
    may carry video_url, a vendor bearer link: never log it.

    Args:
        job_id: Node job id (``vjob_...``)

    Returns:
        Dict: the node Job.

    Raises:
        ProxyRouterServiceError: If the request fails. 404 means the node does
            not know the job; a network error has no status_code. An invalid
            job_id is refused locally with status_code 400.
    """
    if not isinstance(job_id, str) or not _VIDEO_JOB_ID_RE.fullmatch(job_id):
        raise ProxyRouterServiceError(
            "Invalid video job id",
            status_code=400,
            error_type="validation_error",
        )

    try:
        response = await _execute_request(
            "GET",
            f"v1/video/jobs/{job_id}",
            headers={"Accept": "application/json"},
            timeout=10.0,
            max_retries=2,
        )
        job = response.json()
        if not isinstance(job, dict):
            raise ProxyRouterServiceError(
                "Unexpected video job response from proxy router",
                error_type="server_error",
            )
        logger.debug("Video job read",
                     node_job_id=job_id,
                     status=job.get("status"),
                     event_type="video_job_read")
        return job

    except ProxyRouterServiceError as e:
        logger.warning("Video job read error",
                       node_job_id=job_id,
                       status_code=e.status_code,
                       error=str(e),
                       event_type="video_job_read_error")
        raise _video_proxy_error(e) from e
    except Exception as e:
        logger.warning("Video job read error",
                       node_job_id=job_id,
                       error=str(e),
                       event_type="video_job_read_error")
        raise ProxyRouterServiceError(sanitize_error_message(f"Failed to get video job: {str(e)}"))


async def getAllModels() -> httpx.Response:
    """
    Get all models from the blockchain.
    
    Returns:
        httpx.Response: The response object containing all models
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    logger.info("Getting all models from blockchain",
               event_type="get_all_models_start")
    
    try:
        response = await _execute_request(
            "GET",
            "blockchain/models",
            timeout=10.0,
            max_retries=2
        )
        return response
    except Exception as e:
        logger.error("Error getting all models from blockchain",
                    error=str(e),
                    event_type="get_all_models_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to get all models: {str(e)}")


async def getRatedBids(model_id: str) -> httpx.Response:
    """
    Get rated bids for a specific model.
    
    Args:
        model_id: The blockchain ID (hex) of the model
        
    Returns:
        httpx.Response: The response object containing rated bids
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    _hex32_path_id(model_id, "model ID")
    logger.info("Getting rated bids for model",
               model_id=model_id,
               event_type="get_rated_bids_start")
    
    try:
        response = await _execute_request(
            "GET",
            f"blockchain/models/{model_id}/bids/rated",
            timeout=10.0,
            max_retries=2
        )
        return response
    except Exception as e:
        logger.error("Error getting rated bids for model",
                    model_id=model_id,
                    error=str(e),
                    event_type="get_rated_bids_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to get rated bids for model {model_id}: {str(e)}")


async def getProviders() -> list:
    logger.info("Getting providers from blockchain",
               event_type="get_providers_start")

    try:
        # Single attempt: the caller negative-caches failures, so retries only add latency
        response = await _execute_request(
            "GET",
            "blockchain/providers",
            timeout=10.0,
            max_retries=1
        )
        data = response.json()
        providers = data.get("providers") if isinstance(data, dict) else None
        return providers or []
    except Exception as e:
        logger.error("Error getting providers from blockchain",
                    error=str(e),
                    event_type="get_providers_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to get providers: {str(e)}")


async def pingProvider(provider_addr: str, provider_url: str) -> dict:
    logger.info("Pinging provider via proxy router",
               provider_addr=provider_addr,
               provider_url=provider_url,
               event_type="ping_provider_start")

    try:
        response = await _execute_request(
            "POST",
            "proxy/provider/ping",
            headers={"Content-Type": "application/json"},
            json_data={"providerAddr": provider_addr, "providerUrl": provider_url},
            timeout=10.0,
            max_retries=1
        )
        data = response.json()
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.error("Error pinging provider via proxy router",
                    provider_addr=provider_addr,
                    provider_url=provider_url,
                    error=str(e),
                    event_type="ping_provider_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to ping provider {provider_addr}: {str(e)}")


async def getBlockchainBalance() -> httpx.Response:
    """
    Get ETH and MOR balance of the proxy-router's configured wallet.

    GET /blockchain/balance — returns ``{"mor": "<wei string>", "eth": "..."}``.

    Raises:
        ProxyRouterServiceError: If the request fails
    """
    logger.info("Getting blockchain wallet balance",
               event_type="get_blockchain_balance_start")
    try:
        response = await _execute_request(
            "GET",
            "blockchain/balance",
            timeout=10.0,
            max_retries=2,
        )
        return response
    except Exception as e:
        logger.error("Error getting blockchain wallet balance",
                    error=str(e),
                    event_type="get_blockchain_balance_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to get blockchain balance: {str(e)}")


async def getBlockchainPool() -> httpx.Response:
    """
    Get the delegate-staking pool of the proxy-router's configured wallet.

    GET /blockchain/pool — ``availableStake`` (wei string) is the stake the
    pool's next session can draw now. A proxy-router without pool support
    answers 404, and one on a Diamond without the Stage 1 cut answers 501.
    Single attempt: callers treat any failure as an empty pool.

    Raises:
        ProxyRouterServiceError: If the request fails
    """
    try:
        return await _execute_request(
            "GET",
            "blockchain/pool",
            timeout=10.0,
            max_retries=1,
        )
    except Exception as e:
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to get blockchain pool: {str(e)}")


async def getProxyRouterConfig() -> httpx.Response:
    """
    Get the proxy-router's running config.

    GET /config — ``GatewayCapabilities`` lists the features a companion
    gateway can rely on. Needs the ``system_config`` permission. Single
    attempt: callers treat any failure as no capabilities.

    Raises:
        ProxyRouterServiceError: If the request fails
    """
    try:
        return await _execute_request(
            "GET",
            "config",
            timeout=10.0,
            max_retries=1,
        )
    except Exception as e:
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to get proxy-router config: {str(e)}")


async def approveSpending(
    *,
    spender: str,
    amount: int,
    user_id: int,
) -> httpx.Response:
    """
    Approve a contract to spend MOR tokens on behalf of the user.
    
    Args:
        spender: The contract address to approve as spender
        amount: The amount to approve
        user_id: User ID for logging
        
    Returns:
        httpx.Response: The response object
        
    Raises:
        ProxyRouterServiceError: If the request fails
    """
    logger.info("Approving spending",
               spender=spender,
               amount=amount,
               user_id=user_id,
               event_type="approve_spending_start")
    
    # Build query parameters
    params = {
        "spender": spender,
        "amount": amount
    }
    
    try:
        response = await _execute_request(
            "POST",
            "blockchain/approve",
            params=params,
            timeout=30.0,
            max_retries=3
        )
        return response
    except Exception as e:
        logger.error("Error approving spending",
                    spender=spender,
                    amount=amount,
                    user_id=user_id,
                    error=str(e),
                    event_type="approve_spending_error")
        if isinstance(e, ProxyRouterServiceError):
            raise
        raise ProxyRouterServiceError(f"Failed to approve spending: {str(e)}")


async def healthcheck() -> httpx.Response:
    """GET /healthcheck on proxy router with retry logic."""
    logger.info("Performing proxy router health check",
               event_type="proxy_health_check_start")
    
    try:
        response = await _execute_request(
            "GET",
            "healthcheck",
            timeout=5.0,
            max_retries=2
        )
        return response
    except Exception as e:
        logger.error("Proxy router health check failed",
                    error=str(e),
                    event_type="proxy_health_check_failed")
        raise ProxyRouterServiceError(f"Health check failed: {str(e)}")




