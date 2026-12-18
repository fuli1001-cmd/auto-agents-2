"""Replay source attribution failures at the study and recovery boundaries."""
from copy import deepcopy

import pytest
from test_clause_recovery import intake
from test_context_plan import planner as planner
from test_design_direction import nomination
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source

from auto_agents_2 import interaction_catalog, interaction_design, repair_history, visual_study_recovery
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.engine import Replan
from auto_agents_2.errors import InvalidStructuredResponse
from auto_agents_2.faults import HumanIntervention, StateConflict
from auto_agents_2.visual_study import CHOOSE, DRAW, PAIR, SELECT, prepare_study
from auto_agents_2.workspace import git


@pytest.mark.parametrize("purpose", [SELECT, CHOOSE, DRAW, PAIR, "visual_comparison", "repair"])
def test_study_instructions_survive_context_selection(planner, tmp_path, purpose):
    request = {"instruction": "Use only the supplied identifiers."}
    operation = "ui_design/study/fixture"
    if purpose == "visual_comparison":
        stage = "review"
        request["study_views"] = [{"page": "a.html"}]
        operation += "/draw/0/compare"
    elif purpose == "repair":
        stage = "recovery_diagnosis"
        request["method_protocol"] = repair_history.METHOD_PROTOCOL
    else:
        stage = "prototype"
        request["workspace_authoring"] = {"purpose": purpose}
    view = planner.prepare(stage, request, tmp_path, operation)
    assert view.payload["instruction"] == request["instruction"]
    assert "instruction" not in planner.prepare("review", {"instruction": "unrelated"}, tmp_path).payload


def test_exact_origin_pairs_and_guide_names():
    origins = {"user:original": "在原位确认。", "requirement:R1": "使用同一表单。"}
    item = interaction_design.Task(scenario="创建", origin="requirement:R1", prescribed_quote="在原位确认。",
                                   constraint="创建并确认")
    missing = item.model_copy(update={"scenario": "修改", "origin": "unknown", "prescribed_quote": "确认！"})
    proposal = nomination(interaction_tasks=[item, missing])
    with pytest.raises(InvalidStructuredResponse) as rejected:
        interaction_design.validate_tasks(proposal, origins)
    assert "task 1 quote_mismatch (exact matches: user:original)" in str(rejected.value)
    assert "task 2 unknown_origin (exact matches: none)" in str(rejected.value)
    assert proposal.interaction_tasks[0].origin == "requirement:R1"
    item.origin = "user:original"
    interaction_design.validate_tasks(nomination(interaction_tasks=[item]), origins)
    catalog = interaction_catalog.snapshot()
    assert interaction_catalog.resolve(catalog, ["create"]) == interaction_catalog.resolve(catalog, ["catalog:create"])
    for refs in (["catalog:create", "create"], ["not-a-source"]):
        with pytest.raises(InvalidStructuredResponse):
            interaction_catalog.resolve(catalog, refs)


def test_combined_trial_and_source_errors(planner):
    task = interaction_design.Task(scenario="编辑", origin="user:original", prescribed_quote="在原位确认。",
                                   constraint="原位确认")
    choice = interaction_design.Choice(
        options=[dict(desktop=d, mobile=d, tradeoff="成本") for d in ("弹窗", "侧栏")],
        evidence=[dict(source="user:original", quote="A long enough quotation", applicability="例")],
        rationale="判断", gap="", verification=["检查"], trial=True)
    with pytest.raises(InvalidStructuredResponse) as rejected:
        interaction_design.bind_choices(planner.artifacts, [task] * 2, [choice] * 2, {})
    message = str(rejected.value)
    assert "at most one trial" in message
    for key in ("i1", "i2"):
        assert f"{key}: prescribed pattern" in message and f"{key} citation" in message


@pytest.mark.parametrize("mode", ["fresh", "legacy", "drift"])
async def test_diagnosis_reads_exact_study_and_resumes_without_replaying_author(tmp_path, monkeypatch, mode):
    engine, rid, work, spec = await intake(tmp_path, monkeypatch)
    store = engine.store
    base = git(work, "rev-parse", "HEAD")
    original = engine.artifacts.read(store.get(rid, "capture")["artifact"])
    calls, diagnoses = [], []

    async def invoke(stage, context, schema, workspace, run_id, operation, fresh=False, *, access):
        if stage == "prototype":
            assert access.purpose == SELECT
            calls.append(operation)
            writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            store.checkpoint(rid, "candidate-cleanup/" + writer, {
                "version": 1, "status": "cleaned", "attempt": writer,
                "supervisor": "study-fixture", "lease": access.lease})
            assert context["interaction_origin_texts"]["requirement:R1"] == "required behavior\nvalue is seven"
            assert context["interaction_origin_texts"]["user:original"] == original
            if "/correction/" in operation:
                assert "unknown catalog document" in context["correction"]
                assert "quote_mismatch" in context["correction"]
            return nomination(catalog_urls=[] if "/correction/" in operation else ["https://example.test/unknown"],
                interaction_tasks=[dict(scenario="create", constraint="check", origin="requirement:R1",
                                        prescribed_quote=original[:80])])
        assert stage == "recovery_diagnosis" and access.mode == "read_only"
        diagnoses.append(operation)
        with store.connect() as db:
            def get(name):
                return store.checkpoint_get_db(db, rid, name)
            assert repair_history.ticket(store, db, get, {}, stage, context, schema, rid, operation, access,
                                         get("workspace-candidate/" + access.candidate.id))
        topic, prior = next(iter(context["previous"].items()))
        evidence = context.get("visual_study_evidence")
        if evidence:
            for which in ("previous", "current"):
                item = evidence[which]
                assert item["origin_checks"][0]["matching_origins"] == ["user:original"]
                assert item["interaction_origin_texts"]["user:original"] == original
                assert item["rejected_proposal"]["interaction_tasks"][0]["origin"] == "requirement:R1"
            assert evidence["previous"]["operation"] != evidence["current"]["operation"]
            view = ContextPlanner(engine.artifacts).prepare(stage, context, workspace, operation)
            assert view.payload["visual_study_evidence"]["current"]["origin_checks"]
        return schema(comparison_hash=context["comparison_hash"], action="prototype",
            prerequisite="in_scope" if evidence else "missing_evidence", comparisons=[{
                "current_id": context["current"][topic][0]["id"], "previous_id": prior["observations"][0]["id"],
                "relationship": "shared_cause", "cause": "Mixed source IDs", "location": "interaction_tasks[0]",
                "previous_method": "Recreate a response", "next_method": "Pair quotes with exact scoped text",
                "original_case": "User text", "sibling_case": "Accepted FR", "counterexample": "Cross citation",
                "expected": "Mismatched quote fails", "current_fact": "replanning/pending",
                "previous_fact": "replanning/pending", "strategy": "change_data_flow",
                "previous_strategy": "complete_response", "change_supported": bool(evidence),
                "target": "input/replanning/pending", "previous_target": "input/replanning/pending"}])

    monkeypatch.setattr(engine.agent, "invoke", invoke)
    for n in range(2):
        request = {"feedback": store.get(rid, "replan_feedback")}
        with pytest.raises(Replan) as caught:
            await prepare_study(engine, rid, work, base, spec, request, engine.config.load())
        if mode == "legacy":
            caught.value.study_rejection = None
            caught.value.reason = "Use a supplied interaction origin and quote its exact pattern constraint"
        engine._controller_replan(rid, caught.value)
        if n == 0:
            await engine._resume_replan(rid)
    current = store.get(rid, "replanning/pending")
    assert len(calls) == 4
    if mode == "legacy":
        with monkeypatch.context() as previous:
            previous.setattr(visual_study_recovery, "diagnosis_evidence", lambda *_: None)
            with pytest.raises(HumanIntervention):
                await engine._resume_replan(rid)
        old = store.get(rid, "invocation/" + diagnoses[0])
        assert old["result"]["prerequisite"] == "missing_evidence"
    if mode == "drift":
        key = current["study_rejection"]["operation"] + "/owner"
        owner = deepcopy(store.get(rid, key))
        owner["request"]["interaction_origins"].clear()
        store.checkpoint(rid, key, owner)
        with pytest.raises(StateConflict):
            await engine._resume_replan(rid)
        assert not diagnoses and store.get(rid, "replanning/pending") == current
        return

    with monkeypatch.context() as interrupted:
        def crash(*args, **kwargs):
            raise RuntimeError("after diagnosis")
        interrupted.setattr(store, "apply_decision", crash)
        with pytest.raises(RuntimeError, match="after diagnosis"):
            await engine._resume_replan(rid)
    await engine._resume_replan(rid)
    assert len(calls) == 4 and len(diagnoses) == (2 if mode == "legacy" else 1)
    assert store.get(rid, diagnoses[-1])["version"] == visual_study_recovery.PROTOCOL
    if mode == "legacy":
        assert store.get(rid, "invocation/" + diagnoses[0]) == old
    assert not store.get(rid, "replanning/pending") and not store.get(rid, "prototype_approval")
    assert store.get(rid, "replan_feedback")["stage"] == "prototype"


@pytest.mark.parametrize("phase", [SELECT, CHOOSE])
async def test_native_study_prompt_contains_the_controller_contract(product, monkeypatch, phase):
    import json

    import test_ordinary_dispatch as offline
    from test_design_direction import decision

    from auto_agents_2.ordinary_managed_launch import controller_lock
    from auto_agents_2.visual_study import _author

    engine, project, alias, kind, _ = product
    request = {"instruction": "Inspect this task with exact source attribution."}
    response = nomination() if phase == SELECT else decision()
    if phase == SELECT:
        request["interaction_origin_texts"] = {"requirement:R1": "Keep the exact user action."}
    script = offline._INERT_PROCESS.replace('if "controller_answer_positions" in globals()', '''
assert context["instruction"] == "Inspect this task with exact source attribution."
if context["workspace_authoring"]["purpose"] == "visual_nomination":
    assert context["interaction_origin_texts"]["requirement:R1"] == "Keep the exact user action."
if "controller_answer_positions" in globals()''')
    monkeypatch.setattr(offline, "_INERT_PROCESS", script)
    offline.fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(response.model_dump()), case="visual-study")
    with controller_lock(engine.store.root):
        out = await _author(engine, project.run, project.base, "ui_design/study/fixture/" + phase, phase,
                            ["design/prototypes/aa2-study/test.md"], request)
    assert out.metadata == response
