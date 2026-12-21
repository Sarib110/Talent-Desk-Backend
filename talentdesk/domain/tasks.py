import random
from typing import Callable

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
DEAD = "dead"
LIVE_STATES = (QUEUED, RUNNING)

DEFAULT_MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 15.0
BACKOFF_CAP_SECONDS = 900.0
ERROR_CHARS = 2000


def backoff_seconds(
    attempt: int,
    *,
    base: float = BACKOFF_BASE_SECONDS,
    cap: float = BACKOFF_CAP_SECONDS,
    jitter: float = 0.2,
    rand: Callable[[], float] = random.random,
) -> float:
    delay = min(cap, base * (2 ** max(0, attempt - 1)))
    return max(0.0, delay * (1 - jitter + 2 * jitter * rand()))


def gives_up(attempts: int, max_attempts: int) -> bool:
    return attempts >= max_attempts


def short_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:ERROR_CHARS]
