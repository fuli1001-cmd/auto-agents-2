"""One operator-authorized read-only child of an exhausted coverage review."""
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from .artifacts import ArtifactStore
from .candidate_workspace import CandidateRef, CandidateWorkspace, WorkspaceAccess, source_identity_scope
from .config import ConfigStore
from .context import ContextBuilder
from .delivery_review_correction import retry_request, state_key
from .errors import AA2Error, InvalidStructuredResponse, PostCommitError, RecoveryPathExhausted
from .faults import StateConflict
from .models import IntakeMetadata, ReviewResult, strict_schema
from .ordinary_managed_launch import require_controller_lock
from .review_materials import _file, _tree
from .state_connection import check_project_format
from .store import Store
from .util import digest, file_lock

PREFIX = "coverage-rereview/"
STAGE = "coverage_review"
EXHAUSTION = "recovery/path-exhausted"
INTAKE = "candidate/clarify"
RECONCILED = object()
_SCOPE = ContextVar("coverage_rereview_dispatch", default=None)
_CONTROLLER = ContextVar("coverage_rereview_controller", default=None)
_INVALID = {"status": "invalid_structured_response"}


class Paused(AA2Error):
    code = "COVERAGE_REREVIEW_PAUSED"


@dataclass(frozen=True)
class Review:
    engine: object
    run: str
    operation: str
    request: dict
    schema: type
    work: Path
    access: WorkspaceAccess

    @property
    def slot(self):
        return PREFIX + self.operation

    @property
    def child(self):
        return self.operation + "/operator-rereview/1"


def _require(condition, reason):
    if not condition:
        raise StateConflict(reason, phase=STAGE)


def _get(store, db, run):
    return partial(store.checkpoint_get_db, db, run)


def _record(store, db, run, key, value, event):
    store._put(db, run, key, value, coverage_rereview=True)
    store._event(db, run, "coverage_rereview." + event, {"key": key})


def _active(store, db, run):
    get = _get(store, db, run)
    records = [key for key in store.checkpoint_keys_db(db, run, prefix=PREFIX)
               if key.endswith("/authorized") and get(key.removesuffix("/authorized") + "/finished") is None]
    _require(len(records) <= 1, "Competing coverage re-review authorizations")
    if records:
        key, = records
        authorization = get(key)
        _require(key == PREFIX + authorization["plan"]["operation"] + "/authorized"
                 and authorization["plan"]["run"] == run
                 and authorization["plan_sha256"] == digest(authorization["plan"]),
                 "Coverage re-review authorization changed")
        return authorization


def _material_identity(row, store, run, attempt, workspace, candidate):
    """Compare retained inputs by file role; attempt scratch has already been released."""
    from .review_materials import ReviewMaterials

    return material_identity(row, store, run, attempt, ReviewMaterials.for_candidate(store, candidate, workspace))


def material_identity(row, store, run, attempt, inputs):
    """Check the same immutable mounts for readers and a writer's public Git view."""
    manifest = row["review_inputs"]
    _require(manifest["version"] == inputs.comparison and manifest["workspace"] == str(inputs.workspace)
             and manifest["hash"] == digest({k: v for k, v in manifest.items() if k != "hash"}),
             "Coverage review material manifest changed")
    attempt_root = store.root / "attempts" / run / attempt
    artifacts = store.root / "artifacts"
    files = dict(manifest["files"])
    prompt = files.pop(str(attempt_root / "prompt.txt"))
    schema = files.pop(str(attempt_root / "schema.json"))
    _require(prompt["sha256"] == row["prompt_hash"] and prompt["mode"] == schema["mode"] == 0o600,
             "Coverage prompt or schema material changed")
    projection = {}
    modes = {}
    for name, entry in files.items():
        path = Path(name)
        relative = path.relative_to(artifacts)
        _require(len(relative.parts) == 2 and re.fullmatch("[0-9a-f]{64}", path.name)
                 and relative.parts[0] == path.name[:2] and entry["sha256"] == path.name
                 and _file(path, inputs.comparison, store.root, archive=True) == entry,
                 "Admitted coverage attachment changed")
        projection[relative.as_posix()] = entry
        if inputs.comparison == 2:
            # v2 normalizes public Git modes. Operator approval still binds exact attachment access.
            modes[relative.as_posix()] = path.lstat().st_mode
    _require(manifest["projections"] == ({str(attempt_root / "artifact-view"): projection} if files else {})
             and inputs.snapshot == manifest["snapshot"],
             "Coverage artifact projection or source snapshot changed")
    bundle = {k: v for k, v in row.items() if k not in {"review_inputs", "input", "materials"}}
    if modes:
        bundle["artifact_modes"] = modes
    bundle["input"] = dict(row["input"])
    if row["presentation"] == "referenced_full_prompt":
        # The reference contains the new attempt's prompt path. The full prompt
        # entry above binds its bytes, mode and exact role.
        bundle["input"].pop("hash")
        bundle["input"].pop("characters")
    bundle["materials"] = []
    for entry in row["materials"]:
        name = entry["location"]
        expected = prompt if entry["purpose"] == "prompt" and name == str(attempt_root / "prompt.txt") else files[name]
        _require(entry["hash"] == expected["sha256"], "Coverage delivery attachment changed")
        bundle["materials"].append({**entry, "location": "prompt.txt" if expected is prompt else name})
    return digest([bundle, manifest["snapshot"], prompt, schema, projection])


def _presentation(review, get, operation, identity):
    from .context_plan import CONTEXT_VERSION

    key = "presentation/" + operation + "/" + identity
    row = get(key)
    artifacts = review.engine.artifacts
    _require(row and row["identity"] == identity, "Missing original frozen coverage presentation")
    if artifacts.json(row["artifact"])["version"] in {"context-v1", "context-v2", "context-v3",
                                                      "context-v4", "context-v5", "context-v7"}:
        key += "/" + CONTEXT_VERSION
        row = get(key)
    _require(row and row["identity"] == identity and artifacts.json(row["artifact"])["version"] == CONTEXT_VERSION,
             "Coverage review lacks the exact current frozen presentation")
    return key, row


def _history(review, db, get, selection, *, replay):
    from . import ordinary_coverage_recovery as ordinary
    from .review_authority import VERSION

    engine, run, operation = review.engine, review.run, review.operation
    owner = "proposal/" + digest([STAGE, operation])
    counter = "proposal-recovery/count/" + owner
    key = state_key(engine, run, STAGE, operation, review.request, review.schema, review.work, review.access)
    state, exhausted = get(key), get(EXHAUSTION)
    expected_validation = {"code": "incomplete_or_duplicate_coverage", "contract": "review_authority", "version": VERSION}
    _require(state and state.get("version", 1) == 1 and state.get("phase") == "rejected"
             and state.get("authority_rejections") == 2 and state.get("attempt") == 1 and get(counter) == 2
             and not state.get("legacy_question_keys") and state.get("authority_validation") == expected_validation
             and exhausted and exhausted.get("excluded_actions") == {owner: {"evidence": key}},
             "Coverage re-review requires the exact twice-rejected exhausted request")
    source = ordinary._Source(engine, run, operation, review.request, review.schema, review.work,
                              review.access, key, state, "operator")
    first, work_hash = ordinary._failure(source, get, observation="permit_active", validation=expected_validation)
    ordinary._failure(source, get, count=2, validation=expected_validation)
    rows = {key: state, counter: 2, EXHAUSTION: exhausted}
    completed = replace(source, state={**state, "active": state["permit_active"], "phase": "completed"})
    permit = ordinary._permit(completed, db, get, rows, first, work_hash, completed=True)
    cycle = get("recovery/cycles/" + permit["cycle_id"])
    _require(permit.get("outcome") == _INVALID and cycle.get("phase") == "completed"
             and cycle.get("outcomes") == _INVALID and cycle.get("permits") == [state["permit"]],
             "Original coverage correction is not durably exhausted")
    for permit_key, item in engine.store.checkpoint_rows_db(db, run, prefix="recovery/permits/"):
        _require(permit_key == state["permit"] or (item.get("phase") not in {"reserved", "started"}
                 and item.get("action", {}).get("budget_owner") != owner),
                 "A competing recovery permit owns this run or coverage request")
    for request_key, item in engine.store.checkpoint_rows_db(db, run, prefix="proposal-recovery/requests/"):
        _require(request_key == key or item.get("active", {}).get("failure", {}).get("origin_id") != owner,
                 "A different proposal recovery request already owns this coverage review")
    retry = operation + "/response-retry/1"
    first_feedback = first["evidence"]["response_contract"]["authority_validation"]
    corrected = replace(source, operation=retry, request=retry_request(review.request, review.schema,
                        {"authority_validation": first_feedback}, 1))
    parent_logical = digest([operation, review.access.input_seal])
    retry_logical = digest([retry, review.access.input_seal, first["id"]])
    attempts, identities, presentations, materials = [], [], [], []
    for current, logical in ((source, parent_logical), (corrected, retry_logical)):
        identity, attempt = ordinary._rejected_transport(current, engine, db, get, rows, logical, work_hash,
                            selection=selection["fingerprint"], allow_alias=replay and current is source)
        presentation, frozen = _presentation(review, get, current.operation, identity)
        from .response_fields import delivered_schema
        view = engine.artifacts.json(frozen["artifact"])
        wire = delivered_schema(review.schema, current.request, view)
        schema_file_hash = digest(json.dumps(wire, ensure_ascii=True, indent=2) + "\n")
        rows[presentation] = frozen
        material_key = "materials/" + current.operation
        material = rows[material_key] = get(material_key)
        schema_file = str(engine.store.root / "attempts" / run / attempt / "schema.json")
        _require(material["schema_hash"] == digest(wire)
                 and material["review_inputs"]["files"][schema_file]["sha256"] == schema_file_hash
                 and material["capability"]["profile"] == selection["fingerprint"],
                 "Historical coverage material lost its exact schema or provider")
        materials.append(_material_identity(material, engine.store, run, attempt, review.work, review.access.candidate))
        attempts.append(attempt)
        identities.append(identity)
        presentations.append(presentation)
    _require(attempts[0] != attempts[1] and identities[0] != identities[1],
             "Coverage review requires two distinct rejected physical requests")
    provider = selection["provider"]
    expected_infra = {"infra/" + op + "/" + provider for op in (operation, retry)}
    expected_invocations = set()
    expected_results = set()
    if replay:
        expected_infra.add("infra/" + review.child + "/" + provider)
        expected_invocations = {"invocation/" + op for op in (operation, review.child)}
        expected_results = {"provider-result/" + review.child}
    for namespace, expected in (("infra/", expected_infra), ("invocation/", expected_invocations),
                                ("provider-result/", expected_results)):
        keys = engine.store.checkpoint_keys_db(db, run, prefix=namespace + operation)
        _require(all(k in expected for k in keys if k.startswith(namespace + operation + "/")
                     or k == namespace + operation), "Unexpected coverage review attempt or sibling")
    # The logical alias is checked against the exact normalized child separately.
    rows.pop("invocation/" + operation)
    return rows, attempts, presentations[0], materials[0], work_hash


def _check_sources(review, get, pending):
    from .verification import verification_operation

    engine, ref = review.engine, review.access.candidate
    commands = engine._intake_coverage_commands(IntakeMetadata.model_validate(pending["metadata"]), engine.config.load())
    environment_key = "candidate-environment/" + ref.id
    environment = get(environment_key)
    keys = ["coverage_checks", "verify/checks", environment_key]
    batch = None
    if commands and environment and environment.get("status") == "completed":
        from .environment import Environment

        try:
            raw = environment["environment"]
            prepared = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
            binding = engine.authoring.candidates.execution_binding(ref, commands, environment=prepared.execution_binding())
        except (AA2Error, OSError, KeyError, TypeError, ValueError):
            pass  # Unusable prior proof cannot satisfy the approval gate.
        else:
            batch = "candidate-verification/" + digest([binding.model_dump(), verification_operation.get()])
            keys.append(batch)
    return commands, environment, batch, {key: digest(get(key)) for key in keys}


def _quiescent(engine, db, run, get, allowed_pending, *, accepted=False):
    from .clarify_anchor_recovery import _native_refusal, _processes
    from .output_limit_recovery import Incident

    _processes(engine.store.root)
    keys = ("control/cancel", "recovery/active", "replanning/pending", "delivery/journal",
            "environment/prerequisite-wait", "environment/prerequisite-queue", "plan_revision/pending-handoff",
            "candidate/readme", "provider_research", "plan")
    if not accepted:
        keys += ("clarify",)
    _require(not any(get(key) for key in keys) and not Incident(engine.store, run).active()
             and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                (run,)).fetchone(), "Cancellation, a competing workflow owner or an unanswered question blocks coverage re-review")
    for key, row in engine.store.checkpoint_rows_db(db, run, prefix="infra/"):
        if isinstance(row, dict) and (row.get("pending") or row.get("status") in {"starting", "invoking", "running"}):
            _require(key in allowed_pending, "Another managed invocation is unresolved")
    for key, ref in engine.store.checkpoint_rows_db(db, run, prefix="provider-failure/"):
        evidence = engine.artifacts.json(ref)
        _require(evidence["run_id"] == run and key == "provider-failure/" + evidence["attempt"]
                 and not _native_refusal(evidence), "Recorded or unresolved provider refusal blocks coverage re-review")


def _sealed_anchor_provenance(store, db, run, get, pending, ref):
    question = pending.get("anchor_successor")
    if question is None:
        return None
    from . import clarify_anchor_recovery as anchor

    permit = anchor._permit(store, db, run, question)
    _require(permit is not None and permit.candidate == ref.id and permit.spec.model_dump() == pending["spec"]
             and get(anchor.SEQUENCE) == permit.spec.generation,
             "Coverage re-review lost the sealed successor's original authorization")
    history = get(anchor.OWNER + "-history/" + permit.original_owner)
    materialization = get(anchor._materialization_key(permit))
    row = db.execute("SELECT answer, superseded FROM questions WHERE run_id=? AND id=?", (run, question)).fetchone()
    stable = ("request", "input", "authority_sources", "integration", "baseline_hash", "base", "output_protocol")
    _require(history and digest(history) == permit.original_owner
             and history["phase"] == "authoring"
             and all(history[key] == pending[key] for key in stable)
             and materialization == {"version": 1, "candidate": ref.id, "permit": digest(permit.model_dump())}
             and row is not None and row[0] is None and row[1] == 1,
             "Coverage re-review lost the sealed successor's retained intake and materialization")
    return digest([permit.model_dump(), history, materialization])


def _plan(engine, db, run, reason, *, startup=False, authorized=None):
    from .engine import WorkflowEngine
    from .ordinary_provider_ticket import _phase_owner, coverage_source

    get = _get(engine.store, db, run)
    current = db.execute("SELECT id,status,stage,data FROM runs WHERE status NOT IN ('SUCCEEDED','CANCELLED') "
                         "ORDER BY created DESC LIMIT 1").fetchone()
    _require(current and current["id"] == run and current["stage"] == STAGE
             and (current["status"] in {"PAUSED", "RUNNING"} if startup else
                  current["status"] == "PAUSED" and json.loads(current["data"]).get("last_error") == RecoveryPathExhausted.code),
             "Coverage re-review requires the current paused coverage stage")
    pending = get(INTAKE)
    spec = pending["spec"]
    ref = CandidateRef.model_validate(pending["candidate"])
    work = Path(ref.source)
    integration = engine.store.root / "worktrees" / run / "integration"
    operation = "coverage-review/" + str(spec["generation"] - 1)
    access = WorkspaceAccess(mode="read_only", purpose=STAGE, candidate=ref, input_seal=ref.seal)
    candidates = engine.authoring.candidates
    record = candidates.record(ref)
    replay = bool(authorized and get(PREFIX + operation + "/spent"))
    approval = get("invocation/" + operation)
    progress = replay and approval and approval.get("recovered_from") == operation + "/operator-rereview/1"
    review_body = pending.get("review")
    _require(type(spec["generation"]) is int and spec["generation"] >= 1 and spec == record["spec"]
             and ref.run == run and spec["run"] == run and not pending.get("integrated")
             and pending["output_protocol"] == "workspace-files-v1"
             and pending["integration"] == str(integration) and integration.resolve(strict=True) == integration
             and (pending["phase"] == "sealed" and review_body is None
                  or progress and review_body == approval.get("result")
                  and pending["phase"] in {"sealed", "accepted", "review_rejected"})
             and (record["status"] == "EXECUTION_AUTHORIZED"
                  or progress and record["status"] in {"ACCEPTED", "COMMITTED"})
             and (progress or not record.get("acceptance"))
             and digest([pending["request"], pending["authority_sources"]]) == pending["input"],
             "Coverage re-review lost the current sealed intake owner")
    WorkflowEngine._require_intake_binding(engine, run, pending)
    anchor_provenance = _sealed_anchor_provenance(engine.store, db, run, get, pending, ref)
    with source_identity_scope(ref, spec["sensitive_paths"], record["placeholders"]):
        raw = WorkflowEngine._coverage_request(engine, pending["request"], pending["metadata"], ref)
        request, schema = WorkflowEngine._prepare_invocation_context(engine, STAGE, raw, ReviewResult,
                                                                     work, run, operation, access)
        review = Review(engine, run, operation, request, schema, work, access)
        selection = engine.config.resolve_ordinary(STAGE)
        rows, attempts, presentation, material, work_hash = _history(review, db, get, selection, replay=replay)
        if not progress:
            with coverage_source(engine.store, ref, operation):
                _phase_owner(engine, get, {}, STAGE, request, schema, work, run, operation, access, record)
        from . import contract_reentry
        revision = request["controller_review_basis"].get("revision")
        active_contract = contract_reentry.state(get)
        _require(not active_contract or revision and revision.get("owner") == "clarify"
                 and revision.get("binding") == active_contract["binding"],
                 "Coverage re-review differs from the active intake revision")
        _quiescent(engine, db, run, get, {key for key in rows if key.startswith("infra/")})
        _, _, _, checks = _check_sources(review, get, pending)
        rows.update({key: get(key) for key in checks})
        proof = pending.get("coverage_execution")
        if authorized and not authorized["plan"]["intake_proof"] and proof:
            # Only the already quoted exact batch may be copied into the normal
            # intake slot by the ordinary gate after this child is normalized.
            _require(progress and proof == _reusable_checks(review, get, pending, validate=False),
                     "Coverage verification proof changed")
            proof = None
        plan = {"version": 1, "run": run, "operation": operation, "child": review.child,
                "operator_attestation": reason, "candidate": ref.id, "seal": ref.seal,
                "intake": digest([spec, pending["input"], pending["metadata"], pending["base"],
                                  pending["baseline_hash"], record["execution_gate"], get("skills/policy")]),
                "source": work_hash, "basis": request["controller_review_basis"]["hash"],
                "request": digest([request, strict_schema(schema)]), "schema": digest(strict_schema(schema)),
                "provider": {key: selection[key] for key in ("provider", "kind", "fingerprint")},
                "presentation": presentation, "materials": material,
                "anchor_provenance": anchor_provenance, "contract_reentry": digest(active_contract),
                "public_git": digest(_tree(work.parent / "public-git")),
                "attempts": attempts, "history": {key: digest(value) for key, value in rows.items()},
                "check_evidence": checks, "intake_proof": digest(proof) if proof else None,
                "controller": digest({path.name: digest(path.read_bytes())
                                      for path in Path(__file__).parent.glob("*.py")})}
    return plan, review, rows


def _operator(project, run, reason, expected=None):
    from .engine import WorkflowEngine
    from .recovery_policy import RecoveryPolicy
    from .workflow_authority import WorkflowAuthority

    _require(re.fullmatch(r"[A-Za-z0-9_-]+", run) and 0 < len(reason.strip()) <= 4096,
             "Coverage re-review requires an exact run and a bounded operator attestation")
    check_project_format(project)
    store = Store(project, readonly=expected is None)
    config = ConfigStore(project)
    try:
        with (file_lock(store.root / "controller.lock", blocking=False, existing=True),
              file_lock(store.root / "config.lock", blocking=False, existing=True), store.connect() as db):
            db.execute("BEGIN" if expected is None else "BEGIN IMMEDIATE")
            engine = SimpleNamespace(store=store, config=config, artifacts=ArtifactStore(store.root, readonly=True),
                contexts=ContextBuilder(config.load().sensitive_paths),
                authoring=SimpleNamespace(candidates=CandidateWorkspace(store, None)),
                _intake_coverage_commands=WorkflowEngine._intake_coverage_commands)
            engine.authority = WorkflowAuthority(engine)
            engine.recovery_policy = RecoveryPolicy(engine)
            get = _get(store, db, run)
            if expected is not None:
                for key in store.checkpoint_keys_db(db, run, prefix=PREFIX):
                    if key.endswith("/authorized") and (previous := get(key))["plan_sha256"] == expected:
                        _require(previous["plan"]["operator_attestation"] == reason and
                                 digest(previous["plan"]) == expected and previous["plan"]["run"] == run,
                                 "Coverage re-review authorization conflicts with the original attestation")
                        return previous
            plan, review, _ = _plan(engine, db, run, reason)
            receipt = {"status": "eligible" if expected is None else "authorized", "plan": plan,
                       "plan_sha256": digest(plan)}
            _require(get(review.slot + "/authorized") is None and _active(store, db, run) is None,
                     "Coverage re-review already has its one authorization")
            if expected is not None:
                _require(expected == receipt["plan_sha256"], "Coverage re-review quote is stale")
                _record(store, db, run, review.slot + "/authorized", receipt, "authorized")
            return receipt
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        raise StateConflict("Coverage re-review evidence is unavailable or malformed", phase=STAGE) from None


def prepare(project, run, reason):
    return _operator(project, run, reason)


def authorize(project, run, reason, expected):
    _require(re.fullmatch("[0-9a-f]{64}", expected), "Coverage re-review requires the exact quote SHA-256")
    return _operator(project, run, reason, expected)


def _spent(authorization, controller):
    return {"version": 1, "plan_sha256": authorization["plan_sha256"],
            "child": authorization["plan"]["child"], "controller": controller}


def _require_spent(authorization, receipt):
    controller = (receipt or {}).get("controller")
    _require(isinstance(controller, dict) and controller.get("epoch")
             and receipt == _spent(authorization, controller),
             "Coverage re-review reservation differs from its authorization")
    return controller


def superseded_reservation(artifacts, run, get, cleanups, key, claim):
    """Classify a retained rejected claim using its completed coverage re-review."""
    from .clarify_anchor_recovery import _native_refusal

    operation = claim.get("operation")
    if claim.get("stage") != STAGE or not isinstance(operation, str):
        return False
    match = re.fullmatch(r"(coverage-review/(?:0|[1-9][0-9]*))(/response-retry/1)?", operation)
    if not match:
        return False
    parent, retry = match.groups()
    slot, child = PREFIX + parent, parent + "/operator-rereview/1"
    authorization = get(slot + "/authorized") or {}
    plan = authorization.get("plan") or {}
    spent = get(slot + "/spent") or {}
    controller = spent.get("controller") or {}
    if (authorization.get("status") != "authorized" or authorization.get("plan_sha256") != digest(plan)
            or (plan.get("version"), plan.get("run"), plan.get("operation"), plan.get("child")) != (1, run, parent, child)
            or not controller.get("epoch") or spent != _spent(authorization, controller) or get(slot + "/rejected")):
        return False

    provider, kind, selection = (plan["provider"][name] for name in ("provider", "kind", "fingerprint"))
    attempt, attempts = claim.get("attempt"), plan.get("attempts", [])
    expected_claim = {"version": 1, "kind": "ordinary_shared_provider", "status": "reserved", "pending": True,
                      "role": "read_only", "run": run, "provider": provider}
    if (key != "infra/" + operation + "/" + provider or not attempt or len(attempts) != 2
            or attempts[0] == attempts[1] or attempt != attempts[1 if retry else 0]
            or any(claim.get(field) != value for field, value in expected_claim.items())):
        return False

    cleanup = cleanups.get(attempt) or {}
    failure_key = "provider-failure/" + attempt
    failure_ref = get(failure_key) or {}
    bound = {key: claim, "provider-cleanup/" + attempt: cleanup, failure_key: failure_ref}
    if (not cleanup or failure_ref.get("kind") != "provider_failure"
            or any(plan["history"].get(name) != digest(value) for name, value in bound.items())
            or (cleanup["operation"], cleanup["stage"], cleanup["provider"], cleanup["config_hash"], cleanup["outcome"])
            != (operation, STAGE, provider, selection, "error") or cleanup["supervisor"] != claim.get("process_record")):
        return False
    failure = artifacts.json(failure_ref)
    expected_failure = {"version": 1, "authority": "provider_failure_observation", "run_id": run, "attempt": attempt,
                        "stage": STAGE, "operation": operation, "provider": provider, "kind": kind,
                        "input_identity": cleanup["input_identity"], "phase": "structured_response",
                        "category": "controller_rejected", "returncode": 0, "terminal_count": 1,
                        "terminal_failure_count": 0, "projection_complete": True, "result_seen": True,
                        "decoder_finished": True}
    if any(failure.get(field) != value for field, value in expected_failure.items()) or _native_refusal(failure):
        return False
    return _approved_completion(artifacts, get, cleanups, authorization, spent)


def _approved_completion(artifacts, get, cleanups, authorization, spent):
    from .providers import ORDINARY_EXECUTION_PROTOCOL
    from .review_authority import valid_basis

    plan = authorization["plan"]
    run, parent, child = plan["run"], plan["operation"], plan["child"]
    provider, kind, selection = (plan["provider"][name] for name in ("provider", "kind", "fingerprint"))
    retry = parent + "/response-retry/1"
    saved = get("invocation/" + child) or {}
    body, receipt = saved.get("result") or {}, saved.get("provider_receipt") or {}
    review_hash = digest(body)
    if (body.get("approved") is not True or get(PREFIX + parent + "/finished") != {
            **spent, "disposition": "approved", "review_hash": review_hash}
            or get("provider-result/" + parent) is not None or get("provider-result/" + retry) is not None
            or get("invocation/" + retry) is not None
            or get("invocation/" + parent) != {**saved, "recovered_from": child}
            or "ordinary_transport" in saved or saved.get("recovered_from")
            or saved.get("execution_protocol") != ORDINARY_EXECUTION_PROTOCOL or saved.get("execution_provider") != provider
            or saved.get("candidate_seal") != plan["seal"] or receipt.get("version") != 1):
        return False

    published = get("provider-result/" + child) or {}
    transport = receipt.get("ordinary_transport") or {}
    physical = receipt.get("attempt")
    claim = get("infra/" + child + "/" + provider) or {}
    cleanup = cleanups.get(physical) or {}
    artifact = saved.get("artifact")
    expected_transport = {"version": 1, "kind": kind, "selection": selection, "request": plan["request"],
                          "schema": plan["schema"], "source_seal": digest(plan["seal"]),
                          "logical_attempt": digest([authorization["plan_sha256"], child, plan["seal"]]),
                          "engine_identity": saved.get("identity"), "access": saved.get("workspace_access"),
                          "owner": claim.get("owner")}
    expected_claim = {"version": 1, "kind": "ordinary_shared_provider", "status": "completed", "pending": False,
                      "role": "read_only", "run": run, "stage": STAGE, "operation": child, "provider": provider,
                      "attempt": physical, "controller": spent["controller"], "logical_attempt": transport.get("logical_attempt"),
                      "process_record": receipt.get("cleanup_record")}
    if (not physical or physical in plan["attempts"] or kind not in {"codex", "antigravity"}
            or transport != expected_transport or not all(transport.values())
            or any(claim.get(field) != value for field, value in expected_claim.items())
            or published.get("ordinary_transport") != transport or published.get("attempt") != physical
            or artifact != receipt.get("artifact") or artifact != published.get("artifact")
            or not cleanup or (cleanup["operation"], cleanup["stage"], cleanup["provider"], cleanup["config_hash"],
                               cleanup["outcome"], cleanup["supervisor"], cleanup["input_identity"])
            != (child, STAGE, provider, selection, "success", receipt.get("cleanup_record"), receipt.get("identity"))
            or not artifact or artifacts.json(artifact) != body):
        return False

    review_key = "authority/reviews/" + review_hash
    proof = get(review_key) or {}
    basis, document = proof.get("basis") or {}, get("clarify")
    return (bool(document) and proof == {"version": 1, "basis": basis, "review": body, "review_hash": review_hash,
                                        "operation": parent, "owned_candidate": document}
            and basis.get("scope") == STAGE and basis.get("hash") == plan["basis"] and valid_basis(basis)
            and get("authority/accepted/clarify") == {"version": 1, "artifact_hash": digest(document),
                                                     "review_hash": review_hash, "review_key": review_key})


def _check_plan(engine, db, run, authorization):
    plan, review, rows = _plan(engine, db, run, authorization["plan"]["operator_attestation"],
                               startup=True, authorized=authorization)
    _require(plan == authorization["plan"], "Authorized coverage inputs changed")
    return review, rows


def _pause_conflict(error):
    return Paused(error.requirement.reason if isinstance(error, StateConflict)
                  else "Coverage re-review could not revalidate its exact inputs")


def startup(engine, run, *, provider=None):
    """Check the pending owner before startup clears cancellation or enters other work."""
    from .contract_reentry import ACTIVE
    from .providers import ProviderRouter

    try:
        with engine.store.connect() as db:
            db.execute("BEGIN")
            auth = _active(engine.store, db, run)
            if not auth:
                return
            get = _get(engine.store, db, run)
            head = get((get(ACTIVE) or {}).get("head") or "") or {}
            pending = get(INTAKE) or {}
            if get("clarify") is None and not (pending.get("review") and head.get("review_hash") == digest(pending["review"])):
                _require(isinstance(engine.agent, ProviderRouter) and provider is None,
                         "Coverage re-review requires the bound ordinary provider and no provider override")
                slot = PREFIX + auth["plan"]["operation"]
                spent = get(slot + "/spent")
                if spent is not None:
                    _require_spent(auth, spent)
                    if get(slot + "/rejected"):
                        raise Paused("The authorized coverage re-review was rejected. Both original rejections remain recorded.")
                    if get("provider-result/" + spent["child"]) is None:
                        raise Paused("The coverage re-review reservation is spent without a complete provider publication.")
                review, _ = _check_plan(engine, db, run, auth)
                if spent is not None:
                    _child(review, auth, get)
                return auth
    except (AA2Error, OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        if isinstance(exc, Paused):
            raise
        raise _pause_conflict(exc) from None
    _require(isinstance(engine.agent, ProviderRouter) and provider is None,
             "Coverage re-review reconciliation requires the bound ordinary provider and no provider override")
    _reconcile_accepted(engine, run, auth)
    return RECONCILED


def _accepted_candidate(engine, run, pending, ref, data):
    from .candidate_workspace import AcceptanceReceipt, DocumentRef
    from .workspace import CandidateGit, git, tree_hash

    spec, artifacts = pending["spec"], engine.artifacts
    candidates = engine.authoring.candidates
    seal = candidates.verify_seal(ref, ref.seal)
    acceptance = AcceptanceReceipt.model_validate(artifacts.json(data["acceptance"]))
    gate = data["gates"][STAGE]
    observation = artifacts.json(gate)
    _require(acceptance.candidate == ref.id and acceptance.seal == ref.seal
             and acceptance.spec_hash == digest(spec) and acceptance.contracts == spec["contracts"]
             and artifacts.json(acceptance.metadata) == pending["metadata"]
             and acceptance.gates == data["gates"] and gate in data["gate_history"]
             and observation == {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": STAGE,
                                 "passed": True, "spec_hash": digest(spec), "evidence": observation["evidence"]}
             and len(observation["evidence"]) == 1 and artifacts.json(observation["evidence"][0]) == pending["review"],
             "Accepted clarification lost its sealed candidate acceptance or coverage gate")
    raw, = pending["metadata"]["document_refs"]
    document = DocumentRef.model_validate(raw)
    _require(document.path == f"docs/requirements/{run}.md" and document.seal == ref.seal
             and seal.entries[document.path]["object"] == document.object,
             "Accepted clarification document differs from its candidate seal")

    intent, baseline, commit = data["commit_intent"], data["baseline"], pending["commit"]
    target = f"refs/aa2/{run}/candidates/{ref.id}"
    integration = engine.store.root / "worktrees" / run / "integration"
    _require(baseline == artifacts.json(ref.baseline) and baseline["commit"] == pending["base"]
             and intent["version"] == 1 and intent["before"] == ""
             and data["commit"] == commit and intent["ref"] == target and intent["parents"] == [pending["base"]]
             and intent["seal"] == ref.seal and intent["acceptance"] == data["acceptance"]
             and pending["integration"] == str(integration) and integration.resolve(strict=True) == integration,
             "Accepted clarification lost its exact source commit binding")
    control = engine.store.root / "candidate-control" / run / ref.id
    observer = CandidateGit(engine.project, Path(ref.source), control, readonly=True)
    _require(observer.run("for-each-ref", "--format=%(objectname)", target).decode().strip() == commit,
             "Accepted clarification Git ref changed")
    observer.require_tree(intent["tree"], baseline, seal, artifacts)
    observer.require_commit(intent, commit)
    if data["status"] == "COMMITTED" and not pending.get("integrated"):
        _require(not data.get("handoff_intent") and tree_hash(integration) == pending["baseline_hash"]
                 and git(integration, "rev-parse", "HEAD") == pending["base"],
                 "Clarification integration baseline changed before recovery")
    else:
        handoff = data["handoff_intent"]
        _require(data["status"] == "INTEGRATED" and pending.get("integrated") is True
                 and data["handoff_receipt"] == {**handoff, "status": "completed"}
                 and all(handoff[key] == value for key, value in {"version": 1, "target": str(integration),
                     "before": pending["base"], "commit": commit, "tree": intent["tree"], "seal": ref.seal,
                     "acceptance": data["acceptance"]}.items()), "Accepted clarification handoff changed")
        engine.workspaces.verify_stage_checkout(integration, handoff, seal)


def _reconcile_accepted(engine, run, auth):
    """Recover the finish receipt from the exact terminal rebuild postimage."""
    from . import contract_reentry
    from .review_authority import coverage_schema, source_identity, validate_review
    from .review_reading import reading_contract
    from .workspace import tree_hash

    store, plan = engine.store, auth["plan"]
    try:
        require_controller_lock(store.root)
        with file_lock(store.root / "config.lock", blocking=False, existing=True), store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            get = _get(store, db, run)
            current = db.execute("SELECT id,status,stage FROM runs WHERE status NOT IN ('SUCCEEDED','CANCELLED') "
                                 "ORDER BY created DESC LIMIT 1").fetchone()
            _require(current and tuple(current) == (run, "PAUSED", STAGE) and _active(store, db, run) == auth
                     and auth["status"] == "authorized" and plan["version"] == 1,
                     "Coverage re-review reconciliation requires the current paused authorized run")
            pending, document = get(INTAKE), get("clarify")
            spec, body = pending["spec"], pending["review"]
            ref = CandidateRef.model_validate(pending["candidate"])
            data = engine.authoring.candidates.record(ref)
            _require(pending["phase"] == "accepted" and document == pending["metadata"]
                     and pending["output_protocol"] == document["output_protocol"] == "workspace-files-v1"
                     and data["spec"] == spec and spec["run"] == ref.run == run and spec["stage"] == "clarify"
                     and type(spec["generation"]) is int and spec["generation"] >= 1
                     and plan["operation"] == "coverage-review/" + str(spec["generation"] - 1)
                     and (ref.id, ref.seal) == (plan["candidate"], plan["seal"])
                     and digest([pending["request"], pending["authority_sources"]]) == pending["input"]
                     and plan["intake"] == digest([spec, pending["input"], document, pending["base"],
                         pending["baseline_hash"], data["execution_gate"], get("skills/policy")]),
                     "Coverage re-review reconciliation lost its quoted accepted intake")

            _require(all(digest(get(key)) == value for key, value in plan["history"].items()),
                     "Quoted coverage re-review history changed")
            _quiescent(engine, db, run, get, {key for key in plan["history"] if key.startswith("infra/")},
                       accepted=True)
            _require(not any(row.get("phase") in {"reserved", "started"}
                             for _, row in store.checkpoint_rows_db(db, run, prefix="recovery/permits/")),
                     "A competing recovery permit owns this run")

            review_hash = digest(body)
            key = "authority/reviews/" + review_hash
            accepted = {"version": 1, "artifact_hash": digest(document), "review_hash": review_hash, "review_key": key}
            proof = get(key)
            basis = proof["basis"]
            active = contract_reentry.state(get)
            head = active["receipts"][-1]
            previous = {**active["binding"], "head": head["previous_head"]}
            _require(get("authority/accepted/clarify") == accepted
                     and proof == {"version": 1, "review": body, "review_hash": review_hash, "basis": basis,
                                   "operation": plan["operation"], "owned_candidate": document}
                     and head["owner"] == "clarify" and head["document"] == document
                     and head["review_key"] == key and head["review_hash"] == review_hash
                     and basis["scope"] == STAGE and basis["hash"] == plan["basis"]
                     and basis["revision"]["binding"] == previous,
                     "Coverage review is not the exact accepted contract head")

            answers = store._submitted_answers(db, run)
            correction = basis["correction"]
            if correction:
                _require(get("authority/correction") == {**correction, "completed": {
                    "review_key": key, "artifact_hash": accepted["artifact_hash"]}},
                    "Accepted clarification correction changed")
            else:
                prior_correction = get("authority/correction") or {}
                _require(prior_correction.get("owner") != "clarify" or prior_correction.get("completed"),
                         "A different unfinished clarification correction owns this run")
            preimage = {"clarify": None, contract_reentry.ACTIVE: previous, "authority/submitted-answers": answers,
                        "authority/correction": correction}

            def before(name):
                return preimage[name] if name in preimage else get(name)

            _require(basis["source_identity"] == pending["authority_sources"] == source_identity(before)
                     and digest(contract_reentry.state(before)) == plan["contract_reentry"],
                     "Accepted clarification sources or previous contract binding changed")
            contract_reentry.current_revision(before, basis, document, answers)
            validate_review(body, basis)

            _accepted_candidate(engine, run, pending, ref, data)
            work = Path(ref.source)
            access = WorkspaceAccess(mode="read_only", purpose=STAGE, candidate=ref, input_seal=ref.seal)
            with source_identity_scope(ref, spec["sensitive_paths"], data["placeholders"]):
                request = engine._coverage_request(pending["request"], document, ref)
                request["controller_review_basis"] = basis
                request.pop("controller_review_reading", None)
                if reading := reading_contract(basis):
                    request["controller_review_reading"] = reading
                schema = coverage_schema(ReviewResult, basis, revision=True)
                wire = strict_schema(schema)
                review = Review(engine, run, plan["operation"], request, schema, work, access)
                _require(review.child == plan["child"] and plan["request"] == digest([request, wire])
                         and plan["schema"] == digest(wire) and tree_hash(work) == plan["source"] == basis["source_hash"]
                         and digest(_tree(work.parent / "public-git")) == plan["public_git"]
                         and _sealed_anchor_provenance(store, db, run, get, pending, ref) == plan["anchor_provenance"],
                         "Accepted coverage review differs from its exact quoted request or source")
                child, _ = _child(review, auth, get)
                _require("provider_receipt" in child and "ordinary_transport" not in child and child["result"] == body,
                         "Accepted coverage review lost its normalized managed child")
                _, _, _, result, _ = engine._retained_ordinary_completion(STAGE, request, schema, work, run,
                    review.child, access, plan["source"], child, require_retired_cleanup=True)
                _require(result.approved and result.model_dump() == body, "Accepted coverage verdict changed")
                if engine._intake_coverage_commands(IntakeMetadata.model_validate(document), engine.config.load()):
                    execution = pending.get("coverage_execution")
                    _require(execution and execution == _reusable_checks(review, get, pending, validate=True),
                             "Accepted clarification lost its exact completed intake checks")
            finish(engine, run, pending, result, auth, "approved")(db, {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, IndexError):
        raise StateConflict("Accepted coverage re-review proof is unavailable or malformed", phase=STAGE) from None


def restrict_controller(authorization):
    return _CONTROLLER.set(authorization["plan"]["child"] if authorization else None)


def release_controller(token):
    _CONTROLLER.reset(token)


def require_only_child(operation):
    child = _CONTROLLER.get()
    if child is not None and (child != operation or _SCOPE.get() is None):
        raise Paused("Another invocation cannot run while the coverage re-review is outstanding.")


def _logical_attempt(review, authorization):
    return digest([authorization["plan_sha256"], review.child, review.access.input_seal])


def dispatch_owner(router, get, rows, stage, context, schema, work, run, operation, access, data, verify_parent):
    scoped = _SCOPE.get()
    if scoped is None:
        return None
    review, auth, historical, launching = scoped
    _require(launching and router is review.engine.agent
             and (stage, context, schema, work, run, operation, access) ==
                 (STAGE, review.request, review.schema, review.work, review.run, review.child, review.access),
             "Coverage re-review ticket crossed the spent dispatch scope")
    guards = {**historical, review.slot + "/authorized": auth,
              review.slot + "/spent": _spent(auth, require_controller_lock(router.store.root)),
              review.slot + "/rejected": None, review.slot + "/finished": None,
              "invocation/" + review.operation: None}
    _require(all(get(key) == value for key, value in guards.items()),
             "Coverage re-review reservation or rejected attempts changed")
    verify_parent(router, get, rows, STAGE, review.request, schema, work, run, review.operation, access, data)
    rows.update(guards)
    return review.slot + "/spent", _logical_attempt(review, auth), context["controller_review_basis"]["source_identity"]


def frozen_presentation(store, run, operation, identity):
    scoped = _SCOPE.get()
    if scoped:
        review, auth, historical, _ = scoped
        if (store.root, run, operation) == (review.engine.store.root, review.run, review.child):
            from .context_plan import PreparedContext

            key = auth["plan"]["presentation"]
            row = store.get(run, key)
            _require(row == historical[key] and row["identity"] == identity,
                     "The original frozen coverage presentation is unavailable or changed")
            return PreparedContext(**review.engine.artifacts.json(row["artifact"]))


def verify_prepared(store, run, operation, attempt, workspace, material):
    scoped = _SCOPE.get()
    if scoped:
        review, auth, _, _ = scoped
        if (store.root, run, operation) == (review.engine.store.root, review.run, review.child):
            _require(_material_identity(material, store, run, attempt, workspace, review.access.candidate)
                     == auth["plan"]["materials"]
                     and digest(_tree(workspace.parent / "public-git")) == auth["plan"]["public_git"],
                     "Prepared coverage re-review does not match the quoted delivery")


def _child(review, auth, get):
    """Bind ordinary completion to this particular spent authorization."""
    plan = auth["plan"]
    saved = get("invocation/" + review.child) or {}
    published = get("provider-result/" + review.child) or {}
    receipt = saved if "ordinary_transport" in saved else saved.get("provider_receipt", {})
    transport = receipt.get("ordinary_transport") or {}
    attempt = receipt.get("attempt")
    claim_key = "infra/" + review.child + "/" + plan["provider"]["provider"]
    claim = get(claim_key)
    cleanup_key = "provider-cleanup/" + str(attempt)
    controller = _require_spent(auth, get(review.slot + "/spent"))
    _require(get(review.slot + "/authorized") == auth
             and not get(review.slot + "/rejected") and attempt and attempt not in plan["attempts"]
             and transport.get("logical_attempt") == _logical_attempt(review, auth)
             and transport.get("selection") == plan["provider"]["fingerprint"]
             and transport.get("kind") == plan["provider"]["kind"]
             and published.get("ordinary_transport") == transport and published.get("attempt") == attempt
             and claim and claim.get("status") == "completed" and claim.get("attempt") == attempt
             and claim.get("controller") == controller,
             "Coverage re-review lacks the physical result of the spent authorization")
    material_key = "materials/" + review.child
    material = get(material_key)
    _require(_material_identity(material, review.engine.store, review.run, attempt, review.work, review.access.candidate)
             == plan["materials"], "Published coverage re-review lost its exact delivered materials")
    _require(receipt.get("review_inputs_hash") == material["review_inputs"]["hash"],
             "Coverage result lost its attempt material receipt")
    alias = get("invocation/" + review.operation)
    if "ordinary_transport" in saved:
        _require(alias is None, "An unexpected logical coverage result occupies the parent slot")
    else:
        _require(alias == {**saved, "recovered_from": review.child},
                 "Normalized coverage re-review lacks its exact logical link")
    return saved, {**{key: get(key) for key in (review.slot + "/authorized", review.slot + "/spent",
                  review.slot + "/rejected", material_key, claim_key, cleanup_key,
                  "invocation/" + review.operation, "provider-result/" + review.child)},
                  "invocation/" + review.child: saved}


def normalization(engine, run, operation, result):
    scoped = _SCOPE.get()
    if scoped is None:
        return None
    review, auth, historical, _ = scoped
    if (engine, run, operation) != (review.engine, review.run, review.child):
        return None
    store, parent_key, child_key = engine.store, "invocation/" + review.operation, "invocation/" + operation
    with store.connect() as db:
        db.execute("BEGIN")
        saved, rows = _child(review, auth, _get(store, db, run))
    _require(engine._retained_ordinary_completion(STAGE, review.request, review.schema, review.work,
             run, operation, review.access, auth["plan"]["source"], saved)[3] == result,
             "Coverage re-review normalization lacks its retained response and successful cleanup")

    def guard(db, updates):
        require_controller_lock(store.root)
        get = _get(store, db, run)
        record, alias = updates[child_key], updates[parent_key]
        _require(not get("control/cancel") and all(get(k) == v for k, v in {**historical, **rows}.items())
                 and "ordinary_transport" in saved and get(parent_key) is None
                 and record["result"] == saved["result"] and record["artifact"] == saved["artifact"]
                 and record["provider_receipt"]["ordinary_transport"] == saved["ordinary_transport"]
                 and alias == {**record, "recovered_from": operation},
                 "Coverage re-review normalization cannot replace existing evidence")
        return {}
    return guard


def _reject(review, auth, exc):
    store, run = review.engine.store, review.run
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        get = _get(store, db, run)
        claim = get("infra/" + review.child + "/" + auth["plan"]["provider"]["provider"]) or {}
        attempt = claim.get("attempt")
        failure = get("provider-failure/" + attempt) if attempt else None
        spent = get(review.slot + "/spent")
        _require_spent(auth, spent)
        _require(get("provider-result/" + review.child) is None, "Coverage rejection crossed its physical attempt")
        receipt = {**spent, "attempt": attempt, "failure": failure,
                   "validation": getattr(exc, "details", {"code": "invalid_structured_response"})}
        _record(store, db, run, review.slot + "/rejected", receipt, "rejected")


def _record_effects(review, auth, result):
    from .issues import IssueLedger

    engine, run = review.engine, review.run
    store, key = engine.store, review.slot + "/effects"
    if store.get(run, key) is not None:
        return
    engine.authority.record(run, result, review.request, review.operation)

    def publication(db, _):
        get = _get(store, db, run)
        child, _ = _child(review, auth, get)
        _require(child["result"] == result.model_dump(), "Coverage review findings lost their authorized result")
        _record(store, db, run, key, {"review": digest(child["result"])}, "findings_recorded")
        return {}

    IssueLedger(store, engine.artifacts).record(run, review.operation, result, review.request, publication=publication)


async def invoke(engine, run, stage, operation, request, schema, work, access):
    if stage != STAGE:
        return None
    store = engine.store
    with store.connect() as db:
        db.execute("BEGIN")
        auth = _active(store, db, run)
    if auth is None:
        return None
    try:
        controller = require_controller_lock(store.root)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            get = _get(store, db, run)
            _require(_active(store, db, run) == auth and store.run(run)["status"] == "RUNNING",
                     "Coverage re-review lost its running controller")
            review, rows = _check_plan(engine, db, run, auth)
            _require((operation, request, schema, work, access) ==
                     (review.operation, review.request, review.schema, review.work, review.access),
                     "Current coverage producer differs from the authorized request")
            spent = get(review.slot + "/spent")
            if spent is None:
                _require(not any(get(prefix + review.child) for prefix in ("invocation/", "provider-result/", "materials/"))
                         and not store.checkpoint_keys_db(db, run, prefix="presentation/" + review.child + "/"),
                         "Coverage re-review child is already occupied")
                _record(store, db, run, review.slot + "/spent", _spent(auth, controller), "spent")
            else:
                _child(review, auth, get)
        token = _SCOPE.set((review, auth, rows, spent is None))
        try:
            result = await engine._invoke_once(STAGE, request, schema, work, run, review.child, True,
                logical_operation=operation, logical_context=request, workspace_access=access, interactive_retry=False,
                _persisted_only=spent is not None)
            _record_effects(review, auth, result)
            return result
        except InvalidStructuredResponse as exc:
            if spent is None:
                _reject(review, auth, exc)
            raise Paused("The authorized coverage re-review failed validation. Its reservation remains spent.") from None
        finally:
            _SCOPE.reset(token)
    except PostCommitError:
        raise Paused("The coverage re-review provider publication is durable and awaits reconciliation.") from None
    except (AA2Error, OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        if isinstance(exc, Paused):
            raise
        raise _pause_conflict(exc) from None


def _reusable_checks(review, get, pending, *, validate):
    """Find the ordinary gate's exact completed batch without running preparation or checks."""
    from .environment import Environment

    engine = review.engine
    ref = review.access.candidate
    commands, environment, batch_key, _ = _check_sources(review, get, pending)
    if not commands or not batch_key or environment["input_seal"] != ref.seal or environment["final_seal"] != ref.seal:
        return None
    if environment["plan_hash"] != digest({"purpose": "existing_coverage",
                                            "commands": [command.model_dump() for command in commands]}):
        return None
    raw = environment["environment"]
    prepared = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
    candidates = engine.authoring.candidates
    binding = candidates.execution_binding(ref, commands, environment=prepared.execution_binding())
    batch = get(batch_key) or {}
    if batch.get("version") != 1 or batch.get("status") != "completed" or batch.get("binding") != binding.model_dump():
        return None
    proof = {"binding": binding.model_dump(), "checks": batch["checks"], "environment": raw}
    if pending.get("coverage_execution") not in (None, proof):
        return None
    if validate:
        engine.verifier.require_candidate_binding(binding, prepared)
        engine._validate_intake_checks(review.run, commands, proof, expected_candidate=ref, require_pass=True)
    return proof


def active_for_intake(store, run, pending):
    with store.connect() as db:
        db.execute("BEGIN")
        auth = _active(store, db, run)
    if auth and (pending.get("candidate") or {}).get("id") == auth["plan"]["candidate"]:
        return auth


def defers_dispute(store, run, stage, operation):
    if stage != STAGE:
        return False
    return store.get(run, PREFIX + operation + "/authorized") is not None and (
        store.get(run, PREFIX + operation + "/finished") is None)


def reuse_checks(engine, run, pending, authorization):
    try:
        with engine.store.connect() as db:
            db.execute("BEGIN")
            review, _ = _check_plan(engine, db, run, authorization)
            proof = _reusable_checks(review, _get(engine.store, db, run), pending, validate=True)
            if proof:
                return proof
    except (AA2Error, OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        pass
    raise Paused("The genuine coverage verdict is retained. Exact completed proof for the intake gate is unavailable.")


def finish(engine, run, pending, review, authorization, disposition):
    """Finish only when ordinary intake publishes acceptance or the recorded findings."""
    store, plan = engine.store, authorization["plan"]
    slot = PREFIX + plan["operation"]
    body = review.model_dump()
    supersede_keys = engine.authority.superseded_capability_waits(run) if disposition == "disputed" else ()

    def publication(db, updates):
        get = _get(store, db, run)
        alias = get("invocation/" + plan["operation"]) or {}
        child = get("invocation/" + plan["child"]) or {}
        spent = get(slot + "/spent")
        _require_spent(authorization, spent)
        _require(not get("control/cancel") and _active(store, db, run) == authorization
                 and alias == {**child, "recovered_from": plan["child"]} and child.get("result") == body
                 and get(INTAKE) == pending and pending["review"] == body
                 and bool(body["approved"]) == (disposition == "approved"),
                 "Coverage re-review disposition lost its exact normal intake result")
        _record(store, db, run, slot + "/finished", {**spent, "disposition": disposition,
                "review_hash": digest(body)}, "finished")
        if disposition == "disputed":
            correction = updates["authority/correction"]
            _require(get("replanning/pending") is None and get("recovery/active") is None
                     and correction["review_key"] == "authority/reviews/" + digest(body),
                     "Coverage dispute cannot replace another recovery")
            replan = store._prepare_replan(db, run, correction["owner"], correction["reason"])
            return {"replanning/pending": {**replan, "controller_owned": True, "supersede_keys": supersede_keys}}
        return {}
    return publication


def require_no_change_certification(store, run):
    pending = store.get(run, INTAKE) or {}
    generation = pending.get("spec", {}).get("generation")
    if type(generation) is int:
        receipt = store.get(run, PREFIX + "coverage-review/" + str(generation - 1) + "/finished")
        if receipt and receipt["disposition"] == "approved":
            raise Paused("Clarification was accepted. Separate no-change certification requires its own exact proof.")
