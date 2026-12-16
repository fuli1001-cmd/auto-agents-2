"""Observe transient text in order and keep the final assertions through capture."""
import asyncio
from pathlib import Path

import pytest
from test_browser import browser_cache as browser_cache
from test_candidate_prototype import run, setup
from test_mouse_down_capture import run_entry

from auto_agents_2 import design
from auto_agents_2 import engine as engine_module
from auto_agents_2.engine import Replan
from auto_agents_2.errors import PrototypeBrowserError
from auto_agents_2.faults import HumanIntervention, StateConflict
from auto_agents_2.interaction import choice_spec, question_for_display
from auto_agents_2.models import BrowserAction
from auto_agents_2.prototype_recovery import browser_failure
from auto_agents_2.replanning import browser_criteria
from auto_agents_2.util import digest

PAGE = """<!doctype html><meta charset="utf-8">
<style>body{height:2000px}</style>
<textarea></textarea><section><button>预估</button><p hidden></p></section>
<script>
const button = document.querySelector('button'), result = document.querySelector('p');
button.onclick = () => {button.disabled = true; button.innerText = '预估中…'};
document.querySelector('textarea').oninput = () => {
  if (!button.disabled) return;
  setTimeout(() => {
    result.hidden = false; result.innerText = '8–14 秒';
    button.disabled = false; button.innerText = '确认';
  }, 600);
};
</script>"""


def steps():
    return [BrowserAction(route="/index.html", action=action, selector=selector, value=value)
            for action, selector, value in [
                ("fill", "textarea", "The last shot"),
                ("click", "button", ""),
                ("expect_text", "button:disabled", "预估中…"),
                ("fill", "textarea", "The last\nshot"),
                ("expect_text", "section:has(p[hidden]) button:disabled", "预估中…"),
                ("expect_text", "p", "8–14 秒"),
                ("expect_text", "section > button:enabled", "确认"),
            ]]


@pytest.mark.parametrize("entry", ["prototype", "application"])
async def test_pending_then_complete_with_selector_change_and_tiles(browser_cache, tmp_path, entry):
    work = tmp_path / "pages"
    work.mkdir()
    (work / "index.html").write_text(PAGE)
    actions = steps()
    rows = await run_entry(entry, work, tmp_path / "images", actions, tmp_path)
    assert [r["viewport"] for r in rows] == [1440, 390]
    for row in rows:
        assert row["actions"] == [a.model_dump() for a in actions]
        assert row["intermediate_assertions"] == [{"index": 4, "superseded_by": 6}]
        assert not row["errors"] and row["tiles"] and Path(row["screenshot"]).is_file()
    assert all(browser_criteria(actions, rows).values())


async def test_unobserved_intermediate_text_cannot_be_superseded(browser_cache, tmp_path):
    (tmp_path / "index.html").write_text(PAGE.replace("预估中…", "未提交"))
    actions = steps()
    del actions[2]
    with pytest.raises(PrototypeBrowserError) as stopped:
        await design.inspect_prototype(tmp_path, tmp_path / "images", actions)
    row, = stopped.value.results
    assert row["actions"] == [a.model_dump() for a in actions[:3]]
    assert row["failed_action"] == actions[3].model_dump()
    assert "intermediate_assertions" not in row and "failed_recheck" not in row


@pytest.mark.parametrize("change", ["navigation", "replacement", "whitespace"])
async def test_only_same_document_same_element_and_different_text_can_supersede(
        browser_cache, tmp_path, monkeypatch, change):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            html = '<button>Ready</button><p>Done</p>'

            async def local(route):
                await route.fulfill(body=html, content_type="text/html")

            await page.route("http://navigation.test/**", local)
            await page.goto("http://navigation.test/first")
            record = design._record_transition

            async def next_state(row, prior, index, *args):
                await record(row, prior, index, *args)
                if index == 0 and change == "navigation":
                    await page.goto("http://navigation.test/second")
                if index == 0 and change == "replacement":
                    await page.locator("button").evaluate("b => b.outerHTML='<button>Done</button>'")

            monkeypatch.setattr(design, "_record_transition", next_state)
            actions = [BrowserAction(action="expect_text", selector="button", value="Ready"),
                       BrowserAction(action="expect_text", selector="p" if change == "navigation" else "button",
                                     value=" Ready\u200b " if change == "whitespace" else "Done")]
            row = {"route": "/", "actions": [], "errors": []}
            await design.exercise(page, actions, "/", row["actions"], row=row)
            assert "intermediate_assertions" not in row
            if change != "replacement":
                await design.capture_page(page, tmp_path / "verified.png", row, actions)
        finally:
            await browser.close()


@pytest.mark.parametrize(("entry", "selector", "index"), [
    ("prototype", "p", 5), ("application", "button", 6),
])
async def test_real_capture_change_still_fails_on_the_exact_final_action(
        browser_cache, tmp_path, monkeypatch, entry, selector, index):
    from playwright.async_api import Page

    work = tmp_path / "pages"
    work.mkdir()
    (work / "index.html").write_text(PAGE)
    actions = steps()
    screenshot = Page.screenshot

    async def mutate(self, **kwargs):
        image = await screenshot(self, **kwargs)
        await self.locator(selector).evaluate("el => el.textContent = 'changed'")
        return image

    monkeypatch.setattr(Page, "screenshot", mutate)
    with pytest.raises(PrototypeBrowserError) as stopped:
        await run_entry(entry, work, tmp_path / "images", actions, tmp_path)
    assert stopped.value.failure_kind == "prototype_terminal_mismatch"
    row, = stopped.value.results
    assert row["failed_recheck"] == {"index": index, "action": actions[index].model_dump(), "mismatch": True}
    assert row["actions"] == [a.model_dump() for a in actions] and "failed_action" not in row
    assert Path(row["screenshot"]).is_file()
    criteria = browser_criteria(actions, [row], failure_kind=stopped.value.failure_kind)
    assert criteria["assertion/1440/" + digest(row["actions"][:index+1])] is False


async def test_terminal_failure_returns_to_author_and_keeps_the_completed_sequence(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, _, seen = case
    render = engine_module.inspect_prototype

    async def changed(directory, output, actions):
        row = (await render(directory, output, actions))[0]
        row["screenshot"] = str(engine.artifacts.root / row["image_artifact"]["hash"][:2] / row["image_artifact"]["hash"])
        row.update(errors=["Final label changed"], failed_recheck={
            "action": actions[0].model_dump(), "index": 0, "mismatch": True})
        raise PrototypeBrowserError("State lost", [row], failure_kind="prototype_terminal_mismatch")

    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", changed)
    with pytest.raises(Replan) as failure:
        await run(case)
    pending = engine.store.get(rid, "prototype/pending")
    report = engine.artifacts.json(pending["report"])
    assert failure.value.prototype_failure == browser_failure(pending, report)
    assert failure.value.stage == "prototype" and not seen["human"]
    assert not engine.store.get(rid, "environment/prerequisite-wait")
    report["results"][0]["failed_recheck"]["index"] = 1
    with pytest.raises(StateConflict):
        browser_failure(pending, report)


async def test_v13_capture_wait_preserves_pause_and_rechecks_same_candidate(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    approve = engine.question_handler

    async def stop(*args):
        raise PrototypeBrowserError("Previous observation", [], failure_kind="browser_capture")

    with monkeypatch.context() as old:
        old.setattr(engine, "browser_check_version", lambda: 13)
        old.setattr("auto_agents_2.engine.inspect_prototype", stop)
        with pytest.raises(HumanIntervention) as blocked:
            await run(case)
        identity = engine.store.get(rid, "environment/prerequisite-wait")["identity"]
        menu = choice_spec(["已处理，重新核对", "暂停，稍后续跑"], ["retry", "pause"], yes_no=True)
        menu["pause_on"] = "n"
        prompt = blocked.value.requirement.prompt()
        shown, _ = question_for_display(prompt, menu)
        assert "截图" in shown and "同一份原型" in shown
        question = engine.store.request(rid, f"prerequisite/{identity}/0", prompt, identity, menu)
        engine.store.answer(question["id"], "n", identity)
        engine.question_handler = lambda q: pytest.fail("A local browser failure cannot ask for a retry")
        with pytest.raises(asyncio.CancelledError):
            await engine._resume_environment_waits(rid)
    before = engine.store.get(rid, "prototype/pending")
    wait = engine.store.get(rid, "environment/prerequisite-wait")
    report = wait["requirement"]["evidence"]["report"]
    assert engine.artifacts.json(report)["version"] == 13

    await engine._resume_environment_waits(rid)
    assert engine.store.question(question["id"])["answer"] == "n" and not engine.store.pending(rid)
    engine.question_handler = approve
    await run(case)
    after = engine.store.get(rid, "prototype/pending")
    assert after["candidate"] == before["candidate"] and after["browser_version"] == engine.browser_check_version()
    assert engine.store.get(rid, "recovery/prototype-browser-observation/" + report["hash"]) == report
    assert [s for s, *_ in author.calls] == ["prototype", "review"]
    assert len(seen["browser"]) == len(seen["human"]) == 1
