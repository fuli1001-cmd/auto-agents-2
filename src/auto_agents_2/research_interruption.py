"""Recover the missing index of an interrupted first report without running its writer again."""
import json
import re
from pathlib import Path

from pydantic import Field

from . import (
    codex_research_draft,
    completion_dispatch,
    provider_recovery,
    research_operations,
    research_report,
)
from . import research_acquisition as acquisition
from .authoring import registered_author_schema
from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
from .evidence import invocation_identity
from .faults import StateConflict
from .model_selection import fixed_config, rejected_input
from .models import DocumentMetadata, Record, strict_schema
from .ordinary_managed_launch import require_controller_lock
from .research_capture_resume import PENDING, SEQUENCE
from .research_contract import research_source_url_error
from .research_replacement import CURRENT as REPLACEMENT
from .review_completion import require_sources
from .safe_files import read_regular
from .util import digest
from .workspace import file_digest, git, tree_hash
from .writer_interruption import writer_records

STAGE = "provider_research"
WRITER = STAGE + "/workspace/1"
AUTHOR = "authoring/" + digest([STAGE, 1])
KEY = "research-interruption/v1/1"
CHILD = KEY + "/metadata"
GAPS = KEY + "/classification"
REPORT = research_report.PATH
UNVERIFIED = "首次调研中断，无法核实原请求、草稿或进程清理记录。已保留现场，未重新派发编写任务。"
INCOMPLETE = "调研草稿的只读补全仍有疑问或缺少有效来源、核对清单。已保留草稿和补全记录，未重新派发。"


class Claim(Record):
    link: int = Field(ge=1)
    claim: str = Field(min_length=1)
    version: str
    validation: str


class Index(Record):
    summary: str = Field(min_length=1)
    questions: list[str]
    sources: list[Claim]


class ScopedIndex(Index):
    research_operations: research_operations.ResearchChecklist


def classification_operation(operation):
    return re.fullmatch(re.escape(GAPS) + r"/round/[1-9][0-9]*", operation) is not None


def _require(ok, reason=UNVERIFIED):
    if not ok:
        raise StateConflict(reason, phase=STAGE)


def _links(report):
    # A bare endpoint in prose is not a document citation.
    return list(dict.fromkeys(re.findall(r"\]\((https?://[^\s<>()]+)\)", report)))


def _clauses(pending):
    return {f"c{i}": key for i, key in enumerate(sorted(research_operations.checked_scope(pending)), 1)}


def _scope(engine, db, rid, integration, owner):
    store = engine.store
    status, stage, data = db.execute("SELECT status,stage,data FROM runs WHERE id=?", (rid,)).fetchone()
    _require(stage == STAGE and status in {"RUNNING", "PAUSED"} and json.loads(data)["replans"] == 0
             and integration == store.root / "worktrees" / rid / "integration"
             and owner["integration"] == str(integration) and git(integration, "rev-parse", "HEAD") == owner["base"]
             and tree_hash(integration) == owner["baseline_hash"] and not db.execute(
                 "SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0", (rid,)).fetchone())
    require_sources(store, db, rid, owner["authority_sources"])


def _selection(engine, proof):
    cfg = engine.config.load()
    selected = engine.config.resolve_ordinary(STAGE, config=cfg)
    _require(cfg.automation.enabled and selected["kind"] == "codex"
             and selected["fingerprint"] == proof["selection"]
             and digest(fixed_config(cfg).model_dump(mode="json")) == proof["settings"]
             and file_digest(Path(selected["binary"])) == proof["binary"])
    return selected


def inspect(engine, db, rid, integration, pending):
    """Read-only inspection, repeated inside the transaction that seals the draft."""
    store, candidates = engine.store, engine.authoring.candidates
    guards = {}

    def get(key):
        value = store.checkpoint_get_db(db, rid, key)
        guards[key] = digest(value)
        return value

    _scope(engine, db, rid, integration, pending)
    spec = CandidateSpec.model_validate(pending["spec"])
    _require(spec.run == rid and spec.operation == spec.stage == STAGE and spec.purpose == "research"
             and spec.generation == get(SEQUENCE) == 1 and pending["output_protocol"] == spec.protocol
             and spec.allowed_paths == spec.generated_paths == [REPORT] and not spec.repair_basis
             and spec.contracts.get(research_report.FLOW) == research_report.CURRENT
             and spec.contracts["authority"] == digest(pending["authority_sources"])
             and spec.sensitive_paths == engine.config.load().sensitive_paths
             and pending["parent"] is None and not pending["followup"] and get(PENDING) == pending
             and not any(k in pending for k in ("phase", "candidate", "document", "integrated", "retrieved"))
             and get("authority/accepted/clarify") and get("clarify") == pending["request"]["specification"]
             and not get("control/cancel") and all(get(k) is None for k in (
                 STAGE, "authority/accepted/" + STAGE, "recovery/active", "replanning/pending", REPLACEMENT,
                 acquisition.CURRENT, acquisition.HARD, acquisition.WAIT, "authoring/" + digest([STAGE, 2]))))
    author = get(AUTHOR)
    cleanup = get("candidate-cleanup/" + author["attempt"])
    _require(cleanup["outcome"] == "interrupted" and "clean_interruption" not in cleanup)
    evidence, started, times, output = writer_records(
        engine, db, get, spec, pending, author, cleanup, base=pending["base"], parent=None)
    _require(("draft_evidence" in started) == ("draft_session" in cleanup))
    claim, fact = evidence["claim"], evidence["provider_cleanup"]
    attempt = claim["attempt"]
    prefix = provider_recovery._key(rid, WRITER)
    request, row, state = (get(prefix + name) for name in ("request", "attempts/0", "state"))
    ticket, material = row["ticket"], row["material"]
    model = get(prefix + "models/" + attempt)
    access = WorkspaceAccess.model_validate(author["access"])
    ref, data = access.candidate, evidence["candidate"]
    work = Path(ref.source)
    binding = {"selection": ticket["selection"], "settings": model["settings"],
               "binary": material["capability"]["binary"]}
    selected = _selection(engine, binding)
    _require(state["request_id"] == digest([rid, WRITER]) and state["stage"] == request["stage"] == STAGE
             and state["purpose"] == request["purpose"] == "research"
             and state["provider"] == request["provider"] == selected["provider"]
             and request["operation"] == WRITER and request["kind"] == "codex" and request["role"] == "author"
             and request["producer"] == AUTHOR and ticket["state"] == str(store.root)
             and state["status"] == "reconciling" and state["reason"] == "interrupted" and state["attempt"] == attempt
             and state["number"] == row["number"] == 0 and not claim.get("retry_of") and row["claim"] == claim
             and claim["owner"] == digest(ticket) and ticket["run"] == rid and ticket["operation"] == WRITER
             and ticket["role"] == "author" and ticket["producer"] == AUTHOR and ticket["logical_attempt"] == author["attempt"]
             and ticket["stage"] == STAGE and ticket["purpose"] == "research" and ticket["workspace"] == str(work)
             and ticket["provider"] == selected["provider"] and ticket["kind"] == selected["kind"] == "codex"
             and ticket["selection"] == request["selection"] == fact["config_hash"] == selected["fingerprint"]
             and request["delivery"] == provider_recovery._delivery(material)
             and request["sources"] == pending["authority_sources"] == dict(ticket["review_sources"])
             and row["access"] == author["access"] and ticket["access_hash"] == digest(row["access"])
             and ticket["source_seal"] == digest(ref.seal) and material == get("materials/" + WRITER)
             and get(candidates._key(ref.id)) == data and REPORT not in engine.artifacts.json(ref.seal)["entries"]
             and not db.execute("SELECT 1 FROM events WHERE run_id=? AND kind='review.materials_invalid' "
                                "AND json_extract(data,'$.attempt')=?", (rid, attempt)).fetchone())
    for key, fingerprint in ticket["guards"]:
        _require((digest(None) if key == evidence["claim_key"] else digest(get(key))) == fingerprint)
    schema = registered_author_schema(STAGE, spec.purpose, spec)
    with source_identity_scope(ref, spec.sensitive_paths, data["placeholders"]):
        context, schema = engine._prepare_invocation_context(STAGE, author["context"], schema, work, rid, WRITER, access)
        original, selection, identity = rejected_input(engine, db, get, STAGE, WRITER, context, schema, work,
                                                       digest(ref.seal))
    wire = strict_schema(schema)
    _require(request["logical"] == invocation_identity(STAGE, context, schema, work, original, "sealed", selection)
             and identity == fact["input_identity"] and digest(wire) == ticket["schema_hash"] == request["schema"]
             and digest([context, wire]) == ticket["request_hash"] == request["request"])
    tree = candidates.unaccepted_document_hash(ref, data, REPORT)
    report = read_regular(work / REPORT, 8 * 1024 * 1024).decode("utf-8")
    links = _links(report)
    _require(links and not research_source_url_error({"sources": [{"url": link} for link in links]}))
    _require(all(stream == "stdout" and detail in {
        "", "会话已建立", "等待模型响应", "响应内容已返回", "模型事件执行中", "模型事件已返回",
        "搜索执行中", "搜索已返回", "执行事件执行中", "执行事件已返回", "provider 报错"}
        or stream == "stderr" and detail in {"provider 诊断输出", "provider 认证或权限异常", "provider 正在重试或重连",
                                            "provider 连接异常", "provider 限流或容量不足"}
        for stream, detail in output))
    native = codex_research_draft.corroborate(work, REPORT, report, links, started, times, output,
                                             material["prompt_hash"], cleanup.get("draft_session"))
    return {"version": 1, "attempt": attempt, "controller": claim["controller"]["epoch"], "guards": guards,
            **binding, "native": native, "tree": tree, "report": digest(report),
            "events": digest([started, times, output]), "diagnostics": {
                "errors": output.count(("stdout", "provider 报错")),
                "stderr": sum(stream == "stderr" for stream, _ in output),
                "auth_hint": ("stderr", "provider 认证或权限异常") in output}}


def _seal(engine, rid, integration, pending, author, cleanup):
    store, candidates = engine.store, engine.authoring.candidates
    controller = require_controller_lock(store.root)
    with store.connect() as db:
        db.execute("BEGIN")
        proof = inspect(engine, db, rid, integration, pending)
    _require(controller["epoch"] != proof["controller"])
    access = WorkspaceAccess.model_validate(author["access"])
    ref, sealed = candidates.interrupted_document_seal(access, cleanup, proof["tree"])
    _require(engine.artifacts.json(ref.seal)["entries"][REPORT]["hash"] == proof["report"])
    key = candidates._key(ref.id)
    state = {"proof": proof, "candidate": ref.model_dump(), "sealed": digest(sealed), "observations": {}}

    def publish(db, _):
        _require(require_controller_lock(store.root)["epoch"] != proof["controller"]
                 and db.execute("SELECT 1 FROM runs WHERE id=? AND status='RUNNING'", (rid,)).fetchone()
                 and store.checkpoint_get_db(db, rid, KEY) is None
                 and inspect(engine, db, rid, integration, pending) == proof)
        return {}

    store.checkpoints(rid, {key: sealed, KEY: state}, publication=publish,
                      event=("research.interrupted_draft_sealed", _seal_event(state)))
    return state


def _seal_event(state):
    proof = state["proof"]
    return {"attempt": proof["attempt"], "report": proof["report"],
            "diagnostics": proof["diagnostics"], "binding": digest(state)}


def _request(engine, rid, pending, ref, report, access):
    links = _links(report)
    scope = research_operations.checked_scope(pending)
    context = {"specification": pending["request"]["specification"],
               "workspace_metadata_correction": {
                   "candidate_seal": ref.seal, "report_path": REPORT, "draft": report,
                   "links": {str(i): link for i, link in enumerate(links, 1)},
                   "instruction": (
                       "Index the supplied unverified draft only. The writer was interrupted and has no final answer. "
                       "Read the accepted specification. Do not search, open URLs, run commands or edit files. "
                       "For each independently checkable claim select the one-based link number of the cited "
                       "official document. Repeat a link for separate claims. Keep uncertainty and validation gaps "
                       "explicit. Put unresolved questions or missing essential information in questions. "
                       "The controller will collect the sources and obtain independent review afterwards.")}}
    if scope:
        context[research_operations.SCOPE] = {alias: scope[key] for alias, key in _clauses(pending).items()}
        context["workspace_metadata_correction"]["checklist"] = (
            "Index every operation. Cover every research_operation_scope key using only its short key (c1, c2, ...) "
            "in clause_ids or non_operation_clauses[].clause_id. Use stable lowercase operation IDs, and one-based "
            "positions in your sources array (not link numbers) for citations. "
            "Give the relevant field or heading. Identify unknowns and inapplicable dimensions explicitly.")
    context, schema = engine._prepare_invocation_context(
        STAGE, context, ScopedIndex if scope else Index, Path(ref.source), rid, CHILD, access)
    context["controller_research_output"] = {"mode": "read_only_metadata", "report_path": REPORT}
    return context, schema


def _document(pending, index, report, document_ref, *, for_classification=False):
    links = _links(report)
    _require(index and index.summary.strip() and (for_classification or not index.questions) and index.sources
             and all(1 <= row.link <= len(links) and row.claim.strip() for row in index.sources), INCOMPLETE)
    sources = [{**row.model_dump(exclude={"link"}), "url": links[row.link - 1]} for row in index.sources]
    proposal = index.model_dump()
    schema = DocumentMetadata
    if clauses := _clauses(pending):
        schema = research_operations.ResearchOperationsMetadata
        checklist = proposal["research_operations"]
        for operation in checklist["operations"]:
            _require(all(alias in clauses for alias in operation["clause_ids"]), INCOMPLETE)
            operation["clause_ids"] = [clauses[alias] for alias in operation["clause_ids"]]
        for row in checklist["non_operation_clauses"]:
            _require(row["clause_id"] in clauses, INCOMPLETE)
            row["clause_id"] = clauses[row["clause_id"]]
    document = schema.model_validate({**proposal, "sources": sources,
        "output_protocol": "workspace-files-v1", "document_refs": [document_ref]}).model_dump()
    _require(not research_source_url_error(document)
             and not research_operations.preflight({**pending, "document": document}), INCOMPLETE)
    return document


async def _complete(engine, rid, integration, pending, state):
    from . import research_gaps, research_index_recovery

    store, candidates = engine.store, engine.authoring.candidates
    ref = CandidateRef.model_validate(state["candidate"])
    proof = state["proof"]
    guards = {**proof["guards"], candidates._key(ref.id): state["sealed"]}
    data = candidates.record(ref)

    def check(db, extra):
        _scope(engine, db, rid, integration, pending)
        _selection(engine, proof)
        receipts = db.execute("SELECT data FROM events WHERE run_id=? AND kind='research.interrupted_draft_sealed' "
                              "LIMIT 2", (rid,)).fetchall()
        _require(require_controller_lock(store.root)["epoch"] != proof["controller"]
                 and db.execute("SELECT 1 FROM runs WHERE id=? AND status='RUNNING'", (rid,)).fetchone()
                 and len(receipts) == 1 and json.loads(receipts[0][0]) == _seal_event(state)
                 and store.checkpoint_get_db(db, rid, KEY) == state and not state.get("result")
                 and all(digest(store.checkpoint_get_db(db, rid, key)) == sha
                         for key, sha in {**guards, **extra}.items()))
        candidates.verify_seal(ref, ref.seal)

    with store.connect() as db:
        db.execute("BEGIN")
        check(db, {})
    document_ref = candidates.document(ref, REPORT).model_dump()
    _require(document_ref["object"]["hash"] == proof["report"] and data["status"] == "AUTHOR_SEALED")
    report = engine.authority.document_text(document_ref)
    access = WorkspaceAccess(mode="read_only", purpose="metadata_correction", candidate=ref, input_seal=ref.seal)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        context, schema = _request(engine, rid, pending, ref, report, access)
        index, observations = await research_index_recovery.run_round(completion_dispatch.Round(
            engine, rid, STAGE, CHILD, access, context, schema, KEY, state, guards, pending["authority_sources"]))
        document = _document(pending, index, report, document_ref, for_classification=True)
        if document["questions"]:
            document, decisions = await research_gaps.classify_index(
                engine, rid, access, pending, document, report, {**guards, **observations, KEY: digest(state)})
            observations.update(decisions)
    completed = {**state, "observations": observations, "result": digest(document)}
    updated = {**pending, "candidate": state["candidate"], "phase": "sealed", "document": document,
               "interrupted_draft": digest(completed)}

    def publish(db, _):
        check(db, observations)
        return {}

    store.checkpoints(rid, {KEY: completed, PENDING: updated}, publication=publish,
                      event=("research.draft_indexed", {"attempt": proof["attempt"], "operation": CHILD}))
    return updated


async def resume(engine, rid, integration, pending):
    if pending.get("spec", {}).get("generation") != 1 or pending.get("integrated"):
        return pending
    store = engine.store
    state = store.get(rid, KEY)
    if pending.get("document"):
        if state is not None or "interrupted_draft" in pending:
            original = research_report.collection_document(engine.artifacts, pending)
            _require(state and digest(state) == pending.get("interrupted_draft")
                     and state.get("result") == digest(original) and state["observations"]
                     and all(digest(store.get(rid, k)) == v for k, v in state["observations"].items()))
        return pending
    author = store.get(rid, AUTHOR) or {}
    cleanup = store.get(rid, "candidate-cleanup/" + str(author.get("attempt"))) or {}
    if state is None and cleanup.get("outcome") != "interrupted":
        return pending
    _require(engine.config.load().automation.enabled)
    if state is None:
        try:
            state = _seal(engine, rid, integration, pending, author, cleanup)
        except (KeyError, TypeError, ValueError, OSError, AttributeError):
            raise StateConflict(UNVERIFIED, phase=STAGE) from None
    return await _complete(engine, rid, integration, pending, state)
