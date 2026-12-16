"""Submitted conditions survive direct authoring, sparse edits and independent review."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from jsonschema import ValidationError
from response_fields_fixtures import native_answers
from test_candidate_intake import publish
from test_ordinary_provider_ticket import product, source  # noqa: F401
from test_response_fields import decode

from auto_agents_2 import intake_contract, intake_matrix, ordinary_managed_launch, repair_history
from auto_agents_2.acceptance_clauses import validate_schedule
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import (
    InvalidAuthorityReview,
    coverage_schema,
    make_basis,
    validate_review,
)
from auto_agents_2.review_reading import reading_contract
from auto_agents_2.store import Store
from auto_agents_2.util import digest

RAW = """# Product
| 编号 | 场景与判定 | 最低证据 |
| --- | --- | --- |
| AC-01 | Preserve the README across restarts. | Repository and restart checks |
| AC-02 | Card dimensions match. No cropping. | Both layouts |
| AC-03 | Keep the active title. | Enter, clear and edit |
"""


def sample():
    rows = intake_matrix.extract(RAW)
    assignments = [
        dict(row=k, requirement_id=f"R{i}", acceptance_index=0, due="verify", owner="checks", evidence="execution")
        for i, k in enumerate(rows, 1)
    ]
    proposal = intake_matrix.MappedIntake(
        summary="Product",
        acceptance_schedule=[],
        requirements=[dict(id=a["requirement_id"], description="Feature", acceptance=["Works"]) for a in assignments],
        coverage=[dict(requirement_id=a["requirement_id"], status="changed", rationale="New") for a in assignments],
        assignments=assignments,
    )
    return rows, proposal


def test_only_explicit_unambiguous_rows_are_bound():
    extract = intake_matrix.extract
    assert list(extract(RAW)) == ["AC-01", "AC-02", "AC-03"]
    assert extract("Use AC-01 in the title.") == {}
    assert extract("```md\n" + RAW + "\n```") == {}
    assert extract(RAW + RAW) == {}
    assert extract("| 编号 | 价格 |\n| --- | --- |\n| AC-01 | 100 |") == {}
    assert extract(RAW.replace("Both layouts", "Both | layouts")) == {}
    assert r"one \| two" in extract(RAW.replace("Both layouts", r"one \| two"))["AC-02"]["behavior"]
    assert intake_matrix.baseline(dict(raw_requirements=RAW, submitted_answers=[{"answer": "Replace AC-01"}])) == {}
    with pytest.raises(StateConflict):
        intake_matrix.bind(dict(raw_requirements=RAW + " "), {intake_matrix.KEY: "stale"})


def test_verified_draft_correction_keeps_original_rows_without_rewriting_old_reservations():
    rows = intake_matrix.extract(RAW)
    context = dict(raw_requirements=RAW, submitted_answers=[], controller_reentry={"status": "verified_reentry"},
                   feedback={"stage": "clarify", "correction_request": {"owner": "clarify", "action": "clarify"}})
    assert intake_matrix.baseline(context) == rows
    assert intake_matrix.bind(context, {intake_matrix.KEY: digest(rows)}) == rows
    assert not intake_matrix.bind(context, {intake_matrix.KEY: intake_matrix.EMPTY})
    for replacement in ({"submitted_answers": [{"answer": "Retire AC-01"}]},
                        {"controller_contract_reentry": {"binding": "old"}},
                        {"controller_reentry": {"status": "unverified_reentry"}},
                        {"controller_reentry": {"status": "verified_reentry", "retained_prototype": {"id": "old"}}},
                        {"feedback": {**context["feedback"], "preserved_specification": {"version": 1}}}):
        changed = {**context, **replacement}
        assert not intake_matrix.baseline(changed)
        with pytest.raises(StateConflict):
            intake_matrix.bind(changed, {intake_matrix.KEY: digest(rows)})


def test_frozen_assignment_positions_keep_all_conditions_and_minimum_evidence():
    rows, proposal = sample()
    fields = frozen_fields(type(proposal), {intake_matrix.CONTEXT: {k: v["line"] for k, v in rows.items()}}, 1)
    wire = proposal.model_dump()
    wire["assignments"] = {f"a{i}": {k: v for k, v in row.items() if k != "row"}
                           for i, row in enumerate(wire["assignments"], 1)}
    value = type(proposal).model_validate(decode(fields, wire))
    result = intake_matrix.materialize(rows, value)
    validate_schedule(result.acceptance_schedule, result.model_dump()["requirements"], {"input": RAW})
    clause = result.acceptance_schedule[1]
    assert "No cropping." in clause.behavior and "Both layouts" in clause.behavior
    clause.behavior += " Check the real application too."
    intake_matrix.require_preserved(rows, result.acceptance_schedule)
    clause.behavior = "Check cropping."
    with pytest.raises(ValueError):
        intake_matrix.require_preserved(rows, result.acceptance_schedule)
    wire["assignments"]["a1"] = None
    with pytest.raises(ValueError, match="exactly one"):
        intake_matrix.materialize(rows, type(proposal).model_validate(decode(fields, wire)))
    proposal.assignments[1].row = "AC-01"
    with pytest.raises(ValueError, match="exactly one"):
        intake_matrix.materialize(rows, proposal)


def inspect_draft(doc, body, previous=None):
    doc = deepcopy(doc)
    doc.update(output_protocol="workspace-files-v1", document_refs=[{"object": {"hash": digest(body)}}])
    base = make_basis("coverage_review", {"assessment": doc}, original=RAW, specification={}, source_identity={},
                      document_reader=lambda _: body)
    pending = dict(base="same", baseline_hash="tree", request={"raw_requirements": RAW},
                   spec={"contracts": {intake_matrix.KEY: digest(intake_matrix.extract(RAW))}})
    basis = intake_contract.extend(base, doc, previous, pending)
    ctx = {"assessment": doc, "controller_review_basis": basis}
    review = authority_review(ctx, approved=False).model_dump()
    return ctx, dict(review=review, basis=basis, owned_candidate=doc, review_hash=digest(review))


BODY = "# Spec\n## R1 First\nOne\n## R2 Second\nTwo\n## R3 Third\nThree\n"


def test_stable_proposal_correction_rechecks_disputed_and_affected_groups():
    from auto_agents_2.intake_scope import inspection

    doc = intake_matrix.materialize(*sample()).model_dump()
    _, prior = inspect_draft(doc, BODY)
    _, current = inspect_draft(doc, BODY.replace("One", "Fixed"), prior)
    basis = current["basis"]
    correction = {"owner": "clarify", "previous_kind": "proposal", "clauses": ["R2 must retain the title"],
                  "preserve_ids": ["input:goals"]}
    prior["basis"]["correction"] = correction
    basis["correction"] = deepcopy(correction)
    contract = basis["intake_contract"]
    plan = inspection(basis, current["owned_candidate"], prior, contract)
    assert plan["changed"] == ["R1"] and plan["affected"] == ["R2"]
    assert set(plan["reusable"]) == {"product:R3"}
    assert not inspection(basis, current["owned_candidate"], prior, {**contract, "inherited_count": 0})["reusable"]
    basis["correction"]["clauses"].append("new objection")
    assert not inspection(basis, current["owned_candidate"], prior, contract)["reusable"]


def test_only_unchanged_independent_groups_are_eligible_for_explicit_confirmation(tmp_path):
    doc = intake_matrix.materialize(*sample()).model_dump()
    body = BODY.replace("Two", "Depends on R1")
    _, first = inspect_draft(doc, body)
    validate_review(first["review"], first["basis"])
    ctx, second = inspect_draft(doc, body.replace("One", "Fixed"), first)
    basis = second["basis"]
    plan = basis["intake_contract"]["inspection"]
    assert plan["changed"] == ["R1"] and plan["affected"] == ["R2"]
    assert list(plan["reusable"]) == ["product:R3"]
    artifacts = ArtifactStore(Store(tmp_path).root)
    ctx["controller_review_reading"] = reading_contract(basis)
    view = ContextPlanner(artifacts).prepare("coverage_review", ctx, tmp_path).payload
    focus = artifacts.json(view["assessment"]["artifact"])
    unchanged = artifacts.json(view["unchanged_assessment"]["artifact"])
    assert list(focus["acceptance_schedule"]) == ["r1", "r2"]
    assert list(unchanged["acceptance_schedule"]) == ["r3"]
    assert (focus["acceptance_schedule"] | unchanged["acceptance_schedule"]) == basis["intake_contract"]["schedule"]
    assert ctx["assessment"]["acceptance_schedule"] == doc["acceptance_schedule"]
    schema = coverage_schema(ReviewResult, basis, revision=False)
    fields = frozen_fields(schema, ctx, 2)
    raw = authority_review(ctx).model_dump()
    raw["authority"]["resolutions"] = [dict(concerns=["h1"], action="covered", source="candidate",
                                               quote="Fixed", targets=[], reason="Rechecked")]
    answer = native_answers(raw, fields.guide, fields.schema)
    slot, = fields.guide["confirmable"]
    answer["authority"]["coverage"][slot] = "confirmed"
    decision = decode(fields, deepcopy(answer))
    assert decision["approved"] and validate_review(decision, basis)
    incomplete = deepcopy(answer)
    incomplete["authority"]["requirements_preserved"] = False
    assert not decode(fields, incomplete)["approved"]
    changed = next(k for k, v in fields.guide["criteria"].items() if v == "product:R1")
    bad = deepcopy(answer)
    bad["authority"]["coverage"][changed] = "confirmed"
    with pytest.raises(ValidationError):
        decode(fields, bad)
    missing = deepcopy(answer)
    missing["authority"]["coverage"].pop(slot)
    with pytest.raises(InvalidAuthorityReview):
        validate_review(decode(fields, missing), basis)
    answer["authority"]["resolutions"] = []
    with pytest.raises(InvalidAuthorityReview, match="unresolved_product_concerns"):
        validate_review(decode(fields, answer), basis)


@pytest.mark.parametrize("kind", ["global", "layout", "timing", "previous", "shared", "dependency"])
def test_ambiguous_or_changed_scope_requires_fresh_judgments(kind):
    doc = intake_matrix.materialize(*sample()).model_dump()
    _, first = inspect_draft(doc, BODY)
    body = BODY
    if kind == "global":
        doc["ui_changes"] = not doc["ui_changes"]
    if kind == "layout":
        body = body.replace("## R1", "## Unknown")
    if kind == "timing":
        doc["acceptance_schedule"][0]["due"] = "develop"
    if kind == "previous":
        first["review"]["authority"]["coverage"][-3]["status"] = "unverified"
    if kind == "shared":
        doc["acceptance_schedule"].append({**doc["acceptance_schedule"][0], "key":"other", "requirement_id":"R2"})
    if kind == "dependency":
        first["review"]["authority"]["coverage"][-3]["reason"] = "Verified against r1 至 r3"
        doc["acceptance_schedule"][1]["behavior"] += " New detail."
    _, second = inspect_draft(doc, body, first)
    plan = second["basis"]["intake_contract"]["inspection"]
    assert "product:R1" not in plan["reusable"]
    if kind in {"global", "layout"}:
        assert not plan["reusable"]


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_managed_matrix_preserved_during_repair_and_full_approval(product, monkeypatch):  # noqa: F811
    import test_ordinary_dispatch as transport

    engine, fixture, alias, kind, _ = product
    store, run = engine.store, fixture.run
    ref = engine.artifacts.put(RAW, "original-input")
    store.checkpoint(run, "capture", {"artifact": ref, "hash": ref["hash"]})
    script = transport._WORKFLOW_RESPONSE.replace(
        '== "preserve-readme"', '== "AC-01"'
    ).replace('sys.argv[2] = json.dumps(result)', '''
if "workspace_authoring" in context:
    doc.write_text("## R1 First\\n" + doc.read_text().replace("# Disposable", "Disposable") +
                   "## R2 Second\\nTwo\\n## R3 Third\\nThree\\n")
    if "controller_acceptance_rows" in context:
        result["assignments"] = {}
        for i in range(1,4):
            if i > 1:
                result["requirements"].append(dict(id=f"R{i}",description="Feature",acceptance=["Works"]))
                result["coverage"].append({**result["coverage"][0],"requirement_id":f"R{i}"})
            result["assignments"][f"a{i}"] = dict(requirement_id=f"R{i}",acceptance_index=0,
                due="verify",owner="checks",evidence="execution")
        result["acceptance_schedule"] = []
sys.argv[2] = json.dumps(result)''')
    monkeypatch.setattr(transport, "_WORKFLOW_RESPONSE", script)
    response = transport._INERT_PROCESS.replace("    response = json.dumps(result)", '''
    for slot in context["controller_answer_positions"].get("confirmable",{}):
        result["authority"]["coverage"][slot] = "confirmed"
    response = json.dumps(result)''')
    monkeypatch.setattr(transport, "_INERT_PROCESS", response)
    transport.fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="product-revision")
    work = engine.workspaces.allocate(run, "integration", fixture.base)
    ctx = dict(raw_requirements=RAW, submitted_answers=[], project=engine.contexts.build(work))
    with ordinary_managed_launch.controller_lock(store.root):
        first = await engine._candidate_intake(run, work, ctx)
        verdict = await engine._candidate_intake_review(run, first, ctx, 0)
        assert not verdict.approved
        await repair_history.intake_feedback(engine, run, store.get(run, "candidate/clarify"), verdict.model_dump(), ctx)
        second = await engine._candidate_intake(run, work, ctx)
        assert len(second.acceptance_schedule) == 3
        assert second.acceptance_schedule[1:] == first.acceptance_schedule[1:]
        approved = await engine._candidate_intake_review(run, second, ctx, 1)
        receipt = engine.authority.receipt(run, approved.model_dump())
        assert approved.approved and len(receipt["basis"]["intake_contract"]["inspection"]["reusable"]) == 2
        publish(engine, run, second, approved)
        assert engine.authority.accepted(run, "clarify", second.model_dump())
    scopes = [row["data"] for row in store.events(run) if row["kind"] == "clarify.review_scope"]
    assert [(v["inherited"], v["changed"], v["eligible"]) for v in scopes] == [(3, 3, 0), (3, 1, 2)]
