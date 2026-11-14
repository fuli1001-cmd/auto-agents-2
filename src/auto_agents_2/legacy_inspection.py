"""Bound continuation of an already persisted historical no-author inspection."""
from pathlib import Path

from .faults import StateConflict
from .models import ImplementationResult, parse_plan
from .util import digest
from .workspace import git, tree_hash


def record_observation(engine, rid, task, saved, commands, checks, work, environment):
    """Bind the actual completed inspection, including unsuccessful/unknown evidence."""
    from .evidence import assess_observation
    from .review_evidence import consumer_key
    values = [row.model_dump() for row in checks]
    consumer = engine.store.get(rid, consumer_key(task), {})
    if consumer.get("checks") != values or consumer.get("observation") != digest(values):
        raise StateConflict("Historical inspection observation differs from its completed producer")
    record = {"version": 1, "inspection": saved["legacy_inspection"], "workspace": str(work),
        "source_hash": saved["source_hash"], "commands": [row.model_dump() for row in commands], "checks": values,
        "environment": {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
            "resolution": environment.resolution, "candidate_source": environment.candidate_source},
        "assessments": [vars(assess_observation(command, result, work, environment, engine.artifacts))
                        for command, result in zip(commands, checks)]}
    key = "legacy-inspection-observation/" + digest(record)
    engine.store.checkpoint(rid, key, record)
    return key


def require_observation(engine, rid, task, saved, work, plan, *, merged=False):
    from .diagnostics import references
    from .environment import Environment
    from .evidence import assess_observation
    from .models import CheckResult
    commands = engine._task_commands(rid, task, work, plan)
    key = saved.get("legacy_inspection_observation", "")
    record = engine.store.get(rid, key, {})
    values = saved.get("checks", [])
    if (not record or key != "legacy-inspection-observation/" + digest(record)
            or record.get("version") != 1 or record.get("inspection") != saved.get("legacy_inspection")
            or record.get("workspace") != str(work) or record.get("source_hash") != saved.get("source_hash")
            or record.get("commands") != [row.model_dump() for row in commands]
            or record.get("checks") != values or len(commands) != len(values)
            or len(record.get("assessments", [])) != len(values)
            or not values or any(not row.get("valid") for row in record["assessments"])
            or not any(not row.get("passed") for row in record["assessments"])):
        raise StateConflict("Historical inspection has no complete source-bound failing observation")
    raw = record["environment"]
    environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
    if not engine.environments.valid(environment.prefix, environment.fingerprint):
        raise StateConflict("Historical inspection environment changed; no installation retry is authorized")
    for ref in references(values):
        if not engine.artifacts.released(ref):
            engine.artifacts.bytes(ref)
    if not merged:
        assessments = [assess_observation(command, CheckResult.model_validate(value), work, environment, engine.artifacts)
                       for command, value in zip(commands, values)]
        if any(not row.valid for row in assessments):
            raise StateConflict("Historical inspection evidence or execution inputs changed")


def repair_admission(engine, rid, task, plan, saved):
    """Recognize only the owned inspection -> conflict -> scoped repair chain."""
    marker = saved.get("legacy_inspection")
    if not marker:
        return None
    store = engine.store
    receipt = store.get(rid, marker, {})
    if receipt.get("version") != 1 or marker != "legacy-inspection/" + digest(receipt):
        raise StateConflict("Historical repair lost its owned inspection receipt")
    original = engine.artifacts.json(receipt["original"])
    binding = receipt["binding"]
    old = Path(binding["workspace"])
    common = Path(git(old, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    expected = Path(git(engine.project, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if common.resolve() != expected.resolve() or Path(git(old, "rev-parse", "--show-toplevel")) != old:
        raise StateConflict("Historical inspection repair source lost controller Git ownership")
    refresh = saved.get("feedback", {}).get("baseline_refresh", {})
    incoming = refresh.get("incoming_base")
    key = f"recovery/task-baselines/{task.id}/" + digest([str(old), incoming])[:16]
    journal = store.get(rid, key, {})
    previous = journal.get("previous_task", {})
    retained = engine.artifacts.json(journal["retained_candidate"]) if journal.get("retained_candidate") else {}
    if (saved.get("phase") != "rejected" or original.get("phase") != "reverify"
            or original.get("implementation") or original.get("patch") is not None or original.get("recovery_permit")
            or binding.get("task") != digest(task.model_dump()) or binding.get("plan") != digest(plan.model_dump())
            or original.get("workspace") != str(old) or receipt.get("source_hash") != original.get("source_hash")
            or old != old.resolve() or not old.is_relative_to(store.root / "worktrees" / rid)
            or [old.stat().st_dev, old.stat().st_ino] != binding.get("root")
            or journal.get("version") != 1 or journal.get("phase") != "repair"
            or journal.get("workspace") != str(old) or journal.get("repair_workspace") != saved.get("workspace")
            or journal.get("base") != incoming or previous.get("legacy_inspection") != marker
            or {k: v for k, v in previous.items() if k != "legacy_inspection"} != original
            or journal.get("source_hash") != receipt["source_hash"] or tree_hash(old) != receipt["source_hash"]
            or git(old, "rev-parse", "HEAD") != journal.get("snapshot")
            or git(engine.project, "rev-parse", journal.get("recovery_ref", "")) != journal.get("snapshot")
            or refresh.get("recovery_ref") != journal.get("recovery_ref")
            or refresh.get("retained_candidate") != journal.get("retained_candidate")
            or retained.get("snapshot") != journal.get("snapshot")
            or git(Path(saved["workspace"]), "rev-parse", "HEAD") != incoming):
        raise StateConflict("Historical inspection repair source, scope or baseline journal changed")
    return {"keys": [marker, key], "workspace": str(old), "root": binding["root"],
            "head": journal["snapshot"], "source_hash": receipt["source_hash"],
            "inspection": marker, "journal": key, "retained_candidate": journal["retained_candidate"]}


def admit(engine, rid, task, plan, saved, base):
    marker = saved.get("legacy_inspection")
    if not marker and (saved.get("phase") != "reverify" or saved.get("implementation")
                       or saved.get("patch") is not None or saved.get("recovery_permit")):
        return False
    if saved.get("phase") not in {"reverify", "applied", "tested", "rejected"}:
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
        if saved.get("phase") == "rejected":
            from .task_repair_order import _accepted_input, _history
            state = store.get(rid, "task_state/" + task.id, {})
            checks = saved.get("checks", [])
            consumer = store.get(rid, "develop/review-evidence/" + task.id, {})
            integration = store.root / "worktrees" / rid / "integration"
            journal = store.get(rid, f"recovery/task-baselines/{task.id}/" + digest([str(work), base])[:16], {})
            parents = git(work, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
            merged = (journal.get("phase") == "prepared" and journal.get("workspace") == str(work)
                and journal.get("base") == base and journal.get("previous_task") == saved
                and journal.get("source_hash") == saved["source_hash"]
                and set(parents) == {journal.get("snapshot"), base}
                and not git(work, "status", "--porcelain", "--untracked-files=all"))
            if (state.get("implementation") != "accepted" or state.get("evidence") != "failed"
                    or not checks or not any(row.get("exit_code") not in (None, 0) for row in checks)
                    or any(row.get("source_hash") != saved["source_hash"] for row in checks)
                    or consumer.get("phase") != "pending" or consumer.get("checks") != checks
                    or consumer.get("observation") != digest(checks)
                    or not integration.is_dir() or git(integration, "rev-parse", "HEAD") != base
                    or git(integration, "status", "--porcelain", "--untracked-files=all")
                    or not merged and engine.workspaces.is_ancestor(base, git(work, "rev-parse", "HEAD"))
                    or not _accepted_input(engine, rid, task, plan, base, _history(store, rid))):
                raise StateConflict("Rejected historical inspection needs exact failed evidence and an advanced accepted baseline")
            require_observation(engine, rid, task, saved, work, plan, merged=merged)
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
