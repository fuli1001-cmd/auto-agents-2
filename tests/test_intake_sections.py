"""Section navigation and fresh dispositions for reviewed product drafts."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from response_fields_fixtures import native_answers
from test_intake_matrix import BODY, RAW, inspect_draft, sample
from test_response_fields import decode

from auto_agents_2 import intake_contract, intake_matrix, intake_scope
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.models import ReviewResult
from auto_agents_2.response_fields import InvalidSourceSelection, frozen_fields
from auto_agents_2.review_authority import (
    InvalidAuthorityReview,
    coverage_schema,
    make_basis,
    validate_review,
)
from auto_agents_2.review_reading import reading_contract
from auto_agents_2.store import Store
from auto_agents_2.util import digest


def test_sections_locate_sibling_comparisons_and_exclude_ambiguous_hints():
    raw = """Preamble
# Scope
Keep all originals.
```md
# Example
```
## Optional study
Keep all originals.
| Method | Expected |
| --- | --- |
| First | Cost |
| Second | Timing |
Use only with permission."""
    review = {"findings": [{"evidence": f"See 「{q}」."} for q in ("Cost", "Timing", "Keep all originals.")]}
    sections = intake_scope.source_sections(raw, review)
    assert [(s["first"], s["last"]) for s in sections] == [(1, 1), (2, 6), (7, 13)]
    assert sections[-1]["tables"] == [[9, 12]]
    assert sections[-1]["findings"] == {"f1": 11, "f2": 12}
    assert sum(len(s.get("findings", {})) for s in sections) == 2


def test_small_first_review_receives_the_checklist_inline():
    doc = intake_matrix.materialize(*sample()).model_dump()
    ctx, basis, _ = focused(doc, BODY, None)
    assert ctx["controller_review_reading"] is None
    assert basis["intake_contract"]["cross_check"] == intake_scope.SWEEP
    assert basis["intake_contract"]["source_sections"][0]["tables"] == [[2, 6]]


def focused(doc, body, previous, *, original=RAW, answers=()):
    doc = deepcopy(doc)
    doc.update(output_protocol="workspace-files-v1", document_refs=[{"object": {"hash": digest(body)}}])
    base = make_basis("coverage_review", {"assessment": doc}, original=original, specification={},
                      submitted_answers=answers, source_identity={}, document_reader=lambda _: body)
    request = dict(raw_requirements=original, submitted_answers=answers)
    settings = {intake_scope.FOCUS: intake_scope.VERSION, intake_matrix.KEY: digest(intake_matrix.baseline(request))}
    pending = dict(base="same", baseline_hash="tree", request=request, spec={"contracts": settings})
    basis = intake_contract.extend(base, doc, previous, pending)
    context = dict(assessment=doc, controller_review_basis=basis, controller_review_reading=reading_contract(basis))
    return context, basis, frozen_fields(coverage_schema(ReviewResult, basis, revision=False), context, 2)


def test_global_edits_retain_local_focus_without_inheriting_decisions(tmp_path):
    doc = intake_matrix.materialize(*sample()).model_dump()
    _, previous = inspect_draft(doc, BODY)
    body = BODY.replace("# Spec", "# New scope").replace("One", "One revised")
    ctx, basis, fields = focused(doc, body, previous)
    check = basis["intake_contract"]["inspection"]
    assert check["changed"] == ["R1"]
    assert check["global_changes"] == ["document"]
    assert check["reusable"] == {} and "confirmable" not in fields.guide
    artifacts = ArtifactStore(Store(tmp_path).root)
    view = ContextPlanner(artifacts).prepare("coverage_review", ctx, tmp_path).payload
    primary = artifacts.json(view["assessment"]["artifact"])
    rest = artifacts.json(view["unchanged_assessment"]["artifact"])
    assert list(primary["acceptance_schedule"]) == ["r1"]
    assert list(rest["acceptance_schedule"]) == ["r2", "r3"]
    assert view["unchanged_assessment"]["required_read"]
    assert set(fields.guide["criteria"].values()) >= {"product:R1", "product:R2", "product:R3"}


def test_changed_visual_brief_prioritizes_old_and_new_dependencies():
    doc = intake_matrix.materialize(*sample()).model_dump()
    doc["visual_brief"] = {"language": {"text": "First", "source_refs": ["requirement:R1"]}}
    _, previous = inspect_draft(doc, BODY)
    doc["visual_brief"] = {"language": {"text": "Second", "source_refs": ["requirement:R2"]}}
    _, basis, fields = focused(doc, BODY, previous)
    check = basis["intake_contract"]["inspection"]
    assert check["global_changes"] == ["visual_brief"]
    assert check["affected"] == ["R1", "R2"] and check["global_recheck"] == ["R3"]
    assert check["reusable"] == {} and "confirmable" not in fields.guide


def test_select_only_the_governing_answer_for_a_superseded_concern():
    doc = intake_matrix.materialize(*sample()).model_dump()
    _, previous = inspect_draft(doc, BODY)
    answer = {"id": "choice", "answer": "Keep this.\n撤销旧条件。", "prompt": "Choice?", "artifact_hash": "x"}
    ctx, basis, fields = focused(doc, BODY, previous, answers=[answer])
    raw = authority_review(ctx).model_dump()
    raw["authority"]["resolutions"] = [dict(concerns=["h1"], action="superseded", source="answer:choice",
        quote="撤销旧条件。", targets=[], reason="Replaced by the submitted answer.")]
    wire = native_answers(raw, fields.guide, fields.schema, sources=basis["sources"])
    choice, = wire["authority"]["resolutions"]
    assert choice["quote_lines"] == {"first": 2, "last": 2}
    assert validate_review(decode(fields, deepcopy(wire)), basis)
    choice.update(source="input", quote_lines={"first": 1, "last": 1})
    with pytest.raises(InvalidAuthorityReview, match="unbound_concern_resolution"):
        validate_review(decode(fields, wire), basis)


def test_resolution_uses_current_numbered_source_and_preserves_unknowns(tmp_path):
    doc = intake_matrix.materialize(*sample()).model_dump()
    _, previous = inspect_draft(doc, BODY)
    ctx, basis, fields = focused(doc, BODY.replace("One", "交付时须保留原始内容。"), previous)
    artifacts = ArtifactStore(Store(tmp_path).root)
    view = ContextPlanner(artifacts).prepare("coverage_review", ctx, tmp_path).payload["controller_review_basis"]
    contract = view["intake_contract"]
    assert contract["source_sections"][0]["tables"] == [[2, 6]]
    numbered = artifacts.read(contract["resolution_sources"]["candidate"]["artifact"])
    line, = [s for s in numbered.split("\n") if "交付时" in s]
    number, text = line.split("\t", 1)
    assert text == "交付时须保留原始内容。"
    raw = authority_review(ctx).model_dump()
    raw["authority"]["resolutions"] = [dict(concerns=["h1"], action="covered", source="candidate",
        quote="须保留原始内容", targets=[], reason="The current document requires preservation.")]
    wire = native_answers(raw, fields.guide, fields.schema, sources=basis["sources"])
    for slot in fields.guide["confirmable"]:
        wire["authority"]["coverage"][slot] = "confirmed"
    resolution, = wire["authority"]["resolutions"]
    assert "quote" not in resolution and resolution["quote_lines"]["first"] == int(number)
    validated = decode(fields, deepcopy(wire))
    assert validate_review(validated, basis)
    assert validated["authority"]["resolutions"] == raw["authority"]["resolutions"]
    resolution["quote_lines"] = None
    with pytest.raises(InvalidAuthorityReview, match="unbound_concern_resolution"):
        validate_review(decode(fields, deepcopy(wire)), basis)
    resolution["quote_lines"] = {"first": 999999, "last": 999999}
    with pytest.raises(InvalidSourceSelection):
        decode(fields, deepcopy(wire))
    resolution["quote_lines"] = {"first": int(number), "last": int(number)}
    resolution["action"] = "superseded"
    with pytest.raises(InvalidAuthorityReview, match="unbound_concern_resolution"):
        validate_review(decode(fields, wire), basis)
