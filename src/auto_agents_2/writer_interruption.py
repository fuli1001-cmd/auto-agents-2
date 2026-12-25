"""Evidence required to retire a controller-interrupted ordinary writer."""
import json
import os

from .authoring import author_context
from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess
from .faults import StateConflict
from .provider_cleanup import require as require_cleanup
from .util import digest


def _require(condition):
    if not condition:
        raise StateConflict("无法核实中断的候选写入及清理记录，已保留原草稿和调用。")


def _events(db, run, operation, attempt):
    # Errors and terminal observations use force=True at the producer. A missing
    # finish or a process that merely disappeared cannot qualify as a pause.
    events, times, output = {}, {}, []
    for seq, when, kind, raw in db.execute(
        "SELECT seq,time,kind,data FROM events WHERE run_id=? AND kind LIKE 'agent.%' AND "
        "(json_extract(data,'$.attempt')=? OR json_extract(data,'$.operation')=?) ORDER BY seq",
        (run, attempt, operation),
    ):
        row = json.loads(raw)
        _require(row.get("attempt") == attempt)
        if kind == "agent.output":
            _require("agent.started" in events and "agent.finished" not in events)
            output.append((row.get("stream"), row.get("detail")))
            continue
        _require(kind not in events)
        events[kind] = row
        times[kind] = when
        if kind == "agent.finished":
            finished = seq
    _require(list(events) == ["agent.started", "agent.spawned", "agent.finished"])
    final = events["agent.finished"]
    _require(final.get("outcome") == "interrupted" and final.get("complete") is False
             and final.get("diagnostic") == "" and not final.get("failure_observation")
             and not final.get("failure_observation_status") and not final.get("unverified_lines"))
    first = db.execute("SELECT data FROM events WHERE run_id=? AND kind='run.updated' AND seq>? "
                       "ORDER BY seq LIMIT 1", (run, finished)).fetchone()
    _require(first and json.loads(first[0]).get("status") == "PAUSED")
    return events["agent.started"], events["agent.spawned"], times, output


def writer_records(engine, db, get, spec: CandidateSpec, pending, author, cleanup, *, base, parent):
    """Check ownership and cleanup only. No permission to retry or use the draft."""
    store, candidates, rid = engine.store, engine.authoring.candidates, spec.run
    operation = f"{spec.operation}/workspace/{spec.generation}"
    request = pending["request"]
    context = author_context(spec, request)
    _require(author["status"] == "dispatched" and "metadata" not in author and author["context"] == context
             and author["request"] == digest([pending["spec"], base, context, parent]))
    ref = CandidateRef.model_validate(author["candidate"])
    _require(ref.run == rid)
    data = candidates.record(ref)
    lease = cleanup["lease"]
    access = WorkspaceAccess(mode="candidate_write", purpose=spec.purpose, candidate=ref, lease=lease,
                             input_seal=ref.seal)
    _require(data["status"] == "WRITING" and data["spec"] == pending["spec"]
             and data["baseline_commit"] == base and data["parent"] == parent
             and data["input_seal"] == ref.seal and author["access"] == access.model_dump()
             and data["writer"] == {"lease": lease, "attempt": author["attempt"], "status": "reserved"}
             and data["skill_policy_ref"] == get("skills/policy"))
    attempt = cleanup["transport_attempt"]
    started, spawned, times, output = _events(db, rid, operation, attempt)
    provider = started["provider"]
    claim_key = "infra/" + operation + "/" + provider
    claim = get(claim_key) or {}
    claims = store.checkpoint_keys_db(db, rid, prefix="infra/" + operation + "/")
    _require(list(claims) == [claim_key])
    expected = dict(version=1, kind="ordinary_shared_provider", status="reserved", pending=True,
                    run=rid, stage=spec.stage, role="author", operation=operation, provider=provider,
                    attempt=attempt, logical_attempt=author["attempt"])
    _require(all(claim.get(k) == v for k, v in expected.items())
             and started["operation"] == operation and started["stage"] == spec.stage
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
    evidence = {"owner": pending, "claim_key": claim_key, "claim": claim, "author": author,
                "cleanup": cleanup, "provider_cleanup": fact, "candidate": data}
    return evidence, started, times, output


def inspect_writer(engine, db, get, spec: CandidateSpec, pending, author, cleanup, *, base, parent):
    """The caller verifies stage ownership and the admissible state of the private tree."""
    evidence, started, _, output = writer_records(engine, db, get, spec, pending, author, cleanup,
                                                 base=base, parent=parent)
    for stream, detail in output:
        _require(detail not in {"调用失败", "provider 报错", "响应已返回，校验结果"})
        if not started.get("pause_evidence"):
            _require(stream == "stdout")
    if "pause_evidence" in started:
        _require(started["pause_evidence"] == 1 and cleanup.get("clean_interruption") is True)
    else:
        _require(started["provider"] == "codex" and "clean_interruption" not in cleanup)
    return evidence


def retired_records(key, interrupted):
    data, claim = interrupted["candidate"], interrupted["claim"]
    return {
        key: interrupted,
        "workspace-candidate/" + data["ref"]["id"]: {
            **data, "status": "INTERRUPTED", "cleanup": interrupted["cleanup"],
            "writer": {**data["writer"], "status": "cleaned"}},
        interrupted["claim_key"]: {**claim, "pending": False, "status": "interrupted"},
    }
