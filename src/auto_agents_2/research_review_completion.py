"""Complete a rejected research review without reopening its verified items."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace

from pydantic import ValidationError

from . import research_gate
from . import review_completion as completion
from .errors import InvalidStructuredResponse, PolicyViolation
from .faults import StateConflict
from .models import Finding, Record
from .review_authority import AuthorityAssessment, InvalidAuthorityReview, validate_review
from .review_completion import ReviewCompletionStopped
from .util import digest


class ResearchReviewPart(Record):
    approved: bool
    summary: str
    findings: list[Finding]
    authority: AuthorityAssessment


_CURRENT = ContextVar("research_review_completion", default=None)
_STATE_VERSION = 2
_NEEDS_OBSERVATION = "acceptance_clause_needs_observed_result"
_VERDICT_ERRORS = {
    "approval_requires_complete_assessment": "通过结论缺少完整的核对依据",
    "verdict_requires_grounded_findings": "总体结论与逐项核对的结果不一致",
    "correction_requires_complete_old_new_mapping": "原问题与修订内容未逐项对应",
    "invalid_amendment_source_or_preservation": "修订依据或保留的要求无法核对",
}
_AMENDMENT_ERRORS = {"correction_requires_complete_old_new_mapping", "invalid_amendment_source_or_preservation"}


def retains_initial_response(code):
    return code in _AMENDMENT_ERRORS or code in {
        "incomplete_or_duplicate_coverage", "cite_specific_due_acceptance_clause", "invalid_research_date_citation",
        "invalid_research_version_impact", "research_version_dispute_requires_impact", _NEEDS_OBSERVATION,
    }


def _validate_item(basis, cid, item, artifacts):
    # The coverage list is local. Finding authority, including the existence
    # of more specific clauses, still comes from the entire original basis.
    raw = {"approved": item["coverage"]["status"] not in {"violated", "unverified"},
           "summary": "", "findings": item["findings"],
           "authority": {"basis_hash": basis["hash"], "candidate_hash": basis["candidate_hash"],
                         "coverage": [item["coverage"]], "findings": item["proofs"], "choices_complete": True,
                         "requirements_preserved": True, "explanation": "Criterion validation"}}
    if basis.get("intake_contract", {}).get("concerns"):
        raw["authority"]["resolutions"] = []  # Reconciled once on the combined verdict.
    checked = validate_review(raw, basis, criterion_id=cid)
    if artifacts is not None and basis.get("citation_documents"):
        from .research_dates import validate_citations
        def fail(code):
            raise InvalidAuthorityReview(code, raw)
        validate_citations(checked, basis, artifacts, fail)


def _items(result, basis, requested, *, artifacts=None, errors=None):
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
        if cid not in requested:
            continue
        if len(rows) != 1:
            if errors is not None and criterion.get("source_line"):
                from .intake_plan import source_feedback
                code = "incomplete_source_inventory"
                errors[cid] = {"code": code, "findings": [],
                               **source_feedback(basis, criterion["source_line"], {}, code)}
            continue
        coverage = rows[0].model_dump()
        findings, proofs = [], []
        for index, proof in mappings.items():
            if proof.criterion_id == cid:
                proofs.append({**proof.model_dump(), "finding_index": len(findings)})
                findings.append(result.findings[index].model_dump())
        item = {"coverage": coverage, "findings": findings, "proofs": proofs}
        try:
            _validate_item(basis, cid, item, artifacts)
        except InvalidAuthorityReview as exc:
            if errors is not None:
                errors[cid] = {"code": exc.details["code"], "findings": findings}
                if criterion.get("source_line"):
                    from .intake_plan import source_feedback
                    errors[cid].update(source_feedback(basis, criterion["source_line"], item, exc.details["code"]))
                if exc.details["code"] == "missing_exact_normative_source":
                    errors[cid]["criterion_statement"] = criterion["statement"]
                    errors[cid]["unmatched_quotes"] = [proof["source_quote"] for proof in proofs
                        if not proof["source_quote"].strip() or proof["source_quote"] not in criterion["statement"]]
            continue
        verified[cid] = item
    return verified


def _reopen_items(basis, items, errors, corrections):
    corrections = dict(corrections)
    for cid, error in errors.items():
        items.pop(cid, None)
        targets = []
        if error["code"] == "cite_specific_due_acceptance_clause":
            due_clauses = [row for row in basis["criteria"] if "clause" in row and not row["later"]]
            if policy := basis.get("research_decisions"):
                original = next(row for row in basis["criteria"] if row["id"] == cid)
                related = original.get("clause_ids", policy["blocking_clauses"])
                due_clauses = [row for row in due_clauses if row["id"] in related
                               and row["id"] in policy["blocking_clauses"]]
            elif cid.startswith("requirement:"):
                requirement = cid.removeprefix("requirement:")
                due_clauses = [row for row in due_clauses if row["clause"]["requirement_id"] == requirement]
            elif cid.startswith("answer:"):
                due_clauses = [row for row in due_clauses if row["clause"]["source_ref"] == cid]
            targets = [row["id"] for row in due_clauses]
        latest = {**error, "specific_criteria": targets}
        if prior := corrections.get(cid):
            # The previous failed comparison is evidence, not the instructions
            # for the next response. Keep the history flat and avoid duplicates.
            old = {k: v for k, v in prior.items() if k != "history"}
            history = list(prior.get("history", []))
            if old != latest and old not in history:
                history.append(old)
            if history:
                latest["history"] = history
        corrections[cid] = latest
        # Only a newly identified dependency can reopen a different row. Updating
        # the error on this row must not erase a subsequently verified answer.
        reopened = {target for entry in latest.get("history", []) for target in entry.get("specific_criteria", [])}
        if prior:
            reopened.update(prior.get("specific_criteria", []))
        for target in targets:
            if target in reopened:
                continue
            if old := items.pop(target, None):
                corrections.setdefault(target, {"code": "recheck_mapped_finding", "findings": old["findings"]})
    return corrections


def _upgrade_items(state, basis, artifacts):
    retained, errors = dict(state["items"]), {}
    for cid, item in state["items"].items():
        try:
            _validate_item(basis, cid, item, artifacts)
        except InvalidAuthorityReview as exc:
            errors[cid] = {"code": exc.details["code"], "findings": item["findings"]}
    corrections = _reopen_items(basis, retained, errors, state.get("criterion_corrections", {}))
    return {**state, "version": _STATE_VERSION, "items": retained, "criterion_corrections": corrections}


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
    pending_ids = set(pending)
    return {**source.request, "research_review_completion": {
        "pending_criterion_ids": pending,
        "retained_coverage": [item["coverage"] for item in state["items"].values()],
        "retained_findings": [finding for item in state["items"].values() for finding in item["findings"]],
        **({"research_document_evidence": state["document_evidence"]} if "document_evidence" in state else {}),
        "instruction": (
            "Return coverage and mapped findings only for the listed pending IDs. Preserve the exact original "
            "basis and candidate hashes. Use the retained coverage and findings to state the overall verdict, "
            "including global obligations or amendments. A retained blocking finding prevents approval. "
            "Use an empty coverage and findings list when only the overall verdict needs correction."
        ),
        **({"criterion_corrections": {cid: item for cid, item in state.get("criterion_corrections", {}).items()
                                      if cid in pending_ids or pending_ids.intersection(item.get("specific_criteria", []))},
            "validation_feedback": state.get("validation_feedback", {})} if state["version"] >= _STATE_VERSION else {}),
    }}


def _verify_stalled_rounds(source, state, pending, guards):
    """Verify each saved judgment against the last round assigned to its criterion."""
    from .ordinary_coverage_recovery import _failure

    engine, run = source.engine, source.run
    basis = source.request["controller_review_basis"]

    def get(name):
        value = engine.store.get(run, name)
        guards[name] = digest(value)
        return value

    failure, work_hash = _failure(source, get, count=source.state["active"]["attempt"])
    verified = {}
    for n in range(1, state["round"]):
        child = source.operation + "/coverage-completion/" + str(n)
        saved = get("invocation/" + child) or {}
        receipt = saved.get("provider_receipt") or {}
        transport = receipt.get("ordinary_transport") or {}
        if (not receipt.get("identity") or not receipt.get("attempt") or not saved.get("execution_provider")
                or transport.get("logical_attempt") != digest([child, source.access.input_seal, failure["id"]])):
            raise StateConflict("研究补审缺少原轮次对应的调用回执。")
        ref = get("presentation/" + child + "/" + receipt["identity"]) or {}
        if ref.get("identity") != receipt["identity"]:
            raise StateConflict("研究补审的原始请求记录已变化。")
        view = engine.artifacts.json(ref["artifact"])
        task = view["payload"]["research_review_completion"]
        if "artifact" in task:
            task = engine.artifacts.json(task["artifact"])
        if view.get("response_fields_version") != 1 or "research_document_evidence" in task:
            raise StateConflict("本轮已经提供过研究证据选项。")
        context = {**source.request, "research_review_completion": task}
        for name in ("provider-result/" + child, "infra/" + child + "/" + saved["execution_provider"],
                     "provider-cleanup/" + receipt["attempt"]):
            get(name)
        retained = engine._retained_ordinary_completion("review", context, ResearchReviewPart, source.work,
            run, child, source.access, work_hash, saved, require_retired_cleanup=True)
        if not retained or retained[4]:
            raise StateConflict("研究补审缺少已完成的受管回执。")
        requested = task["pending_criterion_ids"]
        errors = {}
        for cid in requested:
            verified.pop(cid, None)
        verified.update(_items(retained[3], basis, requested, artifacts=engine.artifacts, errors=errors))
        if n >= state["round"] - 2 and (requested != pending
                or {cid: err["code"] for cid, err in errors.items()} != state["validation_feedback"]):
            raise StateConflict("研究补审的停点与最近两次审查不一致。")
    if verified != state["items"]:
        raise StateConflict("已保存的研究判断或意见与原始答复不一致。")


def _check_available_evidence(basis, state, request=None):
    # An initial reviewer can always report a genuine gap. Once a satisfaction
    # has failed on an empty selection, another identical request cannot fix it.
    choices = state.get("document_evidence", {})
    if choices and choices != (research_gate.document_witnesses(basis)
                               or research_gate.acquisition_choices(basis, request or {})):
        raise StateConflict("研究补审可选资料与原始审查依据不一致。")
    for row in basis["criteria"]:
        cid = row["id"]
        if (row.get("witnesses") == [] and cid not in state["items"] and cid not in choices
                and state.get("criterion_corrections", {}).get(cid, {}).get("code") == _NEEDS_OBSERVATION):
            clause = row["clause"]
            raise ReviewCompletionStopped(
                f"研究条款 {clause['requirement_id']}（{clause['key']}）没有可选的核验证据。"
                "请核对采集资料、接口关联及验收阶段。已保留审查进度，停止重复补审。")


def _legacy_evidence_request(basis, state):
    return (state["version"] == _STATE_VERSION and "document_evidence" not in state
            and (basis.get(research_gate.KEY) or {}).get("version") == research_gate.LEGACY_VERSION)


def _enable_document_evidence(source, key, state, child):
    """Expose new choices on an unused child without changing the parent or crediting progress."""
    from .research_rereview import _capture_evidence

    basis = source.request["controller_review_basis"]
    replacement = (state["version"] == _STATE_VERSION and "document_evidence" not in state
                   and not state.get("stopped") and research_gate.acquisition_choices(basis, source.request))
    if not replacement and not _legacy_evidence_request(basis, state):
        return state
    pending = [row["id"] for row in basis["criteria"] if row["id"] not in state["items"]]
    witnesses = replacement or research_gate.document_witnesses(basis)
    if not set(pending).intersection(witnesses):
        return state
    engine, run = source.engine, source.run
    guards = {source.key: digest(source.state)}
    updated = {**state, "document_evidence": witnesses}
    if replacement and state["round"] == 1:
        # Reconstruct the retained items from the original response, never
        # credit a missing answer or a stale edit to the progress record.
        ref = source.state.get("initial_review_response")
        if not ref:
            return state
        part = ResearchReviewPart.model_validate(engine.artifacts.json(ref))
        errors = {}
        items = _items(part, basis, [r["id"] for r in basis["criteria"]], artifacts=engine.artifacts, errors=errors)
        corrections = _reopen_items(basis, items, errors, {})
        if items != state["items"] or corrections != state.get("criterion_corrections"):
            raise StateConflict("调研补审已核验的判断与封存的首次答复不一致。")
    if state.get("stopped"):
        if (state["no_progress"] != 2 or state["round"] < 3 or not set(pending) <= witnesses.keys()
                or state.get("validation_feedback") != dict.fromkeys(pending, _NEEDS_OBSERVATION)
                or source.state.get("authority_validation", {}).get("code") != _NEEDS_OBSERVATION):
            return state
        try:
            _verify_stalled_rounds(source, state, pending, guards)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise StateConflict("无法核实原研究补审回执，保留已保存的停点。") from exc
        updated["previous_document_stop"] = {"round": state["round"], "message": updated.pop("message"),
                                             "no_progress": state["no_progress"], "digest": digest(state)}
        del updated["stopped"]
    candidate = engine.store.get(run, "candidate/provider_research") or {}
    if (candidate.get("phase") != "sealed" or candidate.get("integrated")
            or candidate.get("candidate") != source.access.candidate.model_dump()
            or candidate.get("document") != source.request["research"]
            or candidate.get("retrieved") != source.request["retrieved_sources"]):
        raise StateConflict("研究补审与封存报告或资料不符。")
    guards["candidate/provider_research"] = digest(candidate)
    _capture_evidence(engine, run, candidate, lambda name: engine.store.get(run, name), guards,
                      **({"replacement": True} if replacement else {}))
    completion.save(engine.store, run, key, state, updated, stage="research", total=len(basis["criteria"]),
                    authority=basis["source_identity"], guards=guards, unused_operation=child)
    return updated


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
    def checkpoint(previous, updated):
        completion.save(store, run, key, previous, updated, stage="research", total=len(all_ids),
                        authority=basis["source_identity"])

    state = store.get(run, key)
    if state is None:
        items, errors = {}, {}
        if initial := rejection.get("initial_review_response"):
            try:
                part = ResearchReviewPart.model_validate(engine.artifacts.json(initial))
            except ValidationError:
                pass
            else:
                items = _items(part, basis, all_ids, artifacts=engine.artifacts, errors=errors)
        corrections = _reopen_items(basis, items, errors, {})
        state = {"version": _STATE_VERSION, "basis": basis["hash"], "round": 1, "items": items, "no_progress": 0,
                 "rejection": digest(rejection), "criterion_corrections": corrections}
        code = rejection.get("authority_validation", {}).get("code")
        if code in _AMENDMENT_ERRORS and len(items) == len(all_ids):
            state["validation_feedback"] = {"overall_verdict": code}
        checkpoint(None, state)
        cycle = digest([rejection["active"]["failure"]["origin_id"],
                        rejection["active"]["failure"]["id"], rejection["active"]["attempt"]])
        store.supersede_questions(run, "recovery-cycle/" + digest([cycle, "proposal-response"]))
    if (state.get("version") not in (1, _STATE_VERSION) or state["basis"] != basis["hash"]
            or state["rejection"] != digest(rejection)
            or set(state["items"]) - set(all_ids)):
        raise ReviewCompletionStopped("研究复审的报告或准则发生变化。进度已保存。")
    def publish(state):
        saved = state["result"]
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

    def prepare(state):
        engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
        if (store.get(run, key) != state or store.get(run, "control/cancel")
                or basis["source_identity"] != engine.authority.identity(run)):
            raise StateConflict("Research review inputs or progress changed")
        if state.get("result") or (state.get("stopped") and not _legacy_evidence_request(basis, state)):
            return state
        if not engine.config.load().automation.enabled:
            raise ReviewCompletionStopped("研究补审已保存，自动补审已关闭。")
        child = operation + "/coverage-completion/" + str(state["round"])
        provider = engine.config.load().active_provider
        existing = store.get(run, "infra/" + child + "/" + provider) or store.get(run, "invocation/" + child)
        if state["version"] == 1 and not existing:
            # Leave an already dispatched request in its original format. A
            # later unused operation can revalidate the remaining old rows.
            upgraded = _upgrade_items(state, basis, engine.artifacts)
            checkpoint(state, upgraded)
            state = upgraded
        if not existing:
            state = _enable_document_evidence(source, key, state, child)
            if not state.get("stopped"):
                _check_available_evidence(basis, state, request)
        return state

    async def step(state):
        from .completion_dispatch import receipt_boundary
        child = operation + "/coverage-completion/" + str(state["round"])
        with receipt_boundary(store, run, child, engine.config.load().active_provider):
            return await review_round(state, child)

    async def review_round(state, child):
        provider = engine.config.load().active_provider
        pending = [cid for cid in all_ids if cid not in state["items"]]
        context = _request(source, state, pending)
        part = None
        try:
            from .provider_recovery import pending as pending_retry
            if (store.get(run, "infra/" + child + "/" + provider) and not store.get(run, "invocation/" + child)
                    and not pending_retry(store, run, child)):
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
        errors = {}
        items = {**state["items"], **(_items(part, basis, pending, artifacts=engine.artifacts,
                                             errors=errors) if part is not None else {})}
        previous_corrections = state.get("criterion_corrections", {})
        corrections = _reopen_items(basis, items, errors, previous_corrections)
        feedback = {cid: error["code"] for cid, error in errors.items()}
        if part is not None and len(items) == len(all_ids):
            try:
                complete = _complete(part, basis, items)
            except InvalidAuthorityReview as exc:
                feedback["overall_verdict"] = exc.details["code"]
            else:
                return {**state, "items": items, "result": engine.artifacts.put(complete, "recovered_proposal")}
        progress = completion.advance_progress(state, items, closed=set(previous_corrections).intersection(items))
        state = {**state, **progress, "round": state["round"] + 1, "items": items,
                 "criterion_corrections": corrections, "validation_feedback": feedback}
        if state["version"] == 1:
            # The legacy child is now settled. The next operation can use
            # the updated criterion scope and show the validation feedback.
            state = _upgrade_items(state, basis, engine.artifacts)
        if completion.stalled(state):
            remaining = [cid for cid in all_ids if cid not in state["items"]]
            detail = (f"仍有 {len(remaining)} 项缺少可核验结论" if remaining else
                      _VERDICT_ERRORS.get(feedback.get("overall_verdict"), "整份结论仍未通过核对"))
            state.update(stopped=True, message=f"研究复审连续两轮没有进展，{detail}。进度已保存。")
        return state

    return await completion.drive(state, prepare=prepare, step=step, publish=publish, checkpoint=checkpoint,
                                  stopped=lambda current: ReviewCompletionStopped(current["message"]))
