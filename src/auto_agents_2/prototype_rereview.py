"""One explicitly confirmed read-only successor to a failed prototype review."""

from __future__ import annotations

import json
from pathlib import Path

from . import ordinary_provider_ticket as tickets
from .codex_review_failure import corroborate
from .coverage_rereview import _material_identity
from .errors import RecoveryStopped
from .evidence import invocation_identity
from .interaction import external_retry_choices, question_binding
from .models import ReviewResult, strict_schema
from .ordinary_managed_launch import require_controller_lock
from .prototype_interruption import _events
from .provider_failure import routing_timeout
from .util import digest

PROMPT = (
    "原型自动审查遇到 Codex 工作区路由超时，原进程已退出，未取得有效审查结论。\n"
    "已核对原型、浏览器报告和审查输入。选择 y 会使用原模型配置发起一次新的只读审查，可能产生用量。"
    "选择 n 会保存进度并暂停。"
)


def _require(condition):
    if not condition:
        raise RecoveryStopped("原型复审的原请求、候选、清理记录或确认信息不一致，已保留现场。",
                              reason_code="prototype_rereview_unverified")


def _slot(operation):
    return "prototype/route-failure/" + digest(operation)


def _claims(store, db, run, operation):
    prefix = f"infra/{operation}/"
    return [key for key in store.checkpoint_keys_db(db, run, prefix=prefix) if "/" not in key[len(prefix):]]


def _child(proof):
    return "prototype-review/reassess/" + digest(["prototype-rereview-v1", proof])


def _prompt(proof):
    if proof["terminal"].get("unclassified_startup"):
        return ("原调用有一条未分类的启动诊断。已独立核实对应 Codex 会话仅收到审查输入，"
                "没有模型答复或工具调用。\n" + PROMPT)
    return PROMPT


def _check_answer(question, run, proof):
    _require(question and question["run_id"] == run and question["key"] == "provider/" + proof["operation"]
             and not question["superseded"] and question["answer"] == "y"
             and question["interaction"] == external_retry_choices() and question["prompt"] == _prompt(proof)
             and question["artifact_hash"] == digest(proof))


def bind(router, get, rows, ref, operation, request_hash):
    """Bind a successor at the normal ticket boundary, including correction and completion."""
    pending = get("prototype/pending")
    original = tickets.prototype_review_operation(ref, pending)
    slot = _slot(original)
    record = rows[slot] = get(slot)
    _require(record and record.get("proof"))
    proof = record["proof"]
    _require(proof["operation"] == original and operation == _child(proof)
             and request_hash == proof["request"] and proof["candidate"] == ref.id
             and proof["revision"] == router.config.load().config_revision
             and proof["selection"] == router.config.resolve_ordinary("review")["fingerprint"])
    question = router.store.question(record["question"])
    _check_answer(question, ref.run, proof)
    _require(question_binding(question) == record["answer"])
    for key, fingerprint in proof["guards"].items():
        row = rows[key] = get(key)
        if key == proof["claim_key"]:
            _require(row == {**proof["claim"], "pending": False, "status": "interrupted"})
        else:
            _require(digest(row) == fingerprint)


def _inspect(engine, db, access, context, schema, operation, claim_key):
    """Reconstruct the original ticket and prove a failed turn without consuming its slot."""
    store = engine.store
    ref = access.candidate
    run = ref.run
    work = Path(ref.source)
    cfg = engine.config.load()
    selected = engine.config.resolve_ordinary("review", config=cfg)
    provider = selected["provider"]

    def get(key):
        return store.checkpoint_get_db(db, run, key)

    claim = get(claim_key)
    _require(selected["kind"] == "codex" and _claims(store, db, run, operation) == [claim_key]
             and claim_key == f"infra/{operation}/{provider}"
             and claim and claim.get("status") == "reserved" and claim.get("pending") is True
             and claim.get("version") == 1 and claim.get("kind") == "ordinary_shared_provider"
             and claim.get("role") == "read_only" and claim["stage"] == "review"
             and (claim["run"], claim["operation"], claim["provider"]) == (run, operation, provider)
             and not get("control/cancel") and not get("recovery/active") and not get("replanning/pending"))
    attempt = claim["attempt"]
    candidates = engine.authoring.candidates
    candidate_key = candidates._key(ref.id)
    data = get(candidate_key)
    _require(data["ref"] == ref.model_dump() and data["spec"]["sensitive_paths"] == cfg.sensitive_paths)
    candidates.verify_seal(ref, ref.seal)
    wire = strict_schema(schema)
    request_hash = digest([context, wire])
    guards = {candidate_key: data, "skills/policy": get("skills/policy"), "control/cancel": None}
    producer, logical = tickets._prototype_review_owner(engine.agent, get, guards, context, schema,
                                                         operation, access, data, request_hash)
    if data.get("parent") and not guards[producer].get("scope_reassessment"):
        tickets._bind_prototype_reentry_parent(db, get, guards, ref, data, candidates)
    _require(logical == claim["logical_attempt"])
    for key in (f"invocation/{operation}", f"provider-result/{operation}"):
        _require(get(key) is None)
        guards[key] = None
    guards[claim_key] = None
    sources = tickets._review_sources(store, db, run, get)
    _require(dict(sources) == guards[producer]["authority_sources"])
    ticket = tickets.OrdinaryTicket(1, store.root, run, "review", operation, "read_only", "prototype_review",
        work, provider, "codex", selected["fingerprint"], logical, digest(access.model_dump()), digest(ref.seal),
        digest(wire), request_hash, producer, tuple((key, digest(value)) for key, value in sorted(guards.items())), sources)
    _require(digest(ticket.public_record()) == claim["owner"])
    identity = invocation_identity("review", context, schema, work, cfg,
        execution=digest(["ordinary-shared-transport-v1", provider, selected["fingerprint"]]))
    failure_key = "provider-failure/" + attempt
    pointer = guards[failure_key] = get(failure_key)
    _require(pointer and pointer["kind"] == "provider_failure")
    fact = engine.artifacts.json(pointer)
    cleanup = _events(store, db, run, claim, pointer)
    guards["provider-cleanup/" + attempt] = cleanup
    _require(cleanup["config_hash"] == selected["fingerprint"] and cleanup["input_identity"] == identity
             and all(fact[k] == claim[k] for k in ("stage", "operation", "provider", "attempt"))
             and fact["run_id"] == run and fact["input_identity"] == identity)
    events = [(kind, when, json.loads(raw)) for kind, when, raw in db.execute(
        "SELECT kind,time,data FROM events WHERE run_id=? AND json_extract(data,'$.attempt')=? ORDER BY seq",
        (run, attempt))]
    _require(not any(kind == "review.materials_invalid" for kind, _, _ in events))
    times = {kind: when for kind, when, _ in events}
    profile = next(row for kind, _, row in events if kind == "agent.started")
    outputs = [(when, row) for kind, when, row in events if kind == "agent.output"]
    start, end = times["agent.spawned"], times["agent.finished"]
    details = [row["detail"] for _, row in outputs if row["detail"]]
    _require(times["agent.started"] <= start <= times["agent.failure"] <= end
             and details.count("provider 报错") == fact["error_count"]
             and details.count("会话已建立") <= 1 and details.count("等待模型响应") <= 1
             and details.count("调用失败") == 1)
    presentation_key = f"presentation/{operation}/{identity}"
    presentation = guards[presentation_key] = get(presentation_key)
    _require(presentation and presentation["identity"] == identity)
    engine.artifacts.json(presentation["artifact"])
    material_key = "materials/" + operation
    material = guards[material_key] = get(material_key)
    _require(material and material["capability"]["profile"] == selected["fingerprint"]
             and material["omitted_mandatory_content"] == [])
    manifest = _material_identity(material, store, run, attempt, work, ref)
    terminal = corroborate(fact, work, material, profile, start, end, outputs)
    return {"version": 1, "operation": operation, "candidate": ref.id, "request": request_hash,
            "selection": selected["fingerprint"], "revision": cfg.config_revision,
            "claim_key": claim_key, "claim": claim,
            "failure": pointer, "terminal": terminal, "manifest": manifest, "events": digest(events),
            "guards": {k: digest(v) for k, v in guards.items()}}


async def operation_for(controller, pending, raw, access):
    engine, store = controller.engine, controller.store
    ref = access.candidate
    run, work = ref.run, Path(ref.source)
    operation = tickets.prototype_review_operation(ref, pending)
    slot = _slot(operation)
    record = store.get(run, slot)
    from .provider_recovery import pending as pending_retry
    if not record and pending_retry(store, run, operation):
        return operation
    if not record and (store.get(run, "invocation/" + operation) or store.get(run, "provider-result/" + operation)):
        return operation
    with store.connect() as db:
        claims = _claims(store, db, run, operation)
    if not record and not claims:
        return operation
    if not record:
        _require(len(claims) == 1)
        claim = store.get(run, claims[0]) or {}
        pointer = store.get(run, "provider-failure/" + str(claim.get("attempt")))
        if not pointer or not routing_timeout(engine.artifacts.json(pointer)):
            return operation
    context, schema = engine._prepare_invocation_context("review", raw, ReviewResult, work, run, operation, access)
    if record:
        child = _child(record["proof"])
        with store.connect() as db:
            bind(engine.agent, lambda key: store.checkpoint_get_db(db, run, key), {}, ref, child,
                 digest([context, strict_schema(schema)]))
        return child
    owner = require_controller_lock(store.root)
    with tickets.prototype_review_source(store, ref, pending, raw, operation=operation):
        tickets.bind_prototype_review_wire(store, "review", run, operation, access, raw, context, schema)
        with store.connect() as db:
            db.execute("BEGIN")
            proof = _inspect(engine, db, access, context, schema, operation, claims[0])
        identity = digest(proof)
        question_key = "provider/" + operation
        _require(all(q["key"] == question_key and q["artifact_hash"] == identity for q in store.pending(run)))
        receipt = {}
        result = await engine._ask(run, question_key, _prompt(proof), identity, external_retry_choices(),
                                   _receipt_out=receipt)
        question = receipt["question"]
        _require(result == "retry")
        _check_answer(question, run, proof)
        controller.require_inputs(run, Path(pending["integration"]), pending)
        child = _child(proof)

        def publish(db, _):
            _require(require_controller_lock(store.root) == owner
                     and db.execute("SELECT status FROM runs WHERE id=?", (run,)).fetchone()[0] == "RUNNING"
                     and _inspect(engine, db, access, context, schema, operation, claims[0]) == proof
                     and store.checkpoint_get_db(db, run, slot) is None)
            saved = db.execute("SELECT * FROM questions WHERE id=? AND run_id=?", (question["id"], run)).fetchone()
            _require(saved and store._question(saved) == question
                     and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                        (run,)).fetchone())
            _require(not store.checkpoint_keys_db(db, run, prefix="infra/" + child + "/")
                     and all(store.checkpoint_get_db(db, run, p + child) is None
                             for p in ("invocation/", "provider-result/")))
            return {slot: {"proof": proof, "question": question["id"], "answer": question_binding(question)},
                    claims[0]: {**proof["claim"], "pending": False, "status": "interrupted"}}

        store.checkpoints(run, {}, publication=publish,
                          event=("prototype.rereview_authorized", {"original": operation, "successor": child}))
        return child
