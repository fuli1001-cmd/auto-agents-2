"""Read-only comparison of the action mappings covered by a preview recheck permit."""
from contextvars import ContextVar
from pathlib import Path

from .candidate_workspace import CandidateRef, WorkspaceAccess
from .faults import StateConflict
from .models import strict_schema
from .preview_evidence import PreviewComparison, PreviewEvidence
from .util import digest
from .workspace import tree_hash

_CURRENT = ContextVar("preview_comparison", default=None)


def actions(contracts):
    return {(source["preview_hash"], i) for source in PreviewEvidence.comparison_sources(contracts)
            for i in range(len(source["preview"]["actions"]))}


def mappings(rows, contracts, pending):
    sources = PreviewEvidence.comparison_sources(contracts)
    maximum = len(contracts["current"]["preview"]["actions"])
    values = {}
    for row in rows:
        source = row.source_preview_hash or (sources[0]["preview_hash"] if len(sources) == 1 else "")
        key = digest([source, row.previous_index])
        indexes = row.current_indexes
        if key not in pending:
            continue
        if key in values or len(set(indexes)) != len(indexes) or any(i >= maximum for i in indexes) or not row.reason.strip():
            values[key] = None
        else:
            values[key] = {**row.model_dump(), "source_preview_hash": source}
    return {k: v for k, v in values.items() if v is not None}


async def compare(service, rid, work, plan, task, failure, permit_key, key, request):
    engine = service.engine
    operation = key + "/comparison"
    task_key = "develop/task/" + task.id
    current = service.store.get(rid, task_key) or {}
    candidate = current.get("candidate") or {}
    from .providers import ProviderRouter
    if not isinstance(engine.agent, ProviderRouter) or candidate.get("source") != str(work) or not candidate.get("seal"):
        return await engine._invoke("review", request, PreviewComparison, work, rid, operation, fresh=True)
    ref = CandidateRef.model_validate(candidate)
    access = WorkspaceAccess(mode="read_only", purpose="preview_review", candidate=ref, input_seal=ref.seal)
    token = _CURRENT.set((service, rid, work, plan, task, failure, permit_key, key, request, access))
    try:
        return await engine._invoke("review", request, PreviewComparison, work, rid, operation, fresh=True,
                                    interactive_retry=False, workspace_access=access)
    finally:
        _CURRENT.reset(token)


def owner(router, db, get, rows, stage, context, schema, work, rid, operation, access, data):
    registered = _CURRENT.get()
    if registered is None:
        raise StateConflict("预览比较缺少原预览复核许可。")
    service, run, original_work, plan, task, failure, permit_key, key, request, issued = registered
    engine = service.engine
    permit = engine.recovery_policy.validate_consumption(run, permit_key, expected={"preview_recheck"}, db=db)
    task_key = "develop/task/" + task.id
    task_state = get(task_key) or {}
    active, journal = get("recovery/active") or {}, get(key) or {}
    cfg_basis = context.get("controller_review_basis") or {}
    if (engine.agent is not router or (stage, rid, operation, access, work) !=
            ("review", run, key + "/comparison", issued, original_work)
            or access.candidate.run != run or Path(access.candidate.source) != work
            or data["status"] != "EXECUTION_AUTHORIZED" or data["spec"]["stage"] != "implement"
            or data["spec"]["task"] != task.id or task_state.get("candidate") != access.candidate.model_dump()
            or task_state.get("workspace") != str(work) or not permit or permit.get("phase") != "started"
            or active.get("permit") != permit_key or active.get("failure") != failure.model_dump()
            or permit.get("action", {}).get("task_ids") != [task.id] or permit.get("task_scopes") != {task.id: task.allowed_paths}
            or permit["action"].get("failure_id") != failure.id or permit.get("source_hash") != tree_hash(work)
            or permit.get("plan_hash") != digest(plan.model_dump()) or get("plan") != plan.model_dump()
            or journal.get("phase") != "comparing" or "comparison" in journal or not permit.get("preview_binding")
            or journal.get("binding") != permit["preview_binding"] or service.binding(run, work, plan) != journal["binding"]
            or request.get("preview_contracts") != service.contracts(run, plan) or cfg_basis.get("scope") != "preview_contract"):
        raise StateConflict("预览比较未能核对原候选、计划、人工批准或复核许可。")
    expected, exact = engine._prepare_invocation_context(stage, request, PreviewComparison, work, run, operation, access)
    if expected != context or schema is not exact:
        raise StateConflict("预览比较的完整请求与原许可不符。")
    for name in (task_key, key, permit_key, "recovery/active", "plan", "prototype_approval", "delivery/journal"):
        rows[name] = get(name)
    return key, digest([operation, access.input_seal, digest([context, strict_schema(schema)])]), cfg_basis["source_identity"]
