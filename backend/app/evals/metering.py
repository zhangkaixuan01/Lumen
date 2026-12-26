"""Per-response accounting scoped to one evaluation process. No production API callbacks."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models.wrapper import WrapperModel

from app.core.pricing import calculate_actual_cost_cny
from app.providers.registry import parse_model_spec

# Ordered longest/most-specific pattern first: (model substring, (input CNY/1M, output CNY/1M))
EVAL_EXTERNAL_CNY_PER_MILLION: tuple[tuple[str, tuple[float, float]], ...] = (
    ("gpt-4.1-nano", (0.75, 3.0)),
    ("gpt-4.1-mini", (2.9, 11.6)),
    ("gpt-4.1", (14.5, 58.0)),
    ("gpt-4o-mini", (1.1, 4.4)),
    ("gpt-4o", (18.0, 72.0)),
    ("o4-mini", (8.0, 32.0)),
    ("o3-mini", (8.0, 32.0)),
    ("o3", (72.0, 288.0)),
    ("o1", (108.0, 432.0)),
    ("claude-3-5-haiku", (5.8, 29.0)),
    ("claude-haiku", (5.8, 29.0)),
    ("claude-3-7-sonnet", (22.0, 110.0)),
    ("claude-sonnet-4", (22.0, 110.0)),
    ("claude-3-5-sonnet", (22.0, 110.0)),
    ("claude-sonnet", (22.0, 110.0)),
    ("claude-opus", (110.0, 550.0)),
    ("gemini-2.5-flash", (1.1, 4.4)),
    ("gemini-2.0-flash", (0.8, 3.2)),
    ("gemini-2.5-pro", (9.0, 72.0)),
    ("gemini-pro", (9.0, 72.0)),
)
EVAL_FALLBACK_CNY_PER_MILLION: tuple[float, float] = (20.0, 80.0)


def calculate_eval_cost_cny(
    provider: str,
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
) -> tuple[float, bool]:
    """Compute CNY cost for candidate/judge LLM calls, with conservative external fallback.

    Returns `(cost_cny, is_unpriced_fallback)` so the `max_cost_cny` circuit breaker always
    works on external OpenAI-compatible models while accurately flagging `has_unpriced_cost`.
    """
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    cache_tok = max(0, min(in_tok, int(cache_read_tokens or 0)))

    prov = (provider or "").strip().lower()
    mid = (model_id or "").strip()
    if ":" in mid and not prov:
        prov, mid = parse_model_spec(mid)
        prov = prov.lower()

    if not prov and not mid and in_tok == 0 and out_tok == 0:
        return 0.0, False

    breakdown = calculate_actual_cost_cny(
        category="agent_chat",
        provider=prov,
        model_id=mid,
        usage={
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cache_read_tokens": cache_tok,
        },
        status="success",
    )
    if breakdown.cost_basis != "unknown":
        return round(float(breakdown.cost_cny or 0.0), 6), False

    low_mid = mid.lower()
    in_rate, out_rate = EVAL_FALLBACK_CNY_PER_MILLION
    for pattern, rates in EVAL_EXTERNAL_CNY_PER_MILLION:
        if pattern in low_mid:
            in_rate, out_rate = rates
            break

    uncached_in = max(0, in_tok - cache_tok)
    cost = (
        (uncached_in / 1_000_000.0) * in_rate
        + (cache_tok / 1_000_000.0) * (in_rate * 0.25)
        + (out_tok / 1_000_000.0) * out_rate
    )
    return round(cost, 6), True


@dataclass
class EvalBudget:
    """All updates are synchronous on one event loop. In-flight requests may still finish."""

    max_cost: Decimal
    max_tokens: int
    cost: Decimal = Decimal(0)
    tokens: int = 0
    reason: str = ""
    cancelled: bool = False
    active: set[asyncio.Task[Any]] = field(default_factory=set, repr=False)

    def cancel(self) -> None:
        # Stop only live execution. Never interrupt teardown or a control DB commit.
        if self.cancelled:
            return
        self.cancelled = True
        for task in tuple(self.active):
            task.cancel()

    def record(self, cost: Decimal, tokens: int, *, missing: bool = False) -> None:
        self.cost += cost
        self.tokens += tokens
        if missing:
            self.reason = "模型未返回用量，已暂停后续评测请求"
        elif self.cost >= self.max_cost:
            self.reason = f"单次运行费用达到上限 ¥{self.cost:.6f} >= ¥{self.max_cost:.4f}"
        elif self.tokens >= self.max_tokens:
            self.reason = f"单次运行 Token 达到上限 {self.tokens} >= {self.max_tokens}"


class EvalCancelled(RuntimeError):
    """Supervisor cancellation, distinct from cancellation by the calling task."""


class EvalBudgetReached(RuntimeError):
    pass


@dataclass
class EvalMeter:
    """Count actual routed requests, including failed structured-output attempts and streamed replies."""

    budget: EvalBudget | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost: Decimal = Decimal(0)
    unpriced: bool = False
    responses: int = 0

    def wrap(self, model: Any, provider: str, model_id: str) -> WrapperModel:
        return _MeteredModel(model, self, provider, model_id)

    @asynccontextmanager
    async def interruptible(self):
        task = asyncio.current_task()
        if self.budget is None or task is None:
            yield
            return
        if self.budget.cancelled:
            raise EvalCancelled
        self.budget.active.add(task)
        try:
            yield
        except asyncio.CancelledError:
            if not self.budget.cancelled or task.uncancel() > 0:
                raise
            self.unpriced = True
            raise EvalCancelled from None
        finally:
            self.budget.active.discard(task)

    def check(self) -> None:
        if self.budget and self.budget.reason:
            raise EvalBudgetReached(self.budget.reason)

    @contextmanager
    def request_scope(self):
        self.check()
        try:
            yield
        except (TimeoutError, asyncio.CancelledError, httpx.TransportError, ModelAPIError) as exc:
            # A lost reply may have incurred charges. A pre-connect failure or an
            # explicit 4xx rejection (including unsupported structured output) is different.
            status = getattr(exc, "status_code", None)
            rejected = isinstance(status, int) and 400 <= status < 500
            if not rejected and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                self.unpriced = True
                if self.budget:
                    self.budget.record(Decimal(0), 0, missing=True)
            raise

    def record(self, provider: str, model_id: str, usage: Any) -> None:
        tokens_in = max(0, int(usage.input_tokens or 0))
        tokens_out = max(0, int(usage.output_tokens or 0))
        cached = min(tokens_in, max(0, int(usage.cache_read_tokens or 0)))
        amount, unknown = calculate_eval_cost_cny(provider, model_id, tokens_in, tokens_out, cached)
        cost = Decimal(str(amount))
        missing = not (tokens_in or tokens_out) or bool(getattr(usage, "unmeasured_requests", 0))
        self.responses += 1
        self.input_tokens += tokens_in
        self.output_tokens += tokens_out
        self.cache_read_tokens += cached
        self.cost += cost
        self.unpriced |= unknown or missing
        if self.budget:
            self.budget.record(cost, tokens_in + tokens_out, missing=missing)


class _MeteredModel(WrapperModel):
    def __init__(self, model: Any, meter: EvalMeter, provider: str, model_id: str):
        super().__init__(model)
        self.meter = meter
        self.eval_provider = provider
        self.eval_model_id = model_id

    async def request(self, *args: Any, **kwargs: Any):
        with self.meter.request_scope():
            response = await super().request(*args, **kwargs)
        self.meter.record(self.eval_provider, self.eval_model_id, response.usage)
        return response

    @asynccontextmanager
    async def request_stream(self, *args: Any, **kwargs: Any):
        with self.meter.request_scope():
            async with super().request_stream(*args, **kwargs) as stream:
                try:
                    yield stream
                finally:
                    self.meter.record(self.eval_provider, self.eval_model_id, stream.usage)
