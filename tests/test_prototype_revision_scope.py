"""User-selected revisions preserve all current checks and require new observations."""
import json
from copy import deepcopy

import pytest
import test_ordinary_dispatch as offline
from browser_fixtures import prototype_rows
from jsonschema import Draft202012Validator
from test_candidate_prototype import run, setup
from test_interaction_design import CHOICE, SCENARIO, STEPS, observation
from test_ordinary_dispatch import fixture_runtime
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from test_prototype_efficiency import scheduled_context
from visual_design_fixtures import visual_brief

from auto_agents_2 import interaction_design, prototype_actions, prototype_review_slots
from auto_agents_2.design_direction import CHOOSE, Decision
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata, IntakeResult, Requirement, strict_schema
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.prototype_contract import source_context
from auto_agents_2.prototype_review import PrototypeReview
from auto_agents_2.prototype_versions import PrototypeGallery
from auto_agents_2.util import digest
from auto_agents_2.visual_design import UIDesign
from auto_agents_2.visual_study import SELECT, Nomination, prepare_study

FEEDBACK = "编辑页改成两栏，左侧留给长文，右侧放设置和操作按钮。保留其他交互。"
LOCAL = dict(mode="local", reason="Only the shared editor changes.", unchanged=["i2"], affected=[
    dict(interaction="i1", desktop="Story on the left", mobile="Stack the fields",
         tradeoff="More writing space", verification="Verify long text and reachable controls")])


def prior_study():
    choice = CHOICE.model_copy(update={"trial": False, "evidence": [], "gap": "No guide"}).model_dump()
    return {"version": 3, "interaction_scope": "Editor and library", "primary": "project",
            "instruction": "Retain project style.", "materials": {
                "source_ids": ["project"], "sources": [], "images": [], "gaps": []},
            "interactions": {key: {**SCENARIO.model_dump(), "scenario": text, **choice, "selected": 0}
                             for key, text in [("i1", "Open editor"), ("i2", "Browse library")]}}


async def test_revision_study_uses_one_frozen_judgment_and_reuses_on_resume(product, monkeypatch):
    engine, original, alias, kind, _ = product
    store, rid = engine.store, original.run
    work = engine.workspaces.allocate(rid, "integration", original.base)
    spec = IntakeResult(summary="Prototype", document="Build the editor", frontend=True).model_dump()
    store.checkpoints(rid, {"baseline": original.base, "clarify": spec})
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(LOCAL), case="visual-study")
    study = prior_study()
    study["design_input"] = {"mode": "reference", "receipts": []}
    before = deepcopy(study)
    variant = dict(name="A3", parent="A2", feedback=FEEDBACK, question="menu", feedback_question="reply")
    parent = {"study_hash": engine.artifacts.put(study, "design-study")["hash"], "name": "A2",
              "feedback": "Keep the library", "feedback_question": "earlier"}
    args = (engine, rid, work, original.base, spec, {"prototype_version": variant}, engine.config.load())
    with controller_lock(store.root):
        result = await prepare_study(*args, inherited=study, revision_parent=parent)
        assert await prepare_study(*args, inherited=study, revision_parent=parent) == result
        with pytest.raises(StateConflict):
            await prepare_study(*args, inherited=study, revision_parent=dict(parent, feedback="Different"))
    calls = [e["data"]["operation"] for e in store.events(rid) if e["kind"] == "agent.started"]
    assert len(calls) == 1 and calls[0].endswith("/revision/workspace/1")
    assert study == before and all(result[k] == v for k, v in study.items())
    entry, = result["presentation_revisions"]
    assert entry["parent"]["feedback_question"] == "earlier" and entry["feedback"] == FEEDBACK
    assert set(entry["affected"]) == {"i1"}


@pytest.mark.parametrize("change", [
    {"mode": "reassess"}, {"unchanged": []}, {"unchanged": ["i2", "i1"]},
    {"unchanged": ["i3"]}, {"affected": [], "unchanged": ["i1", "i2"]},
])
def test_local_revision_requires_explicit_nonoverlapping_coverage(change):
    assert interaction_design.local_revision(
        prior_study(), {}, {}, interaction_design.RevisionScope(**(LOCAL | change))) is None


@pytest.mark.parametrize("case", ["incomplete", "analysis_gap"])
async def test_incomplete_scope_or_analysis_gap_requires_normal_study(tmp_path, monkeypatch, case):
    engine, rid, work, spec, author, _ = setup(tmp_path, monkeypatch)
    study = prior_study()
    parent = {"study_hash": engine.artifacts.put(study, "design-study")["hash"], "name": "A2"}
    variant = dict(name="A3", parent="A2", feedback=FEEDBACK, question="menu", feedback_question="reply")
    calls = []
    invoke = author.invoke

    async def respond(stage, context, schema, *args, **kwargs):
        calls.append(schema)
        if schema is interaction_design.RevisionScope:
            await invoke(stage, context, schema, *args, **kwargs)
            return schema(**(LOCAL | {"unchanged": []}))
        if case == "incomplete":
            assert context["scope_requiring_reassessment"]["unchanged"] == []
        return await invoke(stage, context, schema, *args, **kwargs)

    monkeypatch.setattr(author, "invoke", respond)
    result = await prepare_study(engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(),
                                 {"prototype_version": variant}, engine.config.load(), inherited=study,
                                 revision_parent=parent, analysis_gaps=[{"reason": "Missing flow"}]
                                 if case == "analysis_gap" else [])
    assert len(calls) == (2 if case == "incomplete" else 1)
    assert "presentation_revisions" not in result and "interactions" not in result


async def test_version_menu_changes_only_layout_and_preserves_interaction_review(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, spec, author, _ = case
    store = engine.store
    spec.visual_brief = visual_brief()
    store.checkpoints(rid, {"clarify": spec.model_dump(),
        "capture": {"artifact": engine.artifacts.put("Open the editor", "requirements")}})
    UIDesign(store, engine.artifacts).bind_brief(rid, spec.model_dump(),
        source_context(store, engine.artifacts, rid)["prototype_requirement_source"])
    original, calls, renders, questions = author.invoke, [], [], []

    async def respond(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        calls.append(access.purpose)
        if access.purpose in {SELECT, CHOOSE}:
            writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                             "attempt": writer, "supervisor": "fixture", "lease": access.lease})
            if schema is interaction_design.RevisionScope:
                assert context["prototype_version"]["feedback"] == FEEDBACK
                return schema(**(LOCAL | {"unchanged": []}))
            if access.purpose == SELECT:
                return Nomination(explore=False, reason="Editor", key_page="Form", catalog_urls=[],
                                  public_examples=[], search_terms="", interaction_tasks=[SCENARIO])
            return Decision(comparisons=[], directions=[], interaction_decisions=[
                CHOICE.model_copy(update={"trial": False, "evidence": [], "gap": "No guide"})])
        value = await original(stage, context, schema, source, run_id, operation, fresh, access=access)
        if questions:
            assert context["ui_design"]["study"]["presentation_revisions"][-1]["feedback"] == FEEDBACK
        if access.purpose == "prototype":
            value.browser_actions = STEPS
        else:
            row = next(row for row in value.coverage if row.criterion_id == "interaction:i1")
            row.evidence_refs = ["browser"]
            row.interaction = observation(["image:0:0", "image:1:0"])
            if questions:
                assert any("presentation_revisions" in criterion["statement"]
                           for criterion in context["prototype_review_basis"]["criteria"])
        return value

    async def browser(directory, output, actions):
        renders.append(directory)
        rows = prototype_rows(directory, actions, engine.artifacts)
        for row in rows:
            row["interaction_trace"] = [dict(focus=None, scroll=[0, 0], matches=1,
                                              bounds=[0, 0, 42, 30], after=i) for i in (0, 4)]
        return rows

    async def answer(question):
        questions.append(question["id"])
        if len(questions) == 3:
            with PrototypeGallery(engine) as gallery:
                gallery.root = tmp_path
                assert "Story on the left" in gallery.reference_details(store.get(rid, "prototype/pending"))
        return ["2", FEEDBACK, "1"][len(questions) - 1]

    monkeypatch.setattr(author, "invoke", respond)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", browser)
    monkeypatch.setattr(engine, "question_handler", answer)
    await run(case)
    assert calls == [SELECT, CHOOSE, "prototype", "prototype_review", SELECT, "prototype", "prototype_review"]
    assert len(set(renders)) == 2 and len(questions) == 3
    assert store.get(rid, "prototype_approval")["human"]["question_id"] == questions[-1]


def test_revision_binds_feedback_and_parent_document_without_borrowing_automatic_history():
    variant = dict(name="A3", parent="A2", question="q", feedback_question="reply", feedback="Split form")
    previous = dict(document_refs=[{"seal": {"hash": "original"}}], browser_actions=[
        dict(route="/create", action="expect_visible", selector="form", value="interaction:i2")])
    contracts = {"prototype_version": digest(variant)}
    context = dict(previous_prototype=previous, prototype_version=variant, controller_prototype_output=True,
                   workspace_authoring=dict(purpose="prototype", contracts=contracts))
    legacy, actions = prototype_actions.guide(context, None)
    assert actions is None and "patch" not in legacy
    contracts["prototype_action_parent"] = digest(previous)
    context["ui_design"] = {"study": {"presentation_revisions": [
        {"feedback_question": "reply", "affected": {"i2": {}}}]}}
    guide, actions = prototype_actions.guide(context, None)
    assert guide["patch"]["candidate_seal"] == {"hash": "original"}
    assert guide["patch"]["suggested_indexes_to_inspect"] == [0]
    assert prototype_actions.expand({"browser_actions": {"mode": "reuse"}}, actions)["browser_actions"] == (
        previous["browser_actions"])
    for changed in ({"prototype_answer": ["new"]}, {"controller_prototype_reentry": {"status": "historical_reentry"}},
                    {"previous_prototype": dict(previous, browser_actions=[])},
                    {"prototype_version": dict(variant, feedback="New feedback")}):
        with pytest.raises(StateConflict):
            prototype_actions.wire_schema(strict_schema(DocumentMetadata), context | changed, guide, None)


def test_image_references_are_bound_to_actual_rows_and_tiles_before_review():
    context = scheduled_context()
    basis = context["prototype_review_basis"]
    basis["criteria"].append({"id": "interaction:i1", "origin": "controller_stage"})
    basis["reference_ids"] = ["r1"]
    keys = ["image:73:0", "image:73:3", "image:81:0", "image:81:1"]
    basis["visual_evidence"] = {k: {} for k in reversed(keys)}
    slots = prototype_review_slots.contract(context)
    assert slots["observations"]["image_ids"] == keys
    schema = prototype_review_slots.provider_schema(strict_schema(PrototypeReview), slots)
    prototype_review_slots.verdict_schema(schema, context, slots=slots)
    Draft202012Validator.check_schema(schema)
    definitions = schema["$defs"]
    interaction = definitions["InteractionCoverage"]["properties"]["interaction"]["anyOf"][0]
    consistency = schema["properties"]["visual_assessment"]["properties"]["consistency"]["anyOf"][0]
    for row in (interaction, consistency, definitions["VisualAssessment"]):
        validator = Draft202012Validator({"$defs": definitions, **row["properties"]["image_refs"]})
        assert validator.is_valid(keys) and validator.is_valid([])
        assert not validator.is_valid(["image:81:3"])
        assert not validator.is_valid(["image:73:4"])
    legacy = prototype_review_slots.contract(context, image_ids=False)
    old = prototype_review_slots.provider_schema(strict_schema(PrototypeReview), legacy)
    assert "PrototypeImageID" not in old["$defs"] and "image_ids" not in legacy["observations"]
    changed = deepcopy(context)
    del changed["prototype_review_basis"]["visual_evidence"]["image:73:3"]
    assert prototype_review_slots.contract(changed) != slots


async def test_ignored_image_restriction_retains_valid_answers_and_rechecks_only_consistency(product, monkeypatch):
    engine, original, alias, kind, _ = product
    store, rid = engine.store, original.run
    work = engine.workspaces.allocate(rid, "integration", original.base)
    spec = IntakeResult(summary="UI", document="Show the fixture", frontend=True, requirements=[
        Requirement(id="FR-01", description="Form", acceptance=["Show the fixture"])])
    assessment = {**spec.model_dump(), "acceptance_schedule": [
        dict(key="form", requirement_id="FR-01", acceptance_index=0, behavior="Show the fixture",
             source_ref="specification", quote="Show the fixture", owner="prototype", due="prototype", evidence="source")]}
    store.checkpoints(rid, {"baseline": original.base, "clarify": assessment})
    anchor = '    if positions := context.get("prototype_review_slots"):'
    script = offline._PROTOTYPE_RESPONSE.replace(anchor, '''
    catalog = context["prototype_review_slots"]["observations"]["image_ids"]
    assert catalog == ["image:0:0", "image:1:0"]
    if not supplemental:
        assert result["visual_assessment"][-1]["dimension"] == "consistency"
        result["visual_assessment"][-1]["image_refs"] = ["image:1:4"]
    else:
        assert supplemental["pending_dimensions"] == ["consistency"]
        assert supplemental["retained_items"] and not supplemental["pending_criterion_ids"]
''' + anchor)
    monkeypatch.setattr(offline, "_PROTOTYPE_RESPONSE", script)
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype-tiles")
    renders = []

    async def ensure(*args):
        pass

    async def observe(directory, output, actions):
        renders.append(directory)
        return prototype_rows(directory, actions, engine.artifacts)

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", observe)
    with controller_lock(store.root):
        await engine._prepare_prototype(rid, work, spec, assessment, {}, spec.document,
                                        frozen_design_candidates=[], defer_human=True)
    assert [e["data"]["code"] for e in store.events(rid) if e["kind"] == "prototype.review_invalid"] == [
        "unknown_visual_observation"]
    assert len(renders) == 1 and store.get(rid, "prototype/pending")["review"]["approved"]
    assert not store.get(rid, "prototype_approval")
