"""A shared, source-scoped checklist for external operations used by the product."""
from typing import Literal

from pydantic import Field

from .acceptance_clauses import criteria
from .faults import StateConflict
from .models import DocumentMetadata, Record
from .util import digest

SCOPE = "research_operation_scope"
REVIEW = "controller_research_operations"
DIAGNOSTIC = "research_operation_checklist"
DIMENSIONS = ("input", "limits", "rejections", "results")

AUTHOR_RULE = (
    "Before writing the report, enumerate the external operations the accepted research clauses actually need, "
    "including conditional routes the product must support. Use the same research_operations checklist for the "
    "report and your self-check. Keep each operation's ID stable on revision. Inspect official sources for "
    "each operation, including the supplied captures when available. Check request formats and required fields, "
    "defaults and overrides, incompatible inputs and rejection behavior, and result, completion, retention or "
    "billing rules that affect the product. Summarize concrete rules in the checklist, keep all necessary detail "
    "in the report, and cite the numbered entry in your complete sources list and its heading or field. "
    "Explain real unknowns, conflicts and inapplicable dimensions. For a clause with no external operation use "
    "non_operation_clauses with the reason. When fixing a gap, check related fields and variants for that whole "
    "operation, including an ordinary case, a related input and a failure case. Preserve the existing evidence. "
    "Documented behavior and account-level execution are separate. Leave both checklist lists empty only when "
    "returning a genuine product question before completing the report."
)
REVIEW_RULE = (
    "Use the author's research_operations checklist and the original accepted scope together. Check that the "
    "list includes every external operation the product uses, including conditionally used routes, and that "
    "any non-operation clause is justified. For each operation inspect its four dimensions together against the "
    "report and retained official evidence. Report related missing rules together on the operation's criterion. "
    "A detail outside the accepted project scope does not block this report. Keep genuine document conflicts "
    "and implementation or account checks explicitly pending at their proper gate."
)


class Citation(Record):
    source: int = Field(ge=1, description="One-based index in this response's complete sources list.")
    section: str = Field(min_length=1, description="Specific heading, field or anchored section.")


class OperationEvidence(Record):
    status: Literal["documented", "unknown", "not_applicable"]
    detail: str = Field(min_length=1, description="Concrete rules or the reason this dimension is unknown or inapplicable.")
    citations: list[Citation]


class ResearchOperation(Record):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1)
    clause_ids: list[str] = Field(min_length=1)
    input: OperationEvidence
    limits: OperationEvidence
    rejections: OperationEvidence
    results: OperationEvidence


class NonOperationClause(Record):
    clause_id: str
    reason: str = Field(min_length=1)


class ResearchChecklist(Record):
    operations: list[ResearchOperation]
    non_operation_clauses: list[NonOperationClause]


class ResearchOperationsMetadata(DocumentMetadata):
    research_operations: ResearchChecklist


def research_scope(specification, schedule):
    return {row["id"]: row["statement"] for row in criteria({**specification, "acceptance_schedule": schedule}, "research")
            if row["clause"]["owner"] == "provider_research" and not row["later"]}


def checked_scope(pending):
    binding = pending["spec"]["contracts"].get(SCOPE)
    scope = pending["request"].get(SCOPE)
    if binding is None and scope is None:
        return {}
    if not isinstance(scope, dict) or not scope or binding != digest(scope):
        raise StateConflict("接口核对清单与已验收的需求不一致。")
    return scope


def preflight(pending):
    scope = checked_scope(pending)
    if not scope:
        return []
    document = pending["document"]
    checklist = ResearchChecklist.model_validate(document["research_operations"])
    ids, covered, excluded, problems = set(), set(), set(), []
    for operation in checklist.operations:
        if operation.id in ids:
            problems.append(f"Duplicate operation ID {operation.id}.")
        if not operation.name.strip() or len(set(operation.clause_ids)) != len(operation.clause_ids):
            problems.append(f"Operation {operation.id} needs a name and distinct requirement links.")
        ids.add(operation.id)
        covered.update(operation.clause_ids)
        for dimension in DIMENSIONS:
            evidence = getattr(operation, dimension)
            if not evidence.detail.strip() or (evidence.status == "documented" and not evidence.citations):
                problems.append(f"Operation {operation.id}, {dimension}, needs rules with sources or a reason.")
            if any(row.source > len(document["sources"]) or not row.section.strip() for row in evidence.citations):
                problems.append(f"Operation {operation.id}, {dimension}, refers to an unknown source or missing section.")
    for row in checklist.non_operation_clauses:
        if row.clause_id in excluded or not row.reason.strip():
            problems.append(f"Non-operation clause {row.clause_id} needs one reason.")
        excluded.add(row.clause_id)
    if overlap := sorted(covered & excluded):
        problems.append(f"Clauses both mapped and marked non-operation: {', '.join(overlap)}.")
    if missing := sorted(set(scope) - (covered | excluded)):
        problems.append(f"Clauses without checklist coverage: {', '.join(missing)}.")
    if unknown := sorted((covered | excluded) - set(scope)):
        problems.append(f"Unknown research clauses in checklist: {', '.join(unknown)}.")
    return problems


def add_criteria(body, checklist):
    body["observations"][REVIEW] = digest(checklist)
    common = {"kind": "research_evidence", "owner": "provider_research", "source": "candidate"}
    body["criteria"].append({**common, "id": "stage:research-operations-scope",
        "statement": "Match every external operation and scope exclusion to the accepted research clauses."})
    body["criteria"].extend({**common, "id": "stage:research-operation-" + row["id"],
        "statement": "Check the documented input, limits, rejections and results for " + row["name"],
        "clause_ids": row["clause_ids"]} for row in checklist["operations"])
    if (body.get("research_decisions") or {}).get("targeted"):
        for operation in checklist["operations"]:
            for field in DIMENSIONS:
                key = f"operation:{operation['id']}:{field}"
                body["observations"][key] = digest([operation["clause_ids"], operation["name"], operation[field]])
