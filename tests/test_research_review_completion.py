"""Keep research completion rows bound to their original acceptance catalogue."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from auto_agents_2.research_review_completion import (
    ResearchReviewPart,
    _complete,
    _items,
    _reopen_items,
    _request,
    _upgrade_items,
    retains_initial_response,
)
from auto_agents_2.review_authority import InvalidAuthorityReview, make_basis
from auto_agents_2.util import digest

BROAD = "requirement:R1"


@pytest.fixture
def scenario():
    specification = {"requirements": [{"id": "R1", "description": "Use documented media inputs",
                                       "acceptance": ["List supported media input forms"]}]}
    specification["acceptance_schedule"] = [
        dict(requirement_id="R1", acceptance_index=0, key=key, behavior=behavior, source_ref="input",
             quote=specification["requirements"][0]["acceptance"][0], owner=owner, due=due, evidence=evidence)
        for key, owner, due, evidence, behavior in [
            ("limits", "provider_research", "provider_research", "document", "Document the accepted file size"),
            ("live", "develop", "verify", "execution", "Check the actual submitted file size"),
        ]
    ]
    basis = make_basis("research", {"research": {"document": "Describe media options"},
                                  "retrieved_sources": [{"fixture": True}]},
                       original="List supported media input forms", specification=specification)
    specific, = [row["id"] for row in basis["criteria"] if "clause" in row and not row["later"]]
    finding = {"severity": "major", "location": "Media input table", "description": "File size omitted",
               "evidence": "The captured specification lists a size condition.",
               "resolution": "Record the documented size condition."}
    index = {row["id"]: row for row in basis["criteria"]}
    raw = {"approved": False, "summary": "Published limits need research correction", "findings": [finding, finding],
           "authority": {"basis_hash": basis["hash"], "candidate_hash": basis["candidate_hash"],
                         "choices_complete": True, "requirements_preserved": True, "explanation": "Fixture",
                         "coverage": [{"criterion_id": cid,
                                       "status": "violated" if cid in {BROAD, specific} else
                                                 "later_stage" if row.get("later") else "satisfied", "reason": "Fixture"}
                                      for cid, row in index.items()],
                         "findings": [{"finding_index": i, "criterion_id": cid, "kind": "defect",
                                       "owner": "provider_research", "source_quote": index[cid]["statement"],
                                       "observation_refs": ["retrieved_sources"], "rationale": "Documented fact"}
                                      for i, cid in enumerate((BROAD, specific))]}}
    return basis, raw, specific


def test_collecting_an_item_checks_the_original_clause_catalogue(scenario):
    basis, raw, specific = scenario
    coverage = [c["criterion_id"] for c in raw["authority"]["coverage"]]
    errors = {}
    items = _items(ResearchReviewPart.model_validate(raw), basis, coverage, errors=errors)

    assert set(items) == set(coverage) - {BROAD}
    assert errors[BROAD]["code"] == "cite_specific_due_acceptance_clause"
    assert errors[BROAD]["findings"] == [raw["findings"][0]]

    corrections = _reopen_items(basis, items, errors, {})
    assert set(corrections) == {BROAD, specific}
    assert corrections[BROAD]["specific_criteria"] == [specific]
    assert set(items) == set(coverage) - {BROAD, specific}

    # Another invalid reply cannot repeatedly reopen a specific row that has
    # since been verified or silently clear the original pending criterion.
    items[specific] = {"fixture": "completed"}
    assert _reopen_items(basis, items, errors, corrections) == corrections
    assert items[specific] == {"fixture": "completed"}


def test_a_finding_on_the_original_input_reopens_only_due_clauses(scenario):
    basis, raw, specific = scenario
    items = _items(ResearchReviewPart.model_validate(raw), basis, {row["id"] for row in basis["criteria"]})
    before = dict(items)
    errors = {"user:original": {"code": "cite_specific_due_acceptance_clause", "findings": raw["findings"][:1]}}

    corrections = _reopen_items(basis, items, errors, {})

    assert corrections["user:original"]["specific_criteria"] == [specific]
    assert items == {cid: item for cid, item in before.items() if cid not in {"user:original", specific}}


def test_revalidating_saved_items_reopens_only_the_bad_mapping_and_its_due_clause(scenario):
    basis, raw, specific = scenario
    coverage = [c["criterion_id"] for c in raw["authority"]["coverage"]]
    part = ResearchReviewPart.model_validate(raw)
    old_items = _items(part, basis, coverage)
    old_items[BROAD] = {"coverage": next(row for row in raw["authority"]["coverage"] if row["criterion_id"] == BROAD),
                        "findings": raw["findings"][:1], "proofs": raw["authority"]["findings"][:1]}
    with pytest.raises(InvalidAuthorityReview, match="cite_specific_due_acceptance_clause"):
        _complete(part, basis, old_items)

    migrated = _upgrade_items({"version": 1, "round": 4, "basis": basis["hash"], "items": old_items}, basis, None)
    assert migrated["round"] == 4 and migrated["basis"] == basis["hash"]
    assert migrated["items"] == {cid: item for cid, item in old_items.items() if cid not in {BROAD, specific}}
    assert migrated["criterion_corrections"][specific]["findings"] == [raw["findings"][1]]
    assert BROAD in old_items and specific in old_items
    completion = _request(SimpleNamespace(request={}), migrated, [specific])["research_review_completion"]
    assert completion["pending_criterion_ids"] == [specific]
    assert completion["criterion_corrections"][BROAD]["findings"] == [raw["findings"][0]]

    fixed = deepcopy(raw)
    fixed["authority"]["coverage"] = [row for row in fixed["authority"]["coverage"]
                                       if row["criterion_id"] in {BROAD, specific}]
    next(row for row in fixed["authority"]["coverage"] if row["criterion_id"] == BROAD)["status"] = "satisfied"
    quote = next(row["statement"] for row in basis["criteria"] if row["id"] == specific)
    fixed["authority"]["findings"][0].update(criterion_id=specific, source_quote=quote)
    corrected = ResearchReviewPart.model_validate(fixed)
    retaken = _items(corrected, basis, {BROAD, specific})
    result = _complete(corrected, basis, {**migrated["items"], **retaken})
    assert len(result["authority"]["coverage"]) == len(coverage)
    assert result["findings"] == raw["findings"] and result["approved"] is False


def test_missing_research_amendment_keeps_verified_rows_until_overall_correction(scenario):
    basis, raw, due = scenario
    old_date = "An incorrect old date"
    basis["correction"] = {"clauses": [old_date], "preserve_ids": [due]}
    basis["sources"]["previous_contract"] = {"kind": "proposal", "owner": "provider_research",
                                              "text": old_date, "hash": digest(old_date)}
    basis["hash"] = digest({key: value for key, value in basis.items() if key != "hash"})
    raw.update(approved=True, findings=[])
    assessment = raw["authority"]
    assessment.update(basis_hash=basis["hash"], findings=[])
    for entry in assessment["coverage"]:
        if entry["status"] == "violated":
            entry["status"] = "satisfied"
    coverage = {row["id"] for row in basis["criteria"]}
    part = ResearchReviewPart.model_validate(raw)
    items = _items(part, basis, coverage)
    assert set(items) == coverage
    with pytest.raises(InvalidAuthorityReview, match="correction_requires_complete_old_new_mapping") as exc:
        _complete(part, basis, items)
    assert retains_initial_response(exc.value.details["code"])

    assessment.update(coverage=[], amendments=[dict(source="previous_contract", old_quote=old_date,
        new_quote="Describe media options", preserve_ids=[due], reason="Exact supported wording")])
    corrected = _complete(ResearchReviewPart.model_validate(raw), basis, items)
    assert corrected["approved"] and len(corrected["authority"]["coverage"]) == len(coverage)
