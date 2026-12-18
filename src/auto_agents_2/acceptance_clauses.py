"""Source-bound acceptance timing shared by authors and independent reviews."""
from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from .util import digest

Gate = Literal["clarify", "provider_research", "prototype", "design", "plan", "develop", "readme", "verify"]
Producer = Literal["clarify", "provider_research", "prototype", "design", "plan", "develop", "environment", "checks", "readme", "verify"]
Proof = Literal["document", "source", "interaction", "execution", "external"]
ORDER = get_args(Gate)
VERSION = "acceptance-clauses-v1"
REVIEW_GATE = {"coverage_review": "clarify", "research": "provider_research", "implementation": "develop",
               "test_changes": "develop", "plan_patch": "plan", "preview_contract": "plan"}

class AcceptanceClause(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=80, description="Stable local obligation ID within the requirement.")
    requirement_id: str = Field(min_length=1)
    acceptance_index: int = Field(ge=0)
    behavior: str = Field(min_length=1)
    source_ref: str = Field(description="input, answer:<submitted ID>, or specification for a derived interpretation.")
    quote: str = Field(min_length=1, description="Exact supporting quotation from the named source.")
    owner: Producer
    due: Gate
    evidence: Proof


INSTRUCTIONS = (
    "Assess broad source rows for preservation of the original goals and explicit timing. For a mapped product defect cite the specific due clause. "
    "For incorrect allocation report a source dispute for clarification; keep non-due clauses mandatory. "
    "Split mixed acceptance into separately observable obligations. Preserve the original input, all acceptance "
    "items, explicit stage timing and previously adopted IDs. Cite the exact source. Specify the producer, due "
    "gate and evidence. Static prototypes demonstrate representative interactions using local simulated results "
    "when allowed; general runtime semantics belong to execution unless explicitly required earlier. "
    "For each supplied clause use later_stage exactly when later=true. On satisfaction cite one applicable supplied "
    "[observation:<witness>] in reason when witnesses are listed. Inspect its actual contents, including whether an "
    "external result came from a real call. No suitable witness means unverified. Check source timing independently. A later obligation remains mandatory at its owner and final verification."
)

REPAIR_SEMANTICS = (
    "For a correction, use the failed observation and prior attempts to locate the shared cause. Identify the "
    "trigger, implicated rule/component, affected and unaffected paths and the smallest warranted change. "
    "Include the original case, a representative sibling and a confusable counterexample where applicable. "
    "Verify those cases with the evidence appropriate to the due stage. If execution belongs to the controller, "
    "supply those cases in the authorized checks. On re-review compare each applicable expected outcome with "
    "its actual observation and cite it. Record missing evidence and partial repairs explicitly. "
    "If the same mechanism survives a completed repair, reassess timing, evidence or method before retrying."
)
REPAIR_INSTRUCTIONS = "When repair_account is required copy workspace_authoring.repair_basis to basis_hash. " + REPAIR_SEMANTICS


def timing_instructions(controlled):
    if not controlled:
        return INSTRUCTIONS
    return INSTRUCTIONS.replace(
        "On satisfaction cite one applicable supplied [observation:<witness>] in reason when witnesses are listed.",
        "Select the short witness key for the actual result supporting satisfaction when witnesses are listed.")

def validate_schedule(rows, requirements, sources):
    expected = {(r["id"], i) for r in requirements for i in range(len(r["acceptance"]))}
    if len({r["id"] for r in requirements}) != len(requirements):
        raise ValueError("Duplicate requirement ID in acceptance schedule")
    covered, keys = set(), set()
    for value in rows:
        clause = AcceptanceClause.model_validate(value)
        slot = (clause.requirement_id, clause.acceptance_index)
        key = (clause.requirement_id, clause.key)
        if (slot not in expected or key in keys or not clause.quote.strip()
                or clause.quote not in sources.get(clause.source_ref, "")
                or ORDER.index({"environment": "develop", "checks": "develop"}.get(clause.owner, clause.owner)) > ORDER.index(clause.due)):
            raise ValueError("Invalid acceptance clause owner, source, timing or identity")
        keys.add(key)
        covered.add(slot)
    if covered != expected:
        missing = sorted(expected - covered)
        slots = ", ".join(f"{rid}[{index}]" for rid, index in missing[:12])
        raise ValueError(f"Acceptance schedule must cover every acceptance item. Missing {len(missing)} "
                         f"of {len(expected)} in metadata ({slots}). Return the full schedule including unchanged rows.")


def criteria(specification, stage, *, prototype=False):
    if stage in {"coverage_review", "doctor"}:
        return []
    gate = REVIEW_GATE.get(stage, stage)
    if gate not in ORDER:
        return []
    result = []
    for row in specification.get("acceptance_schedule") or []:
        clause = AcceptanceClause.model_validate(row)
        key = digest([clause.requirement_id, clause.key])
        future = ORDER.index(gate) < ORDER.index(clause.due) or (stage == "test_changes" and clause.due == "develop")
        result.append({"id": "clause:" + key, "statement": clause.behavior + "\n" + clause.quote,
                       "clause": clause.model_dump(), "later": future, "gate": gate,
                       **({"origin": "accepted_specification"} if prototype else
                          {"kind": "accepted_interpretation", "owner": clause.owner, "source": "specification"})})
    return result


def check_timing(coverage, criteria_by_id, fail):
    for key, row in coverage.items():
        criterion = criteria_by_id[key]
        if "clause" in criterion and (row.status == "later_stage") != criterion["later"]:
            fail("acceptance_clause_timing_mismatch")


def allows_product_finding(criterion_id, criteria_by_id):
    if not any("clause" in c for c in criteria_by_id.values()):
        return True
    if criterion_id.startswith("answer:") and not any(
            c.get("clause", {}).get("source_ref") == criterion_id for c in criteria_by_id.values()):
        return True  # A later submitted answer has independent authority over its new requirement.
    return (criterion_id not in {"user:original", "specification:document", "input:goals"}
            and not criterion_id.startswith(("requirement:", "answer:")))


def check_finding(criterion_id, criteria_by_id, fail):
    if not allows_product_finding(criterion_id, criteria_by_id):
        fail("cite_specific_due_acceptance_clause")


def attach_execution_witnesses(criteria_rows, context, accepted_plan):
    """Expose actual observations for semantic review, bound to the declared producer."""
    if not any("clause" in row for row in criteria_rows):
        return
    observation = context.get("verification_observation") or {}
    verified_batch = next((batch for batch in (context.get("checks"), context.get("evidence"))
                           if isinstance(batch, list) and observation.get("status") == "valid_at_gate_entry"
                           and observation.get("checks_hash") == digest(batch)), [])
    verified = [row for row in verified_batch if row.get("source_hash") == observation.get("source_hash")
                and row.get("environment_hash") == observation.get("environment_hash") and row.get("exit_code") == 0 and not row.get("failure_reasons")
                and row.get("source_hash") and row.get("command_hash") and row.get("input_hash") and not row.get("timed_out")]
    mappings = ((accepted_plan or {}).get("evidence_contract") or {}).get("obligations", [])
    task_requirements = ((context.get("task") or {}).get("requirement_ids")
                         if context.get("review_kind") in {"implementation", "test_changes"} else None)
    for criterion in criteria_rows:
        clause = criterion.get("clause")
        if not clause or criterion["later"]:
            continue
        if task_requirements is not None and clause["requirement_id"] not in task_requirements:
            criterion["later"] = True
            continue
        if criterion["gate"] not in (clause["due"], "verify"):
            continue  # Intermediate gates retain the accepted upstream basis.
        proof = clause["evidence"]
        if proof == "execution" and accepted_plan:
            task_commands = [command for task in accepted_plan.get("tasks", [])
                             if clause["requirement_id"] in task["requirement_ids"] for command in task["checks"]]
            commands = {digest(command) for command in task_commands + accepted_plan.get("final_checks", [])}
            criterion["witnesses"] = sorted({digest(row) for row in verified if row["command_hash"] in commands})
        elif proof == "external":
            commands = {digest(m["value"]) for m in mappings
                        if m["capability"] == "test_file_attachments" and m["target"] in {"checks", "final_checks"}
                        and clause["requirement_id"] in m["requirement_ids"]}
            criterion["witnesses"] = sorted({a["artifact"]["hash"] for row in verified if row["command_hash"] in commands
                for a in row.get("attachments", []) if a.get("artifact", {}).get("bytes", 0) > 0 and a["artifact"].get("hash")})
        elif proof == "execution":
            criterion["witnesses"] = sorted({digest(row) for row in verified})
        elif proof == "interaction":
            visuals = context.get("implemented_visuals")
            criterion["witnesses"] = ([digest(visuals)] if visuals and verified else []) + sorted({digest(r) for r in verified})


def validate_witnesses(coverage, criteria_by_id, fail):
    for key, row in coverage.items():
        witnesses = criteria_by_id[key].get("witnesses")
        if row.status == "satisfied" and witnesses is not None and not any(
                f"[observation:{ref}]" in row.reason for ref in witnesses):
            fail("acceptance_clause_needs_observed_result")


def repair_basis(store, values):
    """Only new ordinary author reservations inherit the specific authorized correction."""
    stage, run = values["stage"], values["run"]
    purpose = values["purpose"]
    if purpose not in {"specification", "clarification_reentry", "research", "prototype", "architecture",
                       "initial_plan", "task_repair", "documentation"}:
        return None
    if any(k.startswith(("corrected_design", "delivery_", "failed_initial_")) for k in values.get("contracts", {})):
        return None
    for permit in values.get("permits", []):
        record = store.get(run, "repair/method/" + permit)
        if record:
            return record
    if stage == "clarify":
        previous = store.get(run, "clarify_context") or {}
        if previous.get("repair_assessment"):
            return previous["repair_assessment"]
    feedback = store.get(run, "replan_feedback") or {}
    if feedback.get("stage") == stage:
        return feedback.get("repair_assessment")
