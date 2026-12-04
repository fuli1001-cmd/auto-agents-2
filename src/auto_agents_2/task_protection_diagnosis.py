"""Read-only recovery diagnosis of rejected ordinary task candidates."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .candidate_workspace import PROTOCOL, CandidateRef, WorkspaceAccess
from .errors import ControllerContractError
from .faults import StateConflict
from .recovery import Diagnosis
from .recovery_identity import binding_matches_failure
from .util import digest
from .workspace import tree_hash


_dispatch = ContextVar("task_protection_diagnosis_dispatch", default=None)


def _task_candidate_failure(failure):
    return (failure.get("phase"), failure.get("component"), failure.get("kind"), failure.get("step")) == (
        "task", "implementation", "proposal", "candidate")


def formal_check_failure(failure):
    return ((failure.get("phase"), failure.get("component"), failure.get("step")) == ("task", "verification", "checks")
            and failure.get("kind") in {"build", "evidence", "checks"})


def completed_verification(store, ref, failure):
    """Find the unique published observation matching the failure's actual checks."""
    evidence = failure["evidence"]
    with store.connect() as db:
        matches = [
            key for key, record in store.checkpoint_rows_db(db, ref.run, prefix="candidate-verification/")
            if record.get("status") == "completed" and record.get("checks") == evidence.get("checks")
            and record.get("binding", {}).get("candidate") == ref.model_dump()
            and record["binding"].get("commands") == evidence.get("commands")
        ]
    if len(matches) != 1:
        raise StateConflict("Task diagnosis cannot identify its exact completed verification observation")
    return matches[0]


def failed_checks(get, ref, data, task, failure, verification_key):
    """Check that success, a different batch, or another candidate cannot grant diagnosis."""
    verification = get(verification_key) or {}
    binding = verification.get("binding") or {}
    checks = task.get("checks") or []
    evidence = failure["evidence"]
    environment_key = "candidate-environment/" + ref.id
    completion = get(environment_key) or {}
    runtime = completion.get("environment") or {}
    if (verification.get("status") != "completed" or completion.get("status") != "completed"
            or completion.get("final_seal") != ref.seal or not runtime.get("fingerprint")
            or data.get("status") != "EXECUTION_AUTHORIZED" or data.get("acceptance") or data.get("commit")
            or binding.get("candidate") != ref.model_dump() or binding.get("seal") != ref.seal
            or binding.get("gate") != data.get("execution_gate") or binding.get("mounts") != data.get("runtime_mounts")
            or binding.get("environment", {}).get("fingerprint") != runtime["fingerprint"]
            or completion.get("plan_hash") != task.get("contracts", {}).get("plan")
            or binding.get("commands") != evidence.get("commands") or evidence.get("task") != task.get("request", {}).get("task")
            or checks != evidence.get("checks") or checks != verification.get("checks")
            or not any(row.get("exit_code") for row in checks)
            or any(row.get("source_hash") != task.get("source_hash")
                   or row.get("environment_hash") != runtime["fingerprint"] for row in checks)):
        raise StateConflict("Task diagnosis lost the completed checks, sealed candidate or environment")
    return {verification_key: verification, environment_key: completion}


def _rejected_review(candidates, get, ref, data):
    operation = "candidate-protection/" + ref.id + "/" + ref.seal["hash"]
    key = "invocation/" + operation
    invocation = get(key) or {}
    pointer = data.get("protection_observation") or {}
    if (pointer.get("kind") != "candidate_protection_review" or data.get("status") != "PRECHECKED"
            or data.get("author_seal") != ref.seal or not data.get("protection_request")
            or data.get("recording_review") or invocation.get("candidate_seal") != ref.seal
            or invocation.get("result", {}).get("approved") is not False):
        raise StateConflict("Diagnosis requires the original independent protection rejection")
    expected = {"version": 1, "candidate": ref.id, "seal": ref.seal, "operation": operation,
                "request": data["protection_request"], "invocation": invocation, "approved": False}
    if candidates.artifacts.json(pointer) != expected:
        raise StateConflict("Diagnosis protection observation no longer matches its rejected invocation")
    return key, invocation


@contextmanager
def diagnosis_source(engine, run, work, failure, operation):
    checks_failed = formal_check_failure(failure)
    if not (checks_failed or _task_candidate_failure(failure)):
        yield None
        return
    task = engine.store.get(run, "develop/task/" + failure["task_id"], {})
    if task.get("output_protocol") != PROTOCOL or task.get("phase") != "rejected":
        yield None
        return
    ref = CandidateRef.model_validate(task["candidate"])
    if ref.run != run or ref.source != task.get("workspace") or work != Path(ref.source):
        raise StateConflict("Rejected task and diagnostic workspace have different candidate identities")
    candidates = engine.authoring.candidates
    data = candidates.record(ref)
    if data.get("recording_review") or not checks_failed and not data.get("protection_observation"):
        yield None  # Other precheck failures and specialized recording recovery keep their own route.
        return
    get = lambda key: engine.store.get(run, key)
    verification_key = None
    if checks_failed:
        verification_key = completed_verification(engine.store, ref, failure)
        failed_checks(get, ref, data, task, failure, verification_key)
    else:
        _rejected_review(candidates, get, ref, data)
    candidates.verify_seal(ref, ref.seal)
    access = WorkspaceAccess(mode="read_only", purpose="diagnosis", candidate=ref, input_seal=ref.seal)
    token = _dispatch.set((engine.store.root, run, operation, digest(access.model_dump()), verification_key))
    try:
        yield access
    finally:
        _dispatch.reset(token)


def owner(candidates, get, rows, context, schema, operation, access, data):
    """Bind one frozen diagnosis to the original task, refusal and started permit."""
    ref, spec = access.candidate, data["spec"]
    dispatch = _dispatch.get()
    if dispatch is None:
        raise ControllerContractError("diagnosis_dispatch_registration")
    if dispatch[:4] != (candidates.store.root, ref.run, operation, digest(access.model_dump())):
        raise StateConflict("Diagnosis no longer matches its original operation and read-only candidate")
    task_key = "develop/task/" + spec["task"]
    task = get(task_key) or {}
    active = get("recovery/active") or {}
    failure = active.get("failure") or {}
    if (schema is not Diagnosis or access.mode != "read_only" or access.input_seal != ref.seal
            or spec["stage"] != "implement" or spec["purpose"] not in {"implementation", "task_repair"}
            or spec["operation"] != task_key
            or task.get("phase") != "rejected" or task.get("output_protocol") != PROTOCOL
            or task.get("candidate") != ref.model_dump() or task.get("workspace") != ref.source
            or task.get("generation") != spec["generation"] or task.get("contracts") != spec["contracts"]
            or failure != context.get("failure") or failure.get("task_id") != spec["task"]
            or failure.get("origin_id") != spec["origin"]
            or operation != f"recovery/diagnose/{failure['id']}/{active.get('diagnosis_round')}"):
        raise StateConflict("Diagnosis lost its original rejected task or operation")

    if formal_check_failure(failure) and dispatch[4]:
        rows.update(failed_checks(get, ref, data, task, failure, dispatch[4]))
    elif (_task_candidate_failure(failure) and not dispatch[4]
          and task.get("candidate_error") and task["candidate_error"] == failure["evidence"].get("candidate_error")):
        review_key, review = _rejected_review(candidates, get, ref, data)
        rows[review_key] = review
    else:
        raise StateConflict("Diagnosis does not match the task failure producer")
    permit_key = active.get("diagnosis_permit")
    request = context.get("diagnosis_request") or {}
    if not permit_key or not permit_key.startswith("recovery/permits/") or request.get("permit") != permit_key:
        raise StateConflict("Diagnosis lost its original recovery permit")
    permit = get(permit_key) or {}
    binding_key = permit_key.replace("/permits/", "/authorization-inputs/", 1)
    binding = get(binding_key) or {}
    frozen_key = "recovery/invocation-inputs/" + digest(["recovery_diagnosis", operation])
    frozen = get(frozen_key) or {}
    source = tree_hash(Path(ref.source))
    if (permit.get("phase") != "started" or permit.get("owner") != spec["origin"]
            or permit.get("action", {}).get("action") != "diagnose" or request.get("action") != "diagnose"
            or permit["action"].get("failure_id") != failure["id"] or not binding_matches_failure(binding, failure)
            or permit.get("cycle_id") != digest([spec["origin"], failure["id"], active["attempt"]])
            or any(request.get(k) != permit.get(k) for k in ("cycle_id", "owner", "source_hash", "plan_hash"))
            or permit.get("source_hash") != source or active.get("evidence_source_hash") != source
            or frozen.get("source_hash") != source or frozen.get("context") != context
            or binding.get("source_hash") != source or binding.get("plan_hash") != permit.get("plan_hash")
            or permit.get("plan_hash") != digest(context.get("plan"))
            or permit.get("authority_sources") != task.get("authority_sources")):
        raise StateConflict("Diagnosis permit or frozen inputs no longer match the task candidate")
    rows.update({task_key: task, "recovery/active": active, permit_key: permit,
                 binding_key: binding, frozen_key: frozen})
    return permit_key, digest([operation, ref.seal]), permit["authority_sources"]
