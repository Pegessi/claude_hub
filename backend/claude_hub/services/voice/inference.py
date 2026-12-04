"""Bound native speech work even when an asyncio caller is cancelled."""

from __future__ import annotations

import asyncio
import weakref
from typing import Callable, TypeVar

T = TypeVar("T")
_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


async def speech_inference(kind: str, operation: Callable[[], T]) -> T:
    # Waiters stay in asyncio, never as threads blocked on the engine's native lock.
    gates = _gates.setdefault(asyncio.get_running_loop(), {})
    gate = gates.setdefault(kind, asyncio.Lock())
    async with gate:
        job = asyncio.create_task(asyncio.to_thread(operation))
        cancelled = False
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                # Native inference cannot be cancelled. Keep ownership until it ends.
                cancelled = True
            except Exception:
                break
        if cancelled:
            if not job.cancelled():
                job.exception()
            raise asyncio.CancelledError
        return job.result()
