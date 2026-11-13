"""Bound continuation of an already persisted historical no-author inspection."""
from pathlib import Path

from .faults import StateConflict
from .models import ImplementationResult, parse_plan
from .util import digest
from .workspace import git, tree_hash


def admit(engine, rid, task, plan, saved, base):
    marker = saved.get("legacy_inspection")
    if not marker and (saved.get("phase") != "reverify" or saved.get("implementation")
                       or saved.get("patch") is not None or saved.get("recovery_permit")):
        return False
    if saved.get("phase") not in {"reverify", "applied", "tested"}:
        return False
    if ("output_protocol" in saved or saved.get("candidate") or saved.get("parent_candidate")
            or saved.get("previous_evidence", {}).get("output_protocol") or saved.get("recovery_permit")):
        return False
    store, key = engine.store, "develop/task/" + task.id
    work = Path(saved.get("workspace", ""))
    try:
        current_plan = parse_plan(store.get(rid, "plan"))
    except (ValueError, TypeError) as exc:
        raise StateConflict("Historical inspection has no current persisted plan") from exc
    if (store.get(rid, key) != saved or not work.is_absolute() or work != work.resolve()
            or not work.is_dir() or not work.is_relative_to(store.root / "worktrees" / rid)
            or not saved.get("source_hash") or current_plan != plan
            or next((row for row in plan.tasks if row.id == task.id), None) != task):
        raise StateConflict("Historical inspection lost its exact workspace, source or current task/plan")
    if any((store.root / "processes").glob("*.json")):
        raise StateConflict("Historical inspection awaits explicit process cleanup reconciliation")
    common = Path(git(work, "rev-parse", "--git-common-dir"))
    common = (work / common).resolve() if not common.is_absolute() else common.resolve()
    expected = Path(git(engine.project, "rev-parse", "--git-common-dir"))
    expected = (engine.project / expected).resolve() if not expected.is_absolute() else expected.resolve()
    if common != expected or Path(git(work, "rev-parse", "--show-toplevel")).resolve() != work:
        raise StateConflict("Historical inspection workspace is not controller-owned")
    with store.connect() as db:
        rows = store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
        if any(row.get("spec", {}).get("task") == task.id for _, row in rows):
            raise StateConflict("A workspace candidate cannot be downgraded to historical inspection")
    binding = {"task": digest(task.model_dump()), "plan": digest(plan.model_dump()), "workspace": str(work),
               "root": [work.stat().st_dev, work.stat().st_ino]}
    if marker:
        receipt = store.get(rid, marker, {})
        if (receipt.get("binding") != binding or receipt.get("version") != 1
                or marker != "legacy-inspection/" + digest(receipt)):
            raise StateConflict("Historical inspection receipt no longer binds this source and task")
        original = engine.artifacts.json(receipt["original"])
        if original.get("phase") != "reverify" or original.get("source_hash") != receipt.get("source_hash"):
            raise StateConflict("Historical inspection lost its original retained operation")
        if saved.get("implementation"):
            proposal = ImplementationResult.model_validate(saved["implementation"])
            if proposal.changes or proposal.replan_stage or proposal.recovery_request:
                raise StateConflict("Historical inspection cannot admit a new author proposal")
    source = tree_hash(work)
    if source != saved["source_hash"]:
        # Only the existing Git-before-checkpoint journal can explain this drift.
        journal = store.get(rid, f"recovery/task-baselines/{task.id}/" + digest([str(work), base])[:16], {})
        parents = git(work, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
        if (journal.get("phase") != "prepared" or journal.get("workspace") != str(work)
                or journal.get("base") != base or journal.get("previous_task") != saved
                or journal.get("source_hash") != saved["source_hash"]
                or set(parents) != {journal.get("snapshot"), base} or git(work, "status", "--porcelain")):
            raise StateConflict("Historical inspection has unknown changes; preserve the journal and user source")
    if not marker:
        with store.connect() as db:
            wire = store.checkpoint_wire_bytes_db(db, rid, key)
        receipt = {"version": 1, "binding": binding, "source_hash": saved["source_hash"],
                   "original": engine.artifacts.put(saved, "legacy_inspection_operation"),
                   "original_wire": engine.artifacts.put(wire, "legacy_operation_wire")}
        marker = "legacy-inspection/" + digest(receipt)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (store.checkpoint_wire_bytes_db(db, rid, key) != wire
                    or parse_plan(store.checkpoint_get_db(db, rid, "plan")) != plan
                    or tree_hash(work) != source):
                raise StateConflict("Historical inspection inputs changed before reservation")
            store._put(db, rid, marker, receipt)
            store._put(db, rid, key, {**saved, "legacy_inspection": marker})
    return True
