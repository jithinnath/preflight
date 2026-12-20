from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from json import JSONEncoder
from typing import Literal

from openai.types.chat import ChatCompletionMessageParam

from preflight.diagnostics import event

MIN_COMPLETION_TOKENS = 256
_PER_MILLION = Decimal(1_000_000)
_ENCODER = JSONEncoder(ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class ModelPricing:
    input_per_million: Decimal
    output_per_million: Decimal

    def estimate(self, prompt: int, completion: int) -> Decimal:
        return (
            prompt * self.input_per_million + completion * self.output_per_million
        ) / _PER_MILLION


@dataclass(frozen=True)
class Reservation:
    prompt: int
    completion: int
    cost: Decimal
    pricing: ModelPricing
    output_limit: BudgetRejection | None = None


type BudgetDimension = Literal["input_tokens", "completion_tokens", "cost_usd"]
type BudgetAmount = int | Decimal


@dataclass(frozen=True)
class BudgetRejection:
    dimension: BudgetDimension
    reported: BudgetAmount
    estimated: BudgetAmount
    outstanding: BudgetAmount
    protected: BudgetAmount
    requested: BudgetAmount
    limit: BudgetAmount

    def fields(self) -> dict[str, str | int]:
        amounts = {
            "consumed": self.reported + self.estimated,
            "reported": self.reported,
            "estimated": self.estimated,
            "outstanding_reservation": self.outstanding,
            "finalization_reservation": self.protected,
            "requested_reservation": self.requested,
            "limit": self.limit,
        }
        return {"dimension": self.dimension} | {
            key: str(value) if isinstance(value, Decimal) else value
            for key, value in amounts.items()
        }


@dataclass
class Usage:
    prompt: int = 0
    completion: int = 0
    cost: Decimal = Decimal(0)


def estimate_prompt(messages: Sequence[ChatCompletionMessageParam], options: object) -> int:
    # Use UTF-8 wire bytes plus a framing allowance as a conservative token proxy.
    # Include tool definitions and structured output options in the estimate.
    return (
        256
        + 16 * len(messages)
        + sum(
            len(chunk.encode("utf-8", errors="surrogatepass"))
            for chunk in _ENCODER.iterencode((messages, options))
        )
    )


def _tokens(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _cost(value: object) -> Decimal | None:
    if type(value) not in (int, float):
        return None
    cost = Decimal(str(value))
    return cost if cost.is_finite() and cost >= 0 else None


class InferenceBudget:
    def __init__(self, max_prompt: int, max_completion: int, max_cost: Decimal) -> None:
        self.max_prompt = max_prompt
        self.max_completion = max_completion
        self.max_cost = max_cost
        self.reported = Usage()
        self.estimated = Usage()
        self.outstanding = Usage()
        self.reasoning: int | None = None
        self.cached: int | None = None
        self.primary_requests = 0
        self.fallback_requests = 0

    def plan(
        self,
        prompt: int,
        pricing: ModelPricing,
        max_output: int,
        *,
        protect: Reservation | None = None,
    ) -> Reservation | BudgetRejection:
        protected_prompt = protect.prompt if protect else 0
        protected_completion = protect.completion if protect else 0
        protected_cost = protect.cost if protect else Decimal(0)
        reported, estimated, outstanding = self.reported, self.estimated, self.outstanding

        input_check = BudgetRejection(
            "input_tokens",
            reported.prompt,
            estimated.prompt,
            outstanding.prompt,
            protected_prompt,
            prompt,
            self.max_prompt,
        )
        remaining_prompt = (
            self.max_prompt
            - reported.prompt
            - estimated.prompt
            - outstanding.prompt
            - protected_prompt
        )
        if prompt > remaining_prompt:
            return input_check

        remaining_completion = (
            self.max_completion
            - reported.completion
            - estimated.completion
            - outstanding.completion
            - protected_completion
        )
        completion_check = BudgetRejection(
            "completion_tokens",
            reported.completion,
            estimated.completion,
            outstanding.completion,
            protected_completion,
            MIN_COMPLETION_TOKENS,
            self.max_completion,
        )
        if remaining_completion < MIN_COMPLETION_TOKENS:
            return completion_check

        remaining_cost = (
            self.max_cost - reported.cost - estimated.cost - outstanding.cost - protected_cost
        )
        minimum_cost = pricing.estimate(prompt, MIN_COMPLETION_TOKENS)
        cost_check = BudgetRejection(
            "cost_usd",
            reported.cost,
            estimated.cost,
            outstanding.cost,
            protected_cost,
            minimum_cost,
            self.max_cost,
        )
        if minimum_cost > remaining_cost:
            return cost_check

        affordable_output = int(
            (remaining_cost - pricing.estimate(prompt, 0))
            * _PER_MILLION
            // pricing.output_per_million
        )
        completion = min(max_output, remaining_completion, affordable_output)
        output_limit = None
        if completion < max_output:
            if remaining_completion <= affordable_output:
                output_limit = replace(completion_check, requested=max_output)
            else:
                output_limit = replace(cost_check, requested=pricing.estimate(prompt, max_output))
        return Reservation(
            prompt, completion, pricing.estimate(prompt, completion), pricing, output_limit
        )

    def reserve(self, reservation: Reservation, *, fallback: bool) -> None:
        self.outstanding.prompt += reservation.prompt
        self.outstanding.completion += reservation.completion
        self.outstanding.cost += reservation.cost
        if fallback:
            self.fallback_requests += 1
        else:
            self.primary_requests += 1

    def record(
        self,
        reservation: Reservation,
        usage: object,
        *,
        model: str,
        fallback: bool,
        latency_ms: float,
        failure: str | None,
    ) -> None:
        # Every PreFlight request has framing and expects generated content. Gateways
        # may emit zero-filled usage when the upstream did not report token counts.
        prompt = _tokens(getattr(usage, "prompt_tokens", None)) or None
        completion = _tokens(getattr(usage, "completion_tokens", None)) or None
        reasoning = _tokens(
            getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
        )
        cached = _tokens(
            getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None)
        )
        if reasoning is not None and completion is not None and reasoning > completion:
            completion = None
        if cached is not None and prompt is not None and cached > prompt:
            prompt = None
        # Reasoning and cache counts are subsets. When a total is unavailable,
        # treat the corresponding detail as a lower bound on the reserved estimate.
        charged_prompt = prompt if prompt is not None else max(reservation.prompt, cached or 0)
        charged_completion = (
            completion if completion is not None else max(reservation.completion, reasoning or 0)
        )
        self.outstanding.prompt -= reservation.prompt
        self.outstanding.completion -= reservation.completion
        self.outstanding.cost -= reservation.cost
        (self.reported if prompt is not None else self.estimated).prompt += charged_prompt
        (
            self.reported if completion is not None else self.estimated
        ).completion += charged_completion
        if reasoning is not None:
            self.reasoning = (self.reasoning or 0) + reasoning
        if cached is not None:
            self.cached = (self.cached or 0) + cached

        reported = _cost(getattr(usage, "cost", None))
        if reported == 0 and (prompt is None or completion is None):
            reported = None
        estimate = None
        if reported is None:
            estimate = reservation.pricing.estimate(charged_prompt, charged_completion)
            self.estimated.cost += estimate
        else:
            self.reported.cost += reported

        event(
            "llm.usage",
            model_alias=model,
            fallback=fallback,
            primary_requests=self.primary_requests,
            fallback_requests=self.fallback_requests,
            elapsed_ms=latency_ms,
            failure_category=failure,
            prompt_tokens=prompt,
            completion_tokens=completion,
            reasoning_tokens=reasoning,
            cached_prompt_tokens=cached,
            estimated_prompt_tokens=charged_prompt if prompt is None else None,
            estimated_completion_tokens=charged_completion if completion is None else None,
            reported_cost_usd=str(reported) if reported is not None else None,
            estimated_cost_usd=str(estimate) if estimate is not None else None,
            round_prompt_tokens=self.reported.prompt + self.estimated.prompt,
            round_reported_prompt_tokens=self.reported.prompt,
            round_estimated_prompt_tokens=self.estimated.prompt,
            round_outstanding_prompt_tokens=self.outstanding.prompt,
            round_completion_tokens=self.reported.completion + self.estimated.completion,
            round_reported_completion_tokens=self.reported.completion,
            round_estimated_completion_tokens=self.estimated.completion,
            round_outstanding_completion_tokens=self.outstanding.completion,
            round_reported_reasoning_tokens=self.reasoning,
            round_reported_cached_prompt_tokens=self.cached,
            round_reported_cost_usd=str(self.reported.cost),
            round_estimated_cost_usd=str(self.estimated.cost),
            round_outstanding_cost_usd=str(self.outstanding.cost),
        )
