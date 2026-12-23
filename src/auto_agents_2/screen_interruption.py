"""One confirmed successor to a failed reference screen inspection."""
import json
import os
import re
import sqlite3
from pathlib import Path

from .authoring import author_context, registered_author_schema
from .candidate_workspace import CandidateSpec
from .codex_review_failure import corroborate_screens
from .coverage_rereview import material_identity
from .errors import ProviderError, RecoveryStopped
from .evidence import invocation_identity
from .faults import StateConflict
from .interaction import external_retry_choices, question_binding
from .models import strict_schema
from .ordinary_managed_launch import require_controller_lock
from .prototype_interruption import inspect_writer
from .provider_failure import CODEX_ROUTING_TIMEOUT, routing_terminal
from .review_materials import ReviewMaterials
from .transports import CodexTransport
from .util import digest
from .writer_interruption import retired_records


def _require(condition):
    if not condition:
        raise RecoveryStopped("参考截图核对遇到 Codex 工作区路由故障。无法完整核实原调用、输入或清理记录，"
                              "已保留现场，未授权重试。", reason_code="screen_routing_unverified")


def _prompt(proof):
    terminal = proof["terminal"]
    symptom = "超时" if terminal["message"] == CODEX_ROUTING_TIMEOUT else "失败"
    extra = "本机记录中有一条未分类的启动诊断，出现在本次输入之前。" if terminal["unclassified_startup"] else ""
    return (f"核对参考截图时，Codex 工作区路由发现{symptom}。{extra}\n"
            "已核实本机记录仅有输入，没有模型答复或工具调用。原进程已退出，候选文件未改变。\n"
            "选择 y 会按原模型配置和权限，用已保存的截图重新请求一次，可能产生用量。选择 n 会保存进度并暂停。")


def _check_answer(question, proof):
    claim = proof["claim"]
    _require(question and not question["superseded"] and question["answer"] == "y"
             and question["run_id"] == claim["run"] and question["key"] == "provider/" + claim["operation"]
             and question["artifact_hash"] == digest(proof) and question["prompt"] == _prompt(proof)
             and question["interaction"] == external_retry_choices())


def _profile_defaults(selected):
    # The public selection identifies a named native profile, not its current settings.
    return CodexTransport().display_profile_settings(selected, os.environ)


def require_successor(router, get, owner, base):
    """A restart after archiving cannot transfer consent to different inputs or settings."""
    spec = owner["spec"]
    generation = spec["generation"]
    archive = get(f"{spec['operation']}/interrupted/{generation - 1}")
    _require(archive and archive.get("answer") and archive.get("question"))
    question = router.store.question(archive["question"])
    proof = {k: v for k, v in archive.items() if k not in {"answer", "question"}}
    _check_answer(question, proof)
    cfg = router.config.load()
    selected = router.config.resolve_ordinary("prototype", config=cfg)
    _require(archive["answer"] == question_binding(question)
             and archive["owner"] == {**owner, "spec": {**spec, "generation": generation - 1}}
             and archive["candidate"]["baseline_commit"] == base
             and archive["screen"] == digest(get(spec["operation"]))
             and get(archive["claim_key"]) == {**archive["claim"], "pending": False, "status": "interrupted"}
             and archive["revision"] == cfg.config_revision
             and archive["provider_cleanup"]["config_hash"] == selected["fingerprint"]
             and archive["defaults"] == _profile_defaults(selected))


def _inspect(engine, db, owner, base, writer_key, author, cleanup, artifact):
    store = engine.store
    spec = CandidateSpec.model_validate(owner["spec"])
    rid, op = spec.run, spec.operation
    screen = store.checkpoint_get_db(db, rid, op)
    context = author_context(spec, owner["request"])
    _require(spec.stage == "prototype" and spec.purpose == "visual_nomination"
             and re.fullmatch(r"ui_design/study/[0-9a-f]{64}(?:/[0-9a-f]{64}){0,2}/(?:more/)?screens", op)
             and spec.allowed_paths == ["design/prototypes/aa2-study/screens.md"]
             and screen and "review" not in screen and screen["request"] == owner["request"]
             and spec.contracts["visual_study"] == digest(screen["request"])
             and spec.contracts["authority"] == digest(owner["authority_sources"])
             and author["context"] == context and author["request"] == digest([owner["spec"], base, context, None]))
    schema = registered_author_schema(spec.stage, spec.purpose, spec)
    wire = strict_schema(schema)
    proof, fact = inspect_writer(engine, db, rid, op + "/owner", owner, writer_key, author, cleanup,
                                 artifact, digest([context, wire]), digest(wire), base=base, parent=None)
    work = Path(author["candidate"]["source"])
    cfg = engine.config.load()
    profile_hash = proof["provider_cleanup"]["config_hash"]
    identity = invocation_identity(spec.stage, context, schema, work, cfg, digest(author["candidate"]["seal"]),
                                 execution=digest(["ordinary-shared-transport-v1", fact["provider"], profile_hash]))
    operation, attempt = fact["operation"], fact["attempt"]
    presentation = store.checkpoint_get_db(db, rid, f"presentation/{operation}/{identity}")
    material = store.checkpoint_get_db(db, rid, "materials/" + operation)
    _require(identity == fact["input_identity"] and presentation and presentation["identity"] == identity
             and material and material["capability"]["profile"] == profile_hash
             and material["omitted_mandatory_content"] == [] and material["schema_hash"] == digest(wire)
             and material["input"]["hash"] == material["prompt_hash"])
    engine.artifacts.json(presentation["artifact"])
    manifest = material_identity(material, store, rid, attempt, ReviewMaterials(work.parent / "public-git"))
    images = dict.fromkeys(view["image"]["image_artifact"]["hash"]
                           for view in screen["request"]["reference_views"].values())
    _require(list(images) == [row["hash"] for row in material["materials"] if row["purpose"] == "image"])
    events = [(kind, when, json.loads(raw)) for kind, when, raw in db.execute(
        "SELECT kind,time,data FROM events WHERE run_id=? AND json_extract(data,'$.attempt')=? ORDER BY seq",
        (rid, attempt))]
    times = {kind: when for kind, when, _ in events}
    profile = next(row for kind, _, row in events if kind == "agent.started")
    outputs = [(when, row) for kind, when, row in events if kind == "agent.output"]
    details = [row["detail"] for _, row in outputs if row["detail"]]
    start, end = times["agent.spawned"], times["agent.finished"]
    _require("review.materials_invalid" not in times and times["agent.started"] <= start <= times["agent.failure"] <= end
             and details.count("会话已建立") == details.count("等待模型响应") == details.count("调用失败") == 1
             and details.count("provider 报错") == fact["error_count"] and details[-1] == "调用失败")
    selected = engine.config.resolve_ordinary(spec.stage, config=cfg)
    defaults = _profile_defaults(selected)
    _require(profile_hash == selected["fingerprint"]
             and defaults == {k: profile[k] for k in ("display_model", "display_effort") if k in profile}
             and all(profile[k] == selected[k] for k in ("model", "effort", "provider", "level")))
    terminal = corroborate_screens(fact, work, material, profile, start, end, outputs)
    return {**proof, "terminal": terminal, "revision": cfg.config_revision, "defaults": defaults, "events": digest(events),
            "screen": digest(screen), "manifest": manifest, "presentation": presentation}


async def recover(engine, owner, base):
    store = engine.store
    spec = owner["spec"]
    rid, op, generation = spec["run"], spec["operation"], spec["generation"]
    from .provider_recovery import pending
    if pending(store, rid, f"{op}/workspace/{generation}"):
        return owner
    key = "authoring/" + digest([op, generation])
    author = store.get(rid, key) or {}
    if author.get("status") != "dispatched":
        return owner
    cleanup = store.get(rid, "candidate-cleanup/" + author["attempt"]) or {}
    artifact = store.get(rid, "provider-failure/" + str(cleanup.get("transport_attempt")))
    if not artifact or not routing_terminal(engine.artifacts.json(artifact)):
        return owner
    controller = require_controller_lock(store.root)

    def inspect(db):
        try:
            return _inspect(engine, db, owner, base, key, author, cleanup, artifact)
        except (OSError, sqlite3.Error):
            raise RecoveryStopped("Codex 工作区路由故障后，无法读取本机调用记录或原始材料。"
                                  "请保留对应的 Codex 会话和项目目录，未授权重试。",
                                  reason_code="screen_routing_evidence_missing") from None
        except (RecoveryStopped, StateConflict, KeyError, ValueError, TypeError, IndexError):
            _require(False)

    with store.connect() as db:
        db.execute("BEGIN")
        proof = inspect(db)
    question_key = "provider/" + proof["claim"]["operation"]
    identity = digest(proof)
    _require(all(q["key"] == question_key and q["artifact_hash"] == identity for q in store.pending(rid)))
    receipt = {}
    choice = await engine._ask(rid, question_key, _prompt(proof), identity, external_retry_choices(), _receipt_out=receipt)
    question = receipt["question"]
    _require(choice == "retry")
    _check_answer(question, proof)
    archive = f"{op}/interrupted/{generation}"
    successor = {**owner, "spec": {**spec, "generation": generation + 1}}

    def publish(db, _):
        _require(require_controller_lock(store.root) == controller and inspect(db) == proof
                 and store.checkpoint_get_db(db, rid, archive) is None
                 and store.checkpoint_get_db(db, rid, "authoring/" + digest([op, generation + 1])) is None)
        saved = db.execute("SELECT * FROM questions WHERE id=? AND run_id=?", (question["id"], rid)).fetchone()
        _require(saved and store._question(saved) == question
                 and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                    (rid,)).fetchone())
        return retired_records(archive, {**proof, "answer": question_binding(question), "question": question["id"]})

    store.checkpoints(rid, {op + "/owner": successor}, publication=publish,
                      event=("study.routing_archived", {"operation": op, "successor": generation + 1}))
    return successor


async def generate(engine, owner, base):
    while True:
        spec = CandidateSpec.model_validate(owner["spec"])
        if spec.generation > 1:
            require_successor(engine, lambda key: engine.store.get(spec.run, key), owner, base)
        successor = await recover(engine, owner, base)
        if successor is not owner:
            owner = successor
            continue
        try:
            return await engine.authoring.generate(spec, base, owner["request"])
        except ProviderError:
            successor = await recover(engine, owner, base)
            if successor is owner:
                raise
            owner = successor
