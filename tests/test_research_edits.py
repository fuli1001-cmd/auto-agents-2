"""Regression cases for direct research revisions and the independent review boundary."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from authority_review_fixtures import authority_review
from jsonschema import ValidationError as WireError
from response_fields_fixtures import native_answers
from test_research_evidence import CID, scenario
from test_response_fields import decode

from auto_agents_2 import research_edits as edits
from auto_agents_2 import research_gate, research_inspection, research_operations, research_report
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.research_acquisition import CONTEXT, ScopedResearchRecovery, claim_rows
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import InvalidAuthorityReview, review_schema, validate_review
from auto_agents_2.store import Store
from auto_agents_2.util import digest


def operation(name, index):
    detail = dict(status="documented", detail="Rules", citations=[dict(source=index, section="Protocol")])
    return dict(id=name, name=name, clause_ids=[CID],
                **{key: deepcopy(detail) for key in research_operations.DIMENSIONS})


def revision():
    sources = [dict(url=f"https://example.invalid/{name}", claim=name, validation="Check", version="v1")
               for name in ["failed", "read", "write"]]
    checklist = dict(operations=[operation("read", 2), operation("write", 3)], non_operation_clauses=[])
    claim = dict(claim_id="c", disposition="supported", source_indexes=[1], requirement_ids=["R1"], reason="Read")
    base = dict(generation=1, hash=digest("previous"), sources=sources, research_operations=checklist, claims=[claim])
    contracts = {edits.KEY: digest(base), research_report.FLOW: research_report.CURRENT}
    ctx = {edits.BASE: base, "workspace_authoring": {"contracts": contracts},
           CONTEXT: {"episode_id": "episode", "claims": [{"id": "c"}]}}
    raw = dict(summary="Updated", questions=[], browser_actions=[], design_selection=[], sources=["s3", "s2"],
               research_operations={"operations": ["read", "write"], "non_operation_clauses": []},
               acquisition_resolution={"claims": {"q1": "retain"}, "missing_information": []})
    return ctx, raw


def test_reorder_and_remove_unused_source_while_preserving_bound_references():
    ctx, raw = revision()
    original = deepcopy(ctx)
    fields = frozen_fields(ScopedResearchRecovery, ctx, 1)
    raw["sources"] = ["s2", "s3"]
    result = ScopedResearchRecovery.model_validate(decode(fields, raw))
    assert [row.claim for row in result.sources] == ["read", "write"]
    assert result.acquisition_resolution.claims[0].source_indexes == [0]
    assert result.research_operations.operations[1].limits.citations[0].source == 2
    assert result.research_operations.operations[0].input.citations[0].source == 1
    assert ctx == original
    _, raw = revision()
    raw["sources"] = ["s3", {**ctx[edits.BASE]["sources"][1], "version": "v2"}]
    with pytest.raises(ValueError, match="changed or removed"):
        decode(fields, raw)
    _, raw = revision()
    raw["sources"] = ["s3", "s3"]
    with pytest.raises(ValueError, match="duplicate"):
        decode(fields, raw)
    ctx[edits.BASE]["sources"].reverse()
    with pytest.raises(StateConflict):
        frozen_fields(ScopedResearchRecovery, ctx, 1)


def test_missing_claim_is_not_reused():
    ctx, raw = revision()
    raw["acquisition_resolution"]["claims"] = {}
    resolution = decode(frozen_fields(ScopedResearchRecovery, ctx, 1), raw)["acquisition_resolution"]
    assert resolution["status"] == "blocked" and resolution["claims"] == []


def test_only_due_slots_take_defects_and_explicit_concerns_are_retained():
    ctx, _ = scenario()
    basis = ctx["controller_review_basis"]
    basis[research_gate.KEY]["targeted"] = True
    basis["hash"] = digest({k: v for k, v in basis.items() if k != "hash"})
    fields = frozen_fields(review_schema(ReviewResult), ctx, 1)
    slots = {cid: slot for slot, cid in fields.guide["criteria"].items()}
    assert fields.guide["research_blocking_positions"] == {slots[CID]: ["R1", "protocol"]}
    raw = authority_review(ctx, approved=False).model_dump()
    wire = native_answers(raw, fields.guide, fields.schema)
    assert validate_review(decode(fields, deepcopy(wire)), basis)
    rows = wire["authority"]["coverage"]
    rows[slots["requirement:R1"]]["findings"] = rows[slots[CID]]["findings"]
    with pytest.raises(WireError):
        decode(fields, wire)
    clean = native_answers(authority_review(ctx).model_dump(), fields.guide, fields.schema)
    with pytest.raises(InvalidAuthorityReview):
        validate_review(decode(fields, {**clean, "open_concern": "Still missing documentation"}), basis)


def test_compound_claims_are_separate_even_when_the_document_is_shared():
    ctx = {"workspace_authoring": {"contracts": {research_report.FLOW: research_report.CURRENT}}}
    fields = frozen_fields(research_operations.ResearchOperationsMetadata, ctx, 1)
    raw = dict(summary="Report", questions=[], browser_actions=[], design_selection=[],
               sources=[dict(url="https://example.invalid/doc", version="v1",
                             claims=[dict(claim=key, validation="Review") for key in ["status", "billing"]])],
               research_operations={"operations": [operation("poll", 1), operation("bill", 2)],
                                    "non_operation_clauses": []})
    rows = claim_rows(decode(fields, raw))
    assert [row["source"]["claim"] for row in rows] == ["status", "billing"]
    assert len({row["source"]["url"] for row in rows}) == 1 and rows[0]["id"] != rows[1]["id"]


def test_condensed_ledger_keeps_failures_and_all_admitted_evidence(tmp_path):
    artifacts = ArtifactStore(Store(tmp_path).root)
    ref = artifacts.put("Retained", "research_extracted")
    failed = {"id": "denied", "status": "failed", "failure": {"automatic": False, "classification": "permission"}}
    good = {"id": "captured", "status": "retrieved", "retrieval": {"artifact": ref, "dispatch": "x" * 24000}}
    ledger = {"claims": [{"id": "q1"}], "attempts": [{"generation": 1, "id": "batch", "observations": [failed, good]}],
              "documents": {"one": {"outcomes": [failed]}, "two": {"outcomes": [good]}}}
    context = {CONTEXT: ledger, "workspace_authoring": {"contracts": {research_report.FLOW: research_report.CURRENT}}}
    view = ContextPlanner(artifacts).prepare("provider_research", context, tmp_path).payload[CONTEXT]
    assert len(str(view)) < len(str(ledger)) // 2
    assert view["claims"] == ledger["claims"] and view["attempts"][0]["observations"][0] == failed
    assert view["documents"]["one"] == [failed]
    assert view["history"]["nested_materials"] == [ref]
    assert artifacts.json(view["history"]["artifact"])["documents"] == ledger["documents"]


def inspect_fixture():
    ctx, _ = scenario()
    basis = ctx["controller_review_basis"]
    basis[research_gate.KEY]["targeted"] = True
    basis["source_identity"]["clarify"] = "accepted"
    sources = [{"url": f"https://example.invalid/{i}"} for i in range(2)]
    operations = [operation("read", 1), operation("write", 2)]
    report = "# Global\n## read Get\nRead status.\n## write Post\nSubmit.\n"
    doc = {"sources": sources, "document_refs": [report],
           "research_operations": {"operations": operations, "non_operation_clauses": []}}
    retrieved = [{"retrieval": {"final_url": row["url"], "hash": digest(row)}} for row in sources]
    draft = {"document": doc, "retrieved": retrieved, "upstream_sources": {"clarify": "accepted"}}
    basis["candidate_hash"] = digest({"research": doc})
    basis["criteria"] = [r for r in basis["criteria"] if not r["id"].startswith("stage:research-operation")]
    research_operations.add_criteria(basis, doc["research_operations"])
    basis["citation_documents"] = {row["url"]: {"url": row["url"], "text": {"hash": digest(row)}} for row in sources}
    review = authority_review(ctx, approved=False).model_dump()
    review["authority"]["findings"][0]["observation_refs"] = ["operation:read:limits"]
    return draft, dict(basis=basis, review=review, owned_candidate=doc)


@pytest.mark.parametrize("change", ["independent", "text", "source", "shared", "global", "crosslink",
                                   "unlocalized", "correction"])
def test_incremental_review_requires_unchanged_independent_sections(change):
    old, proof = inspect_fixture()
    new = deepcopy(old)
    refs = new["document"]["document_refs"]
    refs[0] = refs[0].replace("Read status.", "Check status and duration.")
    if change == "text":
        refs[0] = refs[0].replace("Submit.", "Submit twice.")
    if change == "source":
        new["retrieved"][1]["retrieval"]["hash"] = digest("changed")
    if change == "shared":
        for draft in (old, new):
            draft["document"]["sources"][1]["url"] = draft["document"]["sources"][0]["url"] + "#other"
    if change == "global":
        refs[0] = refs[0].replace("Global", "Other terms")
    if change == "crosslink":
        refs[0] = refs[0].replace("duration", "write duration")
    if change == "unlocalized":
        proof["review"]["authority"]["findings"][0]["observation_refs"] = ["candidate"]
    plan = research_inspection.focus(old, new, proof, lambda ref: ref, {} if change == "correction" else None)
    expected = {"stage:research-operation-write"} if change == "independent" else set()
    assert set(plan["reusable"]) == expected
    if expected:
        basis = proof["basis"]
        basis[research_gate.KEY]["inspection"] = plan
        basis["hash"] = digest({k: v for k, v in basis.items() if k != "hash"})
        ctx = {"controller_review_basis": basis}
        fields = frozen_fields(review_schema(ReviewResult), ctx, 1)
        wire = native_answers(authority_review(ctx).model_dump(), fields.guide, fields.schema)
        slot, = fields.guide["confirmable"]
        wire["authority"]["coverage"][slot] = "confirmed"
        assert validate_review(decode(fields, deepcopy(wire)), basis)
        wire["authority"]["coverage"][slot] = None
        with pytest.raises(InvalidAuthorityReview):
            validate_review(decode(fields, wire), basis)


@pytest.mark.parametrize("change", ["different", "same", "dimension", "catalogue", "ambiguous", "spent"])
def test_disjoint_operations_only_avoid_comparison_with_fully_bound_evidence(change):
    records = {}
    def make_fact(target):
        _, proof = inspect_fixture()
        mapping = proof["review"]["authority"]["findings"][0]
        mapping["observation_refs"] = [target]
        if change == "catalogue" and target != "operation:read:limits":
            proof["basis"]["source_identity"]["clarify"] = "different"
        key = digest(proof["review"])
        records["authority/reviews/" + key] = proof
        return {"id": digest([key, 0]), "review": key, "research_scope": research_inspection.finding_scope(proof, mapping)}
    previous = make_fact("operation:read:limits")
    current = make_fact({"same": "operation:read:results", "dimension": "operation:write:limits",
                         "ambiguous": "candidate"}.get(change, "operation:write:input"))
    engine = SimpleNamespace(store=SimpleNamespace(get=lambda run, k: records[k]),
                             authority=SimpleNamespace(receipt=lambda run, r: records["authority/reviews/" + digest(r)]))
    prior = {"topic": {"observations": [previous], "methods_tried": ["attempt"] if change == "spent" else []}}
    assert research_inspection.independent_repairs(engine, "run", {"topic": [current]}, prior, {}) == (change == "different")
