"""Bind one-shot corrections of ordinary reviews to their sealed requests."""
import os
import re
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from .delivery_review_correction import retry_request, state_key
from .errors import ConfigurationError
from .evidence import invocation_identity
from .faults import StateConflict
from .model_selection import historical_config, rejected_input
from .provider_cleanup import require as require_cleanup
from .research_review_operation import LEGACY, SUCCESSOR, scope as research_scope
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
    stage: str = "coverage_review"


_SOURCE = ContextVar("ordinary_coverage_response_recovery", default=None)
_V1_DESIGN_RESELECTION = "candidate/design-v1-reselection"


def _read_only_review(engine, access):
    from .providers import ProviderRouter

    return (isinstance(engine.agent, ProviderRouter) and access is not None and access.mode == "read_only"
            and access.candidate is not None and not access.lease)


def design_review(engine, stage, operation, access):
    return (stage == "review" and _read_only_review(engine, access) and access.purpose == "design_review"
            and access.input_seal is not None and operation == "design/review/" + access.input_seal["hash"])


def defers_design_dispute(engine, run, stage, operation, access, result):
    if getattr(result, "approved", None) is not False or not design_review(engine, stage, operation, access):
        return False
    alias = engine.store.get(run, "invocation/" + operation) or {}
    return alias.get("recovered_from") == operation + "/response-retry/1"


def _one_rejection(state, contract="review_authority"):
    return (state.get("authority_rejections") == 1
            and state.get("authority_validation", {}).get("contract") == contract)


def research_review(engine, stage, operation, access, state):
    return (_read_only_review(engine, access) and (stage, access.purpose) == ("review", "research_review")
            and access.input_seal is not None
            and operation in {LEGACY, SUCCESSOR + access.input_seal["hash"]}
            and _one_rejection(state))


def applies(engine, stage, operation, access, state):
    return (_read_only_review(engine, access) and (stage, access.purpose) == ("coverage_review", "coverage_review")
            and re.fullmatch(r"coverage-review/[0-9]+", operation) is not None and _one_rejection(state))


def plan_review(engine, stage, operation, access, state):
    return (_read_only_review(engine, access) and (stage, access.purpose) == ("review", "plan_review")
            and operation == "plan-review" and _one_rejection(state))


def prototype_review(engine, stage, operation, access, state):
    return (_read_only_review(engine, access) and (stage, access.purpose) == ("review", "prototype_review")
            and re.fullmatch(r"prototype-review(?:/(?:candidate|reassess)/[0-9a-f]{64})?"
                             r"|prototype-admission-review/prototype-admission_[0-9a-f]{16}", operation) is not None
            and _one_rejection(state, "prototype_review_authority"))


def response_retry(engine, stage, operation, context, schema, access, state, attempt):
    request = retry_request(context, schema, state, attempt)
    if prototype_review(engine, stage, operation, access, state):
        from .prototype_review import correction_feedback

        feedback = correction_feedback(context, state["authority_validation"], engine.artifacts)
        if feedback:
            request["validation_feedback"]["prototype_coverage"] = feedback
    return request


@contextmanager
def dispatch_scope(engine, run, stage, operation, request, schema, work, access, key, state, route):
    if not (applies(engine, stage, operation, access, state)
            or plan_review(engine, stage, operation, access, state)
            or prototype_review(engine, stage, operation, access, state)
            or route == "retry" and state.get("attempt") and (
                design_review(engine, stage, operation, access)
                or research_review(engine, stage, operation, access, state))):
        yield
        return
    token = _SOURCE.set(_Source(engine, run, operation, deepcopy(request), schema, work,
                                access, key, deepcopy(state), route, stage=stage))
    try:
        yield
    finally:
        _SOURCE.reset(token)


def _observation(source):
    # These gates can retain a counter across different sealed candidates.
    if source.access.purpose in {"plan_review", "prototype_review"}:
        count = source.state.get("active", {}).get("attempt")
        if type(count) is not int or count < 1:
            raise StateConflict("Review correction lost its failure observation number")
        return count
    return 1


def _failure(source, get, *, observation="active", count=None, validation=None, rejections=1):
    if count is None:
        count = _observation(source)
    state = source.state
    active = state.get(observation, {})
    failure = active.get("failure", {})
    contract = (failure.get("evidence") or {}).get("response_contract") or {}
    owner = "proposal/" + digest([source.stage, research_scope(source.operation)])
    work_hash = tree_hash(source.work)
    if (get(source.key) != state or source.key != state_key(source.engine, source.run,
            source.stage, source.operation, source.request, source.schema, source.work, source.access)
            or source.access.candidate.run != source.run or source.access.input_seal != source.access.candidate.seal
            or Path(source.access.candidate.source) != source.work
            or active.get("attempt") != count or failure.get("origin_id") != owner
            or failure.get("component") != "provider_response" or failure.get("step") != "structured_response"
            or failure.get("evidence_refs") != [source.key] or contract.get("stage") != source.stage
            or contract.get("operation") != source.operation or contract.get("schema") != source.schema.__name__
            or contract.get("source_hash") != work_hash or contract.get("failed_responses") != count
            or contract.get("authority_validation") != (validation if validation is not None else state.get("authority_validation"))):
        raise StateConflict("Ordinary review correction lost its exact rejected source request")
    if source.stage == "review":
        obligation = digest(source.schema.model_json_schema())
        prototype = source.access.purpose == "prototype_review"
        basis = source.request["prototype_review_basis" if prototype else "controller_review_basis"]
        authority = "prototype_review_authority" if prototype else "review_authority"
        validation = state.get("authority_validation") or {}
        if (state.get("authority_rejections") != rejections or validation.get("contract") != authority
                or get("proposal-recovery/count/" + owner) != count
                or failure.get("obligations") != [obligation]
                or failure.get("id") != digest([owner, "structured_response", [obligation]])
                or validation.get("version") != basis["version"]
                or validation.get("basis_hash", basis["hash"]) != basis["hash"]):
            raise StateConflict("Ordinary review correction lost its original validation failure")
        if prototype:
            from .prototype_review import correction_feedback

            correction_feedback(source.request, validation, source.engine.artifacts)
    return failure, work_hash


def _rejected_transport(source, router, db, get, rows, logical_attempt, work_hash, *, persisted=False,
                        selection=None, allow_alias=False, alias_config=None, cached_owner_rows=None,
                        rejection_phases=None):
    from .providers import ORDINARY_EXECUTION_PROTOCOL

    store, run, stage, operation = router.store, source.run, source.stage, source.operation
    cfg = router.config.load()
    provider = cfg.active_provider
    claim_key = "infra/" + operation + "/" + provider
    claim = get(claim_key) or {}
    alias = get("invocation/" + operation)
    if (not isinstance(claim, dict)
            or (not persisted and not allow_alias and alias is not None) or get("provider-result/" + operation) is not None
            or any(claim.get(key) != value for key, value in {
                "version": 1, "kind": "ordinary_shared_provider", "status": "reserved", "pending": True,
                "run": run, "stage": stage, "operation": operation, "provider": provider,
                "role": "read_only", "logical_attempt": logical_attempt}.items())
            or not claim.get("attempt")):
        raise StateConflict("Ordinary review correction lost its failed managed attempt")
    design = design_review(source.engine, stage, operation, source.access)
    if design:
        from .design_rejection import issued_config
        from .ordinary_provider_ticket import legacy_design_owner

        if selection is not None and selection != router.config.resolve_ordinary(stage, config=alias_config)["fingerprint"]:
            raise StateConflict("Ordinary design correction changed its issued provider selection")
        if "issuance" in claim:
            cfg = issued_config(cfg, claim)
            issued = claim["issuance"]
            cfg = historical_config(router.config, cfg, db, get, claim, issued.get("selection"),
                lambda prior: invocation_identity(stage, source.request, source.schema, source.work, prior, work_hash,
                    digest([ORDINARY_EXECUTION_PROTOCOL, stage, issued.get("selection")])) == issued.get("engine_identity"))
        selected = router.config.resolve_ordinary(stage, config=cfg)
        selection = selected["fingerprint"]
        if "issuance" not in claim and (source.route != "retry" or not design_review(source.engine, stage, operation, source.access)
                or claim.get("owner") != legacy_design_owner(store, db, get, run, operation, source.request,
                    source.schema, source.work, source.access, selected, cached_owner_rows=cached_owner_rows)):
            raise StateConflict("Ordinary design correction lost its exact pre-issuance review owner")
        identity = invocation_identity(stage, source.request, source.schema, source.work, cfg, work_hash,
                                        digest(["ordinary-shared-transport-v1", provider, selection]))
    else:
        from .design_rejection import _claims

        if set(_claims(store, db, run, operation)) != {claim_key} or "issuance" in claim:
            raise StateConflict("Review correction lost its single original transport claim")
        cfg, issued, identity = rejected_input(source.engine, db, get, stage, operation, source.request,
                                               source.schema, source.work, work_hash)
        if selection is not None and selection != issued:
            raise StateConflict("Explicit review authorization changed its issued selection")
        selection = issued
    execution = digest([ORDINARY_EXECUTION_PROTOCOL, stage, selection])
    original_identity = invocation_identity(stage, source.request, source.schema, source.work, cfg, work_hash,
                                            execution)
    if design and "issuance" in claim and claim["issuance"] != {
            "revision": cfg.config_revision, "selection": selection, "engine_identity": original_identity,
            "transport_identity": identity}:
        raise StateConflict("Ordinary design correction lost its originally issued review")
    rows.update(_managed_rejection(store, source.engine.artifacts, db, get, claim, selection, identity,
                                  phases=rejection_phases or (("structured_response", "response_schema_validation")
                                          if source.route == "completion" else ("structured_response",)),
                                  reject_refusal=source.access.purpose in {"research_review", "plan_review", "prototype_review"}))
    if persisted:
        # Engine normalization links its logical operation to the corrected
        # child, but that alias is never a second physical provider result.
        retry = f"{operation}/response-retry/{_observation(source)}"
        corrected = get("invocation/" + retry)
        # The alias was normalized with the child's actual model, even if the
        # parent and the current session used two other selections.
        child = get("infra/" + retry + "/" + provider) or {}
        transport = ((corrected or {}).get("provider_receipt") or {}).get("ordinary_transport") or {}
        if not transport.get("selection") or child.get("operation") != retry:
            raise StateConflict("Completed ordinary review correction lost its physical selection")
        child_execution = digest([ORDINARY_EXECUTION_PROTOCOL, stage, transport["selection"]])

        def link(config):
            return invocation_identity(stage, source.request, source.schema, source.work, config, work_hash, child_execution)

        if alias_config is None:
            alias_config = historical_config(router.config, router.config.load(), db, get, child, transport["selection"],
                                             lambda prior: link(prior) == (alias or {}).get("identity"))
        alias_identity = link(alias_config)
        if (not isinstance(corrected, dict) or alias != {**corrected, "recovered_from": retry,
                                                         "identity": alias_identity}):
            raise StateConflict("Completed ordinary review correction lost its exact logical link")
    rows.update({claim_key: claim, "invocation/" + operation: alias if allow_alias else None,
                 "provider-result/" + operation: None})
    return identity, claim["attempt"]


def _managed_rejection(store, artifacts, db, get, claim, selection, identity, *, reject_refusal,
                       phases=("structured_response",)):
    run, attempt, operation, stage, provider = (claim[name] for name in
                                                ("run", "attempt", "operation", "stage", "provider"))
    cleanup = require_cleanup(store, run, {"attempt": attempt, "operation": operation, "stage": stage,
                                            "provider": provider, "config_hash": selection}, db=db)
    failure_key = "provider-failure/" + attempt
    pointer = get(failure_key)
    if (cleanup["outcome"] != "error" or cleanup["supervisor"] != claim.get("process_record")
            or os.path.lexists(cleanup["supervisor"]) or cleanup["input_identity"] != identity
            or not isinstance(pointer, dict) or pointer.get("kind") != "provider_failure"):
        raise StateConflict("Ordinary review correction lost its actual managed cleanup")
    try:
        evidence = artifacts.json(pointer)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise StateConflict("Ordinary review correction lost its managed failure evidence") from exc
    expected = {"version": 1, "authority": "provider_failure_observation", "run_id": run, "attempt": attempt,
                "stage": stage, "operation": operation, "provider": provider,
                "input_identity": identity, "category": "controller_rejected",
                "returncode": 0, "terminal_count": 1, "terminal_failure_count": 0,
                "projection_complete": True, "result_seen": True, "decoder_finished": True}
    if (not isinstance(evidence, dict) or evidence.get("phase") not in phases
            or any(evidence.get(key) != value for key, value in expected.items())):
        raise StateConflict("Ordinary review correction did not follow a completed response rejection")
    if reject_refusal:
        from .clarify_anchor_recovery import _native_refusal

        if (evidence.get("tool_error_count") != 0 or evidence.get("errors_truncated")
                or evidence.get("terminal_failures_truncated") or _native_refusal(evidence)):
            raise StateConflict("Review correction cannot replay a refused or uncertain provider operation")
    return {"provider-cleanup/" + attempt: cleanup, failure_key: pointer}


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
        raise StateConflict("Ordinary review correction cannot borrow a different decision")
    owner[0]()
    raw = {"decision_request": request, **row["attempt_context"]}
    prepared, exact = source.engine._prepare_invocation_context(stage, raw, DecisionResult, source.work,
                                                               source.run, operation, access)
    frozen_key = "recovery/invocation-inputs/" + digest([stage, operation])
    frozen = get(frozen_key) or {}
    if (exact is not schema or prepared != context or frozen.get("context") != context
            or frozen.get("source_hash") != work_hash):
        raise StateConflict("Ordinary review correction decision lost its frozen wire request")
    rows.update({key: row, frozen_key: frozen})


def _permit(source, db, get, rows, failure, work_hash, *, completed=False, replay=False, prototype_sources=None):
    state = source.state
    permit_key = state.get("permit")
    count = _observation(source)
    proposal_phase = "completed" if completed else "authorized"
    if (not isinstance(permit_key, str) or state.get("permit_active") != state.get("active")
            or state.get("attempt") != count or state.get("phase") != proposal_phase):
        raise StateConflict("Ordinary review correction lacks its one reserved follow-up")
    permit = source.engine.recovery_policy.validate_consumption(source.run, permit_key, expected={"recheck"}, db=db)
    cycle_id = digest([failure["origin_id"], failure["id"], count])
    cycle_key = "recovery/cycles/" + cycle_id
    cycle = get(cycle_key) or {}
    permit_phases = {"completed"} if completed else {"started", "completed"} if replay else {"started"}
    if (not permit or permit_key != "recovery/permits/" + digest([cycle_id, "proposal-response"])
            or permit.get("phase") not in permit_phases
            or permit.get("cycle_id") != cycle_id or permit.get("authority_failure") != failure
            or permit.get("source_hash") != work_hash or permit["action"].get("failure_id") != failure["id"]
            or permit["action"].get("budget_owner") != failure["origin_id"]
            or cycle.get("id") != cycle_id or cycle.get("failure_id") != failure["id"]
            or cycle.get("owner") != failure["origin_id"] or cycle.get("observation") != count
            or permit_key not in cycle.get("permits", [])):
        raise StateConflict("Ordinary review correction lost its exact same-source recheck permit")
    finished = permit["phase"] == "completed"
    if source.stage == "review":
        snapshot_key = "recovery/request-snapshots/" + digest([cycle_id, "proposal-response"])
        snapshot = get(snapshot_key) or {}
        request = snapshot.get("request") or {}
        scope = request.get("scope") or {}
        applied_key = "decisions/applied/" + digest([permit_key, request])
        applied = get(applied_key) or {}
        actor = permit.get("actor")
        allowed = {"human", "agent"} if source.access.purpose in {"plan_review", "prototype_review"} else {"human"}
        authority_sources = (prototype_sources if source.access.purpose == "prototype_review"
                             else source.request["controller_review_basis"]["source_identity"])
        if (actor not in allowed or applied.get("actor") != actor
                or applied.get("applied") is not True or applied.get("request") != request
                or (applied.get("result") or {}).get("selected_action") != "recheck"
                or (applied.get("result") or {}).get("action") != "approve"
                or (request.get("evidence") or {}).get("failure") != failure
                or scope.get("one_action") is not True or scope.get("candidates") != {"recheck": permit["action"]}
                or scope.get("tasks") != [] or scope.get("allowed_paths") != []
                or permit.get("owner") != failure["origin_id"] or permit.get("plan_hash") != digest(None)
                or permit.get("task_scopes") != {}
                or source.access.purpose == "prototype_review" and prototype_sources is None
                or permit.get("authority_sources") != authority_sources
                or cycle.get("permits") != [permit_key]
                or cycle.get("phase") != ("completed" if finished else "reserved")
                or (cycle.get("outcomes"), permit.get("outcome_hash")) != (
                    (permit.get("outcome"), digest(permit.get("outcome"))) if finished else ({}, ""))
                or not finished and permit.get("outcome") != {}):
            raise StateConflict("Ordinary review correction lost its authorized recheck lineage")
        if actor == "agent":
            decision_key = applied.get("result_key")
            decision = get(decision_key) if isinstance(decision_key, str) else None
            if (decision_key != "decisions/requests/" + digest(request) or not isinstance(decision, dict)
                    or decision.get("request") != request or decision.get("result") != applied["result"]
                    or decision.get("pending") is not True or decision.get("failed")):
                raise StateConflict("Review correction lost its applied decision response")
            rows[decision_key] = decision
        rows.update({snapshot_key: snapshot, applied_key: applied,
                     "proposal-recovery/count/" + failure["origin_id"]: count})
    rows.update({permit_key: permit, cycle_key: cycle})
    return permit


def _prototype_parent(source, router, db, get, rows, data):
    from .candidate_workspace import CandidateWorkspace
    from .models import strict_schema
    from .ordinary_provider_ticket import _bind_prototype_reentry_parent, _prototype_review_owner

    producer, attempt = _prototype_review_owner(router, get, rows, source.request, source.schema, source.operation,
        source.access, data, digest([source.request, strict_schema(source.schema)]))
    if data.get("parent") and not rows[producer].get("scope_reassessment"):
        candidates = CandidateWorkspace(router.store, None)
        _bind_prototype_reentry_parent(db, get, rows, source.access.candidate, data, candidates)
    return attempt, rows[producer]["authority_sources"]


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
        raise StateConflict("Ordinary review recovery crossed its original candidate")
    failure, work_hash = _failure(source, get)
    prototype_sources = None
    if source.access.purpose == "prototype_review":
        logical_attempt, prototype_sources = _prototype_parent(source, router, db, get, rows, data)
    else:
        _, logical_attempt = verify_parent(router, get, rows, source.stage, source.request, source.schema,
                                          work, run, source.operation, source.access, data)
    _rejected_transport(source, router, db, get, rows, logical_attempt, work_hash)
    if source.route == "decision":
        _decision(source, get, rows, stage, operation, context, schema, access, failure, work_hash)
    elif source.route == "retry":
        _permit(source, db, get, rows, failure, work_hash, prototype_sources=prototype_sources)
        count = _observation(source)
        if ((stage, operation, access, schema) != (source.stage, f"{source.operation}/response-retry/{count}",
                source.access, source.schema) or context != response_retry(
                    source.engine, source.stage, source.operation, source.request, schema, source.access, source.state, count)):
            raise StateConflict("Ordinary review correction changed its exact one-shot review")
    else:
        raise StateConflict("Unknown ordinary review recovery route")
    rows[source.key] = source.state
    authority_sources = (prototype_sources if source.access.purpose == "prototype_review"
                         else source.request["controller_review_basis"]["source_identity"])
    return source.key, digest([operation, access.input_seal, failure["id"]]), authority_sources


async def replay(engine, run, stage, operation, request, schema, work, access, key, state):
    """A completed correction still needs its exact signed provider result and cleanup."""
    source = _Source(engine, run, operation, request, schema, work, access, key, state, "completed", stage=stage)
    with engine.store.connect() as db:
        db.execute("BEGIN")

        def get(name):
            return engine.store.checkpoint_get_db(db, run, name)

        failure, work_hash = _failure(source, get)
        rows = {}
        attempt, prototype_sources = digest([operation, access.input_seal]), None
        if access.purpose == "prototype_review":
            data = engine.authoring.candidates.record(access.candidate)
            attempt, prototype_sources = _prototype_parent(source, engine.agent, db, get, rows, data)
        _rejected_transport(source, engine.agent, db, get, rows, attempt, work_hash, persisted=True)
        permit = _permit(source, db, get, rows, failure, work_hash, completed=True, prototype_sources=prototype_sources)
    count = _observation(source)
    result = await engine._invoke_once(stage, response_retry(engine, stage, operation, request, schema, access, state, count), schema,
        work, run, f"{operation}/response-retry/{count}", True, logical_operation=operation, logical_context=request,
        workspace_access=access, interactive_retry=False, _persisted_only=True)
    body = result.model_dump()
    if (engine.artifacts.json(state["result"]) != body
            or permit.get("outcome") != {"status": "response_validated", "response_hash": digest(body)}):
        raise StateConflict("Completed ordinary review correction differs from its managed result")
    return result


def v1_design_revision(get, provider, operation, invocation, *reselection_revisions):
    record = get(_V1_DESIGN_RESELECTION)
    if (isinstance(record, dict) and record.get("version") == 1
            and record.get("binding") == digest([provider, operation, invocation])
            and type(record.get("after")) is int and record["after"] in reselection_revisions
            and type(record.get("before")) is int and 0 <= record["before"] < record["after"]):
        return record["before"]
    return None


def remember_v1_design_reselection(store, run, provider, revision):
    """Keep the pre-reselection revision for this exact old cached review across interruption."""
    from .candidate_workspace import CandidateRef

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")

        def get(name):
            return store.checkpoint_get_db(db, run, name)

        pending = get("candidate/design")
        if (not isinstance(pending, dict) or pending.get("integrated") or "review_correction" in pending
                or not isinstance(pending.get("review"), dict) or pending["review"].get("approved") is not True):
            return
        try:
            ref = CandidateRef.model_validate(pending["candidate"])
            operation = "design/review/" + ref.seal["hash"]
        except (KeyError, TypeError, ValueError):
            return
        invocation = get("invocation/" + operation)
        receipt = invocation.get("provider_receipt") if isinstance(invocation, dict) else None
        transport = receipt.get("ordinary_transport") if isinstance(receipt, dict) else None
        if (ref.run != run or invocation is None or not isinstance(transport, dict) or transport.get("version") != 1
                or invocation.get("recovered_from") or invocation.get("execution_provider") != provider
                or invocation.get("artifact") != pending.get("review_artifact")):
            return
        # The preceding intent may have stopped on either side of config.activate.
        before = v1_design_revision(get, provider, operation, invocation, revision, revision + 1)
        store._put(db, run, _V1_DESIGN_RESELECTION, {"version": 1,
            "binding": digest([provider, operation, invocation]),
            "before": revision if before is None else before, "after": revision + 1})


def verify_cached_design(engine, run, ref, document, pending, *, corrected_proof=False, db=None):
    """Prove the cached verdict came from the original review or its one correction."""
    from .candidate_workspace import WorkspaceAccess
    from .design_rejection import _claims
    from .models import ReviewResult
    from .ordinary_provider_ticket import legacy_design_owner

    operation = "design/review/" + ref.seal["hash"]
    access = WorkspaceAccess(mode="read_only", purpose="design_review", candidate=ref, input_seal=ref.seal)
    if not design_review(engine, "review", operation, access):
        return None
    store, candidates = engine.store, engine.authoring.candidates
    owner = "proposal/" + digest(["review", operation])
    retry_prefix = operation + "/response-retry/"
    child = retry_prefix + "1"
    if "review_correction" in pending and pending["review_correction"] != child:
        raise StateConflict("Cached ordinary design verdict lost its exact correction provenance")
    work = Path(ref.source)
    request, schema = engine._prepare_invocation_context("review",
        engine._design_review_context(ref, document, pending["request"]), ReviewResult, work, run, operation, access)
    with (store.connect() if db is None else nullcontext(db)) as connection:
        if db is None:
            connection.execute("BEGIN")

        def get(name):
            return store.checkpoint_get_db(connection, run, name)

        invocation = get("invocation/" + operation)
        if invocation and invocation.get("completion"):
            from .authority_completion import replay
            key = state_key(engine, run, "review", operation, request, schema, work, access)
            data = candidates.record(ref)
            if get("candidate/design") != pending or get(candidates._key(ref.id)) != data:
                raise StateConflict("Cached architecture review source changed")
            gate = _retained_design_gate(engine.artifacts, ref, pending["review_artifact"], data)
            original_data, original_pending = _legacy_cached_owner_rows(pending, data, gate)
            result = replay(engine, run, "review", operation, request, schema, work, access, key, get(key),
                            before={candidates._key(ref.id): original_data, "candidate/design": original_pending},
                            db=connection)
            if result.model_dump() != pending["review"] or invocation["artifact"] != pending["review_artifact"]:
                raise StateConflict("Cached architecture verdict differs from its completed review")
            return gate
        rejected_parent = any(isinstance(claim, dict) and claim.get("kind") == "ordinary_shared_provider"
                              and claim.get("status") == "reserved"
                              for claim in _claims(store, connection, run, operation).values())
        correcting = ("review_correction" in pending or rejected_parent
                      or isinstance(invocation, dict) and "recovered_from" in invocation
                      or get("proposal-recovery/count/" + owner) is not None
                      or any(store.checkpoint_keys_db(connection, run, prefix=prefix + retry_prefix)
                             for prefix in ("invocation/", "provider-result/", "infra/")))
        if not correcting:
            if corrected_proof:
                return None
            retained = (engine._retained_ordinary_completion("review", request, schema, work, run, operation,
                        access, tree_hash(work), invocation, require_retired_cleanup=True, db=connection,
                        cached_original_design=True)
                        if isinstance(invocation, dict) else None)
            transport = invocation["provider_receipt"]["ordinary_transport"] if retained and not retained[4] else {}
            if (retained is None or retained[4] or retained[3].model_dump() != pending["review"]
                    or invocation["artifact"] != pending.get("review_artifact")
                    or transport["logical_attempt"] != digest([operation, ref.seal])):
                raise StateConflict("Cached ordinary design verdict lost its exact original managed review")
            data = candidates.record(ref)
            gate = _retained_design_gate(engine.artifacts, ref, pending["review_artifact"], data)
            if transport["version"] == 1:
                try:
                    selected = engine.config.resolve_ordinary("review", config=retained[0])
                except ConfigurationError as exc:
                    raise StateConflict("Cached pre-issuance design review lost its provider selection") from exc
                if selected["fingerprint"] != transport["selection"]:
                    raise StateConflict("Cached pre-issuance design review changed its provider selection")
                if (get(candidates._key(ref.id)) != data or get("candidate/design") != pending
                        or transport["owner"] != legacy_design_owner(store, connection, get, run, operation, request, schema,
                            work, access, selected, cached_owner_rows=_legacy_cached_owner_rows(pending, data, gate))):
                    raise StateConflict("Cached pre-issuance design review lost its exact original owner")
            return gate
        key = state_key(engine, run, "review", operation, request, schema, work, access)
        return replay_design(engine, run, operation, request, schema, work, access, key, get(key),
                             cached_design=pending, corrected_proof=corrected_proof, db=connection)


def _retained_design_gate(artifacts, ref, review_artifact, data):
    gates, history = data.get("gates", {}), data.get("gate_history", [])
    if not isinstance(gates, dict) or not isinstance(history, list):
        raise StateConflict("Cached ordinary design verdict has invalid candidate gates")

    expected = {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": "design_review",
        "passed": True, "evidence": [review_artifact], "spec_hash": digest(data["spec"])}
    gate = artifacts.reference(expected, "candidate_gate")
    retained = []
    try:
        for receipt in history:
            observation = artifacts.json(receipt)
            if (not isinstance(observation, dict) or observation.keys() != expected.keys()
                    or observation["version"] != 1 or observation["candidate"] != ref.id
                    or not isinstance(observation["kind"], str)
                    or receipt != artifacts.reference(observation, "candidate_gate")):
                raise ValueError("Invalid candidate gate artifact")
            if observation["kind"] == "design_review":
                retained.append(receipt)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise StateConflict("Cached ordinary design verdict lost its exact retained design gate") from exc
    if "design_review" not in gates and not retained:
        return None
    if (retained != [gate] or history[-1] != gate
            or "design_review" in gates and gates["design_review"] != gate):
        raise StateConflict("Cached ordinary design verdict lost its exact retained design gate")
    return gate


def restore_design_gate(candidates, ref, data, gate):
    """Restore the pointer to a verified receipt without appending to its history."""
    gates = data.get("gates", {})
    if "design_review" in gates:
        return
    from .candidate_environment_prerequisite import forbid_readiness_mutation

    forbid_readiness_mutation()
    store, key = candidates.store, candidates._key(ref.id)

    def reconcile(db, updates):
        if store.checkpoint_get_db(db, ref.run, key) != data or data.get("gate_history", [])[-1:] != [gate]:
            raise StateConflict("Cached ordinary design verdict lost its exact retained design gate")
        return {}

    store.checkpoints(ref.run, {key: {**data, "gates": {**gates, "design_review": gate}}}, publication=reconcile)


def _legacy_cached_owner_rows(pending, data, gate):
    """Reconstruct only the controller additions made after this child completed."""
    design = {key: value for key, value in pending.items()
              if key not in {"review", "review_artifact", "review_correction"}}
    if gate is None:
        return data, design
    gates, history = data.get("gates", {}), data["gate_history"]
    # Retain any earlier gates and history in the digest. Only the final exact
    # design gate and the fields introduced with it are absent from the owner.
    candidate = {key: value for key, value in data.items() if key not in {"gates", "gate_history"}}
    other_gates = {name: receipt for name, receipt in gates.items() if name != "design_review"}
    if other_gates:
        candidate["gates"] = other_gates
    if len(history) > 1:
        candidate["gate_history"] = history[:-1]
    return candidate, design


def _guard_missing_design_child(source, db, get):
    """Recognize durable validation without reconstructing missing transport receipts."""
    from .design_rejection import _claims
    from .review_authority import validate_review
    from .workflow_authority import review_candidate

    store, run = source.engine.store, source.run
    child = source.operation + "/response-retry/1"
    failure = source.state.get("active", {}).get("failure", {})
    expected = {"version": 1, "kind": "ordinary_shared_provider", "status": "completed", "pending": False,
                "run": run, "stage": "review", "operation": child, "role": "read_only",
                "logical_attempt": digest([child, source.access.input_seal, failure.get("id")])}
    completed = any(isinstance(claim, dict) and claim.get("attempt") and claim.get("issuance")
                    and key == "infra/" + child + "/" + str(claim.get("provider"))
                    and all(claim.get(field) == value for field, value in expected.items())
                    for key, claim in _claims(store, db, run, child).items())
    basis = source.request["controller_review_basis"]
    candidate = review_candidate("design", source.request)
    verdicts = set()
    for key, receipt in store.checkpoint_rows_db(db, run, prefix="authority/reviews/"):
        if (isinstance(receipt, dict) and receipt.get("version") == 1 and receipt.get("operation") == source.operation
                and receipt.get("basis") == basis and receipt.get("owned_candidate") == candidate
                and isinstance(review := receipt.get("review"), dict) and type(review.get("approved")) is bool
                and receipt.get("review_hash") == (review_hash := digest(review))
                and key == "authority/reviews/" + review_hash):
            validate_review(review, basis)
            verdicts.add(review["approved"])
    if verdicts == {True} or not (False in verdicts or completed):
        return
    failure, work_hash = _failure(source, get)
    _permit(source, db, get, {}, failure, work_hash, replay=True)
    raise StateConflict("Validated architecture correction lost its exact managed child checkpoints")


def reconcile_design_rejection(engine, run, phase):
    """Finish the active correction's durable negative without entering any workflow stage."""
    from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
    from .models import DocumentMetadata, ReviewResult

    if phase.get("output_protocol") != "workspace-files-v1" or not phase.get("candidate") or not phase.get("metadata"):
        return None
    ref = CandidateRef.model_validate(phase["candidate"])
    if ref.run != run or ref.seal is None:
        return None
    operation = "design/review/" + ref.seal["hash"]
    access = WorkspaceAccess(mode="read_only", purpose="design_review", candidate=ref, input_seal=ref.seal)
    store, candidates = engine.store, engine.authoring.candidates
    child = operation + "/response-retry/1"
    with store.connect() as db:
        def get(name):
            return store.checkpoint_get_db(db, run, name)

        saved, physical, alias = (get(key) or {} for key in
                                 ("invocation/" + child, "provider-result/" + child, "invocation/" + operation))
        if not (saved or physical or alias.get("recovered_from") == child
                or get("proposal-recovery/count/proposal/" + digest(["review", operation])) == 1):
            return None
        review = saved.get("result") or {}
        aliased = (alias.get("result") or {}) if alias.get("recovered_from") == child else {}
        negative = review.get("approved") is False or aliased.get("approved") is False
        if not negative and physical and not review:
            review = engine.artifacts.json(physical["artifact"])
            negative = review.get("approved") is False
        if not negative and (review.get("approved") is True or aliased.get("approved") is True):
            return None
    data = candidates.record(ref)
    work = Path(ref.source)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        request, schema = engine._prepare_invocation_context("review", engine._design_review_context(
            ref, DocumentMetadata.model_validate(phase["metadata"]), phase["request"]),
            ReviewResult, work, run, operation, access)
        key = state_key(engine, run, "review", operation, request, schema, work, access)
        state = store.get(run, key) or {}
        if state.get("completion"):
            return None  # The joined review has its own typed publication and replay.
        if not negative:
            if state.get("phase") == "completed":
                verdict = engine.artifacts.json(state["result"]).get("approved")
                if verdict is True:
                    return None
                if verdict is not False:
                    raise StateConflict("Completed corrected architecture proposal has no exact verdict")
            else:
                permit = store.get(run, state.get("permit", "")) or {}
                if physical or (permit.get("phase") == "completed"
                                and permit.get("outcome", {}).get("status") == "response_validated"):
                    raise StateConflict("Validated architecture correction lost its durable verdict")
                if state.get("phase") == "authorized" and not saved and not physical and not aliased:
                    source = _Source(engine, run, operation, request, schema, work, access, key, state, "retry",
                                     stage="review")
                    with store.connect() as db:
                        _guard_missing_design_child(source, db, lambda name: store.checkpoint_get_db(db, run, name))
                return None
        if not design_review(engine, "review", operation, access):
            raise StateConflict("Corrected architecture rejection requires its exact native review owner")
        candidates.verify_seal(ref, ref.seal)
        result = replay_design(engine, run, operation, request, schema, work, access, key, state,
                               reconciling_negative=True)
        if result is None:
            raise StateConflict("Corrected architecture rejection has no committed managed response")
        body = result.model_dump()
        completed = state if state["phase"] == "completed" else {
            **state, "phase": "completed", "result": engine.artifacts.put(body, "recovered_proposal")}
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")

            def get(name):
                return store.checkpoint_get_db(db, run, name)

            if get("candidate/design") != phase or get(key) != state:
                raise StateConflict("Corrected architecture rejection changed before publication")
            candidates.verify_seal(ref, ref.seal)
            replayed = replay_design(engine, run, operation, request, schema, work, access, key, state,
                                     reconciling_negative=True, db=db)
            if replayed is None or replayed.model_dump() != body:
                raise StateConflict("Corrected architecture verdict changed before publication")
            permit = get(state["permit"])
            if permit["phase"] == "started":
                outcome = {"status": "response_validated", "response_hash": digest(body)}
                for name, value in engine.recovery_policy.completion_updates(run, state["permit"], outcome).items():
                    store._put(db, run, name, value)
            phase = {**phase, "review": body, "review_artifact": get("invocation/" + child)["artifact"],
                     "review_correction": child}
            if completed != state:
                store._put(db, run, key, completed)
            store._put(db, run, "candidate/design", phase)
        return phase


def replay_design(engine, run, operation, request, schema, work, access, key, state, *, cached_design=None,
                  corrected_proof=False, reconciling_negative=False, db=None):
    """Verify committed correction evidence, returning the verdict or the exact cached gate."""
    from .ordinary_provider_ticket import _phase_owner
    from .workflow_authority import review_candidate

    if cached_design is not None and (not isinstance(state, dict) or state.get("phase") != "completed"):
        raise StateConflict("Cached ordinary design correction lost its completed proposal")
    source = _Source(engine, run, operation, request, schema, work, access, key, state, "retry", stage="review")
    completed = state.get("phase") == "completed"
    in_transaction = db is not None
    retry_prefix = operation + "/response-retry/"
    child = retry_prefix + "1"
    store, candidates = engine.store, engine.authoring.candidates
    with (store.connect() if db is None else nullcontext(db)) as connection:
        if db is None:
            connection.execute("BEGIN")
        db = connection

        def get(name):
            return store.checkpoint_get_db(db, run, name)

        saved = get("invocation/" + child)
        published = get("provider-result/" + child)
        claims = store.checkpoint_keys_db(db, run, prefix="infra/" + retry_prefix)
        if (saved is None and published is None and not claims and get("invocation/" + operation) is None
                and state.get("phase") == "authorized"):
            return None  # The normal ticket must still prove a current started permit before dispatch.
        failure, work_hash = _failure(source, get)
        rows = {}
        permit = _permit(source, db, get, rows, failure, work_hash, completed=completed, replay=True)
        data = candidates.record(access.candidate)
        _, logical_attempt = _phase_owner(engine.agent, get, {}, "review", request, schema, work, run,
                                          operation, access, data, cached_design=cached_design)
        if (not isinstance(saved, dict) or not isinstance(published, dict)
                or set(claims) != {"infra/" + child + "/" + engine.config.load().active_provider}):
            raise StateConflict("Ordinary design correction has no exact committed child; no redispatch")
        correction = retry_request(request, schema, state, 1)
        retained = engine._retained_ordinary_completion("review", correction, schema, work, run, child, access,
            work_hash, saved, require_retired_cleanup=True, db=db, design_correction=True)
        transport = published.get("ordinary_transport") or {}
        if (retained is None or not transport.get("selection")
                or transport.get("logical_attempt") != digest([child, access.input_seal, failure["id"]])):
            raise StateConflict("Ordinary design correction lost its exact managed child")
        cfg, execution, identity, result, raw = retained
        if reconciling_negative and (result.approved or raw and in_transaction):
            raise StateConflict("Startup reconciliation requires the exact retained corrected rejection")
        body = result.model_dump()
        review_hash = digest(body)
        if not raw and get("authority/reviews/" + review_hash) != {
                "version": 1, "basis": request["controller_review_basis"], "review": body,
                "review_hash": review_hash, "operation": operation,
                "owned_candidate": review_candidate("design", request)}:
            raise StateConflict("Ordinary design correction lost its normalized authority receipt")
        if permit["phase"] == "completed" and permit.get("outcome") != {
                "status": "response_validated", "response_hash": review_hash}:
            raise StateConflict("Ordinary design correction differs from the completed permit outcome")
        if completed:
            try:
                matches = not raw and engine.artifacts.json(state["result"]) == body
            except (KeyError, OSError, TypeError, ValueError) as exc:
                raise StateConflict("Completed ordinary design correction lost its retained proposal") from exc
            if not matches:
                raise StateConflict("Completed ordinary design correction differs from its managed result")
        cached_owner_rows = None
        if cached_design is not None:
            if cached_design["review"] != body or cached_design.get("review_artifact") != saved["artifact"]:
                raise StateConflict("Cached ordinary design verdict differs from its managed correction")
            if any(store.checkpoint_keys_db(db, run, prefix=prefix + retry_prefix) != [prefix + child]
                   for prefix in ("invocation/", "provider-result/")):
                raise StateConflict("Cached ordinary design correction has more than its exact committed child")
        if get(candidates._key(access.candidate.id)) != data:
            raise StateConflict("Ordinary design correction lost its current candidate")
        gate = _retained_design_gate(engine.artifacts, access.candidate, saved["artifact"], data)
        if gate is not None and not completed:
            raise StateConflict("Ordinary design correction retained a gate before its completed proposal")
        if gate is not None and not result.approved:
            raise StateConflict("Rejected ordinary design correction has a retained passing gate")
        parent = get("infra/" + operation + "/" + cfg.active_provider)
        if isinstance(parent, dict) and "issuance" not in parent and (cached_design is not None or gate is not None):
            cached_owner_rows = _legacy_cached_owner_rows(get("candidate/design"), data, gate)
        _rejected_transport(source, engine.agent, db, get, rows, logical_attempt, work_hash,
                            selection=transport["selection"], persisted=not raw, alias_config=cfg,
                            cached_owner_rows=cached_owner_rows)
        if corrected_proof:
            from .design_rejection import _claims

            parent = "infra/" + operation + "/" + cfg.active_provider
            if (raw or not completed or gate is not None or result.approved or not cached_design
                    or cached_design.get("review_correction") != child
                    or set(_claims(store, db, run, operation)) != {parent}):
                raise StateConflict("Design re-entry needs the completed corrected rejection")
            keys = {*rows, *claims, key, candidates._key(access.candidate.id), "authority/reviews/" + review_hash,
                    "provider-cleanup/" + published["attempt"], "invocation/" + child, "provider-result/" + child}
            return {"parent": operation, "child": child, "permit": state["permit"], "parent_claim": parent,
                    "verdict": review_hash, "artifact": saved["artifact"],
                    "proposal_artifact": state["result"],
                    "rows": {name: digest(get(name)) for name in sorted(keys)}}
        if reconciling_negative and not raw:
            from .review_authority import validate_review

            validate_review(result, request["controller_review_basis"])
            return result
    result = engine._validate_stage_response(result, "review", correction, run)
    if raw:
        return engine._record_invocation(run, child, "review", correction, schema, result, work, work_hash,
                                         identity, cfg, execution, access, operation, request, None,
                                         **({"replaying_review": True} if reconciling_negative else {}))
    return gate if cached_design is not None else result
