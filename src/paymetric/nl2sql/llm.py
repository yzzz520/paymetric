"""LLM client used by the ablation arms.

Deliberately thin, and deliberately *not* a wrapper around a model abstraction:
the ablation needs exact, auditable facts per call — prompt/completion tokens,
how many attempts it took, whether it was rate limited, which model actually
answered, and how long it took. Those are the columns of the comparison table, so
they are collected here rather than reconstructed later.

Robustness rules:

* **429 / 5xx are retried with exponential backoff (max 3 attempts)**, and every
  rate-limited attempt is counted, not silently swallowed.
* **Any other failure degrades to "no SQL"** instead of raising: one bad case must
  not abort a 58-case run.
* **No network on import.** The client object is built lazily and the constructor
  never contacts the endpoint, which keeps the test suite offline.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings, get_settings

_SQL_FENCE_RE = re.compile(r"```(?:sql)?\s*(.+?)```", re.S | re.I)


@dataclass
class LLMUsage:
    """Token and attempt accounting for one arm over the whole run."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    rate_limited: int = 0
    failed_calls: int = 0
    retries: int = 0
    model: str = ""
    latency_ms: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def add(self, other: "LLMUsage") -> None:
        self.calls += other.calls
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.rate_limited += other.rate_limited
        self.failed_calls += other.failed_calls
        self.retries += other.retries
        self.latency_ms += other.latency_ms
        if other.model:
            self.model = other.model

    def delta(self, before: "LLMUsage") -> "LLMUsage":
        return LLMUsage(
            calls=self.calls - before.calls,
            prompt_tokens=self.prompt_tokens - before.prompt_tokens,
            completion_tokens=self.completion_tokens - before.completion_tokens,
            rate_limited=self.rate_limited - before.rate_limited,
            failed_calls=self.failed_calls - before.failed_calls,
            retries=self.retries - before.retries,
            model=self.model,
            latency_ms=self.latency_ms - before.latency_ms,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "rate_limited": self.rate_limited,
            "failed_calls": self.failed_calls,
            "retries": self.retries,
            "model": self.model,
            "latency_ms": round(self.latency_ms, 2),
        }


@dataclass
class LLMResponse:
    text: str
    usage: LLMUsage = field(default_factory=LLMUsage)
    attempts: int = 1
    error: str | None = None

    @property
    def sql(self) -> str | None:
        return extract_sql(self.text)


_STATEMENT_RE = re.compile(
    r"(?is)^(select|with|insert|update|delete|drop|alter|create|replace|pragma|attach|vacuum)\b"
)


def extract_sql(text: str) -> str | None:
    """Pull one SQL statement out of a model reply; tolerate fences and prose.

    Returns ``None`` only when the reply contains no statement at all. A reply that
    *is* a statement but a forbidden one (``DELETE ...``) is returned verbatim on
    purpose: rejecting it is the validator's job, and the ablation needs to see
    that rejection to attribute it to the guardrail arm rather than to parsing.
    """
    if not text:
        return None
    body = text.strip()
    if "```" in body:
        blocks = _SQL_FENCE_RE.findall(body)
        if blocks:
            body = max(blocks, key=len).strip()
    m = re.search(r"(?is)\b(select|with|insert|update|delete|drop|alter|create|replace|pragma)\b", body)
    if m:
        body = body[m.start():]
    body = body.strip().rstrip(";").strip()
    if not _STATEMENT_RE.match(body):
        return None
    return body or None


class LLMClient:
    """OpenAI-compatible chat client with retry/backoff and usage accounting."""

    MAX_ATTEMPTS = 3
    BACKOFF_BASE_S = 1.5
    MAX_BACKOFF_S = 12.0
    MIN_INTERVAL_S = 0.0

    def __init__(
        self,
        settings: Settings | None = None,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 700,
        request_timeout_s: float | None = None,
        min_interval_s: float | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.model = model or self.settings.llm_model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.request_timeout_s = request_timeout_s or self.settings.llm_timeout_s
        if min_interval_s is not None:
            self.MIN_INTERVAL_S = min_interval_s
        self.usage = LLMUsage(model=self.model)
        self._client: Any = None
        self._last_call_at = 0.0

    # -- capability ------------------------------------------------------
    @property
    def available(self) -> bool:
        return bool(self.settings.effective_api_key)

    @property
    def base_url(self) -> str:
        return self.settings.openai_base_url

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from openai import OpenAI  # imported lazily: tests must stay offline
        except Exception as exc:  # pragma: no cover - import guard
            raise RuntimeError(f"openai package unavailable: {exc}") from exc
        self._client = OpenAI(
            api_key=self.settings.effective_api_key,
            base_url=self.settings.openai_base_url,
            timeout=self.request_timeout_s,
            max_retries=0,  # we do our own accounting-friendly retries
        )
        return self._client

    # -- call ------------------------------------------------------------
    def complete(self, system: str, user: str) -> LLMResponse:
        if not self.available:
            return LLMResponse(text="", error="llm_unavailable")

        try:
            client = self._ensure_client()
        except Exception as exc:  # noqa: BLE001 - missing package must not abort a run
            self.usage.failed_calls += 1
            return LLMResponse(text="", error=f"{type(exc).__name__}: {exc}")
        usage = LLMUsage(model=self.model)
        last_error: str | None = None

        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            if self.MIN_INTERVAL_S > 0:
                wait = self.MIN_INTERVAL_S - (time.perf_counter() - self._last_call_at)
                if wait > 0:
                    time.sleep(wait)
            t0 = time.perf_counter()
            try:
                resp = client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    temperature=self.temperature,
                    max_tokens=self.max_tokens,
                )
                self._last_call_at = time.perf_counter()
                usage.latency_ms += (self._last_call_at - t0) * 1000
                usage.calls += 1
                usage.retries += attempt - 1
                body = (resp.choices[0].message.content or "").strip()
                if getattr(resp, "model", None):
                    usage.model = str(resp.model)
                if getattr(resp, "usage", None):
                    usage.prompt_tokens += int(resp.usage.prompt_tokens or 0)
                    usage.completion_tokens += int(resp.usage.completion_tokens or 0)
                self.usage.add(usage)
                return LLMResponse(text=body, usage=usage, attempts=attempt)
            except Exception as exc:  # noqa: BLE001 - classified below
                self._last_call_at = time.perf_counter()
                usage.latency_ms += (self._last_call_at - t0) * 1000
                status = _status_code(exc)
                last_error = f"{type(exc).__name__}: {exc}"
                if status == 429:
                    usage.rate_limited += 1
                retryable = status in (408, 409, 425, 429, 500, 502, 503, 504) or status is None
                if attempt >= self.MAX_ATTEMPTS or not retryable:
                    usage.calls += 1
                    usage.failed_calls += 1
                    usage.retries += attempt - 1
                    self.usage.add(usage)
                    return LLMResponse(text="", usage=usage, attempts=attempt, error=last_error)
                backoff = min(self.MAX_BACKOFF_S, self.BACKOFF_BASE_S ** attempt)
                time.sleep(backoff)

        return LLMResponse(text="", usage=usage, attempts=self.MAX_ATTEMPTS, error=last_error)

    # -- accounting helpers ----------------------------------------------
    def mark(self) -> LLMUsage:
        """Snapshot for per-case deltas."""
        return LLMUsage(
            calls=self.usage.calls,
            prompt_tokens=self.usage.prompt_tokens,
            completion_tokens=self.usage.completion_tokens,
            rate_limited=self.usage.rate_limited,
            failed_calls=self.usage.failed_calls,
            retries=self.usage.retries,
            model=self.usage.model,
            latency_ms=self.usage.latency_ms,
        )

    def usage_since(self, snapshot: LLMUsage) -> LLMUsage:
        return self.usage.delta(snapshot)


def _status_code(exc: Exception) -> int | None:
    for attr in ("status_code", "http_status", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    if response is not None:
        code = getattr(response, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def build_client(settings: Settings | None = None, **kwargs: Any) -> LLMClient:
    return LLMClient(settings=settings, **kwargs)


def describe_pricing() -> dict[str, Any]:
    """DeepSeek list prices used for cost estimates (USD per 1M tokens).

    Source: https://api-docs.deepseek.com/quick_start/pricing, fetched 2026-12-12.
    The page lists `deepseek-flash` and `deepseek-v4-pro`; `deepseek-chat` is a
    legacy alias and its tier is not published there, so cost is reported as the
    [flash, pro] band instead of a single number.
    """
    return {
        "source_url": "https://api-docs.deepseek.com/quick_start/pricing",
        "fetched_on": "2026-12-12",
        "note": "deepseek-chat is a legacy alias; tier not stated on the pricing page",
        "tiers_usd_per_mtok": {
            "deepseek-flash": {
                "input_cache_miss_offpeak": 0.15,
                "input_cache_miss_peak": 0.30,
                "output_offpeak": 0.60,
                "output_peak": 1.20,
            },
            "deepseek-v4-pro": {
                "input_cache_miss_offpeak": 0.66,
                "input_cache_miss_peak": 1.32,
                "output_offpeak": 1.98,
                "output_peak": 3.96,
            },
        },
    }


def estimate_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    tier: str = "deepseek-flash",
    peak: bool = False,
) -> float:
    price = describe_pricing()["tiers_usd_per_mtok"][tier]
    key_in = "input_cache_miss_peak" if peak else "input_cache_miss_offpeak"
    key_out = "output_peak" if peak else "output_offpeak"
    return (
        prompt_tokens / 1_000_000 * price[key_in]
        + completion_tokens / 1_000_000 * price[key_out]
    )


def cost_band_usd(prompt_tokens: int, completion_tokens: int, peak: bool = False) -> dict[str, float]:
    return {
        "flash": round(estimate_cost_usd(prompt_tokens, completion_tokens, "deepseek-flash", peak), 6),
        "pro": round(estimate_cost_usd(prompt_tokens, completion_tokens, "deepseek-v4-pro", peak), 6),
    }


#: Map the model name the provider echoes back onto a billing tier.
_TIER_BY_MODEL = {
    "deepseek-flash": "flash",
    "deepseek-v4-flash": "flash",
    "deepseek-v4-flash-vision-exp": "flash",
    "deepseek-v4-pro": "pro",
    "deepseek-chat": "flash",   # legacy alias; observed to be served by flash
    "deepseek-reasoner": "pro",
}


def resolve_tier(model: str | None) -> str | None:
    """Billing tier for an observed model name (``None`` when unknown)."""
    if not model:
        return None
    return _TIER_BY_MODEL.get(model.strip().lower())


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str, indent=1)
