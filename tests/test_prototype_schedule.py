"""Ordered records for prioritized, isolated viewport pairs."""
import asyncio
from pathlib import Path

import pytest
from test_browser import browser_cache as browser_cache

from auto_agents_2 import design, prototype_schedule
from auto_agents_2.approvals import exact_actions
from auto_agents_2.errors import PrototypeBrowserError
from auto_agents_2.models import BrowserAction
from auto_agents_2.prototype_contract import PROTOTYPE_VIEWPORTS


def test_schedule_is_scoped_and_keeps_the_declared_order_within_priorities(monkeypatch):
    names = ["/quiet", "/edited", "/changed", "/failed", "/shared", "/new"]
    routes = [(name, name + ".html") for name in names]
    actions = [BrowserAction(route=name, action="expect_visible", selector="#" + name[1:]).model_dump()
               for name in names]
    actions[3]["selector"] = actions[4]["selector"] = "#message"
    pending = {"request": {"controller_prototype_repair": {"focus": [{"route": "/failed"}]}},
               "browser_baseline": prototype_schedule.route_digests(actions[:-1])}
    actions[2]["selector"] = "#new"
    original = list(routes)
    with prototype_schedule.for_candidate(pending, [{"path": "design/prototypes/edited.html"}]):
        assert [route for route, _ in prototype_schedule.ordered(routes, actions)] == [
            "/failed", "/new", "/changed", "/edited", "/shared", "/quiet"]
        monkeypatch.setattr(prototype_schedule, "_capacity", lambda: 2)
        assert list(prototype_schedule.batches(PROTOTYPE_VIEWPORTS)) == [PROTOTYPE_VIEWPORTS]
        monkeypatch.setattr(prototype_schedule, "_capacity", lambda: 1)
        assert len(list(prototype_schedule.batches(PROTOTYPE_VIEWPORTS))) == 2
    assert prototype_schedule.ordered(routes, actions) == routes == original
    assert len(list(prototype_schedule.batches(PROTOTYPE_VIEWPORTS))) == 2


def test_capacity_rechecks_host_headroom(monkeypatch):
    monkeypatch.setattr(prototype_schedule.os, "sched_getaffinity", lambda pid: {0, 1})
    values = {"meminfo": "MemAvailable: 2048000 kB", "memory.max": str(2**31), "memory.current": "0",
              "cpu.max": "max 100000"}
    monkeypatch.setattr(Path, "read_text", lambda path: values[path.name])
    monkeypatch.setattr(Path, "exists", lambda path: path.name in values)
    assert prototype_schedule._capacity() == 2
    values["memory.current"] = str(2**31 - 1)
    assert prototype_schedule._capacity() == 1
    values["memory.current"] = "0"
    values["cpu.max"] = "100000 100000"
    assert prototype_schedule._capacity() == 1
    values["meminfo"] = ""
    assert prototype_schedule._capacity() == 1


async def test_real_parallel_views_keep_evidence_and_isolate_state(tmp_path, monkeypatch, browser_cache):
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "index.html").write_text("""<!doctype html><meta name=viewport content="width=device-width">
    <body style="min-height:1600px"><p>start</p>
    <button onclick="document.querySelector('p').textContent=localStorage.getItem('seen')||'fresh';
    localStorage.setItem('seen','used')">Go</button>
    <a download="test.txt" href="data:text/plain,hello">Download</a></body>""")
    paths = ["/index.html", "/index.html?changed"]
    actions = [BrowserAction(route=url, action=verb, selector=selector, value=value) for url in paths
               for verb, selector, value in [("click", "button", ""), ("click", "a", ""),
                                              ("expect_text", "p", "fresh")]]
    original = design._observe_viewport
    entered = []
    active = set()
    peak = 0

    async def track(*args):
        nonlocal peak
        row = args[-2]
        entered.append(row["route"])
        active.add(row["viewport"])
        peak = max(peak, len(active))
        try:
            return await original(*args)
        finally:
            active.remove(row["viewport"])

    monkeypatch.setattr(design, "_observe_viewport", track)
    monkeypatch.setattr(prototype_schedule, "_capacity", lambda: 2)
    encoded = [a.model_dump() for a in actions]
    pending = {"request": {}, "browser_baseline": prototype_schedule.route_digests(encoded[:3])}
    with prototype_schedule.for_candidate(pending, []):
        rows = await design.inspect_prototype(pages, tmp_path / "images", actions)
    assert peak == 2 and not active and entered == [paths[1], paths[1], paths[0], paths[0]]
    assert exact_actions(encoded, rows, expected_routes=paths)
    assert [(r["route"], r["viewport"]) for r in rows] == [(r, w) for r in paths for w, _ in PROTOTYPE_VIEWPORTS]
    assert len({row["screenshot"] for row in rows}) == 4
    for row in rows:
        assert row["tiles"] and Path(row["screenshot"]).is_file()
        assert row["download_capture"]["status"] == "observed"
        assert row["download_capture"]["events"][0]["bytes"] == 5


async def test_incomplete_parallel_observation_wins_and_stops_further_routes(tmp_path, monkeypatch, browser_cache):
    (tmp_path / "index.html").write_text("<p>Fixture</p>")
    active = set()

    async def fail(*args):
        row = args[-2]
        active.add(row["viewport"])
        if row["viewport"] == 1440:
            await asyncio.sleep(.03)
            kind = "browser_cleanup"
        else:
            kind = "prototype_ui_mismatch"
        row["errors"].append(kind)
        active.remove(row["viewport"])
        return kind

    monkeypatch.setattr(design, "_observe_viewport", fail)
    monkeypatch.setattr(prototype_schedule, "_capacity", lambda: 2)
    actions = [BrowserAction(route=url, action="expect_visible", selector="p")
               for url in ["/index.html", "/index.html?new"]]
    pending = {"request": {}, "browser_baseline": prototype_schedule.route_digests([actions[0].model_dump()])}
    with prototype_schedule.for_candidate(pending, []), pytest.raises(PrototypeBrowserError) as failure:
        await design.inspect_prototype(tmp_path, tmp_path / "images", actions)
    assert not active and failure.value.failure_kind == "browser_cleanup"
    assert [r["route"] for r in failure.value.results] == ["/index.html?new"] * 2
    assert [r["errors"][0] for r in failure.value.results] == ["browser_cleanup", "prototype_ui_mismatch"]


async def test_cancellation_closes_both_contexts_before_returning(tmp_path, monkeypatch, browser_cache):
    (tmp_path / "index.html").write_text("<p>Fixture</p>")
    entered = asyncio.Event()
    contexts = []
    original = design.preview_context

    async def opened(*args, **kwargs):
        context = await original(*args, **kwargs)
        contexts.append(context)
        return context

    waiting = set()

    async def hold(page, *args, **kwargs):
        waiting.add(page)
        if len(waiting) == 2:
            entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(design, "exercise", hold)
    monkeypatch.setattr(design, "preview_context", opened)
    monkeypatch.setattr(prototype_schedule, "_capacity", lambda: 2)
    with prototype_schedule.for_candidate({"request": {}}, []):
        task = asyncio.create_task(design.inspect_prototype(tmp_path, tmp_path / "images"))
        try:
            await asyncio.wait_for(entered.wait(), 15)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert len(contexts) == 2 and all(page.is_closed() for page in waiting)
    assert len(list(prototype_schedule.batches(PROTOTYPE_VIEWPORTS))) == 2
