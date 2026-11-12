"""Quotation views resolve owned immutable document bytes without changing authority."""
import copy
from pathlib import Path

import pytest
from authority_review_fixtures import seed_original
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_workspace import source_identity_scope
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata, ReviewResult
from auto_agents_2.review_authority import source_text
from auto_agents_2.util import digest

candidate = candidate_fixture
BODY = "# Exact report\r\nKeep EXAMPLE_METHOD and every original assertion.\r\n"


def document(candidate):
    service, ref, project = candidate
    def edit(work):
        path = work / "report.md"
        path.write_bytes(BODY.encode())
    ref = sealed(service, ref, edit)
    metadata = DocumentMetadata(summary="metadata-only", output_protocol="workspace-files-v1",
        document_refs=[service.document(ref, "report.md").model_dump()]).model_dump()
    workflow = WorkflowEngine(project)
    seed_original(workflow, ref.run)
    return workflow, service, ref, metadata


@pytest.mark.parametrize("slot", ["candidate", "previous_contract"])
def test_quotes_use_exact_sealed_bytes_and_keep_metadata_identity(candidate, slot):
    workflow, service, ref, metadata = document(candidate)
    original = copy.deepcopy(metadata)
    context = {"review_kind": "research", "research": metadata}
    if slot == "previous_contract":
        workflow.store.checkpoint(ref.run, "authority/correction", {
            "owner": "provider_research", "previous": metadata, "previous_kind": "proposal",
            "clauses": ["EXAMPLE_METHOD"], "preserve_ids": ["input:goals"]})
    data = service.record(ref)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        prepared, _ = workflow.authority.prepare(ref.run, "review", context, ReviewResult, Path(ref.source), "quote-fixture")
    basis = prepared["controller_review_basis"]
    assert BODY in basis["sources"][slot]["text"]
    assert basis["sources"][slot]["kind"] == "proposal"
    assert basis["candidate_hash"] == digest({"research": original})
    assert metadata == original and "document" not in metadata
    assert (Path(ref.source) / "report.md").read_bytes() == BODY.encode()
    service.verify_seal(ref, ref.seal)


@pytest.mark.parametrize("damage", ["object", "seal", "ownership"])
def test_unowned_or_mismatched_document_reference_cannot_supply_quotes(candidate, damage):
    workflow, service, ref, metadata = document(candidate)
    value = copy.deepcopy(metadata["document_refs"][0])
    if damage == "object":
        value["object"] = workflow.artifacts.put("EXAMPLE_FOREIGN_TEXT", "candidate_file")
    elif damage == "seal":
        raw = workflow.artifacts.json(value["seal"])
        raw["entries"]["report.md"]["hash"] = "f" * 64
        value["seal"] = workflow.artifacts.put(raw, "source_seal")
    else:
        data = service.record(ref)
        data["seals"] = []
        service._save(ref, data)
    with pytest.raises(StateConflict, match="document reference"):
        workflow.authority.document_text(value)


def test_historical_json_quotation_view_is_unchanged():
    raw = {"summary": "legacy", "document": "Original\r\nJSON report", "sources": [{"claim": "original fact"}]}
    def forbidden(_):
        raise AssertionError("Historical JSON must not invent a DocumentRef read")
    assert source_text(raw, document_reader=forbidden) == source_text(raw) == "legacy\nOriginal\r\nJSON report\noriginal fact"


def test_legacy_prototype_consumer_keeps_controller_fields_in_original_record():
    from auto_agents_2.models import DocumentResult, parse_document
    raw = {**DocumentResult(summary="legacy", document="Original\r\nJSON report").model_dump(),
           "verified_sources": [{"controller": "retained"}], "historical_marker": {"keep": True}}
    original = copy.deepcopy(raw)
    assert parse_document(raw).document == "Original\r\nJSON report"
    assert raw == original


def test_prototype_specification_quotes_bind_exact_document_bytes(candidate):
    from auto_agents_2.prototype_review import context_basis_current, review_basis
    workflow, _, _, metadata = document(candidate)
    source = {"status": "unavailable", "submitted_answers": []}
    basis = review_basis(source, metadata, {"identity": "fixture-prototype"}, [],
                         document_reader=workflow.authority.document_text)
    context = {"prototype_requirement_source": source, "specification": metadata, "browser_evidence": []}
    row = next(row for row in basis["criteria"] if row["id"] == "specification:document")
    assert row["statement"] == BODY and row["origin"] == "accepted_specification"
    assert context_basis_current(basis, context)
    row["statement"] = "Different text cannot replace the sealed document."
    basis["hash"] = digest({k: v for k, v in basis.items() if k != "hash"})
    assert not context_basis_current(basis, context)


def test_prototype_approval_consumer_uses_same_verified_specification(candidate):
    workflow, _, ref, metadata = document(candidate)
    workflow.store.checkpoint(ref.run, "clarify", metadata)
    basis, _ = workflow.approvals.review_inputs(ref.run, Path(ref.source), [], [])
    row = next(row for row in basis["criteria"] if row["id"] == "specification:document")
    assert row["statement"] == BODY
    assert basis["specification_hash"] == digest(metadata)
