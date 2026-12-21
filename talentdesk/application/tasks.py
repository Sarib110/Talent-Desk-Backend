from __future__ import annotations

import asyncio
import logging
import os
import socket
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Optional
from uuid import uuid4

from talentdesk.application.ports.persistence import task_queue
from talentdesk.domain import tasks

logger = logging.getLogger("talentdesk.tasks")

Handler = Callable[[Dict[str, Any]], Awaitable[None]]
DeadHandler = Callable[[Dict[str, Any], str], Awaitable[None]]


class PermanentFailure(Exception):
    pass


@dataclass(frozen=True)
class TaskKind:
    name: str
    handler: Handler
    on_dead: Optional[DeadHandler] = None
    max_attempts: int = tasks.DEFAULT_MAX_ATTEMPTS
    lease_seconds: int = 600
    timeout_seconds: Optional[float] = None


_KINDS: Dict[str, TaskKind] = {}
_wake: Optional[asyncio.Event] = None


def register(
    name: str,
    handler: Handler,
    *,
    on_dead: Optional[DeadHandler] = None,
    max_attempts: int = tasks.DEFAULT_MAX_ATTEMPTS,
    lease_seconds: int = 600,
    timeout_seconds: Optional[float] = None,
) -> None:
    _KINDS[name] = TaskKind(name, handler, on_dead, max_attempts, lease_seconds, timeout_seconds)


def kinds() -> Dict[str, TaskKind]:
    return dict(_KINDS)


def _wake_event() -> asyncio.Event:
    global _wake
    if _wake is None:
        _wake = asyncio.Event()
    return _wake


async def enqueue(
    kind: str,
    payload: Dict[str, Any],
    *,
    dedupe_key: Optional[str] = None,
    run_after: Optional[datetime] = None,
) -> Optional[str]:
    spec = _KINDS.get(kind)
    if spec is None:
        raise ValueError(f"no task kind {kind!r} is registered")
    task_id = await task_queue.enqueue(
        kind, payload, dedupe_key=dedupe_key, run_after=run_after, max_attempts=spec.max_attempts
    )
    _wake_event().set()
    return task_id


async def run_one(worker_id: str, task: Dict[str, Any]) -> str:
    spec = _KINDS.get(task["kind"])
    if spec is None:
        await task_queue.fail(task["id"], worker_id, f"no handler for {task['kind']}", None)
        return tasks.DEAD

    async def keep_lease() -> None:
        while True:
            await asyncio.sleep(max(5, spec.lease_seconds // 3))
            await task_queue.heartbeat(task["id"], worker_id, spec.lease_seconds)

    keeper = asyncio.create_task(keep_lease())
    try:
        await asyncio.wait_for(spec.handler(task["payload"]), timeout=spec.timeout_seconds)
    except Exception as exc:  # noqa: BLE001 - every failure is recorded on the task
        error = tasks.short_error(exc)
        permanent = isinstance(exc, PermanentFailure)
        if permanent or tasks.gives_up(task["attempts"], task["maxAttempts"]):
            logger.error(
                "task %s (%s) gave up after %s attempts: %s", task["id"], task["kind"], task["attempts"], error
            )
            await task_queue.fail(task["id"], worker_id, error, None)
            if spec.on_dead:
                try:
                    await spec.on_dead(task["payload"], error)
                except Exception:  # noqa: BLE001
                    logger.exception("the give-up step of task %s failed", task["id"])
            return tasks.DEAD
        delay = tasks.backoff_seconds(task["attempts"])
        logger.warning("task %s (%s) failed, retry in %.0fs: %s", task["id"], task["kind"], delay, error)
        await task_queue.fail(task["id"], worker_id, error, delay)
        return tasks.QUEUED
    finally:
        keeper.cancel()
    await task_queue.complete(task["id"], worker_id)
    return tasks.DONE


class Worker:
    def __init__(self, concurrency: int, poll_seconds: float = 5.0) -> None:
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:6]}"
        self.concurrency = max(1, concurrency)
        self.poll_seconds = poll_seconds
        self._loops: list = []
        self._stopping = False

    async def _loop(self, slot: int) -> None:
        wake = _wake_event()
        while not self._stopping:
            try:
                task = await task_queue.claim(
                    self.worker_id, list(_KINDS), max(k.lease_seconds for k in _KINDS.values())
                )
            except Exception:  # noqa: BLE001 - a database hiccup never kills the worker
                logger.exception("task worker %s slot %s could not claim a task", self.worker_id, slot)
                task = None
                await asyncio.sleep(self.poll_seconds * 5)
            if task:
                await run_one(self.worker_id, task)
                continue
            wake.clear()
            try:
                await asyncio.wait_for(wake.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        if not _KINDS or self._loops:
            return
        self._loops = [asyncio.create_task(self._loop(i)) for i in range(self.concurrency)]
        logger.info("task worker %s started with %s slots", self.worker_id, self.concurrency)

    async def stop(self) -> None:
        self._stopping = True
        _wake_event().set()
        for loop in self._loops:
            loop.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        self._loops = []


def concurrency_from_env() -> int:
    return max(1, int(os.getenv("TASK_WORKER_CONCURRENCY", os.getenv("EXTRACTION_CONCURRENCY", "3")) or 3))


def worker_enabled() -> bool:
    return os.getenv("TASK_WORKER_ENABLED", "true").strip().lower() != "false"
