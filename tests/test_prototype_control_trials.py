"""A non-form interaction can collide with a different issue on the same prototype clause."""
from copy import deepcopy

import pytest
from prototype_review_fixtures import prototype_verdict
from test_prototype_simulation import CLAUSE, workflow
from test_ui_comparison import block

from auto_agents_2 import prototype_trials as trials
from auto_agents_2 import repair_history as repairs
from auto_agents_2.errors import RecoveryStopped
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import BrowserAction
from auto_agents_2.prototype_review import PrototypeFinding
from auto_agents_2.recovery import FailureRecord
from auto_agents_2.util import digest

PAGE = """<button id="delete">Remove</button>
<style>.notice { position:fixed }</style>
<button id="open">Details</button>
<button id="return">Back</button>
<script>function pageData() { return selectedPage; }</script>"""
TARGET = "criterion/" + CLAUSE
METHODS = ["", "Open menu", "Reserve notification space", "Focus after rendering", "Select page before rendering"]


async def stopped_workflow(tmp_path, monkeypatch):
    engine, rid, calls, reject = await workflow(tmp_path, monkeypatch)
    store = engine.store
    generation = 0

    async def respond(stage, inputs, schema, workspace, run, operation, fresh=False, *, access):
        nonlocal generation
        if stage == "prototype":
            generation += 1
            actions, declarations = [], []
            for name, sequence in [
                ("cleanup", [("click", "#delete", ""), ("expect_text", "p", "Removed")]),
                ("reading", [("click", "#open", ""), ("expect_text", "p", "Details"),
                             ("click", "#return", ""), ("expect_text", "p", "List")]),
            ]:
                route = "/index.html" + ("" if name == "cleanup" else "?read")
                indexes = []
                for verb, selector, text in sequence:
                    if text:
                        indexes.append(len(actions))
                    actions.append(BrowserAction(route=route, action=verb, selector=selector, value=text))
                declarations.append(dict(id=name, route=route, fixture=name, requirements=["R1"],
                                         fixture_actions=indexes))
            for path, body in {"DESIGN.md": "# List", "design/prototypes/index.html": PAGE,
                               "docs/aa2/prototype.md": block("aa2-ui-scenarios", declarations)}.items():
                (workspace / path).parent.mkdir(parents=True, exist_ok=True)
                (workspace / path).write_text(body)
            writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            store.checkpoint(run, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                "attempt": writer, "supervisor": "fixture", "lease": access.lease})
            result = dict(summary="List", browser_actions=actions)
            if basis := inputs["workspace_authoring"].get("repair_basis"):
                result["repair_account"] = dict(basis_hash=basis, trigger="Delete", cause_and_evidence="Review",
                    affected_scope="List", change="Adjust", original_case="Remove", related_case="Read",
                    counterexample="Last page", expected_observation="Restore focus")
            return schema(**result)
        reading = generation >= 3
        if stage == "review":
            pair = "image:2:0 image:3:0" if reading else "image:0:0 image:1:0"
            issue = PrototypeFinding(criterion_id=CLAUSE, kind="defect", owner="prototype",
                requested_capability="none", severity="major",
                location="design/prototypes/index.html:" + ("5" if reading else "2"),
                description=METHODS[generation], evidence="Verified control and source-only counterexample",
                resolution="Fix list", observation=f"{pair} review {generation}", evidence_refs=["candidate", "browser"])
            return prototype_verdict(inputs, approved=False, findings=[issue])
        assert stage == "recovery_diagnosis" and schema is repairs.InteractionAssessment
        calls.append((operation, deepcopy(inputs)))
        topic, old = next(iter(inputs["previous"].items()))
        fact, = inputs["current"][topic]
        earlier = old["observations"][-1]
        return schema(comparison_hash=inputs["comparison_hash"], action="prototype", prerequisite="in_scope",
            comparisons=[dict(current_id=fact["id"], previous_id=earlier["id"],
                relationship="shared_cause" if generation == 4 else "distinct_cause",
                cause="List state", location=fact["location"], previous_method=METHODS[generation-1],
                next_method=METHODS[generation], original_case="List", sibling_case="Reading",
                counterexample="Changed page", expected="Focus restored",
                strategy="change_source" if generation == 3 else "change_data_flow",
                previous_strategy="change_data_flow" if generation == 3 else "change_source",
                current_fact=fact["observation"], previous_fact=earlier["observation"],
                target=TARGET, previous_target=TARGET, change_supported=True,
                boundary=dict(kind="required_interaction", prototype_quote="Confirm revisions",
                              source_quote=PAGE.splitlines()[4 if reading else 1], execution_key="",
                              scenario="reading" if reading else "cleanup", reason="Interaction due now"))])

    monkeypatch.setattr(engine.agent, "invoke", respond)
    for _ in range(3):
        await reject()
        await engine._resume_replan(rid)
    await reject()
    with monkeypatch.context() as legacy:
        legacy.setattr(trials, "_other_control", lambda *_: None)
        with pytest.raises(RecoveryStopped) as stop:
            await engine._resume_replan(rid)
        assert all(method in str(stop.value) for method in METHODS[2:])
    return engine, rid, calls


async def test_control_repair_resumes_frozen_diagnosis_and_spends_a_separate_trial_once(tmp_path, monkeypatch):
    engine, rid, calls = await stopped_workflow(tmp_path, monkeypatch)
    store = engine.store

    def get(key):
        return store.get(rid, key)

    operation, context = calls[-1]
    saved = get("invocation/" + operation)
    failure = FailureRecord.model_validate(context["failure"])
    assessment = repairs.InteractionAssessment.model_validate(saved["result"])
    observed, prior = context["current"], context["previous"]
    coarse, = repairs.trial_keys(assessment, observed, prior)
    owner = get(coarse)
    assert get("repair/method/" + owner)["comparisons"][0]["next_method"] == METHODS[2]

    def separate(result, previous=prior):
        return trials.distinctions(engine, rid, failure, result, observed, previous, {})

    distinction = separate(assessment)
    key, = repairs.trial_keys(assessment, observed, prior, separate=distinction)
    assert key != coarse and get(key) is None
    altered = deepcopy(assessment)
    altered.comparisons[0].next_method = "Other wording"
    assert separate(altered) == distinction
    for field, value in (("source_quote", ".notice"), ("scenario", "cleanup"), ("kind", "simulated_processing")):
        altered = deepcopy(assessment)
        setattr(altered.comparisons[0].boundary, field, value)
        assert not separate(altered)
    altered = deepcopy(assessment)
    altered.comparisons[0].current_fact = "image:2:0"
    assert not separate(altered)
    unrelated = deepcopy(prior)
    attempt, = unrelated.values()
    earlier = next(item for item in attempt["observations"] if item["id"] == assessment.comparisons[0].previous_id)
    earlier["lineage"] = get("repair/method/" + owner)["comparisons"][0]["current_id"]
    assert not separate(assessment, unrelated)
    altered = deepcopy(assessment)
    altered.comparisons[0].previous_strategy = "change_rule"
    assert not separate(altered)
    pending = get("prototype/pending")
    current = trials.verified_cases(engine, pending, get("authority/prototype-reviews/" + digest(pending["review"])))
    old = get("recovery/gate-history/1")["checkpoints"]["prototype/pending"]
    historical = trials.verified_cases(engine, old, get("authority/prototype-reviews/" + digest(old["review"])))
    method = get("repair/method/" + owner)
    prior_attempt, = prior.values()

    def distinct(control):
        return trials._other_control(engine, assessment.comparisons[0], owner, method, prior_attempt,
                                     historical, control, get)

    original = distinct(current)
    assert original
    renamed = deepcopy(current)
    for step in renamed.actions:
        step["selector"] = "#another"
    assert distinct(renamed) == original
    mixed = deepcopy(current)
    next(iter(mixed.findings.values()))["evidence"] += " image:0:0"
    assert not distinct(mixed)
    for index, field, value in [(2, "action", "fill"), (3, "value", "Different state"),
                                (4, "action", "check"), (5, "value", "Details")]:
        changed = deepcopy(current)
        changed.actions[index][field] = value
        assert not distinct(changed)
    invalid = deepcopy(current)
    invalid.scenarios[1]["views"][1]["image_artifact"]["bytes"] += 1
    with pytest.raises(StateConflict):
        distinct(invalid)
    with monkeypatch.context() as spent:
        read = store.get
        spent.setattr(store, "get", lambda run, name, *args: owner if name == key else read(run, name, *args))
        with pytest.raises(RecoveryStopped, match="已有尝试记录"):
            await engine._resume_replan(rid)
    assert store.run(rid)["data"]["replans"] == 3
    with monkeypatch.context() as crash:
        def interrupt(*args, **kw):
            raise RuntimeError("before permit")
        crash.setattr(store, "apply_decision", interrupt)
        with pytest.raises(RuntimeError, match="before permit"):
            await engine._resume_replan(rid)
    assert get("prototype/pending") == pending and get(key) is None
    await engine._resume_replan(rid)
    assert len(calls) == 3 and get("invocation/" + operation) == saved
    assert get(coarse) == owner and get(key) != owner
    assert get(get(key))["method_trial"]["keys"] == [key]
    assert get("recovery/gate-history/3")["checkpoints"]["prototype/pending"] == pending
    assert get("replan_feedback")["repair_assessment"] == assessment.model_dump()
    assert store.run(rid)["data"]["replans"] == 4 and not get("prototype_approval")
