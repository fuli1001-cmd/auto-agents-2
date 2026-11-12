"""Read-only capture of an exactly authorized historical task source.

This receipt is an unaccepted input observation. It neither resumes a writer nor
claims that unknown processes, private inputs or runtime materials are reconciled.
"""
import stat
from pathlib import Path

from .candidate_workspace import collect, directory_identity
from .faults import StateConflict
from .models import ImplementationResult, parse_plan
from .safe_files import read_regular
from .util import digest
from .workspace import GENERATED_DIRECTORIES, git, tree_hash, validate_prepared


def capture_task(engine, rid, task, plan, saved):
    store = engine.store
    operation = "develop/task/" + task.id
    if store.get(rid, operation) != saved:
        raise StateConflict("Legacy capture no longer names the stored task operation")
    if ("output_protocol" in saved or saved.get("candidate") or saved.get("parent_candidate")
            or saved.get("previous_evidence", {}).get("output_protocol") or saved.get("phase") != "rejected"):
        raise StateConflict("Legacy capture requires an explicit stopped historical task")
    invocation = store.get(rid, "invocation/" + operation, {})
    raw = invocation.get("result")
    if (not isinstance(raw, dict) or "changes" not in raw or "output_protocol" in raw
            or invocation.get("workspace_access") or saved.get("implementation", raw) != raw):
        raise StateConflict("Legacy capture lacks its exact terminal JSON operation")
    ImplementationResult.model_validate(raw)
    work = Path(saved.get("workspace", ""))
    if (not work.is_absolute() or work != work.resolve() or not work.is_dir()
            or not work.is_relative_to(store.root / "worktrees" / rid)
            or parse_plan(store.get(rid, "plan")) != plan
            or next((item for item in plan.tasks if item.id == task.id), None) != task):
        raise StateConflict("Legacy task workspace or current plan no longer matches")
    permit_key = saved.get("recovery_permit")
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={"repair"})
    if (not permit or permit.get("phase") != "started"
            or task.id not in permit.get("outcome", {}).get("expected_tasks", [])
            or task.id in permit.get("outcome", {}).get("tasks", {})
            or permit.get("task_scopes", {}).get(task.id) != task.allowed_paths
            or permit.get("plan_hash") != digest(plan.model_dump())
            or not saved.get("source_hash") or permit.get("source_hash") != saved["source_hash"]
            or tree_hash(work) != saved["source_hash"]):
        raise StateConflict("Legacy capture lost its exact unused source/plan/scope permit")
    # No inference from absent PIDs, and no process-record deletion as a side effect.
    if any((store.root / "processes").glob("*.json")):
        raise StateConflict("Legacy capture awaits explicit process cleanup reconciliation")
    for path in work.rglob("*"):
        if path.name in GENERATED_DIRECTORIES:
            raise StateConflict("Legacy runtime material needs its owned-input reconciliation before capture")
    for row in validate_prepared(work, saved.get("patch", [])):
        path = work / row["path"]
        current = digest(read_regular(path, 64 * 1024 * 1024)) if path.is_file() else None
        if current != row["after"]:
            raise StateConflict("Historical prepared operation is not fully applied; continue its exact old recovery")
    marker = work / ".git"
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise StateConflict("Legacy Git marker is not its owned regular worktree pointer")
    marker_binding = {"identity": [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
                      "hash": digest(read_regular(marker, 4096))}
    common = Path(git(work, "rev-parse", "--git-common-dir"))
    common = (work / common).resolve() if not common.is_absolute() else common.resolve()
    expected = Path(git(engine.project, "rev-parse", "--git-common-dir"))
    expected = (engine.project / expected).resolve() if not expected.is_absolute() else expected.resolve()
    if common != expected or Path(git(work, "rev-parse", "--show-toplevel")).resolve() != work:
        raise StateConflict("Legacy source is not this controller's Git worktree")
    head = git(work, "rev-parse", "HEAD")
    root = [*directory_identity(work), stat.S_IMODE(work.stat().st_mode)]
    with store.connect() as db:
        wires = {key: store.checkpoint_wire_bytes_db(db, rid, key) for key in (operation, "invocation/" + operation, permit_key)}
    if any(value is None for value in wires.values()):
        raise StateConflict("Legacy source lost its original checkpoint bytes")
    bindings = {key: digest(value) for key, value in wires.items()}
    entries = collect(work, engine.artifacts, sensitive_paths=engine.config.load().sensitive_paths,
                      expected_root=root, legacy_git_marker=marker_binding)
    if any(entry["kind"] not in {"file", "directory"}
           or entry["mode"] not in ({0o755} if entry["kind"] == "directory" else {0o644, 0o755})
           for entry in entries.values()):
        raise StateConflict("Legacy input contains an unsupported type or mode; preserve it without a new writer")
    if tree_hash(work) != saved["source_hash"] or git(work, "rev-parse", "HEAD") != head:
        raise StateConflict("Legacy source changed during complete capture")
    with store.connect() as db:
        if any((wire := store.checkpoint_wire_bytes_db(db, rid, key)) is None or digest(wire) != value
               for key, value in bindings.items()):
            raise StateConflict("Legacy operation or permit changed during capture")
    receipt = engine.artifacts.put({"version": 1, "kind": "unaccepted_legacy_task_source", "run": rid,
        "task": task.id, "origin": task.origin_id or task.id, "workspace": str(work), "source_hash": saved["source_hash"],
        "head": head, "root_identity": root, "git_marker": marker_binding,
        "task_hash": digest(task.model_dump()), "plan_hash": digest(plan.model_dump()), "permit": permit_key,
        "wire_bindings": bindings, "original_wires": {key: engine.artifacts.put(value, "legacy_operation_wire")
            for key, value in wires.items()}, "entries": entries}, "legacy_source_observation")
    store.checkpoint(rid, "legacy-source-capture/" + receipt["hash"], {"version": 1, "receipt": receipt})
    return receipt
