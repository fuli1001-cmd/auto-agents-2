"""Exact approved task rename continuation; no new permit or legacy author."""
from pathlib import Path

from .candidate_workspace import CandidateRef, CandidateSpec
from .faults import StateConflict
from .models import TaskSpec
from .plan_candidates import validate_candidate_journal, validate_integrated_source, validate_snapshot
from .util import digest
from .workspace import path_allowed, tree_hash


def _permit_identity(permit):
    return digest({key: value for key, value in permit.items() if key not in {"phase", "outcome", "outcome_hash"}})


def require(engine, rid, task, base, plan, saved):
    receipt = saved.get("plan_successor")
    if not receipt:
        return
    value = engine.artifacts.json(receipt)
    if (engine.store.get(rid, value["owner"], {}).get("receipt") != receipt
            or value["task"] != task.model_dump() or value["incoming"] != base
            or value["plan_hash"] != digest(plan.model_dump())
            or engine.store.get(rid, value["journal"]) != value["activation"]
            or saved.get("recovery_permit") != value["permit"]
            or engine.authority.identity(rid) != value["authority"]):
        raise StateConflict("Plan task successor lost its exact activated contract or source owner")
    validate_snapshot(engine.store, rid, value["snapshot"])
    permit = engine.recovery_policy.validate_consumption(rid, value["permit"], expected={"repair"})
    if (_permit_identity(permit) != value["permit_identity"]
            or saved.get("phase") != "accepted" and (permit.get("phase") != "started"
                or task.id in permit.get("outcome", {}).get("tasks", {}))):
        raise StateConflict("Plan successor permit identity or consumption changed")


def prepare(engine, rid, task, base, plan, saved, contracts):
    previous = saved.get("previous_evidence", {})
    permit_key = saved.get("recovery_permit")
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={"repair"})
    transition = (permit or {}).get("authority_transition", {})
    journal_key = transition.get("journal")
    journal = engine.store.get(rid, journal_key, {}) if journal_key else {}
    if (saved.get("phase") != "pending" or previous.get("commit") or not journal_key
            or journal.get("output_protocol") != "workspace-files-v1" or journal.get("phase") != "activated"
            or not journal.get("handoff_completed") or journal.get("plan") != plan.model_dump()
            or journal.get("candidate_commit") != base or permit.get("phase") != "started"
            or task.id not in permit.get("outcome", {}).get("expected_tasks", [])
            or task.id in permit.get("outcome", {}).get("tasks", {})
            or permit.get("task_scopes", {}).get(task.id) != task.allowed_paths
            or permit.get("plan_hash") != digest(plan.model_dump())
            or transition.get("after") != engine.authority.identity(rid)):
        raise StateConflict("Changed candidate contract lacks an exact activated rename continuation")
    parent = CandidateRef.model_validate(saved["candidate"])
    data = engine.authoring.candidates.record(parent)
    old_id = data["spec"]["task"]
    old = next((TaskSpec.model_validate(row) for row in journal["previous_plan"]["tasks"] if row["id"] == old_id), None)
    snapshot = journal.get("snapshots", {}).get(old_id, {})
    history = engine.store.get(rid, f"plan_revision/history/{journal['base_revision']}", {})
    if (old is None or old_id == task.id or old_id not in journal["patch"].get("remove_tasks", [])
            or old.model_dump(exclude={"id"}) != task.model_dump(exclude={"id"})
            or data["spec"]["origin"] != (task.origin_id or task.id)
            or previous != history.get("tasks", {}).get("develop/task/" + old_id)
            or snapshot.get("state_hash") != digest(previous) or snapshot.get("candidate") != parent.model_dump()
            or previous.get("candidate") != parent.model_dump() or saved["contracts"] != previous.get("contracts")
            or data["spec"]["contracts"] != saved["contracts"]
            or saved["contracts"].get("task") != digest(old.model_dump())
            or saved["contracts"].get("plan") != digest(journal["previous_plan"])
            or previous.get("authority_sources") != transition.get("before")):
        raise StateConflict("Plan rename lost its original task, complete source snapshot or cumulative lineage")
    validate_integrated_source(engine.store, rid, journal, Path(journal["integration"]))
    if permit.get("source_hash") != tree_hash(Path(journal["integration"])):
        raise StateConflict("Plan successor permit belongs to another activated source")
    validate_candidate_journal(engine.store, rid, journal, lambda key: engine.store.get(rid, key))
    validate_snapshot(engine.store, rid, snapshot)
    seal = engine.authoring.candidates.verify_seal(parent, parent.seal)
    if any(any(entry and entry["kind"] == "file" for entry in (row["before"], row["after"]))
           and not path_allowed(row["path"], task.allowed_paths)
           for row in seal.author_delta):
        raise StateConflict("Retained rename source contains edits outside the unchanged task scope")
    # The source may have requested replanning before its first precheck. A
    # snapshot is not proof that modes, types, directories or scope are valid.
    if data["status"] in {"AUTHOR_SEALED", "INITIALIZED", "PRECHECKED"}:
        engine.authoring.candidates.precheck(parent)
    else:
        precheck = engine.artifacts.json(data.get("precheck", {}))
        if precheck.get("seal") != parent.seal or precheck.get("spec") != digest(data["spec"]):
            raise StateConflict("Retained rename source lacks a current complete precheck")
        engine.authoring.candidates._require_generated_scope(parent, data, seal)
    key = "candidate/plan-successor/" + digest([task.id, parent.model_dump(), base, permit_key])
    record = engine.store.get(rid, key)
    if record is None:
        recovery = engine.workspaces.snapshot_candidate(engine.authoring.candidates, parent)
        record = {"version": 1, "phase": "merging", "previous": saved, "snapshot": recovery}
        engine.store.checkpoint(rid, key, record)
        merged = engine.workspaces.merge_candidate_trees(engine.authoring.candidates, parent, recovery, base)
    elif record.get("phase") == "merging" and record.get("previous") == saved:
        with engine.store.connect() as db:
            rows = engine.store.checkpoint_rows_db(db, rid, prefix="candidate-baseline-merge/")
        matches = [row for _, row in rows if row.get("candidate") == parent.model_dump()
                   and row.get("incoming") == base and row.get("snapshot") == record["snapshot"]["commit"]]
        if len(matches) != 1:
            raise StateConflict("Plan successor merge outcome unknown; no repeated merge or author")
        merged = {**engine.artifacts.json(matches[0]["receipt"]), "receipt": matches[0]["receipt"]}
    else:
        raise StateConflict("Plan successor reservation changed; preserve its original source")
    if merged["conflicts"]:
        raise StateConflict("An exact task rename unexpectedly conflicts with accepted plan source; preserve both inputs")
    engine.authoring.candidates.require_initialization(CandidateSpec(run=rid, operation="develop/task/" + task.id,
        stage="implement", purpose="task_repair", generation=saved["generation"] + 1, task=task.id,
        origin=task.origin_id or task.id, allowed_paths=task.allowed_paths, contracts=contracts,
        sensitive_paths=engine.config.load().sensitive_paths, permits=[permit_key]), base, parent, merged)
    value = {"version": 1, "owner": key, "task": task.model_dump(), "incoming": base, "plan_hash": digest(plan.model_dump()),
             "journal": journal_key, "activation": journal, "snapshot": snapshot, "permit": permit_key,
             "permit_identity": _permit_identity(permit),
             "authority": transition["after"], "previous": saved, "merge": merged}
    receipt = engine.artifacts.put(value, "plan_task_successor")
    updated = {**saved, "phase": "rejected", "base": base, "contracts": contracts,
               "authority_sources": transition["after"], "baseline_initialization": merged, "plan_successor": receipt}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (engine.store.checkpoint_get_db(db, rid, "develop/task/" + task.id) != saved
                or engine.store.checkpoint_get_db(db, rid, journal_key) != journal
                or engine.store.checkpoint_get_db(db, rid, permit_key) != permit
                or engine.store.checkpoint_get_db(db, rid, key) != record):
            raise StateConflict("Plan successor inputs changed before consumer publication")
        engine.store._put(db, rid, key, {**record, "phase": "completed", "receipt": receipt})
        engine.store._put(db, rid, "develop/task/" + task.id, updated)
    return updated
