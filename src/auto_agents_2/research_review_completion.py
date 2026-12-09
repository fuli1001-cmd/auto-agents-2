"""Complete a rejected research review without reopening its verified items."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from pydantic import ValidationError

from .errors import AA2Error, InvalidStructuredResponse, PolicyViolation
from .faults import StateConflict
from .models import Finding, Record, ReviewResult
from .review_authority import AuthorityAssessment, InvalidAuthorityReview, validate_review
from .util import digest


class ReviewCompletionStopped(AA2Error):
    code = "REVIEW_COMPLETION_STOPPED"


class ResearchReviewPart(Record):
    approved: bool
    summary: str
    findings: list[Finding]
    authority: AuthorityAssessment


_CURRENT = ContextVar("research_review_completion", default=None)
_NO_PROGRESS = 2


def _policy():
    # A corrected implementation may resume the exact saved state. Restarting
    # the same implementation must not reset a zero-progress stop.
    return digest([digest(Path(__file__).with_name(name).read_bytes()) for name in (
        "research_review_completion.py", "review_authority.py", "review_reading.py", "providers.py",
        "ordinary_provider_ticket.py", "ordinary_coverage_recovery.py", "proposal_recovery.py",
        "context_plan.py", "prompts.py", "engine.py",
    )])


def _items(result, basis, requested, *, artifacts=None):
    assessment = result.authority
    if (assessment.basis_hash, assessment.candidate_hash) != (basis["hash"], basis["candidate_hash"]):
        return {}
    mappings = {row.finding_index: row for row in assessment.findings}
    if len(mappings) != len(assessment.findings) or set(mappings) != set(range(len(result.findings))):
        return {}
    by_id = {}
    for row in assessment.coverage:
        by_id.setdefault(row.criterion_id, []).append(row)
    verified = {}
    for criterion in basis["criteria"]:
        cid = criterion["id"]
        rows = by_id.get(cid, [])
        if cid not in requested or len(rows) != 1:
            continue
        coverage = rows[0].model_dump()
        findings, proofs = [], []
        for index, proof in mappings.items():
            if proof.criterion_id == cid:
                proofs.append({**proof.model_dump(), "finding_index": len(findings)})
                findings.append(result.findings[index].model_dump())
        # Verify the local finding, vocabulary and references with the same
        # validator. This temporary assessment is never persisted or accepted.
        local = {**basis, "criteria": [criterion], "correction": None, "unsupported": []}
        local.pop("hash")
        local.pop("citation_changed", None)  # This is a whole-report verdict check.
        local["hash"] = digest(local)
        try:
            checked = validate_review({
                "approved": coverage["status"] not in {"violated", "unverified"},
                "summary": result.summary, "findings": findings,
                "authority": {"basis_hash": local["hash"], "candidate_hash": basis["candidate_hash"],
                              "coverage": [coverage], "findings": proofs, "choices_complete": True,
                              "requirements_preserved": True, "explanation": assessment.explanation},
            }, local)
            if artifacts is not None and local.get("citation_documents"):
                from .research_dates import validate_citations
                def fail(code):
                    raise InvalidAuthorityReview(code, result.model_dump())
                validate_citations(checked, local, artifacts, fail)
        except InvalidAuthorityReview:
            continue
        verified[cid] = {"coverage": coverage, "findings": findings, "proofs": proofs}
    return verified


def _complete(result, basis, items):
    body = result.model_dump()
    coverage, findings, proofs = [], [], []
    for criterion in basis["criteria"]:
        item = items[criterion["id"]]
        coverage.append(item["coverage"])
        proofs.extend({**proof, "finding_index": len(findings) + proof["finding_index"]}
                      for proof in item["proofs"])
        findings.extend(item["findings"])
    body["findings"] = findings
    body["authority"].update(coverage=coverage, findings=proofs)
    validate_review(body, basis)
    return body


def _request(source, state, pending):
    return {**source.request, "research_review_completion": {
        "pending_criterion_ids": pending,
        "retained_coverage": [item["coverage"] for item in state["items"].values()],
        "retained_findings": [finding for item in state["items"].values() for finding in item["findings"]],
        "instruction": (
            "Return coverage and mapped findings only for the listed pending IDs. Preserve the exact original "
            "basis and candidate hashes. Use the retained coverage and findings to state the overall verdict, "
            "including global obligations or amendments. A retained blocking finding prevents approval. "
            "Use an empty coverage and findings list when only the overall verdict needs correction."
        ),
    }}


@contextmanager
def _dispatch(source, key, state, pending):
    token = _CURRENT.set((source, key, deepcopy(state), pending))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def _check_rejected_part(source, child, context):
    from .ordinary_coverage_recovery import _rejected_transport
    from .workspace import tree_hash

    store = source.engine.store
    attempt = digest([child, source.access.input_seal, source.state["active"]["failure"]["id"]])
    with store.connect() as db:
        db.execute("BEGIN")
        def get(name):
            return store.checkpoint_get_db(db, source.run, name)
        _rejected_transport(replace(source, operation=child, request=context, schema=ResearchReviewPart),
                            source.engine.agent, db, get, {}, attempt, tree_hash(source.work))


def owner(router, db, get, rows, stage, context, schema, work, run, operation, access, data, verify_parent):
    registered = _CURRENT.get()
    if registered is None:
        return None
    from .ordinary_coverage_recovery import _failure, _rejected_transport

    source, key, state, pending = registered
    child = source.operation + "/coverage-completion/" + str(state["round"])
    if (source.engine.agent is not router or (stage, work, run, operation, access, schema) !=
            ("review", source.work, source.run, child, source.access, ResearchReviewPart)
            or get(key) != state or state.get("stopped") or context != _request(source, state, pending)):
        raise StateConflict("Research completion lost its exact read-only request")
    failure, work_hash = _failure(source, get, count=source.state["active"]["attempt"])
    _, attempt = verify_parent(router, get, rows, source.stage, source.request, source.schema,
                               work, run, source.operation, source.access, data)
    _rejected_transport(source, router, db, get, rows, attempt, work_hash)
    rows.update({key: state, source.key: source.state})
    return key, digest([child, access.input_seal, failure["id"]]), source.request["controller_review_basis"]["source_identity"]


async def resume(engine, run, operation, request, schema, work, access, rejection_key, rejection):
    from .ordinary_coverage_recovery import _Source

    store = engine.store
    basis = request["controller_review_basis"]
    all_ids = [row["id"] for row in basis["criteria"]]
    key = "research-review-completion/" + rejection_key.rsplit("/", 1)[-1]
    source = _Source(engine, run, operation, request, schema, work, access, rejection_key,
                     rejection, "retry", stage="review")
    policy = _policy()
    state = store.get(run, key)
    if state is None:
        items = {}
        if initial := rejection.get("initial_review_response"):
            try:
                part = ResearchReviewPart.model_validate(engine.artifacts.json(initial))
            except ValidationError:
                pass
            else:
                items = _items(part, basis, all_ids, artifacts=engine.artifacts)
        state = {"version": 1, "basis": basis["hash"], "round": 1, "items": items, "no_progress": 0,
                 "rejection": digest(rejection)}
        store.checkpoint(run, key, state)
        cycle = digest([rejection["active"]["failure"]["origin_id"],
                        rejection["active"]["failure"]["id"], rejection["active"]["attempt"]])
        store.supersede_questions(run, "recovery-cycle/" + digest([cycle, "proposal-response"]))
    if (state["basis"] != basis["hash"] or state["rejection"] != digest(rejection)
            or set(state["items"]) - set(all_ids)):
        raise ReviewCompletionStopped("研究复审的报告或准则发生变化。进度已保存。")
    while True:
        engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
        if saved := state.get("result"):
            from .issues import IssueLedger
            from .plan_review_recovery import PlanReviewRecovery

            result = engine._validate_stage_response(schema.model_validate(engine.artifacts.json(saved)),
                                                     "review", request, run)
            engine.authority.record(run, result, request, operation)
            IssueLedger(store, engine.artifacts).record(run, PlanReviewRecovery(engine).issue_scope(run, operation),
                                                        result, request)
            store.checkpoint(run, "research-review-completed/" + operation, {
                "result": result.model_dump(), "candidate_seal": access.input_seal,
                "workspace_access": digest(access.model_dump()),
            })
            return result
        if stopped := state.get("stopped"):
            if stopped == policy:
                raise ReviewCompletionStopped(state["message"])
            state = {**state, "stopped": None, "no_progress": 0}
            store.checkpoint(run, key, state)
        pending = [cid for cid in all_ids if cid not in state["items"]]
        child = operation + "/coverage-completion/" + str(state["round"])
        context = _request(source, state, pending)
        part = None
        try:
            provider = engine.config.load().active_provider
            if store.get(run, "infra/" + child + "/" + provider) and not store.get(run, "invocation/" + child):
                _check_rejected_part(source, child, context)
            else:
                try:
                    with _dispatch(source, key, state, pending):
                        part = await engine._invoke_once("review", context, ResearchReviewPart, work, run, child,
                            fresh=True, workspace_access=access, interactive_retry=False)
                except InvalidStructuredResponse:
                    _check_rejected_part(source, child, context)
        except (PolicyViolation, StateConflict) as exc:
            raise ReviewCompletionStopped("研究复审无法核对派发或留存记录。进度已保存，修复后可重跑。") from exc
        items = {**state["items"], **(_items(part, basis, pending, artifacts=engine.artifacts) if part is not None else {})}
        if part is not None and len(items) == len(all_ids):
            try:
                complete = _complete(part, basis, items)
            except InvalidAuthorityReview:
                pass
            else:
                state = {**state, "items": items, "result": engine.artifacts.put(complete, "recovered_proposal")}
                store.checkpoint(run, key, state)
                continue
        no_progress = 0 if len(items) > len(state["items"]) else state["no_progress"] + 1
        state = {**state, "round": state["round"] + 1, "items": items, "no_progress": no_progress}
        if no_progress >= _NO_PROGRESS:
            remaining = [cid for cid in all_ids if cid not in items]
            detail = f"仍有 {len(remaining)} 项缺少可核验结论" if remaining else "整份结论仍未通过核对"
            state.update(stopped=policy, message=f"研究复审连续两轮没有进展，{detail}。进度已保存。")
        store.checkpoint(run, key, state)
