"""Bounded concurrency runner for async controller operations."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


class RateLimiter:
    """Run coroutines with bounded concurrency (sliding window)."""

    def __init__(self, max_concurrent: int = 5, delay_between_batches: float = 0.0) -> None:
        self._max_concurrent = max(1, max_concurrent)
        self.delay_between_batches = delay_between_batches

    async def execute_batch[T](
        self,
        coros: list[Coroutine[Any, Any, T]],
        batch_size: int | None = None,
        *,
        return_exceptions: bool = False,
        abort_on: tuple[type[BaseException], ...] = (),
    ) -> list[T | BaseException]:
        """Execute coroutines with at most ``batch_size`` in flight at once.

        With ``return_exceptions`` set, failures are returned in place of
        results rather than raised. If ``abort_on`` is given and a coroutine
        raises a matching error (e.g. transport timeout), any unstarted
        coroutines are closed and skipped rather than hammering an offline host.
        """
        if not coros:
            return []
        limit = max(1, batch_size if batch_size is not None else self._max_concurrent)
        sem = asyncio.Semaphore(limit)
        aborted = False

        async def _run(coro: Coroutine[Any, Any, T]) -> T | BaseException | None:
            nonlocal aborted
            try:
                async with sem:
                    if aborted:
                        coro.close()
                        return None
                    return await coro
            except BaseException as err:
                coro.close()
                if abort_on and isinstance(err, abort_on):
                    aborted = True
                if return_exceptions and not isinstance(err, asyncio.CancelledError):
                    return err
                raise

        tasks = [asyncio.create_task(_run(coro)) for coro in coros]
        try:
            raw = await asyncio.gather(*tasks, return_exceptions=return_exceptions)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if abort_on:
            return [r for r in raw if r is not None]
        return raw  # type: ignore[return-value]
