"""Controlled comparisons retain the same content, selection authority and approval gate."""
import asyncio
import json
import os
import re
from copy import deepcopy
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

import pytest
from test_browser import browser_cache as browser_cache
from test_candidate_prototype import run, setup
from test_design_direction import ROWS, URLS, decision
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from visual_design_fixtures import acquired_source, visual_brief

from auto_agents_2 import design_choices, parameter_capture
from auto_agents_2 import interaction_design as ix
from auto_agents_2 import visual_parameters as vp
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.design_direction import CHOOSE, PAIR
from auto_agents_2.design_references import DesignAcquisition
from auto_agents_2.errors import InvalidStructuredResponse
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import strict_schema
from auto_agents_2.prototype_contract import source_context
from auto_agents_2.prototype_versions import CATALOG
from auto_agents_2.visual_design import UIDesign
from auto_agents_2.visual_study import (
    COMPARE,
    SELECT,
    JointComparison,
    ScopedNomination,
    _author,
    prepare_study,
)

ORIGINS = {"user:original": "Read-only details. Show all media."}
OPTIONS = {"theme": ["#ffffff #eeeeee #111111 #444444", "#111111 #222222 #ffffff #dddddd"],
           "media_ratio": ["4:3", "16:9", "1:1"]}
SHEET = """<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><style>
body{background:var(--aa2-canvas);color:var(--aa2-ink)}
section{background:var(--aa2-surface);padding:20px}
article{width:240px;aspect-ratio:var(--aa2-ratio);background:var(--aa2-muted)}
</style><section data-aa2-scene="s1"><article>Picture</article></section>
<section data-aa2-scene="s2"><h1>Read</h1><p>Details</p></section>"""


def proposal():
    return vp.ParameterDecision(comparisons=[], directions=[], parameters=[
        dict(kind=kind, origin="user:original", rationale="Inspect media and text", options=[
            dict(label=str(n), value=value, tradeoff="Compare the space for content")
            for n, value in enumerate(values)]) for kind, values in OPTIONS.items()],
        scenes=[dict(name="Gallery", state="Mixed formats", importance="primary", factors=list(OPTIONS)),
                dict(name="Reading", state="Long text", importance="secondary", factors=["theme"])])


def plan():
    return vp.plan(proposal(), ORIGINS)


def judgments():
    return [vp.Judgment(kind=k, scenes=["s1", "s2"] if k == "theme" else ["s1"], preferred="b",
                        observations="Visible on both screens", tradeoff="More room") for k in OPTIONS]


def test_fixed_behavior_does_not_fix_presentation():
    data = dict(explore=True, reason="Browse", key_page="Read", catalog_urls=[], search_terms="", public_examples=[],
                visual_scope="Compare media", compare_parameters=True, interaction_tasks=[
                    dict(scenario="Read", origin="user:original", constraint="Details", decisions=[
                        dict(kind="behavior", name="Editing", origin="user:original", quote="Read-only"),
                        dict(kind="presentation", name="Presentation", origin="user:original", quote="")])])
    nomination = ScopedNomination.model_validate(data)
    ix.validate_tasks(nomination, ORIGINS)
    task, = nomination.interaction_tasks
    assert not task.prescribed_quote and "Task" not in strict_schema(ScopedNomination)["$defs"]
    assert not task.model_copy(update={"decisions": task.decisions[:1]}).prescribed_quote
    option = ix.Option(desktop="Dialog", mobile="Page", tradeoff="Returns to card")
    choice = ix.Choice(options=[option], rationale="Compact", gap="No guidance", evidence=[],
                       verification=["Close"], trial=False)
    assert ix.choice_issues(None, [task], [choice], {})
    choice.options.append(ix.Option(desktop="Page", mobile="Page", tradeoff="More room"))
    assert not ix.choice_issues(None, [task], [choice], {})
    interactions = ix.bind_choices(None, [task], [choice], {})
    study = {"interactions": interactions, "decision_protocol": 1, "instruction": "Keep fixed choices."}
    alternate = design_choices.apply(study, "i1/1")
    assert alternate["interactions"]["i1"]["selected"] == 1 and interactions["i1"]["selected"] == 0
    assert alternate["interactions"]["i1"]["decisions"] == interactions["i1"]["decisions"]
    task.decisions[1].quote = "Use a dialog"
    with pytest.raises(InvalidStructuredResponse, match="Presentation"):
        ix.validate_tasks(nomination, ORIGINS)
    ix.validate_tasks(nomination, {"user:original": "Read-only. Use a dialog"})
    assert ix.choice_issues(None, [task], [choice], {})


@pytest.mark.parametrize("purpose", [SELECT, CHOOSE])
async def test_registered_design_schema_reaches_native_writer(product, monkeypatch, purpose):
    from test_ordinary_dispatch import fixture_runtime

    from auto_agents_2.ordinary_managed_launch import controller_lock

    engine, project, alias, kind, _ = product
    if purpose == SELECT:
        request = {"decision_scope": 1, "instruction": ix.NOMINATE + vp.NOMINATE}
        response = ScopedNomination(explore=False, reason="Read", key_page="Item", catalog_urls=[],
            search_terms="", public_examples=[], interaction_tasks=[], visual_scope="Compare themes",
            compare_parameters=True)
    else:
        request = {"parameter_brief": "Compare themes", "instruction": vp.PLAN}
        response = proposal()
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(response.model_dump()), case="visual-study")
    with controller_lock(engine.store.root):
        outcome = await _author(engine, project.run, project.base, "ui_design/study/fixture/" + purpose,
                                purpose, ["design/prototypes/aa2-study/sample.md"], request)
    assert outcome.metadata == response


@pytest.mark.parametrize("kind,value", [("theme", "#000000 url(foo)"), ("media_ratio", "16:0"),
    ("emphasis", "red;display:none"), ("density", "3rem"), ("content_width", "120px!important"), ("columns", "0")])
def test_css_is_data_only(kind, value):
    with pytest.raises(ValueError):
        vp.tokens(kind, value)


def test_locked_parameters_bad_origins_and_equivalent_ratios_cannot_enter_a_comparison():
    with pytest.raises(ValueError):
        vp.plan(proposal(), ORIGINS, {"theme"})
    with pytest.raises(ValueError):
        vp.plan(proposal(), {})
    invalid = proposal()
    invalid.parameters[1].options[-1].value = "32:18"
    with pytest.raises(ValueError):
        vp.plan(invalid, ORIGINS)
    assert not design_choices.alternatives({"interactions": {"i1": {"options": [{}]}}})


async def test_real_controlled_screens_and_missing_or_confounded_evidence(browser_cache, tmp_path):
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "parameters.html").write_text(SHEET + '<script>document.body.innerHTML=""</script>')
    current = plan()
    rows = await parameter_capture.render(pages, "parameters.html", current, tmp_path / "images")
    assert len(rows) == 12
    artifacts = ArtifactStore(tmp_path / "state")
    for row in rows:
        row["image_artifact"] = artifacts.put_file(Path(row["screenshot"]), "screenshot")
        changed = {k for k, v in row["css"].items() if current["defaults"][k] != v}
        assert changed == {"--aa2-" + k for k in vp.TOKENS.get(row["kind"], [])}
    result = vp.conclusions(current, rows, judgments())
    assert [v["selected"] for v in result["factors"].values()] == [1, 1]
    for field, value in [("geometry", "changed"), ("image_artifact", rows[0]["image_artifact"]), ("css", {})]:
        invalid = deepcopy(rows)
        invalid[1][field] = value
        assert vp.conclusions(current, invalid, judgments())["factors"]["theme"]["status"] == "provisional"
    for views, answers in ((rows[:-1], judgments()), (rows, judgments()[1:]), (rows, judgments() * 2)):
        assert vp.conclusions(current, views, answers)["factors"]["theme"]["status"] == "provisional"


async def test_user_parameter_choice_forks_checked_revision_and_preserves_study(tmp_path, browser_cache, monkeypatch):
    cache = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    case = setup(tmp_path, monkeypatch)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", cache)
    engine, rid, _, spec, author, seen = case
    spec.visual_brief = visual_brief()
    store = engine.store
    store.checkpoints(rid, {"clarify": spec.model_dump(),
        "capture": {"artifact": engine.artifacts.put(ORIGINS["user:original"], "requirements")}})
    UIDesign(store, engine.artifacts).bind_brief(rid, spec.model_dump(),
        source_context(store, engine.artifacts, rid)["prototype_requirement_source"])
    original = author.invoke
    calls = []

    async def invoke(stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
        purpose = access.purpose
        calls.append(purpose)
        if purpose in {SELECT, CHOOSE, PAIR}:
            attempt = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            store.checkpoint(rid, "candidate-cleanup/" + attempt, dict(version=1, attempt=attempt,
                status="cleaned", supervisor="parameter-fixture", lease=access.lease))
            if purpose == SELECT:
                assert schema is ScopedNomination
                return schema(explore=False, reason="Read", key_page="Gallery", catalog_urls=[],
                              public_examples=[], interaction_tasks=[], search_terms="",
                              visual_scope="Review <color> and framing", compare_parameters=True)
            if purpose == CHOOSE:
                assert schema is vp.ParameterDecision
                return proposal()
            [path] = context["workspace_authoring"]["allowed_paths"]
            assert path.endswith("/parameters.html")
            target = workspace / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(SHEET)
            return schema(fixture="Shared", difference="Theme and aspect")
        if purpose == COMPARE:
            assert schema is vp.ParameterReview and len(context["study_views"]) == 12
            return schema(parameter_reviews=judgments())
        study = context["ui_design"]["study"]
        revised = "user_choices" in study
        assert study["parameters"]["factors"]["theme"]["selected"] == (0 if revised else 1)
        assert study["parameters"]["factors"]["media_ratio"]["selected"] == 1
        if purpose == "prototype_review" and revised:
            assert any(r["origin"] == "version_feedback" for r in context["prototype_review_basis"]["criteria"])
        value = await original(stage, context, schema, workspace, run_id, operation, fresh, access=access)
        if purpose == "prototype":
            (workspace / "design/prototypes/index.html").write_text(f"<h1>Fixture</h1><!--{revised}-->")
        return value

    replies = iter(["design", "back", "design", "theme/0", "interrupt"])

    async def answer(question):
        reply = next(replies)
        if reply == "interrupt":
            raise asyncio.CancelledError
        if reply == "design":
            url = re.search(r"http://127\.0\.0\.1:\d+/", question["prompt"])[0]
            with build_opener(ProxyHandler({})).open(url, timeout=4) as stream:
                html = stream.read().decode()
            assert "关键设计决策" in html and "Review &lt;color&gt;" in html
            assert "界面主题" in html and "媒体框比例" in html and 'loading="lazy"' in html
        return next(o["key"] for o in question["interaction"]["options"] if o["value"] == reply)

    monkeypatch.setattr(author, "invoke", invoke)
    engine.question_handler = answer
    with pytest.raises(asyncio.CancelledError):
        await run(case)
    assert calls == [SELECT, CHOOSE, PAIR, COMPARE, "prototype", "prototype_review", "prototype", "prototype_review"]
    assert not store.get(rid, "prototype_approval") and len(seen["browser"]) == 2
    catalog = store.get(rid, CATALOG)
    assert set(catalog["versions"]) == {"A1", "A2"}
    current = store.get(rid, "prototype/pending")
    first = engine.artifacts.json(catalog["versions"]["A1"]["snapshot"])["pending"]
    assert current["parent"] == first["candidate"] and current["visual_study"] != first["visual_study"]
    assert "user_choices" not in engine.artifacts.json(first["visual_study"])
    variant = deepcopy(current["variant"])
    design_choices.require(engine, rid, variant)
    variant["design_choice"]["selection"] = "media_ratio/0"
    with pytest.raises(StateConflict):
        design_choices.require(engine, rid, variant)
    before = list(calls)

    async def approve(question):
        assert question["interaction"]["prototype_version"] == "A2"
        return "1"

    engine.question_handler = approve
    await run(case)
    assert store.get(rid, CATALOG)["selected"] == "A2" and store.get(rid, "prototype_approval")
    assert calls == before and len(seen["browser"]) == 2


async def test_whole_design_and_controls_share_one_review_and_survive_restart(tmp_path, browser_cache, monkeypatch):
    cache = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    engine, rid, work, spec, author, _ = setup(tmp_path, monkeypatch)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", cache)
    store, calls = engine.store, []
    store.checkpoint(rid, "capture", {"artifact": engine.artifacts.put(ORIGINS["user:original"], "requirements")})

    async def fetch(self, url):
        return url, "text/plain", b""

    async def pinned(self, row):
        return acquired_source(engine.artifacts, url=row["url"])

    async def invoke(stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
        purpose = access.purpose
        calls.append(purpose)
        if purpose != COMPARE:
            attempt = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            store.checkpoint(rid, "candidate-cleanup/" + attempt, dict(version=1, attempt=attempt,
                status="cleaned", supervisor="parameter-fixture", lease=access.lease))
        if purpose == SELECT:
            return schema(explore=True, reason="Gallery and form", key_page="Gallery", catalog_urls=URLS[:3],
                          public_examples=[], interaction_tasks=[], search_terms="",
                          visual_scope="Image space and palette", compare_parameters=True)
        if purpose == CHOOSE:
            return schema.model_validate({**proposal().model_dump(), **decision(pair=True).model_dump()})
        if purpose == PAIR:
            for path in context["workspace_authoring"]["allowed_paths"]:
                file = workspace / path
                file.parent.mkdir(exist_ok=True, parents=True)
                file.write_text(SHEET if file.stem == "parameters" else f"<h1>Layout {file.stem}</h1>")
            return schema(fixture="Gallery", difference="Two layouts")
        assert purpose == COMPARE and schema is JointComparison
        assert len(context["study_views"]) == 16 and context["parameter_plan"] == plan()
        return schema(winner="a", observations="Reading space", tradeoff="Fewer rows", parameter_reviews=judgments())

    monkeypatch.setattr(DesignAcquisition, "pinned", pinned)
    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr(author, "invoke", invoke)
    args = (engine, rid, work, store.get(rid, "baseline"), spec.model_dump(),
            {"design_candidates": ROWS}, engine.config.load())
    render = parameter_capture.render
    count = []

    async def capture(*args):
        count.append(True)
        return await render(*args)

    monkeypatch.setattr(parameter_capture, "render", capture)
    with monkeypatch.context() as stop:
        retain = store.checkpoint

        def interrupt(run_id, key, value):
            retain(run_id, key, value)
            if key.endswith("/draw/0") and "views" in value:
                raise asyncio.CancelledError

        stop.setattr(store, "checkpoint", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await prepare_study(*args)
    result = await prepare_study(*args)
    assert await prepare_study(*args) == result
    assert calls == [SELECT, CHOOSE, PAIR, COMPARE] and len(count) == 1
    assert len(result["comparison_views"]) == 4 and result["primary"] == URLS[2]
    assert all(f["selected"] == 1 for f in result["parameters"]["factors"].values())
    updated = design_choices.apply(result, "direction/1")
    assert updated["primary"] == URLS[1] and updated["parameters"] == result["parameters"]
    assert result["primary"] == URLS[2] and not store.get(rid, "prototype_approval")
