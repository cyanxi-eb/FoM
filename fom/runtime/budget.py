"""Budget accounting, cost calculation, and doom-loop detection."""

from __future__ import annotations

import hashlib
import json
import math
import time
from typing import Any, Callable


class BudgetExceededError(RuntimeError):
    """Raised when a run exceeds its configured USD, token, or wall-time budget."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or f"Budget exceeded: {reason}")


class DoomLoopError(RuntimeError):
    """Raised when a tool repeats without progress or fails consecutively."""

    def __init__(
        self,
        signature: str,
        count: int,
        message: str | None = None,
    ) -> None:
        self.signature = signature
        self.count = count
        super().__init__(
            message or f"Doom loop detected ({count}x): {signature}"
        )


def _to_nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            f = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return f


def _extract_token_count(usage: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        if key in usage:
            raw = usage.get(key)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return None
            if not math.isfinite(raw) or raw < 0:
                return None
            return int(raw)
    return None


def compute_cost_usd(
    usage: dict[str, Any] | None,
    pricing: dict[str, Any] | None,
) -> float | None:
    """Compute USD cost from token *usage* and per-token *pricing*.

    Follows the OpenAI/DeepSeek convention where ``input_tokens`` includes
    ``cached_tokens`` (and ``cache_write_tokens``):
    ``uncached = max(0, input_tokens - cached_tokens - cache_write_tokens)``.

    Returns ``None`` when pricing or required usage counts are missing.
    """
    if not isinstance(usage, dict) or not isinstance(pricing, dict):
        return None

    input_tokens = _extract_token_count(usage, ("input_tokens", "inputTokens"))
    output_tokens = _extract_token_count(usage, ("output_tokens", "outputTokens"))
    if input_tokens is None or output_tokens is None:
        return None

    cached_tokens = (
        _extract_token_count(usage, ("cached_tokens", "cacheReadTokens")) or 0
    )
    cache_write_tokens = (
        _extract_token_count(usage, ("cache_write_tokens", "cacheWriteTokens")) or 0
    )

    p_prompt = _to_nonneg_float(pricing.get("prompt"))
    p_completion = _to_nonneg_float(pricing.get("completion"))
    if p_prompt is None or p_completion is None:
        return None

    p_cache_read = _to_nonneg_float(pricing.get("input_cache_read"))
    p_cache_write = _to_nonneg_float(pricing.get("input_cache_write"))

    if cached_tokens > 0 and p_cache_read is None:
        return None
    if cache_write_tokens > 0 and p_cache_write is None:
        return None

    uncached = max(0, input_tokens - cached_tokens - cache_write_tokens)
    cost = (
        uncached * p_prompt
        + cached_tokens * (p_cache_read or 0.0)
        + cache_write_tokens * (p_cache_write or 0.0)
        + output_tokens * p_completion
    )
    return cost


class BudgetTracker:
    """Tracks cumulative USD spend, token usage, and wall-clock time."""

    def __init__(
        self,
        max_usd: float | None = None,
        max_tokens: int | None = None,
        max_seconds: float | None = None,
        *,
        _clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_usd is not None:
            if isinstance(max_usd, bool) or not isinstance(max_usd, (int, float)) or not math.isfinite(max_usd) or max_usd <= 0:
                raise ValueError("max_usd must be a positive finite number")
        if max_tokens is not None:
            if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
                raise ValueError("max_tokens must be a positive integer")
        if max_seconds is not None:
            if isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)) or not math.isfinite(max_seconds) or max_seconds <= 0:
                raise ValueError("max_seconds must be a positive finite number")

        self.max_usd = float(max_usd) if max_usd is not None else None
        self.max_tokens = max_tokens
        self.max_seconds = float(max_seconds) if max_seconds is not None else None
        self._clock = _clock
        self._start = _clock()
        self.spent_usd: float = 0.0
        self.total_tokens: int = 0
        self.cost_known: bool = True

    def record(
        self,
        usage: dict[str, Any] | None,
        pricing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Accumulate *usage* (and optional *pricing*), check limits, return status."""
        if isinstance(usage, dict):
            inp = _extract_token_count(usage, ("input_tokens", "inputTokens"))
            out = _extract_token_count(usage, ("output_tokens", "outputTokens"))
            if inp is not None:
                self.total_tokens += inp
            if out is not None:
                self.total_tokens += out

            if pricing is not None:
                cost = compute_cost_usd(usage, pricing)
            else:
                cost = _to_nonneg_float(usage.get("cost_usd"))
            if cost is None:
                self.cost_known = False
            else:
                self.spent_usd += cost
        else:
            self.cost_known = False

        self.check()
        return self.status()

    def check(self) -> None:
        """Raise BudgetExceededError if any configured limit has been exceeded."""
        elapsed = self._clock() - self._start
        if self.max_seconds is not None and elapsed > self.max_seconds:
            raise BudgetExceededError(
                "seconds",
                f"Elapsed time {elapsed:.3f}s exceeded limit {self.max_seconds:.3f}s",
            )
        if self.max_tokens is not None and self.total_tokens > self.max_tokens:
            raise BudgetExceededError(
                "tokens",
                f"Total tokens {self.total_tokens} exceeded limit {self.max_tokens}",
            )
        if self.max_usd is not None and self.spent_usd > self.max_usd:
            raise BudgetExceededError(
                "usd",
                f"Spent ${self.spent_usd:.6f} exceeded limit ${self.max_usd:.6f}",
            )

    def status(self) -> dict[str, Any]:
        """Return a snapshot dict of current consumption and limits."""
        return {
            "spent_usd": round(self.spent_usd, 10),
            "total_tokens": self.total_tokens,
            "elapsed_s": round(max(0.0, self._clock() - self._start), 3),
            "limits": {
                "max_usd": self.max_usd,
                "max_tokens": self.max_tokens,
                "max_seconds": self.max_seconds,
            },
            "cost_known": self.cost_known,
        }


class DoomLoopDetector:
    """Detects consecutive identical tool calls/outcomes or repeated failures."""

    def __init__(self, window: int = 4) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise ValueError("window must be a positive integer")
        self.window = window
        self._last_sig: str | None = None
        self._sig_count = 0
        self._fail_count = 0

    def observe(
        self,
        tool_name: str,
        args: Any,
        outcome: str,
        failed: bool = False,
    ) -> None:
        """Record a tool invocation outcome; raise DoomLoopError when stuck."""
        try:
            args_blob = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            args_blob = repr(args)
        args_hash = hashlib.sha256(args_blob.encode("utf-8", errors="replace")).hexdigest()[:16]
        outcome_hash = hashlib.sha256(
            str(outcome).encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        sig = f"{tool_name}:{args_hash}:{outcome_hash}"

        if sig == self._last_sig:
            self._sig_count += 1
        else:
            self._last_sig = sig
            self._sig_count = 1

        if failed:
            self._fail_count += 1
        else:
            self._fail_count = 0

        if self._sig_count >= self.window:
            raise DoomLoopError(sig, self._sig_count)
        if self._fail_count >= self.window:
            raise DoomLoopError(f"{tool_name}:failed:{args_hash}", self._fail_count)

    def reset(self) -> None:
        """Clear accumulated observation state."""
        self._last_sig = None
        self._sig_count = 0
        self._fail_count = 0
