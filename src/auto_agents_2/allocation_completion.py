"""Finish a historical acceptance allocation against its accepted specification."""
from . import clause_migration as allocation
from . import completion_dispatch, review_completion
from .acceptance_clauses import validate_schedule
from .faults import StateConflict
from .providers import ProviderRouter
from .util import digest
from .workspace import tree_hash


def verified_clauses(rows, requirements, sources):
    items = {}
    for req in requirements:
        clauses = [r for r in rows if r["requirement_id"] == req["id"]]
        try:
            validate_schedule(clauses, [req], sources)
        except ValueError:
            continue
        items[req["id"]] = clauses
    return items


def needs(result, request):
    if isinstance(result, allocation.ScheduleProposal):
        return len(verified_clauses(result.model_dump()["clauses"], request["requirements"], request["sources"])) < len(request["requirements"])
    return (result.complete and result.explicit_timing_preserved and result.evidence_sufficient
            and result.proposal_hash == request["proposal_hash"]
            and sorted(result.reviewed_requirements) != sorted(r["id"] for r in request["requirements"]))


async def resume(engine, rid, base, operation, request, schema, ref, access, owner, result):
    from pathlib import Path
    store = engine.store
    if not isinstance(engine.agent, ProviderRouter):
        raise StateConflict("历史验收安排的自动补审需要原受管调用回执。")
    work = Path(ref.source)
    cfg = engine.config.load()
    selection = engine.config.resolve_ordinary("coverage_review")["fingerprint"]
    key = base + "/completion"
    ids = [r["id"] for r in request["requirements"]]
    state = store.get(rid, key)
    data = engine.authoring.candidates.record(ref)
    with store.connect() as db:
        db.execute("BEGIN")
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        rows = {"workspace-candidate/" + ref.id: data}
        if not allocation.ticket(store, db, get, rows, "coverage_review", request, schema, rid, operation, access, data,
                                 provider=cfg.active_provider):
            raise StateConflict("历史验收安排失去了已接受规格的来源。")
        physical = get("invocation/" + operation)
        if physical is None:
            failure = allocation.response_failure(store, rid, get, operation, cfg.active_provider, owner)
            if failure is None or result is not None:
                raise StateConflict("验收安排的原调用尚无可核验的终态。")
            rows.update(failure[1])
        else:
            retained = engine._retained_ordinary_completion("coverage_review", request, schema, work, rid, operation,
                        access, tree_hash(work), physical, require_retired_cleanup=True, db=db)
            if not retained or retained[4] or (result is not None and retained[3] != result):
                raise StateConflict("验收安排没有经核验的完整调用回执。")
            result = retained[3]
            if not needs(result, request):
                raise StateConflict("验收安排补审与原结论不符。")
            receipt = physical["provider_receipt"]
            for name in ("invocation/" + operation, "provider-result/" + operation,
                         "infra/" + operation + "/" + cfg.active_provider, "provider-cleanup/" + receipt["attempt"]):
                rows[name] = get(name)
    guards = {name: digest(value) for name, value in rows.items()}
    binding = {"selection": selection, "parent": digest(guards), "request": digest(request),
               "operation": operation, "schema": schema.__name__}

    session = review_completion.Session(engine, rid, key, access, binding, guards, owner["authority_sources"],
                                        "allocation", len(ids))

    if state is None:
        items = {}
        if isinstance(result, allocation.ScheduleProposal):
            items = verified_clauses(result.model_dump()["clauses"], request["requirements"], request["sources"])
        elif result is not None:
            items = {cid: True for cid in ids if result.reviewed_requirements.count(cid) == 1}
        state = {**binding, "items": items, "round": 1, "no_progress": 0, "observations": {}}
        session.save(None, state)

    async def step(current):
        pending = [cid for cid in ids if cid not in current["items"]]
        child = key + "/round/" + str(current["round"])
        context = {**request, "allocation_completion": {"pending_requirement_ids": pending,
            "retained": current["items"], "instruction": "Report only pending requirement IDs. "
            "The decision applies to all retained and new rows. Preserve an actual rejection."}}
        round_ = completion_dispatch.Round(engine, rid, "coverage_review", child, access, context, schema,
                                           key, current, guards, owner["authority_sources"])
        part, seen = await completion_dispatch.run_round(round_)
        items = dict(current["items"])
        full = None
        if isinstance(part, allocation.ScheduleProposal):
            clauses = part.model_dump()["clauses"]
            if all(r["requirement_id"] in pending for r in clauses):
                items.update(verified_clauses(clauses, [r for r in request["requirements"] if r["id"] in pending],
                                              request["sources"]))
                if set(items) == set(ids):
                    combined = [r for cid in ids for r in items[cid]]
                    validate_schedule(combined, request["requirements"], request["sources"])
                    full = schema(clauses=combined)
        elif part and part.proposal_hash == request["proposal_hash"]:
            if not (part.complete and part.explicit_timing_preserved and part.evidence_sufficient):
                full = part
            elif all(cid in pending for cid in part.reviewed_requirements):
                items.update({cid: True for cid in pending if part.reviewed_requirements.count(cid) == 1})
                if set(items) == set(ids):
                    full = part.model_copy(update={"reviewed_requirements": ids})
        updated = {**current, **review_completion.advance_progress(current, items), "items": items,
                   "round": current["round"] + 1, "observations": {**current["observations"], **seen}}
        if full is not None:
            updated["result"] = engine.artifacts.put(full.model_dump(), "coverage_review")
        elif review_completion.stalled(updated):
            updated["stopped"] = "验收安排补审连续两轮没有进展，原规格和审查回执已保存。"
        return updated

    def publish(current):
        body = engine.artifacts.json(current["result"])
        logical = base + "/completed-response"
        record = {"completion": key, "result": body, "artifact": current["result"], "candidate_seal": ref.seal}
        def guard(db, _):
            review_completion.require_sources(store, db, rid, owner["authority_sources"])
            def get(name):
                return store.checkpoint_get_db(db, rid, name)
            if (get(key) != current or get("invocation/" + logical) not in (None, record)
                    or get("control/cancel") or any(digest(get(k)) != v for k, v in
                                                    {**guards, **current["observations"]}.items())):
                raise StateConflict("验收安排的完整结论无法绑定到原规格。")
            return {}
        store.checkpoints(rid, {"invocation/" + logical: record}, publication=guard)
        return schema.model_validate(body), logical

    return await session.run_to_completion(state, step, publish)
