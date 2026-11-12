"""Separate controller startup from the fault/cancellation window under test."""
import asyncio


async def capture_started(workflow_task, signal, *, timeout=30):
    # Direct authoring now includes committed candidate creation and stage CAS.
    # This bounds setup only; capture, repeated cancellation and cleanup deadlines
    # remain in the individual fault fixtures.
    waiter = asyncio.create_task(signal.wait())
    try:
        done, _ = await asyncio.wait({workflow_task, waiter}, timeout=timeout,
                                     return_when=asyncio.FIRST_COMPLETED)
        if workflow_task in done:
            result = await workflow_task  # Surface an actual pre-capture exception.
            status = result.get("status") if isinstance(result, dict) else type(result).__name__
            raise AssertionError("Workflow finished before the controlled capture window: " + str(status))
        if waiter not in done:
            raise TimeoutError("Controller did not reach the controlled capture window")
    finally:
        if not waiter.done():
            waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
