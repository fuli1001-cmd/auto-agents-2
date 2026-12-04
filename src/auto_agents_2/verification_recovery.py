"""Recheck old Playwright observations launched through the controller's backing path."""
from pathlib import Path

from .candidate_workspace import CandidateRef, execution_scope
from .errors import VerificationPreparationError
from .faults import StateConflict
from .task_protection_diagnosis import completed_verification, failed_checks, formal_check_failure
from .test_reports import node_launcher, resolve_node_launcher
from .util import digest


def launcher_path_repair(engine, run, failure, active, work):
    """Recognize the old duplicate-module outcome, with no observed test execution."""
    if not formal_check_failure(active["failure"]) or failure.kind != "evidence":
        return None
    failed = [row for row in failure.evidence.get("checks", []) if row.get("exit_code")]
    if not failed or any(
        row.get("test_runner") != "playwright" or row.get("tests") != 0 or row.get("test_ids")
        or row.get("report_status") != "invalid" or row.get("process_exit_code") != 1
        or "test_report_invalid" not in row.get("failure_reasons", [])
        or "Playwright Test did not expect test.describe.configure() to be called here." not in (row.get("output") or "")
        or "No tests found." not in (row.get("output") or "")
        for row in failed
    ):
        return None
    store, candidates = engine.store, engine.authoring.candidates
    task = store.get(run, "develop/task/" + failure.task_id, {})
    if task.get("phase") != "rejected" or not task.get("candidate"):
        return None
    ref = CandidateRef.model_validate(task["candidate"])
    if ref.run != run or Path(ref.source) != work:
        raise StateConflict("Playwright repair no longer matches the rejected task source")
    data = candidates.record(ref)
    verification_key = completed_verification(store, ref, active["failure"])
    rows = failed_checks(lambda key: store.get(run, key), ref, data, task, active["failure"], verification_key)
    proof = rows[verification_key]
    from .candidate_workspace import ExecutionBinding, execution_path
    binding = ExecutionBinding.model_validate(proof["binding"])
    if candidates.execution_binding(ref, binding.commands, environment=binding.environment) != binding:
        raise StateConflict("Playwright repair lost its original formal execution binding")
    commands = {(row["cwd"], tuple(row["argv"])) for row in binding.commands}
    with execution_scope(binding, candidates):
        for row in failed:
            cwd = work / row["cwd"]
            argv = row["argv"]
            actual = (row.get("effective_argv") or [""])[0]
            if (row["cwd"], tuple(argv)) not in commands or not node_launcher(argv):
                return None
            try:
                mounted = Path(resolve_node_launcher(argv, cwd)[0])
            except VerificationPreparationError:
                return None
            if Path(actual) != execution_path(mounted) or Path(actual) == mounted:
                return None
    return {"version": 1, "verification": verification_key, "checks": digest(task["checks"])}


def superseded_diagnosis(engine, run, active, failure):
    """Return a diagnosis that never reached any provider launch boundary."""
    if not active.get("diagnosis_round"):
        return None
    store = engine.store
    operation = f"recovery/diagnose/{failure.id}/{active['diagnosis_round']}"
    key = active["diagnosis_permit"]
    permit = store.get(run, key, {})
    with store.connect() as db:
        launched = store.checkpoint_keys_db(db, run, prefix=f"infra/{operation}/")
    if (launched or store.get(run, "invocation/" + operation) or store.get(run, "provider-result/" + operation)
            or permit.get("action", {}).get("action") != "diagnose"
            or permit["action"].get("failure_id") != failure.id or permit.get("source_hash") != active["evidence_source_hash"]
            or (permit.get("phase") not in {"reserved", "started"} and
                permit.get("outcome", {}).get("status") != "superseded_before_dispatch")):
        return False
    frozen = store.get(run, "recovery/invocation-inputs/" + digest(["recovery_diagnosis", operation]))
    if frozen and (frozen.get("source_hash") != active["evidence_source_hash"]
                   or frozen["context"].get("failure") != active["failure"]
                   or frozen["context"].get("diagnosis_request", {}).get("permit") != key):
        raise StateConflict("Playwright repair cannot replace a different frozen diagnosis")
    return key
