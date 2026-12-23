"""Complete an ordinary sealed plan review one verified criterion at a time."""
from contextvars import ContextVar
from dataclasses import replace

from pydantic import Field, create_model

from . import review_completion as completion
from .contract_reentry import RevisionDisposition
from .errors import InvalidStructuredResponse, RecoveryPathExhausted
from .faults import StateConflict
from .model_selection import progress_binding
from .models import EvidenceAssessment, Finding, Record
from .review_authority import (
    AmendmentAssessment,
    CriterionAssessment,
    FindingAuthority,
    InvalidAuthorityReview,
    ObligationSource,
    source_identity,
    validate_review,
)
from .util import digest
from .workspace import tree_hash

CONTEXT = "plan_review_completion"
PREFIX = "plan-review-completion/"
OPERATION = "plan-review"
INVOCATION = "invocation/" + OPERATION
_CURRENT = ContextVar(CONTEXT, default=None)
_RETAINED_DISPATCH = "Plan review still has a retained original dispatch"

FindingEvidence = create_model(
    "PlanFindingEvidence",
    __base__=Record,
    **{name: (field.annotation, field) for name, field in FindingAuthority.model_fields.items()
       if name not in {"finding_index", "criterion_id"}},
)


class PlanFinding(Finding):
    proof: FindingEvidence


class PlanCriterion(CriterionAssessment):
    findings: list[PlanFinding]


class PlanVerdict(Record):
    approved: bool
    summary: str
    choices_complete: bool
    requirements_preserved: bool
    explanation: str = Field(min_length=1)
    obligations: list[ObligationSource]
    amendments: list[AmendmentAssessment]
    revision_dispositions: list[RevisionDisposition]
    evidence_assessment: EvidenceAssessment


class PlanReviewPart(Record):
    basis_hash: str
    candidate_hash: str
    criteria: list[PlanCriterion]
    verdict: PlanVerdict | None


class PlanReviewStopped(RecoveryPathExhausted):
    code = "PLAN_REVIEW_COMPLETION_STOPPED"

    def __init__(self, key, reason):
        super().__init__({OPERATION: {"evidence": key}}, reason)


def applies(engine, rid, stage, operation, access, state, rejection_key):
    from .ordinary_coverage_recovery import _read_only_review

    if (not _read_only_review(engine, access)
            or (stage, operation, access.purpose) != ("review", OPERATION, "plan_review")):
        return False
    store = engine.store
    if state:
        return (state.get("phase") == "rejected" and state.get("authority_rejections") in {1, 2}
                and state.get("authority_validation", {}).get("contract") == "review_authority"
                and (engine.config.load().automation.enabled or store.get(rid, _key(rejection_key)) is not None))
    saved = store.get(rid, INVOCATION)
    if saved and saved.get("plan_review_completion"):
        return True
    if saved is not None or store.get(rid, "provider-result/" + OPERATION) is not None:
        return False
    with store.connect() as db:
        prefix = "infra/" + OPERATION + "/"
        return not any("/" not in key.removeprefix(prefix)
                       for key in store.checkpoint_keys_db(db, rid, prefix=prefix))


def _canonical(verdict, basis, items):
    coverage, findings, proofs = [], [], []
    for criterion in items:
        coverage.append({name: value for name, value in criterion.items() if name != "findings"})
        for finding in criterion["findings"]:
            proofs.append({**finding["proof"], "criterion_id": criterion["criterion_id"],
                           "finding_index": len(findings)})
            findings.append({name: value for name, value in finding.items() if name != "proof"})
    authority = {name: verdict[name] for name in
                 ("choices_complete", "requirements_preserved", "explanation", "obligations", "amendments")}
    if basis.get("revision"):
        authority["revision_dispositions"] = verdict["revision_dispositions"]
    return {"approved": verdict["approved"], "summary": verdict["summary"], "findings": findings,
            "authority": {**authority, "basis_hash": basis["hash"], "candidate_hash": basis["candidate_hash"],
                          "coverage": coverage, "findings": proofs}}


def _verified_items(part, basis, pending):
    if (part.basis_hash, part.candidate_hash) != (basis["hash"], basis["candidate_hash"]):
        return {}
    by_id = {}
    for item in part.criteria:
        by_id.setdefault(item.criterion_id, []).append(item.model_dump())
    verified = {}
    for criterion in basis["criteria"]:
        cid = criterion["id"]
        rows = by_id.get(cid, [])
        if cid not in pending or len(rows) != 1:
            continue
        row, = rows
        # Check this criterion with the normal authority validator. Overall
        # obligations, revisions and verdict are checked against the full basis.
        verdict = {"approved": row["status"] not in {"violated", "unverified"}, "summary": "",
                   "choices_complete": True, "requirements_preserved": True, "obligations": [],
                   "amendments": [], "revision_dispositions": [], "explanation": "Criterion validation"}
        try:
            validate_review(_canonical(verdict, basis, [row]), basis, criterion_id=cid)
        except InvalidAuthorityReview:
            continue
        verified[cid] = row
    return verified


def _complete(part, basis, items, request):
    if (part.verdict is None or (part.basis_hash, part.candidate_hash) != (basis["hash"], basis["candidate_hash"])
            or part.verdict.revision_dispositions and not basis.get("revision")):
        return None
    assessment = part.verdict.evidence_assessment
    if (assessment.candidate_hash, assessment.catalog_hash, assessment.source_binding) != (
            digest(request["plan"]), request["controller_evidence_capabilities"]["hash"],
            request["evidence_requirement_source"]["hash"]):
        return None
    body = _canonical(part.verdict.model_dump(), basis, [items[row["id"]] for row in basis["criteria"]])
    try:
        validate_review(body, basis)
    except InvalidAuthorityReview:
        return None
    return {**body, "evidence_assessment": assessment.model_dump()}


def _request(source, state):
    basis = source.request["controller_review_basis"]
    pending = [row["id"] for row in basis["criteria"] if row["id"] not in state["items"]]
    return {**source.request, CONTEXT: {"pending_criterion_ids": pending,
                                       "retained_criteria": list(state["items"].values())}}


def _key(rejection_key):
    return PREFIX + rejection_key.rsplit("/", 1)[-1]


def _child(key, state):
    return OPERATION + "/completion/" + key.removeprefix(PREFIX) + "/" + str(state["round"])


def _logical_attempt(child, source):
    return digest([child, source.access.input_seal])


def _prior_dispatch(source, db, get, rows, generation, parent_attempt):
    """A successor may leave a proven, retired transport in its original slot."""
    from .ordinary_coverage_recovery import _managed_rejection

    store, run = source.engine.store, source.run
    prefix = "infra/" + OPERATION + "/"
    original_slots = [key for key in store.checkpoint_keys_db(db, run, prefix=prefix)
                      if "/" not in key.removeprefix(prefix)]
    if not original_slots:
        return False
    if len(original_slots) != 1:
        raise StateConflict(_RETAINED_DISPATCH)
    slot, = original_slots
    claim = get(slot) or {}
    if (not isinstance(claim, dict) or claim.get("logical_attempt") in (None, parent_attempt) or not claim.get("attempt")
            or any(claim.get(key) != value for key, value in {
                "version": 1, "kind": "ordinary_shared_provider", "status": "reserved", "pending": True,
                "run": run, "stage": "review", "operation": OPERATION, "provider": slot.removeprefix(prefix),
                "role": "read_only"}.items())):
        raise StateConflict(_RETAINED_DISPATCH)
    history_prefix = INVOCATION + "/history/"
    for receipt_key in [INVOCATION, *store.checkpoint_keys_db(db, run, prefix=history_prefix)]:
        receipt = get(receipt_key) or {}
        seal = receipt.get("candidate_seal")
        old_generation = receipt.get("generation")
        if (not seal or type(old_generation) is not int or old_generation >= generation
                or digest([OPERATION, seal]) != claim["logical_attempt"]):
            continue
        key = receipt.get("plan_review_completion")
        if (not key or key != PREFIX + str(receipt.get("identity"))
                or receipt_key != INVOCATION and receipt_key != history_prefix + digest(receipt)):
            raise StateConflict(_RETAINED_DISPATCH)
        completion = get(key) or {}
        proposal_key = "proposal-recovery/requests/" + receipt["identity"]
        proposal = get(proposal_key)
        raw = receipt.get("result")
        proof_key = "authority/reviews/" + digest(raw)
        proof = get(proof_key) or {}
        if (not proposal or proposal.get("phase") != "rejected" or completion.get("legacy") != digest(proposal)
                or completion.get("generation") != old_generation or not receipt.get("artifact")
                or completion.get("result") != receipt["artifact"] or proof.get("review") != raw
                or proof.get("operation") != OPERATION or (proof.get("basis") or {}).get("hash") != completion.get("basis")):
            raise StateConflict(_RETAINED_DISPATCH)
        cleanup = get("provider-cleanup/" + claim["attempt"]) or {}
        rows.update(_managed_rejection(store, source.engine.artifacts, db, get, claim,
                                       cleanup.get("config_hash"), cleanup.get("input_identity"),
                                       reject_refusal=True))
        rows.update({slot: claim, receipt_key: receipt, key: completion, proposal_key: proposal, proof_key: proof})
        return True
    raise StateConflict(_RETAINED_DISPATCH)


def _original_evidence(source, router, db, get, rows, parent_attempt, work_hash, generation):
    from .delivery_review_correction import retry_request
    from .ordinary_coverage_recovery import _failure, _permit, _rejected_transport

    state = source.state
    if not state:
        for key in (source.key, "provider-result/" + OPERATION):
            if get(key) is not None:
                raise StateConflict(_RETAINED_DISPATCH)
            rows[key] = None
        historical = _prior_dispatch(source, db, get, rows, generation, parent_attempt)
        active_slot = "infra/" + OPERATION + "/" + router.config.load().active_provider
        rows.setdefault(active_slot, None)
        return historical
    count = state["authority_rejections"]
    _failure(source, get, rejections=count)
    _rejected_transport(source, router, db, get, rows, parent_attempt, work_hash, allow_alias=True)
    if count == 2:
        active = state.get("permit_active")
        if not active or not state.get("permit"):
            raise StateConflict("Plan review completion lost its original correction permit")
        validation = active["failure"]["evidence"]["response_contract"]["authority_validation"]
        prior = replace(source, state={**state, "active": active, "authority_validation": validation,
                                      "authority_rejections": 1, "phase": "authorized"})
        _permit(prior, db, get, rows, active["failure"], work_hash, replay=True)
        rows["proposal-recovery/count/" + active["failure"]["origin_id"]] = state["active"]["attempt"]
        child = OPERATION + "/response-retry/" + str(active["attempt"])
        _rejected_transport(replace(prior, operation=child,
                                    request=retry_request(source.request, source.schema, prior.state, active["attempt"])),
                            router, db, get, rows, digest([child, source.access.input_seal, active["failure"]["id"]]),
                            work_hash)
    rows[source.key] = state


def _retire_handoff_question(source, generation):
    """Retire only the old unanswered handoff prompt after proving its dispatch retired."""
    if source.state:
        return
    store, run = source.engine.store, source.run
    error = StateConflict(_RETAINED_DISPATCH)
    identity = digest([error.reason_code, error.phase, error.requirement.model_dump()])
    prefix = "prerequisite/" + identity
    question = f"{prefix}/{store.get(run, prefix, 0)}"
    if not any(row["key"] == question and row["artifact_hash"] == identity for row in store.pending(run)):
        return
    with store.connect() as db:
        db.execute("BEGIN")
        def get(key):
            return store.checkpoint_get_db(db, run, key)
        historical = _original_evidence(source, source.engine.agent, db, get, {},
                                        _logical_attempt(OPERATION, source), tree_hash(source.work), generation)
    if historical:
        store.supersede_questions(run, question)


def owner(router, db, get, rows, stage, context, schema, work, run, operation, access, data, verify_parent):
    registration = _CURRENT.get()
    if registration is None:
        return None
    source, key, state, selection = registration
    if (source.engine.agent is not router or (stage, work, run, operation, access, schema) !=
            ("review", source.work, source.run, _child(key, state), source.access, PlanReviewPart)
            or state.get("stopped") or get(key) != state or context != _request(source, state)
            or router.config.resolve_ordinary("review")["fingerprint"] != selection
            or any(digest(get(name)) != identity for name, identity in state["observations"].items())):
        raise StateConflict("Plan review completion lost its exact read-only request or prior evidence")
    _, parent_attempt = verify_parent(router, get, rows, source.stage, source.request, source.schema,
                                      work, run, source.operation, source.access, data)
    _original_evidence(source, router, db, get, rows, parent_attempt, tree_hash(work), state["generation"])
    rows.update({key: state, **{name: get(name) for name in state["observations"]}})
    return key, _logical_attempt(operation, source), source.request["controller_review_basis"]["source_identity"]


def _rejection_evidence(source, child, context):
    from .ordinary_coverage_recovery import _rejected_transport

    store, rid = source.engine.store, source.run
    rows = {}
    with store.connect() as db:
        db.execute("BEGIN")
        _rejected_transport(replace(source, operation=child, request=context, schema=PlanReviewPart),
                            source.engine.agent, db, lambda key: store.checkpoint_get_db(db, rid, key),
                            rows, _logical_attempt(child, source), tree_hash(source.work))
    return {key: digest(value) for key, value in rows.items()}


def _publish(source, key, state):
    from .issues import IssueLedger
    from .plan_review_recovery import PlanReviewRecovery

    engine, rid, request = source.engine, source.run, source.request
    result = engine._validate_stage_response(source.schema.model_validate(engine.artifacts.json(state["result"])),
                                             "review", request, rid)
    record = {"identity": key.removeprefix(PREFIX), "plan_review_completion": key,
              "generation": state["generation"], "result": result.model_dump(), "artifact": state["result"],
              "candidate_seal": source.access.input_seal, "workspace_access": digest(source.access.model_dump())}
    current = engine.store.get(rid, INVOCATION)
    if current == record:
        return result
    updates = {INVOCATION: record}
    if current is not None:
        if (not current.get("plan_review_completion") or current.get("candidate_seal") == record["candidate_seal"]
                or current.get("generation", state["generation"]) >= state["generation"]):
            raise StateConflict("Plan review completion cannot overwrite an existing verdict")
        updates[INVOCATION + "/history/" + digest(current)] = current
    engine.authority.record(rid, result, request, OPERATION)

    def publish(db, _):
        def get(name):
            return engine.store.checkpoint_get_db(db, rid, name)

        def authority_get(name):
            if name == "authority/submitted-answers":
                return engine.store._submitted_answers(db, rid)
            return get(name)

        if (get(key) != state or get(INVOCATION) != current
                or source_identity(authority_get) != request["controller_review_basis"]["source_identity"]
                or any(digest(get(name)) != identity for name, identity in state["observations"].items())):
            raise StateConflict("Plan review evidence changed before publication")
        return updates

    IssueLedger(engine.store, engine.artifacts).record(
        rid, PlanReviewRecovery(engine).issue_scope(rid, OPERATION), result, request, replaying=True,
        publication=publish)
    return result


async def resume(engine, rid, operation, request, schema, work, access, rejection_key, legacy):
    from .ordinary_coverage_recovery import _Source

    source = _Source(engine, rid, operation, request, schema, work, access, rejection_key, legacy, "retry", "review")
    store = engine.store
    basis = request["controller_review_basis"]
    generation = store.run(rid)["data"].get("replans", 0)
    key = _key(rejection_key)
    selection = engine.config.resolve_ordinary("review")["fingerprint"]
    state = store.get(rid, key)
    binding = {"basis": basis["hash"], "generation": generation, "legacy": digest(legacy),
               **progress_binding(engine, rid, "review", state)}
    def checkpoint(previous, updated):
        completion.save(store, rid, key, previous, updated, stage="plan", total=len(basis["criteria"]),
                        guards=updated["observations"], authority=basis["source_identity"])

    if state is None:
        state = {**binding, "round": 1, "items": {}, "observations": {}, "no_progress": 0}
        checkpoint(None, state)
    engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
    _retire_handoff_question(source, generation)

    def prepare(state):
        engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
        if (any(state.get(name) != value for name, value in binding.items())
                or basis["source_identity"] != engine.authority.identity(rid)
                or any(digest(store.get(rid, name)) != identity for name, identity in state["observations"].items())):
            raise StateConflict("Plan review completion inputs or retained observations changed")
        if store.get(rid, key) != state or store.get(rid, "control/cancel"):
            raise StateConflict("Plan review progress is no longer current")
        return state

    async def step(state):
        from .completion_dispatch import receipt_boundary
        with receipt_boundary(store, rid, _child(key, state), engine.config.load().active_provider):
            return await review_round(state)

    async def review_round(state):
        if (legacy or state["round"] > 1) and not engine.config.load().automation.enabled:
            raise PlanReviewStopped(key, "规划审查进度已保留，当前配置未启用自动补审。")
        child = _child(key, state)
        context = _request(source, state)
        cfg = engine.config.load()
        claim_key = "infra/" + child + "/" + cfg.active_provider
        part = None
        from .provider_recovery import pending as pending_retry
        if (store.get(rid, claim_key) and not store.get(rid, "invocation/" + child)
                and not pending_retry(store, rid, child)):
            evidence = _rejection_evidence(source, child, context)
        else:
            token = _CURRENT.set((source, key, state, selection))
            try:
                part = await engine._invoke_once("review", context, PlanReviewPart, work, rid, child,
                                                 fresh=True, workspace_access=access, interactive_retry=False)
            except InvalidStructuredResponse:
                evidence = _rejection_evidence(source, child, context)
            else:
                invocation_key = "invocation/" + child
                invocation = store.get(rid, invocation_key) or {}
                receipt = invocation.get("provider_receipt") or {}
                transport = receipt.get("ordinary_transport") or {}
                if (transport.get("logical_attempt") != _logical_attempt(child, source)
                        or invocation.get("result") != part.model_dump() or not receipt.get("attempt")):
                    raise StateConflict("Plan review contribution lost its managed completion receipt")
                evidence = {name: digest(store.get(rid, name)) for name in
                            (claim_key, invocation_key, "provider-result/" + child,
                             "provider-cleanup/" + receipt["attempt"])}
            finally:
                _CURRENT.reset(token)
        pending = context[CONTEXT]["pending_criterion_ids"]
        added = _verified_items(part, basis, pending) if part is not None else {}
        items = {**state["items"], **added}
        result = (_complete(part, basis, items, request)
                  if part is not None and len(added) == len(pending) == len(part.criteria) else None)
        progress = completion.advance_progress(state, items)
        state = {**state, **progress, "items": items, "observations": {**state["observations"], **evidence},
                 "round": state["round"] + 1}
        if result is not None:
            state["result"] = engine.artifacts.put(result, "completed_plan_review")
        elif completion.stalled(state):
            state["stopped"] = "规划审查连续两轮未增加可核验结果，进度已保存。"
        return state

    return await completion.drive(state, prepare=prepare, step=step, checkpoint=checkpoint,
                                  publish=lambda current: _publish(source, key, current),
                                  stopped=lambda current: PlanReviewStopped(key, current["stopped"]))
