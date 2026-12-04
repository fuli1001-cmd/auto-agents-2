"""Ordinary recovery decisions bound to an exact rejected task candidate."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .candidate_workspace import PROTOCOL, CandidateRef, WorkspaceAccess
from .decisions import DecisionResult
from .errors import ControllerContractError
from .faults import StateConflict
from .recovery_identity import action_contract, binding_matches_failure
from .task_protection_diagnosis import _rejected_review, _task_candidate_failure, completed_verification, failed_checks, formal_check_failure
from .util import digest
from .workspace import tree_hash


_dispatch = ContextVar("task_recovery_decision", default=None)


def implementation_review_failure(failure):
    return ((failure.get("phase"), failure.get("component"), failure.get("kind"), failure.get("step"))
            == ("task", "implementation", "review", "review"))


@dataclass(frozen=True)
class TaskDecisionSource:
    access: WorkspaceAccess
    failure: dict
    verification: str | None

    def observations(self, candidates, get, data, task):
        ref = self.access.candidate
        if self.verification:
            return failed_checks(get, ref, data, task, self.failure, self.verification)
        if _task_candidate_failure(self.failure):
            if task.get("candidate_error") != self.failure["evidence"].get("candidate_error"):
                raise StateConflict("Task decision lost the rejected protection observation")
            key, invocation = _rejected_review(candidates, get, ref, data)
            return {key: invocation}
        review = task.get("review") or {}
        operation = "develop/task/" + data["spec"]["task"] + "/candidate-review/" + digest(
            [ref.seal, task.get("observation_id"), task.get("recovery_permit")])
        key = "invocation/" + operation
        invocation = get(key) or {}
        authority_key = "authority/reviews/" + digest(review)
        authority = get(authority_key) or {}
        basis = authority.get("basis") or {}
        if (data.get("status") != "EXECUTION_AUTHORIZED" or review.get("approved") is not False
                or self.failure["evidence"].get("review") != review or invocation.get("result") != review
                or invocation.get("candidate_seal") != ref.seal or authority.get("review") != review
                or authority.get("operation") != operation or basis.get("scope") != "implementation"
                or basis.get("source_hash") != task.get("source_hash")):
            raise StateConflict("Task decision lost the independently rejected implementation review")
        return {key: invocation, authority_key: authority}


def task_source(engine, run, work, failure):
    """Select only ordinary, controller-observed failures of an actual candidate."""
    raw = failure.model_dump()
    if not (_task_candidate_failure(raw) or formal_check_failure(raw) or implementation_review_failure(raw)):
        return None
    store, candidates = engine.store, engine.authoring.candidates
    task_key = "develop/task/" + failure.task_id
    task = store.get(run, task_key, {})
    if (task.get("output_protocol") != PROTOCOL or task.get("phase") != "rejected"
            or task.get("workspace") != str(work) or not task.get("candidate")):
        return None
    ref = CandidateRef.model_validate(task["candidate"])
    if ref.run != run or Path(ref.source) != work or task.get("workspace") != ref.source:
        raise StateConflict("Task decision lost its original rejected workspace")
    data = candidates.record(ref)
    spec = data["spec"]
    if ((spec["stage"], spec["purpose"]) not in {("implement", "implementation"), ("implement", "task_repair")}
            or data.get("initialization") or data.get("inspection_owner") or data.get("recording_review")
            or _task_candidate_failure(raw) and not data.get("protection_observation")):
        return None
    require_task(data, task, task_key, failure.task_id, failure.origin_id, ref)
    verification = completed_verification(store, ref, raw) if formal_check_failure(raw) else None
    source = TaskDecisionSource(WorkspaceAccess(mode="read_only", purpose="decision", candidate=ref,
                                               input_seal=ref.seal), raw, verification)
    source.observations(candidates, lambda key: store.get(run, key), data, task)
    candidates.verify_seal(ref, ref.seal)
    return source


def require_task(data, task, key, task_id, origin, ref):
    spec = data["spec"]
    if (spec.get("task") != task_id or spec.get("origin") != origin or spec.get("operation") != key
            or task.get("phase") != "rejected" or task.get("output_protocol") != PROTOCOL
            or task.get("candidate") != ref.model_dump() or task.get("workspace") != ref.source
            or task.get("generation") != spec.get("generation") or task.get("contracts") != spec.get("contracts")):
        raise StateConflict("Task decision no longer matches the rejected task owner")


@contextmanager
def dispatch_scope(source, request, snapshot, questions):
    token = _dispatch.set((source, request, snapshot, questions) if source is not None else None)
    try:
        yield
    finally:
        _dispatch.reset(token)


def dispatching_task():
    return _dispatch.get() is not None


def decision_owner(candidates, db, get, rows, context, schema, operation, access, data):
    registered = _dispatch.get()
    if registered is None:
        return None
    source, request, snapshot_key, questions = registered
    ref = access.candidate
    if source.access != access or schema is not DecisionResult or context.get("decision_request") != request:
        raise ControllerContractError("task_decision_registration")
    task_key = "develop/task/" + source.failure["task_id"]
    task = get(task_key) or {}
    require_task(data, task, task_key, source.failure["task_id"], source.failure["origin_id"], ref)
    active = get("recovery/active") or {}
    snapshot = get(snapshot_key) or {}
    suffix = snapshot_key.removeprefix("recovery/request-snapshots/")
    authorization_key = "recovery/authorization-inputs/" + suffix
    binding = get(authorization_key) or {}
    permit = "recovery/permits/" + suffix
    key = "decisions/requests/" + digest(request)
    attempt = get(key) or {}
    frozen_key = "recovery/invocation-inputs/" + digest(["decision", operation])
    frozen = get(frozen_key) or {}
    source_hash = tree_hash(Path(ref.source))
    store = candidates.store
    if (request.get("kind") != "recovery_action" or request.get("scope", {}).get("one_action") is not True
            or request.get("owner") != source.failure["origin_id"]
            or request["scope"].get("cycle_id") != digest([source.failure["origin_id"], source.failure["id"], active.get("attempt")])
            or not binding_matches_failure(binding, request.get("evidence", {}).get("failure") or {})
            or not binding_matches_failure(binding, active.get("failure") or {})
            or not binding_matches_failure(binding, source.failure)
            or snapshot.get("request") != request or snapshot.get("binding") != binding
            or binding.get("candidates") != digest({name: action_contract(value)
                for name, value in request["scope"].get("candidates", {}).items()})
            or binding.get("source_hash") != source_hash or binding.get("plan_hash") != digest(get("plan"))
            or get(permit) is not None or (get("delivery/journal") or {}).get("publication_started")
            or attempt.get("request") != request or attempt.get("attempts") not in {1, 2}
            or attempt.get("pending") is not True or attempt.get("failed") or attempt.get("result")
            or operation != f"{key}/{attempt['attempts']}"
            or any(context.get(name) != value for name, value in attempt.get("attempt_context", {}).items())
            or frozen.get("source_hash") != source_hash or frozen.get("context") != context
            or any(q["answer"] is not None for q in store._decision_questions(db, ref.run, questions))):
        raise StateConflict("Task decision lost its exact request, authorization or unanswered scope")
    rows.update(source.observations(candidates, get, data, task))
    rows.update({task_key: task, "recovery/active": active, snapshot_key: snapshot, authorization_key: binding,
                 permit: None, key: attempt, frozen_key: frozen, "delivery/journal": get("delivery/journal")})
    return key, digest([operation, ref.seal]), task["authority_sources"]


def upgrade_unlaunched_fallback(store, run, cycle, operation, failure, source, plan_hash):
    """Use a new authorization only when the old missing-access refusal never launched."""
    suffix = digest([cycle, operation])
    question_key = "recovery-cycle/" + suffix
    if store.get(run, "recovery/permits/" + suffix):
        return operation, ()
    questions = store.decision_questions(run, [question_key])
    if any(q["answer"] is not None for q in questions):
        return operation, ()
    snapshot = store.get(run, "recovery/request-snapshots/" + suffix, {})
    request = snapshot.get("request") or {}
    binding = store.get(run, "recovery/authorization-inputs/" + suffix) or {}
    key = "decisions/requests/" + digest(request)
    old = store.get(run, key) or {}
    attempt = key + "/1"
    frozen = store.get(run, "recovery/invocation-inputs/" + digest(["decision", attempt])) or {}
    if (snapshot.get("binding") != binding or not binding_matches_failure(binding, failure.model_dump())
            or binding.get("source_hash") != source or binding.get("plan_hash") != plan_hash
            or request.get("scope", {}).get("cycle_id") != cycle or old.get("request") != request
            or old.get("attempts") != 1 or old.get("pending") is not True or old.get("failed") is not True
            or old.get("fallback") is not True or old.get("error") != "PolicyViolation"
            or (old.get("result") or {}).get("action") != "ask_user"
            or frozen.get("source_hash") != source or frozen.get("context", {}).get("decision_request") != request):
        return operation, ()
    with store.connect() as db:
        occupied = store.checkpoint_keys_db(db, run, prefix=f"infra/{attempt}/")
    if occupied or store.get(run, "invocation/" + attempt) or store.get(run, "provider-result/" + attempt):
        return operation, ()
    return operation + "/candidate-decision-v1", (question_key,)
