"""Split interaction and execution obligations keep the rejected prototype and its real evidence."""
from copy import deepcopy

import pytest
from browser_fixtures import prototype_rows
from prototype_review_fixtures import prototype_verdict
from test_candidate_intake import publish, setup
from test_ui_comparison import block

from auto_agents_2 import prototype_simulation as simulation
from auto_agents_2 import repair_history as history
from auto_agents_2.authoring import author_instructions
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.engine import Replan
from auto_agents_2.errors import RecoveryPathExhausted, RecoveryStopped
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import BrowserAction
from auto_agents_2.prompts import PromptCompiler
from auto_agents_2.prototype_contract import SIMULATION_AUTHOR, SIMULATION_REVIEW
from auto_agents_2.prototype_review import PrototypeFinding
from auto_agents_2.prototype_trials import distinctions
from auto_agents_2.util import digest
from auto_agents_2.workspace import git

CLAUSE = "clause:" + digest(["R1", "editing"])
PAGE = '<input id="edit"><p>Preview</p><script>function classify(text) {return text.includes("ready")}</script>'


def proposal(context, schema, number):
    topic, old = next(iter(context["previous"].items()))
    fact, = context["current"][topic]
    earlier = old["observations"][-1]
    scoped = schema is history.InteractionAssessment
    return schema(comparison_hash=context["comparison_hash"], action="prototype", prerequisite="in_scope",
        comparisons=[dict(current_id=fact["id"], previous_id=earlier["id"], relationship="shared_cause",
            cause="Approximate service decisions in the submit handler", location=fact["location"],
            previous_method="Parse a phrase", next_method="Model finite service responses" if scoped else f"Parse phrase {number}",
            original_case="Blocked edit", sibling_case="Unknown input stays editable", counterexample="Approved revision",
            expected="Only the confirmed supported revision resumes", current_fact=fact["observation"],
            previous_fact=earlier["observation"], target="criterion/" + CLAUSE, previous_target="criterion/" + CLAUSE,
            strategy="isolate_simulation" if scoped else "change_rule", change_supported=True,
            previous_strategy="change_rule" if number > 2 else "change_data_flow",
            **({"boundary": dict(kind="simulated_processing", prototype_quote="local simulation",
                 execution_key="value", source_quote='text.includes("ready")', scenario="editing",
                 reason="Exercise both form outcomes now. Classification accuracy is verified in execution.")}
               if scoped else {}))])


async def workflow(tmp_path, monkeypatch):
    engine, rid, work, context, agent = setup(tmp_path)
    store = engine.store
    store.update(rid, ui_comparison_version=1)
    store.checkpoint(rid, "baseline", git(work, "rev-parse", "HEAD"))
    original = agent.invoke
    calls, generations = [], []

    async def respond(stage, inputs, schema, workspace, run, operation, fresh=False, *, access):
        if stage in {"clarify", "coverage_review"}:
            answer = await original(stage, inputs, schema, workspace, run, operation, fresh, access=access)
            if stage == "clarify":
                answer.acceptance_schedule.append(answer.acceptance_schedule[0].model_copy(update={
                    "key": "editing", "behavior": "Confirm revisions with local simulation",
                    "owner": "prototype", "due": "prototype", "evidence": "interaction"}))
            return answer
        if stage == "prototype":
            generations.append(workspace)
            if len(generations) == 4:
                requested = inputs["controller_prototype_simulation"]
                method = inputs["feedback"]["repair_assessment"]
                assert requested["issues"] == [method["comparisons"][0]["current_id"]]
                assert "finite local service model" in requested["instruction"]
                assert inputs["workspace_authoring"]["repair_basis"] == digest(method)
            else:
                assert "controller_prototype_simulation" not in inputs
            scenario = dict(id="editing", route="/index.html", requirements=["R1"], fixture="Edit", fixture_actions=[1])
            for path, body in {"DESIGN.md": "# Fixture", "design/prototypes/index.html": PAGE,
                               "docs/aa2/prototype.md": block("aa2-ui-scenarios", [scenario])}.items():
                (workspace / path).parent.mkdir(parents=True, exist_ok=True)
                (workspace / path).write_text(body)
            attempt = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            store.checkpoint(run, "candidate-cleanup/" + attempt, {"version": 1, "status": "cleaned",
                "attempt": attempt, "supervisor": "fixture", "lease": access.lease})
            response = dict(summary="Editing", browser_actions=[
                BrowserAction(route="/index.html", action="fill", selector="#edit", value="ready"),
                BrowserAction(route="/index.html", action="expect_text", selector="p", value="Preview")])
            if basis := inputs["workspace_authoring"].get("repair_basis"):
                response["repair_account"] = dict(basis_hash=basis, trigger="Edited text", cause_and_evidence="Classifier",
                    affected_scope="Edit", change="Update recognition", original_case="Edit", related_case="Confirm",
                    counterexample="Reject", expected_observation="Blocked until confirmed")
            return schema(**response)
        if stage == "review":
            issue = PrototypeFinding(criterion_id=CLAUSE, kind="defect", owner="prototype", requested_capability="none",
                severity="major", location="design/prototypes/index.html:1 classify",
                description="Unresolved input can be accepted", evidence="Inferred from another variant",
                resolution="Add one more phrase", observation=f"image:0:0 image:1:0 control {len(generations)}",
                evidence_refs=["candidate", "browser"])
            return prototype_verdict(inputs, approved=False, findings=[issue])
        assert stage == "recovery_diagnosis" and access.mode == "read_only"
        with store.connect() as db:
            def get(key):
                return store.checkpoint_get_db(db, rid, key)
            assert history.ticket(store, db, get, {}, stage, inputs, schema, run, operation, access,
                                  get("workspace-candidate/" + access.candidate.id))
        calls.append((operation, deepcopy(inputs)))
        return proposal(inputs, schema, len(generations))

    async def ensure(*args):
        pass

    async def render(directory, output, actions):
        rows = prototype_rows(directory, actions, engine.artifacts)
        for row in rows:
            sha = row["image_artifact"]["hash"]
            row.update(viewport_height=900 if row["viewport"] == 1440 else 844,
                       screenshot=str(engine.artifacts.root / sha[:2] / sha))
        return rows

    monkeypatch.setattr(agent, "invoke", respond)
    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", render)
    metadata = await engine._candidate_intake(rid, work, context)
    review = await engine._candidate_intake_review(rid, metadata, context, 0)
    publish(engine, rid, metadata, review)
    engine._handoff_intake(rid, work, metadata)

    async def reject():
        request = {"feedback": store.get(rid, "replan_feedback")}
        with pytest.raises(Replan) as stopped:
            await engine._prepare_prototype(rid, work, metadata, metadata.model_dump(), request, "Edit",
                                            frozen_design_candidates=[], defer_human=True)
        assert stopped.value.repair_review
        engine._controller_replan(rid, stopped.value)

    return engine, rid, calls, reject


async def test_stopped_variant_uses_new_evidence_once_without_resetting_old_trials(tmp_path, monkeypatch):
    engine, run, calls, reject = await workflow(tmp_path, monkeypatch)
    store = engine.store
    with monkeypatch.context() as legacy:
        legacy.setattr(simulation, "evidence", lambda *args: None)
        for _ in range(2):
            await reject()
            await engine._resume_replan(run)
        await reject()
        with pytest.raises(RecoveryStopped):
            await engine._resume_replan(run)
    pending = store.get(run, "replanning/pending")
    old = store.get(run, "invocation/" + calls[-1][0])
    old_phase = store.get(run, "prototype/pending")
    assert len(calls) == 2
    with monkeypatch.context() as interrupted:
        def crash(*args, **kwargs):
            raise RuntimeError("after diagnosis")
        interrupted.setattr(store, "apply_decision", crash)
        with pytest.raises(RuntimeError, match="after diagnosis"):
            await engine._resume_replan(run)
    assert store.get(run, "replanning/pending") == pending
    await engine._resume_replan(run)
    assert len(calls) == 3 and store.get(run, "invocation/" + calls[1][0]) == old
    operation, request = calls[-1]
    assert store.get(run, operation)["version"] == simulation.PROTOCOL
    assert request["occupied_method"] == old["result"]
    scope, = request["prototype_interactions"].values()
    assert scope["source_excerpt"] == PAGE and scope["controls"]["editing"]["executed"][0]["value"] == "ready"
    assert scope["later"]["value"]["due"] == "verify"
    archived = store.get(run, "recovery/gate-history/2")
    assert archived["checkpoints"]["prototype/pending"] == old_phase
    assert store.get(run, "replan_feedback")["repair_assessment"]["comparisons"][0]["strategy"] == "isolate_simulation"
    assert not store.get(run, "prototype_approval") and not store.get(run, "replanning/pending")
    assert store.run(run)["data"]["replans"] == 3
    await reject()
    with pytest.raises(RecoveryStopped):
        await engine._resume_replan(run)
    assert store.run(run)["data"]["replans"] == 3 and not store.get(run, "prototype_approval")


async def test_split_diagnosis_preserves_exact_scope_and_exercised_controls(tmp_path, monkeypatch):
    engine, run, calls, reject = await workflow(tmp_path, monkeypatch)
    await reject()
    await engine._resume_replan(run)
    await reject()
    pending = engine.store.get(run, "replanning/pending")
    old = engine.store.get(run, "prototype/pending")
    engine.store.checkpoint(run, "prototype/pending", {**old, "visuals": old["visuals"][:-1]})
    with pytest.raises(StateConflict):
        await engine._resume_replan(run)
    assert not calls and engine.store.get(run, "replanning/pending") == pending
    engine.store.checkpoint(run, "prototype/pending", old)
    await engine._resume_replan(run)
    (operation, request), = calls
    planner = ContextPlanner(engine.artifacts)
    view = planner.prepare("recovery_diagnosis", request, tmp_path, operation)
    assert simulation.INSTRUCTIONS in view.payload["instruction"]
    assert view.payload["prototype_interactions"] == request["prototype_interactions"]
    assert view.payload["prototype_requirement_source"] == request["prototype_requirement_source"]
    assert "occupied_method" not in request
    inputs = request["prototype_interactions"]
    result = proposal(request, history.InteractionAssessment, 2)
    simulation.validate(result, inputs)
    for field, value in (("execution_key", "editing"), ("scenario", "unseen"), ("source_quote", "invented"),
                         ("prototype_quote", "server logic"), ("kind", "required_interaction")):
        invalid = result.model_copy(deep=True)
        setattr(invalid.comparisons[0].boundary, field, value)
        with pytest.raises(RecoveryPathExhausted):
            simulation.validate(invalid, inputs)
    with pytest.raises(RecoveryPathExhausted):
        simulation.validate(result, {})
    # An ordinary interaction defect still uses the original diagnosis and repair checks.
    real = result.model_copy(deep=True)
    row, = real.comparisons
    row.strategy = "change_rule"
    row.boundary.kind = "required_interaction"
    row.boundary.execution_key = ""
    simulation.validate(real, inputs)
    history.validate(real, request)
    assert not simulation.author_repair(digest(real.model_dump()), {"repair_assessment": real.model_dump()})
    assert not simulation.author_repair("different", {"repair_assessment": result.model_dump()})
    assert not engine.store.get(run, "prototype_approval")


def test_author_and_reviewers_keep_the_simulated_service_separate():
    assert SIMULATION_AUTHOR in author_instructions("prototype", "prototype")
    assert SIMULATION_AUTHOR not in author_instructions("prototype", "visual_alternatives")
    compiler = PromptCompiler()
    for extra in ({}, {"prototype_review_slots": {"version": 1}}, {"prototype_review_completion": {"round": 1}}):
        prompt, _ = compiler.compile("review", {"review_kind": "prototype", **extra})
        assert SIMULATION_REVIEW in prompt


def test_new_verified_input_keeps_ordinary_trial_but_cannot_renew_simulation(tmp_path):
    from test_prototype_trials import case

    engine, run, failure, result, context, _ = case(tmp_path)
    observed, prior = context["current"], context["previous"]
    assert distinctions(engine, run, failure, result, observed, prior, {})
    assert not simulation.completed_trial(engine, run, failure, result, context, {})
    result.comparisons[0] = history.InteractionComparison.model_validate({
        **result.comparisons[0].model_dump(), "strategy": "isolate_simulation", "boundary": None})
    original = history.trial_keys(result, observed, prior)
    result.comparisons[0].next_method = "Try a different phrase"
    assert history.trial_keys(result, observed, prior) == original
