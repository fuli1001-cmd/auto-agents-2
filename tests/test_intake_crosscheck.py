"""Behavioral coverage across archived resets, scheduled stages and repair attempts."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from response_fields_fixtures import native_answers
from test_response_fields import decode

from auto_agents_2 import intake_evidence as evidence
from auto_agents_2 import intake_repair
from auto_agents_2.acceptance_clauses import validate_schedule
from auto_agents_2.authority_completion import _items, part_schema
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import (
    InvalidAuthorityReview,
    coverage_schema,
    make_basis,
    validate_review,
)
from auto_agents_2.util import digest


def draft():
    row = dict(key="mock", requirement_id="R", acceptance_index=0, behavior="Measure simulated bars",
               source_ref="input", quote="Show real progress", due="prototype", evidence="interaction", owner="prototype")
    return dict(requirements=[dict(id="R", description="List", acceptance=["Progress", "Pagination"])],
                acceptance_schedule=[row, dict(row, key="real", due="verify", owner="checks",
                    behavior="Measure rendered bars"), dict(row, key="pages", due="verify", owner="checks",
                    acceptance_index=1, behavior="Refresh empty pages", quote="Refresh lists")],
                document_refs=[{"seal": {"hash": "fixture-seal"}}])


def basis_for(doc, prior=None, *, crosscheck=True):
    base = make_basis("coverage_review", {"assessment": doc}, original="Show real progress。Refresh lists。",
                      specification={})
    return evidence.extend_basis(base, doc, prior, crosscheck=crosscheck)


def rejection(basis):
    raw = authority_review({"controller_review_basis": basis}, approved=False).model_dump()
    proof, = raw["authority"]["findings"]
    proof.update(source_quote="Show real progress", obligations=[dict(target="r1", trigger="u1", expected="u1",
        gap="Only checks visibility", counterexample="Constant width", verification="Compare two widths")])
    validate_review(raw, basis)
    return raw


def test_grouped_checks_cover_every_row_and_retain_prior_negative_case():
    doc = draft()
    base = basis_for(doc, crosscheck=False)
    review = rejection(base)
    prev = dict(basis=base, review=review, review_hash=digest(review), owned_candidate=doc)
    basis = basis_for(doc, prev)
    groups = [c["crosscheck"] for c in basis["criteria"] if "crosscheck" in c]
    assert [g["rows"] for g in groups] == [["r1", "r2"], ["r3"]]
    assert groups[0]["prior_cases"][0]["counterexample"] == "Constant width"
    assert groups[1]["prior_cases"] == []
    assert basis["intake_evidence"]["targets"]["r2"]["state"] == "satisfied"
    assert not any("crosscheck" in c for c in base["criteria"])
    assert validate_review(review, base)
    partial = doc["acceptance_schedule"][:1]
    with pytest.raises(ValueError, match=r"R\[1\].*full schedule"):
        validate_schedule(partial, doc["requirements"], {"input": "Show real progress。Refresh lists。"})


@pytest.mark.parametrize("damage", ["missing", "duplicate", "other", "blank", "identical"])
def test_missing_counterexample_cannot_approve_or_discard_an_objection(damage):
    basis = basis_for(draft())
    schema = coverage_schema(ReviewResult, basis, revision=False)
    raw = rejection(basis)
    row = next(c for c in raw["authority"]["coverage"] if len(c.get("probes", [])) == 2)
    probe = row["probes"][0]
    if damage == "missing":
        del row["probes"]
    if damage == "duplicate":
        probe["target"] = "r2"
    if damage == "other":
        probe["target"] = "r3"
    if damage == "blank":
        probe["observation"] = " "
    if damage == "identical":
        probe["observation"] = probe["counterexample"]
    with pytest.raises(InvalidAuthorityReview):
        validate_review(raw, basis)
    errors = {}
    kept = _items(schema.model_validate(raw), basis, basis["response_contract"]["criterion_ids"], errors=errors)
    assert set(errors) == {row["criterion_id"]}
    assert kept["input:goals"]["findings"] == raw["findings"]


def test_wire_binds_each_sibling_and_reopens_only_the_incomplete_group():
    basis = basis_for(draft())
    ctx = {"controller_review_basis": basis}
    schema = coverage_schema(ReviewResult, basis, revision=False)
    fields = frozen_fields(schema, ctx, 5)
    approved = authority_review(ctx).model_dump()
    answer = native_answers(approved, fields.guide, fields.schema)
    slot, = [s for s, r in answer["authority"]["coverage"].items() if len(r.get("probes", {})) == 2]
    probes = answer["authority"]["coverage"][slot]["probes"]
    assert list(probes) == ["r1", "r2"] and all("target" not in obj for obj in probes.values())
    canonical = decode(fields, deepcopy(answer))
    assert schema.model_validate(canonical).model_dump() == approved
    validate_review(canonical, basis)
    partial = deepcopy(answer)
    del partial["authority"]["coverage"][slot]["probes"]["r1"]["observation"]
    incomplete = decode(fields, partial)
    assert not incomplete["approved"]
    with pytest.raises(InvalidAuthorityReview, match="missing_intake_counterexample"):
        validate_review(incomplete, basis)
    del probes["r1"]
    incomplete = decode(fields, answer)
    assert not incomplete["approved"]
    with pytest.raises(InvalidAuthorityReview, match="incomplete_intake_crosscheck"):
        validate_review(incomplete, basis)
    cid = fields.guide["criteria"][slot]
    ctx["authority_completion"] = {"pending_criterion_ids": [cid]}
    supplement = frozen_fields(part_schema(schema, False), ctx, 5)
    assert supplement.guide["criteria"] == {"c1": cid}
    pending = native_answers({"response": approved}, supplement.guide, supplement.schema)
    assert set(pending["response"]["authority"]["coverage"]["c1"]["probes"]) == {"r1", "r2"}
    completed = decode(supplement, pending)["response"]
    assert len(completed["authority"]["coverage"]) == 1
    validate_review(completed, basis, criterion_id=cid)


def test_archived_reset_recovers_review_without_reusing_failed_author_source(tmp_path, monkeypatch):
    from test_candidate_intake import setup

    engine, run, *_ = setup(tmp_path)
    store, doc = engine.store, draft()
    original = basis_for(doc, crosscheck=False)
    review = rejection(original)
    parent = dict(id="reviewed", seal=doc["document_refs"][0]["seal"])
    prior = dict(candidate=parent, phase="review_rejected", metadata=doc, review=review)
    store.checkpoint(run, "candidate/clarify-history/" + digest(prior), prior)
    store.checkpoint(run, "authority/reviews/" + digest(review), dict(review=review, review_hash=digest(review),
                     basis=original, owned_candidate=doc))
    spec = dict(run=run, operation="clarify", generation=3)
    new = dict(request={"raw_requirements": "Show real progress。Refresh lists。", "review_feedback": review,
                        "submitted_answers": []}, spec=spec, parent=None, base="base", baseline_hash="input")
    failed = dict(new, phase="authored", candidate={"id": "incomplete"}, parent=parent,
                  spec=dict(spec, generation=2))
    archive = dict(version=1, pending=dict(stage="clarify", generation=7, granted=True),
                   checkpoints={"candidate/clarify": failed})
    key = "recovery/gate-history/7"
    store.checkpoint(run, key, archive)
    monkeypatch.setattr(store, "run", lambda rid: {"data": {"replans": 8}})
    assert evidence.reset_history(store, run, dict(new, base="changed")) is None
    assert evidence.reset_history(store, run, dict(new, request=dict(new["request"], submitted_answers=["new"]))) is None
    new["review_reset"] = evidence.reset_history(store, run, new)
    assert new["review_reset"] == {"generation": 7, "hash": digest(archive)}
    guards = {}
    previous = evidence.previous_receipt(engine.authority, run, new, guards)
    assert previous["review"] == review and guards[key] == archive and new["parent"] is None
    assert basis_for(doc, previous)["intake_evidence"]["parent_review"] == digest(review)
    store.checkpoint(run, key, {**archive, "checkpoints": {}})
    with pytest.raises(StateConflict):
        evidence.previous_receipt(engine.authority, run, new, {})


def test_legacy_strategy_alone_is_not_a_duplicate_but_unbound_history_stays_protected():
    basis = basis_for(draft())
    proof, = rejection(basis)["authority"]["findings"]
    legacy = dict(slot="r1", method="Hide extra actions", expected="No detail button",
                  strategy="change_verification", path="interaction")
    issue = dict(fixed=proof["obligations"], proof=proof, legacy=[legacy])
    correction = intake_repair.Correction(slot="f1", classification="earlier_omission",
        obligations=proof["obligations"], strategy="change_verification", verification_path="interaction",
        cause="No width check", next_method="Compare paired progress values",
        difference="A constant width would pass the prior check and fail both measurements")
    assert isinstance(intake_repair._check_correction(correction, issue, basis, {}), list)
    for old in [dict(legacy, method=""), dict(legacy, method="COMPARE PAIRED   PROGRESS VALUES"),
                dict(legacy, expected="Compare two widths")]:
        assert isinstance(intake_repair._check_correction(correction, {**issue, "legacy": [old]}, basis, {}), str)
    issue["legacy"] = [dict(legacy, slot="r2", method=correction.next_method)]
    assert isinstance(intake_repair._check_correction(correction, issue, basis, {}), list)


def test_parallel_prototype_and_runtime_keep_separate_checks_but_renaming_cannot_reset():
    policy = basis_for(draft())["intake_evidence"]
    link = evidence.Obligation(target="r1", trigger="u1", expected="u1", gap="Width", counterexample="Constant",
                               verification="Measure")
    def trial(target):
        return intake_repair._trial(policy, link.model_copy(update={"target": target}),
                                    "change_verification", "interaction", "Measure")
    old, other = trial("r1"), trial("r2")
    assert old["obligation"] == other["obligation"]
    assert not intake_repair._same_gate(policy, old, other)
    del policy["targets"]["r1"]
    assert intake_repair._same_gate(policy, old, other)


def test_shared_source_brings_another_requirement_into_scope_without_assigning_the_defect():
    doc = draft()
    basis = basis_for(doc, crosscheck=False)
    review = rejection(basis)
    previous = dict(basis=basis, review=review, review_hash=digest(review), owned_candidate=doc)
    updated = deepcopy(doc)
    updated["requirements"].append(dict(id="S", description="Producer", acceptance=["Refresh progress"]))
    updated["acceptance_schedule"].append(dict(doc["acceptance_schedule"][1],
        key="progress-source", requirement_id="S", behavior="Observe server values"))
    current = basis_for(updated, previous)
    groups = [c["crosscheck"] for c in current["criteria"] if "crosscheck" in c]
    assert groups[-1]["rows"] == ["r4"]
    assert groups[-1]["prior_cases"] == groups[0]["prior_cases"]
    assert current["intake_evidence"]["targets"]["r4"]["state"] == "new"
    assert groups[1]["prior_cases"] == []


def test_group_dispute_must_point_to_an_affected_row_and_survives_wire_restore():
    basis = basis_for(draft())
    ctx = {"controller_review_basis": basis}
    model = coverage_schema(ReviewResult, basis, revision=False)
    fields = frozen_fields(model, ctx, 5)
    raw = rejection(basis)
    group = next(c for c in basis["criteria"] if "crosscheck" in c)
    proof, = raw["authority"]["findings"]
    proof.update(criterion_id=group["id"], kind="source_dispute", method_source="candidate",
                 method_quote="Measure simulated bars", source_quote="")
    for row in raw["authority"]["coverage"]:
        row["status"] = "unverified" if row["criterion_id"] == group["id"] else "satisfied"
    answer = native_answers(raw, fields.guide, fields.schema, criteria=basis["criteria"], sources=basis["sources"])
    restored = decode(fields, answer)
    validate_review(restored, basis)
    restored["authority"]["findings"][0]["obligations"][0]["target"] = "r3"
    with pytest.raises(InvalidAuthorityReview, match="unrelated_intake_crosscheck"):
        validate_review(restored, basis)


def test_same_group_is_rebuilt_only_for_new_contracts():
    from auto_agents_2.authoring import author_context
    from auto_agents_2.candidate_workspace import CandidateSpec

    spec = CandidateSpec(stage="clarify", purpose="specification", generation=1, operation="clarify",
                         run="fixture", allowed_paths=["spec.md"], contracts={"intake_evidence": evidence.VERSION})
    assert "schedule_instructions" not in author_context(spec, {})
    spec.contracts["intake_crosscheck"] = evidence.CROSSCHECK
    assert "ENTIRE acceptance_schedule" in author_context(spec, {})["schedule_instructions"]


async def test_author_receives_parallel_rows_without_inventing_additional_trials(tmp_path, monkeypatch):
    from test_candidate_intake import setup

    engine, run, *_ = setup(tmp_path)
    basis = basis_for(draft())
    review = rejection(basis)
    pending = {"review": review, "metadata": draft(), "phase": "review_rejected",
               "authority_sources": engine.authority.identity(run)}
    receipt = dict(owned_candidate=draft(), basis=basis, review_hash=digest(review))
    monkeypatch.setattr(engine.authority, "receipt", lambda *_: receipt)
    handoff, updates = await intake_repair.prepare(engine, run, pending, {})
    assert set(handoff["related_schedule"]) == {"r1", "r2"}
    assert handoff["related_schedule"]["r2"]["row"]["due"] == "verify"
    assert handoff["related_schedule"]["r2"]["findings"] == ["f1"]
    assert len(updates[intake_repair.LEDGER]) == 1
