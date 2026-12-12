"""Targeted contributions to an independently issued ordinary authority review."""
from functools import lru_cache

from pydantic import ValidationError, create_model

from . import completion_dispatch, review_completion
from .evidence import invocation_identity
from .faults import StateConflict
from .models import Record, ReviewResult, strict_schema
from .research_review_completion import _items, _reopen_items
from .review_authority import InvalidAuthorityReview, review_schema
from .util import digest
from .workspace import tree_hash

# The original gate must have obtained a managed read-only ticket for the complete request.
_SCOPES = {("coverage_review", "coverage_review"): "coverage_review", ("review", "design_review"): "design",
           ("review", "plan_review"): "plan_patch", ("review", "protection_review"): "test_changes",
           ("review", "implementation_review"): "implementation", ("verify", "final_review"): "verify",
           ("review", "preview_review"): "preview_contract"}


def supports(ticket, context):
    scope = _SCOPES.get((ticket.stage, ticket.purpose))
    return (scope is not None and ticket.role == "read_only" and
            (context.get("controller_review_basis") or {}).get("scope") == scope
            and "authority_completion" not in context and "validation_feedback" not in context)


class Contribution(Record):
    pass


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
    claim = engine.store.get(run, "infra/" + operation + "/" + engine.config.load().active_provider) or {}
    if not claim.get("attempt"):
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
    findings, proofs, coverage = [], [], []
    for criterion in basis["criteria"]:
        item = items[criterion["id"]]
        coverage.append(item["coverage"])
        proofs.extend({**proof, "finding_index": len(findings) + proof["finding_index"]} for proof in item["proofs"])
        findings.extend(item["findings"])
    review["findings"] = findings
    review["authority"].update(coverage=coverage, findings=proofs)
    return {**response.model_dump(), "review": review} if hasattr(response, "review") else review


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


def original(engine, rid, operation, request, schema, work, access, slot, rejection_key, rejection):
    store, basis = engine.store, request["controller_review_basis"]
    cfg = engine.config.load()
    selected = engine.config.resolve_ordinary(rejection["active"]["failure"]["phase"])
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
                or ticket["selection"] != selected["fingerprint"] or ticket["provider"] != cfg.active_provider
                or dict(ticket["review_sources"]) != basis["source_identity"]
                or _SCOPES.get((stage, access.purpose)) != basis["scope"]):
            raise StateConflict("补审所引用的完整审查与原始派发不符。")
        identity = invocation_identity(stage, request, schema, work, cfg, tree_hash(work),
                                      digest(["ordinary-shared-transport-v1", cfg.active_provider, ticket["selection"]]))
        diagnostic = {}
        rows = completion_dispatch.rejected(store, engine.artifacts, db, get, run=rid, stage=stage, operation=operation,
            provider=cfg.active_provider, selection=ticket["selection"], attempt=ticket["logical_attempt"],
            identity=identity, role="read_only", review_evidence=diagnostic)
        claim_key = "infra/" + operation + "/" + cfg.active_provider
        claim = rows[claim_key]
        if digest(ticket) != claim["owner"] or rows["provider-failure/" + claim["attempt"]] != evidence["failure"]:
            raise StateConflict("原始审查缺少精确的权属或拒绝回执。")
        for name, expected in ticket["guards"]:
            if name == claim_key:
                continue
            value = get(name)
            if digest(value) != expected:
                raise StateConflict("原始审查依据已经变化。")
            rows[name] = value
        rows.update({slot: ref, rejection_key: rejection})
    return {**evidence, **diagnostic}, {name: digest(value) for name, value in rows.items()}


async def resume(engine, rid, stage, operation, request, schema, work, access, slot, rejection_key, rejection):
    from .issues import IssueLedger
    from .plan_review_recovery import PlanReviewRecovery
    from .providers import ORDINARY_EXECUTION_PROTOCOL

    store, basis = engine.store, request["controller_review_basis"]
    key = "authority-review-completion/" + rejection_key.rsplit("/", 1)[-1]
    ids = [row["id"] for row in basis["criteria"]]
    selection = engine.config.resolve_ordinary(stage)["fingerprint"]
    body_schema = schema.model_fields["review"].annotation if "review" in schema.model_fields else schema
    evidence, guards = original(engine, rid, operation, request, schema, work, access, slot, rejection_key, rejection)
    raw = evidence["response"]
    binding = {"basis": basis["hash"], "parent": digest(guards), "selection": selection}

    session = review_completion.Session(engine, rid, key, access, binding, guards, basis["source_identity"],
                                        basis["scope"], len(ids))

    state = store.get(rid, key)
    if state is None:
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
                    initial_schema = review_schema(ReviewResult)
                    revision_feedback = {"missing_field": "authority.revision_dispositions"}
            try:
                initial = initial_schema.model_validate(initial_body)
            except ValidationError:
                pass
            else:
                items = _items(initial, basis, ids, errors=errors)
                for cid, invalid in evidence.get("invalid_selections", {}).items():
                    items.pop(cid, None)
                    criterion = next(c for c in basis["criteria"] if c["id"] == cid)
                    errors[cid] = {**errors.get(cid, {}), "code": "invalid_source_selection",
                                   "invalid_selections": invalid, "criterion_statement": criterion["statement"]}
                if (initial.authority.basis_hash, initial.authority.candidate_hash) == (basis["hash"], basis["candidate_hash"]):
                    for index, finding in enumerate(initial.findings):
                        proofs = [p for p in initial.authority.findings if p.finding_index == index]
                        if finding.severity == "minor" or (len(proofs) == 1 and proofs[0].criterion_id in items):
                            continue
                        problem = {"finding": finding.model_dump(), "proofs": [p.model_dump() for p in proofs]}
                        disputed[digest(problem)] = problem
        corrections = _reopen_items(basis, items, errors, {})
        state = {**binding, "guards": guards, "source": slot, "round": 1, "items": items, "no_progress": 0, "corrections": corrections,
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

    async def step(state):
        pending = [cid for cid in ids if cid not in state["items"]]
        context = {**request, "authority_completion": {"pending_criterion_ids": pending,
                   "retained_items": state["items"], "corrections": state["corrections"], "feedback": state["feedback"],
                   "instruction": "Return response with coverage and findings only for pending IDs. The verdict, "
                   "adopted choices, preservation obligations and all stage-specific fields apply to the entire "
                   "review. Keep retained blockers. Identify every evidence gap against its actual criterion."}}
        if state.get("full_review") and state["round"] == 1:
            context["authority_completion"]["instruction"] = (
                "Review the complete frozen candidate and all supplied criteria independently. "
                "Account for any prior objections. Include the overall verdict and all required mappings.")
        if "revision_feedback" in state:
            context["authority_completion"]["revision_feedback"] = {
                **state["revision_feedback"], "instruction": "Supply revision_dispositions for the entire revision. "
                "Review previous mappings against the frozen basis before retaining or correcting them."}
        outstanding = {k: v for k, v in state.get("disputed", {}).items() if k not in state.get("dispositions", {})}
        if outstanding:
            context["authority_completion"].update(prior_findings=outstanding, disposition_instruction=
                "Account for each prior blocking finding by hash. Cite observed evidence and explain its disposition. "
                "Use the exact criterion of its blocking finding, or an empty criterion_id for justified withdrawal.")
        needed_actions = {}
        if basis["scope"] == "preview_contract":
            from .preview_review_completion import actions, mappings
            contracts = request["preview_contracts"]
            needed_actions = {digest(pair): pair for pair in sorted(actions(contracts)) if digest(pair) not in state["mappings"]}
            context["authority_completion"].update(pending_actions=list(needed_actions.values()),
                                                    retained_mappings=list(state["mappings"].values()))
        round_ = completion_dispatch.Round(engine, rid, stage, key + "/round/" + str(state["round"]), access,
                    context, part_schema(schema, bool(outstanding)), key, state, guards, basis["source_identity"])
        part, observations = await completion_dispatch.run_round(round_)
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
        if part and outstanding:
            replies = part.dispositions
            blocked = {cid for cid, item in items.items() if any(f["severity"] in {"major", "blocking"} for f in item["findings"])}
            for d in replies:
                if (d.finding_hash in outstanding and sum(r.finding_hash == d.finding_hash for r in replies) == 1
                        and d.reason.strip() and set(d.evidence_refs) <= set(basis["observations"])
                        and (not d.criterion_id or d.criterion_id in blocked)):
                    resolved[d.finding_hash] = d.model_dump()
        result = None
        if part and set(items) == set(ids) and resolved.keys() == state.get("disputed", {}).keys():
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
        if part and "revision_feedback" in state:
            updated["revision_feedback"] = {"previous_dispositions": [
                mapping.model_dump() for mapping in _body(part.response).authority.revision_dispositions]}
        if result is not None:
            updated["result"] = engine.artifacts.put(result.model_dump(), stage)
        elif state.get("full_review") and not items and not mapping_items:
            updated["stopped"] = "完整重审未取得可核验的条目，已保留原审查及本轮记录。"
        elif review_completion.stalled(updated):
            updated["stopped"] = "独立补审连续两轮没有进展，已保留逐项结果。"
        return updated

    def publish(state):
        result = schema.model_validate(engine.artifacts.json(state["result"]))
        if state.get("reused_original") and result != _revalidate_original(engine, rid, request, schema, evidence):
            raise StateConflict("复用的审查答复与原始记录不符。")
        engine.authority.validate(rid, result, request)
        engine.authority.record(rid, result, request, operation)
        result_key = "invocation/" + operation
        record = {"identity": invocation_identity(stage, request, schema, work, engine.config.load(), tree_hash(work),
                      digest([ORDINARY_EXECUTION_PROTOCOL, stage, selection])),
                  "workspace_access": digest(access.model_dump()), "candidate_seal": access.input_seal,
                  "completion": key, "result": result.model_dump(), "artifact": state["result"],
                  "execution_provider": engine.config.load().active_provider, "execution_protocol": ORDINARY_EXECUTION_PROTOCOL}
        completed = {**rejection, "phase": "completed", "completion": key, "result": state["result"]}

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
    selection = engine.config.resolve_ordinary(stage)["fingerprint"]
    with (engine.store.connect() if db is None else nullcontext(db)) as connection:
        if db is None:
            connection.execute("BEGIN")
        def get(name):
            return engine.store.checkpoint_get_db(connection, rid, name)
        state = get(key) or {}
        logical = get("invocation/" + operation) or {}
        original_state = {k: v for k, v in completed.items() if k not in {"completion", "result"}}
        original_state["phase"] = "rejected"
        historical = {**(before or {}), "invocation/" + operation: None, rejection_key: original_state}
        guards = state.get("guards") or {}
        if (not guards or digest(guards) != state.get("parent") or not state.get("observations")
                or get(rejection_key) != completed or completed.get("completion") != key
                or state.get("result") != completed.get("result") or state.get("selection") != selection
                or state.get("basis") != basis["hash"] or engine.authority.identity(rid) != basis["source_identity"]
                or any(digest(historical[name] if name in historical else get(name)) != v for name, v in guards.items())
                or any(digest(get(name)) != v for name, v in state["observations"].items())):
            raise StateConflict("已完成的补审缺少原始调用或逐轮回执。")
        expected = invocation_identity(stage, request, schema, work, engine.config.load(), tree_hash(work),
                                      digest([ORDINARY_EXECUTION_PROTOCOL, stage, selection]))
        result = schema.model_validate(engine.artifacts.json(state["result"]))
        if state.get("reused_original"):
            slot = state["source"]
            if (state["observations"] != {slot: guards[slot]} or state["round"] != 1
                    or result != _revalidate_original(engine, rid, request, schema, engine.artifacts.json(get(slot)))):
                raise StateConflict("复用的审查答复缺少原始凭据。")
        if logical != {"identity": expected, "workspace_access": digest(access.model_dump()), "candidate_seal": access.input_seal,
                       "completion": key, "result": result.model_dump(), "artifact": state["result"],
                       "execution_provider": engine.config.load().active_provider, "execution_protocol": ORDINARY_EXECUTION_PROTOCOL}:
            raise StateConflict("已完成的补审与当前调用不匹配。")
    engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
    engine.authority.validate(rid, result, request)
    return result
