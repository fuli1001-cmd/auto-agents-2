"""Recheck sealed task bytes without reopening the writer."""
from pathlib import Path

from .candidate_workspace import CandidateRef, source_identity_scope
from .faults import StateConflict
from .recovery_identity import binding_matches_failure
from .util import digest
from .workspace import git, tree_hash


def unfinished_guards(get, ref, saved, data):
    """Verify the dispatched recheck and the original unfinished consumer."""
    task_id = data["spec"]["task"]
    task_key = "develop/task/" + task_id
    marker = saved.get("unfinished_recheck") or {}
    token = saved.get("observation_id")
    if (not isinstance(token, list) or len(token) != 4 or token[0] != "recheck"
            or type(token[2]) is not int or token[3] != task_id):
        raise StateConflict("Unfinished task recheck lost its dispatched observation")
    dispatch_key = f"recovery/completed/{token[1]}/{token[2]}"
    dispatch = get(dispatch_key) or {}
    previous = dispatch.get("previous_tasks", {}).get(task_key) or {}
    permit_key = saved.get("recovery_permit")
    permit = get(permit_key or "") or {}
    binding_key = (permit_key or "").replace("/permits/", "/authorization-inputs/", 1)
    binding = get(binding_key) or {}
    failure = dispatch.get("failure") or {}
    environment_key = "candidate-environment/" + ref.id
    environment = get(environment_key) or {}
    lifecycle_key = "workspace-candidate/" + ref.id
    if (marker != {"dispatch": dispatch_key, "environment": environment}
            or not permit_key or not permit_key.startswith("recovery/permits/")
            or dispatch.get("phase") != "dispatched" or dispatch.get("permit") != permit_key
            or dispatch.get("decision", {}).get("action") != "recheck"
            or failure.get("id") != token[1] or failure != saved.get("feedback", {}).get("failure")
            or permit.get("action", {}).get("action") != "recheck" or permit["action"].get("failure_id") != token[1]
            or not binding_matches_failure(binding, failure)
            or permit.get("phase") != "started"
            or task_id not in permit.get("outcome", {}).get("expected_tasks", [])
            or task_id in permit.get("outcome", {}).get("tasks", {})
            or permit.get("source_hash") != dispatch.get("evidence_source_hash")
            or binding.get("source_hash") != permit.get("source_hash")
            or permit.get("plan_hash") != saved["contracts"].get("plan")
            or binding.get("plan_hash") != permit.get("plan_hash")
            or permit.get("task_scopes", {}).get(task_id) != data["spec"]["allowed_paths"]
            or permit.get("authority_sources") != saved.get("authority_sources")
            or previous.get("commit") or previous.get("phase") not in {"sealed", "execution_ready", "tested", "rejected"}
            or previous.get("candidate") != ref.model_dump() or saved.get("candidate") != ref.model_dump()
            or any(previous.get(name) != saved.get(name) for name in
                   ("workspace", "base", "contracts", "generation", "implementation", "source_hash"))
            or saved.get("contracts") != data["spec"]["contracts"]
            or get(lifecycle_key) != data or not data.get("execution_gate")
            or environment.get("status") != "completed" or environment.get("final_seal") != ref.seal
            or any(row.get("environment_hash") != environment["environment"]["fingerprint"]
                   for row in previous.get("checks", []))):
        raise StateConflict("Unfinished task recheck lost its exact source, preparation or unused permit")
    return {dispatch_key: dispatch, permit_key: permit, binding_key: binding, environment_key: environment,
            lifecycle_key: data, task_key: get(task_key), "task_state/" + task_id: get("task_state/" + task_id)}


def require_unfinished(engine, rid, task, saved, base):
    ref = CandidateRef.model_validate(saved["candidate"])
    candidates = engine.authoring.candidates
    data = candidates.execution_state(ref)
    engine.recovery_policy.validate_consumption(rid, saved["recovery_permit"], expected={"recheck"})
    guards = unfinished_guards(lambda key: engine.store.get(rid, key), ref, saved, data)
    sources = engine.authority.identity(rid)
    if (ref.run != rid or saved["workspace"] != ref.source or saved["base"] != base
            or data["baseline"]["commit"] != base or data["spec"]["task"] != task.id
            or data["spec"]["origin"] != (task.origin_id or task.id)
            or data["spec"]["allowed_paths"] != task.allowed_paths
            or data["spec"]["sensitive_paths"] != engine.config.load().sensitive_paths
            or saved["authority_sources"] != sources):
        raise StateConflict("Unfinished task recheck no longer matches the active task and authority")
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        candidates.verify_seal(ref, ref.seal)
        if tree_hash(Path(ref.source)) != saved["source_hash"]:
            raise StateConflict("Unfinished task recheck source changed")
    return guards, sources


def _prepare_unfinished(engine, rid, task, saved, base, ref):
    from .review_authority import source_identity

    token = saved.get("observation_id")
    if not isinstance(token, list) or len(token) != 4:
        raise StateConflict("Unfinished task recheck requires a dispatched observation")
    dispatch_key = f"recovery/completed/{token[1]}/{token[2]}"
    environment = engine.store.get(rid, "candidate-environment/" + ref.id)
    updated = {**saved, "phase": "execution_ready",
               "unfinished_recheck": {"dispatch": dispatch_key, "environment": environment}}
    guards, sources = require_unfinished(engine, rid, task, updated, base)
    task_key = "develop/task/" + task.id
    if guards[task_key] != saved:
        raise StateConflict("Unfinished task recheck consumer changed before reservation")
    integration = engine.store.root / "worktrees" / rid / "integration"
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        def get(key):
            if key == "authority/submitted-answers":
                return engine.store._submitted_answers(db, rid)
            return engine.store.checkpoint_get_db(db, rid, key)
        if (any(get(key) != value for key, value in guards.items()) or source_identity(get) != sources
                or git(integration, "rev-parse", "HEAD") != base
                or git(integration, "status", "--porcelain", "--untracked-files=all")):
            raise StateConflict("Unfinished task recheck reservation changed")
        engine.store._put(db, rid, task_key, updated)
    return updated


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
    """Reserve an inspection or the next first-acceptance observation on the same source."""
    if saved.get("candidate_recheck"):
        require_recheck(engine, rid, task, saved, base)
        return saved
    ref = CandidateRef.model_validate(saved["candidate"])
    data = engine.authoring.candidates.execution_state(ref)
    if not data.get("acceptance") and not data.get("commit") and not saved.get("commit"):
        return _prepare_unfinished(engine, rid, task, saved, base, ref)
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
