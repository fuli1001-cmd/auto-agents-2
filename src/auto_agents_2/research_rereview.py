"""One owner-authorized review of an unchanged, rejected research candidate."""
from __future__ import annotations

import asyncio
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urldefrag

from .artifacts import ArtifactStore
from .candidate_workspace import CandidateRef, CandidateWorkspace, WorkspaceAccess, source_identity_scope
from .config import ConfigStore
from .context_plan import CONTEXT_VERSION, RESEARCH_CONTEXT_VERSION, ContextPlanner
from .diagnostics import references
from .errors import AA2Error, InvalidStructuredResponse, RecoveryPathExhausted
from .faults import StateConflict
from .materials import render_attachments
from .models import DocumentMetadata, ReviewResult, strict_schema
from .ordinary_managed_launch import require_controller_lock
from .research_acquisition import CURRENT, HARD, WAIT, ResearchAcquisitionRecovery
from .research_documents import ResearchDocumentLedger, raw_response_materials, validate_capture
from .research_review_operation import LEGACY, PENDING, SUCCESSOR
from .review_authority import source_identity, validate_review
from .review_materials import _file, _tree
from .state_connection import check_project_format
from .store import Store
from .util import digest, file_lock
from .workflow_authority import (
    CORRECTION_OWNERS,
    SOURCE_CORRECTION_EXHAUSTED,
    WorkflowAuthority,
    source_correction_facts,
)
from .workspace import git, tree_hash

PREFIX = "research-rereview/"
CHILD = "/operator-rereview/1"
EXHAUSTION = "recovery/path-exhausted"
STAGE = "provider_research"
PAUSED = "RESEARCH_REREVIEW_PAUSED"
_SCOPE = ContextVar("research_rereview_dispatch", default=None)
_BAD_EVIDENCE = (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError, IndexError, StopIteration)
_REVIEW_ERRORS = (AA2Error, *_BAD_EVIDENCE)


def _require(condition, reason):
    if not condition:
        raise StateConflict(reason, phase=STAGE)


def _get(store, db, run):
    return partial(store.checkpoint_get_db, db, run)


def _sources(store, db, run, get):
    return source_identity(lambda key: store._submitted_answers(db, run)
                           if key == "authority/submitted-answers" else get(key))


def _record(store, db, run, slot, name, value):
    store._put(db, run, slot + "/" + name, value, research_rereview=True)
    store._event(db, run, "research_rereview." + name, {"slot": slot})


def _authorization(store, db, run):
    keys = [key for key in store.checkpoint_keys_db(db, run, prefix=PREFIX) if key.endswith("/authorized")]
    _require(len(keys) <= 1, "Competing research re-review authorizations")
    if keys:
        authorization = _get(store, db, run)(keys[0])
        plan = authorization["plan"]
        _require(authorization["status"] == "authorized" and authorization["plan_sha256"] == digest(plan)
                 and plan["version"] == 1 and plan["run"] == run and plan["child"] == plan["parent"] + CHILD
                 and keys[0] == PREFIX + plan["parent"] + "/authorized", "Research re-review authorization changed")
        return authorization


class _ProjectionQuote:
    """Resolve the normal presentation in memory, including derived attachments."""

    def __init__(self, artifacts):
        self.artifacts = artifacts
        self.derived = {}

    def __getattr__(self, name):
        return getattr(self.artifacts, name)

    def put(self, value, kind):
        ref = ArtifactStore.reference(value, kind)
        text = value if isinstance(value, (str, bytes)) else json.dumps(value, ensure_ascii=True, sort_keys=True)
        body = text if isinstance(text, bytes) else text.encode()
        self.derived[ref["hash"]] = body, {item["hash"] for item in references(value)}
        return ref

    def bytes(self, ref):
        if ref["hash"] in self.derived and ref["kind"] != "research_response":
            body, _ = self.derived[ref["hash"]]
            _require(ref["bytes"] == len(body), "Derived research material size differs")
            return body
        return self.artifacts.bytes(ref)

    def dependency_hashes(self, sha):
        retained = self.artifacts.dependency_hashes(sha)
        return retained | self.derived[sha][1] if sha in self.derived else retained


def _presentation(engine, run, request, work, operation, raw, *, old=None, roles=()):
    artifacts = _ProjectionQuote(engine.artifacts)
    prepared = old or ContextPlanner(artifacts, engine.config.load().sensitive_paths).prepare(
        "review", request, work, operation, run_id=run).record()
    # The provider renders the canonical serialization of the frozen record.
    prepared = json.loads(json.dumps(prepared, ensure_ascii=True, sort_keys=True))
    if roles:
        selected = prepared["payload"]["retrieved_sources"]
        if isinstance(selected, dict):
            selected = json.loads(artifacts.bytes(selected["artifact"]))
        _require([{"source_ref": row["raw_response"]["source_ref"], "artifact": row["raw_response"]["artifact"]}
                  for row in selected] == roles, "The v9 presentation changed the ordered raw response roles")
    context, _ = render_attachments(prepared["payload"], artifacts, raw, work, work)
    projection = {}
    for name in context["context_files"]:
        path = Path(name)
        relative = path.relative_to(artifacts.root)
        sha = path.name
        _require(re.fullmatch("[0-9a-f]{64}", sha) and relative.parts == (sha[:2], sha),
                 "Research presentation contains an unowned attachment path")
        projection[sha] = len(artifacts.derived[sha][0]) if sha in artifacts.derived else _file(path)["bytes"]
    return prepared, projection


def _check_materials(store, run, attempt, work, material, projection, version, schema, provider):
    manifest = material["review_inputs"]
    root = store.root / "attempts" / run / attempt
    _require(material["context_version"] == version and material["purpose"] == "research"
             and material["capability"]["profile"] == provider
             and material["schema_hash"] == digest(schema) and material["omitted_mandatory_content"] == []
             and manifest["version"] == 1 and manifest["workspace"] == str(work)
             and manifest["hash"] == digest({key: value for key, value in manifest.items() if key != "hash"})
             and manifest["snapshot"] == _tree(work), "Research review delivery or source snapshot changed")
    files = dict(manifest["files"])
    prompt = files.pop(str(root / "prompt.txt"))
    wire = files.pop(str(root / "schema.json"))
    _require(prompt["sha256"] == material["prompt_hash"] and prompt["mode"] == wire["mode"] == 0o600
             and wire["sha256"] == digest(json.dumps(schema, ensure_ascii=True, indent=2) + "\n"),
             "Research review prompt or schema is unbound")
    artifacts = store.root / "artifacts"
    expected = {}
    for sha, size in projection.items():
        name = sha[:2] + "/" + sha
        entry = files.get(str(artifacts / name))
        _require(entry and entry["sha256"] == sha and entry["bytes"] == size and _file(artifacts / name) == entry,
                 "Research review attachment is missing or changed")
        expected[name] = entry
    attachments = {row["location"]: row["hash"] for row in material["materials"] if row["purpose"] != "prompt"}
    _require(set(files) == set(attachments) == {str(artifacts / name) for name in expected}
             and all(attachments[name] == value["sha256"] for name, value in files.items())
             and manifest["projections"] == ({str(root / "artifact-view"): expected} if expected else {}),
             "Research review delivery differs from its exact projection")


def _quiescent(engine, db, run, get):
    from .clarify_anchor_recovery import _native_refusal, _processes
    from .coverage_rereview import superseded_reservation
    from .output_limit_recovery import Incident
    from .plan_review_recovery import RESEARCH
    from .research_replacement import CURRENT as replacement
    from .skill_origin import managed_observation

    store = engine.store
    competing = ("control/cancel", "recovery/active", "replanning/pending", "delivery/journal",
                 "environment/prerequisite-wait", "environment/prerequisite-queue", "plan_revision/pending-handoff",
                 "provider_research", "prototype/pending", "candidate/design", "candidate/plan", "plan",
                 WAIT, HARD, RESEARCH, replacement)
    _require(not any(get(key) for key in competing) and not Incident(store, run).active()
             and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                (run,)).fetchone()
             and not db.execute("SELECT 1 FROM events WHERE run_id=? AND kind='research.acquisition_recording_failed'",
                                (run,)).fetchone(),
             "Cancellation, unresolved evidence or a competing workflow owner blocks research re-review")
    managed = managed_observation(store, run, db=db, observed_processes=_processes(store.root))
    for key, row in store.checkpoint_rows_db(db, run, prefix="infra/"):
        if row.get("pending") or row.get("status") in {"starting", "invoking", "running"}:
            _require(superseded_reservation(engine.artifacts, run, get, managed.get("provider_cleanup", {}), key, row),
                     "Another managed invocation is unresolved")
    for _, permit in store.checkpoint_rows_db(db, run, prefix="recovery/permits/"):
        _require(permit.get("phase") not in {"reserved", "started"}, "A competing recovery permit is active")
    for key, ref in store.checkpoint_rows_db(db, run, prefix="provider-failure/"):
        row = engine.artifacts.json(ref)
        _require(row["run_id"] == run and key == "provider-failure/" + row["attempt"] and not _native_refusal(row),
                 "A retained provider refusal or uncertain failure owner blocks research re-review")
    _require(not any(get(key.removesuffix("/authorized") + "/finished") is None
                     for key in store.checkpoint_keys_db(db, run, prefix="coverage-rereview/") if key.endswith("/authorized")),
             "A coverage re-review already owns this run")


def _capture_evidence(engine, run, pending, get, history, *, replacement=False):
    from .research_report import collection_document

    recovery = ResearchAcquisitionRecovery(engine)
    pointer = get(CURRENT)
    record = recovery.episode(run)
    document, retrieved = pending["document"], pending["retrieved"]
    if replacement:
        _require(record and not record["collecting"] and record.get("attempts")
                 and pending["spec"]["purpose"] == "research_recovery"
                 and document["acquisition_resolution"]["status"] == "ready"
                 and document["acquisition_resolution"]["episode_id"] == record["id"]
                 and not get(HARD) and not get(WAIT), "Research replacement lost its active acquisition")
        recovery.validate(run, document)
        recovery.validate_retrieved(run, document, retrieved)
    _require(pointer and (replacement or record["collecting"] and not record.get("pending"))
             and not record.get("completed")
             and record["document_ledger_version"] == 1 and record["run_id"] == run
             and len(document["sources"]) == len(retrieved) and retrieved,
             "Research re-review requires an unchanged, completed set of captures")
    collection = collection_document(engine.artifacts, pending)
    stamp = {**recovery.dispatch_binding(run, document), "candidate_hash": digest(collection)}
    ledger = ResearchDocumentLedger(recovery, run, pointer["key"], stamp)
    dispatch = record["dispatches"][-1]
    _require(dispatch["stamp"] == stamp and engine.artifacts.json(dispatch["candidate"]) == collection,
             "The current capture dispatch differs from the sealed research")
    entries = {url: ledger.entry(record, url) for url in record["documents"]}
    for source, row in zip(document["sources"], retrieved):
        _require(all(row.get(key) == value for key, value in source.items()), "Retained research claim changed")
        url = urldefrag(row["url"])[0]
        retrieval = row["retrieval"]
        receipt = retrieval["acquisition_receipt"]
        outcomes = entries[url]["outcomes"]
        outcome = next(item for item in reversed(outcomes) if item["status"] == "retrieved")
        text = validate_capture(engine.store, run, url, outcome["retrieval"])
        _require(type(receipt["reused"]) is bool and ledger.evidence(outcome, text, reused=receipt["reused"])
                 == {**retrieval, "excerpt": row["excerpt"]}, "Retained raw response lost its capture receipt")
    for entry in entries.values():
        unresolved = False
        for outcome in entry["outcomes"]:
            if outcome["status"] == "retrieved":
                unresolved = False
            else:
                unresolved |= any(not failure["automatic"] for failure in ledger.failures(outcome))
        _require(not unresolved, "An unresolved acquisition refusal blocks research re-review")
    history.update({CURRENT: digest(pointer), pointer["key"]: digest(record)})
    return raw_response_materials(engine.store, run, retrieved)


def _exhaustion(engine, db, run, get, plan, plan_generation, basis, review, authority_key, artifact, history):
    current = engine.authority.source_correction_request(run, review.model_dump())
    request = current[0] if current else None
    correction = get("authority/correction")
    lineage, facts = correction["lineage"], source_correction_facts(basis)
    key = "authority/no-progress/" + lineage
    attempts, exhausted = get(key), get(EXHAUSTION)
    _require(request and request["owner"] == STAGE and request["review_key"] == authority_key
             and correction["owner"] == STAGE and correction == basis["correction"]
             and correction["progress_facts"] == facts and not correction.get("completed")
             and exhausted == {"reason": SOURCE_CORRECTION_EXHAUSTED, "excluded_actions": {STAGE: {"evidence": key}}}
             and isinstance(attempts, list) and attempts and attempts[0] == lineage
             and len(set(attempts)) == len(attempts) and request["id"] not in attempts,
             "Current research rejection does not own the exhausted source correction")
    owned = []
    for attempt in attempts:
        name = "authority/corrections/" + attempt
        row = get(name)
        _require(re.fullmatch("[0-9a-f]{64}", attempt) and row["id"] == attempt and row["version"] == 1
                 and row["progress_facts"] == facts and row["lineage"] == lineage and row["owner"] in CORRECTION_OWNERS
                 and digest({k: v for k, v in row.items()
                             if k not in {"id", "lineage", "progress_facts", "reason"}}) == attempt,
                 "Research correction attempt has no exact owner receipt")
        history[name] = digest(row)
        if row["owner"] == STAGE:
            proof = get(row["review_key"])
            _require(proof["review"]["approved"] is False and proof["basis"]["scope"] == "research"
                     and row["review_key"] == "authority/reviews/" + digest(proof["review"])
                     and row["source_identity"] == proof["basis"]["source_identity"]
                     and row["source_hash"] == proof["basis"]["source_hash"]
                     and row["progress_facts"] == source_correction_facts(proof["basis"]),
                     "Research correction attempt has no exact prior rejection")
            validate_review(proof["review"], proof["basis"])
            history[row["review_key"]] = digest(proof)
            owned.append(row)
    _require(len(owned) == 2 and owned[-1] == correction,
             "The two exhausted correction attempts must belong to research")
    history.update({key: digest(attempts), EXHAUSTION: digest(exhausted), "authority/correction": digest(correction)})
    if plan is not None:
        return plan["pause_event"]

    def last(kind, where="", value=()):
        row = db.execute("SELECT seq,data FROM events WHERE run_id=? AND kind=? " + where +
                         " ORDER BY seq DESC LIMIT 1", (run, kind, *value)).fetchone()
        return (row["seq"], json.loads(row["data"])) if row else (0, {})

    paused, status = last("run.updated")
    exhaustion, event = last("recovery.path_exhausted")
    checkpoint, _ = last("checkpoint.saved", "AND json_extract(data,'$.key')=?", (EXHAUSTION,))
    authority, _ = last("checkpoint.saved", "AND json_extract(data,'$.key')=?", (authority_key,))
    started, _ = last("run.updated", "AND json_extract(data,'$.status')='RUNNING'")
    artifact_event, observed = last("artifact.created", "AND json_extract(data,'$.operation')=?",
                                    (get(authority_key)["operation"],))
    replan, generation = last("replan.completed")
    _require(0 < artifact_event < checkpoint < exhaustion < paused and started < authority < checkpoint
             and replan < artifact_event and generation.get("replans") == plan_generation
             and observed.get("artifact") == artifact and event.get("reason") == SOURCE_CORRECTION_EXHAUSTED
             and status.get("status") == "PAUSED" and status.get("last_error") == RecoveryPathExhausted.code
             and status.get("pause_reason") == SOURCE_CORRECTION_EXHAUSTED,
             "The current pause is not the recorded exhaustion of this research rejection")
    return [paused, exhaustion, checkpoint, authority, artifact_event]


@dataclass
class _Review:
    engine: object
    plan: dict
    pending: dict
    request: dict
    schema: type
    access: WorkspaceAccess

    @property
    def run(self):
        return self.plan["run"]

    @property
    def slot(self):
        return PREFIX + self.plan["parent"]

    @property
    def work(self):
        return Path(self.access.candidate.source)

    def verify_acceptance(self, stage_data, result):
        candidates, ref = self.engine.authoring.candidates, self.access.candidate
        data = candidates.record(ref)
        gate = data.get("gates", {}).get("research_review")
        evidence = [ArtifactStore.reference(result.model_dump(), "review"),
                    ArtifactStore.reference(self.pending["retrieved"], "research_retrieval_set")]
        expected = ArtifactStore.reference({"version": 1, "candidate": ref.id, "seal": ref.seal,
            "kind": "research_review", "passed": True, "evidence": evidence, "spec_hash": digest(data["spec"])},
            "candidate_gate")
        if gate:
            _require(gate == expected and data["gate_history"].count(gate) == 1,
                     "Previously retained research gate differs from the verified child")
            for item in [gate, *evidence]:
                self.engine.artifacts.bytes(item)
        accepted = data.get("acceptance")
        if accepted:
            receipt = self.engine.artifacts.json(accepted)
            _require(gate and receipt["version"] == 1 and receipt["gates"] == data["gates"] and receipt["candidate"] == ref.id
                     and receipt["seal"] == ref.seal and receipt["spec_hash"] == digest(data["spec"])
                     and receipt["contracts"] == data["spec"]["contracts"]
                     and receipt["metadata"] == ArtifactStore.reference(stage_data, "accepted_candidate_metadata")
                     and self.engine.artifacts.json(receipt["metadata"]) == stage_data,
                     "Existing research acceptance differs from the verified child")

    def finish(self, db, updates):
        store, run = self.engine.store, self.run
        get = _get(store, db, run)
        verdict = get(self.slot + "/verdict")
        _guard(self, db, get)
        saved, evidence = _child(self, db, get)
        stage = updates[STAGE]
        _require(verdict == _verdict(self, db, get, saved, evidence) and verdict["approved"] is True
                 and not get(self.slot + "/finished") and saved["result"] == updates[PENDING]["review"]
                 and get("authority/reviews/" + verdict["review"]) == _proof(self, saved["result"])
                 and updates["authority/accepted/" + STAGE]["review_hash"] == verdict["review"],
                 "Research publication has no exact positive child verdict")
        _record(store, db, run, self.slot, "finished", {"status": "approved", "verdict": digest(verdict),
            "publication": digest(stage), "commit": updates[PENDING]["commit"]})
        store._update_run(db, run, status="PAUSED", stage=STAGE, pause_reason="requested_stage_boundary", last_error=None)
        return {}


def _candidate_preimage(data):
    lifecycle = {"status", "gates", "gate_history", "acceptance", "commit_intent", "commit", "handoff_intent", "handoff_receipt"}
    gate = data.get("gates", {}).get("research_review")
    return digest([{key: value for key, value in data.items() if key not in lifecycle},
                   {key: value for key, value in data.get("gates", {}).items() if key != "research_review"},
                   [item for item in data.get("gate_history", []) if item != gate]])


def _quote(engine, db, run, reason, *, required_raw_sha256=(), prior=None, spent=False):
    from .ordinary_provider_ticket import _phase_owner
    from .research_contract import validate_research_output
    from .skill_policy import SkillPolicyService
    from .workspace import file_digest

    store = engine.store
    get = _get(store, db, run)
    current = db.execute("SELECT id,status,stage,data FROM runs WHERE status NOT IN ('SUCCEEDED','CANCELLED') "
                         "ORDER BY created DESC LIMIT 1").fetchone()
    _require(current and current["id"] == run and current["stage"] == "review"
             and (current["status"] == "PAUSED" or spent and current["status"] == "RUNNING"),
             "Research re-review requires the current paused research review")
    state = json.loads(current["data"])
    _quiescent(engine, db, run, get)
    pending = get(PENDING)
    ref = CandidateRef.model_validate(pending["candidate"])
    candidates = engine.authoring.candidates
    data = candidates.record(ref)
    spec = data["spec"]
    integration = store.root / "worktrees" / run / "integration"
    work = Path(ref.source)
    access = WorkspaceAccess(mode="read_only", purpose="research_review", candidate=ref, input_seal=ref.seal)
    current_sources = _sources(store, db, run, get)
    _require(ref.run == spec["run"] == run and spec == pending["spec"]
             and (spec["stage"], spec["purpose"], spec["operation"]) == (STAGE, "research", STAGE)
             and pending["phase"] == "sealed" and not pending.get("integrated") and not pending.get("review")
             and pending["output_protocol"] == "workspace-files-v1"
             and current_sources == pending["authority_sources"]
             and all(current_sources[key] == value for key, value in pending["upstream_sources"].items())
             and pending["integration"] == str(integration) and integration.resolve(strict=True) == integration
             and data["baseline"]["commit"] == pending["base"]
             and not any(data.get(key) for key in ("pending_runtime", "pending_derivation", "parent",
                                                   "initialization", "inspection_owner")),
             "Research review no longer owns the unchanged stage candidate and input authority")
    document = DocumentMetadata.model_validate(pending["document"])
    validate_research_output(document.model_dump())
    _require(not document.questions and document.model_dump() == pending["document"]
             and document.document_refs == [candidates.document(ref, "docs/aa2/provider_research.md").model_dump()]
             and engine.artifacts.json(data["execution_gate"])["seal"] == ref.seal,
             "The exact sealed research document or execution gate is missing")
    operation, raw_request = engine._research_review_request(run, pending["document"], pending["retrieved"], ref)
    _require(operation in {LEGACY, SUCCESSOR + ref.seal["hash"]}, "A different research operation owns this gate")
    slot = PREFIX + operation
    verdict = get(slot + "/verdict") if spent else None
    positive = verdict and verdict.get("approved") is True
    _require(data["status"] == "EXECUTION_AUTHORIZED" or positive and data.get("acceptance")
             and data["status"] in {"ACCEPTED", "COMMITTED", "INTEGRATED"},
             "Research candidate is outside the authorized review lifecycle")
    if not positive:
        _require(not data.get("acceptance") and not data.get("gates", {}).get("research_review")
                 and not any(data.get(key) for key in ("commit", "commit_intent", "handoff_intent", "handoff_receipt")),
                 "A competing candidate gate or handoff already exists")
    head = git(integration, "rev-parse", "HEAD")
    if head == pending["base"]:
        _require(tree_hash(integration) == pending["baseline_hash"], "Research integration baseline changed")
    else:
        handoff = data.get("handoff_intent") or {}
        _require(positive and handoff.get("before") == pending["base"] and handoff.get("commit") == head
                 and handoff.get("target") == str(integration), "Research integration moved outside the approved handoff")
        from .workspace import WorkspaceManager
        WorkspaceManager.verify_stage_checkout(integration, handoff, candidates.verify_seal(ref, ref.seal))

    cfg = engine.config.load()
    cfg.require_current_provider_settings()
    selection = engine.config.resolve_ordinary("review", config=cfg)
    provider = {key: selection[key] for key in ("provider", "kind", "fingerprint")}
    provider["binary_sha256"] = file_digest(Path(selection["binary"]))
    policy_ref = get("skills/policy")
    policy = SkillPolicyService(store).require_policy(run, policy_ref)
    _require(data["skill_policy_ref"] == policy_ref
             and policy.provider_bindings.get(provider["provider"], {}).get("kind") == provider["kind"],
             "Research reviewer is outside the frozen skill policy")

    request, schema = engine._prepare_invocation_context("review", raw_request, ReviewResult, work, run, operation, access)
    owner_rows = {}
    _phase_owner(SimpleNamespace(store=store, config=engine.config), get, owner_rows,
                 "review", request, schema, work, run, operation, access, {**data, "status": "EXECUTION_AUTHORIZED"})
    history = {key: digest(value) for key, value in owner_rows.items()}
    history["skills/policy"] = digest(policy_ref)
    raw = _capture_evidence(engine, run, pending, get, history)
    invocation_key = "invocation/" + operation
    saved = get(invocation_key)
    basis = request["controller_review_basis"]
    _require(saved and "provider_receipt" in saved and not saved.get("recovered_from"),
             "Original research rejection lacks its normalized managed invocation")
    _, _, _, parent, _ = engine._retained_ordinary_completion("review", request, schema, work, run, operation,
        access, basis["source_hash"], saved, require_retired_cleanup=True)
    receipt = saved["provider_receipt"]
    transport = receipt["ordinary_transport"]
    _require(parent.approved is False and transport["logical_attempt"] == digest([operation, ref.seal])
             and transport["selection"] == provider["fingerprint"], "Original review is not the quoted managed rejection")
    body = parent.model_dump()
    review_hash = digest(body)
    authority_key = "authority/reviews/" + review_hash
    proof = get(authority_key)
    _require(proof == {"version": 1, "basis": basis, "review": body, "review_hash": review_hash,
                       "operation": operation, "owned_candidate": pending["document"]}
             and basis["scope"] == "research" and basis["observations"]["retrieved_sources"] == digest(pending["retrieved"]),
             "Original rejection lost its exact research authority")
    assessment = validate_review(parent, basis)
    blockers = [item for item in assessment.findings if item.kind != "advisory"]
    _require(len(blockers) == 1 and blockers[0].kind == "source_dispute" and blockers[0].owner == STAGE
             and blockers[0].method_source == "candidate", "The original review has an additional or ambiguous blocker")
    finding = blockers[0].model_dump()
    pause_event = _exhaustion(engine, db, run, get, prior if spent else None, state["replans"], basis, parent,
                              authority_key, saved["artifact"], history)

    old_key = "presentation/" + operation + "/" + receipt["identity"]
    old_row = get(old_key)
    old = engine.artifacts.json(old_row["artifact"])
    if old["version"] != CONTEXT_VERSION:
        old_key += "/" + CONTEXT_VERSION
        old_row = get(old_key)
        old = engine.artifacts.json(old_row["artifact"])
    _require(old["version"] == CONTEXT_VERSION and old["purpose"] == "research" and old_row["identity"] == receipt["identity"],
             "Original research rejection lacks the retained v8 presentation")
    _, old_projection = _presentation(engine, run, request, work, operation, {}, old=old)
    material_key = "materials/" + operation
    material = get(material_key)
    wire = strict_schema(schema)
    from .response_fields import delivered_schema
    _check_materials(store, run, receipt["attempt"], work, material, old_projection, CONTEXT_VERSION,
                     delivered_schema(schema, request, old), provider["fingerprint"])
    _require(material["review_inputs"]["hash"] == receipt["review_inputs_hash"],
             "Original review lost its delivered material receipt")
    roles = [{"source_ref": f"retrieved_sources[{index}].retrieval.raw", "artifact": row["retrieval"]["raw"]}
             for index, row in enumerate(pending["retrieved"])]
    missing = raw.keys() - old_projection.keys()
    _require(missing, "All raw response bytes were already delivered with the rejection")
    _require(missing.issuperset(required_raw_sha256),
             "Required raw response SHA-256 is outside the verified delivery gap")
    missing_roles = []
    for role in roles:
        sha = role["artifact"]["hash"]
        if sha in missing:
            missing_roles.append(role)
            missing.remove(sha)
    prepared, projection = _presentation(engine, run, request, work, operation + CHILD, raw, roles=roles)
    _require(prepared["version"] == RESEARCH_CONTEXT_VERSION and raw.keys() <= projection.keys(),
             "Current presentation cannot deliver the quoted captured responses")
    for name in (invocation_key, "provider-result/" + operation, "infra/" + operation + "/" + provider["provider"],
                 "provider-cleanup/" + receipt["attempt"], authority_key, old_key, material_key):
        history[name] = digest(get(name))
    plan = {"version": 1, "run": run, "generation": state["replans"], "parent": operation, "child": operation + CHILD,
            "candidate": ref.id, "seal": ref.seal, "candidate_preimage": _candidate_preimage(data),
            "operator_attestation": reason, "pause_event": pause_event, "parent_rejection": review_hash,
            "parent_attempt": receipt["attempt"], "blocking_finding": {"finding": body["findings"][finding["finding_index"]],
                                                                       "authority": finding},
            "source": basis["source_hash"], "authority": current_sources, "request": digest([request, wire]),
            "schema": digest(wire), "provider": provider, "v8_presentation": old_key, "v8_materials": digest(material),
            "v9_presentation": ArtifactStore.reference(prepared, "prepared_context"),
            "v9_projection": projection, "raw_responses": roles, "missing_raw_responses": missing_roles,
            "required_raw_sha256": list(required_raw_sha256), "history": history,
            "public_git": digest(_tree(work.parent / "public-git")),
            "controller": digest({path.name: digest(path.read_bytes()) for path in Path(__file__).parent.glob("*.py")})}
    return _Review(engine, plan, pending, request, schema, access)


def _operator(project, run, reason, expected=None, *, required_raw_sha256=None):
    from .engine import WorkflowEngine

    _require(re.fullmatch(r"[A-Za-z0-9_-]+", run) and 0 < len(reason.strip()) <= 4096,
             "Research re-review requires an exact run and a bounded owner attestation")
    required = sorted(required_raw_sha256 or ())
    _require(all(re.fullmatch("[0-9a-f]{64}", sha) for sha in required) and len(set(required)) == len(required),
             "Required raw response hashes must be distinct lowercase SHA-256 digests")
    check_project_format(project)
    store = Store(project, readonly=expected is None)
    try:
        with (file_lock(store.root / "controller.lock", blocking=False, existing=True),
              file_lock(store.root / "config.lock", blocking=False, existing=True), store.connect() as db):
            db.execute("BEGIN" if expected is None else "BEGIN IMMEDIATE")
            previous = _authorization(store, db, run)
            if previous:
                _require(expected == previous["plan_sha256"] and reason == previous["plan"]["operator_attestation"]
                         and required == previous["plan"].get("required_raw_sha256"),
                         "Research re-review already has its one exact authorization")
                return previous
            # Construct only the read-side controller services. Engine startup prepares
            # runtime and recovery state, which an operator quote must never change.
            engine = object.__new__(WorkflowEngine)
            engine.store, engine.config = Store(project, readonly=True), ConfigStore(project)
            engine.artifacts = ArtifactStore(store.root, readonly=True)
            engine.authoring = SimpleNamespace(candidates=CandidateWorkspace(engine.store, None))
            engine.authority = WorkflowAuthority(engine)
            review = _rebuild(engine, db, run, reason, required_raw_sha256=required)
            _require(_empty_child(store, db, review), "Research re-review child already has dispatch evidence")
            receipt = {"status": "eligible" if expected is None else "authorized", "plan": review.plan,
                       "plan_sha256": digest(review.plan)}
            if expected is not None:
                _require(expected == receipt["plan_sha256"], "Research re-review quote is stale")
                _record(store, db, run, review.slot, "authorized", receipt)
            return receipt
    except _BAD_EVIDENCE:
        raise StateConflict("Research re-review evidence is unavailable or malformed", phase=STAGE) from None


def prepare(project, run, reason, *, required_raw_sha256=None):
    return _operator(project, run, reason, required_raw_sha256=required_raw_sha256)


def authorize(project, run, reason, expected, *, required_raw_sha256=None):
    _require(re.fullmatch("[0-9a-f]{64}", expected), "Research re-review requires the exact quote SHA-256")
    return _operator(project, run, reason, expected, required_raw_sha256=required_raw_sha256)


def _rebuild(engine, db, run, reason, *, required_raw_sha256=(), prior=None, spent=False):
    pending = _get(engine.store, db, run)(PENDING)
    _require(isinstance(pending, dict), "There is no current sealed research candidate")
    ref = CandidateRef.model_validate(pending["candidate"])
    data = engine.authoring.candidates.record(ref)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        required = prior.get("required_raw_sha256", ()) if prior is not None else required_raw_sha256
        return _quote(engine, db, run, reason, required_raw_sha256=required, prior=prior, spent=spent)


def _empty_child(store, db, review):
    run, child = review.run, review.plan["child"]
    return (not any(store.checkpoint_keys_db(db, run, prefix=prefix + child)
                    for prefix in ("infra/", "invocation/", "provider-result/", "presentation/", "materials/"))
            and not db.execute("SELECT 1 FROM events WHERE run_id=? AND kind='agent.started' "
                               "AND json_extract(data,'$.operation')=?", (run, child)).fetchone())


def _spent(review, authorization, controller):
    plan = review.plan
    return {"version": 1, "quote": authorization["plan_sha256"], "parent_rejection": plan["parent_rejection"],
            "seal": plan["seal"], "operation": plan["child"], "controller": controller,
            "logical_attempt": digest([plan["child"], plan["seal"], authorization["plan_sha256"], controller["epoch"]])}


def _guard(review, db, get):
    plan, slot = review.plan, review.slot
    auth, spent = get(slot + "/authorized"), get(slot + "/spent")
    _require(auth and auth["plan"] == plan and auth["plan_sha256"] == digest(plan)
             and spent and spent["controller"]["epoch"] and spent == _spent(review, auth, spent["controller"])
             and not get("control/cancel") and _sources(review.engine.store, db, review.run, get) == plan["authority"]
             and all(digest(get(key)) == value for key, value in plan["history"].items()),
             "Research re-review lost its spent authorization or original evidence")
    return auth, spent


def ticket_parent(router, db, get, rows, run, stage, operation, request_hash, access):
    if not operation.endswith(CHILD) or not operation.startswith(LEGACY):
        return operation, None
    review = _SCOPE.get()
    _require(review is not None and (router.store.root, run, stage, operation, request_hash, access) ==
             (review.engine.store.root, review.run, "review", review.plan["child"], review.plan["request"], review.access),
             "Research re-review ticket requires the exact spent controller request")
    auth, spent = _guard(review, db, get)
    data = get("workspace-candidate/" + access.candidate.id)
    _require(_candidate_preimage(data) == review.plan["candidate_preimage"]
             and not data.get("gates", {}).get("research_review") and not data.get("acceptance"),
             "Research re-review ticket lost its original candidate lifecycle")
    _require(require_controller_lock(router.store.root) == spent["controller"],
             "Research re-review dispatch belongs only to the spending controller")
    rows.update({key: get(key) for key in review.plan["history"]})
    rows.update({review.slot + "/authorized": auth, review.slot + "/spent": spent})
    return review.plan["parent"], spent["logical_attempt"]


def _scoped(store, run, operation):
    review = _SCOPE.get()
    if review is not None and (store.root, run, operation) == (review.engine.store.root, review.run, review.plan["child"]):
        return review


def pinned_presentation(store, run, operation):
    return _scoped(store, run, operation) is not None


def verify_presentation(store, run, operation, prepared):
    if review := _scoped(store, run, operation):
        _require(ArtifactStore.reference(prepared.record(), "prepared_context") == review.plan["v9_presentation"],
                 "Prepared research request differs from the authorized v9 presentation")


def _verify_materials(review, attempt, material):
    plan = review.plan
    _check_materials(review.engine.store, review.run, attempt, review.work, material, plan["v9_projection"],
                     RESEARCH_CONTEXT_VERSION, strict_schema(review.schema), plan["provider"]["fingerprint"])
    _require(digest(_tree(review.work.parent / "public-git")) == plan["public_git"]
             and material["capability"]["binary"] == plan["provider"]["binary_sha256"],
             "Research reviewer executable or public Git projection changed")


def verify_materials(store, run, operation, attempt, material):
    if review := _scoped(store, run, operation):
        _verify_materials(review, attempt, material)


def _child(review, db, get):
    plan, operation = review.plan, review.plan["child"]
    _, spent = _guard(review, db, get)
    _require(not get(review.slot + "/failure"), "Research child was already recorded without a verified result")
    saved = get("invocation/" + operation)
    receipt = saved if "ordinary_transport" in saved else saved["provider_receipt"]
    transport = receipt["ordinary_transport"]
    attempt = receipt["attempt"]
    provider = plan["provider"]
    claim_key = "infra/" + operation + "/" + provider["provider"]
    result_key = "provider-result/" + operation
    material_key = "materials/" + operation
    presentation_key = "presentation/" + operation + "/" + receipt["identity"]
    claim, published = get(claim_key), get(result_key)
    material, presentation = get(material_key), get(presentation_key)
    _require(attempt and attempt != plan["parent_attempt"] and claim["controller"] == spent["controller"]
             and claim["attempt"] == published["attempt"] == attempt
             and claim["logical_attempt"] == transport["logical_attempt"] == spent["logical_attempt"]
             and transport["selection"] == provider["fingerprint"] and transport["kind"] == provider["kind"]
             and transport["request"] == plan["request"] and transport["schema"] == plan["schema"]
             and published["ordinary_transport"] == transport and claim["status"] == "completed"
             and presentation == {"identity": receipt["identity"], "artifact": plan["v9_presentation"]}
             and receipt["review_inputs_hash"] == material["review_inputs"]["hash"],
             "Child publication is not the exact physical result of the spent research authorization")
    review.engine.artifacts.bytes(presentation["artifact"])
    _verify_materials(review, attempt, material)
    evidence = {key: digest(get(key)) for key in
                (claim_key, result_key, material_key, presentation_key, "provider-cleanup/" + attempt)}
    return saved, evidence


def normalization(engine, run, operation, result):
    review = _scoped(engine.store, run, operation)
    if not review:
        return None
    store = engine.store
    key = "invocation/" + operation
    with store.connect() as db:
        db.execute("BEGIN")
        saved, evidence = _child(review, db, _get(store, db, run))
    _require(saved["result"] == result.model_dump() and "ordinary_transport" in saved,
             "Research child normalization requires its raw managed response")

    def publish(db, updates):
        get = _get(store, db, run)
        record = updates[key]
        _guard(review, db, get)
        _require(set(updates) == {key} and get(key) == saved and not get(review.slot + "/verdict")
                 and all(digest(get(name)) == value for name, value in evidence.items())
                 and record["result"] == saved["result"] and record["artifact"] == saved["artifact"]
                 and record["provider_receipt"]["ordinary_transport"] == saved["ordinary_transport"],
                 "Research child normalization lost its exact managed response or would replace prior evidence")
        return {}

    return publish


def _proof(review, body):
    return {"version": 1, "basis": review.request["controller_review_basis"], "review": body,
            "review_hash": digest(body), "operation": review.plan["child"], "owned_candidate": review.pending["document"]}


def _verdict(review, db, get, saved, evidence):
    _, spent = _guard(review, db, get)
    _require("provider_receipt" in saved and "ordinary_transport" not in saved and not saved.get("recovered_from"),
             "Research verdict requires a normalized child invocation")
    return {"version": 1, "spent": digest(spent), "approved": saved["result"]["approved"],
            "review": digest(saved["result"]), "invocation": digest(saved), "evidence": evidence}


def _record_verdict(review, result):
    from .issues import IssueLedger
    from .plan_review_recovery import PlanReviewRecovery

    engine, run, slot = review.engine, review.run, review.slot
    store = engine.store
    body = result.model_dump()
    proof = _proof(review, body)
    key = "authority/reviews/" + proof["review_hash"]
    with store.connect() as db:
        db.execute("BEGIN")
        get = _get(store, db, run)
        saved, evidence = _child(review, db, get)
        verdict = _verdict(review, db, get, saved, evidence)
        previous = get(slot + "/verdict")
    _require(saved["result"] == body, "Research verdict differs from the verified child")
    if previous:
        _require(previous == verdict and result.approved and store.get(run, key) == proof,
                 "Retained research verdict changed")
        return

    def publish(db, _):
        get = _get(store, db, run)
        _guard(review, db, get)
        _require(get("invocation/" + review.plan["child"]) == saved and not get(slot + "/verdict")
                 and all(digest(get(name)) == value for name, value in evidence.items()),
                 "Research verdict lost the normalized child completion")
        old = get(key)
        if old is not None:
            _require(old == proof or (not result.approved and proof["review_hash"] == review.plan["parent_rejection"]
                                      and old == {**proof, "operation": review.plan["parent"]}),
                     "Research verdict would replace a different authority receipt")
        _record(store, db, run, slot, "verdict", verdict)
        if not result.approved:
            _record(store, db, run, slot, "finished", {"status": "rejected", "verdict": digest(verdict)})
            store._update_run(db, run, status="PAUSED", pause_reason="Independent research re-review rejected the report",
                              last_error=PAUSED)
        return {key: proof} if old is None else {}

    IssueLedger(store, engine.artifacts).record(run, PlanReviewRecovery(engine).issue_scope(run, review.plan["parent"]),
                                               result, review.request, publication=publish)


def _pause(engine, run, reason):
    row = engine.store.run(run)
    if row["status"] != "PAUSED" or row["data"].get("pause_reason") != reason:
        engine.store.update(run, status="PAUSED", pause_reason=reason, last_error=PAUSED)
    return engine.store.run(run)


def _failure(engine, run, slot, error):
    store = engine.store
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        get = _get(store, db, run)
        auth, spent = get(slot + "/authorized"), get(slot + "/spent")
        if (not spent or get(slot + "/finished") or get(slot + "/failure")
                or get("provider-result/" + auth["plan"]["child"])):
            return
        plan = auth["plan"]
        claim = get("infra/" + plan["child"] + "/" + plan["provider"]["provider"]) or {}
        attempt = claim.get("attempt")
        _record(store, db, run, slot, "failure", {"spent": digest(spent), "attempt": attempt,
            "provider_failure": get("provider-failure/" + attempt) if attempt else None,
            "status": "invalid_structured_response" if isinstance(error, InvalidStructuredResponse)
                      else "dispatch_unconfirmed", "code": getattr(error, "code", None)})


async def _run(engine, run, auth):
    from .providers import ProviderRouter

    store, plan = engine.store, auth["plan"]
    slot = PREFIX + plan["parent"]
    _require(isinstance(engine.agent, ProviderRouter), "Research re-review requires its ordinary native provider")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        get = _get(store, db, run)
        spent = get(slot + "/spent")
        complete = get("provider-result/" + plan["child"])
        if spent and not complete:
            return None
        review = _rebuild(engine, db, run, plan["operator_attestation"], prior=plan, spent=bool(spent))
        _require(review.plan == plan, "Authorized research re-review evidence changed")
        if not spent:
            _require(_empty_child(store, db, review) and get(slot + "/authorized") == auth,
                     "Research re-review already has a child dispatch or a different authorization")
            spent = _spent(review, auth, require_controller_lock(store.root))
            _record(store, db, run, slot, "spent", spent)
            store._update_run(db, run, status="RUNNING", pause_reason=None)
    ref = review.access.candidate
    data = engine.authoring.candidates.record(ref)
    token = _SCOPE.set(review)
    try:
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            args = ("review", review.request, review.schema, review.work, run, plan["child"])
            if not complete:
                await engine._invoke_once(*args, fresh=True, interactive_retry=False, workspace_access=review.access)
            with store.connect() as db:
                db.execute("BEGIN")
                saved, _ = _child(review, db, _get(store, db, run))
            cfg, execution, identity, result, raw = engine._retained_ordinary_completion(
                *args, review.access, plan["source"], saved)
            engine.authority.validate(run, result, review.request)
            if raw:
                engine._record_invocation(run, plan["child"], "review", review.request, review.schema, result,
                    review.work, plan["source"], identity, cfg, execution, review.access, None, None, None)
            _record_verdict(review, result)
            if result.approved:
                engine._accept_candidate_research(run, Path(review.pending["integration"]), review.pending, ref,
                                                  review.pending["document"], result, plan["authority"], rereview=review)
    finally:
        _SCOPE.reset(token)
    return store.run(run)


async def startup(engine, requested, *, provider, allow_resume):
    store, run = engine.store, requested["id"]
    with store.connect() as db:
        auth = _authorization(store, db, run)
        if auth is None:
            return None
        slot = PREFIX + auth["plan"]["parent"]
        finished = _get(store, db, run)(slot + "/finished")
        if finished and finished["status"] == "approved":
            return None
    if not allow_resume or finished:
        return requested
    require_controller_lock(store.root)
    try:
        _require(provider in (None, auth["plan"]["provider"]["provider"]),
                 "Explicit provider differs from the authorized research reviewer")
        with file_lock(store.root / "config.lock", blocking=False, existing=True):
            resumed = await _run(engine, run, auth)
        if resumed is not None:
            return resumed
        _failure(engine, run, slot, None)
        failure = store.get(run, slot + "/failure") or {}
        reason = ("Research re-review response failed validation" if failure.get("status") == "invalid_structured_response"
                  else "Research re-review was spent without a complete managed verdict")
        return _pause(engine, run, reason)
    except asyncio.CancelledError:
        if not store.get(run, slot + "/finished"):
            _pause(engine, run, "Research re-review interrupted. Resume can verify a retained child result.")
        raise
    except _REVIEW_ERRORS as exc:
        if store.get(run, slot + "/spent"):
            _failure(engine, run, slot, exc)
            reason = exc.requirement.reason if isinstance(exc, StateConflict) else (
                "Research re-review response failed validation" if isinstance(exc, InvalidStructuredResponse)
                else "Research re-review remains paused for verified child evidence")
            return _pause(engine, run, reason)
        # Keep the original pause and exhaustion evidence available for revalidation.
        store.event(run, "research_rereview.blocked", {"code": getattr(exc, "code", "unavailable_evidence"),
                    "reason": exc.requirement.reason if isinstance(exc, StateConflict) else "Exact inputs unavailable"})
        return store.run(run)
