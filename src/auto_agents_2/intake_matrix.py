"""Keep explicitly numbered acceptance tables intact through authoring and revision."""
import re

from pydantic import Field

from .acceptance_clauses import AcceptanceClause, Gate, Producer, Proof
from .faults import StateConflict
from .models import IntakeMetadata, Record, ScopedIntakeMetadata
from .util import digest

KEY = "submitted_acceptance_v1"
EMPTY = digest({})
CONTEXT = "controller_acceptance_rows"

AUTHOR = (
    "Use a separate Markdown heading beginning with the exact requirement ID for each requirement. "
    "Check its whole lifecycle against every relevant part of the input, including exceptions, "
    "negative cases, recovery, simultaneous actions, device variants and required evidence."
)
MAP = (
    "The controller preserves every numbered acceptance row including its minimum evidence. "
    "Use controller_acceptance_rows to locate them in the submitted document. For each row select "
    "the requirement, zero-based acceptance index and the gate, owner and proof for the complete outcome. "
    "A prototype alone cannot verify runtime behavior. Use acceptance_schedule only for additional "
    "checks, including separately due prototype, research and runtime obligations. Never transcribe "
    "the mapped rows or reuse their keys. Only a genuine question-only draft may leave assignments empty."
)


class Assignment(Record):
    row: str
    requirement_id: str = Field(min_length=1)
    acceptance_index: int = Field(ge=0)
    due: Gate
    owner: Producer
    evidence: Proof


class MappedIntake(ScopedIntakeMetadata):
    assignments: list[Assignment]
    acceptance_schedule: list[AcceptanceClause] = Field(
        description="Additional obligations only. Use [] when the submitted rows cover every acceptance item."
    )


def _cells(line):
    return [v.strip() for v in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def extract(text):
    """Recognize unambiguous Markdown AC tables. Leave other formats to normal clarification."""
    rows = {}
    lines = text.splitlines()
    header = fence = None
    for i, raw in enumerate(lines):
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.lstrip(fence[0]).strip():
                fence = None
            continue
        if match := re.match(r"^`{3,}|^~{3,}", line):
            fence, header = match[0], None
            continue
        if "|" not in line or raw.startswith(("    ", "\t")):
            header = None
            continue
        cells = _cells(line)
        if i and len(cells) >= 2 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            header = _cells(lines[i - 1])
            if (len(header) != len(cells) or not all(header)
                    or not re.search(r"验收|判定|预期|通过条件|最低证据|acceptance|expected|criteria", " ".join(header), re.I)):
                header = None
            continue
        if not header or not re.fullmatch(r"AC-\d+", cells[0]):
            continue
        key = cells[0]
        if key in rows or len(cells) != len(header) or not any(cells[1:]):
            return {}
        # The exact first cell identifies the table row. The normative behavior
        # carries the full text of every other cell, with its original heading.
        quote = line[:line.index("|", line.index(key)) + 1]
        body = "\n".join(f"{title}　{value}" for title, value in zip(header[1:], cells[1:], strict=True) if value)
        rows[key] = {"line": i + 1, "behavior": body, "quote": quote}
    return rows


def baseline(context):
    # A subsequent decision may retire individual clauses. Never mechanically
    # restore them across a new submission or an accepted-contract revision.
    if context.get("submitted_answers") or context.get("controller_contract_reentry"):
        return {}
    if reentry := context.get("controller_reentry"):
        feedback = context.get("feedback") or {}
        correction = feedback.get("correction_request") or {}
        if (reentry.get("status") != "verified_reentry" or reentry.get("retained_prototype")
                or feedback.get("preserved_specification") or feedback.get("preserved_plan")
                or feedback.get("stage") != "clarify" or correction.get("action") != "clarify"
                or correction.get("owner") != "clarify"):
            return {}
    return extract(context.get("raw_requirements") or "")


def bind(context, contracts):
    if context.get("controller_reentry") and contracts[KEY] == EMPTY:
        # A previously reserved reentry with no assignments keeps its exact writer schema.
        return {}
    rows = baseline(context)
    if digest(rows) != contracts[KEY]:
        raise StateConflict("验收表与本次冻结的需求输入不一致。")
    return rows


def materialize(rows, proposal):
    data = proposal.model_dump()
    assignments = data.pop("assignments")
    if data["questions"] and not assignments:
        return IntakeMetadata.model_validate(data)
    by_id = {a["row"]: a for a in assignments}
    if by_id.keys() != rows.keys() or len(by_id) != len(assignments):
        raise ValueError("Every submitted acceptance row needs exactly one assignment")
    mapped = []
    for key, row in rows.items():
        selection = {k: v for k, v in by_id[key].items() if k != "row"}
        mapped.append(dict(key=key, behavior=row["behavior"], quote=row["quote"], source_ref="input", **selection))
    data["acceptance_schedule"] = mapped + data["acceptance_schedule"]
    return IntakeMetadata.model_validate(data)


def require_preserved(rows, schedule):
    remaining = set(rows)
    for clause in schedule:
        if clause.key not in rows:
            continue
        source = rows[clause.key]
        if (clause.key not in remaining or clause.source_ref != "input" or clause.quote != source["quote"]
                or not clause.behavior.startswith(source["behavior"])):
            raise ValueError("Preserve the submitted acceptance row and its minimum evidence: " + clause.key)
        remaining.remove(clause.key)
    if remaining:
        raise ValueError("Missing submitted acceptance rows: " + ", ".join(sorted(remaining)))
