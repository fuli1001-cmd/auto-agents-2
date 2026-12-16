"""A new clause-level strategy trial requires a distinct observed form input."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from browser_fixtures import PNG
from prototype_review_fixtures import prototype_verdict
from test_ui_comparison import block, rows

from auto_agents_2 import prototype_trials, repair_history
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.errors import RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.prototype_review import PrototypeFinding, review_basis
from auto_agents_2.recovery import FailureRecord
from auto_agents_2.recovery_notices import repair_notes
from auto_agents_2.store import Store
from auto_agents_2.ui_comparison import observed_reference
from auto_agents_2.util import digest

CLAUSE = {"requirement_id": "R1", "key": "edit", "acceptance_index": 0, "source_ref": "input",
          "quote": "Check the form", "behavior": "Edit", "owner": "prototype", "due": "prototype",
          "evidence": "interaction"}
CID = "clause:" + digest(["R1", "edit"])
TOPIC = digest(["gates", "prototype", "prototype", CID])
TARGET = "criterion/" + CID
OWNER = "recovery/permits/" + digest("original")


def rejected(engine, run, name, value, *, both=True):
    spec = {"requirements": [{"id": "R1", "description": "Check", "acceptance": ["Check the form"]}],
            "acceptance_schedule": [CLAUSE]}
    route = "/index.html?case=" + name
    actions = [dict(route=route, action="fill", selector="#input-" + name, value=value),
               dict(route=route, action="expect_text", selector="#result", value="Ready")]
    text = block("aa2-ui-scenarios", [{"id": name, "route": route, "requirements": ["R1"],
                                      "fixture": "Form", "fixture_actions": [1]}])
    document = {"document_refs": [engine.artifacts.put(text)], "browser_actions": actions}
    views = rows(route, actions)
    for view in views:
        view["image_artifact"] = engine.artifacts.put(PNG, "screenshot")
    identity = digest([digest(name), digest(actions)])
    source = {"status": "available", "raw_requirements": "Check the form"}
    basis = review_basis(source, spec, {"identity": identity}, views)
    issue = PrototypeFinding(criterion_id=CID, kind="defect", owner="prototype",
        requested_capability="none", severity="major", location="index.html", evidence="Inspect the form",
        description="Field accepts a placeholder", resolution="Validate visible content",
        observation="image:0:0" + (" image:1:0" if both else "") + " checked the form",
        evidence_refs=["candidate", "browser"])
    review = prototype_verdict({"prototype_review_basis": basis}, approved=False, findings=[issue]).model_dump()
    proof = {"basis": basis, "source": source, "source_identity": {}, "review": review}
    engine.store.checkpoint(run, "authority/prototype-reviews/" + digest(review), proof)
    candidate = {"id": name, "seal": digest(name)}
    binding = {"candidate": candidate, "seal": candidate["seal"]}
    report = {"source_hash": digest(name), "candidate": candidate, "actions_hash": digest(actions),
              "execution_binding": digest(binding), "results": views, "error": "", "version": 14}
    return {"review": review, "fingerprint": digest(name), "authority_sources": {}, "phase": "sealed",
            "browser_version": 14, "browser_started": binding, "candidate": candidate, "document": document,
            "ui_reference": observed_reference(text, actions, views, ["R1"], identity), "visuals": views,
            "report": engine.artifacts.put(report, "prototype-browser")}


def case(tmp_path, value="new input", *, both=True):
    store = Store(tmp_path)
    run = store.admit("Fixture", {})["id"]
    artifacts = ArtifactStore(store.root, store=store)
    engine = SimpleNamespace(store=store, artifacts=artifacts,
                             authority=SimpleNamespace(document_text=artifacts.read, identity=lambda _: {}))
    old = rejected(engine, run, "old", "old input")
    current = rejected(engine, run, "renamed", value, both=both)
    pending = {"stage": "prototype", "generation": 1, "controller_owned": True,
               "repair_review": digest(current["review"])}
    failure = FailureRecord.create(kind="contract", component="controller", origin_id="gates",
                                  step="upstream", obligations=["form"], evidence={"pending": pending})
    observed = repair_history.observations(engine, run, failure, SimpleNamespace(action="prototype"))
    fact, = observed[TOPIC]
    prior = {TOPIC: {"observations": [{"id": "prior", "review": digest(old["review"]),
                                      "observation": "earlier case"}], "methods_tried": [
        {"permit": OWNER, "strategy": "change_rule", "target": TARGET, "method": "join lines"}]}}
    comparison = digest({"previous": prior, "current": observed})
    result = repair_history.MethodAssessment(comparison_hash=comparison, action="prototype", prerequisite="in_scope",
        comparisons=[dict(current_id=fact["id"], previous_id="prior", relationship="distinct_cause",
            cause="new invalid case", location="form", previous_method="join lines", next_method="check content",
            original_case="placeholder", sibling_case="new form", counterexample="real scene",
            expected="show a correction", strategy="change_rule", previous_strategy="change_rule",
            target=TARGET, previous_target=TARGET, change_supported=True, current_fact=fact["observation"],
            previous_fact="earlier case")])
    context = {"current": observed, "previous": prior, "comparison_hash": comparison,
               "allowed_actions": ["prototype"], "method_targets": {TOPIC: {TARGET: "form"}}}
    coarse, = repair_history.trial_keys(result, observed, prior)
    previous = {"stage": "prototype", "generation": 0, "repair_review": digest(old["review"])}
    method = {"comparisons": [{"target": TARGET, "strategy": "change_rule", "next_method": "join lines"}]}
    store.checkpoints(run, {"prototype/pending": current, "prototype_browser_report": current["report"],
        coarse: OWNER, "repair/method/" + OWNER: method, OWNER: {
            "method_trial": {"version": 2, "keys": [coarse], "method": digest(method)}, "phase": "completed",
            "outcome": {"status": "gate_reset", "stage": "prototype"},
            "authority_failure": {"evidence": {"pending": previous}}},
        "recovery/gate-history/0": {"version": 1, "pending": {**previous, "permit": OWNER, "granted": True},
                                    "checkpoints": {"prototype/pending": old}}})
    return engine, run, failure, result, context, coarse


@pytest.mark.parametrize("value,both", [("old input", True), (" old   input ", True), ("new", False)])
def test_renamed_scenario_or_unverified_comparison_cannot_fund_another_attempt(tmp_path, value, both):
    engine, rid, failure, result, ctx, coarse = case(tmp_path, value, both=both)
    separate = prototype_trials.distinctions(engine, rid, failure, result, ctx["current"], ctx["previous"], {})
    assert not separate
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(result, ctx, separate=separate)
    assert engine.store.get(rid, coarse) == OWNER


def test_different_verified_input_preserves_the_old_permit_and_is_stable_across_rewording(tmp_path):
    engine, rid, failure, result, ctx, coarse = case(tmp_path)
    guards = {}
    observed, prior = ctx["current"], ctx["previous"]
    separate = prototype_trials.distinctions(engine, rid, failure, result, observed, prior, guards)
    repair_history.validate(result, ctx, separate=separate)
    trial, = repair_history.trial_keys(result, observed, prior, separate=separate)
    assert trial != coarse and guards[coarse] == OWNER
    notes = "\n".join(repair_notes(failure, observed, prior, result, guards))
    assert all(text in notes for text in ("Field accepts a placeholder", "join lines", "check content"))
    engine.store.checkpoint(rid, trial, "second")
    renamed = deepcopy(result)
    renamed.comparisons[0].next_method = "different words"
    again = prototype_trials.distinctions(engine, rid, failure, renamed, observed, prior, {})
    assert repair_history.trial_keys(renamed, observed, prior, separate=again) == [trial]
    assert engine.store.get(rid, trial) == "second" and engine.store.get(rid, coarse) == OWNER
    renamed.comparisons[0].next_method = "join lines"
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(renamed, ctx, separate=again)


def test_changed_scenario_evidence_is_not_a_new_method(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path)
    pending = engine.store.get(rid, "prototype/pending")
    pending["visuals"][1]["errors"] = ["incomplete"]
    engine.store.checkpoint(rid, "prototype/pending", pending)
    with pytest.raises(StateConflict):
        prototype_trials.distinctions(engine, rid, failure, result, ctx["current"], ctx["previous"], {})
