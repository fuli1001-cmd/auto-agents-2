"""Move retained, unfinished candidates onto the current dependency baseline."""
from __future__ import annotations

from .errors import AA2Error, IntegrationConflict
from .readview import public_files
from .util import digest
from .workspace import git, path_allowed, tree_hash


def require_accepted_lineage(engine, rid, previous, base):
    from .faults import StateConflict
    integration = engine.store.root / "worktrees" / rid / "integration"
    if (not integration.is_dir() or git(integration, "rev-parse", "HEAD") != base
            or git(integration, "status", "--porcelain", "--untracked-files=all")
            or not engine.workspaces.is_ancestor(previous, base)):
        raise StateConflict("Candidate repair baseline is not the current accepted integration lineage")


def prepare_candidate_repair(engine, rid, task, saved, base, *, recheck=False):
    """Carry a sealed rejected source into an already authorized repair attempt."""
    from pathlib import Path

    from .candidate_workspace import CandidateRef, CandidateSpec, source_identity_scope
    from .faults import StateConflict
    if recheck:
        permit = engine.recovery_policy.validate_consumption(rid, saved.get("recovery_permit"), expected={"recheck"})
        if (saved.get("phase") != "reverify" or not permit or permit.get("phase") != "started"
                or task.id not in permit.get("outcome", {}).get("expected_tasks", [])
                or task.id in permit.get("outcome", {}).get("tasks", {})
                or permit.get("task_scopes", {}).get(task.id) != task.allowed_paths):
            raise StateConflict("Candidate baseline recheck lacks its exact unused inspection permit")
    elif saved.get("phase") != "rejected" or not engine.recovery_policy.task_authorized(rid, saved, task):
        raise StateConflict("Candidate baseline change requires the existing scoped repair authorization")
    require_accepted_lineage(engine, rid, saved["base"], base)
    ref = CandidateRef.model_validate(saved["candidate"])
    candidates = engine.authoring.candidates
    data = candidates.record(ref)
    if (ref.run != rid or data["spec"]["task"] != task.id or data["spec"]["origin"] != (task.origin_id or task.id)
            or data["spec"]["allowed_paths"] != task.allowed_paths or data["baseline"]["commit"] != saved["base"]
            or data["spec"]["contracts"] != saved["contracts"] or saved.get("workspace") != ref.source
            or data["spec"]["sensitive_paths"] != engine.config.load().sensitive_paths):
        raise StateConflict("Retained task source no longer matches its original repair scope")
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        if tree_hash(Path(ref.source)) != saved["source_hash"]:
            raise StateConflict("Retained candidate changed before baseline repair")
    merged = saved.get("baseline_initialization")
    if merged is None:
        snapshot = engine.workspaces.snapshot_candidate(candidates, ref)
        merged = engine.workspaces.merge_candidate_trees(candidates, ref, snapshot, base)
        saved = {**saved, "baseline_initialization": merged}
        engine.store.checkpoint(rid, "develop/task/" + task.id, saved)
    if merged.get("candidate") != ref.model_dump() or merged.get("incoming") != base:
        raise StateConflict("Retained baseline merge belongs to different inputs")
    if any(not path_allowed(row["path"], task.allowed_paths) for row in merged.get("conflicts", [])):
        raise StateConflict("Baseline conflict is outside the existing task repair scope")
    if recheck and merged.get("conflicts"):
        raise StateConflict("A baseline conflict needs scoped author repair, not an inspection permit")
    scope = CandidateSpec.model_validate({**data["spec"], "purpose": "merge_repair" if merged.get("conflicts") else "task_repair"})
    candidates.require_initialization(scope, base, ref, merged)
    return saved


def prepare_candidate_recheck(engine, rid, task, saved, base, state):
    """Initialize an owned merged source for fresh checks, without another writer."""
    from pathlib import Path

    from .candidate_workspace import CandidateRef, CandidateSpec, source_identity_scope
    from .faults import StateConflict
    from .models import ImplementationMetadata
    saved = prepare_candidate_repair(engine, rid, task, saved, base, recheck=True)
    parent = CandidateRef.model_validate(saved["candidate"])
    candidates = engine.authoring.candidates
    previous = candidates.record(parent)
    identity = digest([parent.model_dump(), base, saved["recovery_permit"], state["revision"]])
    key = "candidate-baseline-recheck/" + identity
    record = engine.store.get(rid, key)
    if record is None:
        spec = CandidateSpec.model_validate({**previous["spec"], "operation": key,
            "purpose": "implementation", "revision": str(state["revision"]),
            "permits": [saved["recovery_permit"]]})
        engine.store.checkpoint(rid, key, {"version": 1, "phase": "creating", "parent": parent.model_dump(),
            "incoming": base, "spec": spec.model_dump(), "previous": saved})
        ref = candidates.create(spec, base, parent=parent, initialization=saved["baseline_initialization"])
        record = {"version": 1, "phase": "created", "parent": parent.model_dump(), "incoming": base,
                  "spec": spec.model_dump(), "previous": saved, "candidate": ref.model_dump()}
        engine.store.checkpoint(rid, key, record)
    if record.get("phase") not in {"created", "initialized"} or record.get("previous") != saved:
        raise StateConflict("Baseline recheck initialization is unknown or changed; preserve its reservation")
    ref = CandidateRef.model_validate(record["candidate"])
    if candidates.record(ref)["status"] == "PREPARED":
        candidates.initialize_recheck(ref)
    candidates.require_initialization_observation(ref, candidates.record(ref))
    with source_identity_scope(ref, previous["spec"]["sensitive_paths"], candidates.record(ref)["placeholders"]):
        source = tree_hash(Path(ref.source))
    updated = {"output_protocol": "workspace-files-v1", "phase": "sealed", "candidate": ref.model_dump(),
        "workspace": ref.source, "source_hash": source, "base": base, "contracts": saved["contracts"],
        "authority_sources": saved.get("authority_sources"), "generation": saved["generation"],
        "request": saved["request"], "previous_evidence": saved, "author_input": saved.get("author_input"),
        "recovery_permit": saved["recovery_permit"], "observation_id": saved.get("observation_id"),
        "implementation": ImplementationMetadata(summary="Controller re-verification of retained merged source").model_dump(),
        "baseline_recheck": key}
    engine.store.checkpoints(rid, {key: {**record, "phase": "initialized"}, "develop/task/" + task.id: updated})
    return updated


def refresh_task_baseline(engine, rid, task, saved, work, base, revision):
    store, manager = engine.store, engine.workspaces
    task_key = "develop/task/" + task.id
    identity = digest([str(work), base])[:16]
    key = f"recovery/task-baselines/{task.id}/{identity}"
    record = store.get(rid, key)
    prior_feedback = {**saved.get("feedback", {}), **{k: saved[k] for k in (
        "checks", "review", "environment_error", "environment_failure", "candidate_error") if k in saved}}
    at_base = manager.is_ancestor(base, git(work, "rev-parse", "HEAD"))
    if record and record["phase"] in {"merged", "repair"} and not at_base:
        raise AA2Error("Completed dependency refresh no longer matches the task workspace; preserve its history")
    if (not record and at_base) or record and record["phase"] in {"merged", "repair"}:
        return saved, work
    if not record:
        expected = saved.get("source_hash") or saved.get("previous_evidence", {}).get("source_hash")
        source = tree_hash(work)
        if expected and source != expected or not expected and git(work, "status", "--porcelain"):
            raise AA2Error("Retained task changed outside its recorded candidate; preserve user edits before updating dependencies")
        ref = f"refs/aa2/{rid}/task-baselines/{task.id}/{identity}"
        snapshot = manager.checkpoint(work, ref, "aa2: preserve unfinished task before dependency refresh")
        if git(work, "status", "--porcelain"):
            raise AA2Error("Unarchived task files remain; preserve them before updating dependencies")
        record = {"version": 1, "phase": "prepared", "base": base, "workspace": str(work),
                  "snapshot": snapshot, "recovery_ref": ref, "source_hash": source, "previous_task": saved}
        store.checkpoint(rid, key, record)
    if record["workspace"] != str(work) or record["base"] != base:
        raise AA2Error("Task baseline journal identity changed")
    if not at_base:
        if tree_hash(work) != record["source_hash"] or git(work, "rev-parse", "HEAD") != record["snapshot"]:
            raise AA2Error("Retained candidate changed during dependency refresh; preserve both snapshots")
        try:
            manager.integrate(work, base)
        except IntegrationConflict as exc:
            # integrate aborts a failed merge. Keep the original worktree and ref;
            # ask the existing scoped implementation task to reconcile its candidate
            # against the accepted dependency code in a new, isolated worktree.
            if (tree_hash(work) != record["source_hash"]
                    or git(work, "rev-parse", "HEAD") != record["snapshot"]):
                raise AA2Error("Failed dependency merge did not restore its snapshot; preserve the workspace") from exc
            sources = []
            for path in public_files(work, engine.config.load().sensitive_paths):
                relative = path.relative_to(work).as_posix()
                if path_allowed(relative, task.allowed_paths):
                    try:
                        sources.append({"path": relative, "content": path.read_bytes().decode("utf-8")})
                    except UnicodeError:
                        continue
            artifact = engine.artifacts.put({"snapshot": record["snapshot"], "files": sources,
                "previous_proposal": record["previous_task"].get("implementation")}, "retained-task-candidate")
            fresh = manager.allocate(rid, f"{task.id}-r{revision}-{base[:8]}-repair", base)
            engine.resources.register(fresh, "worktree", rid)
            if git(fresh, "rev-parse", "HEAD") != base or git(fresh, "status", "--porcelain"):
                raise AA2Error("Dependency repair workspace has unknown changes; preserve it before retrying")
            feedback = {**prior_feedback, "baseline_refresh": {
                "reason": "Reconcile the retained candidate with current dependency code within the existing task scope. Preserve accepted dependency fixes.",
                "incoming_base": base, "retained_candidate": artifact, "recovery_ref": record["recovery_ref"]}}
            updated = {"phase": "rejected", "workspace": str(fresh), "source_hash": tree_hash(fresh),
                       "revision": revision, "feedback": feedback, "recovery_permit": saved.get("recovery_permit")}
            if saved.get("legacy_inspection"):
                updated["legacy_inspection"] = saved["legacy_inspection"]
            store.checkpoints(rid, {key: {**record, "phase": "repair", "retained_candidate": artifact,
                                          "repair_workspace": str(fresh)}, task_key: updated})
            store.event(rid, "task.baseline_refreshed", {"task": task.id, "base": base, "action": "repair", "journal": key})
            return updated, fresh
    # If the process stopped after git merge but before SQLite publication, the
    # exact parents identify our completed merge. A later user commit is unknown.
    parents = git(work, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    if set(parents) != {record["snapshot"], base} or git(work, "status", "--porcelain"):
        raise AA2Error("Dependency merge has unknown changes; preserve the journal and workspace")
    state = store.get(rid, "task_state/" + task.id, {})
    # A rejected observation on an accepted implementation can be checked again
    # after an actual dependency merge. It is not permission to edit that task.
    accepted_input = (saved.get("phase") == "rejected" and state.get("implementation") == "accepted"
                      and state.get("evidence") in {"stale", "failed"})
    phase = "reverify" if saved.get("phase") in {"applied", "tested", "reverify"} or accepted_input else "rejected"
    updated = {"phase": phase, "workspace": str(work), "revision": revision, "source_hash": tree_hash(work),
               "recovery_permit": saved.get("recovery_permit"),
               "feedback": {**prior_feedback, "baseline_refresh": {
                   "incoming_base": base, "reason": "Dependencies merged into the preserved task workspace. This does not establish implementation completeness or acceptance; continue from the recorded task state with fresh verification.",
                   "recovery_ref": record["recovery_ref"]}}}
    if saved.get("legacy_inspection"):
        updated["legacy_inspection"] = saved["legacy_inspection"]
    from .task_feedback import retained_author_input
    original_input = retained_author_input(rid, task, saved)
    if original_input is not None:
        # Reverification may have wrapped the original record in previous_evidence.
        # A later implementation attempt captures its own updated input.
        updated["author_input"] = original_input
    store.checkpoints(rid, {key: {**record, "phase": "merged", "merged_commit": git(work, "rev-parse", "HEAD")}, task_key: updated})
    store.event(rid, "task.baseline_refreshed", {"task": task.id, "base": base, "action": phase, "journal": key})
    return updated, work
