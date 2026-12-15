"""Retire a confirmed, interrupted clarification writer without reusing its lease or output."""
import json
import os
from pathlib import Path

from . import intake_edits
from .authoring import author_context
from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, collect, delta
from .faults import StateConflict
from .ordinary_managed_launch import require_controller_lock
from .provider_cleanup import require as require_cleanup
from .review_authority import source_identity
from .skill_candidates import require_binding
from .util import digest


def _require(condition):
    if not condition:
        raise StateConflict("无法核实中断的需求编写及清理记录，已保留原草稿和调用。")


def _events(db, run, operation, attempt):
    # Errors and terminal observations use force=True at the producer. A missing
    # finish or a process that merely disappeared cannot qualify as a pause.
    events = {}
    for seq, kind, raw in db.execute(
        "SELECT seq,kind,data FROM events WHERE run_id=? AND kind LIKE 'agent.%' AND "
        "(json_extract(data,'$.attempt')=? OR json_extract(data,'$.operation')=?) ORDER BY seq",
        (run, attempt, operation),
    ):
        row = json.loads(raw)
        _require(row.get("attempt") == attempt)
        if kind == "agent.output":
            _require(row.get("detail") not in {"调用失败", "provider 报错", "响应已返回，校验结果"})
            if not events.get("agent.started", {}).get("pause_evidence"):
                _require(row.get("stream") == "stdout")
            continue
        _require(kind not in events)
        events[kind] = row
        if kind == "agent.finished":
            finished = seq
    _require(list(events) == ["agent.started", "agent.spawned", "agent.finished"])
    final = events["agent.finished"]
    _require(final.get("outcome") == "interrupted" and final.get("complete") is False
             and final.get("diagnostic") == "" and not final.get("failure_observation"))
    first = db.execute("SELECT data FROM events WHERE run_id=? AND kind='run.updated' AND seq>? "
                       "ORDER BY seq LIMIT 1", (run, finished)).fetchone()
    _require(first and json.loads(first[0]).get("status") == "PAUSED")
    return events["agent.started"], events["agent.spawned"]


def _source(candidates, ref, data, document):
    require_binding(candidates, ref, data)
    initial = candidates.artifacts.json(ref.seal)
    _require(initial["origin"] == "baseline" and initial["candidate"] == ref.id
             and initial["predecessor"] == (data["parent"] or {}).get("seal"))
    live = collect(Path(ref.source), sensitive_paths=data["spec"]["sensitive_paths"],
                   placeholders=data["placeholders"], expected_root=[*ref.directory_identity, ref.directory_mode],
                   comparison=ref.version, private_root=candidates.store.root)
    for change in delta(initial["entries"], live):
        path, after = change["path"], change["after"]
        _require(path == document and after and after["kind"] == "file" and after["mode"] == 0o644
                 or Path(path) in Path(document).parents and change["before"] is None
                 and after == {"kind": "directory", "mode": 0o755})
    return digest(live)


def inspect(engine, rid, pending, db):
    """Read both cleanup receipts, the original owner and the actual private tree."""
    store, candidates = engine.store, engine.authoring.candidates
    spec = CandidateSpec.model_validate(pending["spec"])
    generation = spec.generation
    operation = f"clarify/workspace/{generation}"
    document = f"docs/requirements/{rid}.md"

    def get(key):
        if key == "authority/submitted-answers":
            return store._submitted_answers(db, rid)
        return store.checkpoint_get_db(db, rid, key)

    key = "authoring/" + digest(["clarify", generation])
    author = get(key) or {}
    cleanup = get("candidate-cleanup/" + str(author.get("attempt"))) or {}
    if cleanup.get("outcome") != "interrupted":
        return None
    _require((spec.run, spec.stage, spec.purpose, spec.operation) == (rid, "clarify", "specification", "clarify")
             and spec.allowed_paths == spec.generated_paths == [document]
             and "task_skill_policy" in spec.contracts and not pending.get("anchor_successor")
             and pending["phase"] == "authoring" and get("candidate/clarify") == pending
             and get("author-sequence/clarify") == generation and not get("control/cancel")
             and source_identity(get) == pending["authority_sources"] and not get("clarify")
             and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                (rid,)).fetchone())
    request = pending["request"]
    original = {k: v for k, v in request.items() if k != intake_edits.BASE}
    _require(pending["input"] == digest([original, pending["authority_sources"]])
             and spec.contracts.get("authority") == digest(pending["authority_sources"])
             and spec.contracts.get("input") == digest(original.get("raw_requirements"))
             and (intake_edits.BASE in request) == (intake_edits.KEY in spec.contracts))
    context = author_context(spec, request)
    _require(author["status"] == "dispatched" and "metadata" not in author and author["context"] == context
             and author["request"] == digest([pending["spec"], pending["base"], context, pending["parent"]]))
    ref = CandidateRef.model_validate(author["candidate"])
    _require(ref.run == rid)
    data = candidates.record(ref)
    lease = cleanup["lease"]
    access = WorkspaceAccess(mode="candidate_write", purpose=spec.purpose, candidate=ref, lease=lease,
                             input_seal=ref.seal)
    _require(data["status"] == "WRITING" and data["spec"] == pending["spec"]
             and data["baseline_commit"] == pending["base"] and data["parent"] == pending["parent"]
             and data["input_seal"] == ref.seal and author["access"] == access.model_dump()
             and data["writer"] == {"lease": lease, "attempt": author["attempt"], "status": "reserved"}
             and data["skill_policy_ref"] == get("skills/policy"))
    attempt = cleanup["transport_attempt"]
    started, spawned = _events(db, rid, operation, attempt)
    provider = started["provider"]
    claim_key = "infra/" + operation + "/" + provider
    claim = get(claim_key) or {}
    claims = store.checkpoint_keys_db(db, rid, prefix="infra/" + operation + "/")
    _require(list(claims) == [claim_key])
    expected = dict(version=1, kind="ordinary_shared_provider", status="reserved", pending=True,
                    run=rid, stage="clarify", role="author", operation=operation, provider=provider,
                    attempt=attempt, logical_attempt=author["attempt"])
    _require(all(claim.get(k) == v for k, v in expected.items())
             and started["operation"] == operation and started["stage"] == "clarify"
             and provider == engine.config.load().active_provider
             and not any(get(slot) is not None for slot in (
                 "provider-failure/" + attempt, "provider-result/" + operation, "invocation/" + operation,
                 "candidate-invalid-metadata/" + lease, "candidate-dispatch/" + lease)))
    fact = require_cleanup(store, rid, started, db=db)
    _require(fact["outcome"] == "interrupted" and fact["supervisor"] == claim["process_record"]
             and fact["supervisor_pid"] == spawned["pid"] and not os.path.lexists(fact["supervisor"])
             and cleanup["supervisor"] == fact["supervisor"] and cleanup["status"] == "cleaned"
             and cleanup["version"] == 1 and cleanup["attempt"] == author["attempt"]
             and (get(f"presentation/{operation}/" + fact["input_identity"]) or {}).get("identity")
             == fact["input_identity"])
    if "pause_evidence" in started:
        _require(started["pause_evidence"] == 1 and cleanup.get("clean_interruption") is True)
    else:
        _require(provider == "codex" and "clean_interruption" not in cleanup)
    return {"owner": pending, "claim_key": claim_key, "claim": claim, "author": author,
            "cleanup": cleanup, "provider_cleanup": fact, "candidate": data,
            "tree": _source(candidates, ref, data, document)}


def publish(engine, rid, interrupted, successor):
    """Archive and advance atomically. The next writer starts at the sealed parent."""
    store = engine.store
    old, claim = interrupted["owner"], interrupted["claim"]
    generation = old["spec"]["generation"]
    key = f"candidate/clarify-interrupted/{generation}"

    def guard(db, _):
        controller = require_controller_lock(store.root)
        _require(controller["epoch"] != claim["controller"]["epoch"]
                 and db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0] == "RUNNING"
                 and not store.checkpoint_get_db(db, rid, key)
                 and inspect(engine, rid, old, db) == interrupted
                 and successor["spec"]["generation"] == generation + 1 and successor["parent"] == old["parent"]
                 and successor["spec"]["sensitive_paths"] == old["spec"]["sensitive_paths"]
                 and all(successor[k] == old[k] for k in ("base", "baseline_hash", "integration", "authority_sources", "input")))
        data = interrupted["candidate"]
        return {
            key: interrupted,
            "workspace-candidate/" + data["ref"]["id"]: {
                **data, "status": "INTERRUPTED", "cleanup": interrupted["cleanup"],
                "writer": {**data["writer"], "status": "cleaned"}},
            interrupted["claim_key"]: {**claim, "pending": False, "status": "interrupted"},
        }

    store.checkpoints(rid, {"candidate/clarify": successor, "author-sequence/clarify": generation + 1},
                      publication=guard, event=("clarify.interrupted_archived", {
                          "generation": generation, "successor": generation + 1, "attempt": claim["attempt"]}))
