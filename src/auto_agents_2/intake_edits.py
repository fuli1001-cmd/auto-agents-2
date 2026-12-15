"""Materialize sparse author proposals against an independently reviewed intake."""
from copy import deepcopy

from . import intake_contract, intake_evidence, intake_matrix
from .acceptance_clauses import AcceptanceClause, Gate, Producer, Proof
from .faults import StateConflict
from .models import (
    Command,
    Coverage,
    IntakeMetadata,
    Record,
    Requirement,
    UserQuestion,
    VisualBrief,
    WorkspaceMetadata,
)
from .util import digest

KEY = "intake_edits"
BASE = "controller_intake_base"
INSTRUCTIONS = (
    "Edit only the affected passages of the inherited specification in place. The controller keeps every "
    "unchanged requirement, coverage decision and acceptance clause from controller_intake_base. "
    "Return sparse edits, never a rewritten schedule. Use its rN handles, not product IDs or older review "
    "numbers. Link each clause edit to its fN finding. To add a missing condition use old_text='' and "
    "supply only the extra sentence in text. For a contradiction replace one exact unique fragment. "
    "Leave source and allocation null unless they are wrong. Group changes to a row together. "
    "Use additions only for new separately observable clauses with new keys. Include only changed or new "
    "requirements and coverage entries, preserving existing IDs and acceptance indices. Use null for "
    "unchanged verification and UI. Check related rows for the same defect. Supply [] for unused lists."
)


class Source(Record):
    source_ref: str
    quote: str


class Allocation(Record):
    owner: Producer
    due: Gate
    evidence: Proof


class ClauseEdit(Record):
    row: str
    finding: str
    old_text: str
    text: str
    source: Source | None = None
    allocation: Allocation | None = None


class Interface(Record):
    frontend: bool
    ui_changes: bool
    prototype_paths: list[str]
    visual_brief: VisualBrief | None


class IntakeEdits(WorkspaceMetadata):
    summary: str
    questions: list[str | UserQuestion]
    requirements: list[Requirement]
    coverage: list[Coverage]
    edits: list[ClauseEdit]
    additions: list[AcceptanceClause]
    verification: list[Command] | None = None
    ui: Interface | None = None


def base_for(engine, run, parent, context):
    """Use the archived parent and its receipt, never text parsed out of a review."""
    prior = context.get("repair_assessment") or {}
    if not parent or prior.get("version") != intake_contract.VERSION:
        return None
    proof = intake_evidence.previous_receipt(engine.authority, run, {"parent": parent, "request": context}, {})
    if not proof:  # A question was answered, without an independent verdict on that draft.
        return None
    review, basis = proof["review"], proof["basis"]
    if basis["source_identity"]["authority/submitted-answers"] != digest(context.get("submitted_answers", [])):
        # A new decision may retire obligations. Use the normal source-transition review.
        return None
    if (review["approved"] or review != context.get("review_feedback")
            or proof["review_hash"] != prior.get("review") or "intake_contract" not in basis
            or digest({"assessment": proof["owned_candidate"]}) != basis["candidate_hash"]):
        raise StateConflict("需求修订缺少与上版草稿匹配的独立审查。")
    draft = proof["owned_candidate"]
    rows = {f"r{i}": row for i, row in enumerate(draft["acceptance_schedule"], 1)}
    if basis["intake_contract"]["schedule"] != rows:
        raise StateConflict("需求修订的原始验收条款与审查记录不符。")
    return {
        "review": proof["review_hash"],
        **({intake_matrix.KEY: basis["intake_contract"][intake_matrix.KEY]}
           if intake_matrix.KEY in basis["intake_contract"] else {}),
        "findings": {f"f{i}": item["description"] for i, item in enumerate(review["findings"], 1)},
        "rows": rows,
        **{k: draft[k] for k in ("requirements", "coverage", "verification", *Interface.model_fields) if k in draft},
    }


def _upsert(original, updates, key):
    index = {item[key]: item for item in original}
    if len(index) != len(original) or len({item[key] for item in updates}) != len(updates):
        raise ValueError("Ambiguous requirement or coverage edit")
    for item in updates:
        if not item[key].strip():
            raise ValueError("Missing requirement ID")
        index[item[key]] = item
    return list(index.values())


def materialize(base, changes):
    """Every untouched value, including evidence and timing, survives byte-for-byte."""
    data = deepcopy(base)
    raw = changes.model_dump()
    rows = data.pop("rows")
    findings = data.pop("findings")
    data.pop("review")
    data.pop(intake_matrix.KEY, None)
    touched = set()
    for edit in changes.edits:
        if edit.row in touched or edit.row not in rows or edit.finding not in findings:
            raise ValueError("Each clause edit needs a distinct current row and a current finding")
        touched.add(edit.row)
        row = rows[edit.row]
        if edit.old_text:
            if not edit.old_text.strip() or row["behavior"].count(edit.old_text) != 1 or not edit.text.strip():
                raise ValueError("Clause replacement must identify one exact fragment and a nonempty correction")
            row["behavior"] = row["behavior"].replace(edit.old_text, edit.text, 1)
        elif edit.text.strip():
            row["behavior"] += " " + edit.text.strip()
        for change in (edit.source, edit.allocation):
            if change:
                row.update(change.model_dump())
        if row == base["rows"][edit.row]:
            raise ValueError("Empty acceptance edit")
    data["acceptance_schedule"] = [rows[f"r{i}"] for i in range(1, len(rows) + 1)] + raw["additions"]
    data["requirements"] = _upsert(data["requirements"], raw["requirements"], "id")
    data["coverage"] = _upsert(data["coverage"], raw["coverage"], "requirement_id")
    if raw["verification"] is not None:
        data["verification"] = raw["verification"]
    data.update(raw["ui"] or {})
    data.update(summary=changes.summary, questions=raw["questions"], repair_account=raw.get("repair_account"))
    return IntakeMetadata.model_validate(data)
