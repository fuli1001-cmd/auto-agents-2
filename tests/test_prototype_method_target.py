"""Target selection and strategy judgments have different authorities."""
from copy import deepcopy

import pytest
import test_prototype_simulation as fixture
from jsonschema import Draft202012Validator

from auto_agents_2 import prototype_simulation as simulation
from auto_agents_2 import repair_history as history
from auto_agents_2.errors import RecoveryPathExhausted, RecoveryStopped
from auto_agents_2.response_fields import frozen_fields


def test_single_clause_carries_both_targets_without_supplying_a_strategy():
    target = "criterion/" + fixture.CLAUSE
    old = dict(id="old", review="prior", clause=fixture.CLAUSE, observation="Previous control", location="Form")
    now = {**old, "id": "now", "review": "current", "observation": "Current control"}
    ctx = {"comparison_hash": "comparison", "allowed_actions": ["prototype"],
           "current": {"topic": [now]}, "prototype_interactions": {"now": {}},
           "previous": {"topic": {"observations": [old], "action": "prototype"}},
           "instruction": "Diagnose", "method_targets": {"topic": {target: "File location"}}}
    assert simulation.shared_target(ctx) == target
    legacy = frozen_fields(history.InteractionAssessment, ctx, 1)
    assert "previous_target" in legacy.schema["$defs"]["Answer_current_observations"]["properties"]
    request = simulation.target_request(ctx, target)
    fields = frozen_fields(history.InteractionAssessment, request, 1)
    result = fixture.proposal(request, history.InteractionAssessment, 2)
    wire = result.model_dump(exclude={"comparison_hash", "comparisons"})
    row = result.comparisons[0].model_dump(exclude={"current_id", "target", "previous_target"})
    wire["comparisons"] = {"o1": {**row, "previous_id": "p1"}}
    validator = Draft202012Validator(fields.schema)
    validator.validate(wire)
    assert fields.restore(deepcopy(wire)) == result.model_dump()
    wire["comparisons"]["o1"]["previous_target"] = "File location"
    assert not validator.is_valid(wire)
    old["clause"] = "clause:other"
    assert simulation.shared_target(ctx) is None
    old["clause"] = fixture.CLAUSE
    ctx["method_targets"]["topic"]["criterion/other"] = "More than one target"
    assert simulation.shared_target(ctx) is None


@pytest.mark.parametrize("case", ["correct", "same-strategy", "relabel", "unknown"])
async def test_only_verified_location_mismatch_can_get_one_bound_diagnosis(tmp_path, monkeypatch, case):
    engine, run, calls, reject = await fixture.workflow(tmp_path, monkeypatch)
    store = engine.store
    await reject()
    await engine._resume_replan(run)
    await reject()
    pending = store.get(run, "replanning/pending")
    proposal = fixture.proposal

    def respond(ctx, schema, number):
        result = proposal(ctx, schema, number)
        row, = result.comparisons
        if "prototype_method_target" not in ctx:
            prior, = ctx["previous"].values()
            row.previous_target = "unknown" if case == "unknown" else prior["observations"][0]["location"]
            if case == "same-strategy":
                row.previous_strategy = row.strategy
        elif case == "same-strategy":
            row.previous_strategy = row.strategy
        elif case == "relabel":
            row.previous_strategy = "change_source"
        return result

    monkeypatch.setattr(fixture, "proposal", respond)
    with monkeypatch.context() as old:
        old.setattr(simulation, "shared_target", lambda _: None)
        with pytest.raises(RecoveryStopped):
            await engine._resume_replan(run)
    (operation, _), = calls
    saved = store.get(run, "invocation/" + operation)
    if case == "correct":
        with monkeypatch.context() as paused:
            def interrupt(*args, **kwargs):
                raise RuntimeError("before permit")
            paused.setattr(store, "apply_decision", interrupt)
            with pytest.raises(RuntimeError, match="before permit"):
                await engine._resume_replan(run)
        assert store.get(run, "replanning/pending") == pending
        await engine._resume_replan(run)
        assert store.get(run, "replanning/pending") is None
    else:
        for _ in range(2):
            with pytest.raises((RecoveryStopped, RecoveryPathExhausted)):
                await engine._resume_replan(run)
        assert store.get(run, "replanning/pending") == pending
    assert len(calls) == (1 if case == "unknown" else 2)
    if len(calls) == 2:
        new, request = calls[-1]
        assert request["rejected_method"] == saved["result"]
        assert store.get(run, new)["version"] == simulation.TARGET_PROTOCOL
        assert request["prototype_method_target"] == "criterion/" + fixture.CLAUSE
        assert "invocation/" + operation in store.get(run, new)["guards"]
    assert store.get(run, "invocation/" + operation) == saved
    assert not store.get(run, "prototype_approval")
