"""A schedule can establish timing; independent review still establishes the verdict."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from prototype_review_fixtures import prototype_verdict

from auto_agents_2.prototype_review import review_basis
from auto_agents_2.prototype_review_completion import _initial_state, _scheduled_review, complete_scheduled


def review_input(approved=True):
    clauses = [
        dict(key=key, requirement_id="R", acceptance_index=i, behavior=key, quote=key,
             source_ref="specification", owner=stage, due=stage, evidence="source")
        for i, (key, stage) in enumerate([("show card", "prototype"), ("save card", "develop"), ("verify storage", "verify")])
    ]
    source = {"status": "available", "raw_requirements": "Show and save cards."}
    basis = review_basis(source, {"document": "Show and save cards.", "acceptance_schedule": clauses},
                         {"identity": "sealed fixture"}, [])
    request = {"prototype_review_basis": basis, "prototype_requirement_source": source}
    body = prototype_verdict(request, approved=approved).model_dump()
    return request, body, {row["id"] for row in basis["criteria"] if row.get("later")}


@pytest.mark.parametrize("approved", [True, False])
def test_schedule_preserves_all_independent_judgments(approved):
    request, body, later = review_input(approved)
    body["coverage"] = [row for row in body["coverage"] if row["criterion_id"] not in later]
    state = _initial_state(request, {}, [body])
    items, result = _scheduled_review(request, state, [body], later)
    assert result.approved is approved and result.summary == body["summary"]
    assert [f.model_dump() for f in result.findings] == body["findings"]
    assert {k: v for k, v in items.items() if k not in later} == state["items"]
    assert all(items[cid]["coverage"]["status"] == "later_stage" for cid in later)


@pytest.mark.parametrize("damage", ["current", "visual", "disputed", "conflict"])
def test_semantic_gaps_never_enter_local_recovery(damage):
    request, body, later = review_input()
    body["coverage"] = [row for row in body["coverage"] if row["criterion_id"] not in later]
    state = _initial_state(request, {}, [body])
    if damage == "current":
        del state["items"]["stage:prototype"]
    elif damage == "visual":
        state["visuals"].popitem()
    elif damage == "disputed":
        state["disputed"]["issue"] = {"kind":"evidence_gap"}
    else:
        state["errors"][next(iter(later))] = "conflicting_reviews"
    assert complete_scheduled(SimpleNamespace(request=request), "key", state, {}, [], {}) is None


@pytest.mark.parametrize("damage", ["unknown_current", "unknown_finding", "visual_reference", "basis", "dissent", "duplicate"])
def test_local_completion_never_discards_unbound_evidence(damage):
    request, body, later = review_input()
    row = next(row for row in body["coverage"] if row["criterion_id"] in later)
    body["coverage"] = [r for r in body["coverage"] if r["criterion_id"] not in later]
    state = _initial_state(request, {}, [body])
    modified = deepcopy(body)
    if damage == "unknown_current":
        modified["coverage"].append({**row, "criterion_id":"unknown", "status":"satisfied"})
    elif damage == "unknown_finding":
        modified["findings"].append({"criterion_id":"unknown", "kind":"advisory"})
    elif damage == "visual_reference":
        modified["visual_assessment"][0]["criterion_ids"] = ["unknown"]
    elif damage == "basis":
        modified["basis_hash"] = "different"
    elif damage == "dissent":
        modified["approved"] = False
    else:
        modified["coverage"].append(modified["coverage"][0])
    assert _scheduled_review(request, state, [body, modified], later) is None
