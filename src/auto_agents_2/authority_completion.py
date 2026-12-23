"""Targeted contributions to an independently issued ordinary authority review."""
from functools import lru_cache
from pathlib import Path

from pydantic import ValidationError, create_model

from . import completion_dispatch, intake_plan, intake_relink, review_completion
from .config import fixed_arguments
from .evidence import invocation_identity
from .faults import StateConflict
from .model_selection import choices, fixed_config, legacy_configs, restore
from .models import Record, ReviewResult, strict_schema
from .provider_failure import verified_routing_errors
from .research_review_completion import _items, _reopen_items
from .review_authority import InvalidAuthorityReview, coverage_schema
from .util import digest
from .workspace import tree_hash

# The original gate must have obtained a managed read-only ticket for the complete request.
_SCOPES = {("coverage_review", "coverage_review"): "coverage_review", ("review", "design_review"): "design",
           ("review", "plan_review"): "plan_patch", ("review", "protection_review"): "test_changes",
           ("review", "implementation_review"): "implementation", ("verify", "final_review"): "verify",
           ("review", "preview_review"): "preview_contract"}
_STALLED = "独立补审连续两轮没有进展，已保留逐项结果。"


def supports(ticket, context):
    scope = _SCOPES.get((ticket.stage, ticket.purpose))
    return (scope is not None and ticket.role == "read_only" and
            (context.get("controller_review_basis") or {}).get("scope") == scope
            and "authority_completion" not in context and "validation_feedback" not in context)


class Contribution(Record):
    pass


class SectionResult(ReviewResult):
    open_concern: str


@lru_cache(maxsize=32)
def part_schema(schema, needs_dispositions):
    fields = {"dispositions": (list[review_completion.Disposition], ...)} if needs_dispositions else {}
    return create_model(schema.__name__ + "Contribution", __base__=Contribution, response=(schema, ...), **fields)


def marker(engine, run, stage, operation, context, access, state, rejection_key):
    if (access is None or access.mode != "read_only" or not access.candidate
            or state.get("authority_rejections") != 1 or state.get("permit")
            or (context.get("controller_review_basis") or {}).get("scope") != _SCOPES.get((stage, access.purpose))
            or state.get("authority_validation", {}).get("contract") != "review_authority"):
        return None
    key = "authority-review-completion/" + rejection_key.rsplit("/", 1)[-1]
    if not engine.config.load().automation.enabled and engine.store.get(run, key) is None:
        return None
    from .design_rejection import _claims
    with engine.store.connect() as db:
        claims = _claims(engine.store, db, run, operation)
    if not claims:
        return None
    if len(claims) != 1:
        raise StateConflict("原审查存在多个调用记录，无法确定补审来源。")
    claim = next(iter(claims.values()))
    if not isinstance(claim, dict) or not claim.get("attempt"):
        return None
    cycle = state["active"]
    failure = cycle["failure"]
    snapshot = digest([digest([failure["origin_id"], failure["id"], cycle["attempt"]]), "proposal-response"])
    if engine.store.get(run, "recovery/request-snapshots/" + snapshot):
        return None
    slot = "review-completion/rejections/" + claim["attempt"]
    return slot if engine.store.get(run, slot) else None


def _body(response):
    return getattr(response, "review", response)


def _joined(response, basis, items):
    review = _body(response).model_dump()
    if isinstance(response, SectionResult):
        # Already reflected in the verdict, summary and durable dispositions.
        review.pop("open_concern")
    findings, proofs, coverage = [], [], []
    for criterion in basis["criteria"]:
        item = items[criterion["id"]]
        coverage.append(item["coverage"])
        proofs.extend({**proof, "finding_index": len(findings) + proof["finding_index"]} for proof in item["proofs"])
        findings.extend(item["findings"])
    review["findings"] = findings
    review["authority"].update(coverage=coverage, findings=proofs)
    return {**response.model_dump(), "review": review} if hasattr(response, "review") else review


def _dispositions(outstanding, replies, items, basis):
    blocked = {cid for cid, item in items.items()
               if any(f["severity"] in {"major", "blocking"} for f in item["findings"])}
    resolved, errors = {}, {}
    for key in outstanding:
        matches = [d for d in replies if d.finding_hash == key]
        if len(matches) != 1:
            errors[key] = "missing_or_duplicate_disposition"
            continue
        reply = matches[0]
        if not reply.reason.strip():
            errors[key] = "missing_disposition_reason"
        elif reply.criterion_id and reply.criterion_id not in blocked:
            errors[key] = "not_a_blocking_criterion"
        elif not set(reply.evidence_refs) <= set(basis["observations"]):
            errors[key] = "invalid_disposition_evidence"
        else:
            resolved[key] = reply.model_dump()
    return resolved, errors


def _revision_feedback(assessment, basis):
    """Identify bad rows even when unresolved objections still prevent a joint verdict."""
    from .contract_reentry import validate_revision

    def fail(code):
        raise InvalidAuthorityReview(code, {})

    rows = assessment.revision_dispositions
    feedback = {"previous_dispositions": [row.model_dump() for row in rows]}
    errors = []
    for index, row in enumerate(rows):
        try:
            # Only check individual mappings here. The final validator also enforces
            # uniqueness across rows and completeness on approval.
            single = assessment.model_copy(update={"revision_dispositions": [row]})
            validate_revision(single, basis, False, fail)
        except InvalidAuthorityReview as exc:
            errors.append({"index": index, "code": exc.details["code"]})
    if errors:
        feedback["invalid_mappings"] = errors
        feedback["correction"] = (
            "Replace the invalid mappings at the indicated zero-based indexes. For replace/split/merge, "
            "each old field needs a successor of its own kind. The acceptance and acceptance_clause "
            "fields are distinct. Cite exact text only from revision.sources. "
            "On rejection leave unsupported mappings unresolved. Never discard a blocker to obtain approval.")
    return feedback


def _revalidate_original(engine, rid, request, schema, evidence):
    """Revalidate a complete, previously rejected proposal before scheduling any child."""
    raw = evidence["response"]
    if not isinstance(raw, dict) or evidence.get("invalid_selections"):
        return None
    try:
        result = schema.model_validate(raw)
        if result.model_dump(mode="json") != raw:
            return None
        engine.authority.validate(rid, result, request)
        if request["controller_review_basis"]["scope"] == "preview_contract" and result.review.approved:
            from .preview_evidence import PreviewEvidence
            if not PreviewEvidence.comparison_valid(result, request["preview_contracts"]):
                return None
    except (InvalidAuthorityReview, ValidationError):
        return None
    return result


def review_scope(config, stage, selection, identity, source, *, legacy=False):
    """Bind the old receipt to all settings independent of the next model choice."""
    frozen = fixed_config(config)
    frozen.active_provider = selection["provider"]
    frozen.config_revision = 0
    if legacy:
        frozen.efforts = {k: v for k, v in config.efforts.items() if k != stage}
    binary = selection["binary"]
    return digest(["review-scope-v1" if legacy else "review-scope-v2", stage, identity, source,
                   frozen.model_dump(mode="json"), binary, str(Path(binary).resolve(strict=True)),
                   selection["prompt_profile"], fixed_arguments(selection["args"])])


def _original_identity(engine, db, cfg, evidence, request, schema, work):
    """Verify the old receipt under its own provider, without altering the active selection."""
    ticket = evidence["ticket"]
    stage, provider = ticket["stage"], ticket["provider"]
    if provider not in cfg.providers or cfg.providers[provider].kind != ticket["kind"]:
        raise StateConflict("原审查的服务实例已移除或类型已变更。")
    failure = engine.artifacts.json(evidence["failure"])
    recorded = failure["input_identity"]
    selection = engine.config.resolve_ordinary(stage, provider, config=cfg)
    source = tree_hash(work)
    execution = digest(["ordinary-shared-transport-v1", provider, ticket["selection"]])
    if (cfg.active_provider == provider and selection["fingerprint"] == ticket["selection"]
            and invocation_identity(stage, request, schema, work, cfg, source, execution) == recorded):
        return recorded
    if "review_scope" in evidence:
        if not any(evidence["review_scope"] == review_scope(cfg, stage, selection, recorded, source, legacy=old)
                   for old in (False, True)):
            raise StateConflict("原审查的执行配置或权限范围已变化。")
        return recorded

    # Old tickets carry no selection-independent binding. Require an exact match to
    # BOTH hashes using the original stage level and independently retained inputs.
    attempt = failure["attempt"]
    started = db.execute("SELECT seq,json_extract(data,'$.level') FROM events WHERE run_id=? "
                         "AND kind='agent.started' AND json_extract(data,'$.attempt')=?",
                         (ticket["run"], attempt)).fetchall()
    original = cfg.model_copy(deep=True)
    original.active_provider = provider
    revisions = {cfg.config_revision}
    if len(started) == 1:
        seq, level = started[0]
        if level in original.providers[provider].profile_map:
            original.efforts[stage] = level
        switches = db.execute("SELECT count(*) FROM events WHERE kind='provider.changed' AND seq>? "
                              "AND json_extract(data,'$.reason')='explicit'", (seq,)).fetchone()[0]
        if 0 < switches <= cfg.config_revision:
            revisions.add(cfg.config_revision - switches)
    for prior in legacy_configs(db, ticket["run"], original, stage, attempt):
        if engine.config.resolve_ordinary(stage, provider, config=prior)["fingerprint"] != ticket["selection"]:
            continue
        for revision in revisions:
            prior.config_revision = revision
            if invocation_identity(stage, request, schema, work, prior, source, execution) == recorded:
                return recorded
    raise StateConflict("无法核对原审查所用的服务、模型及调用配置。")


def original(engine, rid, operation, request, schema, work, access, slot, rejection_key, rejection):
    store, basis = engine.store, request["controller_review_basis"]
    cfg = engine.config.load()
    from .design_rejection import _claims
    with store.connect() as db:
        db.execute("BEGIN")
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        ref = get(slot)
        evidence = engine.artifacts.json(ref)
        ticket = evidence["ticket"]
        stage = ticket["stage"]
        wire = strict_schema(schema)
        if (get(rejection_key) != rejection or ticket["run"] != rid or ticket["operation"] != operation
                or ticket["state"] != str(store.root) or ticket["workspace"] != str(work)
                or ticket["source_seal"] != digest(access.input_seal) or ticket["access_hash"] != digest(access.model_dump())
                or ticket["schema_hash"] != digest(wire) or ticket["request_hash"] != digest([request, wire])
                or ticket["role"] != "read_only" or ticket["purpose"] != access.purpose
                or stage != rejection["active"]["failure"]["phase"]
                or dict(ticket["review_sources"]) != basis["source_identity"]
                or _SCOPES.get((stage, access.purpose)) != basis["scope"]):
            raise StateConflict("补审所引用的完整审查与原始派发不符。")
        claim_key = "infra/" + operation + "/" + ticket["provider"]
        if set(_claims(store, db, rid, operation)) != {claim_key}:
            raise StateConflict("原审查的调用归属发生变化。")
        identity = _original_identity(engine, db, cfg, evidence, request, schema, work)
        diagnostic = {}
        claim = get(claim_key)
        if (not isinstance(claim, dict) or digest(ticket) != claim.get("owner")
                or not isinstance(claim.get("attempt"), str)
                or get("provider-failure/" + claim["attempt"]) != evidence["failure"]):
            raise StateConflict("原始审查缺少精确的权属或拒绝回执。")
        rows, failure = completion_dispatch.rejected_parent(store, engine.artifacts, db, get, run=rid, stage=stage,
            operation=operation, provider=ticket["provider"], selection=ticket["selection"],
            attempt=ticket["logical_attempt"], identity=identity, role="read_only")
        missing = rejection.get("authority_validation", {}).get("code") == "missing_intake_obligations"
        parent = basis.get("intake_evidence", {}).get("parent_review")
        if missing and parent and stage == "coverage_review":
            parent_key = "authority/reviews/" + parent
            saved = get("authority-review-completion/" + rejection_key.rsplit("/", 1)[-1])
            if saved is None or saved.get("local_relink"):
                previous = get(parent_key)
                linked = intake_relink.recover(schema, basis, evidence, previous)
                if linked is not None:
                    rows[parent_key] = previous
                    diagnostic["local_relink"] = linked
        try:
            completion_dispatch.require_dispatch(db, failure, rows, "read_only", diagnostic)
        except completion_dispatch.UnverifiedDiagnostics as exc:
            if "intake_evidence" not in basis:
                raise
            if diagnostic.get("local_relink") and intake_relink.local_diagnostic(failure):
                diagnostic["unresolved_diagnostic"] = evidence["failure"]
            else:
                count = failure.get("error_count")
                reason = (f"原调用有 {count} 条未核实的错误事件。" if type(count) is int and count > 0
                          and not verified_routing_errors(failure)
                          else "原调用的标准错误输出未能核实。")
                if missing:
                    reason = "阻断意见缺少验收条目关联，未能安全补齐。" + reason
                raise review_completion.ReviewCompletionStopped(
                    "需求覆盖审查已暂停。" + reason + "已保留原答复和候选，无法自动补审。") from exc
        for name, expected in ticket["guards"]:
            if name == claim_key:
                continue
            value = get(name)
            if digest(value) != expected:
                raise StateConflict("原始审查依据已经变化。")
            rows[name] = value
        rows.update({slot: ref, rejection_key: rejection})
    return {**evidence, **diagnostic}, {name: digest(value) for name, value in rows.items()}


def _saved_contribution(session, state, stage, request, schema, work, number, versions):
    """Read a completed child under its own frozen presentation and exact managed receipt."""
    engine, store, rid, key = session.engine, session.store, session.run, session.key
    child = key + "/round/" + str(number)
    invocation = "invocation/" + child
    if invocation not in state["observations"]:
        return None
    saved = store.get(rid, invocation) or {}
    receipt = saved.get("provider_receipt") or {}
    if not receipt.get("identity") or not receipt.get("ordinary_transport"):
        return None
    presentation = "presentation/" + child + "/" + receipt["identity"]
    ref = store.get(rid, presentation)
    if not ref or ref.get("identity") != receipt["identity"]:
        return None
    view = engine.artifacts.json(ref["artifact"])
    if view.get("response_fields_version") not in versions:
        return None
    task = view["payload"].get("authority_completion", {})
    if "artifact" in task:
        task = engine.artifacts.json(task["artifact"])
    context = {**request, "authority_completion": task}
    transport = receipt["ordinary_transport"]
    retained = engine._retained_ordinary_completion(
        stage, context, schema, work, rid, child, session.access, tree_hash(work),
        saved, require_retired_cleanup=True)
    issued = state.get("round_selections", {}).get(child, {}).get("selection", state["selection"])
    if (not retained or retained[4] or transport["selection"] != issued
            or transport["logical_attempt"] != digest([child, session.access.input_seal, key])):
        raise StateConflict("旧意见补审缺少对应的受管回执。")
    return retained[3], task, {presentation: digest(ref)}


def _resume_verified_stop(session, state, updated, presentations):
    next_child = session.key + "/round/" + str(state["round"])
    del updated["stopped"]
    review_completion.save(session.store, session.run, session.key, state, updated, stage=session.stage,
        total=session.total, authority=session.authority, unused_operation=next_child,
        guards={**session.guards, **state["observations"], **presentations})
    return updated


def _retry_source_section(session, state, stage, request, work):
    """Reopen one stalled v5 source batch once, never discard or adopt a disputed answer."""
    from .response_fields import INTAKE_REVIEW_VERSION

    basis = request["controller_review_basis"]
    plan = basis["intake_plan"]
    if (stage != "coverage_review" or plan["version"] != intake_plan.LEGACY_PROTOCOL
            or state.get("stopped") != _STALLED or state.get("result") or "source_retry_round" in state
            or state["no_progress"] != 2 or len(state["sections"]) < 2):
        return state
    pending = intake_plan.next_section(plan, set(basis["response_contract"]["criterion_ids"]) - state["items"].keys())
    ids = set(pending["ids"])
    if (pending["scope"] != "source" or not ids or any(
            entry["received"] or entry["ids"] != pending["ids"] for entry in state["sections"][-2:])):
        return state
    session.prepare(state)
    schema = part_schema(coverage_schema(SectionResult, basis, revision=False), False)
    # The old dictionary kept the first error even after it changed. Rebuild
    # the pending entries in receipt order. Keep the exact old record for audit.
    corrections = {cid: error for cid, error in state["corrections"].items() if cid not in ids}
    presentations = {}
    for entry in state["sections"]:
        if not ids.intersection(entry["ids"]):
            continue
        saved = _saved_contribution(session, state, stage, request, schema, work, entry["round"],
                                    {INTAKE_REVIEW_VERSION})
        if not saved:
            return state
        part, task, guards = saved
        if (task.get("section", {}).get("scope") != "source"
                or task.get("pending_criterion_ids") != entry["ids"]):
            raise StateConflict("原文核对的提交范围与批次回执不一致。")
        presentations.update(guards)
        errors, disputed = {}, {}
        items = _items(part.response, basis, entry["ids"], errors=errors)
        intake_plan.retain_concerns(part.response, items, disputed, plan)
        if (sorted(items) != entry["received"] or any(state["items"].get(k) != v for k, v in items.items())
                or any(state["disputed"].get(k) != v for k, v in disputed.items())):
            raise StateConflict("原文核对的已保存判断或异议缺失。")
        failures = {cid: err for cid, err in errors.items() if cid in ids}
        if entry["round"] >= state["round"] - 2 and (failures.keys() != ids or any(
                err["code"] not in {"unbound_behavior_classification", "unrelated_intake_source"}
                for err in failures.values())):
            return state
        corrections = _reopen_items(basis, {}, failures, corrections)
    updated = {**state, "source_retry_round": state["round"], "corrections": corrections,
               "previous_source_stop": {"reason": state["stopped"], "no_progress": state["no_progress"],
                                        "corrections": {k:v for k,v in state["corrections"].items() if k in ids}}}
    return _resume_verified_stop(session, state, updated, presentations)


def _retry_dispositions(session, state, stage, request, schema, work):
    """Allow one new answer for a frozen pre-v3 disposition with unexpanded observation keys."""
    from .response_fields import observation_slots

    basis = request["controller_review_basis"]
    pending = {k: v for k, v in state.get("disputed", {}).items() if k not in state.get("dispositions", {})}
    if (not pending or not review_completion.stalled(state) or state.get("result")
            or "disposition_retry_round" in state or "disposition_feedback" in state
            or set(state["items"]) != {c["id"] for c in basis["criteria"]}):
        return state
    session.prepare(state)
    saved = _saved_contribution(session, state, stage, request, part_schema(schema, True), work,
                                state["round"] - 1, {1, 2})
    if not saved:
        return state
    part, task, guards = saved
    if (task.get("pending_criterion_ids") != [] or task.get("prior_findings") != pending
            or task.get("retained_items") != state["items"]):
        return state
    body = _body(part.response)
    if (body.authority.coverage or body.findings or body.authority.findings
            or body.authority.basis_hash != basis["hash"] or body.authority.candidate_hash != basis["candidate_hash"]):
        return state
    _, errors = _dispositions(pending, part.dispositions, state["items"], basis)
    # These were free strings. Use them to diagnose the stop, never as verified evidence.
    slots = observation_slots(basis).keys()
    if not any(errors.get(d.finding_hash) == "invalid_disposition_evidence" and set(d.evidence_refs) <= slots
               for d in part.dispositions):
        return state
    updated = {**state, "disposition_retry_round": state["round"], "disposition_feedback": errors}
    if "revision_feedback" in state:
        updated["revision_feedback"] = _revision_feedback(body.authority, basis)
    return _resume_verified_stop(session, state, updated, guards)


async def resume(engine, rid, stage, operation, request, schema, work, access, slot, rejection_key, rejection):
    from .issues import IssueLedger
    from .plan_review_recovery import PlanReviewRecovery
    from .providers import ORDINARY_EXECUTION_PROTOCOL

    store, basis = engine.store, request["controller_review_basis"]
    key = "authority-review-completion/" + rejection_key.rsplit("/", 1)[-1]
    ids = [row["id"] for row in basis["criteria"]]
    selected = engine.config.resolve_ordinary(stage)
    selection = selected["fingerprint"]
    body_schema = schema.model_fields["review"].annotation if "review" in schema.model_fields else schema
    planned = slot is None and basis.get("intake_plan", {}).get("batched")
    if planned:
        evidence, guards = intake_plan.prepare(engine, rid, stage, operation, request, schema, work, access, rejection_key)
    else:
        evidence, guards = original(engine, rid, operation, request, schema, work, access, slot, rejection_key, rejection)
    raw = evidence["response"]
    binding = {"basis": basis["hash"], "parent": digest(guards)}
    if planned:
        binding["plan"] = digest(basis["intake_plan"])

    linked = evidence.get("local_relink")
    if linked is not None:
        engine.authority.validate(rid, linked, request)
        binding.update(local_relink=True, unresolved_diagnostic=evidence.get("unresolved_diagnostic"))
    session = review_completion.Session(engine, rid, key, access, binding, guards, basis["source_identity"],
                                        basis["scope"], len(ids))
    state = store.get(rid, key)
    if planned and state is None:
        state = {**binding, "selection": selection, "guards": guards, "round": 1,
                 "items": evidence["retained"], "no_progress": 0, "corrections": {},
                 "observations": {}, "disputed": {}, "dispositions": {}, "mappings": {},
                 "feedback": None, "sections": [], "reused_count": len(evidence["retained"])}
        session.save(None, state)
    elif linked is not None:
        if state is None:
            items = _items(linked, basis, ids)
            if set(items) != set(ids):
                raise StateConflict("本地补全未能逐项验证原审查。")
            state = {**binding, "selection": selection, "guards": guards, "source": slot, "round": 1,
                     "original_selection": {k: evidence["ticket"][k] for k in ("provider", "selection")},
                     "items": items, "no_progress": 0, "observations": {slot: guards[slot]},
                     "result": engine.artifacts.put(linked.model_dump(), stage)}
            session.save(None, state)
        if (not state.get("result") or state.get("round") != 1
                or state.get("source") != slot or state.get("guards") != guards or state.get("stopped")
                or state.get("observations") != {slot: guards[slot]}
                or engine.artifacts.json(state["result"]) != linked.model_dump()):
            raise StateConflict("本地补全记录与封存审查不符。")
    elif state and state.get("local_relink"):
        raise StateConflict("本地补全依据已变化。")
    elif state is None:
        recovered = _revalidate_original(engine, rid, request, schema, evidence)
        items, errors = {}, {}
        disputed = {}
        mapping_items = {}
        if basis["scope"] == "preview_contract" and isinstance(raw, dict) and "mappings" in raw:
            from .preview_review_completion import actions, mappings
            comparison = schema.model_validate(raw)
            contracts = request["preview_contracts"]
            mapping_items = mappings(comparison.mappings, contracts, {digest(pair) for pair in actions(contracts)})
        revision_feedback = None
        if isinstance(raw, dict):
            initial_body = raw.get("review", raw)
            initial_schema = body_schema
            authority = initial_body.get("authority") if isinstance(initial_body, dict) else None
            if basis.get("revision") and isinstance(authority, dict):
                if "revision_dispositions" in authority:
                    revision_feedback = {"previous_dispositions": authority["revision_dispositions"]}
                elif basis["scope"] == "coverage_review":
                    initial_schema = coverage_schema(ReviewResult, basis, revision=False)
                    revision_feedback = {"missing_field": "authority.revision_dispositions"}
            try:
                initial = initial_schema.model_validate(initial_body)
            except ValidationError:
                pass
            else:
                if revision_feedback is not None and "previous_dispositions" in revision_feedback:
                    revision_feedback = _revision_feedback(initial.authority, basis)
                items = _items(initial, basis, ids, errors=errors)
                for cid, invalid in evidence.get("invalid_selections", {}).items():
                    items.pop(cid, None)
                    criterion = next(c for c in basis["criteria"] if c["id"] == cid)
                    errors[cid] = {**errors.get(cid, {}), "code": "invalid_source_selection",
                                   "invalid_selections": invalid, "criterion_statement": criterion["statement"]}
                if (initial.authority.basis_hash, initial.authority.candidate_hash) == (basis["hash"], basis["candidate_hash"]):
                    if ("intake_contract" in basis and not initial.approved
                            and not any(f.severity != "minor" for f in initial.findings)):
                        # A missing mapping or bad row cannot clear a separate negative verdict.
                        problem = {"concern": initial.summary, "reason": initial.authority.explanation}
                        disputed[digest(problem)] = problem
                    for index, finding in enumerate(initial.findings):
                        proofs = [p for p in initial.authority.findings if p.finding_index == index]
                        if finding.severity == "minor" or (len(proofs) == 1 and proofs[0].criterion_id in items):
                            continue
                        problem = {"finding": finding.model_dump(), "proofs": [p.model_dump() for p in proofs]}
                        disputed[digest(problem)] = problem
        corrections = _reopen_items(basis, items, errors, {})
        state = {**binding, "selection": selection, "guards": guards, "source": slot, "round": 1,
                 "original_selection": {k: evidence["ticket"][k] for k in ("provider", "selection")},
                 "items": items, "no_progress": 0, "corrections": corrections,
                 "observations": {}, "disputed": disputed, "dispositions": {}, "mappings": mapping_items, "resolved_conflicts": sorted(mapping_items),
                 "feedback": rejection.get("authority_validation", {}).get("code")}
        if revision_feedback is not None:
            state["revision_feedback"] = revision_feedback
        if evidence.get("legacy_stderr"):
            # A legacy stream is still unclassified. Only a complete local revalidation or a
            # targeted supplement of correctly bound items can use this historical response.
            if recovered is None and (not items or not corrections or len(items) + len(corrections) != len(ids)):
                raise StateConflict(completion_dispatch.UNRESOLVED_STDERR)
            state["legacy_stderr"] = evidence["legacy_stderr"]
        if recovered is not None:
            state["result"] = engine.artifacts.put(recovered.model_dump(), stage)
            state["reused_original"] = True
            state["observations"] = {slot: guards[slot]}
        elif not items and not mapping_items:
            state["full_review"] = True
        session.save(None, state)
    elif evidence.get("legacy_stderr") != state.get("legacy_stderr"):
        raise StateConflict("原始审查的诊断记录与已保存的恢复依据不符。")
    elif (state["selection"] != selection and not state.get("result") and not state.get("stopped")
          and not store.get(rid, f"infra/{key}/round/{state['round']}/{selected['provider']}")):
        from .design_rejection import _claims
        session.prepare(state)
        child = key + "/round/" + str(state["round"])
        def reselect(db, _):
            def get(name):
                return store.checkpoint_get_db(db, rid, name)
            review_completion.require_sources(store, db, rid, basis["source_identity"])
            if (get(key) != state or get("control/cancel") or state.get("result") or state.get("stopped")
                    or _claims(store, db, rid, child) or get("invocation/" + child) is not None
                    or get("provider-result/" + child) is not None
                    or any(digest(get(k)) != v for k, v in {**guards, **state["observations"]}.items())):
                raise StateConflict("补审依据已变化或本轮已有调用记录，无法更换服务或模型。")
            return {}

        updated = {**state, "selection": selection}
        store.checkpoints(rid, {key: updated}, publication=reselect,
                          event=("review.reselected", {"operation": child, "from": state["selection"],
                                                        "to": selection, "provider": selected["provider"]}))
        state = updated
    if planned:
        intake_plan.verify_sections(basis["intake_plan"], key, state, evidence["retained"])
        if state.get("stopped"):
            state = _retry_source_section(session, state, stage, request, work)
    if state.get("stopped"):
        state = _retry_dispositions(session, state, stage, request, schema, work)

    async def step(state):
        if linked is not None or state.get("local_relink"):
            raise StateConflict("本地补全不能派发模型审查。")
        pending = [cid for cid in ids if cid not in state["items"]]
        section = intake_plan.next_section(basis["intake_plan"], set(pending)) if planned else None
        specialist = section is not None and section["scope"] != "integration"
        if section:
            pending = section["ids"]
        context = {**request, "authority_completion": {"pending_criterion_ids": pending,
                   "retained_items": state["items"], "corrections": state["corrections"], "feedback": state["feedback"],
                   "instruction": "Return response with coverage and findings only for pending IDs. The verdict, "
                   "adopted choices, preservation obligations and all stage-specific fields apply to the entire "
                   "review. Keep retained blockers. Identify every evidence gap against its actual criterion."}}
        if section:
            intake_plan.scope_request(context, section, state, basis["intake_plan"])
        if state.get("full_review") and state["round"] == 1:
            context["authority_completion"]["instruction"] = (
                "Review the complete frozen candidate and all supplied criteria independently. "
                "Account for any prior objections. Include the overall verdict and all required mappings.")
        if "revision_feedback" in state:
            context["authority_completion"]["revision_feedback"] = {
                **state["revision_feedback"], "instruction": "Supply revision_dispositions for the entire revision. "
                "Review previous mappings against the frozen basis before retaining or correcting them."}
        outstanding = {k: v for k, v in state.get("disputed", {}).items() if k not in state.get("dispositions", {})}
        if specialist:
            outstanding = {}
        if outstanding:
            context["authority_completion"].update(prior_findings=outstanding, disposition_instruction=
                "Account for each prior blocking finding by hash. Cite observed evidence and explain its disposition. "
                "Use the exact criterion of its blocking finding, or an empty criterion_id for justified withdrawal.")
            if state.get("disposition_feedback"):
                context["authority_completion"].update(disposition_feedback=state["disposition_feedback"],
                    evidence_instruction="Select evidence_refs from controller_answer_positions.observations "
                                         "using the short keys in the response schema.")
        needed_actions = {}
        if basis["scope"] == "preview_contract":
            from .preview_review_completion import actions, mappings
            contracts = request["preview_contracts"]
            needed_actions = {digest(pair): pair for pair in sorted(actions(contracts)) if digest(pair) not in state["mappings"]}
            context["authority_completion"].update(pending_actions=list(needed_actions.values()),
                                                    retained_mappings=list(state["mappings"].values()))
        response_type = (coverage_schema(SectionResult, basis, revision=not specialist and bool(basis.get("revision")))
                         if planned else schema)
        round_ = completion_dispatch.Round(engine, rid, stage, key + "/round/" + str(state["round"]), access,
                    context, part_schema(response_type, bool(outstanding)), key, state, guards, basis["source_identity"])
        part, observations = await completion_dispatch.run_round(round_)
        received = part
        items, errors = dict(state["items"]), {}
        feedback = None
        if part:
            review = _body(part.response)
            rows = review.authority.coverage
            if (all(row.criterion_id in pending for row in rows)
                    and {f.finding_index for f in review.authority.findings} == set(range(len(review.findings)))
                    and len(review.authority.findings) == len(review.findings)
                    and all(f.criterion_id in {r.criterion_id for r in rows} for f in review.authority.findings)
                    and review.authority.basis_hash == basis["hash"]
                    and review.authority.candidate_hash == basis["candidate_hash"]):
                items.update(_items(review, basis, pending, errors=errors))
            else:
                part = None
        mapping_items = dict(state["mappings"])
        if part and basis["scope"] == "preview_contract":
            mapping_items.update(mappings(part.response.mappings, contracts, needed_actions))
        corrections = _reopen_items(basis, items, errors, state["corrections"])
        resolved = dict(state.get("dispositions", {}))
        if outstanding:
            accepted, disposition_errors = _dispositions(outstanding, part.dispositions if part else [], items, basis)
            resolved.update(accepted)
        result = None
        disputed = dict(state.get("disputed", {}))
        if planned and received:
            intake_plan.retain_concerns(review, items, disputed, basis["intake_plan"], joint=not specialist)
        if (part and not specialist and set(items) == set(ids) and resolved.keys() == disputed.keys()):
            try:
                joined = _joined(part.response, basis, items)
                if basis["scope"] == "preview_contract":
                    joined["mappings"] = list(mapping_items.values())
                    from .preview_evidence import PreviewEvidence
                    if joined["review"]["approved"] and not PreviewEvidence.comparison_valid(schema.model_validate(joined), contracts):
                        raise InvalidAuthorityReview("incomplete_preview_mapping", joined)
                result = schema.model_validate(joined)
                engine.authority.validate(rid, result, request)
            except (InvalidAuthorityReview, ValidationError) as exc:
                result = None
                feedback = exc.details["code"] if isinstance(exc, InvalidAuthorityReview) else "invalid_joined_verdict"
        progress = review_completion.advance_progress(state, items, closed=set(state["corrections"]).intersection(items) | set(mapping_items) | set(resolved))
        updated = {**state, **progress, "round": state["round"] + 1, "items": items, "feedback": feedback,
                   "corrections": corrections, "dispositions": resolved, "mappings": mapping_items, "observations": {**state["observations"], **observations}}
        # A result committed before a pause can be consumed under a later model choice.
        cleanup_key, = (name for name in observations if name.startswith("provider-cleanup/"))
        cleanup = store.get(rid, cleanup_key)
        if digest(cleanup) != observations[cleanup_key] or cleanup["operation"] != round_.operation:
            raise StateConflict("补审模型选择与原始回执不符。")
        updated["selection"] = selection
        updated["round_selections"] = {**state.get("round_selections", {}), round_.operation: {
            "provider": cleanup["provider"], "selection": cleanup["config_hash"]}}
        if section:
            updated.update(disputed=disputed, sections=[*state["sections"], {
                **section, "round":state["round"], "receipts":sorted(observations),
                "received":sorted(set(items)-set(state["items"]))}])
        if outstanding:
            updated["disposition_feedback"] = disposition_errors
        if part and ("revision_feedback" in state or planned and not specialist and basis.get("revision") and not result):
            updated["revision_feedback"] = _revision_feedback(_body(part.response).authority, basis)
        if result is not None:
            updated["result"] = engine.artifacts.put(result.model_dump(), stage)
        elif "intake_contract" in basis:
            updated["stopped"] = "需求决策补审仍缺少有效判断或异议处置，已保留原始答复，停止自动补审。"
        elif state.get("full_review") and not items and not mapping_items:
            updated["stopped"] = "完整重审未取得可核验的条目，已保留原审查及本轮记录。"
        elif review_completion.stalled(updated):
            updated["stopped"] = _STALLED
        return updated

    def publish(state):
        if planned:
            intake_plan.verify_sections(basis["intake_plan"], key, state, evidence["retained"])
        config = engine.config.load()
        if engine.config.resolve_ordinary(stage, config=config)["fingerprint"] != selection:
            raise StateConflict("补审执行期间服务或模型已变更，请核对已保存的回执。")
        result = schema.model_validate(engine.artifacts.json(state["result"]))
        if linked is not None and result != linked:
            raise StateConflict("本地补全结论已变化。")
        if state.get("reused_original") and result != _revalidate_original(engine, rid, request, schema, evidence):
            raise StateConflict("复用的审查答复与原始记录不符。")
        engine.authority.validate(rid, result, request)
        engine.authority.record(rid, result, request, operation)
        result_key = "invocation/" + operation
        record = {"identity": invocation_identity(stage, request, schema, work, config, tree_hash(work),
                      digest([ORDINARY_EXECUTION_PROTOCOL, stage, state["selection"]])),
                  "model_choices": choices(config),
                  "workspace_access": digest(access.model_dump()), "candidate_seal": access.input_seal,
                  "completion": key, "result": result.model_dump(), "artifact": state["result"],
                  "execution_provider": config.active_provider, "execution_protocol": ORDINARY_EXECUTION_PROTOCOL}
        completed = {**rejection, "phase": "completed", "completion": key, "result": state["result"]}
        if planned:
            completed["plan"] = state["plan"]

        def commit(db, _):
            review_completion.require_sources(store, db, rid, basis["source_identity"])
            def get(name):
                return store.checkpoint_get_db(db, rid, name)
            if (get(key) != state or get(result_key) is not None or get("control/cancel")
                    or any(digest(get(k)) != v for k, v in {**guards, **state["observations"]}.items())):
                raise StateConflict("完整审查结论发布时原始依据已经变化。")
            return {result_key: record, rejection_key: completed}

        if isinstance(result, ReviewResult):
            IssueLedger(store, engine.artifacts).record(rid, PlanReviewRecovery(engine).issue_scope(rid, operation),
                                                      result, request, publication=commit, replaying=True)
        else:
            store.checkpoints(rid, {}, publication=commit)
        return result

    return await session.run_to_completion(state, step, publish)


def replay(engine, rid, stage, operation, request, schema, work, access, rejection_key, completed, *, before=None, db=None):
    """Bind the logical result to the same rejected parent and every completed physical round."""
    from contextlib import nullcontext

    from .providers import ORDINARY_EXECUTION_PROTOCOL

    key = "authority-review-completion/" + rejection_key.rsplit("/", 1)[-1]
    basis = request["controller_review_basis"]
    with (engine.store.connect() if db is None else nullcontext(db)) as connection:
        if db is None:
            connection.execute("BEGIN")
        def get(name):
            return engine.store.checkpoint_get_db(connection, rid, name)
        state = get(key) or {}
        logical = get("invocation/" + operation) or {}
        original_state = {k: v for k, v in completed.items() if k not in {"completion", "result"}}
        original_state["phase"] = "rejected"
        if basis.get("intake_plan", {}).get("batched"):
            if (completed.get("plan") != digest(basis["intake_plan"]) or completed["plan"] != state.get("plan")
                    or not state.get("sections") or state["sections"][-1]["scope"] != "integration"):
                raise StateConflict("需求分批复审缺少最终联合审查。")
            intake_plan.verify_sections(basis["intake_plan"], key, state)
            original_state = None
        historical = {**(before or {}), "invocation/" + operation: None, rejection_key: original_state}
        if original_state is None and "candidate/clarify" not in historical:
            current = get("candidate/clarify") or {}
            if (current.get("phase") == "sealed" and current.get("review") == logical.get("result")
                    and (current.get("review") or {}).get("approved")):
                # The author checkpoints the positive verdict before running the
                # local coverage commands. Only undo these two subsequent fields.
                historical["candidate/clarify"] = {k:v for k,v in current.items()
                                                   if k not in {"review","coverage_execution"}}
        guards = state.get("guards") or {}
        if (not guards or digest(guards) != state.get("parent") or not state.get("observations")
                or get(rejection_key) != completed or completed.get("completion") != key
                or state.get("result") != completed.get("result") or not state.get("selection")
                or state.get("basis") != basis["hash"] or engine.authority.identity(rid) != basis["source_identity"]
                or any(digest(historical[name] if name in historical else get(name)) != v for name, v in guards.items())
                or any(digest(get(name)) != v for name, v in state["observations"].items())):
            raise StateConflict("已完成的补审缺少原始调用或逐轮回执。")
        cfg = engine.config.load()
        selection = state["selection"]
        execution = digest([ORDINARY_EXECUTION_PROTOCOL, stage, selection])
        source = tree_hash(work)
        model_fields = {}
        if "model_choices" in logical:
            cfg = restore(cfg, logical["model_choices"])
            model_fields["model_choices"] = logical["model_choices"]
        expected = invocation_identity(stage, request, schema, work, cfg, source, execution)
        if not model_fields and expected != logical.get("identity"):
            for prior in legacy_configs(connection, rid, cfg, stage, ""):
                if engine.config.resolve_ordinary(stage, config=prior)["fingerprint"] == selection:
                    expected = invocation_identity(stage, request, schema, work, prior, source, execution)
                    if expected == logical.get("identity"):
                        break
        result = schema.model_validate(engine.artifacts.json(state["result"]))
        if state.get("local_relink"):
            slot = state["source"]
            original = engine.artifacts.json(get(slot))
            parent_key = "authority/reviews/" + basis["intake_evidence"]["parent_review"]
            if (state["observations"] != {slot: guards[slot]} or state["round"] != 1 or parent_key not in guards
                    or state.get("unresolved_diagnostic") not in (None, original["failure"])
                    or result != intake_relink.recover(schema, basis, original, get(parent_key))):
                raise StateConflict("本地补全缺少可核验的原始依据。")
        if state.get("reused_original"):
            slot = state["source"]
            if (state["observations"] != {slot: guards[slot]} or state["round"] != 1
                    or result != _revalidate_original(engine, rid, request, schema, engine.artifacts.json(get(slot)))):
                raise StateConflict("复用的审查答复缺少原始凭据。")
        if logical != {**model_fields, "identity": expected, "workspace_access": digest(access.model_dump()), "candidate_seal": access.input_seal,
                       "completion": key, "result": result.model_dump(), "artifact": state["result"],
                       "execution_provider": engine.config.load().active_provider, "execution_protocol": ORDINARY_EXECUTION_PROTOCOL}:
            raise StateConflict("已完成的补审与当前调用不匹配。")
    engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
    engine.authority.validate(rid, result, request)
    return result
