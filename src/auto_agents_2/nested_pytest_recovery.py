"""Repair a nested pytest collector when its archived case IDs prove root drift."""
from pathlib import Path, PurePosixPath

from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .task_protection_diagnosis import completed_verification, failed_checks, formal_check_failure
from .test_reports import read_junit
from .util import digest
from .workspace import path_allowed


PREFIX = "recovery/nested-pytest-root/"
REASON = ("将 Playwright 采集脚本内层 pytest 的 --rootdir 固定为已有的项目根目录 root。"
          "保留现有用例身份匹配、断言、报告和状态附件。")


def _expected_ids(report, collector):
    marker = PurePosixPath(collector).name + "::"
    names = set()
    for value in report.ids:
        filename, delimiter, test = value.removeprefix(marker).partition("::")
        path = PurePosixPath(filename)
        if (not value.startswith(marker) or not delimiter or not test or "::" in test
                or path.suffix != ".py" or path.is_absolute() or ".." in path.parts):
            return set()
        names.add(".".join(path.with_suffix("").parts) + "::" + test)
    return names


def recovery_proof(engine, run, failure, work):
    """Match zero outer passes to exactly the same passing nested case set."""
    if failure.kind != "checks" or not formal_check_failure(failure.model_dump()):
        return None
    broken = [row for row in failure.evidence.get("checks", []) if row.get("exit_code")]
    if len(broken) != 1:
        return None
    row, = broken
    if (row.get("test_runner") != "playwright" or row.get("tests") != 0 or not row.get("report")
            or row.get("report_status") != "valid" or row.get("process_exit_code") != 1):
        return None
    nested = [entry["artifact"] for entry in row.get("attachments", [])
              if PurePosixPath(entry["path"]).name == "pytest-junit.xml"]
    if len(nested) != 1:
        return None
    store, candidates = engine.store, engine.authoring.candidates
    saved = store.get(run, "develop/task/" + failure.task_id, {})
    if saved.get("phase") != "rejected" or not saved.get("candidate"):
        return None
    previous = saved.get("feedback", {}).get("controller_recovery", {})
    if any(key.startswith(PREFIX) for key in previous.get("evidence_refs", [])):
        return None
    ref = CandidateRef.model_validate(saved["candidate"])
    if ref.run != run or Path(ref.source) != work:
        return None
    data = candidates.record(ref)
    if data["spec"]["purpose"] not in {"implementation", "task_repair"}:
        return None
    # Require a single sealed, in-scope Playwright test script named in the command.
    seal = candidates.verify_seal(ref, ref.seal)
    cwd = PurePosixPath(row["cwd"])
    paths = {(cwd / name).as_posix() for name in row["argv"] if name.endswith(".cjs") and not name.startswith("-")}
    paths &= seal.entries.keys()
    try:
        outer = read_junit(candidates.artifacts.bytes(row["report"]))
        inner = read_junit(candidates.artifacts.bytes(nested[0]))
    except (OSError, ValueError, SyntaxError):
        return None
    targets = [path for path in paths
               if _expected_ids(outer, path) and path_allowed(path, data["spec"]["allowed_paths"])]
    if len(targets) != 1 or not outer.failures or outer.passed_count or inner.failures or inner.skipped:
        return None
    target, = targets
    expected = _expected_ids(outer, target)
    prefix = ".".join(work.relative_to(store.root).parts) + "."
    if len(expected) != len(outer.ids) or set(inner.passed) != {prefix + name for name in expected}:
        return None
    source = candidates.artifacts.bytes(seal.entries[target]["object"])
    if b'"-m", "pytest"' not in source or b"--aa2-state-dir" not in source or b"--rootdir" in source:
        return None
    verification = completed_verification(store, ref, failure.model_dump())
    failed_checks(lambda key: store.get(run, key), ref, data, saved, failure.model_dump(), verification)
    return {"version": 1, "candidate": ref.model_dump(), "target": target, "verification": verification,
            "native_report": nested[0], "check_report": row["report"], "cases": len(expected)}


def unused_decision_question(engine, run, failure, active, round_number):
    """Retire only an unanswered fallback with no selected-provider launch."""
    store = engine.store
    cycle = engine.recovery_policy.cycle_id(failure, active)
    identifier = digest([cycle, f"choose/{round_number}/{active.get('diagnosis_errors', 0)}"])
    question_key = "recovery-cycle/" + identifier
    questions = store.decision_questions(run, [question_key])
    if not questions:
        return []
    snapshot = store.get(run, "recovery/request-snapshots/" + identifier, {})
    request = snapshot.get("request") or {}
    key = "decisions/requests/" + digest(request)
    decision = store.get(run, key, {})
    operation = f"{key}/{decision.get('attempts')}"
    with store.connect() as db:
        claims = store.checkpoint_keys_db(db, run, prefix=f"infra/{operation}/")
    if (len(questions) != 1 or questions[0]["answer"] is not None
            or request.get("evidence", {}).get("failure") != failure.model_dump()
            or decision.get("error") != "PolicyViolation" or not decision.get("pending") or not decision.get("fallback")
            or claims or store.get(run, "invocation/" + operation) or store.get(run, "provider-result/" + operation)):
        raise StateConflict("Nested pytest repair cannot replace a recorded answer or a launched decision")
    return [question_key]


def require_author_scope(candidates, ref, data, seal, spec):
    if spec.purpose != "task_repair" or len(spec.permits) != 1:
        return
    permit = candidates.store.get(ref.run, spec.permits[0], {})
    action = permit.get("action") or {}
    inputs = [key for key in action.get("evidence_refs", []) if key.startswith(PREFIX)]
    if not inputs:
        return
    proof = candidates.store.get(ref.run, inputs[0], {})
    if (len(inputs) != 1 or inputs[0] != PREFIX + digest(proof)
            or data.get("parent") != proof.get("candidate")
            or [row["path"] for row in seal.author_delta] != [proof["target"]]):
        from .errors import CandidatePathScopeViolation
        raise CandidatePathScopeViolation("Nested pytest repair may only edit its approved collector")
