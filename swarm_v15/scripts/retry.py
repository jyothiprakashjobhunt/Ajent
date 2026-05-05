#!/usr/bin/env python3
"""
retry.py — Exponential backoff and failure classification (Update #8)

Provides:
  - RetryConfig  — configurable backoff settings
  - FailureClass — enum of failure types for smart retry decisions
  - classify_failure() — decide whether to retry, skip, or escalate
  - with_retry()       — decorator / context manager for retried calls
  - RetryExecutor      — runs a callable with full retry logic + logging

Usage:
    from retry import RetryExecutor, RetryConfig

    config   = RetryConfig(max_attempts=4, base_delay=5.0, max_delay=120.0)
    executor = RetryExecutor(config)
    result   = executor.run("coder", my_agent_function, arg1, arg2)
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, TypeVar

from logger import get_logger

log = get_logger("retry")

T = TypeVar("T")

# ─────────────────────────────────────────────────────────────
# Failure classification
# ─────────────────────────────────────────────────────────────

class FailureClass(Enum):
    """
    Classification of agent failures.
    Determines whether to retry, escalate immediately, or skip.
    """
    TRANSIENT       = auto()   # network blip, rate limit — retry with backoff
    RATE_LIMITED    = auto()   # 429 — retry with longer delay
    AUTH_ERROR      = auto()   # 401/403 — don't retry, fix credentials
    NOT_FOUND       = auto()   # 404 — don't retry, fix configuration
    LOGIC_ERROR     = auto()   # agent returned bad output — retry once
    TEST_FAILURE    = auto()   # tests failed — retry after code fix
    VALIDATION_FAIL = auto()   # lint/critic blocked — retry after code fix
    ESCALATE        = auto()   # max iterations or permanent failure


# Retry decisions per failure class
_SHOULD_RETRY: dict[FailureClass, bool] = {
    FailureClass.TRANSIENT:       True,
    FailureClass.RATE_LIMITED:    True,
    FailureClass.AUTH_ERROR:      False,
    FailureClass.NOT_FOUND:       False,
    FailureClass.LOGIC_ERROR:     True,
    FailureClass.TEST_FAILURE:    True,
    FailureClass.VALIDATION_FAIL: True,
    FailureClass.ESCALATE:        False,
}

# Extra delay multipliers (applied on top of exponential backoff)
_DELAY_MULTIPLIER: dict[FailureClass, float] = {
    FailureClass.RATE_LIMITED: 3.0,
    FailureClass.TRANSIENT:    1.0,
    FailureClass.LOGIC_ERROR:  0.5,
    FailureClass.TEST_FAILURE: 0.5,
}


def classify_failure(error: Exception | str) -> FailureClass:
    """
    Classify a failure into a FailureClass based on the error message.

    Args:
        error: Exception or string describing the failure.

    Returns:
        FailureClass that determines retry strategy.
    """
    msg = str(error).lower()

    if any(code in msg for code in ("401", "403", "unauthorized", "forbidden", "invalid token")):
        return FailureClass.AUTH_ERROR

    if any(code in msg for code in ("404", "not found", "no such")):
        return FailureClass.NOT_FOUND

    if any(code in msg for code in ("429", "rate limit", "too many requests", "quota",
                                     "overloaded", "capacity")):
        return FailureClass.RATE_LIMITED

    if any(term in msg for term in ("timeout", "connection", "network", "unreachable",
                                     "502", "503", "504", "gateway")):
        return FailureClass.TRANSIENT

    if any(term in msg for term in ("test", "pytest", "jest", "coverage", "assertion")):
        return FailureClass.TEST_FAILURE

    if any(term in msg for term in ("lint", "flake8", "eslint", "critic", "blocking",
                                     "violation", "security", "secret")):
        return FailureClass.VALIDATION_FAIL

    if any(term in msg for term in ("json", "parse", "schema", "invalid response")):
        return FailureClass.LOGIC_ERROR

    return FailureClass.TRANSIENT   # default: assume transient


def _extract_retry_after(error: Exception | str) -> float | None:
    """
    Extract a Retry-After value (seconds) from a rate-limit error message.
    Anthropic and OpenAI include this in 429 response bodies.
    Returns None if not found.
    """
    match = re.search(r"retry.after[\":\s]+(\d+)", str(error), re.IGNORECASE)
    if match:
        return float(match.group(1))
    return None


def should_retry(failure: FailureClass) -> bool:
    """Return True if this failure class is worth retrying."""
    return _SHOULD_RETRY.get(failure, True)


# ─────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────

@dataclass
class RetryConfig:
    """
    Configuration for exponential backoff retry behaviour.

    Attributes:
        max_attempts: Total attempts including the first try (default: 4)
        base_delay:   Initial delay in seconds before first retry (default: 5.0)
        max_delay:    Cap on delay between retries in seconds (default: 120.0)
        jitter:       Add random jitter to prevent thundering herd (default: True)
        jitter_range: Max seconds of random jitter to add (default: 5.0)
    """
    max_attempts: int   = 4
    base_delay:   float = 5.0
    max_delay:    float = 120.0
    jitter:       bool  = True
    jitter_range: float = 5.0

    def delay_for(self, attempt: int, failure: FailureClass) -> float:
        """
        Calculate the delay before the next retry attempt.

        Uses exponential backoff: base_delay * 2^(attempt-1)
        Capped at max_delay, with optional jitter.

        Args:
            attempt: The attempt number that just failed (1-indexed).
            failure: The classified failure type.

        Returns:
            Seconds to wait before the next attempt.
        """
        exp_delay   = self.base_delay * (2 ** (attempt - 1))
        multiplier  = _DELAY_MULTIPLIER.get(failure, 1.0)
        delay       = min(exp_delay * multiplier, self.max_delay)

        if self.jitter:
            delay += random.uniform(0, self.jitter_range)

        return round(delay, 1)


# ─────────────────────────────────────────────────────────────
# RetryExecutor
# ─────────────────────────────────────────────────────────────

@dataclass
class RetryResult:
    """Result of a retried execution."""
    success:       bool
    value:         Any
    attempts:      int
    failure_class: FailureClass | None = None
    last_error:    str                 = ""
    total_delay:   float               = 0.0


class RetryExecutor:
    """
    Runs a callable with exponential backoff and failure classification.

    Usage:
        executor = RetryExecutor(RetryConfig(max_attempts=4, base_delay=5))
        result   = executor.run("coder", my_function, arg1, kwarg=value)

        if result.success:
            use(result.value)
        else:
            handle_failure(result.failure_class, result.last_error)
    """

    def __init__(self, config: RetryConfig | None = None) -> None:
        self.config = config or RetryConfig()

    def run(
        self,
        label:    str,
        fn:       Callable[..., T],
        *args:    Any,
        **kwargs: Any,
    ) -> RetryResult:
        """
        Execute fn(*args, **kwargs) with retry logic.

        Args:
            label:   Human-readable label for logging (e.g. 'coder', 'git push')
            fn:      The callable to execute.
            *args:   Positional arguments for fn.
            **kwargs:Keyword arguments for fn.

        Returns:
            RetryResult describing outcome, attempts, and delays.
        """
        total_delay:   float              = 0.0
        last_error:    str                = ""
        failure_class: FailureClass | None = None

        for attempt in range(1, self.config.max_attempts + 1):
            try:
                log.debug("[%s] Attempt %d/%d", label, attempt, self.config.max_attempts)
                value = fn(*args, **kwargs)
                if attempt > 1:
                    log.info("[%s] Succeeded on attempt %d", label, attempt)
                return RetryResult(
                    success=True, value=value, attempts=attempt,
                    total_delay=total_delay,
                )

            except Exception as exc:
                last_error    = str(exc)
                failure_class = classify_failure(exc)

                log.warning(
                    "[%s] Attempt %d failed (%s): %s",
                    label, attempt, failure_class.name, last_error[:120],
                )

                # Don't retry certain failure classes
                if not should_retry(failure_class):
                    log.error(
                        "[%s] Non-retryable failure (%s) — escalating immediately",
                        label, failure_class.name,
                    )
                    break

                # No more attempts left
                if attempt >= self.config.max_attempts:
                    log.error(
                        "[%s] All %d attempts exhausted — failure class: %s",
                        label, self.config.max_attempts, failure_class.name,
                    )
                    break

                # Calculate and apply backoff delay
                # For RATE_LIMITED: honour Retry-After if present (avoids wasted retries)
                retry_after = (
                    _extract_retry_after(exc)
                    if failure_class == FailureClass.RATE_LIMITED
                    else None
                )
                delay = retry_after if retry_after else self.config.delay_for(attempt, failure_class)
                total_delay += delay
                log.info(
                    "[%s] Retrying in %.1fs (%s)...",
                    label, delay,
                    "Retry-After header" if retry_after else f"backoff for {failure_class.name}",
                )
                time.sleep(delay)

        return RetryResult(
            success=False,
            value=None,
            attempts=attempt,
            failure_class=failure_class,
            last_error=last_error,
            total_delay=total_delay,
        )


# ─────────────────────────────────────────────────────────────
# Default executor (shared instance)
# ─────────────────────────────────────────────────────────────

DEFAULT_CONFIG   = RetryConfig(max_attempts=4, base_delay=5.0, max_delay=120.0)
default_executor = RetryExecutor(DEFAULT_CONFIG)


def run_with_retry(
    label: str,
    fn:    Callable[..., T],
    *args: Any,
    **kwargs: Any,
) -> RetryResult:
    """
    Run fn with default retry config.
    Convenience wrapper around RetryExecutor.run().
    """
    return default_executor.run(label, fn, *args, **kwargs)


# ─────────────────────────────────────────────────────────────
# CLI — python3 scripts/retry.py (runs a self-test)
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    print("Testing RetryExecutor with exponential backoff...\n")

    attempt_counts = {"n": 0}

    def _flaky_function() -> str:
        attempt_counts["n"] += 1
        if attempt_counts["n"] < 3:
            raise ConnectionError("Connection refused (simulated)")
        return "success"

    config   = RetryConfig(max_attempts=4, base_delay=0.1, jitter=False)
    executor = RetryExecutor(config)
    result   = executor.run("test-fn", _flaky_function)

    print(f"Success:     {result.success}")
    print(f"Attempts:    {result.attempts}")
    print(f"Total delay: {result.total_delay:.1f}s")
    print(f"Value:       {result.value}")

    assert result.success,          "Should have succeeded"
    assert result.attempts == 3,    "Should have taken 3 attempts"
    print("\n✅ RetryExecutor self-test passed")

    # Test non-retryable
    attempt_counts["n"] = 0
    def _auth_error() -> None:
        raise RuntimeError("HTTP 401 Unauthorized")

    result2 = executor.run("auth-test", _auth_error)
    assert not result2.success,                              "Should fail"
    assert result2.failure_class == FailureClass.AUTH_ERROR, "Should classify as AUTH_ERROR"
    assert result2.attempts == 1,                            "Should not retry auth errors"
    print("✅ Non-retryable failure classification passed")
