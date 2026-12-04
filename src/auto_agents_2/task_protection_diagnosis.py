"""Read-only recovery diagnosis of an ordinary task's rejected protection review."""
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
    if not _task_candidate_failure(failure):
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
    if not data.get("protection_observation") or data.get("recording_review"):
        yield None  # Other precheck failures and specialized recording recovery keep their own route.
        return
    _rejected_review(candidates, lambda key: engine.store.get(run, key), ref, data)
    candidates.verify_seal(ref, ref.seal)
    access = WorkspaceAccess(mode="read_only", purpose="diagnosis", candidate=ref, input_seal=ref.seal)
    token = _dispatch.set((engine.store.root, run, operation, digest(access.model_dump())))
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
    if dispatch != (candidates.store.root, ref.run, operation, digest(access.model_dump())):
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
            or not _task_candidate_failure(failure)
            or not task.get("candidate_error") or task["candidate_error"] != failure["evidence"].get("candidate_error")
            or operation != f"recovery/diagnose/{failure['id']}/{active.get('diagnosis_round')}"):
        raise StateConflict("Diagnosis lost its original rejected task or operation")

    review_key, review = _rejected_review(candidates, get, ref, data)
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
        raise StateConflict("Diagnosis permit or frozen inputs no longer match the protected candidate")
    rows.update({task_key: task, review_key: review, "recovery/active": active, permit_key: permit,
                 binding_key: binding, frozen_key: frozen})
    return permit_key, digest([operation, ref.seal]), permit["authority_sources"]
