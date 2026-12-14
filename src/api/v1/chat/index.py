# Chat routes 
"""
This module handles chat completion endpoints for the API gateway.

Key behaviors:
- Respects client's 'stream' parameter in requests (true/false)
- Returns streaming responses only when requested (stream=true)
- Returns regular JSON responses when streaming is not requested (stream=false)
- Warning: Tool calling may require streaming with some models
- Billing: Both streaming and non-streaming requests check balance and create usage holds
- Rate limiting: RPM and TPM limits are applied before processing
"""

from fastapi import APIRouter, Body, Depends, HTTPException, status, Request
from fastapi.responses import StreamingResponse, JSONResponse

from typing import Annotated, Optional
import asyncio
import copy
import json
import uuid

from ....dependencies import get_api_key_user, get_current_api_key
from ....db.database import get_db
from ....db.models import User, APIKey
from ....core.model_routing import model_router
from ....services import (
    session_routing_service,
    NoSessionAvailableError,
    SessionOpenError,
    SessionPoolBusyError,
    SessionGatewayCapacityError,
)
from ....services.billing_service import billing_service
from ....services.token_estimation_service import token_estimation_service
from ....services.rate_limiting import (
    rate_limit_service,
    RateLimitResult,
    RateLimitStatus,
)
from ....schemas.billing import UsageHoldRequest, UsageFinalizeRequest, UsageVoidRequest
from ....core.client_ip import resolve_client_ip, resolve_user_agent
from ....core.config import settings
from ....core.logging_config import get_api_logger
from ....schemas import openai as openai_schemas
from .chat_models import ChatCompletionRequest
from .chat_utils import (
    log_tool_request_details,
    finalize_request_body,
)
from .chat_streaming import build_stream_generator, StreamingBillingParams
from .chat_non_streaming import handle_non_streaming_request
from .request_translation import (
    translate_for_session,
    CANONICAL_FIELDS,
    translation_requested,
    set_request_translation,
    translation_gate_headers,
)
from .web_search_translation import TOOLS_PARAM, WEB_SEARCH_FIELDS
from .unlisted_params import unlisted_headers
from .chat_exceptions import (
    ChatError,
    InsufficientBalanceError,
    BillingError,
    SessionNotFoundError,
    SessionCreationError,
    ModelBusyError,
    ModelUnavailableError,
    GatewayError,
    RateLimitError,
    handle_chat_error,
    model_routing_chat_error,
)
from src.core.model_errors import ModelRoutingError

router = APIRouter(tags=["Chat"])

# "Try it out" in /docs pre-fills the body from this example. Without one,
# swagger-ui samples the nullable temperature/top_p as 0 and would send them.
CHAT_REQUEST_EXAMPLES = {
    "minimal": {
        "summary": "Model and messages only",
        "description": "temperature and top_p are left out, so the provider's defaults for the model apply.",
        "value": {"model": "llama-3.3-70b", "messages": [{"role": "user", "content": "Hello"}]},
    },
}


@router.post(
    "/completions",
    responses={
        400: {
            "model": openai_schemas.ChatErrorResponse,
            "description": "Refused before forwarding: error.code is model_routing_error. "
                           "X-Morpheus-Error repeats the code.",
        },
    },
)
async def create_chat_completion(
    request_data: Annotated[ChatCompletionRequest, Body(openapi_examples=CHAT_REQUEST_EXAMPLES)],
    request: Request,
    user: User = Depends(get_api_key_user),
    db_api_key: APIKey = Depends(get_current_api_key)
):
    """
    Create a chat completion with automatic session creation if enabled.
    
    Supports both streaming and non-streaming responses based on the 'stream' parameter.
    Tool calling is supported but may work better with streaming enabled.
    
    Billing is applied to both streaming and non-streaming requests:
    - Balance is checked before the request starts
    - 402 Payment Required is returned if insufficient credits
    - Usage is finalized after completion with actual token counts
    - Holds are voided on failures or disconnects
    """
    logger = get_api_logger()
    request_id = str(uuid.uuid4())[:8]
    
    chat_logger = logger.bind(
        endpoint="create_chat_completion",
        user_id=user.id,
        request_id=request_id,
    )

    # Before rate limits, billing and session opening: their ChatErrors carry
    # the gate headers, which must reflect this request's opt-in.
    set_request_translation(translation_requested(request.headers))

    chat_logger.info(
        "New chat completion request received",
        model=request_data.model,
        stream_requested=request_data.stream,
        api_key_id=db_api_key.id,
        client_ip=resolve_client_ip(request),
        user_agent=resolve_user_agent(request),
        event_type="chat_completion_request_start",
    )
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    chat_logger.info(
        "Processing chat completion request for user",
        api_key_id=db_api_key.id,
        event_type="chat_request_processing",
    )
    
    json_body = request_data.model_dump(exclude_none=True)
    
    # Check rate limits before processing
    rate_limit_result = await _check_rate_limits(
        user=user,
        db_api_key=db_api_key,
        model=request_data.model,
        messages=json_body.get("messages", []),
        chat_logger=chat_logger,
        request_id=request_id,
    )
    has_tools = bool(json_body.get("tools"))
    should_stream = request_data.stream or False
    
    if has_tools and not should_stream:
        chat_logger.warning(
            "Tool calling requested with stream=false - this may cause issues with some models",
            has_tools=has_tools,
            stream_enabled=should_stream,
            event_type="tool_calling_stream_warning",
        )
    
    json_body["stream"] = should_stream

    requested_model = json_body.pop("model", None)
    
    if json_body.get("tools"):
        chat_logger.info(
            "Request includes tools",
            tool_count=len(json_body["tools"]),
            event_type="tools_detected",
        )
    if json_body.get("tool_choice"):
        chat_logger.info(
            "Request includes tool_choice",
            tool_choice=json_body["tool_choice"],
            event_type="tool_choice_detected",
        )
    
    # Create billing hold
    ledger_entry_id, model_id, token_estimate, real_model_name = await _create_billing_hold(
        request_id=request_id,
        requested_model=requested_model,
        json_body=json_body,
        db_api_key=db_api_key,
        user=user,
        chat_logger=chat_logger,
    )
    
    # Get or create session (void billing hold on failure)
    try:
        session_id = await _resolve_session(
            db_api_key=db_api_key,
            user=user,
            requested_model=requested_model,
            chat_logger=chat_logger,
            request_id=request_id,
            ledger_entry_id=ledger_entry_id,
        )
    except asyncio.CancelledError:
        chat_logger.warning(
            "Request cancelled during session resolution (client disconnect)",
            event_type="session_resolve_client_disconnected",
        )
        try:
            await asyncio.shield(_void_billing_hold(
                user_id=user.id,
                ledger_entry_id=ledger_entry_id,
                failure_code="client_disconnected",
                failure_reason="Client disconnected during session resolution",
                chat_logger=chat_logger,
            ))
        except asyncio.CancelledError:
            pass
        raise
    except Exception as e:
        await _void_billing_hold(
            user_id=user.id,
            ledger_entry_id=ledger_entry_id,
            # Refused for the session start fee: unfunded, not a session failure
            failure_code="insufficient_balance" if isinstance(e, InsufficientBalanceError) else "session_error",
            failure_reason=str(e),
            chat_logger=chat_logger,
        )
        raise
    
    chat_logger.info(
        "Original request details",
        session_id=session_id,
        requested_model=requested_model,
        event_type="request_details",
    )
    
    # Apply request fixes for tool calling compatibility
    body = finalize_request_body(json_body, chat_logger)
    log_tool_request_details(json_body, session_id, chat_logger)

    translation_headers = await _prepare_translation_headers(request, json_body, session_id, model_id)

    # Handle request based on streaming preference
    if should_stream:
        return _handle_streaming_request(
            chat_logger=chat_logger,
            request_id=request_id,
            session_id=session_id,
            body=body,
            requested_model=real_model_name,
            model_id=model_id,
            db_api_key=db_api_key,
            user=user,
            ledger_entry_id=ledger_entry_id,
            token_estimate=token_estimate,
            rate_limit_result=rate_limit_result,
            extra_headers=translation_headers,
        )
    else:
        return await _handle_non_streaming_request(
            chat_logger=chat_logger,
            request_id=request_id,
            session_id=session_id,
            body=body,
            requested_model=real_model_name,
            model_id=model_id,
            db_api_key=db_api_key,
            user=user,
            ledger_entry_id=ledger_entry_id,
            rate_limit_result=rate_limit_result,
            extra_headers=translation_headers,
        )


async def _prepare_translation_headers(
    request: Request,
    json_body: dict,
    session_id: str,
    model_id: Optional[str],
) -> dict:
    translation_active = translation_requested(request.headers)
    set_request_translation(translation_active)

    if not translation_active:
        return translation_gate_headers()

    # Translate a throwaway preview only for the headers; handlers translate the forwarded body per attempt.
    # tools rides along because a tool_entry binding's outcome depends on what the client sent there.
    preview = {k: copy.deepcopy(json_body[k])
               for k in (*CANONICAL_FIELDS, *WEB_SEARCH_FIELDS, TOOLS_PARAM) if k in json_body}
    translation = await translate_for_session(preview, session_id, model_id)

    headers: dict = translation_gate_headers()
    headers.update(translation.headers())
    headers.update(unlisted_headers(json_body, translation.spec))
    return headers


async def _check_rate_limits(
    user: User,
    db_api_key: APIKey,
    model: Optional[str],
    messages: list,
    chat_logger,
    request_id: str,
) -> RateLimitResult:
    """
    Check rate limits (RPM and TPM) before processing the request.
    
    Args:
        user: The authenticated user
        db_api_key: The API key used for the request
        model: The requested model
        messages: The chat messages
        chat_logger: Logger instance
        request_id: Unique request ID
        
    Returns:
        RateLimitResult with current usage information
        
    Raises:
        RateLimitError: If rate limit is exceeded
    """
    # Estimate input tokens for TPM check (~4 chars per token)
    total_chars = sum(
        len(str(m.get("content", ""))) 
        for m in messages if isinstance(m, dict)
    )
    estimated_tokens = max(total_chars // 4, 1)
    
    # Use API key prefix as user identifier for rate limiting
    user_identifier = f"key:{db_api_key.key_prefix}"
    
    result = await rate_limit_service.check_rate_limit(
        user_id=user_identifier,
        model=model,
        estimated_tokens=estimated_tokens,
        request_id=request_id,
        multiplier=getattr(user, "rate_limit_multiplier", 1.0) or 1.0,
    )
    
    # A limiter-internal ERROR normally fails open; with RATE_LIMIT_FAIL_CLOSED
    # a degraded limiter blocks too instead of granting unmetered access.
    if not result.allowed and (
        result.status != RateLimitStatus.ERROR or settings.RATE_LIMIT_FAIL_CLOSED
    ):
        limit_type = "rpm" if result.status == RateLimitStatus.EXCEEDED_RPM else "tpm"
        
        chat_logger.warning(
            "Rate limit exceeded",
            user_id=user.id,
            api_key_prefix=db_api_key.key_prefix,
            model=model,
            model_group=result.model_group,
            limit_type=limit_type,
            rpm_current=result.rpm_current,
            rpm_limit=result.rpm_limit,
            tpm_current=result.tpm_current,
            tpm_limit=result.tpm_limit,
            retry_after=result.retry_after,
            event_type="rate_limit_exceeded",
        )
        
        raise RateLimitError(
            rpm_current=result.rpm_current,
            rpm_limit=result.rpm_limit,
            tpm_current=result.tpm_current,
            tpm_limit=result.tpm_limit,
            retry_after=result.retry_after,
            reset_at=result.reset_at,
            limit_type=limit_type,
        )
    
    chat_logger.debug(
        "Rate limit check passed",
        rpm_remaining=result.rpm_remaining,
        tpm_remaining=result.tpm_remaining,
        model_group=result.model_group,
        event_type="rate_limit_check_passed",
    )
    
    return result


async def _resolve_session(
    db_api_key: APIKey,
    user: User,
    requested_model: Optional[str],
    chat_logger,
    request_id: str,
    ledger_entry_id: Optional[uuid.UUID] = None,
) -> str:
    """Resolve or create a session for the request using the Session Routing Service.
    
    When the request has to open a new session, the session start fee is added
    to its usage hold (ledger_entry_id) just before the open. An account
    that cannot cover the fee gets InsufficientBalanceError and nothing opens.
    """

    chat_logger.info(
        "No session_id in request, routing to session via SessionRoutingService",
        api_key_id=db_api_key.id,
        requested_model=requested_model,
        event_type="session_routing_start",
    )
    
    try:
        routed_session_id = await session_routing_service.route_request(
            user_id=user.id,
            requested_model=requested_model,
            model_type="LLM",
            before_open=(
                (lambda: _reserve_session_open_fee(user, ledger_entry_id, chat_logger))
                if ledger_entry_id is not None else None
            ),
        )
        chat_logger.info(
            "Session routed successfully",
            session_id=routed_session_id,
            event_type="session_routing_success",
        )
        return routed_session_id
    except ChatError:
        # Already a client-facing error (session start fee not covered)
        raise
    except NoSessionAvailableError as e:
        raise SessionNotFoundError() from e
    except SessionPoolBusyError as e:
        raise ModelBusyError(
            retry_after=e.retry_after,
            model_id=e.model_id,
            soft_cap=e.soft_cap,
            open_count=e.open_count,
            message=e.message,
        ) from e
    except SessionGatewayCapacityError as e:
        # LWM warm reserve, max-bid PPS gate, or premium daily budget.
        raise ModelUnavailableError(
            model_id=e.model_id,
            message=e.message,
        ) from e
    except SessionOpenError as e:
        raise SessionCreationError(
            message=f"Error opening session: {e.message}",
        ) from e
    except Exception as e:
        raise SessionCreationError(
            message=f"Error handling session: {e}",
        ) from e


async def _reserve_session_open_fee(user: User, ledger_entry_id: uuid.UUID, chat_logger) -> None:
    """Add the session start fee to the request's usage hold before a new session is opened.
    
    No-op when the fee is disabled or waived for the account. The fee is part
    of the usage hold from here: charged with the tokens when the request is
    billed, given back when the hold is voided.
    
    Raises:
        InsufficientBalanceError: the balance cannot cover the fee.
    """
    async with get_db() as db:
        fee = await billing_service.reserve_session_open_fee(db, user.id, ledger_entry_id)
    
    if not fee.success:
        raise InsufficientBalanceError(
            message="Insufficient credits for the session start fee",
            available_balance=str(fee.available_balance),
            estimated_cost=str(fee.fee),
        )
    
    if fee.charged or fee.waived:
        chat_logger.info(
            "Session start fee waived" if fee.waived else "Session start fee held",
            fee=None if fee.waived else str(fee.fee),
            waived=fee.waived,
            event_type="session_open_fee_reserved",
        )


async def _create_billing_hold(
    request_id: str,
    requested_model: Optional[str],
    json_body: dict,
    db_api_key: APIKey,
    user: User,
    chat_logger,
) -> tuple[uuid.UUID, Optional[str], any, Optional[str]]:
    """Create a billing hold for the request. Raises on failure.
    
    Returns:
        Tuple of (ledger_entry_id, model_id, token_estimate, real_model_name)
    """
    ledger_entry_id = uuid.uuid4()
    chat_logger = chat_logger.bind(ledger_entry_id=str(ledger_entry_id))
    
    try:
        model_id = await model_router.get_target_model(requested_model, type="LLM")
        real_model_name = await model_router.get_model_name_from_id(model_id) or requested_model
        token_estimate = token_estimation_service.estimate(json_body, model_type="LLM")
        
        if real_model_name != requested_model:
            chat_logger.info(
                "Resolved real model name from ID",
                requested_model=requested_model,
                real_model_name=real_model_name,
                model_id=model_id,
                event_type="model_name_resolved",
            )
        
        async with get_db() as db:
            hold_request = UsageHoldRequest(
                ledger_entry_id=ledger_entry_id,
                request_id=request_id,
                estimated_input_tokens=token_estimate.input_tokens,
                estimated_output_tokens=token_estimate.output_tokens,
                api_key_id=db_api_key.id,
                model_name=real_model_name,
                model_id=model_id,
                endpoint="/v1/chat/completions",
            )
            hold_response = await billing_service.create_usage_hold(db, user.id, hold_request)
        
        if not hold_response.success:
            if hold_response.error == "insufficient_balance":
                raise InsufficientBalanceError(
                    available_balance=str(hold_response.available_balance),
                    estimated_cost=str(hold_response.estimated_cost),
                )
            raise BillingError(message=f"Billing error: {hold_response.error}")
        
        chat_logger.info(
            "Usage hold created",
            hold_amount=str(hold_response.hold_amount),
            estimated_cost=str(hold_response.estimated_cost),
            event_type="usage_hold_created",
        )
        
        return ledger_entry_id, model_id, token_estimate, real_model_name

    except ModelRoutingError as e:
        raise model_routing_chat_error(e) from e
    except ChatError:
        raise
    except Exception as e:
        raise GatewayError(message=f"Error in API gateway: {e}") from e


def _handle_streaming_request(
    chat_logger,
    request_id: str,
    session_id: str,
    body: bytes,
    requested_model: Optional[str],
    model_id: Optional[str],
    db_api_key: APIKey,
    user: User,
    ledger_entry_id: uuid.UUID,
    token_estimate,
    rate_limit_result: Optional[RateLimitResult] = None,
    extra_headers: Optional[dict] = None,
) -> StreamingResponse:
    """Handle streaming chat completion request (hold already created)."""
    chat_logger.info(
        "Processing streaming request",
        session_id=session_id,
        event_type="streaming_request_start",
    )
    
    # Build rate limit user identifier for token tracking
    rate_limit_user_id = f"key:{db_api_key.key_prefix}" if db_api_key else None
    
    billing_params = StreamingBillingParams(
        user_id=user.id,
        api_key_id=db_api_key.id,
        model_name=requested_model,
        model_id=model_id,
        estimated_input_tokens=token_estimate.input_tokens,
        estimated_output_tokens=token_estimate.output_tokens,
        rate_limit_user_id=rate_limit_user_id,
        request_id=request_id,
    )
    
    stream_generator = build_stream_generator(
        logger=chat_logger,
        session_id=session_id,
        body=body,
        requested_model=requested_model,
        model_id=model_id,
        db_api_key=db_api_key,
        user=user,
        ledger_entry_id=ledger_entry_id,
        billing_params=billing_params,
    )
    
    chat_logger.info(
        "Returning streaming response",
        session_id=session_id,
        event_type="streaming_response_start",
    )
    
    # Build headers including rate limit info
    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Request-Id": request_id,
    }
    
    # Add rate limit headers if available
    if rate_limit_result and rate_limit_result.rpm_limit > 0:
        rate_headers = rate_limit_service.create_rate_limit_headers(rate_limit_result)
        headers.update(rate_headers.to_dict())

    if extra_headers:
        headers.update(extra_headers)

    return StreamingResponse(
        stream_generator(),
        media_type="text/event-stream",
        headers=headers,
    )


async def _handle_non_streaming_request(
    chat_logger,
    request_id: str,
    session_id: str,
    body: bytes,
    requested_model: Optional[str],
    model_id: Optional[str],
    db_api_key: APIKey,
    user: User,
    ledger_entry_id: uuid.UUID,
    rate_limit_result: Optional[RateLimitResult] = None,
    extra_headers: Optional[dict] = None,
) -> JSONResponse:
    """Handle non-streaming chat completion request (hold already created)."""
    chat_logger.info(
        "Processing non-streaming request",
        session_id=session_id,
        event_type="non_streaming_request_start",
    )
    
    try:
        response = await handle_non_streaming_request(
            logger=chat_logger,
            request_id=request_id,
            body=body,
            db_api_key=db_api_key,
            user=user,
            requested_model=requested_model,
            model_id=model_id,
            session_id=session_id,
        )
        
        if response.status_code == 200:
            # Finalize billing and record actual token usage
            updated_rate_limit_result = await _finalize_billing(
                response=response,
                ledger_entry_id=ledger_entry_id,
                requested_model=requested_model,
                model_id=model_id,
                user=user,
                chat_logger=chat_logger,
                db_api_key=db_api_key,
                request_id=request_id,
            )
            
            # Add rate limit headers AFTER recording actual tokens
            # Use updated result if available, otherwise fall back to initial result
            headers_result = updated_rate_limit_result or rate_limit_result
            if headers_result and headers_result.rpm_limit > 0:
                rate_headers = rate_limit_service.create_rate_limit_headers(headers_result)
                for key, value in rate_headers.to_dict().items():
                    response.headers[key] = value
        else:
            await _void_billing_hold(
                user_id=user.id,
                ledger_entry_id=ledger_entry_id,
                failure_code=str(response.status_code),
                failure_reason="Request failed",
                chat_logger=chat_logger,
            )
            # For failed requests, still add rate limit headers from initial check
            if rate_limit_result and rate_limit_result.rpm_limit > 0:
                rate_headers = rate_limit_service.create_rate_limit_headers(rate_limit_result)
                for key, value in rate_headers.to_dict().items():
                    response.headers[key] = value
        
        response.headers["X-Request-Id"] = request_id
        if extra_headers:
            for k, v in extra_headers.items():
                response.headers[k] = v
        return response

    except asyncio.CancelledError:
        chat_logger.warning(
            "Non-streaming request cancelled (client disconnect)",
            session_id=session_id,
            event_type="non_streaming_client_disconnected",
        )
        try:
            await asyncio.shield(_void_billing_hold(
                user_id=user.id,
                ledger_entry_id=ledger_entry_id,
                failure_code="client_disconnected",
                failure_reason="Client disconnected during non-streaming request",
                chat_logger=chat_logger,
            ))
        except asyncio.CancelledError:
            pass
        raise

    except Exception as e:
        await _void_billing_hold(
            user_id=user.id,
            ledger_entry_id=ledger_entry_id,
            failure_code="exception",
            failure_reason=str(e),
            chat_logger=chat_logger,
        )
        raise GatewayError(message=f"Error in API gateway: {e}", session_id=session_id) from e
    
    finally:
        # Shield session release from task cancellation
        try:
            await asyncio.shield(_release_session(session_id, chat_logger))
        except asyncio.CancelledError:
            pass


async def _finalize_billing(
    response: JSONResponse,
    ledger_entry_id: uuid.UUID,
    requested_model: Optional[str],
    model_id: Optional[str],
    user: User,
    chat_logger,
    db_api_key: Optional[APIKey] = None,
    request_id: Optional[str] = None,
) -> Optional[RateLimitResult]:
    """
    Finalize billing after successful response and record actual token usage for rate limiting.
    
    Returns:
        Updated RateLimitResult with actual token counts, or None if rate limiting is disabled.
    """
    updated_rate_limit_result = None
    
    try:
        response_body = json.loads(response.body.decode("utf-8"))
        usage = response_body.get("usage_from_consumer", {})
        tokens_input = usage.get("prompt_tokens", 0)
        tokens_output = usage.get("completion_tokens", 0)
        tokens_total = usage.get("total_tokens", tokens_input + tokens_output)
        
        # Record actual token usage for rate limiting and get updated result
        if db_api_key and tokens_total > 0:
            user_identifier = f"key:{db_api_key.key_prefix}"
            updated_rate_limit_result = await rate_limit_service.record_token_usage(
                user_id=user_identifier,
                input_tokens=tokens_input,
                output_tokens=tokens_output,
                model=requested_model,
                request_id=request_id,
            )
            chat_logger.debug(
                "Recorded actual token usage for rate limiting",
                tokens_input=tokens_input,
                tokens_output=tokens_output,
                tokens_total=tokens_total,
                tpm_current=updated_rate_limit_result.tpm_current if updated_rate_limit_result else None,
                event_type="rate_limit_tokens_recorded",
            )
        
        async with get_db() as db:
            finalize_request = UsageFinalizeRequest(
                ledger_entry_id=ledger_entry_id,
                tokens_input=tokens_input,
                tokens_output=tokens_output,
                tokens_total=tokens_total,
                model_name=requested_model,
                model_id=model_id,
                endpoint="/v1/chat/completions",
            )
            finalize_response = await billing_service.finalize_usage(
                db, user.id, finalize_request
            )
            
            chat_logger.info(
                "Usage finalized",
                tokens_input=tokens_input,
                tokens_output=tokens_output,
                amount_total=str(finalize_response.amount_total),
                event_type="usage_finalized",
            )
        
        return updated_rate_limit_result
        
    except Exception as e:
        chat_logger.error(
            "Error finalizing usage",
            error=str(e),
            event_type="usage_finalize_error",
            exc_info=True,
        )
        return None


async def _release_session(session_id: str, chat_logger) -> None:
    """Release a session, safe to call via asyncio.shield()."""
    try:
        async with get_db() as db:
            await session_routing_service.release_session(db, session_id)
            chat_logger.debug(
                "Session released",
                session_id=session_id,
                event_type="session_released",
            )
    except Exception as release_err:
        chat_logger.warning(
            "Failed to release session",
            session_id=session_id,
            error=str(release_err),
            event_type="session_release_error",
        )


async def _void_billing_hold(
    user_id: int,
    ledger_entry_id: uuid.UUID,
    failure_code: str,
    failure_reason: str,
    chat_logger,
) -> None:
    """Void a billing hold on failure."""
    try:
        async with get_db() as db:
            void_request = UsageVoidRequest(
                ledger_entry_id=ledger_entry_id,
                failure_code=failure_code,
                failure_reason=failure_reason,
            )
            await billing_service.void_usage(db, user_id, void_request)
            chat_logger.info(
                "Usage hold voided",
                failure_code=failure_code,
                event_type="usage_voided",
            )
    except Exception as e:
        chat_logger.error(
            "Error voiding usage hold",
            error=str(e),
            event_type="usage_void_error",
            exc_info=True,
        )
