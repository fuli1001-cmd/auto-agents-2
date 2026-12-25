"""A read-only child of one proven, cleanly rejected ordinary provider request."""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

from .errors import InvalidStructuredResponse, ProviderError
from .faults import StateConflict
from .model_selection import rejected_input
from .models import strict_schema
from .ordinary_coverage_recovery import _managed_rejection
from .provider_failure import (
    stderr_classification,
    verified_refresh_lines,
    verified_refresh_timeout,
    verified_routing_errors,
    verified_websocket_reconnect,
)
from .util import digest
from .workspace import tree_hash

_CURRENT = ContextVar("ordinary_completion_dispatch", default=None)
_PHASES = ("structured_response", "response_schema_validation")


UNRESOLVED_STDERR = "原审查的标准错误输出未能核实，自动补审已暂停。"


class UnverifiedDiagnostics(StateConflict):
    """A completed provider response still has unresolved native diagnostics."""


def _model_refresh_diagnostic(db, fact):
    if (fact.get("kind") != "codex" or fact.get("os_errno") is not None or fact.get("tool_errors_truncated") is not False
            or (fact.get("errors") != [] and not verified_routing_errors(fact))
            or fact.get("tool_errors") != [] or fact.get("terminal_failures") != []):
        return False
    if verified_refresh_lines(fact):
        return True
    if "stderr_timestamp" in fact:
        return verified_refresh_timeout(fact)
    if fact.get("stderr_classification") != "unclassified":
        return False
    reads = db.execute(
        "SELECT json_extract(data,'$.last_output') FROM events WHERE run_id=? AND kind='agent.output' "
        "AND json_extract(data,'$.attempt')=? AND json_extract(data,'$.stream')='stderr'",
        (fact["run_id"], fact["attempt"])).fetchall()
    return len(reads) == 1 and verified_refresh_timeout(fact, received=reads[0][0])


def _legacy_review_diagnostic(db, fact, failure):
    """Require a complete legacy stderr observation with no reported native failure."""
    stream = fact.get("streams", {}).get("stderr")
    if (fact.get("kind") != "codex" or fact.get("phase") != "structured_response"
            or any(k.startswith("stderr_") for k in fact)
            or fact.get("errors") != [] or fact.get("terminal_failures") != []
            or fact.get("tool_errors") != [] or fact.get("tool_errors_truncated") is not False
            or fact.get("os_errno") is not None or not isinstance(stream, dict)
            or type(stream.get("chunks")) is not int or stream["chunks"] < 1
            or type(stream.get("bytes")) is not int or stream["bytes"] < 1
            or not isinstance(stream.get("sha256"), str) or len(stream["sha256"]) != 64):
        return False
    # Progress events are sampled. Missing events cannot account for unobserved chunks.
    finished = db.execute(
        "SELECT json_extract(data,'$.diagnostic'), json_extract(data,'$.complete'), "
        "json_extract(data,'$.failure_observation.hash') FROM events WHERE run_id=? AND kind='agent.finished' "
        "AND json_extract(data,'$.attempt')=?", (fact["run_id"], fact["attempt"])).fetchall()
    if len(finished) != 1 or tuple(finished[0]) != ("invalid_structured_response", 1, failure["hash"]):
        return False
    events = db.execute(
        "SELECT json_extract(data,'$.detail') FROM events WHERE run_id=? AND kind='agent.output' "
        "AND json_extract(data,'$.attempt')=? AND json_extract(data,'$.stream')='stderr'",
        (fact["run_id"], fact["attempt"])).fetchall()
    return len(events) == stream["chunks"] and all(row[0] == "provider 诊断输出" for row in events)


def rejected_parent(store, artifacts, db, get, *, run, stage, operation, provider, selection, attempt, identity, role,
                    phases=_PHASES):
    """Verify ownership and completion only. This receipt cannot authorize a child call."""
    claim_key = "infra/" + operation + "/" + provider
    claim = get(claim_key) or {}
    invocation, result = "invocation/" + operation, "provider-result/" + operation
    if (get(invocation) is not None or get(result) is not None or not claim.get("attempt")
            or any(claim.get(k) != v for k, v in {
                "version": 1, "kind": "ordinary_shared_provider", "status": "reserved", "pending": True,
                "run": run, "stage": stage, "operation": operation, "role": role,
                "provider": provider, "logical_attempt": attempt}.items())):
        raise StateConflict("补审无法核对原调用的身份或结果。")
    rows = _managed_rejection(store, artifacts, db, get, claim, selection, identity,
                              reject_refusal=True, phases=phases)
    fact = artifacts.json(rows["provider-failure/" + claim["attempt"]])
    invalid_materials = db.execute(
        "SELECT 1 FROM events WHERE run_id=? AND kind='review.materials_invalid' "
        "AND json_extract(data,'$.attempt')=? LIMIT 1", (run, claim["attempt"])).fetchone()
    if invalid_materials is not None or fact.get("decoder_error_present") is not False:
        raise StateConflict("原调用含有未解决的错误，无法自动补审。")
    return {**rows, claim_key: claim, invocation: None, result: None}, fact


def rejected(store, artifacts, db, get, *, review_evidence=None, **kwargs):
    rows, fact = rejected_parent(store, artifacts, db, get, **kwargs)
    require_dispatch(db, fact, rows, kwargs["role"], review_evidence)
    return rows


def require_dispatch(db, fact, rows, role, review_evidence):
    key = "provider-failure/" + fact["attempt"]
    expected = ["controller." + fact["phase"]]
    if (role == "read_only" and review_evidence is not None and fact.get("stage") == "coverage_review"
            and verified_routing_errors(fact)):
        expected.append("error")
    elif fact.get("error_count") != 0 or fact.get("errors"):
        raise UnverifiedDiagnostics("原调用含有未解决的错误，无法自动补审。",
                                    evidence_refs=[key])
    streams = fact.get("streams", {})
    if ("stderr" in streams or "stderr" in (fact.get("error_sources") or ())
            or "stderr_classification" in fact):
        if set(streams) != {"stderr"} or fact.get("last_terminal") != {"event": "turn.completed"}:
            raise UnverifiedDiagnostics(UNRESOLVED_STDERR, evidence_refs=[key])
        classification = stderr_classification(fact.get("kind"), streams["stderr"])
        stdin_notice = fact.get("stderr_classification", classification) == classification == "codex_stdin_notice"
        if not stdin_notice and not (role == "read_only" and _model_refresh_diagnostic(db, fact)):
            failure = rows[key]
            if role != "read_only" or review_evidence is None or not _legacy_review_diagnostic(db, fact, failure):
                raise UnverifiedDiagnostics(UNRESOLVED_STDERR, evidence_refs=[key])
            review_evidence["legacy_stderr"] = failure
        expected.append("stderr")
    if fact.get("error_sources") != expected:
        raise StateConflict("原调用含有未解决的错误，无法自动补审。")


@dataclass(frozen=True)
class Round:
    engine: object
    run: str
    stage: str
    operation: str
    access: object
    context: dict
    schema: type
    key: str
    state: dict
    guards: dict
    authority: dict
    logical_attempt: str | None = None
    selection: str | None = None

    @property
    def work(self):
        return Path(self.access.candidate.source)

    @property
    def attempt(self):
        return self.logical_attempt or digest([self.operation, self.access.input_seal, self.key])


def codex_ticket(current, get, provider, selection):
    """Rebuild the original public read-only ticket with its pre-dispatch slots vacant."""
    from .ordinary_provider_ticket import OrdinaryTicket

    store, run, child = current.engine.store, current.run, current.operation
    slot = "infra/" + child + "/" + provider
    guards = {**current.guards, **current.state["observations"], current.key: digest(current.state)}
    for name in ("skills/policy", "control/cancel", "workspace-candidate/" + current.access.candidate.id):
        guards[name] = digest(get(name))
    guards.update(dict.fromkeys((slot, "invocation/" + child, "provider-result/" + child), digest(None)))
    wire = strict_schema(current.schema)
    return OrdinaryTicket(1, store.root, run, current.stage, child, "read_only", current.access.purpose,
        current.work, provider, "codex", selection, current.attempt,
        digest(current.access.model_dump()), digest(current.access.input_seal), digest(wire),
        digest([current.context, wire]), current.key, tuple(sorted(guards.items())), tuple(sorted(current.authority.items())))


def _require_reconnect_receipt(current, db, get, rows, fact):
    """Bind the discarded reply to its original ticket. Never reopen that attempt."""
    from .design_rejection import _claims

    store, run, child = current.engine.store, current.run, current.operation
    provider, attempt = fact["provider"], fact["attempt"]
    slot = "infra/" + child + "/" + provider
    claim = rows[slot]
    cleanup = rows["provider-cleanup/" + attempt]
    failure = rows["provider-failure/" + attempt]
    if (not verified_websocket_reconnect(fact) or current.access.mode != "read_only" or current.access.lease
            or _claims(store, db, run, child) != {slot: claim}):
        raise StateConflict("补审的重连记录无法核实。")
    ticket = codex_ticket(current, get, provider, cleanup["config_hash"])
    if claim.get("owner") != digest(ticket.public_record()):
        raise StateConflict("补审的原始派发依据已变化。")

    lifecycle = []
    errors, replied = 0, False
    for kind, data in db.execute(
        "SELECT kind,data FROM events WHERE run_id=? AND kind LIKE 'agent.%' AND "
        "(json_extract(data,'$.attempt')=? OR json_extract(data,'$.operation')=?) ORDER BY seq",
        (run, attempt, child)):
        row = json.loads(data)
        if row.get("attempt") != attempt:
            raise StateConflict("同一补审轮次存在其他调用。")
        if kind != "agent.output":
            lifecycle.append((kind, row))
        # Legacy observations lack the post-reconnect message flag. These stdout
        # events are emitted for every error and completed message, without sampling.
        elif row.get("stream") == "stdout" and row.get("detail") == "provider 报错":
            errors += 1
            replied = False
        elif row.get("stream") == "stdout" and row.get("detail") == "响应内容已返回":
            replied = True
    if (not replied or errors != fact["error_count"]
            or [kind for kind, _ in lifecycle] != ["agent.started", "agent.spawned", "agent.failure", "agent.finished"]):
        raise StateConflict("补审缺少唯一的派发与结束记录。")
    start, spawned, failed, end = (row for _, row in lifecycle)
    terminal = fact["phase"] == "terminal_validation"
    if (any(start.get(k) != cleanup[k] for k in ("operation", "stage", "provider", "config_hash"))
            or spawned.get("pid") != cleanup["supervisor_pid"]
            or failed != {"attempt": attempt, "stage": current.stage, "operation": child, "artifact": failure}
            or end.get("outcome") != "error" or end.get("complete") is not True
            or end.get("failure_observation") != failure or end.get("failure_observation_status") != "saved"
            or end.get("diagnostic") != ("provider 正在重试或重连" if terminal else "invalid_structured_response")):
        raise StateConflict("补审终态与清理回执不一致。")


def rejected_round(current, db, get, provider, source_hash):
    engine, access = current.engine, current.access
    _, selection, identity = rejected_input(engine, db, get, current.stage, current.operation, current.context,
                                            current.schema, current.work, source_hash)
    prototype = (current.stage == "review" and access.purpose == "prototype_review"
                 and "prototype_review_completion" in current.context)
    rows, fact = rejected_parent(engine.store, engine.artifacts, db, get, run=current.run, stage=current.stage,
        operation=current.operation, provider=provider, selection=selection, attempt=current.attempt, identity=identity,
        role="read_only", phases=(*_PHASES, "terminal_validation") if prototype else _PHASES)
    if fact["phase"] == "terminal_validation" or fact.get("error_count"):
        _require_reconnect_receipt(current, db, get, rows, fact)
    else:
        require_dispatch(db, fact, rows, "read_only", None)
    return rows


def registered(router, run, operation):
    current = _CURRENT.get()
    return current is not None and (current.engine.agent, current.run, current.operation) == (router, run, operation)


def owner(router, db, get, rows, stage, context, schema, work, run, operation, access):
    current = _CURRENT.get()
    if current is None:
        return None
    if (current.engine.agent is not router or (stage, context, schema, work, run, operation, access) !=
            (current.stage, current.context, current.schema, current.work, current.run, current.operation, current.access)
            or access.mode != "read_only" or access.lease or get(current.key) != current.state
            or current.state.get("stopped") or current.state.get("result") or not router.config.load().automation.enabled
            or router.config.resolve_ordinary(stage)["fingerprint"] != current.selection):
        raise StateConflict("补审派发已失去原登记的只读范围。")
    rows[current.key] = current.state
    for key, identity in {**current.guards, **current.state["observations"]}.items():
        value = get(key)
        if digest(value) != identity:
            raise StateConflict("补审引用的原调用或验收材料发生变化。")
        rows[key] = value
    return current.key, current.attempt, current.authority


def reserved_without_result(store, run, operation, provider):
    return store.get(run, "infra/" + operation + "/" + provider) is not None and not store.get(run, "invocation/" + operation)


@contextmanager
def receipt_boundary(store, run, operation, provider):
    from .review_completion import ReviewCompletionStopped
    try:
        yield
    except InvalidStructuredResponse:
        raise
    except (ProviderError, StateConflict) as exc:
        if not reserved_without_result(store, run, operation, provider):
            raise
        from .artifacts import ArtifactStore
        from .clarify_anchor_recovery import _native_refusal
        claim = store.get(run, "infra/" + operation + "/" + provider)
        attempt = claim.get("attempt") if isinstance(claim, dict) else None
        pointer = store.get(run, "provider-failure/" + attempt) if isinstance(attempt, str) else None
        reason = "尚未核实本轮调用的终态和清理回执。"
        if isinstance(pointer, dict) and pointer.get("kind") == "provider_failure":
            try:
                fact = ArtifactStore(store.root, store=store).json(pointer)
                if (fact["run_id"], fact["operation"], fact["attempt"]) == (run, operation, attempt):
                    if _native_refusal(fact):
                        reason = "本轮记录了尚未解决的原生拒绝。"
                    elif isinstance(exc, StateConflict) and exc.requirement.reason == UNRESOLVED_STDERR:
                        reason = UNRESOLVED_STDERR
                    elif fact["phase"] == "terminal_validation":
                        reason = "本轮在最终响应校验时被拒收，缺少可接纳的补审结果。"
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass  # An unavailable diagnostic cannot authorize another dispatch.
        raise ReviewCompletionStopped(
            reason + "进度已保存。请核对该轮的故障和清理记录，当前回执无法授权重新派发。") from exc


async def run_round(current):
    with receipt_boundary(current.engine.store, current.run, current.operation, current.engine.config.load().active_provider):
        return await _run_round(current)


async def _run_round(current):
    engine, run, stage, child = current.engine, current.run, current.stage, current.operation
    store, access = engine.store, current.access
    provider = engine.config.load().active_provider
    claim_key = "infra/" + child + "/" + provider
    invocation = "invocation/" + child
    result = None
    token = _CURRENT.set(replace(current, selection=engine.config.resolve_ordinary(stage)["fingerprint"]))
    try:
        from .provider_recovery import pending
        if not reserved_without_result(store, run, child, provider) or pending(store, run, child):
            try:
                result = await engine._invoke_once(stage, current.context, current.schema, current.work, run, child,
                                                  fresh=True, workspace_access=access, interactive_retry=False)
            except InvalidStructuredResponse:
                pass
    finally:
        _CURRENT.reset(token)
    with store.connect() as db:
        db.execute("BEGIN")
        def get(name):
            return store.checkpoint_get_db(db, run, name)
        if result is None:
            rows = rejected_round(current, db, get, provider, tree_hash(current.work))
        else:
            saved = get(invocation) or {}
            receipt = saved.get("provider_receipt") or {}
            transport = receipt.get("ordinary_transport") or {}
            if (saved.get("result") != result.model_dump() or not receipt.get("attempt")
                    or transport.get("logical_attempt") != current.attempt
                    or transport.get("request") != digest([current.context, strict_schema(current.schema)])
                    or transport.get("selection") != (get("provider-cleanup/" + receipt["attempt"]) or {}).get("config_hash")):
                raise StateConflict("补审缺少对应的受管调用回执。")
            rows = {name: get(name) for name in
                    (invocation, claim_key, "provider-result/" + child, "provider-cleanup/" + receipt["attempt"])}
    return result, {name: digest(value) for name, value in rows.items()}
