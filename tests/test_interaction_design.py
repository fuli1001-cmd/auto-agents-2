"""Key workflows have their own design decision and observed evidence on both viewports."""
import os
from copy import deepcopy

import pytest
from jsonschema import validate
from test_browser import browser_cache as browser_cache
from test_candidate_prototype import run, setup
from visual_design_fixtures import visual_brief

from auto_agents_2 import design
from auto_agents_2 import interaction_design as ix
from auto_agents_2 import prototype_review_slots as slots
from auto_agents_2.design_availability import interaction_guides
from auto_agents_2.design_direction import CHOOSE, PAIR, Decision, PairedPages
from auto_agents_2.design_references import DesignAcquisition
from auto_agents_2.errors import InvalidStructuredResponse, ResearchDestinationRejected
from auto_agents_2.models import BrowserAction, strict_schema
from auto_agents_2.prototype_contract import source_context
from auto_agents_2.prototype_review import (
    InvalidPrototypeReview,
    PrototypeReview,
    review_basis,
    validate_review,
)
from auto_agents_2.prototype_versions import PrototypeGallery
from auto_agents_2.visual_design import UIDesign
from auto_agents_2.visual_study import COMPARE, SELECT, Comparison, Nomination

GUIDE = "https://example.test/guidance"
QUOTE = "Restore focus to the opener after closing."
SCENARIO = ix.Task(scenario="Open the editor", origin="user:original",
                   constraint="Preview and confirm in the same form", prescribed_quote="")
OPTIONS = [ix.Option(desktop="Inline", mobile="Inline", tradeoff="Moves the grid"),
           ix.Option(desktop="Dialog", mobile="Fullscreen", tradeoff="Scroll inside the panel")]
CHOICE = ix.Choice(options=OPTIONS, rationale="Keep the grid nearby", evidence=[
    ix.Citation(source="g1", quote=QUOTE, applicability="Focus only, layout is our judgment")],
    verification=["Open and close", "Observe context position and keyboard focus"], gap="", trial=True)
PAGE = """<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<button id="open" data-study-trigger onclick="showEditor()">Create</button>
<section id="editor" data-study-result hidden style="height:210px">
  <input id="story"><button id="close" onclick="closeEditor()">Close</button>
</section>
<main data-study-anchor id="list">First work</main>
<script>
function showEditor() {
  document.querySelector('#editor').hidden = false;
  document.querySelector('#story').focus();
}
function closeEditor() {
  document.querySelector('#editor').hidden = true;
  document.querySelector('#open').focus();
}
</script>"""
OVERLAY = PAGE.replace("height:210px", "height:210px;position:fixed;inset:40px")
STEPS = [BrowserAction(route="/index.html", action=k, selector=s, value="interaction:i1" if s == "#list" else "")
         for k, s in [
    ("expect_visible", "#list"), ("click", "#open"), ("expect_visible", "#story:focus"),
    ("click", "#close"), ("expect_visible", "#open:focus")]]


def observation(images):
    return ix.Observation(continuity="Location unchanged", predictability="Editor shown", effort="One click",
                          feedback="Story field visible", exit_recovery="Focus restored",
                          cross_device="List anchored on both layouts", image_refs=images)


async def test_optional_guides_reuse_public_acquisition_and_ground_each_choice(tmp_path, monkeypatch):
    engine, rid, *_ = setup(tmp_path, monkeypatch)
    seen = []

    async def fetch(self, url):
        seen.append(url)
        if url != GUIDE:
            raise ResearchDestinationRejected("example.test")
        return url, "text/html", f"<script>hidden</script><p>{QUOTE}</p>".encode()

    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    inputs = (engine, rid, DesignAcquisition(engine, rid, engine.config.load()), [GUIDE, GUIDE + "/denied"])
    sources, gaps = await interaction_guides(*inputs)
    assert gaps == [{"source": GUIDE + "/denied", "status": "ResearchDestinationRejected"}]
    assert await interaction_guides(*inputs) == (sources, gaps) and seen == inputs[-1]
    assert "hidden" not in engine.artifacts.read(sources["g1"]["document"])
    assert ix.bind_choices(engine.artifacts, [SCENARIO], [CHOICE], sources)["i1"]["selected"] == 0
    for key, value in [("source", "screenshot"), ("quote", "This example is made up.")]:
        wrong = CHOICE.model_copy(deep=True)
        setattr(wrong.evidence[0], key, value)
        with pytest.raises(InvalidStructuredResponse, match="citation"):
            ix.bind_choices(engine.artifacts, [SCENARIO], [wrong], sources)
    for invalid in [[], [CHOICE, CHOICE], [CHOICE.model_copy(update={"options": [OPTIONS[0]]})],
                    [CHOICE.model_copy(update={"evidence": []})]]:
        with pytest.raises(InvalidStructuredResponse):
            ix.bind_choices(engine.artifacts, [SCENARIO], invalid, sources)
    pinned = SCENARIO.model_copy(update={"prescribed_quote": "Use a dialog"})
    nomination = Nomination(explore=False, reason="Specific pattern", key_page="Main", catalog_urls=[],
                            public_examples=[], search_terms="", interaction_tasks=[pinned])
    with pytest.raises(InvalidStructuredResponse, match="origin"):
        ix.validate_tasks(nomination, {"user:original": "One form"})
    ix.validate_tasks(nomination, {"user:original": "Use a dialog please"})
    fixed = CHOICE.model_copy(update={"options": OPTIONS[1:], "trial": False, "evidence": [], "gap": "User choice"})
    assert ix.bind_choices(engine.artifacts, [pinned], [fixed], {})["i1"]["prescribed_quote"]


async def test_real_trial_and_prototype_use_the_same_style_and_independent_review(tmp_path, monkeypatch, browser_cache):
    cache = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    case = setup(tmp_path, monkeypatch)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", cache)
    engine, rid, work, spec, author, seen = case
    spec.visual_brief = visual_brief()
    engine.store.checkpoints(rid, {"clarify": spec.model_dump(),
        "capture": {"artifact": engine.artifacts.put("Build an editor", "requirements")}})
    UIDesign(engine.store, engine.artifacts).bind_brief(rid, spec.model_dump(),
        source_context(engine.store, engine.artifacts, rid)["prototype_requirement_source"])
    original = author.invoke
    called = []

    async def fetch(self, url):
        assert url == GUIDE
        return url, "text/plain", QUOTE.encode()

    async def invoke(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        purpose = access.purpose
        called.append(purpose)
        if purpose in {SELECT, CHOOSE, PAIR}:
            writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            engine.store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                                    "attempt": writer, "supervisor": "fixture", "lease": access.lease})
            if purpose == SELECT:
                assert "user:original" in context["interaction_origins"]
                return Nomination(explore=False, reason="Primary flow", key_page="List", catalog_urls=[],
                                  public_examples=[], search_terms="", interaction_tasks=[SCENARIO],
                                  interaction_guides=[GUIDE])
            if purpose == CHOOSE:
                assert context["interaction_tasks"] == [SCENARIO.model_dump()]
                assert context["interaction_sources"]["g1"]["url"] == GUIDE
                return Decision(comparisons=[], directions=[], interaction_decisions=[CHOICE])
            assert context["page_direction"] == {"primary": "project"}
            assert context["interaction_options"]["b"]["desktop"] == "Dialog"
            for path in context["workspace_authoring"]["allowed_paths"]:
                target = source / path
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_text(PAGE if target.name == "a.html" else OVERLAY)
            return PairedPages(fixture="List and form", difference="Inline vs overlay")
        if purpose == COMPARE:
            assert access.mode == "read_only" and len(context["study_views"]) == 4
            for view in context["study_views"]:
                first, last = view["interaction_trace"]
                assert last["bounds"][1] - first["bounds"][1] == (210 if view["page"] == "a.html" else 0)
                assert last["focus"]["id"] == "story"
            return Comparison(winner="b", observations="The grid stays in place", tradeoff="Separate scrolling")
        item = context["ui_design"]["study"]["interactions"]["i1"]
        assert item["selected"] == 1
        value = await original(stage, context, schema, source, run_id, operation, fresh, access=access)
        if purpose == "prototype":
            (source / "design/prototypes/index.html").write_text(OVERLAY)
            value.browser_actions = STEPS
        else:
            for row in context["browser_evidence"]:
                before, opened, closed = row["interaction_trace"]
                assert before["bounds"] == closed["bounds"] == opened["bounds"]
                assert closed["focus"]["id"] == "open" and before["scroll"] == closed["scroll"]
            review = next(r for r in value.coverage if r.criterion_id == "interaction:i1")
            review.evidence_refs = ["browser"]
            review.interaction = observation(["image:0:0", "image:1:0"])
        return value

    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr(author, "invoke", invoke)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", design.inspect_prototype)
    await run(case, defer_human=True)
    assert called == [SELECT, CHOOSE, PAIR, COMPARE, "prototype", "prototype_review"]
    pending = engine.store.get(rid, "prototype/pending")
    assert not engine.store.get(rid, "prototype_approval") and not seen["human"]
    with PrototypeGallery(engine) as gallery:
        gallery.root = tmp_path
        html = gallery.reference_details(pending)
        assert all(text in html for text in ["关键交互", "Inline", "Dialog", QUOTE, "Focus restored", "样稿实测"])
        assert html.count("参照元素距视口顶部") == 2
    assert not (work / "design/prototypes/aa2-study").exists()


def test_missing_trace_mismatched_route_and_missing_slot_are_not_passes():
    source = {"status": "unavailable"}
    design_input = {"study_hash": "frozen", "study": {"interactions": {"i1": SCENARIO.model_dump()}}}
    sample = {"focus": None, "scroll": [0, 0], "matches": 1, "bounds": [0, 0, 42, 30]}
    rows = [{"route": route, "viewport": width, "image_artifact": {"kind": "screenshot"}, "status": 200,
             "actions": [dict(s.model_dump(), route=route) for s in STEPS],
             "interaction_trace": [dict(sample, after=i) for i in (0, 4)]}
            for route in ("/open", "/other") for width in (390, 1440)]
    rows[3]["interaction_trace"][-1] = {"after": 4, "unavailable": True}
    other = deepcopy(rows[:2])
    for row in other:
        row["actions"][0]["value"] = "interaction:i2"
    rows.extend(other)
    basis = review_basis(source, {}, {"identity": "fixture"}, rows, design_input)
    ctx = {"prototype_review_basis": basis}
    contract = slots.contract(ctx)
    schema = slots.provider_schema(strict_schema(PrototypeReview), contract)
    slots.verdict_schema(schema, ctx)
    answers = {key: {"status": "satisfied", "rationale": "Inspected", "evidence_refs": ["browser"],
                     "findings": []} for key in contract["answers"]}
    key = next(k for k, v in contract["criteria"].items() if v == "interaction:i1")
    wire = {"answers": answers, "summary": "Test", "open_concern": "", "visual_assessment": {
        d: {"judgment": "supports_goal", "observation": "Visible", "criterion_slots": [],
            "image_refs": ["image:0:0"]} for d in slots.visual_dimensions(ctx)}}

    def check():
        filled = slots.complete_missing(deepcopy(wire), contract)
        validate(filled, schema)
        result = slots.canonical_response(slots.verdict(filled, ctx), contract, basis)
        return validate_review(result, basis, source)

    for refs in (None, ["image:0:0"], ["image:1:0", "image:2:0"], ["image:2:0", "image:3:0"],
                 ["image:4:0", "image:5:0"], ["fake"]):
        answers[key]["interaction"] = observation(refs).model_dump() if refs else None
        with pytest.raises(InvalidPrototypeReview, match="interaction"):
            check()
    answers[key]["interaction"] = observation(["image:0:0", "image:1:0"]).model_dump()
    assert check().approved
    answers[key]["status"] = "later_stage"
    with pytest.raises(InvalidPrototypeReview, match="cannot_impose"):
        check()
    del answers[key]
    with pytest.raises(InvalidPrototypeReview, match="incomplete"):
        check()


async def test_revision_reuses_old_visual_style_but_binds_new_user_choice(tmp_path, monkeypatch):
    from auto_agents_2.visual_study import prepare_study

    engine, rid, work, spec, author, _ = setup(tmp_path, monkeypatch)
    base = engine.store.get(rid, "baseline")
    old = {"version": 2, "primary": "project", "reason": "Keep existing style",
           "instruction": "Keep typography.",
           "materials": {"sources": [], "images": [], "source_ids": ["project"], "gaps": []}}
    original = deepcopy(old)
    task = SCENARIO.model_copy(update={"origin": "version:feedback", "prescribed_quote": "Use a dialog"})
    fixed = CHOICE.model_copy(update={"options": OPTIONS[1:], "rationale": "Explicit request",
                                      "trial": False, "evidence": [], "gap": "User specified"})
    events = []

    async def invoke(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        events.append(access.purpose)
        writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
        engine.store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                                "attempt": writer, "supervisor": "fixture", "lease": access.lease})
        if access.purpose == SELECT:
            assert context["retained_design"] == {"primary": "project"} and not context["reference_catalog"]
            return Nomination(explore=False, reason="New choice", key_page="List", catalog_urls=[],
                              public_examples=[], search_terms="", interaction_tasks=[task])
        assert access.purpose == CHOOSE
        return Decision(comparisons=[], directions=[], interaction_decisions=[fixed])

    monkeypatch.setattr(author, "invoke", invoke)
    version = {"name": "A2", "parent": "A1", "feedback": "Use a dialog and keep my list position."}
    args = engine, rid, work, base, spec.model_dump(), {"prototype_version": version}, engine.config.load()
    result = await prepare_study(*args, inherited=old)
    assert result["interactions"]["i1"]["options"] == [OPTIONS[1].model_dump()]
    assert result["interactions"]["i1"]["prescribed_quote"] == "Use a dialog"
    assert old == original and await prepare_study(*args, inherited=old) == result
    assert events == [SELECT, CHOOSE]
