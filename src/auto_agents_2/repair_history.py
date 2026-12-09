"""Compare evidenced failures across completed attempts before repeating a repair."""
from pathlib import Path
from typing import Literal

from pydantic import Field

from .acceptance_clauses import REPAIR_INSTRUCTIONS, VERSION
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .errors import RecoveryPathExhausted
from .faults import StateConflict
from .models import Record
from .recovery import check_rows
from .review_authority import source_identity
from .util import digest


class CauseComparison(Record):
    current_id: str
    previous_id: str
    relationship: Literal["shared_cause", "distinct_cause", "insufficient_evidence"]
    cause: str = Field(min_length=1)
    location: str = Field(min_length=1)
    previous_method: str = Field(min_length=1)
    next_method: str = Field(min_length=1)
    original_case: str = Field(min_length=1)
    sibling_case: str = Field(min_length=1)
    counterexample: str = Field(min_length=1)
    expected: str = Field(min_length=1)


class RepairAssessment(Record):
    comparison_hash: str
    action: str
    comparisons: list[CauseComparison] = Field(min_length=1)


def observations(engine, rid, failure, suggested):
    raw = failure.evidence.get("review") or {}
    pending = failure.evidence.get("pending") or {}
    review_id = pending.get("repair_review") or (digest(raw) if isinstance(raw, dict) and raw.get("findings") else None)
    found = {}
    if review_id:
        record = engine.store.get(rid, "authority/prototype-reviews/" + review_id) or engine.store.get(
            rid, "authority/reviews/" + review_id) or {}
        review = record.get("review") or {}
        basis = record.get("basis") or {}
        if digest(review) == review_id and review.get("approved") is False:
            candidate = record.get("owned_candidate") or {}
            if "source" in record and basis.get("authority") == "prototype_review_only":
                from .prototype_review import validate_review
                validate_review(review, basis, record["source"])
                producer = engine.store.get(rid, "prototype/pending") or {}
                if producer.get("review") == review:
                    candidate = producer.get("document") or {}
            else:
                engine.authority.receipt(rid, review)
            account = candidate.get("repair_account") if isinstance(candidate, dict) else None
            authority = {p["finding_index"]: p for p in (review.get("authority") or {}).get("findings", [])}
            for i, f in enumerate(review.get("findings", [])):
                p = authority.get(i, f)
                clause = p.get("criterion_id")
                if not clause or p.get("kind") == "advisory":
                    continue
                topic = digest([failure.origin_id, p.get("owner"), basis.get("scope", "prototype"), clause])
                found.setdefault(topic, []).append({"id": digest([review_id, i]), "review": review_id, "clause": clause,
                    "location": f["location"], "observation": f.get("observation") or f["evidence"],
                    "proposed_method": f["resolution"], "candidate": basis.get("candidate_hash"),
                    **({"author_reported_repair": account} if account else {})})
    task = engine.store.get(rid, "develop/task/" + failure.task_id) if failure.task_id else None
    for row in check_rows(failure.evidence):
        if not row.get("command_hash") or not row.get("exit_code") and not row.get("failure_reasons"):
            continue
        failures = (set(row.get("test_ids", [])) - set(row.get("passed_test_ids", []))
                    if row.get("report_status") == "valid" and not row.get("skipped") else set())
        for subject in sorted(failures) or [row["command_hash"]]:
            topic = digest([failure.origin_id, failure.component, failure.step, subject])
            found.setdefault(topic, []).append({"id": digest([topic, row]), "check": row["command_hash"], "subject": subject,
                "source": row.get("source_hash"), "result": row.get("exit_code"), "reasons": row.get("failure_reasons"),
                **({"author_reported_repair": task["implementation"]["repair_account"]}
                   if task and task.get("source_hash") == row.get("source_hash")
                   and (task.get("implementation") or {}).get("repair_account") else {})})
    if not found and failure.evidence_refs:
        topic = digest([failure.origin_id, failure.component, failure.step, suggested.action,
                        failure.reason_code, sorted(failure.obligations)])
        found[topic] = [{"id": digest([topic, failure.model_dump()]), "failure": failure.id, "observation": failure.observation_id,
                         "inputs": failure.evidence_refs, "reason": suggested.reason}]
    return found


def previous_attempts(store, rid, observed, permit_key):
    guards, prior = {}, {}
    for topic in observed:
        key = "repair/attempts/" + topic
        latest = store.get(rid, key)
        guards[key] = latest
        if not latest or latest.get("permit") == permit_key:
            continue
        permit = store.get(rid, latest["permit"]) or {}
        if permit.get("phase") == "completed":
            prior[topic] = latest
            guards[latest["permit"]] = permit
    return guards, prior


def validate(result, request):
    current = {obs["id"]: topic for topic in request["previous"] for obs in request["current"][topic]}
    assessments = {r.current_id: r for r in result.comparisons}
    if (result.comparison_hash != request["comparison_hash"] or result.action not in request["allowed_actions"]
            or len(assessments) != len(result.comparisons) or set(current) != set(assessments)):
        raise StateConflict("重复修复的诊断未覆盖实际问题或超出了允许动作。")
    for identity, topic in current.items():
        row = assessments[identity]
        previous = {obs["id"] for obs in request["previous"][topic]["observations"]}
        if (row.previous_id not in previous or row.relationship == "insufficient_evidence"
                or row.relationship == "shared_cause" and row.next_method.strip() == row.previous_method.strip()
                or any(not v.strip() for v in row.model_dump().values())):
            raise RecoveryPathExhausted({"comparison": result.comparison_hash}, "上次修复仍有问题，尚未确认新的修法或可执行的验证步骤。")


async def diagnose(engine, rid, failure, observed, prior, permit_key, choices, guards):
    store = engine.store
    intake = store.get(rid, "candidate/clarify") or {}
    spec = store.get(rid, "clarify") or {}
    reviewing_intake = (failure.origin_id == "clarify" and failure.step == "coverage_review"
                        and intake.get("phase") == "review_rejected"
                        and intake.get("review") == failure.evidence.get("review"))
    if not reviewing_intake and (intake.get("metadata") != spec or not intake.get("integrated")
                                 or not engine.authority.accepted(rid, "clarify", spec)):
        raise StateConflict("重复修复需要可核验的只读诊断材料。")
    ref = CandidateRef.model_validate(intake["candidate"])
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    comparison = {"previous": prior, "current": observed}
    key = "repair/diagnosis/" + digest([VERSION, permit_key, comparison])
    context = {**comparison, "comparison_hash": digest(comparison), "allowed_actions": sorted(choices),
               "failure": failure.model_dump(), "instruction": REPAIR_INSTRUCTIONS}
    owner = {"version": VERSION, "candidate": ref.model_dump(), "request": digest(context),
             "authority_sources": engine.authority.identity(rid), "permit": permit_key, "intake_review": digest(intake["review"]) if reviewing_intake else None,
             "guards": {k: digest(v) for k, v in guards.items()}}
    previous = store.get(rid, key)
    if previous is None:
        store.checkpoints(rid, {key: owner}, event=("repair.diagnosis", {}))
    elif previous != owner:
        raise StateConflict("重复修复的诊断依据发生变化，请核对原记录。")
    data = engine.authoring.candidates.record(ref)
    access = WorkspaceAccess(mode="read_only", purpose="diagnosis", candidate=ref, input_seal=ref.seal)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        result = await engine._invoke("recovery_diagnosis", context, RepairAssessment, Path(ref.source), rid, key,
                                      fresh=True, interactive_retry=False, workspace_access=access)
    if engine.authority.identity(rid) != owner["authority_sources"] or store.get(rid, key) != owner:
        raise StateConflict("Repair diagnosis sources changed before use")
    validate(result, context)
    guards[key] = owner
    guards["invocation/" + key] = store.get(rid, "invocation/" + key)
    return result


def ticket(store, db, get, rows, stage, context, schema, run, operation, access, data):
    if schema is not RepairAssessment:
        return None
    record = get(operation) or {}
    intake = get("candidate/clarify") or {}
    identity = source_identity(lambda k: store._submitted_answers(db, run) if k == "authority/submitted-answers" else get(k))
    rejected = record.get("intake_review")
    if rejected:
        original = get("authority/reviews/" + rejected) or {}
        if (intake.get("phase") != "review_rejected" or original.get("review") != intake.get("review")
                or not original or original["review"].get("approved") is not False
                or digest(original["review"]) != rejected or data.get("status") != "EXECUTION_AUTHORIZED"):
            raise StateConflict("Requirements diagnosis lost its exact rejected coverage review")
        rows["authority/reviews/" + rejected] = original
    elif data.get("status") not in {"COMMITTED", "INTEGRATED"} or not intake.get("integrated"):
        raise StateConflict("Repair diagnosis lost its accepted source")
    if (operation != "repair/diagnosis/" + digest([VERSION, record.get("permit"),
            {"previous": context.get("previous"), "current": context.get("current")}]) or record.get("version") != VERSION
            or (stage, access.purpose, access.mode) != ("recovery_diagnosis", "diagnosis", "read_only")
            or record.get("candidate") != access.candidate.model_dump() or record["candidate"] != intake.get("candidate")
            or record.get("authority_sources") != identity or record.get("request") != digest(context)
            or not record.get("guards")):
        raise StateConflict("Read-only repair diagnosis lost its exact observation or candidate")
    for k, expected in record["guards"].items():
        value = get(k)
        if digest(value) != expected:
            raise StateConflict("Repair evidence changed before diagnosis")
        rows[k] = value
    rows.update({operation: record, "candidate/clarify": intake})
    return operation, digest([operation, record]), identity


def record_attempts(observed, previous_attempts, assessment, permit_key, action, reason):
    updates = {}
    comparisons = {c.current_id: c for c in assessment.comparisons} if assessment else {}
    for topic, facts in observed.items():
        old = previous_attempts.get(topic, {}).get("observations", [])
        prior = {r["id"]: r for r in old}
        lineages = {r["lineage"]: r for r in old}
        for fact in facts:
            current_id = fact["id"]
            relation = comparisons.get(current_id)
            lineage = (prior[relation.previous_id]["lineage"]
                       if relation and relation.relationship == "shared_cause" else current_id)
            row = {**fact, "lineage": lineage}
            updates["repair/observations/" + digest([permit_key, current_id])] = row
            lineages[lineage] = row
        updates["repair/attempts/" + topic] = {"permit": permit_key, "action": action,
            "observations": list(lineages.values()), "method": assessment.model_dump() if assessment else reason}
    return updates


async def intake_feedback(engine, rid, pending, review, context):
    """The pre-acceptance clarification loop has an author parent instead of a stage permit."""
    from .recovery import FailureRecord, RecoveryDecision

    store = engine.store
    if pending.get("spec", {}).get("contracts", {}).get("acceptance_schedule") != VERSION:
        store.checkpoint(rid, "clarify_context", context)
        return
    failure = FailureRecord.create(kind="review", component="clarify", origin_id="clarify", step="coverage_review",
        obligations=[row["id"] for row in pending["metadata"]["requirements"]], evidence_refs=["candidate/clarify"],
        evidence={"review": review})
    suggested = RecoveryDecision(failure_id=failure.id, action="clarify", reason=review["summary"],
                                 budget_owner="gates", evidence_refs=failure.evidence_refs)
    observed = observations(engine, rid, failure, suggested)
    previous, guards = {}, {"candidate/clarify": pending}
    for topic in observed:
        key = "repair/intake/" + topic
        saved = store.get(rid, key)
        guards[key] = saved
        if saved and pending.get("parent") == saved.get("candidate"):
            previous[topic] = saved
    method = None
    if previous:
        if not engine.config.load().automation.enabled:
            raise RecoveryPathExhausted({"issues": list(previous)}, "需求修订后仍有同类问题，需要重新诊断。")
        method = await diagnose(engine, rid, failure, observed, previous, digest(pending["candidate"]),
                                ["clarify"], guards)
    context["repair_assessment"] = method.model_dump() if method else {
        "observations": observed, "instruction": REPAIR_INSTRUCTIONS}
    updates = {"clarify_context": context}
    attempts = record_attempts(observed, previous, method, digest(pending["candidate"]), "clarify", suggested.reason)
    for topic in observed:
        row = attempts.pop("repair/attempts/" + topic)
        updates["repair/intake/" + topic] = {**row, "candidate": pending["candidate"]}

    def guard(db, values):
        if any(store.checkpoint_get_db(db, rid, k) != v for k, v in guards.items()):
            raise StateConflict("Requirements repair observation changed before handoff")
        return {}
    store.checkpoints(rid, {**updates, **attempts}, publication=guard, event=("clarify.coverage_rejected", {}))
