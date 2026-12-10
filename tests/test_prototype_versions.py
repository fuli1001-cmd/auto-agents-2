import asyncio
import re
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

import pytest

from test_candidate_prototype import run, setup
from auto_agents_2.prototype_versions import CATALOG, next_version


def test_names_do_not_limit_designs_or_overwrite_forks():
    versions = {}
    for _ in range(27):
        versions[next_version(versions)] = {}
    assert list(versions)[-1] == "AA1"
    versions["A2"] = {}
    assert next_version(versions, "A1") == "A3"


async def test_fork_redesign_switch_resume_and_accept(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, _, author, seen = case
    original = author.invoke
    initial_source = {}
    async def edit(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        page = source / "design/prototypes/index.html"
        if stage == "prototype":
            version = context.get("prototype_version", {}).get("name", "A1")
            initial_source[version] = page.read_text() if page.exists() else None
        result = await original(stage, context, schema, source, run_id, operation, fresh, access=access)
        if stage == "prototype":
            page.write_text(f'<h1 data-version="{version}">Fixture</h1>')
        return result
    monkeypatch.setattr(author, "invoke", edit)
    steps = iter([
        ("A1", "modify"), ("feedback", "Enlarge artwork"),
        ("A2", "directed"), ("feedback", "Compact list"),
        ("B1", "redesign"), ("C1", "switch"), ("switch", "A1"),
        ("A1", "modify"), ("feedback", "Try a wide card"),
        ("A3", "switch"), ("switch", "B1"), ("B1", "interrupt"),
    ])
    menus = []
    async def answer(q):
        target, reply = next(steps)
        if target == "feedback":
            assert q["key"].endswith("/feedback")
            return reply
        if target == "switch":
            assert q["key"].endswith("/switch")
        else:
            assert q["key"] == "prototype-approval" and f"操作目标 {target}\n" in q["prompt"]
            menus.append(q["id"])
        if reply == "interrupt":
            raise asyncio.CancelledError
        return next(o["key"] for o in q["interaction"]["options"] if o["value"] == reply)
    engine.question_handler = answer
    with pytest.raises(asyncio.CancelledError):
        await run(case)
    catalog = engine.store.get(rid, CATALOG)
    versions = catalog["versions"]
    assert set(versions) == {"A1", "A2", "A3", "B1", "C1"}
    def pending(label):
        return engine.artifacts.json(versions[label]["snapshot"])["pending"]
    assert pending("A2")["parent"] == pending("A3")["parent"] == pending("A1")["candidate"]
    assert pending("B1")["parent"] is None and pending("C1")["parent"] is None
    assert pending("B1")["variant"]["feedback"] == "Compact list"
    assert pending("C1")["variant"]["feedback"] == ""
    assert initial_source["A2"] == initial_source["A3"] == '<h1 data-version="A1">Fixture</h1>'
    assert initial_source["B1"] is initial_source["C1"] is None
    assert len({*menus}) == len(menus)
    assert not engine.store.get(rid, "prototype_approval")
    assert not (work / "design/prototypes/index.html").exists()
    async def approve(q):
        assert q["id"] == menus[-1]
        return "1"
    engine.question_handler = approve
    await run(case)
    assert engine.store.get(rid, CATALOG)["selected"] == "B1"
    assert engine.store.get(rid, "prototype/pending")["candidate"] == pending("B1")["candidate"]
    assert 'data-version="B1"' in (work / "design/prototypes/index.html").read_text()
    assert len(seen["browser"]) == 5
    assert all("snapshot" not in row for row in engine.store.get(rid, CATALOG)["versions"].values())
    engine.resources.collect()
    assert Path(pending("B1")["candidate"]["source"]).is_dir()
    assert not Path(pending("C1")["candidate"]["source"]).exists()


async def test_existing_wait_reuses_evidence_and_retires_old_question(tmp_path, monkeypatch):
    from auto_agents_2.approvals import prototype_identity
    from auto_agents_2.errors import AA2Error
    from auto_agents_2.interaction import choice_spec

    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    await run(case, defer_human=True)
    pending = engine.store.get(rid, "prototype/pending")
    binding = prototype_identity(Path(pending["candidate"]["source"]), pending["document"]["browser_actions"])
    old = engine.store.request(rid, "prototype-approval", "审核原型", binding["identity"],
                               choice_spec(["通过", "修改"], ["approve", "reject"]))
    calls = len(author.calls)
    async def answer(question):
        assert question["id"] != old["id"]
        assert engine.store.question(old["id"])["superseded"]
        with pytest.raises(AA2Error):
            engine.store.answer(old["id"], "1", binding["identity"])
        url = re.search(r"http://127\.0\.0\.1:\d+/", question["prompt"])[0]
        direct = build_opener(ProxyHandler({}))
        with direct.open(url, timeout=3) as response:
            page = response.read().decode()
        assert "A1" in page and "390px 预览" in page and "1440px 预览" in page
        with direct.open(url.rstrip("/") + re.search(r'href="(/open/[^"]+/index.html)"', page)[1], timeout=3) as response:
            assert b"Fixture" in response.read()
        return "1"
    engine.question_handler = answer
    await run(case)
    assert len(author.calls) == calls and len(seen["browser"]) == 1


async def test_changed_checker_reobserves_frozen_candidate(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    await run(case, defer_human=True)
    before = engine.store.get(rid, "prototype/pending")
    version = engine.browser_check_version()
    monkeypatch.setattr(engine, "browser_check_version", lambda: str(version) + "-new")
    await run(case)
    after = engine.store.get(rid, "prototype/pending")
    assert before["candidate"] == after["candidate"] and before["report"] != after["report"]
    assert [stage for stage, _, _ in author.calls] == ["prototype", "review", "review"]
    assert len(seen["browser"]) == 2


async def test_interrupt_after_handoff_preserves_all_versions_until_publication(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, _, seen = case
    answers = iter(["3", "1"])
    async def choose(q):
        return next(answers)
    engine.question_handler = choose
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise asyncio.CancelledError()
        patch.setattr(engine.store, "publish_candidate_stage", interrupted)
        with pytest.raises(asyncio.CancelledError):
            await run(case)
    catalog = engine.store.get(rid, CATALOG)
    assert catalog["active"] == "B1" and not catalog.get("selected")
    snapshots = {name: engine.artifacts.json(row["snapshot"])["pending"] for name, row in catalog["versions"].items()}
    engine.resources.collect()
    assert all(Path(s["candidate"]["source"]).is_dir() for s in snapshots.values())
    await run(case)
    assert len(seen["browser"]) == 2 and engine.store.get(rid, CATALOG)["selected"] == "B1"
    engine.resources.collect()
    assert not Path(snapshots["A1"]["candidate"]["source"]).exists()
    assert Path(snapshots["B1"]["candidate"]["source"]).is_dir()


async def test_direction_review_and_global_requirement_use_separate_answers(tmp_path, monkeypatch):
    from auto_agents_2.engine import Replan
    from auto_agents_2.prototype_contract import source_context
    from auto_agents_2.visual_design import UIDesign
    from auto_agents_2.visual_study import Nomination, SELECT
    from visual_design_fixtures import visual_brief
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, spec, author, _ = case
    spec.visual_brief = visual_brief()
    engine.store.checkpoint(rid, "clarify", spec.model_dump())
    engine.store.checkpoint(rid, "capture", {"artifact": engine.artifacts.put("Fixture UI", "requirements")})
    UIDesign(engine.store, engine.artifacts).bind_brief(rid, spec.model_dump(),
        source_context(engine.store, engine.artifacts, rid)["prototype_requirement_source"])
    original = author.invoke
    called = []
    async def request(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        called.append(access.purpose)
        if access.purpose == "prototype_review" and context.get("prototype_version", {}).get("feedback"):
            criteria = context["prototype_review_basis"]["criteria"]
            assert any(r["origin"] == "version_feedback" and r["statement"] == "Wider preview" for r in criteria)
        result = await original(stage, context, schema, source, run_id, operation, fresh, access=access)
        if access.purpose == SELECT:
            assert isinstance(result, Nomination)
            return result.model_copy(update={"explore": True})
        return result
    monkeypatch.setattr(author, "invoke", request)
    decisions = iter(["modify", "Wider preview", "requirements", "All versions require captions"])
    async def answer(q):
        value = next(decisions)
        if q["key"] == "prototype-approval":
            return next(o["key"] for o in q["interaction"]["options"] if o["value"] == value)
        return value
    engine.question_handler = answer
    with pytest.raises(Replan) as change:
        await run(case)
    assert change.value.stage == "clarify"
    # A controller restart after the feedback was saved consumes that same answer.
    with pytest.raises(Replan) as resumed:
        await run(case)
    assert (resumed.value.stage, resumed.value.reason) == ("clarify", "All versions require captions")
    assert [q["answer"] for q in engine.store.submitted_answers(rid)] == ["All versions require captions"]
    assert set(engine.store.get(rid, CATALOG)["versions"]) == {"A1", "A2"}
    assert "visual_compositions" not in called and "visual_comparison" not in called


@pytest.mark.parametrize("new_base", [False, True])
async def test_switch_rechecks_changed_requirements(tmp_path, monkeypatch, new_base):
    from auto_agents_2.engine import Replan
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, spec, author, seen = case
    choices = iter(["redesign", "requirements", "Require concise titles"])
    async def answer(q):
        value = next(choices)
        if q["interaction"].get("kind") == "choice":
            return next(o["key"] for o in q["interaction"]["options"] if o["value"] == value)
        return value
    engine.question_handler = answer
    with pytest.raises(Replan) as change:
        await run(case)
    catalog = engine.store.get(rid, CATALOG)
    first = engine.artifacts.json(catalog["versions"]["A1"]["snapshot"])["pending"]
    research = engine.store.get(rid, "provider_research")
    engine._controller_replan(rid, change.value)
    await engine._resume_replan(rid)
    updated = spec.model_copy(update={"document": "Show the fixture with concise titles"})
    if new_base:
        (work / "accepted-requirement.txt").write_text("Require concise titles")
    # Simulate acceptance of the updated specification by the upstream stage.
    engine.store.checkpoints(rid, {"clarify": updated.model_dump(), "provider_research": research})
    choices = iter(["switch", "A1", "modify", "approve"] if new_base else ["switch", "A1", "approve"])
    await run((engine, rid, work, updated, author, seen))
    chosen = engine.store.get(rid, "prototype/pending")
    assert chosen["review"]["approved"] and chosen["review"] != first["review"]
    if new_base:
        assert chosen["parent"] == first["candidate"] and chosen["base"] != first["base"]
        assert engine.store.get(rid, CATALOG)["selected"] == "A2"
        assert (work / "accepted-requirement.txt").read_text() == "Require concise titles"
        assert not (engine.project / ".git/AUTO_MERGE").exists()
    else:
        assert chosen["candidate"] == first["candidate"] and chosen["report"] == first["report"]
        assert engine.store.get(rid, CATALOG)["selected"] == "A1"
