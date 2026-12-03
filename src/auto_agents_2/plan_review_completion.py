"""Complete an ordinary sealed plan review one verified criterion at a time."""
from contextvars import ContextVar
from dataclasses import replace

from pydantic import Field, create_model

from .contract_reentry import RevisionDisposition
from .errors import InvalidStructuredResponse, RecoveryPathExhausted
from .faults import StateConflict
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
_NO_PROGRESS = 2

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
        local = {**basis, "criteria": [criterion], "unsupported": [], "correction": None, "revision": None}
        local["hash"] = digest({key: value for key, value in local.items() if key != "hash"})
        verdict = {"approved": row["status"] not in {"violated", "unverified"}, "summary": "",
                   "choices_complete": True, "requirements_preserved": True, "obligations": [],
                   "amendments": [], "explanation": "Criterion validation"}
        try:
            validate_review(_canonical(verdict, local, [row]), local)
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


def _original_evidence(source, router, db, get, rows, parent_attempt, work_hash):
    from .delivery_review_correction import retry_request
    from .ordinary_coverage_recovery import _failure, _permit, _rejected_transport

    state = source.state
    if not state:
        for key in (source.key, "provider-result/" + OPERATION,
                    "infra/" + OPERATION + "/" + router.config.load().active_provider):
            if get(key) is not None:
                raise StateConflict("Plan review still has a retained original dispatch")
            rows[key] = None
        return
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
    _original_evidence(source, router, db, get, rows, parent_attempt, tree_hash(work))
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
    binding = {"basis": basis["hash"], "generation": generation, "selection": selection, "legacy": digest(legacy)}
    state = store.get(rid, key)
    if state is None:
        state = {**binding, "round": 1, "items": {}, "observations": {}, "no_progress": 0}
        store.checkpoint(rid, key, state)
    while True:
        engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
        if (any(state.get(name) != value for name, value in binding.items())
                or basis["source_identity"] != engine.authority.identity(rid)
                or any(digest(store.get(rid, name)) != identity for name, identity in state["observations"].items())):
            raise StateConflict("Plan review completion inputs or retained observations changed")
        if state.get("result"):
            return _publish(source, key, state)
        if state.get("stopped"):
            raise PlanReviewStopped(key, state["stopped"])
        if (legacy or state["round"] > 1) and not engine.config.load().automation.enabled:
            raise PlanReviewStopped(key, "规划审查进度已保留，当前配置未启用自动补审。")
        child = _child(key, state)
        context = _request(source, state)
        cfg = engine.config.load()
        claim_key = "infra/" + child + "/" + cfg.active_provider
        part = None
        if store.get(rid, claim_key) and not store.get(rid, "invocation/" + child):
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
        no_progress = 0 if added else state["no_progress"] + 1
        state = {**state, "items": items, "observations": {**state["observations"], **evidence},
                 "round": state["round"] + 1, "no_progress": no_progress}
        if result is not None:
            state["result"] = engine.artifacts.put(result, "completed_plan_review")
        elif no_progress >= _NO_PROGRESS:
            state["stopped"] = "规划审查连续两轮未增加可核验结果，进度已保存。"
        store.checkpoint(rid, key, state)
