"""A read-only child of one proven, cleanly rejected ordinary provider request."""
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .errors import InvalidStructuredResponse
from .evidence import invocation_identity
from .faults import StateConflict
from .models import strict_schema
from .ordinary_coverage_recovery import _managed_rejection
from .util import digest
from .workspace import tree_hash

_CURRENT = ContextVar("ordinary_completion_dispatch", default=None)
_PHASES = ("structured_response", "response_schema_validation")


def rejected(store, artifacts, db, get, *, run, stage, operation, provider, selection, attempt, identity, role):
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
                              reject_refusal=True, phases=_PHASES)
    fact = artifacts.json(rows["provider-failure/" + claim["attempt"]])
    invalid_materials = db.execute(
        "SELECT 1 FROM events WHERE run_id=? AND kind='review.materials_invalid' "
        "AND json_extract(data,'$.attempt')=? LIMIT 1", (run, claim["attempt"])).fetchone()
    if (invalid_materials is not None or fact.get("error_count") != 0 or fact.get("decoder_error_present") is not False
            or fact.get("error_sources") != ["controller." + fact["phase"]]):
        raise StateConflict("原调用含有未解决的错误，无法自动补审。")
    return {**rows, claim_key: claim, invocation: None, result: None}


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

    @property
    def work(self):
        return Path(self.access.candidate.source)

    @property
    def attempt(self):
        return self.logical_attempt or digest([self.operation, self.access.input_seal, self.key])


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
            or router.config.resolve_ordinary(stage)["fingerprint"] != current.state["selection"]):
        raise StateConflict("补审派发已失去原登记的只读范围。")
    rows[current.key] = current.state
    for key, identity in {**current.guards, **current.state["observations"]}.items():
        value = get(key)
        if digest(value) != identity:
            raise StateConflict("补审引用的原调用或验收材料发生变化。")
        rows[key] = value
    return current.key, current.attempt, current.authority


async def run_round(current):
    engine, run, stage, child = current.engine, current.run, current.stage, current.operation
    store, access = engine.store, current.access
    provider = engine.config.load().active_provider
    claim_key = "infra/" + child + "/" + provider
    invocation = "invocation/" + child
    result = None
    token = _CURRENT.set(current)
    try:
        if not store.get(run, claim_key) or store.get(run, invocation):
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
            selection = current.state["selection"]
            identity = invocation_identity(stage, current.context, current.schema, current.work, engine.config.load(),
                tree_hash(current.work), digest(["ordinary-shared-transport-v1", provider, selection]))
            rows = rejected(store, engine.artifacts, db, get, run=run, stage=stage, operation=child,
                            provider=provider, selection=selection, attempt=current.attempt, identity=identity,
                            role="read_only")
        else:
            saved = get(invocation) or {}
            receipt = saved.get("provider_receipt") or {}
            transport = receipt.get("ordinary_transport") or {}
            if (saved.get("result") != result.model_dump() or not receipt.get("attempt")
                    or transport.get("logical_attempt") != current.attempt
                    or transport.get("request") != digest([current.context, strict_schema(current.schema)])
                    or transport.get("selection") != current.state["selection"]):
                raise StateConflict("补审缺少对应的受管调用回执。")
            rows = {name: get(name) for name in
                    (invocation, claim_key, "provider-result/" + child, "provider-cleanup/" + receipt["attempt"])}
    return result, {name: digest(value) for name, value in rows.items()}
