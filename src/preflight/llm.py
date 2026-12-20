import asyncio
import logging
import os
import re
from collections.abc import Callable, Sequence
from decimal import Decimal
from email.utils import parsedate_to_datetime
from time import monotonic, time
from typing import Literal, TypedDict, TypeGuard, Unpack
from urllib.parse import urlsplit

from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, AsyncOpenAI
from openai.types.chat import (
    ChatCompletionFunctionToolParam,
    ChatCompletionMessage,
    ChatCompletionMessageParam,
)
from openai.types.shared_params import ResponseFormatJSONSchema
from pydantic import BaseModel, ValidationError

from preflight.diagnostics import elapsed_ms, event
from preflight.models import AnalysisFailure
from preflight.usage import (
    MIN_COMPLETION_TOKENS,
    BudgetRejection,
    InferenceBudget,
    ModelPricing,
    Reservation,
    estimate_prompt,
)

type InferencePhase = Literal["investigation", "finalization"]

_MAX_RETRY_AFTER_SECONDS = 5
_QUOTA_CODES = ("insufficient_quota", "billing_hard_limit_reached", "budget_exceeded")
_TRANSIENT_RATE_CODES = ("rate_limit_exceeded", "rate_limit_error", "too_many_requests")


class LLMError(Exception):
    """A configuration or response error safe to display to the user."""


class LLMRequestError(LLMError):
    def __init__(self, category: AnalysisFailure) -> None:
        self.category = category
        super().__init__(f"LLM request failed ({category.value}).")


class _TruncatedResponse(LLMError):
    pass


def llm_limit(name: str, default: int, minimum: int, maximum: int) -> int:
    setting = os.getenv(name)
    if setting is None:
        return default
    if re.fullmatch(r"[0-9]{1,8}", setting) and minimum <= (value := int(setting)) <= maximum:
        return value
    raise LLMError(f"{name} must be an integer between {minimum} and {maximum}.")


def finalization_timeout_seconds() -> int:
    return llm_limit("LLM_FINALIZATION_TIMEOUT_SECONDS", 60, 1, 120)


def _usd(name: str, default: str, maximum: int) -> Decimal:
    setting = os.getenv(name, default)
    if re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,6})?", setting) and (
        0 < (value := Decimal(setting)) <= maximum
    ):
        return value
    raise LLMError(f"{name} must be between 0.000001 and {maximum} USD.")


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            return None
        return max(0.0, retry_at.timestamp() - time())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _classify(exc: APIError | ValueError | TimeoutError) -> tuple[AnalysisFailure, float | None]:
    """Return a safe category and a delay only when an alternate is appropriate."""
    if isinstance(exc, APITimeoutError | TimeoutError):
        return AnalysisFailure.TIMEOUT, 0
    if isinstance(exc, APIConnectionError):
        return AnalysisFailure.UNAVAILABLE, 0
    if isinstance(exc, APIStatusError):
        status = exc.status_code
        delay = _retry_after(exc.response.headers.get("retry-after"))
        if status in (401, 403):
            return AnalysisFailure.AUTHENTICATION, None
        if status == 402:
            return AnalysisFailure.QUOTA, None
        if status == 429:
            if exc.code in _QUOTA_CODES or exc.type in _QUOTA_CODES:
                return AnalysisFailure.QUOTA, None
            transient = exc.code in _TRANSIENT_RATE_CODES or exc.type in _TRANSIENT_RATE_CODES
            if transient or delay is not None:
                return AnalysisFailure.RATE_LIMIT, delay or 0
            return AnalysisFailure.RATE_LIMIT, None
        if status in (408, 504):
            return AnalysisFailure.TIMEOUT, delay or 0
        if status in (500, 502, 503):
            return AnalysisFailure.UNAVAILABLE, delay or 0
    return AnalysisFailure.INVALID_REQUEST, None


class CompletionOptions(TypedDict, total=False):
    response_format: ResponseFormatJSONSchema
    tools: Sequence[ChatCompletionFunctionToolParam]
    tool_choice: Literal["auto"]


def _is_list(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list)


class LLMClient:
    def __init__(self, *, deadline: float | None = None) -> None:
        settings = {
            name: os.getenv(name, "").strip()
            for name in ("LLM_BASE_URL", "LITELLM_MASTER_KEY", "LLM_MODEL")
        }

        missing = [name for name, value in settings.items() if not value]
        if missing:
            raise LLMError(f"Missing required environment variables: {', '.join(missing)}")

        base_url = settings["LLM_BASE_URL"]
        try:
            url = urlsplit(base_url)
            valid_url = (
                url.scheme in ("http", "https")
                and bool(url.hostname)
                and (url.port is None or url.port > 0)
                and url.username is None
                and url.query == url.fragment == ""
                and not any(char.isspace() or ord(char) < 32 for char in base_url)
            )
        except ValueError:
            valid_url = False
        if not valid_url:
            raise LLMError(
                "LLM_BASE_URL must be an HTTP(S) URL without credentials, a query or a fragment."
            )

        api_key = settings["LITELLM_MASTER_KEY"]
        if not api_key.isascii() or not api_key.isprintable():
            raise LLMError("LITELLM_MASTER_KEY contains invalid characters.")
        self.model = settings["LLM_MODEL"]
        self.fallback_model = os.getenv("LLM_FALLBACK_MODEL", "").strip()
        if self.fallback_model == self.model:
            raise LLMError("LLM_FALLBACK_MODEL must be a distinct LiteLLM model alias.")
        self._timeout = llm_limit("LLM_REQUEST_TIMEOUT_SECONDS", 30, 1, 120)
        self._finalization_timeout = finalization_timeout_seconds()
        self._deadline = deadline
        self._max_fallbacks = llm_limit("LLM_MAX_FALLBACK_ATTEMPTS", 4, 0, 16)
        self._max_tokens = llm_limit("LLM_MAX_OUTPUT_TOKENS", 4096, MIN_COMPLETION_TOKENS, 32768)
        self._budget = InferenceBudget(
            llm_limit("LLM_MAX_ANALYSIS_INPUT_TOKENS", 500_000, 1, 10_000_000),
            llm_limit(
                "LLM_MAX_ANALYSIS_COMPLETION_TOKENS", 65_536, MIN_COMPLETION_TOKENS, 2_097_152
            ),
            _usd("LLM_MAX_ANALYSIS_COST_USD", "0.25", 100),
        )
        self._primary_pricing = ModelPricing(
            _usd("LLM_PRIMARY_INPUT_USD_PER_MTOK", "0.50", 1000),
            _usd("LLM_PRIMARY_OUTPUT_USD_PER_MTOK", "2.00", 1000),
        )
        self._fallback_pricing = ModelPricing(
            _usd("LLM_FALLBACK_INPUT_USD_PER_MTOK", "0.10", 1000),
            _usd("LLM_FALLBACK_OUTPUT_USD_PER_MTOK", "0.80", 1000),
        )
        self.client = AsyncOpenAI(
            base_url=base_url, api_key=api_key, max_retries=0, timeout=float(self._timeout)
        )

    async def aclose(self) -> None:
        await self.client.close()

    @staticmethod
    def _budget_error(
        rejection: BudgetRejection,
        phase: InferencePhase,
        operation: str,
        *,
        fallback: bool = False,
    ) -> LLMRequestError:
        event(
            "llm.budget_exhausted",
            level=logging.WARNING,
            phase=phase,
            operation=operation,
            fallback=fallback,
            **rejection.fields(),
        )
        return LLMRequestError(AnalysisFailure.INFERENCE_BUDGET)

    @staticmethod
    def _structured_options(output_schema: type[BaseModel]) -> CompletionOptions:
        return {
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": output_schema.__name__,
                    "schema": output_schema.model_json_schema(),
                    "strict": True,
                },
            },
        }

    def finalization_reservation(
        self, messages: Sequence[ChatCompletionMessageParam], output_schema: type[BaseModel]
    ) -> Reservation:
        plan = self._budget.plan(
            estimate_prompt(messages, self._structured_options(output_schema)),
            self._primary_pricing,
            self._max_tokens,
        )
        if isinstance(plan, BudgetRejection):
            raise self._budget_error(plan, "finalization", "projection")
        return plan

    async def _request[Output](
        self,
        messages: Sequence[ChatCompletionMessageParam],
        parse: Callable[[object], Output],
        *,
        phase: InferencePhase,
        protect: Reservation | None = None,
        **options: Unpack[CompletionOptions],
    ) -> Output:
        primary_failure = None
        prompt = estimate_prompt(messages, options)
        delay_before_attempt = 0.0
        finalizing = phase == "finalization"
        round_deadline = self._deadline if finalizing else None
        loop = asyncio.get_running_loop()
        for attempt, model in enumerate((self.model, self.fallback_model), start=1):
            fallback = attempt == 2
            plan = self._budget.plan(
                prompt,
                self._fallback_pricing if fallback else self._primary_pricing,
                self._max_tokens,
                protect=protect,
            )
            if isinstance(plan, BudgetRejection):
                raise self._budget_error(plan, phase, "dispatch", fallback=fallback)
            if fallback:
                await asyncio.sleep(delay_before_attempt)
                # Other callers can consume the allowance while the alternate is waiting.
                if (
                    primary_failure is not None
                    and self._budget.fallback_requests >= self._max_fallbacks
                ):
                    raise LLMRequestError(primary_failure)
                plan = self._budget.plan(
                    prompt, self._fallback_pricing, self._max_tokens, protect=protect
                )
                if isinstance(plan, BudgetRejection):
                    raise self._budget_error(plan, phase, "dispatch", fallback=True)
            now = loop.time()
            timeout = float(self._finalization_timeout if finalizing else self._timeout)
            attempt_deadline = now + timeout
            if round_deadline is not None:
                if now >= round_deadline:
                    raise LLMRequestError(AnalysisFailure.ANALYSIS_TIMEOUT)
                timeout = min(timeout, round_deadline - now)
                attempt_deadline = min(attempt_deadline, round_deadline)
            # LiteLLM consumes the body timeout separately from the SDK transport timeout.
            # Leave time for the gateway to return an upstream timeout response.
            gateway_options = {"timeout": timeout - min(5, timeout / 2)} if finalizing else None
            reservation = plan
            self._budget.reserve(reservation, fallback=fallback)

            started = monotonic()
            usage: object = None
            category: str | None = "unexpected_failure"
            try:
                async with asyncio.timeout_at(attempt_deadline):
                    response = await self.client.chat.completions.create(
                        model=model,
                        messages=messages,
                        max_completion_tokens=reservation.completion,
                        timeout=timeout,
                        extra_body=gateway_options,
                        **options,
                    )
                usage = getattr(response, "usage", None)
                result = parse(response)
            except asyncio.CancelledError:
                category = "cancelled"
                raise
            except (APIError, ValueError, TimeoutError) as exc:
                failure, delay = _classify(exc)
                category = failure.value
                event(
                    "llm.attempt_failed",
                    level=logging.WARNING,
                    phase=phase,
                    category=failure.value,
                    http_status=exc.status_code if isinstance(exc, APIStatusError) else None,
                    timeout_source=(
                        "wall_clock"
                        if isinstance(exc, TimeoutError)
                        else "sdk"
                        if isinstance(exc, APITimeoutError)
                        else "gateway"
                        if failure is AnalysisFailure.TIMEOUT
                        else None
                    ),
                    attempt=attempt,
                    elapsed_ms=elapsed_ms(started),
                )
            except LLMError as exc:
                category = "invalid_response"
                if isinstance(exc, _TruncatedResponse) and reservation.output_limit:
                    category = AnalysisFailure.INFERENCE_BUDGET.value
                    budget_error = self._budget_error(
                        reservation.output_limit, phase, "truncated", fallback=fallback
                    )
                    if primary_failure is None or protect is not None:
                        raise budget_error from None
                if primary_failure is None:
                    raise
                failure, delay = AnalysisFailure.INVALID_REQUEST, None
                event(
                    "llm.attempt_failed",
                    level=logging.WARNING,
                    category="invalid_response",
                    attempt=attempt,
                    elapsed_ms=elapsed_ms(started),
                )
            else:
                category = None
                if fallback:
                    event("llm.fallback_response", attempt=attempt, elapsed_ms=elapsed_ms(started))
                return result
            finally:
                self._budget.record(
                    reservation,
                    usage,
                    model=model,
                    fallback=fallback,
                    latency_ms=elapsed_ms(started),
                    failure=category,
                )
            if primary_failure is None:
                primary_failure = failure
            if (
                attempt == 2
                or not self.fallback_model
                or self._budget.fallback_requests >= self._max_fallbacks
                or delay is None
                or delay > _MAX_RETRY_AFTER_SECONDS
                or (round_deadline is not None and loop.time() + delay >= round_deadline)
            ):
                raise LLMRequestError(primary_failure)
            delay_before_attempt = delay
        raise AssertionError("Completion attempts must return or raise.")

    @staticmethod
    def _choice(response: object) -> tuple[Literal["stop", "tool_calls"], ChatCompletionMessage]:
        # The SDK can construct response objects without validating provider payloads.
        choices: object = getattr(response, "choices", None)
        if not _is_list(choices) or not choices:
            raise LLMError("The model returned no choices.")

        choice: object = choices[0]
        reason: object = getattr(choice, "finish_reason", None)
        if reason == "length":
            raise _TruncatedResponse("The model response was truncated.")
        if reason == "content_filter":
            raise LLMError("The model response was blocked by a content filter.")

        message: object = getattr(choice, "message", None)
        if not isinstance(message, ChatCompletionMessage):
            raise LLMError("The model returned an invalid assistant message.")
        calls: object = getattr(message, "tool_calls", None)
        if getattr(message, "role", None) != "assistant" or (
            calls is not None and not _is_list(calls)
        ):
            raise LLMError("The model returned an invalid assistant message.")
        if message.refusal:
            raise LLMError("The model refused the request.")
        if reason not in ("stop", "tool_calls"):
            raise LLMError("The model returned an unexpected finish reason.")
        return reason, message

    async def generate[Output: BaseModel](
        self, messages: Sequence[ChatCompletionMessageParam], output_schema: type[Output]
    ) -> Output:
        return await self._request(
            messages,
            lambda response: self._structured_response(response, output_schema),
            phase="finalization",
            **self._structured_options(output_schema),
        )

    def _structured_response[Output: BaseModel](
        self, response: object, output_schema: type[Output]
    ) -> Output:
        reason, message = self._choice(response)
        if reason != "stop" or message.tool_calls or message.function_call:
            raise LLMError("The model did not finish its structured response.")
        content: object = getattr(message, "content", None)
        if not isinstance(content, str) or not content.strip():
            raise LLMError("The model returned no response content.")

        try:
            return output_schema.model_validate_json(content)
        except ValidationError:
            raise LLMError("The model returned an invalid analysis.") from None

    async def complete(
        self,
        messages: Sequence[ChatCompletionMessageParam],
        tools: Sequence[ChatCompletionFunctionToolParam] | None = None,
        *,
        finalization_reserve: Reservation | None = None,
    ) -> ChatCompletionMessage:
        options: CompletionOptions = {"tools": tools, "tool_choice": "auto"} if tools else {}
        return await self._request(
            messages,
            lambda response: self._investigation_response(response, bool(tools)),
            phase="investigation",
            protect=finalization_reserve,
            **options,
        )

    def _investigation_response(self, response: object, has_tools: bool) -> ChatCompletionMessage:
        reason, message = self._choice(response)
        content: object = getattr(message, "content", None)
        if message.function_call or (content is not None and not isinstance(content, str)):
            raise LLMError("The model returned an invalid assistant message.")

        calls = message.tool_calls
        if reason == "tool_calls" and has_tools and calls:
            ids: set[str] = set()
            for call in calls:
                function = getattr(call, "function", None)
                call_id = getattr(call, "id", None)
                name = getattr(function, "name", None)
                if (
                    getattr(call, "type", None) != "function"
                    or not isinstance(call_id, str)
                    or not call_id.strip()
                    or call_id in ids
                    or not isinstance(name, str)
                    or not name.strip()
                    or not isinstance(getattr(function, "arguments", None), str)
                ):
                    raise LLMError("The model returned invalid tool calls.")
                ids.add(call_id)
        elif reason != "stop" or calls or not isinstance(content, str) or not content.strip():
            raise LLMError("The model did not finish its investigation turn.")
        return message
