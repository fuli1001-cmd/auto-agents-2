"""Optional design input is scoped to the study. It never approves a prototype."""
import asyncio
import json
import os
from urllib.request import ProxyHandler, build_opener

import pytest
from browser_fixtures import PNG
from test_browser import browser_cache as browser_cache
from test_candidate_prototype import setup
from test_design_direction import QUOTE, ROWS, URLS, decision, nomination
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from typer.testing import CliRunner
from visual_design_fixtures import acquired_source, visual_brief

from auto_agents_2 import cli, design_choices, design_dialogue, reference_plan
from auto_agents_2.candidate_prototype import CandidatePrototype
from auto_agents_2.config import ConfigStore
from auto_agents_2.design_direction import CHOOSE, PAIR, Decision, PairedPages
from auto_agents_2.design_references import DesignAcquisition
from auto_agents_2.errors import InvalidStructuredResponse
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DesignSelection, SourceEvidence
from auto_agents_2.prototype_contract import source_context
from auto_agents_2.prototype_review import ReferenceCheck
from auto_agents_2.visual_design import UIDesign
from auto_agents_2.visual_study import (
    COMPARE,
    DRAW,
    SELECT,
    Comparison,
    Compositions,
    ReferenceNomination,
    ScopedNomination,
    prepare_study,
)


def recommend(urls=URLS[:3], **extra):
    return ReferenceNomination(**{**nomination(explore=False, catalog_urls=urls).model_dump(),
        "visual_scope": "Density remains open", "reference_notes": [
            {"page": "编辑区", "features": "Compact <script>bad()</script>", "fit": "Browse", "limits": "Adapt"}
            for _ in urls], **extra})


def adapt(keys, questions=(), **extra):
    return reference_plan.ReferencePlan(**{
        "plan": decision().directions[0].model_dump(exclude={"primary", "supporting"}),
        "adaptations": [{"source": k, "quote": QUOTE, "adaptation": "Simplify controls"} for k in keys],
        "direct_interactions": [], "questions": list(questions), **extra})


@pytest.mark.parametrize("purpose", [SELECT, CHOOSE])
async def test_reference_operations_use_registered_schema(product, monkeypatch, purpose):
    from test_ordinary_dispatch import fixture_runtime

    from auto_agents_2.ordinary_managed_launch import controller_lock
    from auto_agents_2.visual_study import _author

    engine, project, alias, kind, _ = product
    result = recommend() if purpose == SELECT else adapt(["r1"])
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(result.model_dump()), case="visual-study")
    with controller_lock(engine.store.root):
        outcome = await _author(engine, project.run, project.base, "ui_design/study/fixture/" + purpose,
            purpose, ["design/prototypes/aa2-study/fixture.html"], {"instruction": "One plan", "design_mode": "reference"})
    assert outcome.metadata == result


def fixture(tmp_path, monkeypatch, mode, answers, propose):
    engine, rid, work, spec, author, seen = setup(tmp_path, monkeypatch)
    spec.visual_brief = visual_brief()
    engine.store.checkpoints(rid, {"clarify": spec.model_dump(), "ui_design/mode": mode,
        "capture": {"artifact": engine.artifacts.put("Build an editor", "requirements")}})
    UIDesign(engine.store, engine.artifacts).bind_brief(rid, spec.model_dump(),
        source_context(engine.store, engine.artifacts, rid)["prototype_requirement_source"])
    original = author.invoke
    calls, pages = [], []

    async def fetch(self, url):
        return url, "text/plain", b""

    async def pinned(self, row):
        return acquired_source(engine.artifacts, url=row["url"])

    async def render(source, output, actions):
        return [{"page": next(source.rglob(name)).relative_to(source).as_posix(), "viewport": width,
                 "status": 200, "errors": [],
                 "image_artifact": engine.artifacts.put(name + str(width), "screenshot")}
                for name in ("a.html", "b.html") for width in (1440, 390)]

    async def invoke(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        purpose = access.purpose
        calls.append(purpose)
        if purpose in {SELECT, CHOOSE, PAIR, DRAW}:
            writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            engine.store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                                    "attempt": writer, "supervisor": "fixture", "lease": access.lease})
            if purpose in (PAIR, DRAW):
                if calls.count(PAIR) > 1:
                    assert context["sample_feedback"] and len(context["prior_views"]) == 4
                for path in context["workspace_authoring"]["allowed_paths"]:
                    target = source / path
                    target.parent.mkdir(exist_ok=True, parents=True)
                    target.write_text("<h1>" + target.stem + "</h1>")
                if purpose == DRAW:
                    assert schema is Compositions
                    return Compositions(primary="project", fixture="Shared content", difference="Grid or list")
                return PairedPages(fixture="Shared content", difference="Grid or list")
            return propose(schema, context)
        if purpose == COMPARE:
            assert len(context["study_views"]) == 4
            return Comparison(winner="a", observations="A is readable", tradeoff="Fewer rows")
        proposal = await original(stage, context, schema, source, run_id, operation, fresh, access=access)
        choice = context["ui_design"]["study"]["design_input"]
        assert "sample_sources" not in context["ui_design"]["study"]
        assert choice["mode"] == mode
        if purpose == "prototype":
            urls = [r["url"] for r in context["design_candidates"]]
            assert urls == [URLS[1], URLS[0]]
            proposal.sources = [SourceEvidence(url=u, claim="Verified material") for u in urls]
            proposal.design_selection = [DesignSelection(url=u, rationale="Fit", adaptations=["Labels"]) for u in urls]
        if purpose == "prototype_review":
            basis = context["prototype_review_basis"]
            assert "design_input" in basis["criteria"][0]["statement"]
            assert basis["reference_ids"] == ["r2", "r1"]
            consistency = next(r for r in proposal.visual_assessment if r.dimension == "consistency")
            consistency.reference_checks = [ReferenceCheck(source=k, inherited="Controls", adaptation="Labels")
                                            for k in basis["reference_ids"]]
            consistency.image_refs = list(basis["visual_evidence"])
        return proposal

    async def answer(q):
        if "http://127.0.0.1:" in q["prompt"]:
            with build_opener(ProxyHandler({})).open(q["prompt"].split()[-1], timeout=3) as stream:
                pages.append(stream.read().decode())
        if q["key"] == "prototype-approval":
            assert seen["browser"] and calls[-1] == "prototype_review" and not answers
            return "1"
        assert q["key"].startswith("design-input/")
        value = answers.pop(0)
        if q["interaction"]["kind"] == "text":
            return value
        return next(item["key"] for item in q["interaction"]["options"] if item["value"] == value)

    engine.question_handler = answer
    monkeypatch.setattr(author, "invoke", invoke)
    monkeypatch.setattr(DesignAcquisition, "pinned", pinned)
    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr("auto_agents_2.visual_study.inspect_prototype", render)
    return engine, rid, work, spec, calls, pages


@pytest.mark.parametrize("mode", ["sample", "reference"])
async def test_select_before_full_prototype_and_independent_review(tmp_path, monkeypatch, mode):
    def propose(schema, context):
        if schema is ReferenceNomination:
            return recommend()
        if schema is ScopedNomination:
            return ScopedNomination(**nomination().model_dump(), visual_scope="Compare layouts")
        if schema is Decision:
            return decision(pair=True)
        assert schema is reference_plan.ReferencePlan and set(context["references"]) == {"r2", "r1"}
        assert context["reference_choice"]["primary"] == "r2"
        return adapt(["r1", "r2"], [{"target": "theme", "question": "界面主题？", "options": ["深色", "浅色"]}])

    answers = (["adjust", "A 的标题与 B 的布局", "b"] if mode == "sample" else
               ["mix", "r2", "布局和信息层次", "r1", "配色和字体", "done", "custom", "跟随系统"])
    engine, rid, work, spec, calls, pages = fixture(tmp_path, monkeypatch, mode, answers, propose)
    await engine._prepare_prototype(rid, work, spec, spec.model_dump(), {}, "Fixture UI", frozen_design_candidates=ROWS)
    pending = engine.store.get(rid, "prototype/pending")
    study = engine.artifacts.json(pending["visual_study"])
    choice = study["design_input"]
    assert "制作原型前的选型" in pages[-1]
    if mode == "sample":
        assert calls == [SELECT, CHOOSE, PAIR, COMPARE, PAIR, COMPARE, "prototype", "prototype_review"]
        assert choice["sample"] == "b" and study["composition_choice"]["winner"] == "a"
        assert study["winning_source_path"].endswith("/b.html")
        assert engine.artifacts.read(study["winning_source"]) == "<h1>b</h1>"
        assert [r["page"] for r in study["winning_views"]] == ["b.html", "b.html"]
        assert pages[0].count("<img ") == 4 and "用户选择样稿 B" in pages[-1]
        revised = design_choices.apply(study, "direction/0")
        assert engine.artifacts.read(revised["winning_source"]) == "<h1>a</h1>"
        assert revised["primary"] == URLS[2] and revised["user_choices"]["direction"] == 0
        assert [r["page"] for r in revised["winning_views"]] == ["a.html", "a.html"]
        assert study["winning_source_path"].endswith("/b.html")
    else:
        assert calls == [SELECT, CHOOSE, "prototype", "prototype_review"]
        assert choice["preferences"][0]["answer"] == "跟随系统" and "跟随系统" in pages[-1]
        assert choice["use"] == {"r2": "布局和信息层次", "r1": "配色和字体"}
        assert "<script>bad()" not in pages[0] and "&lt;script&gt;" in pages[0]
        assert URLS[2] not in json.dumps(study)
    first = engine.store.question(choice["receipts"][0]["question"])
    engine.store.supersede_questions(rid, first["key"], include_answered=True)
    with pytest.raises(StateConflict, match="选型答复"):
        CandidatePrototype(engine).require_inputs(rid, work, pending)


async def test_refresh_pause_resume_preserves_selected_sources_and_questions(tmp_path, monkeypatch):
    def propose(schema, context):
        if schema is ReferenceNomination:
            if context.get("retained_design"):
                return recommend([])
            return recommend(URLS[3:] if context.get("excluded_references") else URLS[:3])
        assert context["references"]["r1"]["url"] == URLS[3]
        return adapt(["r1"], [{"target": "density", "question": "间距？", "options": ["紧凑", "宽松"]}])
    answers = ["refresh", "r1", "pause", "1"]
    engine, rid, work, spec, calls, _ = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": ROWS}
    with pytest.raises(asyncio.CancelledError):
        await prepare_study(*args, engine.config.load())
    engine.store.checkpoint(rid, "ui_design/mode", "sample")
    result = await prepare_study(*args, engine.config.load())
    assert result["design_input"]["preferences"][0]["answer"] == "宽松"
    assert result == await prepare_study(*args, engine.config.load())
    assert not answers and calls == [SELECT, SELECT, CHOOSE]
    design_dialogue.verify(engine.store, rid, result)
    updated = await prepare_study(*args, engine.config.load(), inherited=result)
    assert updated["design_input"] == result["design_input"] and updated["primary"] == URLS[3]
    assert calls == [SELECT, SELECT, CHOOSE, SELECT]


async def test_same_source_samples_pause_reuses_verified_views(tmp_path, monkeypatch):
    def propose(schema, context):
        assert schema is ScopedNomination
        return ScopedNomination(**nomination(catalog_urls=[], explore=False).model_dump(), visual_scope="Page hierarchy")
    answers = ["pause", "b"]
    engine, rid, work, spec, calls, pages = fixture(tmp_path, monkeypatch, "sample", answers, propose)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {}, engine.config.load()
    with pytest.raises(asyncio.CancelledError):
        await prepare_study(*args)
    study = await prepare_study(*args)
    assert calls == [SELECT, DRAW, COMPARE] and pages[0] == pages[1]
    assert study["primary"] == "project" and study["design_input"]["sample"] == "b"
    assert study["winning_source_path"].endswith("/b.html")


def test_cli_modes_and_compatible_default(tmp_path, monkeypatch):
    config = ConfigStore(tmp_path)
    config.initialize()
    assert config.load().design_choice == "auto" and "design_choice" not in config.load().model_dump()
    calls = []
    async def execute(*args, **kwargs):
        calls.append(kwargs.get("design_choice"))
    monkeypatch.setattr(cli, "execute", execute)
    for command, mode in [("run", "sample"), ("resume", "reference"), ("run", "unsupported")]:
        args = [command, "--project", str(tmp_path), "--design-choice", mode]
        result = CliRunner().invoke(cli.app, args)
        assert result.exit_code == (2 if mode == "unsupported" else 0), result.output
    assert calls == ["sample", "reference"]


@pytest.mark.parametrize("action", ["idea", "auto"])
async def test_direct_interactions_without_trials_or_fabricated_references(tmp_path, monkeypatch, action):
    task = {"scenario": "Edit itinerary", "origin": "user:original", "constraint": "keep current stop",
            "decisions": [{"kind": "presentation", "name": "Editing surface", "origin": "user:original", "quote": ""}]}
    def propose(schema, context):
        if schema is ReferenceNomination:
            return recommend([], interaction_tasks=[task])
        assert not context["references"] and not context["reference_choice"]["use"]
        assert bool(context["open_preferences"]) == (action == "idea")
        assert "interaction_options_rule" not in context
        return adapt([], direct_interactions=[{"approach": {"desktop": "panel", "mobile": "page", "tradeoff": "space"},
            "rationale": "Keep stop", "evidence": [], "gap": "No guide", "verification": ["Preserve draft"]}])
    answers = ["idea", "以地图为主"] if action == "idea" else ["auto"]
    engine, rid, work, spec, calls, _ = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    study = await prepare_study(engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {},
                                engine.config.load())
    assert calls == [SELECT, CHOOSE] and not answers
    assert study["primary"] == "project" and "selection" not in study
    assert study["design_input"]["idea"] == ("以地图为主" if action == "idea" else "")
    assert len(study["interactions"]["i1"]["options"]) == 1 and "interaction_trial" not in study


async def test_private_screenshot_and_public_page_bound_to_answer(tmp_path, monkeypatch, browser_cache):
    cache = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    page = "https://example.org/dashboard"
    filename = tmp_path / "private-sample.png"
    filename.write_bytes(PNG)
    answers = ["url", "http://127.0.0.1/", "url", page, "image", str(filename), "r2"]
    def propose(schema, context):
        if schema is ReferenceNomination:
            return recommend([])
        assert list(context["references"]) == ["r2"]
        assert str(filename) not in json.dumps(context) and page not in json.dumps(context)
        return adapt([], adaptations=[{"source": "r2", "quote": "", "adaptation": "match the spacing"}])

    project = tmp_path / "project"
    project.mkdir()
    engine, rid, work, spec, calls, pages = fixture(project, monkeypatch, "reference", answers, propose)
    async def ensure(*_):
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", cache)
    async def fetch(self, url):
        assert url == page
        return url, "text/html", b"<main><h1>Overview</h1><script>throw Error()</script></main>"
    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {}, engine.config.load()
    study = await prepare_study(*args)
    assert not answers and calls == [SELECT, CHOOSE] and page in pages[-1] and pages[-1].count("<img ") == 2
    assert study["primary"].startswith("user-image:") and str(filename) not in json.dumps(study)
    assert engine.artifacts.bytes(study["materials"]["images"][0]["image_artifact"]).startswith(PNG[:8])
    filename.write_bytes(b"changed")
    assert study == await prepare_study(*args)
    bad = tmp_path / "link.png"
    bad.symlink_to(filename)
    acquisition = DesignAcquisition(engine, rid, engine.config.load())
    for path in (bad, engine.store.root / "screenshot.png", filename):
        with pytest.raises((OSError, ValueError)):
            await acquisition.local_image(str(path), work)


def test_selected_document_and_open_question_evidence(tmp_path, monkeypatch):
    engine, *_ = setup(tmp_path, monkeypatch)
    refs = {"r1": {"url": URLS[0], "document": engine.artifacts.put(QUOTE, "research_extracted")}}
    invalid = adapt(["r1"])
    invalid.adaptations[0].quote = "Invalid quotation"
    with pytest.raises(InvalidStructuredResponse, match="exact excerpt"):
        reference_plan.bind(engine.artifacts, refs, invalid, {})
    question = {"target": "theme", "question": "选主题", "options": ["深", "浅"]}
    with pytest.raises(InvalidStructuredResponse, match="open preference"):
        reference_plan.bind(engine.artifacts, refs, adapt(["r1"], [question]), {})
    with pytest.raises(InvalidStructuredResponse, match="exactly once"):
        reference_plan.bind(engine.artifacts, refs, adapt(["r2"]), {})
