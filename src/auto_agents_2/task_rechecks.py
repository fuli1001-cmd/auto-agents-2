"""Explicit inspections of accepted task bytes, without reopening the writer."""
from pathlib import Path

from .candidate_workspace import CandidateRef, source_identity_scope
from .faults import StateConflict
from .util import digest
from .workspace import git, tree_hash


def require_recheck(engine, rid, task, saved, base):
    key = saved.get("candidate_recheck")
    record = engine.store.get(rid, key, {}) if key else {}
    ref = CandidateRef.model_validate(saved["candidate"])
    candidates = engine.authoring.candidates
    data = candidates.execution_state(ref)
    permit = engine.recovery_policy.validate_consumption(rid, saved.get("recovery_permit"), expected={"recheck"})
    if (not record or record.get("candidate") != ref.model_dump() or record.get("base") != base
            or record.get("contracts") != saved["contracts"] or record.get("permit") != permit
            or not permit or permit.get("phase") != "started"
            or task.id not in permit.get("outcome", {}).get("expected_tasks", [])
            or task.id in permit.get("outcome", {}).get("tasks", {})
            or permit.get("task_scopes", {}).get(task.id) != task.allowed_paths
            or record.get("candidate_record") != data
            or record.get("authority_sources") != engine.authority.identity(rid)
            or record.get("rounds") != engine.store.get(rid, "rounds/" + (task.origin_id or task.id))
            or record.get("state") != engine.store.get(rid, "task_state/" + task.id)
            or record.get("environment") != engine.store.get(rid, "candidate-environment/" + ref.id)):
        raise StateConflict("Accepted task recheck lost its exact unused permit, source or authority binding")
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        candidates.verify_seal(ref, ref.seal)
        if tree_hash(Path(ref.source)) != record["source_hash"]:
            raise StateConflict("Accepted task recheck source changed")
    integration = engine.store.root / "worktrees" / rid / "integration"
    if (git(integration, "rev-parse", "HEAD") != base
            or git(integration, "status", "--porcelain", "--untracked-files=all")):
        raise StateConflict("Accepted task recheck integration baseline changed")
    return record


def prepare_recheck(engine, rid, task, saved, base):
    """Reserve a new observation on the original source and immutable acceptance."""
    if saved.get("candidate_recheck"):
        require_recheck(engine, rid, task, saved, base)
        return saved
    ref = CandidateRef.model_validate(saved["candidate"])
    data = engine.authoring.candidates.execution_state(ref)
    environment = engine.store.get(rid, "candidate-environment/" + ref.id)
    if (not data.get("acceptance") or not data.get("commit")
            or data["spec"]["task"] != task.id or data["spec"]["origin"] != (task.origin_id or task.id)
            or data["spec"]["contracts"] != saved["contracts"] or data["baseline"]["commit"] != base
            or data["spec"]["allowed_paths"] != task.allowed_paths
            or data["spec"]["sensitive_paths"] != engine.config.load().sensitive_paths
            or not environment or environment.get("status") != "completed"
            or environment.get("final_seal") != ref.seal):
        raise StateConflict("Accepted task recheck needs its completed original environment and Git acceptance")
    permit = engine.recovery_policy.validate_consumption(rid, saved.get("recovery_permit"), expected={"recheck"})
    if (not permit or permit.get("phase") != "started"
            or task.id not in permit.get("outcome", {}).get("expected_tasks", [])
            or task.id in permit.get("outcome", {}).get("tasks", {})
            or permit.get("source_hash") != saved["source_hash"]
            or permit.get("plan_hash") != saved["contracts"]["plan"]
            or permit.get("task_scopes", {}).get(task.id) != task.allowed_paths):
        raise StateConflict("Prior acceptance cannot replace an exact unused task recheck permit")
    key = "candidate-task-recheck/" + digest([ref.model_dump(), saved["recovery_permit"], saved.get("observation_id")])
    record = {"version": 1, "candidate": ref.model_dump(), "candidate_record": data,
        "base": base, "contracts": saved["contracts"], "permit": permit, "source_hash": saved["source_hash"],
        "authority_sources": engine.authority.identity(rid), "previous": saved, "environment": environment,
        "rounds": engine.store.get(rid, "rounds/" + (task.origin_id or task.id)),
        "state": engine.store.get(rid, "task_state/" + task.id)}
    existing = engine.store.get(rid, key)
    if existing is not None and existing != record:
        raise StateConflict("Accepted task recheck reservation changed; preserve its original observation")
    engine.store.checkpoint(rid, key, record)
    updated = {**saved, "candidate_recheck": key}
    # The original commit is retained in the reservation; it is not the outcome
    # of this newly authorized observation, even if a recovery producer kept it.
    updated.pop("commit", None)
    require_recheck(engine, rid, task, updated, base)
    engine.store.checkpoint(rid, "develop/task/" + task.id, updated)
    return updated


def publication_guards(engine, rid, task, saved, base):
    record = require_recheck(engine, rid, task, saved, base)
    ref = CandidateRef.model_validate(saved["candidate"])
    return {saved["candidate_recheck"]: record, "workspace-candidate/" + ref.id: record["candidate_record"],
        saved["recovery_permit"]: record["permit"], "candidate-environment/" + ref.id: record["environment"],
        "rounds/" + (task.origin_id or task.id): record["rounds"], "task_state/" + task.id: record["state"],
        "develop/task/" + task.id: dict(saved)}, record["authority_sources"]


def require_completed(engine, rid, task, saved):
    """A cached task result must retain the new inspection, not only old acceptance."""
    try:
        record = engine.store.get(rid, saved["candidate_recheck"], {})
        receipt = engine.artifacts.json(saved["recheck_receipt"])
        checks = engine.artifacts.json(receipt["checks"])
        review = engine.artifacts.json(receipt["review"])
        ref = CandidateRef.model_validate(saved["candidate"])
        data = engine.authoring.candidates.execution_state(ref)
        permit = engine.store.get(rid, saved["recovery_permit"], {})
        result = permit.get("outcome", {}).get("tasks", {}).get(task.id, {})
        if (receipt.get("version") != 1 or receipt.get("candidate") != ref.model_dump()
                or receipt.get("reservation") != saved["candidate_recheck"]
                or receipt.get("original_acceptance") != data.get("acceptance")
                or record.get("candidate") != ref.model_dump() or record.get("contracts") != saved["contracts"]
                or record.get("authority_sources") != engine.authority.identity(rid)
                or checks.get("binding", {}).get("candidate") != ref.model_dump()
                or checks.get("checks") != saved.get("checks") or review.get("result") != saved.get("review")
                or saved.get("review", {}).get("approved") is not True
                or result.get("status") != "verified" or result.get("commit") != saved["commit"]
                or result.get("source_hash") != saved["source_hash"] or data.get("commit") != saved["commit"]):
            raise StateConflict("Completed task recheck lost its exact independent evidence")
        engine.authoring.candidates.verify_seal(ref, ref.seal)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Completed task recheck evidence is missing or corrupt") from exc
