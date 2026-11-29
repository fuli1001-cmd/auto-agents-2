"""Bind only the existing one-shot recovery of a refused ordinary coverage review."""
import re
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from .artifacts import ArtifactStore
from .delivery_review_correction import retry_request, state_key
from .evidence import invocation_identity
from .faults import StateConflict
from .provider_cleanup import require as require_cleanup
from .util import digest
from .workspace import tree_hash


@dataclass(frozen=True)
class _Source:
    engine: object
    run: str
    operation: str
    request: dict
    schema: type
    work: Path
    access: object
    key: str
    state: dict
    route: str


_SOURCE = ContextVar("ordinary_coverage_response_recovery", default=None)


def applies(engine, stage, operation, access, state):
    from .providers import ProviderRouter

    return (isinstance(engine.agent, ProviderRouter) and stage == "coverage_review"
            and re.fullmatch(r"coverage-review/[0-9]+", operation) is not None
            and access is not None and access.mode == "read_only" and access.purpose == "coverage_review"
            and access.candidate is not None and not access.lease
            and state.get("authority_rejections") == 1
            and state.get("authority_validation", {}).get("contract") == "review_authority")


@contextmanager
def dispatch_scope(engine, run, stage, operation, request, schema, work, access, key, state, route):
    if not applies(engine, stage, operation, access, state):
        yield
        return
    token = _SOURCE.set(_Source(engine, run, operation, deepcopy(request), schema, work,
                                access, key, deepcopy(state), route))
    try:
        yield
    finally:
        _SOURCE.reset(token)


def _failure(source, get, *, observation="active", count=1, validation=None):
    state = source.state
    active = state.get(observation, {})
    failure = active.get("failure", {})
    contract = (failure.get("evidence") or {}).get("response_contract") or {}
    owner = "proposal/" + digest(["coverage_review", source.operation])
    work_hash = tree_hash(source.work)
    if (get(source.key) != state or source.key != state_key(source.engine, source.run,
            "coverage_review", source.operation, source.request, source.schema, source.work, source.access)
            or source.access.candidate.run != source.run or source.access.input_seal != source.access.candidate.seal
            or Path(source.access.candidate.source) != source.work
            or active.get("attempt") != count or failure.get("origin_id") != owner
            or failure.get("component") != "provider_response" or failure.get("step") != "structured_response"
            or failure.get("evidence_refs") != [source.key] or contract.get("stage") != "coverage_review"
            or contract.get("operation") != source.operation or contract.get("schema") != source.schema.__name__
            or contract.get("source_hash") != work_hash or contract.get("failed_responses") != count
            or contract.get("authority_validation") != (validation if validation is not None else state.get("authority_validation"))):
        raise StateConflict("Ordinary coverage correction lost its exact rejected source request")
    return failure, work_hash


def _rejected_transport(source, router, db, get, rows, logical_attempt, work_hash, *, persisted=False,
                        selection=None, allow_alias=False):
    store, run, operation = router.store, source.run, source.operation
    cfg = router.config.load()
    provider = cfg.active_provider
    claim_key = "infra/" + operation + "/" + provider
    claim = get(claim_key) or {}
    alias = get("invocation/" + operation)
    if ((not persisted and not allow_alias and alias is not None) or get("provider-result/" + operation) is not None
            or any(claim.get(key) != value for key, value in {
                "version": 1, "kind": "ordinary_shared_provider", "status": "reserved", "pending": True,
                "run": run, "stage": "coverage_review", "operation": operation, "provider": provider,
                "role": "read_only", "logical_attempt": logical_attempt}.items())
            or not claim.get("attempt")):
        raise StateConflict("Ordinary coverage correction lost its failed managed attempt")
    attempt = claim["attempt"]
    selection = selection or ((get("provider-cleanup/" + attempt) or {}).get("config_hash") if persisted else
                             router.config.resolve_ordinary("coverage_review", config=cfg)["fingerprint"])
    cleanup = require_cleanup(store, run, {"attempt": attempt, "operation": operation, "stage": "coverage_review",
                                            "provider": provider, "config_hash": selection}, db=db)
    identity = invocation_identity("coverage_review", source.request, source.schema, source.work, cfg, work_hash,
                                    digest(["ordinary-shared-transport-v1", provider, selection]))
    failure_key = "provider-failure/" + attempt
    pointer = get(failure_key)
    if (cleanup["outcome"] != "error" or cleanup["supervisor"] != claim.get("process_record")
            or Path(cleanup["supervisor"]).exists() or cleanup["input_identity"] != identity
            or not isinstance(pointer, dict) or pointer.get("kind") != "provider_failure"):
        raise StateConflict("Ordinary coverage correction lost its actual managed cleanup")
    evidence = ArtifactStore(store.root).json(pointer)
    expected = {"version": 1, "authority": "provider_failure_observation", "run_id": run, "attempt": attempt,
                "stage": "coverage_review", "operation": operation, "provider": provider,
                "input_identity": identity, "phase": "structured_response", "category": "controller_rejected",
                "returncode": 0, "terminal_count": 1, "terminal_failure_count": 0,
                "projection_complete": True, "result_seen": True, "decoder_finished": True}
    if any(evidence.get(key) != value for key, value in expected.items()):
        raise StateConflict("Ordinary coverage correction did not follow a completed response rejection")
    if persisted:
        # Engine normalization links its logical operation to the corrected
        # child, but that alias is never a second physical provider result.
        from .providers import ORDINARY_EXECUTION_PROTOCOL

        retry = operation + "/response-retry/1"
        corrected = get("invocation/" + retry)
        original_identity = invocation_identity("coverage_review", source.request, source.schema,
            source.work, cfg, work_hash, digest([ORDINARY_EXECUTION_PROTOCOL, "coverage_review", selection]))
        if (not isinstance(corrected, dict) or alias != {**corrected, "recovered_from": retry,
                                                         "identity": original_identity}):
            raise StateConflict("Completed ordinary coverage correction lost its exact logical link")
    rows.update({claim_key: claim, "provider-cleanup/" + attempt: cleanup, failure_key: pointer,
                 "invocation/" + operation: alias if allow_alias else None, "provider-result/" + operation: None})
    return identity, attempt


def _decision(source, get, rows, stage, operation, context, schema, access, failure, work_hash):
    from .decisions import DecisionResult
    from .recovery_policy import _decision_source

    key, slash, attempt = operation.rpartition("/")
    expected = source.access.model_copy(update={"purpose": "decision"})
    owner = _decision_source.get()
    row = get(key) or {}
    request = row.get("request") or {}
    request_scope = request.get("scope") or {}
    choices = request_scope.get("candidates") or {}
    if (stage != "decision" or schema is not DecisionResult or access != expected
            or not slash or key != "decisions/requests/" + digest(request)
            or attempt not in {"1", "2"} or attempt != str(row.get("attempts"))
            or row.get("pending") is not True or row.get("result") or row.get("failed")
            or source.state.get("phase") != "rejected"
            or owner is None or owner[1:] != (source.run, str(source.work), expected)
            or request.get("kind") != "recovery_action" or request.get("owner") != failure["origin_id"]
            or (request.get("evidence") or {}).get("failure") != failure
            or set(choices) != {"recheck"} or choices["recheck"].get("failure_id") != failure["id"]
            or choices["recheck"].get("budget_owner") != failure["origin_id"]
            or request_scope.get("one_action") is not True or request_scope.get("tasks")
            or request_scope.get("allowed_paths")):
        raise StateConflict("Ordinary coverage correction cannot borrow a different decision")
    owner[0]()
    raw = {"decision_request": request, **row["attempt_context"]}
    prepared, exact = source.engine._prepare_invocation_context(stage, raw, DecisionResult, source.work,
                                                               source.run, operation, access)
    frozen_key = "recovery/invocation-inputs/" + digest([stage, operation])
    frozen = get(frozen_key) or {}
    if (exact is not schema or prepared != context or frozen.get("context") != context
            or frozen.get("source_hash") != work_hash):
        raise StateConflict("Ordinary coverage correction decision lost its frozen wire request")
    rows.update({key: row, frozen_key: frozen})


def _permit(source, db, get, rows, failure, work_hash, *, completed=False):
    state = source.state
    permit_key = state.get("permit")
    if (not isinstance(permit_key, str) or state.get("permit_active") != state.get("active")
            or state.get("attempt") != 1 or state.get("phase") != ("completed" if completed else "authorized")):
        raise StateConflict("Ordinary coverage correction lacks its one reserved follow-up")
    permit = source.engine.recovery_policy.validate_consumption(source.run, permit_key, expected={"recheck"}, db=db)
    cycle_id = digest([failure["origin_id"], failure["id"], 1])
    cycle_key = "recovery/cycles/" + cycle_id
    cycle = get(cycle_key) or {}
    if (not permit or permit_key != "recovery/permits/" + digest([cycle_id, "proposal-response"])
            or permit.get("phase") != ("completed" if completed else "started")
            or permit.get("cycle_id") != cycle_id or permit.get("authority_failure") != failure
            or permit.get("source_hash") != work_hash or permit["action"].get("failure_id") != failure["id"]
            or permit["action"].get("budget_owner") != failure["origin_id"]
            or cycle.get("id") != cycle_id or cycle.get("failure_id") != failure["id"]
            or cycle.get("owner") != failure["origin_id"] or cycle.get("observation") != 1
            or permit_key not in cycle.get("permits", [])):
        raise StateConflict("Ordinary coverage correction lost its exact same-source recheck permit")
    rows.update({permit_key: permit, cycle_key: cycle})
    return permit


def owner(router, db, get, rows, stage, context, schema, work, run, operation, access, data, verify_parent):
    """Return a current specialized owner; never qualify unrelated decisions."""
    from .coverage_rereview import dispatch_owner

    exceptional = dispatch_owner(router, get, rows, stage, context, schema, work, run, operation, access, data,
                                 verify_parent)
    if exceptional is not None:
        return exceptional
    source = _SOURCE.get()
    if source is None:
        return None
    if (source.engine.agent is not router or source.work != work or source.run != run
            or source.access.candidate != access.candidate):
        raise StateConflict("Ordinary coverage recovery crossed its original candidate")
    failure, work_hash = _failure(source, get)
    _, logical_attempt = verify_parent(router, get, rows, "coverage_review", source.request, source.schema,
                                      work, run, source.operation, source.access, data)
    _rejected_transport(source, router, db, get, rows, logical_attempt, work_hash)
    if source.route == "decision":
        _decision(source, get, rows, stage, operation, context, schema, access, failure, work_hash)
    elif source.route == "retry":
        _permit(source, db, get, rows, failure, work_hash)
        if ((stage, operation, access, schema) != ("coverage_review", source.operation + "/response-retry/1",
                source.access, source.schema) or context != retry_request(source.request, schema, source.state, 1)):
            raise StateConflict("Ordinary coverage correction changed its exact one-shot review")
    else:
        raise StateConflict("Unknown ordinary coverage recovery route")
    rows[source.key] = source.state
    return source.key, digest([operation, access.input_seal, failure["id"]]), source.request["controller_review_basis"]["source_identity"]


async def replay(engine, run, operation, request, schema, work, access, key, state):
    """A completed correction still needs its exact signed provider result and cleanup."""
    source = _Source(engine, run, operation, request, schema, work, access, key, state, "completed")
    with engine.store.connect() as db:
        db.execute("BEGIN")
        get = lambda name: engine.store.checkpoint_get_db(db, run, name)
        failure, work_hash = _failure(source, get)
        _rejected_transport(source, engine.agent, db, get, {}, digest([operation, access.input_seal]),
                            work_hash, persisted=True)
        permit = _permit(source, db, get, {}, failure, work_hash, completed=True)
    result = await engine._invoke_once("coverage_review", retry_request(request, schema, state, 1), schema,
        work, run, operation + "/response-retry/1", True, logical_operation=operation, logical_context=request,
        workspace_access=access, interactive_retry=False, _persisted_only=True)
    body = result.model_dump()
    if (engine.artifacts.json(state["result"]) != body
            or permit.get("outcome") != {"status": "response_validated", "response_hash": digest(body)}):
        raise StateConflict("Completed ordinary coverage correction differs from its managed result")
    return result
