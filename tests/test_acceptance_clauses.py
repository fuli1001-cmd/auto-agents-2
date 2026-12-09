"""A stage may judge the proof it owns. Runtime clauses still reach final admission."""

import pytest
from authority_review_fixtures import authority_review
from prototype_review_fixtures import prototype_verdict
from test_recovery_contracts import plan

from auto_agents_2.acceptance_clauses import validate_schedule
from auto_agents_2.errors import AA2Error
from auto_agents_2.evidence_admission import admission_context, empty_contract, validate_obligations
from auto_agents_2.prototype_review import InvalidPrototypeReview, review_basis, validate_review
from auto_agents_2.replanning import assess
from auto_agents_2.review_authority import InvalidAuthorityReview, make_basis
from auto_agents_2.review_authority import validate_review as validate_authority
from auto_agents_2.util import digest


def clause(key, due, proof):
    return {"requirement_id": "R1", "acceptance_index": 0, "key": key, "behavior": key,
            "source_ref": "input", "quote": "accept current results", "owner": due,
            "due": due, "evidence": proof}


def specification():
    return {"document": "accept current results", "requirements": [
        {"id": "R1", "description": "result", "acceptance": ["display and interpret"]}],
        "acceptance_schedule": [clause("display", "prototype", "interaction"),
                                clause("interpret", "verify", "external")]}


def test_clarification_allocation_checks_coverage_identity_source_and_timing():
    spec = specification()
    rows = spec["acceptance_schedule"]
    sources = {"input": spec["document"]}
    validate_schedule(rows, spec["requirements"], sources)
    for bad in ([], [*rows, rows[0]], [{**rows[0], "acceptance_index": 1}],
                [{**rows[0], "quote": "made up"}], [{**rows[0], "owner": "verify"}]):
        with pytest.raises(ValueError):
            validate_schedule(bad, spec["requirements"], sources)


def test_mixed_requirement_prototype_scope_and_explicit_live_prerequisite():
    source = {"status": "available", "raw_requirements": "accept current results"}
    spec = specification()

    def review():
        basis = review_basis(source, spec, {"identity": "candidate"}, [{"route": "/", "viewport": 390}])
        context = {"prototype_review_basis": basis}
        verdict = prototype_verdict(context)
        clauses = [c for c in basis["criteria"] if c.get("clause")]
        for criterion in clauses:
            row = next(r for r in verdict.coverage if r.criterion_id == criterion["id"])
            row.status = "later_stage" if criterion["later"] else "satisfied"
            row.evidence_refs = ["requirements"] if criterion["later"] else ["browser"]
        return verdict, basis, clauses

    result, basis, clauses = review()
    assert validate_review(result, basis, source).approved
    future = next(r for r in result.coverage if r.criterion_id == clauses[1]["id"])
    future.status = "satisfied"
    with pytest.raises(InvalidPrototypeReview, match="timing_mismatch"):
        validate_review(result, basis, source)
    spec["acceptance_schedule"][1].update(owner="prototype", due="prototype")
    result, basis, _ = review()
    with pytest.raises(InvalidPrototypeReview, match="static_observation"):
        validate_review(result, basis, source)


def test_external_result_must_come_from_its_mapped_check_at_final():
    spec = specification()
    contract = plan().model_dump()
    command = contract["final_checks"][0]
    contract["evidence_contract"] = {"obligations": [{"capability": "test_file_attachments",
        "target": "final_checks", "value": command, "requirement_ids": ["R1"]}]}
    check = {"command_hash": digest(command), "input_hash": "input1", "source_hash": "source", "environment_hash": "env", "exit_code": 0,
             "attachments": [{"purpose": "diagnostic", "artifact": {"hash": "actual-result", "bytes": 400}}]}
    context = {"review_kind": "verify", "implementation": {}, "verification_observation": {
        "status": "valid_at_gate_entry", "checks_hash": digest([check]), "source_hash": "source", "environment_hash": "env"},
               "evidence": [check], "implemented_visuals": [{"fixture": 1}]}

    def validate(ctx):
        basis = make_basis("verify", ctx, original=spec["document"], specification=spec, accepted_plan=contract)
        verdict = authority_review({"controller_review_basis": basis})
        for entry in verdict.authority["coverage"]:
            c = next(c for c in basis["criteria"] if c["id"] == entry["criterion_id"])
            if c.get("witnesses"):
                entry["reason"] += " [observation:" + c["witnesses"][0] + "]"
        return validate_authority(verdict, basis)

    assert validate(context).requirements_preserved
    for changed in ([{**check, "command_hash": "unrelated"}], [{**check, "attachments": []}], []):
        with pytest.raises(InvalidAuthorityReview, match="needs_observed_result"):
            validate({**context, "evidence": changed, "verification_observation": {
                **context["verification_observation"], "checks_hash": digest(changed)}})
    with pytest.raises(InvalidAuthorityReview, match="needs_observed_result"):
        validate({**context, "verification_observation": {**context["verification_observation"], "checks_hash": "stale"}})


def test_repair_author_must_bind_the_report_to_the_failed_observation():
    from auto_agents_2.authoring import registered_author_schema, require_repair_account
    from auto_agents_2.errors import InvalidStructuredResponse
    from auto_agents_2.models import DocumentMetadata, RepairAccount

    schema = registered_author_schema("prototype", "prototype", {"contracts": {}, "repair_basis": "current"})
    assert "repair_account" in schema.model_json_schema()["required"]
    assert registered_author_schema("prototype", "prototype", {"contracts": {}}) is DocumentMetadata
    report = RepairAccount(**{name: "example" for name in RepairAccount.model_fields})
    proposal = schema(summary="duration confirmation", repair_account=report)
    with pytest.raises(InvalidStructuredResponse):
        require_repair_account(proposal, "current")
    report.basis_hash = "current"
    assert require_repair_account(proposal, "current") == proposal


def test_plan_requires_a_collector_for_the_runtime_clause():
    spec = specification()
    data = {"capture": {"artifact": {"hash": "capture"}}, "clarify": spec}
    context = admission_context(data.get)
    candidate = plan()
    candidate.evidence_contract = empty_contract(context)
    with pytest.raises(AA2Error, match="External acceptance"):
        validate_obligations(candidate, context)


def test_changed_observation_is_incomparable_and_real_failure_is_regression():
    state, _ = assess({}, {"gate": {"criteria": {"before": True, "still": True}}})
    _, result = assess(state, {"gate": {"criteria": {"renamed": True, "still": False}}})
    assert result["regressions"] == [["gate", "still"]]
    assert result["incomparable"] == [["gate", "before"]] and not result["improved"]
