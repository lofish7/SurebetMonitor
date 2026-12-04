"""Reintents limitats amb backoff exponencial i jitter.

Política: els bloquejos (BlockedError) NO es reintenten mai. Els errors
temporals (xarxa, timeout, 429) es reintenten un nombre limitat de cops,
respectant Retry-After si el servidor l'indica.
"""
from __future__ import annotations

import random
import time
from typing import Callable, Optional, TypeVar

from core.errors import BlockedError, RateLimitedError

T = TypeVar("T")


def compute_backoff_seconds(attempt: int, *, base: float = 2.0,
                            max_seconds: float = 60.0, jitter: bool = True) -> float:
    """Backoff exponencial: base * 2^(attempt-1), topat a max_seconds."""
    value = base * (2 ** max(0, attempt - 1))
    value = min(value, max_seconds)
    if jitter:
        value *= random.uniform(0.5, 1.5)
    return value


def run_with_retries(
    operation: Callable[[], T],
    *,
    max_attempts: int = 3,
    base: float = 2.0,
    max_backoff: float = 60.0,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Optional[Callable[[int, str, float], None]] = None,
    retry_rate_limited: bool = True,
) -> T:
    """Executa `operation` amb reintents per a errors temporals.

    - BlockedError: es propaga immediatament (aturada segura).
    - RateLimitedError: espera Retry-After (o backoff) i reintenta.
    - Altres excepcions temporals: backoff exponencial i reintenta.
    - En esgotar els intents, es propaga l'última excepció.
    """
    last_error: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except BlockedError:
            raise
        except RateLimitedError as exc:
            last_error = exc
            if not retry_rate_limited:
                raise
            retry_after = getattr(exc, "retry_after", None)
            wait = retry_after if retry_after and retry_after > 0 else compute_backoff_seconds(attempt, base=base, max_seconds=max_backoff)
            if attempt < max_attempts:
                if on_retry:
                    on_retry(attempt, f"rate_limited: {exc}", wait)
                sleep(wait)
        except Exception as exc:   # errors temporals genèrics
            last_error = exc
            if attempt < max_attempts:
                wait = compute_backoff_seconds(attempt, base=base, max_seconds=max_backoff)
                if on_retry:
                    on_retry(attempt, f"temporal: {exc}", wait)
                sleep(wait)
    assert last_error is not None
    raise last_error
