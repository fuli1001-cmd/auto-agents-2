"""Observations for display only. These events never advance workflow gates."""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

from .errors import AA2Error, PROTOTYPE_BROWSER_INTERRUPTED, PrototypeBrowserError
from .util import identifier

current_activity = ContextVar("aa2_activity", default=None)


async def capture_output(process, *, machine_limit=32 * 1024 * 1024):
    """Drain both streams, observing bytes without publishing their contents."""
    activity = current_activity.get()

    async def drain(stream):
        data = bytearray()
        while chunk := await stream.read(65536):
            data.extend(chunk)
            if len(data) > machine_limit:
                raise AA2Error("Machine output exceeds supported parsing capacity; capture is incomplete")
            if activity:
                activity.output()
        return bytes(data)

    readers = [asyncio.create_task(drain(process.stdout)), asyncio.create_task(drain(process.stderr))]
    try:
        if process.stdin:
            process.stdin.close()
        stdout, stderr, _ = await asyncio.gather(*readers, process.wait())
        return stdout, stderr
    finally:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


@contextmanager
def observe_activity(store, run_id, label):
    activity = Activity(store, run_id, label)
    token = current_activity.set(activity)
    try:
        yield activity
    except (asyncio.CancelledError, KeyboardInterrupt):
        activity.finish("interrupted")
        raise
    except BaseException as exc:
        activity.fail(exc)
        raise
    else:
        if not activity.finished:
            activity.finish()
    finally:
        current_activity.reset(token)


class Activity:
    def __init__(self, store, run_id, label, *, total=None):
        self.store, self.run_id = store, run_id
        self.id = identifier("activity")
        self.last_published = 0.0
        self.last_output = None
        self.finished = False
        self._event(run_id, "activity.started", {"activity": self.id, "label": label, "total": total})

    def output(self):
        self.last_output = time.time()
        if time.monotonic() - self.last_published >= 1:
            self.last_published = time.monotonic()
            self._event(self.run_id, "activity.output", {"activity": self.id, "last_output": self.last_output})

    def progress(self, done, total):
        self._event(self.run_id, "activity.progress", {"activity": self.id, "done": done, "total": total,
                                                          "last_output": self.last_output})

    def fail(self, exc):
        if isinstance(exc, PrototypeBrowserError) and exc.failure_kind:
            outcome = "error" if exc.failure_kind in PROTOTYPE_BROWSER_INTERRUPTED else "unpassed"
            self.finish(outcome, diagnostic=exc.failure_kind)
            return
        reason = next((code for cls, code in ((TimeoutError, "timeout"), (PermissionError, "permission"),
                                              (FileNotFoundError, "missing_file")) if isinstance(exc, cls)), None)
        self.finish("error", diagnostic=reason)

    def finish(self, outcome="success", *, diagnostic=None):
        if self.finished:
            return
        self.finished = True
        self._event(self.run_id, "activity.finished", {"activity": self.id, "outcome": outcome,
                                                          **({"diagnostic": diagnostic} if diagnostic else {}),
                                                          "last_output": self.last_output})

    def _event(self, *args):
        safe_event(self.store, *args)


def safe_event(store, *args):
    try:
        store.event(*args)
    except (OSError, sqlite3.Error):
        try:
            print("aa2: progress event could not be persisted", file=sys.stderr)
        except OSError:
            pass
