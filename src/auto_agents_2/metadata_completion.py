"""Complete the metadata of an already sealed ordinary author, field by field."""
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError as SchemaError
from pydantic import ValidationError, create_model

from . import completion_dispatch, review_completion
from .authoring import author_context, registered_author_schema, require_repair_account
from .candidate_workspace import WorkspaceAccess
from .context_plan import remap_references
from .errors import ControllerContractError, InvalidEvidenceReference, InvalidStructuredResponse
from .evidence import invocation_identity
from .faults import StateConflict
from .models import Record, strict_schema
from .util import digest


@lru_cache(maxsize=64)
def projection(schema, names):
    return create_model(schema.__name__ + "Correction", __base__=Record,
                        **{name: (schema.model_fields[name].annotation, schema.model_fields[name]) for name in names})


def verified_fields(raw, wire, names, presentation, *, schema=None, context=None):
    if not isinstance(raw, dict):
        return {}
    if schema is not None:
        from .response_fields import frozen_fields
        fields = frozen_fields(schema, context, presentation.get("response_fields_version", 0))
        if fields is not None and fields.active:
            raw = fields.metadata_fields(raw)
    verified = {}
    for name in names:
        validator = Draft202012Validator({"$defs": wire.get("$defs", {}), **wire["properties"][name]})
        if name in raw and validator.is_valid(raw[name]):
            try:
                field = remap_references({name: raw[name]}, presentation["reference_map"], materials=presentation["payload"])
            except InvalidEvidenceReference:
                continue
            verified.update(field)
    return verified


def presentation(engine, run, operation, identity):
    store = engine.store
    base = "presentation/" + operation + "/" + identity
    with store.connect() as db:
        keys = [base, *store.checkpoint_keys_db(db, run, prefix=base + "/")]
        records = [(key, store.checkpoint_get_db(db, run, key)) for key in keys]
    if len(records) != 1 or not records[0][1] or records[0][1].get("identity") != identity:
        return None, {}  # More than one historical presentation cannot identify the aliases used.
    key, record = records[0]
    return engine.artifacts.json(record["artifact"]), {key: digest(record)}


def author_evidence(engine, spec, context, schema, ref, invalid):
    from . import intake_edits, intake_scope
    from .ordinary_provider_ticket import _STAGE_WRITERS, _bind_clarification_parent

    store, rid, work = engine.store, spec.run, Path(ref.source)
    operation = spec.operation + "/workspace/" + str(spec.generation)
    provider = engine.config.load().active_provider
    selected = engine.config.resolve_ordinary(spec.stage)["fingerprint"]
    writer_key = "authoring/" + digest([spec.operation, spec.generation])
    candidate_key = "workspace-candidate/" + ref.id
    phase_key = ("develop/task/" + spec.task if spec.stage == "implement" else
                 _STAGE_WRITERS.get(spec.stage, ("", ""))[1])
    with store.connect() as db:
        db.execute("BEGIN")
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        writer, data, phase = get(writer_key) or {}, get(candidate_key) or {}, get(phase_key) or {}
        if (writer.get("status") != "invalid_metadata" or writer.get("context") != context
                or writer.get("candidate") != ref.model_dump() or not writer.get("access")
                or data.get("status") != "AUTHOR_SEALED" or data.get("author_seal") != ref.seal
                or data.get("spec") != spec.model_dump() or data.get("ref") != ref.model_dump()
                or registered_author_schema(spec.stage, spec.purpose, spec) is not schema
                or phase.get("phase") not in (None, "authoring") or phase.get("integrated")
                or phase.get("metadata") or phase.get("document") or not isinstance(phase.get("request"), dict)
                or author_context(spec, phase["request"]) != context
                or data.get("initialization") or data.get("inspection_owner") or data.get("pending_derivation")
                or any(name.startswith("delivery_") for name in spec.contracts)):
            raise ControllerContractError("metadata_correction_registration")
        if spec.stage == "implement":
            if (phase.get("generation") != spec.generation or phase.get("contracts") != spec.contracts
                    or spec.operation != phase_key or phase.get("request", {}).get("task", {}).get("id") != spec.task):
                raise StateConflict("候选元数据失去原任务绑定。")
        elif phase.get("spec") != spec.model_dump():
            raise StateConflict("候选元数据失去原阶段绑定。")
        original = WorkspaceAccess.model_validate(writer["access"])
        invalid_key = "candidate-invalid-metadata/" + original.lease
        cleanup_key = "candidate-cleanup/" + writer["attempt"]
        cleanup = get(cleanup_key) or {}
        if (original.mode != "candidate_write" or original.purpose != spec.purpose
                or original.candidate.model_copy(update={"seal": ref.seal}) != ref
                or original.input_seal != data["input_seal"] or get(invalid_key) != invalid
                or invalid.get("workspace_access") != digest(original.model_dump())
                or invalid.get("response", {}).get("kind") != "unaccepted_author_metadata"
                or data["writer"] != {"status": "cleaned", "lease": original.lease, "attempt": writer["attempt"]}
                or data.get("cleanup") != cleanup or cleanup.get("transport_attempt") != invalid.get("attempt") or cleanup.get("outcome") != "error"
                or cleanup.get("lease") != original.lease or cleanup.get("status") != "cleaned"):
            raise StateConflict("候选元数据缺少对应作者的拒绝和清理回执。")
        prepared, exact = engine._prepare_invocation_context(spec.stage, context, schema, work, rid, operation, original)
        identity = invocation_identity(spec.stage, prepared, exact, work, engine.config.load(), digest(original.input_seal),
                                      digest(["ordinary-shared-transport-v1", provider, selected]))
        rows = completion_dispatch.rejected(store, engine.artifacts, db, get, run=rid, stage=spec.stage,
            operation=operation, provider=provider, selection=selected, attempt=writer["attempt"],
            identity=identity, role="author")
        if "research_edits" in spec.contracts:
            from .research_edits import bind_parent
            bind_parent(get, rows, ref, data, engine.authoring.candidates)
            if writer["request"] != digest([spec.model_dump(), phase["base"], context, data["parent"]]):
                raise ControllerContractError("metadata_correction_registration")
        elif data.get("parent") or intake_edits.KEY in spec.contracts:
            if (not data.get("parent") or spec.contracts.get(intake_scope.FOCUS) != intake_scope.VERSION
                    or intake_edits.KEY not in spec.contracts
                    or writer["request"] != digest([spec.model_dump(), phase["base"], context, data["parent"]])):
                raise ControllerContractError("metadata_correction_registration")
            _bind_clarification_parent(store, db, get, rows, ref, data, engine.authoring.candidates)
            review_key = "authority/reviews/" + context[intake_edits.BASE]["review"]
            receipt = get(review_key) or {}
            if (receipt.get("review") != context.get("review_feedback")
                    or digest(receipt.get("review")) != context[intake_edits.BASE]["review"]
                    or receipt["review"]["approved"]
                    or receipt["basis"]["intake_contract"]["schedule"] != context[intake_edits.BASE]["rows"]):
                raise StateConflict("补正缺少与上版需求排期一致的退回审查。")
            rows[review_key] = receipt
        claim = rows["infra/" + operation + "/" + provider]
        if claim["attempt"] != invalid["attempt"] or cleanup["supervisor"] != claim["process_record"]:
            raise StateConflict("候选元数据引用了另一项调用。")
        rows.update({writer_key: writer, candidate_key: data, phase_key: phase, invalid_key: invalid, cleanup_key: cleanup})
        if spec.stage == "implement":
            task_key = "task_state/" + spec.task
            task = get(task_key) or {}
            if str(task.get("revision")) != spec.revision or task.get("implementation") != "in_progress":
                raise StateConflict("元数据修订需要原任务仍在当前代次。")
            rows[task_key] = task
    return prepared, selected, identity, {name: digest(value) for name, value in rows.items()}


async def resume(engine, spec, context, schema, ref, invalid, rejection_key, rejection):
    from .intake_edits import field_errors

    store, rid = engine.store, spec.run
    active = rejection["active"]
    failure = active["failure"]
    cycle = digest([failure["origin_id"], failure["id"], active["attempt"]])
    if (rejection.get("permit") or rejection["phase"] != "rejected"
            or store.get(rid, "recovery/request-snapshots/" + digest([cycle, "candidate-metadata"]))):
        raise StateConflict("元数据纠错已有独立许可，须按原许可恢复。")
    prepared, selection, identity, guards = author_evidence(engine, spec, context, schema, ref, invalid)
    authority = engine.authority.identity(rid)
    operation = spec.operation + "/workspace/" + str(spec.generation)
    view, presentation_guards = presentation(engine, rid, operation, identity)
    guards.update(presentation_guards)
    access = WorkspaceAccess(mode="read_only", purpose="metadata_correction", candidate=ref, input_seal=ref.seal)
    key = "metadata-completion/" + digest([operation, rejection["identity"]])
    wire = strict_schema(schema)
    names = list(wire["properties"])
    binding = {"selection": selection, "parent": digest(guards), "authority": authority, "rejection": digest(rejection)}
    guards[rejection_key] = digest(rejection)

    session = review_completion.Session(engine, rid, key, access, binding, guards, authority,
                                        "metadata", len(names))

    state = store.get(rid, key)
    if state is None:
        raw = engine.artifacts.json(invalid["response"])
        items = verified_fields(raw, wire, names, view, schema=schema, context=prepared) if view else {}
        errors = field_errors(prepared, items)
        for name in errors:
            items.pop(name)
        if len(items) == len(names):
            # A cross-field validator may require a coordinated correction.
            items = {}
        state = {**binding, "round": 1, "items": items, "observations": {}, "no_progress": 0}
        if errors:
            state["field_errors"] = errors
        session.save(None, state)

    async def step(state):
        pending = tuple(name for name in names if name not in state["items"])
        child = key + "/round/" + str(state["round"])
        request = {**prepared, "workspace_metadata_correction": {"candidate_seal": ref.seal,
                   "original_invalid_response": invalid, "pending_fields": list(pending), "retained_fields": state["items"]}}
        if state.get("field_errors"):
            request["workspace_metadata_correction"]["field_errors"] = state["field_errors"]
        round_ = completion_dispatch.Round(engine, rid, spec.stage, child, access, request, projection(schema, pending),
                                           key, state, guards, authority)
        part, observations = await completion_dispatch.run_round(round_)
        if part is None:
            slot = "candidate-invalid-correction/" + digest(child)
            rejected = store.get(rid, slot) or {}
            claim = store.get(rid, "infra/" + child + "/" + engine.config.load().active_provider)
            if (rejected.get("attempt") != claim["attempt"] or rejected.get("workspace_access") != digest(access.model_dump())
                    or rejected.get("response", {}).get("kind") != "unaccepted_candidate_metadata_correction"):
                raise StateConflict("元数据补正缺少与当前调用一致的回复。")
            observations[slot] = digest(rejected)
            cleanup = store.get(rid, "provider-cleanup/" + claim["attempt"])
            child_view, observed = presentation(engine, rid, child, cleanup["input_identity"])
            observations.update(observed)
            new = verified_fields(engine.artifacts.json(rejected["response"]), wire, pending, child_view,
                                  schema=projection(schema, pending), context=request) if child_view else {}
        else:
            new = part.model_dump()
        items = {**state["items"], **new}
        errors = field_errors(prepared, items)
        for name in errors:
            items.pop(name)
        result = None
        if set(items) == set(names):
            try:
                Draft202012Validator(wire).validate(items)
                result = schema.model_validate(items)
                require_repair_account(result, spec.repair_basis)
            except InvalidStructuredResponse:
                result = None
                items.pop("repair_account", None)
            except (SchemaError, ValidationError):
                items = {}
        updated = {**state, **review_completion.advance_progress(state, items), "items": items,
                   "round": state["round"] + 1, "observations": {**state["observations"], **observations}}
        if errors or "field_errors" in state:
            updated["field_errors"] = errors
        if result is not None:
            updated["result"] = engine.artifacts.put(result.model_dump(), "recovered_candidate_metadata")
        elif review_completion.stalled(updated):
            updated["stopped"] = "候选元数据补正连续两轮没有进展，已保留原文件和回复。"
        return updated

    def publish(saved):
        result = schema.model_validate(engine.artifacts.json(saved["result"]))
        def guard(db, _):
            def get(name):
                return store.checkpoint_get_db(db, rid, name)
            review_completion.require_sources(store, db, rid, authority)
            if (get(key) != saved or get("control/cancel") or any(digest(get(name)) != v for name, v in
                                                                 {**guards, **saved["observations"]}.items())):
                raise StateConflict("候选元数据的补正回执已变化。")
            return {}
        store.checkpoints(rid, {rejection_key: {**rejection, "phase": "completed", "result": saved["result"],
                                                "completion": key}}, publication=guard)
        return result

    return await session.run_to_completion(state, step, publish)


def replay(engine, spec, schema, state):
    saved = engine.store.get(spec.run, state["completion"]) or {}
    rejected = {k: v for k, v in state.items() if k not in {"completion", "result"}}
    rejected["phase"] = "rejected"
    if (saved.get("rejection") != digest(rejected) or saved.get("result") != state["result"]
            or not saved.get("observations") or saved.get("authority") != engine.authority.identity(spec.run)
            or saved.get("selection") != engine.config.resolve_ordinary(spec.stage)["fingerprint"]
            or any(digest(engine.store.get(spec.run, k)) != v for k, v in saved["observations"].items())):
        raise StateConflict("原作者的元数据补正记录发生变化。")
    return schema.model_validate(engine.artifacts.json(saved["result"]))
