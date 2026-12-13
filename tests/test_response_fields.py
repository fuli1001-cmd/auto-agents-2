"""Check the new wire shape against the existing stage validators."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from jsonschema import ValidationError, validate
from response_fields_fixtures import native_answers
from test_check_production import plan_and_review

from auto_agents_2.check_production import validate_mapping
from auto_agents_2.clause_migration import ScheduleAssessment, valid_assessment
from auto_agents_2.completion_dispatch import receipt_boundary
from auto_agents_2.errors import ProviderError
from auto_agents_2.models import RepairAccount, ReviewResult
from auto_agents_2.plan_review_completion import PlanReviewPart
from auto_agents_2.research_acquisition import AcquisitionResolution
from auto_agents_2.response_fields import ResponseFields
from auto_agents_2.review_authority import InvalidAuthorityReview, make_basis, review_schema, validate_review
from auto_agents_2.review_completion import ReviewCompletionStopped
from auto_agents_2.util import digest


def decode(fields, answer):
    wire = fields.complete_missing(answer)
    validate(wire, fields.schema)
    return fields.restore(wire)


def design():
    clause = dict(key="saved", requirement_id="R1", acceptance_index=0, behavior="Check persisted data",
                  quote="Persist data", source_ref="input", owner="checks", due="verify", evidence="execution")
    spec = {"requirements": [{"id": "R1", "description": "Persist data"}], "acceptance_schedule": [clause]}
    ctx = {"design": {"document": "Design fixture"}}
    basis = make_basis("design", ctx, original="Persist data", specification=spec)
    return {**ctx, "controller_review_basis": basis}


def test_review_freezes_identity_and_future_and_preserves_missing_or_dissent():
    ctx = design()
    basis = ctx["controller_review_basis"]
    f = ResponseFields(review_schema(ReviewResult), ctx)
    old = authority_review(ctx).model_dump()
    answer = native_answers(old, f.guide, f.schema)
    assert "approved" not in answer and "candidate_hash" not in answer["authority"]
    assert not any(cid.startswith("clause:") for cid in f.guide["criteria"].values())
    full = decode(f, answer)
    validate_review(full, basis)
    assert full["approved"] and full["authority"]["coverage"][-1]["status"] == "later_stage"
    with pytest.raises(ValidationError):
        decode(f, {**answer, "approved": True})
    objection = decode(f, {**answer, "open_concern": "Needs another independent observation"})
    assert not objection["approved"] and "Needs another" in objection["summary"]
    with pytest.raises(InvalidAuthorityReview):
        validate_review(objection, basis)
    key = next(iter(answer["authority"]["coverage"]))
    del answer["authority"]["coverage"][key]
    partial = decode(f, answer)
    assert not partial["approved"]
    with pytest.raises(InvalidAuthorityReview, match="incomplete_or_duplicate_coverage"):
        validate_review(partial, basis)


def test_plan_check_binds_full_command_and_final_producer():
    from auto_agents_2.models import EvidencePlanReview
    plan, review, ctx = plan_and_review()
    f = ResponseFields(EvidencePlanReview, ctx)
    answer = native_answers(review.model_dump(), f.guide, f.schema)
    bindings = answer["evidence_assessment"]["check_production"]["bindings"]
    assert isinstance(bindings["b1"]["producers"][0], int) and "value" not in bindings["b1"]
    assert "producers" not in bindings["b2"]
    canonical = EvidencePlanReview.model_validate(decode(f, answer))
    validate_mapping(plan, canonical.evidence_assessment.check_production)
    assert canonical.evidence_assessment.check_production == review.evidence_assessment.check_production
    invalid = deepcopy(answer)
    invalid["evidence_assessment"]["check_production"]["bindings"]["b1"]["producers"] = [999]
    with pytest.raises(ValueError):
        decode(f, invalid)


def test_plan_verdict_includes_retained_negative():
    ctx = design()
    cid = ctx["controller_review_basis"]["criteria"][0]["id"]
    ctx["plan_review_completion"] = {"pending_criterion_ids": [],
        "retained_criteria": [{"criterion_id": cid, "status": "violated", "findings": []}]}
    f = ResponseFields(PlanReviewPart, ctx)
    assert "basis_hash" not in f.schema["properties"] and "approved" not in f.defs["PlanVerdict"]["properties"]
    assert f.guide["criteria"] == {}
    # The final merged stage still checks all obligations.
    result = f.restore({"criteria": {}, "verdict": {"open_concern":"", "choices_complete":True,
                        "requirements_preserved":True, "summary":"Reviewed"}})
    assert result["verdict"]["approved"] is False


def test_research_and_allocation_derive_only_bound_fields():
    f = ResponseFields(AcquisitionResolution, {"controller_research_acquisition": {
        "episode_id": "episode", "claims": [{"id": "claim-a"}]}})
    entry = {"disposition": "blocked", "requirement_ids": [], "source_indexes": [], "reason": "Need source"}
    result = decode(f, {"claims": {"q1": entry}, "missing_information": ["Source"]})
    assert result["status"] == "blocked" and result["episode_id"] == "episode"
    assert result["claims"][0]["claim_id"] == "claim-a"
    proposal = {"clauses": []}
    spec = {"requirements": [{"id": "A"}, {"id": "B"}]}
    f = ResponseFields(ScheduleAssessment, {**spec, "proposal_hash": digest(proposal), "scope_allocation": "check"})
    answer = dict(reviewed_requirements={"r1": True, "r2": False}, complete=True, explicit_timing_preserved=True,
                  evidence_sufficient=True, reason="Reviewed one item")
    assert not valid_assessment(decode(f, answer), proposal, spec)
    answer["reviewed_requirements"]["r2"] = True
    assert valid_assessment(decode(f, answer), proposal, spec)


def test_repair_account_keeps_narrative_and_binds_request():
    fields = ResponseFields(RepairAccount, {"workspace_authoring": {"repair_basis": "frozen"}})
    answer = {k: k for k in fields.schema["properties"]}
    record = RepairAccount.model_validate(decode(fields, answer))
    assert "basis_hash" not in answer and record.basis_hash == "frozen"


@pytest.mark.parametrize("reserved", [True, False])
def test_recheck_is_only_offered_for_actionable_provider_failures(reserved):
    from types import SimpleNamespace
    store = SimpleNamespace(get=lambda run, name: {"attempt": "first"} if name.startswith("infra/") and reserved else None)
    with pytest.raises(ReviewCompletionStopped if reserved else ProviderError):
        with receipt_boundary(store, "run", "round", "codex"):
            raise ProviderError("fixture")


def test_plan_amendment_binds_revision_and_preimage_before_materialization():
    from test_plan_proposals import sample

    from auto_agents_2.plan_proposals import EvidencePlanPatch, materialize
    old, ctx, proposal = sample()
    ctx["plan_proposal_base"] = {"plan_hash": digest(old.model_dump()), "evidence_hash": digest(old.evidence_contract.model_dump())}
    f = ResponseFields(EvidencePlanPatch, ctx)
    answer = native_answers(proposal.model_dump(), f.guide, f.schema)
    assert "base_revision" not in answer and "base_plan_hash" not in answer
    assert answer["evidence_update"] == {"mode": "preserve"}
    reconstructed = EvidencePlanPatch.model_validate(decode(f, answer))
    assert materialize(reconstructed, old, ctx).evidence_contract == old.evidence_contract


def test_author_evidence_uses_selected_target_and_registered_capability():
    from test_evidence_admission import candidate, context

    from auto_agents_2.models import PlanResult
    ctx = context()
    plan = candidate(ctx)
    f = ResponseFields(PlanResult, ctx)
    answer = native_answers(plan.model_dump(), f.guide, f.schema)
    ob, = answer["evidence_contract"]["obligations"]
    assert "value" not in ob and "producer" not in ob
    decoded = PlanResult.model_validate(decode(f, answer))
    assert decoded.evidence_contract == plan.evidence_contract
    ob["capability"] = "fixture-unavailable"
    with pytest.raises(ValueError):
        decode(f, answer)
    ob["unregistered_capability"] = {"producer":"fixture", "capability_version":1, "production_stage":"environment"}
    from auto_agents_2.evidence_admission import validate_obligations
    assert validate_obligations(PlanResult.model_validate(decode(f, answer)), ctx) == [ob["id"]]


def test_repeated_diagnosis_chooses_prior_observation_and_retains_cause_judgment():
    from auto_agents_2.repair_history import RepairAssessment
    from auto_agents_2.repair_history import validate as validate_comparison
    ctx = {"comparison_hash":"frozen", "current":{"topic":[{"id":"current"}]},
           "previous":{"topic":{"observations":[{"id":"previous"}]}}, "allowed_actions":["repair"]}
    f = ResponseFields(RepairAssessment, ctx)
    row = {k: k for k in f.defs["Answer_current_observations"]["properties"]}
    row.update(previous_id="p1", relationship="distinct_cause")
    answer = {"action":"repair", "comparisons":{"o1":row}}
    decoded = RepairAssessment.model_validate(decode(f, answer))
    validate_comparison(decoded, ctx)
    assert (decoded.comparison_hash, decoded.comparisons[0].current_id, decoded.comparisons[0].previous_id) == (
        "frozen", "current", "previous")


def test_partial_repair_metadata_reuses_complete_native_repair_field():
    from auto_agents_2.metadata_completion import verified_fields
    from auto_agents_2.models import DocumentMetadata, repair_metadata
    schema = repair_metadata(DocumentMetadata)
    ctx = {"workspace_authoring":{"repair_basis":"frozen"}}
    f = ResponseFields(schema, ctx)
    repair = {k:k for k in f.defs["RepairAccount"]["properties"]}
    view = {"response_fields_version":1, "reference_map":{}, "payload":{}}
    from auto_agents_2.models import strict_schema
    items = verified_fields({"repair_account":repair}, strict_schema(schema), ["repair_account","summary"],
                            view, schema=schema, context=ctx)
    assert items == {"repair_account":{**repair, "basis_hash":"frozen"}}


def test_witness_selection_is_limited_to_evidence_for_its_own_criterion():
    ctx = design()
    basis = ctx["controller_review_basis"]
    # Synthetic, disjoint controller observations illustrate per-criterion selection.
    basis["criteria"][0]["witnesses"] = ["observation-one"]
    basis["criteria"][1]["witnesses"] = ["observation-two"]
    basis["hash"] = digest({k:v for k,v in basis.items() if k != "hash"})
    fields = ResponseFields(review_schema(ReviewResult), ctx)
    raw = authority_review(ctx).model_dump()
    answer = native_answers(raw, fields.guide, fields.schema)
    rows = answer["authority"]["coverage"]
    assert rows["c1"]["witnesses"] != rows["c2"]["witnesses"]
    validate_review(decode(fields, answer), basis)
    rows["c1"]["witnesses"] = rows["c2"]["witnesses"]
    with pytest.raises(ValidationError):
        decode(fields, answer)


def test_frozen_format_selects_the_original_schema_and_rejects_unknown_versions():
    from auto_agents_2.faults import StateConflict
    from auto_agents_2.models import strict_schema
    from auto_agents_2.response_fields import delivered_schema
    model = review_schema(ReviewResult)
    ctx = design()
    assert delivered_schema(model, ctx, {}) == strict_schema(model)
    assert delivered_schema(model, ctx, {"response_fields_version": 1}) == ResponseFields(model, ctx).schema
    with pytest.raises(StateConflict):
        delivered_schema(model, ctx, {"response_fields_version": 4})


@pytest.mark.parametrize("scope", ["design", "coverage_review"])
def test_prior_finding_evidence_uses_frozen_observation_slots(scope):
    from auto_agents_2.authority_completion import part_schema
    from auto_agents_2.response_fields import frozen_fields

    ctx = design()
    if scope == "coverage_review":
        ctx = {"assessment": {"document": "Candidate"}}
        ctx["controller_review_basis"] = make_basis(scope, ctx, original="Persist data", specification={})
    response = authority_review(ctx).model_dump()
    ctx["authority_completion"] = {"prior_findings": {"original": {}}}
    schema = part_schema(review_schema(ReviewResult), True)
    fields = frozen_fields(schema, ctx, 3)
    refs = list(fields.guide["observations"].values())
    result = {"response": response, "dispositions": [
        {"finding_hash": "original", "criterion_id": "", "reason": "Withdraw with evidence", "evidence_refs": refs}]}
    answer = native_answers(result, fields.guide, fields.schema)
    reply = answer["dispositions"]["f1"]
    assert reply["evidence_refs"] == list(fields.guide["observations"])
    assert decode(fields, answer)["dispositions"] == result["dispositions"]
    for version in (1, 2):
        old = frozen_fields(schema, ctx, version)
        wire = native_answers(result, old.guide, old.schema)
        wire["dispositions"]["f1"]["evidence_refs"] = ["e1"]
        assert decode(old, wire)["dispositions"][0]["evidence_refs"] == ["e1"]
    for invalid in ([], ["e999"], ["candidate"]):
        reply["evidence_refs"] = invalid
        with pytest.raises(ValidationError):
            decode(fields, answer)
    answer["dispositions"]["f1"] = None
    assert decode(fields, answer)["dispositions"] == []


def test_pending_disposition_count_visible_with_full_coverage():
    from auto_agents_2.display import ProgressDisplay
    display = ProgressDisplay(None, False)
    lines = []
    display.message = lines.append
    display.event({"kind": "review.completion", "time": 0, "data": {
        "stage": "coverage_review", "round": 2, "verified": 315, "total": 315, "added": 0,
        "pending_findings": 2, "stopped": None}})
    assert "315/315" in lines[0] and "待处置旧意见 2 条" in lines[0]


def test_coverage_quote_selection_is_bound_to_its_frozen_criterion():
    from auto_agents_2.response_fields import frozen_fields
    ctx = {"assessment": {"document": "Candidate text"}}
    basis = make_basis("coverage_review", ctx, original="First line\nKeep this line.\nThird line", specification={})
    ctx["controller_review_basis"] = basis
    model = review_schema(ReviewResult)
    raw = authority_review(ctx, approved=False).model_dump()
    old = frozen_fields(model, ctx, 1)
    assert decode(old, native_answers(raw, old.guide, old.schema))["authority"]["findings"][0]["source_quote"] == basis["criteria"][1]["statement"]
    new = frozen_fields(model, ctx, 2)
    answer = native_answers(raw, new.guide, new.schema, criteria=basis["criteria"])
    slot = next(s for s,c in new.guide["criteria"].items() if c == "input:goals")
    proof = answer["authority"]["coverage"][slot]["findings"][0]["proof"]
    assert "source_quote" not in proof
    proof["source_lines"] = {"first": 2, "last": 2}
    decoded = decode(new, answer)
    validate_review(decoded, basis)
    assert decoded["authority"]["findings"][0]["source_quote"] == "Keep this line."
    proof["source_lines"] = None
    with pytest.raises(InvalidAuthorityReview, match="missing_exact_normative_source"):
        validate_review(decode(new, answer), basis)
    proof["source_lines"] = {"first": 4, "last": 4}
    with pytest.raises(ValueError, match="outside"):
        decode(new, answer)


def test_disputed_method_selection_uses_its_own_source_and_character_range():
    from auto_agents_2.response_fields import InvalidSourceSelection
    ctx = {"assessment": {"document": "Candidate advises using an invented method here."}}
    basis = make_basis("coverage_review", ctx, original="Preserve the output.", specification={})
    ctx["controller_review_basis"] = basis
    raw = authority_review(ctx, approved=False).model_dump()
    proof = raw["authority"]["findings"][0]
    proof.update(kind="source_dispute", method_source="candidate", method_quote="an invented method")
    next(r for r in raw["authority"]["coverage"] if r["criterion_id"] == proof["criterion_id"])["status"] = "unverified"
    fields = ResponseFields(review_schema(ReviewResult), ctx)
    answer = native_answers(raw, fields.guide, fields.schema, criteria=basis["criteria"], sources=basis["sources"])
    canonical = decode(fields, answer)
    assert canonical["authority"]["findings"][0]["method_quote"] == "an invented method"
    validate_review(canonical, basis)
    slot = next(k for k,v in fields.guide["criteria"].items() if v == proof["criterion_id"])
    entry = answer["authority"]["coverage"][slot]["findings"][0]["proof"]
    entry["method_lines"]["last_column"] = 2000
    with pytest.raises(InvalidSourceSelection) as exc:
        decode(fields, answer)
    assert exc.value.selections[proof["criterion_id"]][0]["source"] == "candidate"
    assert exc.value.response["findings"] == canonical["findings"]


@pytest.mark.parametrize("version", [4, 5])
def test_intake_links_are_distinct_from_global_obligations_and_preserve_missing_answers(version):
    from test_intake_evidence import fixture_basis

    from auto_agents_2.authority_completion import _items
    from auto_agents_2.response_fields import frozen_fields

    basis = fixture_basis()
    ctx = {"controller_review_basis": basis}
    schema = review_schema(ReviewResult, intake=True)
    fields = frozen_fields(schema, ctx, version)
    raw = authority_review(ctx, approved=False).model_dump()
    link = dict(target="r1", trigger="u1", expected="u1", gap="No interaction",
                counterexample="Unnecessary duration prompt", verification="Check no prompt appears")
    raw["authority"]["findings"][0]["obligations"] = [link]
    answer = native_answers(raw, fields.guide, fields.schema, criteria=basis["criteria"], sources=basis["sources"])
    slot = next(k for k, v in fields.guide["criteria"].items() if v == "input:goals")
    proof = answer["authority"]["coverage"][slot]["findings"][0]["proof"]
    name = "acceptance_links" if version == 5 else "obligations"
    assert proof[name] == [link] and answer["authority"]["obligations"] == []
    if version == 5:
        assert "obligations" not in proof
        assert "acceptance_links" in fields.guide["intake_link_contract"]
    restored = decode(fields, answer)
    assert restored["authority"]["findings"][0]["obligations"] == [link]
    validate_review(restored, basis)
    for missing in ([], None):
        incomplete = deepcopy(answer)
        row = incomplete["authority"]["coverage"][slot]["findings"][0]["proof"]
        if missing is None:
            row.pop(name)
        else:
            row[name] = missing
        result = schema.model_validate(decode(fields, incomplete))
        errors = {}
        ids = basis["response_contract"]["criterion_ids"]
        assert set(_items(result, basis, ids, errors=errors)) == set(ids) - {"input:goals"}
        assert errors["input:goals"]["code"] == "missing_intake_obligations"
        assert not result.approved and result.findings
