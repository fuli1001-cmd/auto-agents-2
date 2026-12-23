"""Order isolated observations without changing the declared route or evidence order."""
from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .util import digest

# Only a full workspace candidate opts in. Samples and application checks have their own contracts.
_current = ContextVar("prototype_schedule", default=None)


def route_digests(actions):
    groups = {}
    for step in actions:
        groups.setdefault(step["route"], []).append(step)
    return {route: digest(steps) for route, steps in groups.items()}


@contextmanager
def for_candidate(pending, delta):
    prior = pending.get("browser_baseline", {})
    focus = pending["request"].get("controller_prototype_repair", {}).get("focus", [])
    affected = {item["route"] for item in focus}
    changed = {item["path"].removeprefix("design/prototypes/") for item in delta
               if item["path"].startswith("design/prototypes/")}
    token = _current.set((prior, affected, changed))
    try:
        yield
    finally:
        _current.reset(token)


def ordered(routes, actions):
    plan = _current.get()
    if not plan:
        return routes
    prior, affected, changed = plan
    current = route_digests(actions)
    # Shared selectors are a scheduling hint only. Each route still runs independently.
    selectors = {step["selector"] for step in actions if step["route"] in affected}
    related = {step["route"] for step in actions if step["selector"] in selectors}

    def priority(pair):
        route, resolved = pair
        if route in affected:
            return 0
        if route in current and route not in prior:
            return 1
        if current.get(route) != prior.get(route):
            return 2
        if route in related or unquote(urlsplit(resolved).path).lstrip("/") in changed:
            return 3
        return 4

    return sorted(routes, key=priority)


def _capacity():
    """Reserve headroom for Chromium and the controller. Unknown capacity stays serial."""
    try:
        if len(os.sched_getaffinity(0)) < 2:
            return 1
        memory = Path("/proc/meminfo").read_text().split("MemAvailable:", 1)[1].split()[0]
        available = int(memory) * 1024
        limit = Path("/sys/fs/cgroup/memory.max")
        if limit.exists() and (maximum := limit.read_text().strip()) != "max":
            available = min(available, int(maximum) - int(limit.with_name("memory.current").read_text()))
        cpu = limit.with_name("cpu.max")
        if cpu.exists():
            quota, period = cpu.read_text().split()
            if quota != "max" and int(quota) < 2 * int(period):
                return 1
        return 2 if available >= 1024**3 else 1
    except (OSError, AttributeError, ValueError, IndexError):
        return 1


def batches(viewports):
    capacity = _capacity() if _current.get() else 1
    for index in range(0, len(viewports), capacity):
        yield viewports[index:index + capacity]
