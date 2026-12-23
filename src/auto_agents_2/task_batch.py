"""Collect recoverable failures, but promptly propagate a task's pause/cancellation."""
import asyncio
from contextvars import ContextVar

_BATCH = ContextVar("provider_question_batch", default=None)


async def wait_for_batch():
    """Only change run-wide status after all other work is finished or parked."""
    batch = _BATCH.get()
    if batch is None:
        return
    tasks, waiting, changed = batch
    task = asyncio.current_task()
    if task not in tasks:
        return
    waiting[task] = asyncio.get_running_loop().create_future()
    changed.set()
    await waiting[task]


async def collect_batch(coroutines):
    tasks = []
    waiting = {}
    changed = asyncio.Event()
    token = _BATCH.set((tasks, waiting, changed))
    try:
        for coroutine in coroutines:
            tasks.append(asyncio.create_task(coroutine))
            tasks[-1].add_done_callback(lambda _: changed.set())
        while True:
            changed.clear()
            if any(task.cancelled() for task in tasks):
                raise asyncio.CancelledError()
            live = [task for task in tasks if not task.done()]
            if not live:
                break
            if all(task in waiting for task in live):
                waiting.pop(live[0]).set_result(None)
            await changed.wait()
        return [task.exception() or task.result() for task in tasks]
    finally:
        _BATCH.reset(token)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
