"""Research evidence belongs to the current clause and the captured documents."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from authority_review_fixtures import authority_review
from response_fields_fixtures import native_answers
from test_response_fields import decode

from auto_agents_2 import research_dates, research_gate
from auto_agents_2 import research_review_completion as completion
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import (
    InvalidAuthorityReview,
    make_basis,
    review_schema,
    source_identity,
    validate_review,
)
from auto_agents_2.store import Store
from auto_agents_2.util import digest

CID = "clause:" + digest(["R1", "protocol"])
MISSING = "acceptance_clause_needs_observed_result"


def scenario(version=research_gate.VERSION, *, mapped=True, captured=True, proof="external"):
    clause = dict(key="protocol", requirement_id="R1", acceptance_index=0, source_ref="input",
                  quote="Identify supported protocols", behavior="Document protocol support",
                  due="provider_research", owner="provider_research", evidence=proof)
    spec = {"requirements": [{"id": "R1", "description": "Protocol", "acceptance": [clause["quote"]]}],
            "acceptance_schedule": [clause, {**clause, "key": "live", "owner": "checks", "due": "verify"}]}
    ref = {"hash": digest("protocol text"), "bytes": 13, "kind": "research_extracted"}
    sources = [{"url": "https://example.invalid/api", "version": "v1",
                "retrieval": {"hash": ref["hash"], "artifact": ref}}] if captured else []
    operation = {"id": "send", "name": "Send request", "clause_ids": [CID]}
    ctx = {"research": {"document": "Use the documented request"}, "retrieved_sources": sources,
           "research_citation_policy": research_dates.VERSION, "controller_research_report": "research-report-v2",
           "controller_research_operations": {"operations": [operation] if mapped else []},
           research_gate.KEY: {"version": version, "blocking_clauses": [CID]}}
    basis = make_basis("research", ctx, original=clause["quote"], specification=spec,
                       source_identity=source_identity(lambda _: None))
    return {**ctx, "controller_review_basis": basis}, spec


def test_scoped_document_choice_is_explicit_and_does_not_prove_a_live_call():
    ctx, spec = scenario()
    basis = ctx["controller_review_basis"]
    fields = frozen_fields(review_schema(ReviewResult), ctx, 1)
    witness, = fields.guide["execution_witnesses"].values()
    assert "research_document_evidence" in fields.guide
    response = native_answers(authority_review(ctx).model_dump(), fields.guide, fields.schema)
    slot = next(k for k, v in fields.guide["criteria"].items() if v == CID)
    assert response["authority"]["coverage"][slot]["witnesses"] == ["w1"]
    assert validate_review(decode(fields, deepcopy(response)), basis)
    response["authority"]["coverage"][slot]["witnesses"] = []
    with pytest.raises(InvalidAuthorityReview, match=MISSING):
        validate_review(decode(fields, response), basis)
    assert completion.retains_initial_response(MISSING)

    verify = make_basis("verify", ctx, original="Identify supported protocols", specification=spec)
    final = authority_review({"controller_review_basis": verify})
    for row in final.authority["coverage"]:
        row["reason"] += f" [observation:{witness}]"
    with pytest.raises(InvalidAuthorityReview, match=MISSING):
        validate_review(final, verify)


@pytest.mark.parametrize("damage", ["none", "unlinked", "excluded", "missing", "wrong_index", "receipt", "claim", "live"])
def test_recovery_choice_requires_current_claim_to_document_link_and_explicit_selection(damage):
    from auto_agents_2.research_acquisition import CONTEXT

    base, specification = scenario()
    capture = base["retrieved_sources"][0]
    if damage != "receipt":
        capture["retrieval"]["acquisition_receipt"] = {"version": 1, "operation_id": "capture"}
    source = {k: v for k, v in capture.items() if k != "retrieval"}
    if damage == "claim":
        source["version"] = "other"
    disposition = {"claim_id": "q", "disposition": "supported", "source_indexes": [0],
                   "requirement_ids": ["R2" if damage == "unlinked" else "R1"], "reason": "Document support."}
    if damage == "excluded":
        disposition.update(disposition="not_required", source_indexes=[])
    if damage == "wrong_index":
        disposition.update(source_indexes=[1])
    if damage == "live":
        specification["acceptance_schedule"][0]["evidence"] = "execution"
    document = {"output_protocol": "workspace-files-v1", "document_refs": [{"path": "report"}],
        "sources": [source], "acquisition_resolution": {"episode_id": "e", "status": "ready",
        "claims": [disposition], "missing_information": ["Unresolved"] if damage == "missing" else []}}
    ctx = {"research": document, "retrieved_sources": [capture], "research_citation_policy": research_dates.VERSION,
           CONTEXT: {"episode_id": "e", "claims": [{"id": "q", "source": {"claim": "Protocol"}}],
                     "documents": {capture["url"]: {"outcomes": []}}}}
    basis = make_basis("research", ctx, original="Protocol", specification=specification)
    ctx["controller_review_basis"] = basis
    assert not frozen_fields(completion.ResearchReviewPart, ctx, 1).guide["execution_witnesses"]
    choices = research_gate.acquisition_choices(basis, ctx)
    if damage != "none":
        assert not choices
        return
    assert list(choices) == [CID]
    ctx["research_review_completion"] = {"pending_criterion_ids": [CID], "research_document_evidence": choices}
    fields = frozen_fields(completion.ResearchReviewPart, ctx, 1)
    assert fields.guide["execution_witnesses"] == {"w1": choices[CID]}
    assert "research_document_evidence" in fields.guide
    raw = authority_review(ctx).model_dump()
    wire = native_answers(raw, fields.guide, fields.schema)
    with pytest.raises(InvalidAuthorityReview, match=MISSING):
        validate_review(decode(fields, deepcopy(wire)), basis, criterion_id=CID)
    wire["authority"]["coverage"]["c1"]["witnesses"] = ["w1"]
    assert validate_review(decode(fields, wire), basis, criterion_id=CID)
    capture["version"] = "changed"
    with pytest.raises(StateConflict):
        frozen_fields(completion.ResearchReviewPart, ctx, 1)


@pytest.mark.parametrize("options", [{"mapped": False}, {"captured": False}, {"proof": "execution"}])
def test_impossible_selection_stops_before_another_supplement_but_allows_rejection(options):
    ctx, _ = scenario(**options)
    basis = ctx["controller_review_basis"]
    assert not research_gate.document_witnesses(basis)
    assert validate_review(authority_review(ctx, approved=False), basis)
    with pytest.raises(completion.ReviewCompletionStopped, match="R1.*protocol"):
        completion._check_available_evidence(basis, {"items": {}, "criterion_corrections": {CID: {"code": MISSING}}})


def test_version_advice_keeps_the_exact_snapshot_and_cannot_be_used_for_a_date_fix():
    ctx, _ = scenario()
    basis = ctx["controller_review_basis"]
    version = next(name for name in basis["observations"] if name.startswith("citation-version:"))
    note = dict(severity="minor", location="Responses", description="Optional cursor",
                evidence="Versioned protocol", resolution="Check during design")
    review = authority_review(ctx, findings=[note])
    proof, = review.authority["findings"]
    proof.update(observation_refs=[version], rationale="Check the optional resume behavior at design.")
    checked = validate_review(review, basis)

    def fail(code):
        raise ValueError(code)

    research_dates.validate_citations(checked, basis, None, fail)
    assert research_gate.review_notes(review.model_dump())[0]["source_refs"] == [version]
    for refs in ([version, version.replace("version", "date")], ["citation-version:absent"]):
        checked.findings[0].observation_refs = refs
        with pytest.raises(ValueError, match="invalid_research_version_impact"):
            research_dates.validate_citations(checked, basis, None, fail)
    checked.findings[0].observation_refs = [version]
    checked.findings[0].rationale = " "
    with pytest.raises(ValueError, match="invalid_research_version_impact"):
        research_dates.validate_citations(checked, basis, None, fail)
    review.approved = False
    review.findings[0].severity = "major"
    with pytest.raises(InvalidAuthorityReview, match="advice_cannot_block"):
        validate_review(review, basis)


@pytest.mark.parametrize("change", ["none", "retained_row", "claimed_next_round", "unrelated_stop"])
def test_legacy_stop_reopens_once_only_on_verified_receipts(tmp_path, monkeypatch, change):
    ctx, _ = scenario(research_gate.LEGACY_VERSION)
    basis = ctx["controller_review_basis"]
    assert not frozen_fields(completion.ResearchReviewPart, ctx, 1).guide["execution_witnesses"]
    part = completion.ResearchReviewPart.model_validate(authority_review(ctx).model_dump())
    all_ids = [row["id"] for row in basis["criteria"]]
    errors = {}
    items = completion._items(part, basis, all_ids, errors=errors)
    assert set(items) == set(all_ids) - {CID} and errors[CID]["code"] == MISSING
    store = Store(tmp_path)
    run = store.admit("Fixture", {})["id"]
    artifacts = ArtifactStore(store.root)
    engine = SimpleNamespace(store=store, artifacts=artifacts)
    access = SimpleNamespace(input_seal="seal", candidate=SimpleNamespace(model_dump=lambda: {"id": "sealed"}))
    rejection = {"active": {"attempt": 1}, "authority_validation": {"code": MISSING}}
    source = SimpleNamespace(request=ctx, access=access, run=run, engine=engine, state=rejection, key="rejected",
                             operation="research-review", work=tmp_path)
    store.checkpoint(run, source.key, rejection)
    store.checkpoint(run, "candidate/provider_research", {"phase": "sealed", "candidate": {"id": "sealed"},
        "document": ctx["research"], "retrieved": ctx["retrieved_sources"]})
    monkeypatch.setattr("auto_agents_2.ordinary_coverage_recovery._failure",
                        lambda *a, **kw: ({"id": "original"}, "work"))
    monkeypatch.setattr("auto_agents_2.research_rereview._capture_evidence", lambda *a: None)
    monkeypatch.setattr(engine, "_retained_ordinary_completion",
        lambda *a, **kw: (None, None, None, completion.ResearchReviewPart.model_validate(a[8]["result"]), False),
        raising=False)
    prefix = source.operation + "/coverage-completion/"
    for number in range(1, 4):
        child = prefix + str(number)
        pending = all_ids if number == 1 else [CID]
        view = {"response_fields_version": 1, "payload": {"research_review_completion": {"pending_criterion_ids": pending}}}
        store.checkpoint(run, "presentation/" + child + "/id", {"identity": "id", "artifact": artifacts.put(view, "fixture")})
        value = part.model_dump()
        value["authority"]["coverage"] = [c for c in value["authority"]["coverage"] if c["criterion_id"] in pending]
        store.checkpoint(run, "invocation/" + child, {"result": value, "execution_provider": "fixture",
            "provider_receipt": {"identity": "id", "attempt": str(number), "ordinary_transport": {
                "logical_attempt": digest([child, "seal", "original"])}}})
    key = "research-review-completion/fixture"
    state = {"version": 2, "round": 4, "items": items, "stopped": True, "no_progress": 2, "message": "Old stop",
             "criterion_corrections": errors, "validation_feedback": {CID: MISSING}}
    if change == "retained_row":
        next(iter(items.values()))["coverage"]["reason"] = "Unverified replacement"
    if change == "claimed_next_round":
        store.checkpoint(run, "invocation/" + prefix + "4", {"pending": True})
    if change == "unrelated_stop":
        state["validation_feedback"] = {CID: "unknown"}
    store.checkpoint(run, key, state)
    if change in {"retained_row", "claimed_next_round"}:
        with pytest.raises(StateConflict):
            completion._enable_document_evidence(source, key, state, prefix + "4")
        assert store.get(run, key) == state
        return
    updated = completion._enable_document_evidence(source, key, state, prefix + "4")
    if change == "unrelated_stop":
        assert updated == state
        return
    assert updated == store.get(run, key) and not updated.get("stopped") and updated["items"] == items
    assert updated["previous_document_stop"]["digest"] == digest(state)
    again = {**updated, "stopped": True}
    assert completion._enable_document_evidence(source, key, again, prefix + "5") == again
    request = completion._request(source, updated, [CID])
    fields = frozen_fields(completion.ResearchReviewPart, request, 1)
    assert fields.guide["criteria"] == {"c1": CID}
    raw = native_answers(value, fields.guide, fields.schema)
    raw["authority"]["coverage"]["c1"]["witnesses"] = ["w1"]
    fresh = completion.ResearchReviewPart.model_validate(decode(fields, raw))
    combined = completion._complete(fresh, basis, {**items, **completion._items(fresh, basis, [CID])})
    assert combined["approved"] and len(combined["authority"]["coverage"]) == len(all_ids)
