"""Bounded sample exploration, real observations and pause recovery."""
import asyncio
import json
from pathlib import Path

import pytest
from test_browser import browser_cache as browser_cache
from test_candidate_prototype import setup
from test_design_direction import ROWS, URLS, decision, nomination
from test_interaction_design import CHOICE, OVERLAY, PAGE, SCENARIO
from test_ordinary_dispatch import fixture_runtime
from test_ordinary_provider_ticket import product, source  # noqa: F401
from visual_design_fixtures import acquired_source, visual_brief

from auto_agents_2 import study_samples
from auto_agents_2.design import inspect_prototype
from auto_agents_2.design_direction import CHOOSE, PAIR, InteractionPages, PairedPages
from auto_agents_2.design_references import DesignAcquisition
from auto_agents_2.errors import PrototypeBrowserError
from auto_agents_2.faults import StateConflict
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.prototype_review import review_basis
from auto_agents_2.prototype_versions import PrototypeGallery
from auto_agents_2.util import digest
from auto_agents_2.visual_study import COMPARE, SELECT, ScopedComparison, _author, compositions, prepare_study


def trial_pages():
    edit = {"action": "fill", "target": "field", "value": "hello"}
    cancel = [{"action": "click", "target": "cancel", "value": ""},
              {"action": "expect_visible", "target": "trigger:focus", "value": ""}]
    return InteractionPages(fixture="List", difference="Inline vs overlay", cases=[
        {"state": "Empty dismissal", "steps": cancel},
        {"state": "Edited", "steps": [edit, {"action": "expect_visible", "target": "field:focus", "value": ""}]},
        {"state": "Edited dismissal", "steps": [edit, *cancel]}])


async def test_three_fresh_cases_per_page_on_both_viewports(tmp_path, browser_cache):
    root = tmp_path / "pages"
    root.mkdir()
    for name, page in (("a.html", PAGE), ("b.html", OVERLAY)):
        (root / name).write_text(page.replace('id="story"', 'data-study-field id="story"')
                                 .replace('id="close"', 'data-study-cancel id="close"'))
    cases = trial_pages().cases
    assert not study_samples.case_error(cases)
    actions = study_samples.trial_actions(["a.html", "b.html"], cases)
    views = await inspect_prototype(root, tmp_path / "images", actions)
    assert len(views) == 16 and len({row["screenshot"] for row in views}) == 16
    for row in views:
        assert Path(row["screenshot"]).read_bytes().startswith(b"\x89PNG")
        row["image_artifact"] = {"kind": "screenshot"}
        focus = row["interaction_trace"][-1]["focus"]["id"]
        if row["route"].endswith(("case=1", "case=3")):
            assert focus == "open" and row["interaction_trace"][-1]["bounds"] == row["interaction_trace"][0]["bounds"]
        else:
            assert focus == "story"
    assert study_samples.complete(views, actions)
    for changed in (views[:-1], views + [views[0]], [*views[:-1], views[0]]):
        assert not study_samples.complete(changed, actions)
    for key, value in (("actions", views[0]["actions"]), ("interaction_trace", []), ("image_artifact", None)):
        assert not study_samples.complete([*views[:-1], {**views[-1], key: value}], actions)
    row = next(v for v in views if v["route"].endswith("case=3"))
    row["interaction_trace"].pop(1)
    assert not study_samples.complete(views, actions)
    cases[-1].steps.pop()
    assert study_samples.case_error(cases)


@pytest.mark.parametrize("mode", ["interaction", "visual", "unsupported", "broken", "unknown"])
async def test_local_sample_budget_keeps_selection_and_objections(tmp_path, monkeypatch, mode):
    engine, rid, work, spec, author, _ = setup(tmp_path, monkeypatch)
    spec.visual_brief = visual_brief()
    engine.store.checkpoints(rid, {"clarify": spec.model_dump(), "capture": {
        "artifact": engine.artifacts.put("Open the editor", "requirements")}})
    calls = []

    async def fetch(self, url):
        return url, "text/plain", b""

    async def pinned(self, row):
        return acquired_source(engine.artifacts, url=row["url"])

    async def render(directory, output, actions):
        paths = [file.relative_to(directory).as_posix() for file in sorted(directory.rglob("*.html"))]
        if actions and mode in {"broken", "unknown"}:
            failure = "prototype_ambiguous_action" if mode == "broken" else "browser_observation_unconfirmed"
            raise PrototypeBrowserError("Failed sample", [{"page": paths[0], "route": actions[0].route,
                "failed_action": actions[0].model_dump(), "viewport": 390, "errors": ["Failed"]}], failure_kind=failure)
        sample = {"scroll": [0, 0], "matches": 1, "focus": None, "bounds": [0, 0, 40, 40]}
        return [{"page": p, "route": "/" + p, "viewport": width, "status": 200, "errors": [],
                 "actions": [a.model_dump() for a in actions if a.route == "/" + p],
                 "interaction_trace": [dict(sample, after=i) for i in (0, 2)] if actions else [],
                 "image_artifact": engine.artifacts.put(p + str(width), "screenshot")}
                for p in paths for width in (1440, 390)]

    async def invoke(stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
        purpose = access.purpose
        trial = "interaction_options" in context
        calls.append((purpose, trial))
        if purpose != COMPARE:
            writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            engine.store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                                    "attempt": writer, "supervisor": "fixture", "lease": access.lease})
        if purpose == SELECT:
            return nomination(key_page="Compare form opening modes", interaction_tasks=[SCENARIO])
        if purpose == CHOOSE:
            proposal = decision(pair=True)
            proposal.interaction_decisions = [CHOICE.model_copy(update={"gap": "Task reasoning", "evidence": []})]
            return proposal
        if purpose == PAIR:
            assert "feedback" not in context
            if calls.count((PAIR, trial)) == 2 and mode != "broken":
                assert context["feedback_from_comparison"] == "Match list content"
            if trial:
                assert "key_page" not in context and schema is InteractionPages
                assert context["page_direction"]["references"][0]["url"] == URLS[2 if mode == "visual" else 1]
            else:
                assert study_samples.STATIC in context["instruction"] and schema is PairedPages
            for path in context["workspace_authoring"]["allowed_paths"]:
                target = workspace / path
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_text("<h1>List</h1>")
            return schema(fixture="List", difference="Comparison")
        assert purpose == COMPARE
        assert schema is ScopedComparison and context["sample_kind"] == ("interaction" if trial else "visual")
        assert context["instruction"] == (study_samples.TRIAL_REVIEW if trial else study_samples.VISUAL_REVIEW)
        revise = (trial and mode == "interaction") or (not trial and mode == "visual")
        return schema(winner="revise" if revise or (trial and mode == "unsupported") else "b",
                      observations="Observed <form>", tradeoff="Real keyboard unavailable",
                      correction={"issue": "unequal_fixture", "change": "Match list content"} if revise else None)

    monkeypatch.setattr(author, "invoke", invoke)
    monkeypatch.setattr(DesignAcquisition, "pinned", pinned)
    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr("auto_agents_2.visual_study.inspect_prototype", render)
    args = (engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(),
            {"design_candidates": ROWS, "feedback": {"reason": "Old reviewer suggested physical keyboard"}},
            engine.config.load())
    if mode == "unknown":
        with pytest.raises(PrototypeBrowserError):
            await prepare_study(*args)
        assert calls.count((PAIR, True)) == 1 and (COMPARE, True) not in calls
        return
    if mode == "interaction":
        async def stop_at_trial(*args, **kwargs):
            if kwargs.get("trial"):
                raise asyncio.CancelledError
            return await compositions(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr("auto_agents_2.visual_study.compositions", stop_at_trial)
            with pytest.raises(asyncio.CancelledError):
                await prepare_study(*args)
        assert calls[-1] == (COMPARE, False)
    result = await prepare_study(*args)
    assert calls.count((SELECT, False)) == calls.count((CHOOSE, False)) == 1
    assert calls.count((PAIR, False)) == (2 if mode == "visual" else 1)
    assert calls.count((PAIR, True)) == (1 if mode in {"visual", "unsupported"} else 2)
    assert result["interactions"]["i1"]["selected"] == (1 if mode == "visual" else 0)
    assert result["primary"] == URLS[2 if mode == "visual" else 1]
    pending = result if mode == "visual" else result["interaction_trial"]
    assert len(pending["unresolved"]) == (1 if mode == "unsupported" else 2)
    assert "winning_source" not in pending
    if mode == "broken":
        assert (COMPARE, True) not in calls and "composition_choice" not in pending
    else:
        assert pending["composition_choice"]["winner"] == "revise"
        assert "&lt;form&gt;" in PrototypeGallery.study_concerns(pending)
    criteria = review_basis({"status": "unavailable"}, {}, {"identity": "fixture"}, [],
                            {"study_hash": "frozen", "study": result})["criteria"]
    assert any("inconclusive" in row["statement"] for row in criteria)
    before = list(calls)
    assert await prepare_study(*args) == result and before == calls
    assert not engine.store.get(rid, "prototype_approval")


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("reselect", [False, True])
async def test_paused_sample_retires_only_confirmed_unchanged_writer(product, monkeypatch, reselect):  # noqa: F811
    engine, project, alias, kind, _ = product
    store, rid = engine.store, project.run
    store.update(rid, stage="prototype")
    answer = PairedPages(fixture="Same open form", difference="Density")
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(answer.model_dump()), case="visual-study")
    op = "ui_design/study/test/draw/0"
    paths = ["design/prototypes/aa2-study/test/" + file for file in ("a.html", "b.html")]
    args = engine, rid, project.base, op, PAIR, paths
    request = {"instruction": "Original static sample", "key_page": "Open form"}
    updated = {**request, "instruction": "Show the same open form on load"}
    launcher = engine.project.parent / "inert-bwrap"
    marker = launcher.with_name("started-sample")
    script = launcher.read_text()
    start = "result = json.loads(response)"
    assert script.count(start) == 1
    launcher.write_text(script.replace(start, f"import time\npathlib.Path({str(marker)!r}).touch()\ntime.sleep(120)"))
    with controller_lock(store.root):
        task = asyncio.create_task(_author(*args, request))
        try:
            async with asyncio.timeout(30):
                while not marker.exists():
                    if task.done():
                        await task
                        pytest.fail("writer exited before interruption")
                    await asyncio.sleep(.05)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        store.update(rid, status="PAUSED")
        launcher.write_text(script)
    old = store.get(rid, op + "/owner")
    writer = store.get(rid, "authoring/" + digest([op, 1]))
    receipt = "candidate-cleanup/" + writer["attempt"]
    original = store.get(rid, receipt)
    assert original["clean_interruption"]
    if reselect:
        from auto_agents_2.util import write_json

        cfg = engine.config.load()
        cfg.providers[alias].extra_args = ["--model=sample-recovery", "--effort=high"]
        write_json(engine.config.path, cfg.model_dump(mode="json"))
    with controller_lock(store.root):
        store.update(rid, status="RUNNING")
        with pytest.raises(StateConflict):
            await _author(*args, {**updated, "key_page": "Changed intent"})
        store.checkpoint(rid, receipt, {**original, "clean_interruption": False})
        with pytest.raises(StateConflict):
            await _author(*args, updated)
        store.checkpoint(rid, receipt, original)
        partial = Path(writer["candidate"]["source"]) / "edited.html"
        partial.write_text("Partial contents")
        with pytest.raises(StateConflict):
            await _author(*args, updated)
        assert store.get(rid, op + "/owner") == old and not store.get(rid, op + "/interrupted/1")
        partial.unlink()
        completed = await _author(*args, updated)
        assert (await _author(*args, updated)).candidate_ref == completed.candidate_ref
    archived = store.get(rid, op + "/interrupted/1")
    assert archived["owner"] == old and archived["author"] == writer
    assert not store.get(rid, archived["claim_key"])["pending"]
    assert store.get(rid, "workspace-candidate/" + writer["candidate"]["id"])["status"] == "INTERRUPTED"
    assert completed.metadata == answer and completed.candidate_ref.id != writer["candidate"]["id"]
    assert store.get(rid, op + "/owner")["spec"]["generation"] == 2


async def test_trial_schema_reaches_registered_ordinary_writer(product, monkeypatch):  # noqa: F811
    engine, project, alias, kind, _ = product
    answer = InteractionPages(fixture="Form", difference="Inline vs dialog", cases=[
        {"state": "Closed", "steps": [{"action": "click", "target": "cancel", "value": ""},
                                      {"action": "expect_visible", "target": "trigger:focus", "value": ""}]}])
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(answer.model_dump()), case="visual-study")
    with controller_lock(engine.store.root):
        outcome = await _author(engine, project.run, project.base, "ui_design/study/test/interaction/draw/0",
                                PAIR, ["design/prototypes/aa2-study/test/a.html"],
                                {"instruction": "Compare form interactions", "interaction_options": {}})
    assert outcome.metadata == answer


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_registered_comparison_receives_only_sample_scope(product, monkeypatch):  # noqa: F811
    engine, project, alias, kind, _ = product
    answer = PairedPages(fixture="Open", difference="Spacing")
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(answer.model_dump()), case="visual-study")
    launcher = engine.project.parent / "inert-bwrap"
    writer = """
properties = json.loads(pathlib.Path(provider[provider.index(schema_arg)+1]).read_text())["properties"]
if "winner" in properties:
    assert "correction" in properties and "static comparison" in payload
    response = json.dumps(dict(winner="b", observations="Clear spacing", tradeoff="Less space", correction=None))
    result = json.loads(response)
else:
    assert "on load" in payload and "unrelated-stage-history" not in payload
    base = pathlib.Path(argv[argv.index("--chdir")+1])
    for path in context["workspace_authoring"]["allowed_paths"]:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("<h1>Sample</h1>")
"""
    anchor = 'if "controller_answer_positions" in globals().get("context", {}):'
    assert launcher.read_text().count(anchor) == 1
    launcher.write_text(launcher.read_text().replace(anchor, writer + anchor))

    async def ensure(*args):
        pass

    async def render(directory, output, actions):
        return [{"page": path.relative_to(directory).as_posix(), "viewport": width, "errors": [], "status": 200,
                 "image_artifact": engine.artifacts.put(path.name + str(width), "screenshot")}
                for path in directory.rglob("*.html") for width in (1440, 390)]

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.visual_study.inspect_prototype", render)
    with controller_lock(engine.store.root):
        work = engine.workspaces.allocate(project.run, "integration", project.base)
        result = await compositions(engine, project.run, work, project.base, "ui_design/study/" + digest("fixture"),
            {"specification": {"summary": "Show the library"}, "feedback": {"reason": "unrelated-stage-history"}},
            nomination(), {"sources": [], "images": []}, {}, [{"primary": "a"}, {"primary": "b"}])
    assert result["composition_choice"]["winner"] == "b"
