from types import SimpleNamespace

import pytest

from auto_agents_2.faults import StateConflict
from auto_agents_2.research_gate import KEY, VERSION, policy, reserve, review_key
from auto_agents_2.research_operations import SCOPE
from auto_agents_2.research_report import context_for_repair
from auto_agents_2.store import Store
from auto_agents_2.util import digest


@pytest.mark.parametrize("already_dispatched", [False, True])
def test_review_scope_is_frozen_only_before_original_dispatch(tmp_path, already_dispatched):
    store = Store(tmp_path)
    run = store.admit("Fixture", {})["id"]
    ref = {"id": "fixture", "seal": {"hash": "sealed"}}
    candidate = SimpleNamespace(seal=ref["seal"], model_dump=lambda: ref)
    scope = {"clause:fixture": "Prove the mandatory route accepts the product inputs"}
    pending = {"spec": {"purpose": "research", "contracts": {SCOPE: digest(scope)}},
               "phase": "sealed", "capture_appendix": {"version": 2}, "candidate": ref,
               "request": {SCOPE: scope}, "document": {"summary": "Retained report"}, "retrieved": []}
    store.checkpoint(run, "candidate/provider_research", pending)
    operation = "research-review/candidate/sealed"
    claim = "infra/" + operation + "/codex"
    if already_dispatched:
        store.checkpoint(run, claim, {"prior": "Unresolved dispatch"})

    reserve(store, run, operation, candidate, pending["document"], pending["retrieved"])

    if already_dispatched:
        assert store.get(run, review_key(operation)) is None and policy(store, run, operation, pending, scope) is None
        assert store.get(run, claim) == {"prior": "Unresolved dispatch"}
        return
    assert policy(store, run, operation, pending, scope) == {"version": VERSION, "blocking_clauses": list(scope)}
    receipt = store.get(run, review_key(operation))
    store.checkpoint(run, claim, {"new": "Current dispatch"})
    reserve(store, run, operation, candidate, pending["document"], pending["retrieved"])
    assert store.get(run, review_key(operation)) == receipt
    with pytest.raises(StateConflict, match="相符"):
        policy(store, run, operation, {**pending, "retrieved": [{"fixture": "changed"}]}, scope)


def test_research_repair_carries_advisory_without_requesting_it_as_a_fix():
    blocking = {"severity": "major", "description": "No evidence for the required upload route"}
    note = {"severity": "minor", "description": "Optional delivery label for design"}
    review = {"approved": False, "findings": [blocking, note], "authority": {"findings": [
        {"finding_index": 0, "kind": "evidence_gap"},
        {"finding_index": 1, "kind": "advisory", "criterion_id": "fixture:upload", "owner": "design",
         "observation_refs": ["retrieved_sources"]}]}}
    doc = {"document_refs": [{"fixture": "report"}]}
    upstream, sources = {"clarify": "accepted"}, [{"fixture": "capture"}]
    previous = {"upstream_sources": upstream, "document": doc, "retrieved": sources}
    pending = {"stage": "provider_research", "generation": 1, "granted": True, "permit": "fixture-permit",
               "reason": "The required upload is not supported"}
    outcome = {"status": "gate_reset", "stage": "provider_research"}
    checkpoints = {
        "recovery/gate-history/1": {"pending": pending, "checkpoints": {"candidate/provider_research": previous}},
        "fixture-permit": {"phase": "completed", "outcome": outcome, "outcome_hash": digest(outcome),
            "action": {"action": "provider_research"}, "authority_failure": {"evidence": {
                "pending": pending, "review": review}}},
        "authority/reviews/" + digest(review): {"review": review, "owned_candidate": doc,
            "basis": {"scope": "research", "observations": {"retrieved_sources": digest(sources)}, KEY: VERSION}},
    }

    revision = context_for_repair(checkpoints.get, 2, upstream)["research_revision"]

    assert revision["feedback"] == [blocking]
    assert revision["notes"][0]["description"] == note["description"]
