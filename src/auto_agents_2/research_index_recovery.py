"""Independently recover a rejected, tool-free index proposal. Keep the failed call occupied."""
import json
import sqlite3

from jsonschema import Draft202012Validator

from . import codex_completed_turn, completion_dispatch, provider_recovery
from .context_plan import remap_references
from .coverage_rereview import material_identity
from .design_rejection import _claims
from .errors import AA2Error
from .evidence import invocation_identity
from .model_selection import fixed_config, rejected_input
from .models import strict_schema
from .ordinary_managed_launch import require_controller_lock
from .provider_failure import completed_reconnect_candidate
from .response_fields import frozen_fields
from .review_completion import ReviewCompletionStopped, require_sources
from .review_materials import ReviewMaterials
from .util import digest
from .workspace import tree_hash

EVENT = "research.local_proposal_recovered"
STOP = "调研补全的重连、清理记录或本机最终答复无法相互印证。已保留原调用，未授权重发。"


def _require(ok):
    if not ok:
        raise ReviewCompletionStopped(STOP)


def _events(current, db, fact, pointer, cleanup):
    attempt = fact["attempt"]
    events = [(kind, time, json.loads(raw)) for kind, time, raw in db.execute(
        "SELECT kind,time,data FROM events WHERE run_id=? AND (kind LIKE 'agent.%' OR kind='review.materials_invalid') "
        "AND (json_extract(data,'$.attempt')=? OR json_extract(data,'$.operation')=?) ORDER BY seq",
        (current.run, attempt, current.operation))]
    _require(all(row["attempt"] == attempt for _, _, row in events))
    lifecycle = [(k, t, d) for k, t, d in events if k != "agent.output"]
    _require([k for k, _, _ in lifecycle] == ["agent.started", "agent.spawned", "agent.failure", "agent.finished"])
    (_, _, start), (_, begin, spawned), (_, _, failure), (_, end, finish) = lifecycle
    _require(all(start[k] == cleanup[k] for k in ("provider", "stage", "operation", "config_hash"))
             and spawned["pid"] == cleanup["supervisor_pid"]
             and failure == {"attempt": attempt, "operation": current.operation, "stage": current.stage, "artifact": pointer}
             and finish["failure_observation"] == pointer and finish["failure_observation_status"] == "saved"
             and finish["complete"] is True and finish["outcome"] == "error"
             and finish["diagnostic"] == "provider 正在重试或重连")
    # Only forced terminal/response/error observations establish order. Diagnostics
    # are sampled, so they cannot establish the absence of a refusal or a command.
    details = []
    for kind, when, row in events:
        if kind != "agent.output":
            continue
        _require(begin <= when <= end and row["stream"] in {"stdout", "stderr"})
        if row["stream"] == "stderr":
            _require(row["detail"] in {"provider 诊断输出", "provider 正在重试或重连", "provider 连接异常"})
        elif row["detail"] not in {"", "执行事件已返回", "模型事件已返回", "模型事件执行中"}:
            details.append(row["detail"])
    _require(details == ["会话已建立", "等待模型响应", *(["provider 报错"] * fact["error_count"]),
                         "响应内容已返回", "响应已返回，校验结果"])
    return start, begin, end, digest(events)


def inspect(current, db):
    """Check the exact failed physical request without opening an adapter or changing its state."""
    from .clarify_anchor_recovery import _native_refusal
    from .research_interruption import CHILD, STAGE, classification_operation

    engine, run, op = current.engine, current.run, current.operation
    store, access = engine.store, current.access
    _require(current.stage == STAGE and (op == CHILD or classification_operation(op))
             and access.mode == "read_only" and not access.lease and access.purpose == "metadata_correction"
             and access.candidate.run == run and access.input_seal == access.candidate.seal)
    observations = {}

    def get(key):
        return store.checkpoint_get_db(db, run, key)

    def observe(key):
        value = get(key)
        observations[key] = digest(value)
        return value

    cfg = engine.config.load()
    selected = engine.config.resolve_ordinary(STAGE, config=cfg)
    provider = selected["provider"]
    slot = "infra/" + op + "/" + provider
    claim = observe(slot)
    aid = claim["attempt"]
    prefix = provider_recovery._key(run, op)
    state, request, row, model = (observe(prefix + name) for name in ("state", "request", "attempts/0", "models/" + aid))
    _require(cfg.automation.enabled and get("control/cancel") in (None, False)
             and _claims(store, db, run, op) == {slot: claim} and claim == row["claim"] and not claim.get("retry_of")
             and state["attempt"] == aid and state["number"] == row["number"] == 0
             and state["request_id"] == digest([run, op]) and state["status"] == "blocked"
             and state["reason"] == "activity_or_conflict" and state["provider"] == provider
             and state["stage"] == STAGE and state["purpose"] == access.purpose
             and selected["kind"] == "codex" and model["settings"] == digest(fixed_config(cfg).model_dump(mode="json")))
    require_sources(store, db, run, current.authority)
    engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
    pointer = get("provider-failure/" + aid)
    failure = engine.artifacts.json(pointer)
    if ((failure.get("run_id"), failure.get("attempt"), failure.get("operation")) == (run, aid, op)
            and _native_refusal(failure)):
        raise ReviewCompletionStopped("调研补全记录了尚未解决的操作拒绝。已保留原调用，不会自动重试。")
    original, selection, identity = rejected_input(engine, db, get, STAGE, op, current.context, current.schema,
                                                   current.work, tree_hash(current.work))
    retained, fact = completion_dispatch.rejected_parent(store, engine.artifacts, db, observe, run=run, stage=STAGE,
        operation=op, provider=provider, selection=selection, attempt=current.attempt, identity=identity,
        role="read_only", phases=("terminal_validation",))
    ticket = completion_dispatch.codex_ticket(current, get, provider, selection)
    material = observe("materials/" + op)
    _require(selection == selected["fingerprint"] and digest(ticket.public_record()) == claim["owner"] == digest(row["ticket"])
             and row["access"] == access.model_dump() and row["material"] == material
             and not material["omitted_mandatory_content"] and material["capability"]["profile"] == selection
             and material["presentation"] == "conservative_self_contained"
             and material["input"]["hash"] == material["prompt_hash"]
             and request["sources"] == current.authority and request["guards"] == dict(ticket.guards)
             and request["review_sources"] == digest(ticket.review_sources)
             and request["delivery"] == provider_recovery._delivery(material)
             and request["logical"] == invocation_identity(STAGE, current.context, current.schema, current.work,
                                                           original, "sealed", selection)
             and all(request[k] == v for k, v in {
                 "operation": op, "role": "read_only", "stage": STAGE, "purpose": access.purpose, "provider": provider,
                 "kind": "codex", "producer": current.key, "reader": current.attempt, "selection": selection,
                 "schema": ticket.schema_hash, "request": ticket.request_hash, "access": ticket.access_hash}.items())
             and all(digest(get(k)) == v for k, v in ticket.guards if k != slot)
             and completed_reconnect_candidate(fact))
    manifest = material_identity(material, store, run, aid, ReviewMaterials.for_candidate(store, access.candidate, current.work))
    _require(pointer == retained["provider-failure/" + aid])
    started, begin, end, events = _events(current, db, fact, pointer, retained["provider-cleanup/" + aid])
    binding = fact.get("completion_binding")
    if "completion_evidence" in started:
        _require(started["completion_evidence"] == 1 and binding)
    else:
        _require(op == CHILD and "completion_binding" not in fact)
    usage, = db.execute("SELECT data FROM usage WHERE run_id=? AND provider=? AND attempt=?", (run, provider, aid))
    usage = json.loads(usage[0])
    presentation = observe("presentation/" + op + "/" + identity)
    _require(presentation["identity"] == identity)
    view = engine.artifacts.json(presentation["artifact"])
    fields = frozen_fields(current.schema, current.context, view.get("response_fields_version", 0))
    wire = fields.schema if fields else strict_schema(current.schema)
    schema_path = str(store.root / "attempts" / run / aid / "schema.json")
    _require(digest(wire) == material["schema_hash"] and material["review_inputs"]["files"][schema_path]["sha256"]
             == digest(json.dumps(wire, ensure_ascii=True, indent=2) + "\n"))
    raw, native = codex_completed_turn.read(current.work, begin, end, started, material["prompt_hash"], usage, binding)
    _require(Draft202012Validator(wire).is_valid(raw))
    value = fields.restore(raw) if fields and fields.active else raw
    proposal = current.schema.model_validate(remap_references(value, view["reference_map"], materials=view["payload"]))
    return proposal, {"version": 1, "attempt": aid, "native": native, "observations": observations,
                      "manifest": manifest, "events": events, "usage": digest(usage), "request": ticket.request_hash,
                      "owner": claim["owner"], "failure": pointer, "original_result_file_checked": binding is not None}


def _cached(current, key, record):
    store, run = current.engine.store, current.run
    with store.connect() as db:
        db.execute("BEGIN")
        def get(name):
            return store.checkpoint_get_db(db, run, name)

        receipts = db.execute("SELECT data FROM events WHERE run_id=? AND kind=? AND json_extract(data,'$.operation')=?",
                              (run, EVENT, current.operation)).fetchall()
        require_sources(store, db, run, current.authority)
        selected = current.engine.config.resolve_ordinary(current.stage)
        ticket = completion_dispatch.codex_ticket(current, get, selected["provider"], selected["fingerprint"])
        slot = "infra/" + current.operation + "/" + selected["provider"]
        _require(len(receipts) == 1 and json.loads(receipts[0][0])["receipt"] == digest(record)
                 and get(key) == record and get(current.key) == current.state
                 and record["owner"] == digest(ticket.public_record())
                 and all(digest(get(k)) == v for k, v in ticket.guards if k != slot)
                 and all(digest(get(k)) == v for k, v in record["observations"].items()))
        _, _, _, events = _events(current, db, current.engine.artifacts.json(record["failure"]), record["failure"],
                                  get("provider-cleanup/" + record["attempt"]))
        usage, = db.execute("SELECT data FROM usage WHERE run_id=? AND provider=? AND attempt=?",
                            (run, selected["provider"], record["attempt"]))
        _require(events == record["events"] and digest(json.loads(usage[0])) == record["usage"])
    result = current.schema.model_validate(current.engine.artifacts.json(record["proposal"]))
    return result, {**record["observations"], key: digest(record)}


def _recover(current, key):
    store, run, op = current.engine.store, current.run, current.operation
    require_controller_lock(store.root)
    with store.connect() as db:
        db.execute("BEGIN")
        proposal, proof = inspect(current, db)
    ref = current.engine.artifacts.put(proposal.model_dump(), "recovered_research_proposal")
    record = {**proof, "proposal": ref}

    def publish(db, _):
        require_controller_lock(store.root)
        _require(db.execute("SELECT 1 FROM runs WHERE id=? AND status='RUNNING' AND stage=?",
                            (run, current.stage)).fetchone()
                 and store.checkpoint_get_db(db, run, key) is None
                 and not db.execute("SELECT 1 FROM events WHERE run_id=? AND kind=? AND json_extract(data,'$.operation')=?",
                                    (run, EVENT, op)).fetchone()
                 and inspect(current, db) == (proposal, proof))
        return {}

    store.checkpoints(run, {key: record}, publication=publish,
                      event=(EVENT, {"operation": op, "receipt": digest(record)}))
    return _cached(current, key, record)


async def run_round(current):
    """A blocked call can supply local evidence, never a new launch."""
    store, run, op = current.engine.store, current.run, current.operation
    key = op + "/local-proposal"
    saved = store.get(run, key)

    def blocked():
        state = store.get(run, provider_recovery._key(run, op) + "state") or {}
        return state.get("status") == "blocked" and state.get("reason") == "activity_or_conflict"

    if saved is None and not blocked():
        try:
            return await completion_dispatch.run_round(current)
        except ReviewCompletionStopped:
            if not blocked():
                raise
    try:
        return _cached(current, key, saved) if saved is not None else _recover(current, key)
    except ReviewCompletionStopped:
        raise
    except (AA2Error, OSError, sqlite3.Error, TypeError, ValueError, AttributeError, KeyError, IndexError):
        raise ReviewCompletionStopped(STOP) from None
