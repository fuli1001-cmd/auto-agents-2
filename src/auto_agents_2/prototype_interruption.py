"""One user-approved successor to a cleaned, unchanged Codex prototype writer."""
import json
import os
from pathlib import Path

from .authoring import author_context, registered_author_schema
from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
from .errors import RecoveryStopped
from .interaction import external_retry_choices, question_binding
from .models import strict_schema
from .ordinary_managed_launch import require_controller_lock
from .ordinary_provider_ticket import OrdinaryTicket, _bind_prototype_reentry_parent
from .provider_cleanup import require as require_cleanup
from .provider_failure import routing_timeout, verified_routing_timeout
from .review_authority import source_identity
from .util import digest

KEY = "prototype/pending"
SEQUENCE = "author-sequence/prototype"


def _require(condition):
    if not condition:
        raise RecoveryStopped("Codex 工作区路由发现超时。无法核实原请求、候选或清理记录，已保留原调用，未授权重试。",
                              reason_code="prototype_timeout_unverified")


def require_successor(engine, rid, pending):
    """A crash after publication cannot transfer the answer to a different request or profile."""
    retry = pending.get("timeout_retry")
    if not retry:
        return
    generation = pending["spec"]["generation"]
    _require(retry["archive"] == f"candidate/prototype-interrupted/{generation - 1}")
    saved = engine.store.get(rid, retry["archive"])
    _require(saved and saved["provider_cleanup"]["config_hash"] == retry["selection"]
             and engine.config.resolve_ordinary("prototype")["fingerprint"] == retry["selection"])
    question = engine.store.question(saved["question"])
    old = saved["owner"]
    _require(question and question["run_id"] == rid and question["answer"] == "y" and not question["superseded"]
             and question_binding(question) == saved["answer"]
             and question["artifact_hash"] == digest({k: v for k, v in saved.items() if k not in {"answer", "question"}})
             and pending == {**old, "spec": {**old["spec"], "generation": generation}, "timeout_retry": retry})


def _events(store, db, rid, claim, artifact):
    attempt, operation = claim["attempt"], claim["operation"]
    events = {}
    for kind, raw in db.execute(
            "SELECT kind,data FROM events WHERE run_id=? AND kind LIKE 'agent.%' AND "
            "(json_extract(data,'$.attempt')=? OR json_extract(data,'$.operation')=?) ORDER BY seq",
            (rid, attempt, operation)):
        row = json.loads(raw)
        _require(row.get("attempt") == attempt)
        if kind == "agent.output":
            _require(row.get("detail") in {"", "会话已建立", "等待模型响应", "执行事件已返回",
                                           "provider 诊断输出", "provider 报错", "调用失败"})
            continue
        _require(kind not in events)
        events[kind] = row
    _require(list(events) == ["agent.started", "agent.spawned", "agent.failure", "agent.finished"])
    start, end = events["agent.started"], events["agent.finished"]
    _require(events["agent.failure"] == {"attempt": attempt, "operation": operation,
                                         "stage": claim["stage"], "artifact": artifact}
             and end.get("outcome") == "error" and end.get("complete") is False
             and end.get("failure_observation_status") == "saved" and end["failure_observation"] == artifact)
    cleanup = require_cleanup(store, rid, start, db=db)
    _require(cleanup["outcome"] == "error" and cleanup["supervisor"] == claim["process_record"]
             and cleanup["supervisor_pid"] == events["agent.spawned"]["pid"]
             and not os.path.lexists(cleanup["supervisor"]))
    return cleanup


def _inspect(engine, db, rid, pending, writer_key, author, cleanup, artifact, request_hash, schema_hash):
    _require(engine.store.checkpoint_get_db(db, rid, SEQUENCE) == pending["spec"]["generation"])
    proof, fact = inspect_writer(engine, db, rid, KEY, pending, writer_key, author, cleanup, artifact,
                                 request_hash, schema_hash, base=pending["base"], parent=pending["parent"])
    _require(verified_routing_timeout(fact))
    return proof


def inspect_writer(engine, db, rid, owner_key, pending, writer_key, author, cleanup, artifact,
                   request_hash, schema_hash, *, base, parent):
    """Verify the original launch and both cleanups. The caller owns terminal eligibility."""
    store, candidates = engine.store, engine.authoring.candidates
    spec = pending["spec"]
    operation = f"{spec['operation']}/workspace/{spec['generation']}"
    cfg = engine.config.load()
    selected = engine.config.resolve_ordinary("prototype", config=cfg)
    provider = selected["provider"]
    prefix = f"infra/{operation}/"
    slot = prefix + provider

    def get(key):
        return store.checkpoint_get_db(db, rid, key)

    access = WorkspaceAccess.model_validate(author["access"])
    ref = access.candidate
    _require(selected["kind"] == "codex" and ref and ref.run == rid and access.mode == "candidate_write"
             and access.purpose == spec["purpose"] and ref.model_dump() == author["candidate"]
             and access.input_seal == ref.seal and author["status"] == "dispatched" and "metadata" not in author
             and spec["sensitive_paths"] == cfg.sensitive_paths and get(writer_key) == author
             and get(owner_key) == pending and not get("control/cancel")
             and not get("replanning/pending") and not get("recovery/active")
             and source_identity(lambda k: store._submitted_answers(db, rid)
                                 if k == "authority/submitted-answers" else get(k)) == pending["authority_sources"]
             and db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0] == "RUNNING"
             and store.checkpoint_keys_db(db, rid, prefix=prefix) == [slot])
    claim = get(slot)
    attempt = cleanup["transport_attempt"]
    _require(claim and attempt and all(claim.get(k) == v for k, v in {
        "version": 1, "kind": "ordinary_shared_provider", "status": "reserved", "pending": True, "role": "author",
        "run": rid, "stage": "prototype", "provider": provider, "operation": operation, "attempt": attempt,
        "logical_attempt": author["attempt"]}.items()))
    _require(get("provider-failure/" + attempt) == artifact and artifact["kind"] == "provider_failure"
             and get("candidate-cleanup/" + author["attempt"]) == cleanup
             and cleanup["version"] == 1 and cleanup["status"] == "cleaned" and cleanup["outcome"] == "error"
             and cleanup["attempt"] == author["attempt"] and cleanup["lease"] == access.lease
             and cleanup["supervisor"] == claim["process_record"])
    transport = _events(store, db, rid, claim, artifact)
    fact = engine.artifacts.json(artifact)
    _require(fact["run_id"] == rid and fact["attempt"] == attempt
             and transport["config_hash"] == selected["fingerprint"]
             and all(fact[k] == transport[k] == claim[k] for k in ("stage", "operation", "provider"))
             and fact["input_identity"] == transport["input_identity"]
             and get("candidate-invalid-metadata/" + access.lease) is None)
    candidate_key = candidates._key(ref.id)
    data = get(candidate_key)
    _require(data and data["status"] == "WRITING" and data["spec"] == spec and data["ref"] == ref.model_dump()
             and data["baseline_commit"] == base and data["parent"] == parent
             and data["input_seal"] == ref.seal and data["skill_policy_ref"] == get("skills/policy")
             and data["writer"] == {"lease": access.lease, "attempt": author["attempt"], "status": "reserved"})
    candidates.verify_seal(ref, ref.seal)
    if data["parent"]:
        parent = CandidateRef.model_validate(data["parent"])
        candidates.verify_seal(parent, parent.seal)
    # Reconstruct the public pre-launch digest only. The original reservation
    # stays occupied and the normal dispatch path never accepts this as a ticket.
    rows = {candidate_key: data, "skills/policy": get("skills/policy"), "control/cancel": get("control/cancel"),
            writer_key: author, owner_key: pending, slot: None}
    if data["parent"]:
        _bind_prototype_reentry_parent(db, get, rows, ref, data, candidates)
    for key in ("invocation/" + operation, "provider-result/" + operation, "candidate-dispatch/" + access.lease):
        _require(get(key) is None)
        rows[key] = None
    original = OrdinaryTicket(1, store.root, rid, "prototype", operation, "author", spec["purpose"], Path(ref.source),
        provider, selected["kind"], selected["fingerprint"], author["attempt"], digest(access.model_dump()),
        digest(ref.seal), schema_hash, request_hash, writer_key,
        tuple((key, digest(value)) for key, value in sorted(rows.items())), ())
    _require(digest(original.public_record()) == claim["owner"])
    return {"owner": pending, "author": author, "candidate": data, "claim_key": slot, "claim": claim,
            "cleanup": cleanup, "provider_cleanup": transport, "failure": artifact}, fact


async def recover(controller, rid, pending):
    engine, store = controller.engine, controller.store
    generation = pending["spec"]["generation"]
    from .provider_recovery import pending as pending_retry
    if pending_retry(store, rid, f"prototype/workspace/{generation}"):
        return pending
    key = "authoring/" + digest(["prototype", generation])
    author = store.get(rid, key) or {}
    if author.get("status") != "dispatched" or pending.get("version_initialization"):
        return pending
    cleanup = store.get(rid, "candidate-cleanup/" + author["attempt"]) or {}
    if cleanup.get("outcome") != "error" or not cleanup.get("transport_attempt"):
        return pending
    artifact = store.get(rid, "provider-failure/" + cleanup["transport_attempt"])
    if not artifact or not routing_timeout(engine.artifacts.json(artifact)):
        return pending
    spec = CandidateSpec.model_validate(pending["spec"])
    _require((spec.run, spec.stage, spec.operation, spec.purpose) == (rid, "prototype", "prototype", "prototype")
             and not pending.get("candidate") and not pending.get("document") and not pending.get("integrated")
             and author["context"] == author_context(spec, pending["request"])
             and author["request"] == digest([pending["spec"], pending["base"], author["context"], pending["parent"]]))
    access = WorkspaceAccess.model_validate(author["access"])
    ref = access.candidate
    data = controller.candidates.record(ref)
    controller.candidates.verify_seal(ref, ref.seal)
    op = f"prototype/workspace/{generation}"
    with source_identity_scope(ref, spec.sensitive_paths, data["placeholders"]):
        context, schema = engine._prepare_invocation_context("prototype", author["context"],
            registered_author_schema("prototype", "prototype", spec), Path(ref.source), rid, op, access)
    wire = strict_schema(schema)
    args = (rid, pending, key, author, cleanup, artifact, digest([context, wire]), digest(wire))
    with store.connect() as db:
        db.execute("BEGIN")
        original = _inspect(engine, db, *args)
    controller_id = require_controller_lock(store.root)
    identity = digest(original)
    question_key = "provider/" + op
    _require(all(q["key"] == question_key and q["artifact_hash"] == identity for q in store.pending(rid)))
    prompt = ("生成界面原型时，Codex 工作区路由发现超时，未取得模型回复。外部服务可能临时中断。\n"
              "已核实原进程退出，候选文件未改动。选择 y 会用原模型配置和原输入重新请求一次，可能产生用量。"
              "选择 n 会保存进度并暂停，可待服务恢复后续跑。")
    receipt = {}
    choice = await engine._ask(rid, question_key, prompt, identity, external_retry_choices(), _receipt_out=receipt)
    question = receipt["question"]
    _require(choice == "retry" and question["answer"] == "y" and question["prompt"] == prompt
             and question["interaction"] == external_retry_choices() and question["artifact_hash"] == identity)
    controller.require_inputs(rid, Path(pending["integration"]), pending)
    archive = f"candidate/prototype-interrupted/{generation}"
    successor = {**pending, "spec": {**pending["spec"], "generation": generation + 1},
                 "timeout_retry": {"archive": archive, "selection": original["provider_cleanup"]["config_hash"]}}

    def publish(db, _):
        _require(require_controller_lock(store.root) == controller_id and _inspect(engine, db, *args) == original
                 and store.checkpoint_get_db(db, rid, archive) is None
                 and store.checkpoint_get_db(db, rid, "authoring/" + digest(["prototype", generation + 1])) is None)
        saved = db.execute("SELECT * FROM questions WHERE id=? AND run_id=?", (question["id"], rid)).fetchone()
        _require(saved and store._question(saved) == question and not question["superseded"]
                 and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                    (rid,)).fetchone())
        data = original["candidate"]
        return {archive: {**original, "answer": question_binding(question), "question": question["id"]},
                controller.candidates._key(ref.id): {**data, "status": "INTERRUPTED", "cleanup": cleanup,
                    "writer": {**data["writer"], "status": "cleaned"}},
                original["claim_key"]: {**original["claim"], "pending": False, "status": "interrupted"}}

    store.checkpoints(rid, {KEY: successor, SEQUENCE: generation + 1}, publication=publish,
                      event=("prototype.timeout_archived", {"operation": op, "successor": generation + 1}))
    return successor
