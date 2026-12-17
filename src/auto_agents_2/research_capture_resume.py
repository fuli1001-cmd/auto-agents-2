"""Reconcile rejected research writers without adopting their results or reusing their leases."""

import json
from pathlib import Path
from urllib.parse import urldefrag

from . import research_acquisition as acquisition
from . import research_replacement, research_report
from .authoring import author_context, registered_author_schema
from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
from .evidence import invocation_identity
from .faults import StateConflict
from .http_body import MAX_BODY, MAX_RESEARCH_HTML
from .ordinary_coverage_recovery import _managed_rejection
from .ordinary_managed_launch import controller_lock, require_controller_lock
from .provider_failure import NativeStdoutRejected
from .research_body_recovery import _decoded_limit_failure
from .research_documents import ResearchDocumentLedger, validate_capture
from .review_completion import require_sources
from .util import digest, redact
from .workspace import git, tree_hash

PENDING = "candidate/provider_research"
PREFIX = "recovery/research-acquisition/html-budget/"
EVENT = "research.html_budget_resumed"
ARCHIVE = "candidate/research-rejected/1"
SEQUENCE = "author-sequence/provider_research"


def _require(condition):
    if not condition:
        raise StateConflict("无法核实调研报告、失败调用或原始采集记录，已保留现场。", phase="provider_research")


def _outcomes(recovery, rid, record, original):
    """Only one initial batch, with exclusively local decoded-size failures."""
    store = recovery.store
    attempt, = record["attempts"]
    stamp = attempt["dispatch"]
    urls = sorted({urldefrag(row["url"])[0] for row in original["sources"]})
    _require(attempt["document_protocol"] == 1 and attempt["sources"] == original["sources"]
             and stamp["run_id"] == rid and stamp["binding"] == record["binding"]
             and stamp["candidate_hash"] == attempt["candidate_hash"] == digest(original)
             and stamp["sources_hash"] == digest(original["sources"]) and stamp["source_urls"] == urls
             and stamp["generation"] == attempt["generation"] == record["pending"]["generation"]
             and sorted(record["documents"]) == urls
             and sorted(row["url"] for row in attempt["observations"]) == urls)
    event = redact({"episode_id": record["id"], "attempt": 1, "automatic": True,
                    "no_progress": False, "observations": attempt["observations"]})
    with store.connect() as db:
        _require(any(json.loads(row[0]) == event for row in db.execute(
            "SELECT data FROM events WHERE run_id=? AND kind='research.acquisition_failed'", (rid,))))
    ledger = ResearchDocumentLedger(recovery, rid, acquisition.PREFIX + record["id"], stamp)
    failed = {}
    for row in attempt["observations"]:
        url = row["url"]
        outcomes = ledger.entry(record, url)["outcomes"]
        _require(len(outcomes) == 1)
        outcome = outcomes[0]
        _require(outcome["dispatch"] == stamp and outcome["episode_id"] == record["id"]
                 and outcome["status"] == row["status"] and "legacy" not in outcome)
        if row["status"] == "retrieved":
            receipt = ledger.evidence(outcome, "", reused=False)
            receipt.pop("excerpt")
            _require(row["retrieval"] == receipt and not outcome.get("observed_failures"))
            validate_capture(store, rid, url, outcome["retrieval"])
        else:
            _require(row["status"] == "failed" and row["document_operation_id"] == outcome["id"]
                     and row["failure"] == outcome["failure"] == _decoded_limit_failure(url)
                     and all(f == row["failure"] for source in (row, outcome)
                             for f in source.get("observed_failures", [])))
            failed[outcome["id"]] = digest(outcome)
    _require(failed)
    return failed


def _rejected(engine, rid, pending, author, claim, db, *, reviewed_failure=None):
    """Check the closed process, not the contents of its untrusted proposed report."""
    store = engine.store
    candidates = engine.authoring.candidates
    spec = CandidateSpec.model_validate(pending["spec"])
    op = f"provider_research/workspace/{spec.generation}"
    ref = CandidateRef.model_validate(author["candidate"])
    _require(ref.run == spec.run == rid and spec.stage == spec.operation == "provider_research"
             and spec.purpose == ("research_recovery" if reviewed_failure is None else "research")
             and spec.allowed_paths == [research_report.PATH]
             and spec.sensitive_paths == engine.config.load().sensitive_paths
             and pending["parent"] is None and not pending.get("followup")
             and spec.contracts["authority"] == digest(pending["authority_sources"]))
    context = author_context(spec, pending["request"])
    data = candidates.record(ref)
    writer = data["writer"]
    access = WorkspaceAccess(mode="candidate_write", purpose=spec.purpose, candidate=ref,
                             lease=writer["lease"], input_seal=ref.seal)
    _require(author["status"] == "dispatched" and "metadata" not in author and author["context"] == context
             and author["request"] == digest([spec.model_dump(), pending["base"], context, None])
             and data["spec"] == pending["spec"] and data["status"] == "WRITING"
             and data["baseline_commit"] == pending["base"] and data["parent"] is None
             and data["input_seal"] == ref.seal and author["access"] == access.model_dump()
             and writer["status"] == "reserved" and writer["attempt"] == author["attempt"])

    def get(key):
        return store.checkpoint_get_db(db, rid, key)

    provider, aid = claim["provider"], claim["attempt"]
    expected = dict(version=1, kind="ordinary_shared_provider", status="reserved", pending=True,
                    run=rid, stage=spec.stage, role="author", operation=op, logical_attempt=writer["attempt"])
    _require(all(claim.get(k) == v for k, v in expected.items())
             and data["skill_policy_ref"] == get("skills/policy")
             and all(get(k) is None for k in ("invocation/" + op, "provider-result/" + op,
                     "candidate-invalid-metadata/" + access.lease, "candidate-dispatch/" + access.lease)))
    events = {}
    for kind, raw in db.execute("SELECT kind,data FROM events WHERE run_id=? AND kind IN "
                                "('agent.started','agent.spawned','agent.failure','agent.finished') "
                                "AND json_extract(data,'$.attempt')=? ORDER BY seq", (rid, aid)):
        _require(kind not in events)
        events[kind] = json.loads(raw)
    _require(list(events) == ["agent.started", "agent.spawned", "agent.failure", "agent.finished"])
    start, end = events["agent.started"], events["agent.finished"]
    pointer = get("provider-failure/" + aid)
    _require(start["operation"] == op and start["provider"] == provider and start["stage"] == spec.stage
             and end["complete"] is True and end["outcome"] == "error"
             and end["failure_observation"] == events["agent.failure"]["artifact"] == pointer)
    fact = engine.artifacts.json(pointer)
    _require(fact["kind"] == "codex" and fact["last_terminal"] == {"event": "turn.completed"}
             and fact["decoder_error_present"] is False and not fact["errors"] and not fact["tool_errors"]
             and fact["error_count"] == 0 and not fact["terminal_failures"]
             and fact["streams"].get("stdout_non_json", {}).get("chunks", 0) > 0)
    if reviewed_failure is None:
        _require(fact["error_sources"] == ["controller.structured_response", "stdout_non_json"]
                 and set(fact["streams"]) == {"stdout_non_json"})
        for line in fact.get("stdout_lines", []):
            signals = line["signals"]
            _require(not signals["public_codes"] and not ({"permission", "authentication"} & set(signals["keyword_signals"]))
                     and not ({401, 403} & set(signals["http_status_markers"])))
    else:
        _require(pointer["hash"] == reviewed_failure and events["agent.failure"] == {
            "attempt": aid, "operation": op, "stage": spec.stage, "artifact": pointer})
        _require_reviewed_stdout(fact, end)
    evidence = _managed_rejection(store, engine.artifacts, db, get, claim, start["config_hash"],
                                  fact["input_identity"], reject_refusal=True)
    transport = evidence["provider-cleanup/" + aid]
    cleanup = get("candidate-cleanup/" + author["attempt"])
    _require(transport["supervisor_pid"] == events["agent.spawned"]["pid"]
             and cleanup == dict(version=1, attempt=writer["attempt"], transport_attempt=aid,
                                 status="cleaned", supervisor=transport["supervisor"],
                                 lease=access.lease, outcome="error"))
    return {"owner": pending, "author": author, "claim": claim, "cleanup": cleanup,
            "evidence": evidence, "candidate": data,
            "tree": candidates.unaccepted_document_hash(ref, data, research_report.PATH)}


def _require_reviewed_stdout(fact, end):
    """Bound an explicit retirement to the legacy strict decoder. Never verify a result from samples."""
    streams = fact["streams"]
    count = streams["stdout_non_json"]["chunks"]
    lines = fact["stdout_lines"]
    _require("stdout_protocol" not in fact and fact.get("result_agreement") == "matched"
             and end.get("diagnostic") == NativeStdoutRejected.code and end["failure_observation_status"] == "saved"
             and not fact.get("unresolved_activity") and not fact.get("tool_errors_truncated")
             and end["stdout_counts"] == fact["stdout_counts"] == {"strict_json_rejected": count}
             and end["unverified_lines"] == fact["unverified_lines"] == count and count >= 2 and count % 2 == 0
             and len(lines) == min(count, 64) and fact["stdout_lines_truncated"] == (count > len(lines))
             and set(streams) <= {"stdout_non_json", "stderr"}
             and fact["error_sources"] == sorted(["controller.structured_response", *streams]))
    # A known start frame has a fixed-length execution UUID and a variable
    # decimal item number. Size can exclude unrelated failures, never prove one.
    _require(152 <= lines[0]["bytes"] <= 171 and lines[0]["line"] > 1
             and all(a["line"] < b["line"] for a, b in zip(lines, lines[1:]))
             and sum(row["bytes"] for row in lines) <= streams["stdout_non_json"]["bytes"])
    for line in lines:
        signals = line["signals"]
        _require(line["classification"] == "strict_json_rejected" and line["phase"] == "events"
                 and not signals["public_codes"] and "permission" not in signals["keyword_signals"]
                 and not ({401, 403} & set(signals["http_status_markers"])))
    if "stderr" in streams:
        signals = fact["stderr_signals"]
        _require(not fact["stderr_lines_truncated"] and not fact["stderr_sample_truncated"]
                 and not signals["truncated"] and set(signals["public_codes"]) <= {"ERROR"}
                 and not signals["keyword_signals"] and not signals["http_status_markers"])


def _replacement(engine, rid, db, reviewed_failure):
    store = engine.store
    controller = require_controller_lock(store.root)

    def get(key):
        return store.checkpoint_get_db(db, rid, key)

    status, stage, raw = db.execute("SELECT status,stage,data FROM runs WHERE id=?", (rid,)).fetchone()
    run = json.loads(raw)
    _require(status == "PAUSED" and stage == "provider_research" and run["last_error"] == "RECOVERY_STOPPED"
             and run["replans"] == 0 and get(SEQUENCE) == 1 and get("authority/accepted/clarify")
             and not get("control/cancel") and all(get(key) is None for key in ("recovery/active", "replanning/pending",
                 "provider_research", "authority/accepted/provider_research", acquisition.CURRENT, acquisition.WAIT,
                 acquisition.HARD, research_replacement.CURRENT, ARCHIVE, "authoring/" + digest([stage, 2])))
             and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                (rid,)).fetchone())
    pending = get(PENDING)
    spec = CandidateSpec.model_validate(pending["spec"])
    integration = store.root / "worktrees" / rid / "integration"
    _require(pending["output_protocol"] == "workspace-files-v1" and spec.generation == 1
             and spec.contracts.get(research_report.FLOW) == research_report.CURRENT
             and spec.generated_paths == [research_report.PATH] and not spec.repair_basis
             and not any(k in pending for k in ("phase", "candidate", "document", "integrated"))
             and pending["integration"] == str(integration) and git(integration, "rev-parse", "HEAD") == pending["base"]
             and tree_hash(integration) == pending["baseline_hash"])
    require_sources(store, db, rid, pending["authority_sources"])
    selected = engine.config.resolve_ordinary(stage)
    op = "provider_research/workspace/1"
    prefix = "infra/" + op + "/"
    key = prefix + selected["provider"]
    _require(selected["kind"] == "codex" and store.checkpoint_keys_db(db, rid, prefix=prefix) == [key])
    claim = get(key)
    author = get("authoring/" + digest([stage, 1]))
    rejected = _rejected(engine, rid, pending, author, claim, db, reviewed_failure=reviewed_failure)
    transport = rejected["evidence"]["provider-cleanup/" + claim["attempt"]]
    pointer = rejected["evidence"]["provider-failure/" + claim["attempt"]]
    fault = get("recovery/current-fault")
    stop = dict(reason_code=NativeStdoutRejected.code, reason=run["pause_reason"], evidence_refs=[reviewed_failure])
    _require(controller["epoch"] != claim["controller"]["epoch"] and selected["fingerprint"] == transport["config_hash"]
             and fault["route"] == "human" and fault["phase"] == stage and fault["reason_code"] == stop["reason_code"]
             and fault["human_requirement"]["evidence"]["provider_failures"] == [pointer]
             and get("recovery/faults/" + digest(fault)) == fault and get("recovery/stops/" + digest(stop)) == stop)
    access = WorkspaceAccess.model_validate(author["access"])
    ref = access.candidate
    with source_identity_scope(ref, spec.sensitive_paths, rejected["candidate"]["placeholders"]):
        context, schema = engine._prepare_invocation_context(stage, author["context"],
            registered_author_schema(stage, spec.purpose, spec), Path(ref.source), rid, op, access)
        identity = invocation_identity(stage, context, schema, Path(ref.source), engine.config.load(),
            digest(access.input_seal), digest(["ordinary-shared-transport-v1", selected["provider"], selected["fingerprint"]]))
    _require(identity == transport["input_identity"] == get("presentation/" + op + "/" + identity)["identity"])
    return {**rejected, "reviewed_failure": reviewed_failure, "selection": selected["fingerprint"]}


def _successor(saved):
    old = saved["owner"]
    return {**old, "spec": {**old["spec"], "generation": 2}, "replaces_rejected": digest(saved)}


def replace_rejected(engine, rid, reviewed_failure):
    """An operator can retire one reviewed rejection while paused. No provider call here."""
    store = engine.store
    with controller_lock(store.root):
        _require(reviewed_failure and (store.current(unfinished=True) or {}).get("id") == rid)

        def publish(db, _):
            try:
                saved = _replacement(engine, rid, db, reviewed_failure)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise StateConflict("首次调研的拒收记录不完整，已保留现场。", phase="provider_research") from exc
            data, claim = saved["candidate"], saved["claim"]
            return {ARCHIVE: saved, PENDING: _successor(saved), SEQUENCE: 2,
                    "workspace-candidate/" + data["ref"]["id"]: {
                        **data, "status": "REJECTED", "cleanup": saved["cleanup"],
                        "writer": {**data["writer"], "status": "cleaned"}},
                    "infra/" + claim["operation"] + "/" + claim["provider"]: {
                        **claim, "status": "rejected", "pending": False}}

        receipt = {"run": rid, "reviewed_failure": reviewed_failure, "successor": 2}
        store.checkpoints(rid, {}, publication=publish, event=("research.rejected_archived", receipt))
        return receipt


def plan(engine, rid, integration, pending):
    """Prepare only a previously authorized, same-input document collection."""
    store = engine.store
    sequence = pending["spec"]["generation"]
    author_key = "authoring/" + digest(["provider_research", sequence])
    author = store.get(rid, author_key)
    if not author or author.get("status") != "dispatched" or author.get("metadata"):
        return None
    claim_key = f"infra/provider_research/workspace/{sequence}/" + engine.config.load().active_provider
    claim = store.get(rid, claim_key)
    if not claim or claim.get("kind") != "ordinary_shared_provider":
        return None
    failure = store.get(rid, "provider-failure/" + claim["attempt"])
    if not failure or "stdout_non_json" not in engine.artifacts.json(failure).get("streams", {}):
        return None
    recovery = acquisition.ResearchAcquisitionRecovery(engine)
    record = recovery.active(rid)
    if (not record or len(record["attempts"]) != 1 or not record.get("pending")
            or record.get("html_recheck") or record.get("rejected_reviews")
            or store.get(rid, research_replacement.CURRENT)):
        return None
    failed = [row for row in record["attempts"][0]["observations"] if row["status"] != "retrieved"]
    if not failed or not all(row.get("failure") == _decoded_limit_failure(row["url"]) for row in failed):
        return None
    recovery.prepare(rid)  # Verifies the permit, archived candidate, original claims and absence of other waits.
    generation = store.run(rid)["data"]["replans"]
    history_key = f"recovery/gate-history/{generation - 1}"
    history = store.get(rid, history_key)
    old = history["checkpoints"][PENDING]
    _require(record["pending"]["generation"] == generation - 1 and old["phase"] == "sealed"
             and old["spec"]["purpose"] == "research" and old["spec"]["generation"] + 1 == sequence
             and research_report.active(old) and "retrieved" not in old and not old.get("integrated")
             and old["document"] == engine.artifacts.json(record["original_candidate"])
             and old["document"].get("sources") and not old["document"].get("questions")
             and all(pending[k] == old[k] for k in ("base", "baseline_hash", "integration",
                                                  "authority_sources", "upstream_sources"))
             and engine.authority.identity(rid) == pending["authority_sources"]
             and str(integration) == old["integration"] and git(integration, "rev-parse", "HEAD") == old["base"]
             and tree_hash(integration) == old["baseline_hash"])
    candidates = engine.authoring.candidates
    ref = CandidateRef.model_validate(old["candidate"])
    retained = candidates.record(ref)
    _require(ref.run == rid and retained["spec"] == old["spec"] and retained["status"] == "EXECUTION_AUTHORIZED"
             and old["document"]["document_refs"] == [candidates.document(ref, research_report.PATH).model_dump()])
    outcomes = _outcomes(recovery, rid, record, old["document"])
    with store.connect() as db:
        rejected = _rejected(engine, rid, pending, author, claim, db)
    receipt = {"version": 1, "run": rid, "episode": record["id"], "generation": generation,
               "candidate": digest(old["document"]), "limit": MAX_RESEARCH_HTML, "previous_limit": MAX_BODY,
               "outcomes": outcomes, "attempt": claim["attempt"], "archive": digest(rejected)}
    permit = history["pending"]["permit"]
    return old, record, receipt, rejected, {history_key: history, author_key: author, claim_key: claim,
                                          permit: store.get(rid, permit), candidates._key(ref.id): retained}


def resume(engine, rid, integration, pending):
    if not pending.get("document") and ("replaces_rejected" in pending or pending.get("spec", {}).get("generation") == 2):
        saved = engine.store.get(rid, ARCHIVE)
        if saved is not None or "replaces_rejected" in pending:
            _require(saved and digest(saved) == pending.get("replaces_rejected") and pending == _successor(saved)
                     and engine.store.get(rid, SEQUENCE) == 2
                     and engine.config.resolve_ordinary("provider_research")["fingerprint"] == saved["selection"]
                     and str(integration) == pending["integration"]
                     and git(integration, "rev-parse", "HEAD") == pending["base"]
                     and tree_hash(integration) == pending["baseline_hash"])
    if (pending.get("spec", {}).get("purpose") != "research_recovery" or pending.get("document")
            or pending.get("integrated")):
        return pending
    prepared = plan(engine, rid, integration, pending)
    if not prepared:
        return pending
    old, record, receipt, rejected, guards = prepared
    store = engine.store
    key = PREFIX + record["id"]
    episode_key = acquisition.PREFIX + record["id"]
    data, claim = rejected["candidate"], rejected["claim"]
    candidate_key = "workspace-candidate/" + data["ref"]["id"]
    claim_key = "infra/" + claim["operation"] + "/" + claim["provider"]
    guards.update({PENDING: pending, acquisition.CURRENT: {"id": record["id"], "key": episode_key},
                   episode_key: record, candidate_key: data, key: None,
                   "author-sequence/provider_research": pending["spec"]["generation"]})

    def guard(db, _):
        controller = require_controller_lock(store.root)
        require_sources(store, db, rid, old["authority_sources"])
        run = db.execute("SELECT status,data FROM runs WHERE id=?", (rid,)).fetchone()
        _require(controller["epoch"] != claim["controller"]["epoch"] and run[0] == "RUNNING"
                 and json.loads(run[1])["replans"] == receipt["generation"]
                 and all(store.checkpoint_get_db(db, rid, k) == v for k, v in guards.items())
                 and not any(store.checkpoint_get_db(db, rid, k) for k in (
                     "control/cancel", "recovery/active", "replanning/pending", "provider_research",
                     "authority/accepted/provider_research", acquisition.WAIT, acquisition.HARD, research_replacement.CURRENT))
                 and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                    (rid,)).fetchone()
                 and _rejected(engine, rid, pending, rejected["author"], claim, db) == rejected)
        return {}

    # Keep both writers and every observation. No new author permission or
    # result is created. The first proposal still needs normal independent review.
    collecting = {**record, "collecting": True, "html_recheck": receipt}
    del collecting["pending"]
    store.checkpoints(rid, {
        PENDING: old, key: {"receipt": receipt, "rejected": rejected, "prior_pending": record["pending"]},
        episode_key: collecting,
        candidate_key: {**data, "status": "REJECTED", "cleanup": rejected["cleanup"],
                        "writer": {**data["writer"], "status": "cleaned"}},
        claim_key: {**claim, "pending": False, "status": "rejected"},
    }, publication=guard, event=(EVENT, receipt))
    return old


def eligible(ledger, record, outcome, failure):
    """Grant a larger decode only for the original local limit, once per URL."""
    receipt = record.get("html_recheck")
    if not receipt or outcome.get("id") not in receipt["outcomes"]:
        return False
    stamp = ledger.dispatch
    if stamp["generation"] != receipt["generation"] or stamp["candidate_hash"] != receipt["candidate"]:
        return False
    saved = ledger.store.get(ledger.rid, PREFIX + record["id"]) or {}
    _require(receipt == saved.get("receipt") and digest(saved.get("rejected")) == receipt["archive"]
             and receipt["run"] == ledger.rid and receipt["episode"] == record["id"]
             and receipt["limit"] == MAX_RESEARCH_HTML > receipt["previous_limit"]
             and receipt["outcomes"][outcome["id"]] == digest(outcome)
             and failure == _decoded_limit_failure(urldefrag(outcome["sources"][0]["url"])[0]))
    with ledger.store.connect() as db:
        _require(any(json.loads(row[0]) == receipt for row in db.execute(
            "SELECT data FROM events WHERE run_id=? AND kind=?", (ledger.rid, EVENT))))
    return True
