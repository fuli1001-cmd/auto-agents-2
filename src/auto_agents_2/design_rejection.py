"""Own returns from independently rejected native architectures."""
import asyncio
import json
import os
import re
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace

from .action_authority import transition_effects
from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
from .decisions import (
    DecisionRequest,
    DecisionResult,
    DecisionService,
    decision_reference_catalog,
    decision_request_identity,
)
from .design_documents import DesignDocuments
from .errors import (
    AA2Error,
    BusyProject,
    ConfigurationError,
    InvalidStructuredResponse,
    PolicyViolation,
    PostCommitError,
    ProviderError,
    RecoveryPathExhausted,
)
from .evidence import invocation_identity
from .faults import StateConflict
from .models import DocumentMetadata, ReviewResult
from .recovery import FailureRecord, RecoveryDecision
from .recovery_identity import authorization_binding
from .review_authority import source_identity
from .state_codec import checkpoint_wire_sha256_db
from .util import digest, file_lock, redact
from .workflow_authority import review_candidate
from .workspace import git, source_manifest, source_manifest_hash, tree_hash

PENDING = "replanning/pending"
DESIGN = "candidate/design"
CORRECTED = "recovery/corrected-design-reentry/"
_EXHAUSTED = "recovery/path-exhausted"
_BAD_EVIDENCE = (OSError, KeyError, TypeError, ValueError, AttributeError)
_DISPATCH = ContextVar("native_design_rejection", default=None)
_CORRECTED_DISPATCH = ContextVar("corrected_design_reentry", default=None)


def issue_identities(stage, context, schema, work, cfg, selected):
    from .providers import ORDINARY_EXECUTION_PROTOCOL

    source = tree_hash(work)
    return (
        cfg.config_revision,
        invocation_identity(stage, context, schema, work, cfg, source,
                            digest([ORDINARY_EXECUTION_PROTOCOL, stage, selected["fingerprint"]])),
        invocation_identity(stage, context, schema, work, cfg, source,
                            digest(["ordinary-shared-transport-v1", selected["provider"], selected["fingerprint"]])),
    )


def issued_config(cfg, claim):
    issued = claim.get("issuance") if isinstance(claim, dict) else None
    revision = issued.get("revision") if isinstance(issued, dict) else None
    if type(revision) is not int or not 0 <= revision <= cfg.config_revision:
        raise StateConflict("Managed architecture result lost its original issued identities")
    # Only the revision comes from the claim. Verify both identities against
    # this revision and today's other invocation inputs.
    return cfg.model_copy(update={"config_revision": revision})


def retained_config(cfg, stage, operation, access, claim, transport, receipt, *, design_correction=False):
    cfg = issued_config(cfg, claim)
    issued = claim["issuance"]
    suffix = "/response-retry/1" if design_correction else ""
    if (not ((stage, access.purpose) == ("review", "design_review")
             and operation == "design/review/" + access.input_seal["hash"] + suffix
             or not design_correction and (stage, access.purpose) == ("decision", "decision")
             and re.fullmatch(r"decisions/requests/[0-9a-f]{64}/[12]", operation))
            or issued != {"revision": cfg.config_revision, "selection": transport["selection"],
                          "engine_identity": transport["engine_identity"], "transport_identity": receipt.get("identity")}
            or issued["engine_identity"] == issued["transport_identity"]):
        raise StateConflict("Managed architecture result lost its original issued identities")
    return cfg


def _reader(store, db, run):
    return lambda key: store.checkpoint_get_db(db, run, key)


def _generation(db, run):
    return json.loads(db.execute("SELECT data FROM runs WHERE id = ?", (run,)).fetchone()[0]).get("replans", 0)


def _claims(store, db, run, operation):
    prefix = "infra/" + operation + "/"
    return {key: value for key, value in store.checkpoint_rows_db(db, run, prefix=prefix)
            if "/" not in key[len(prefix):] or isinstance(value, dict) and value.get("operation") == operation}


def _integration(store, run, path, base, *, git_observer=None, reject_gitlinks=False):
    observe = git_observer or git
    if (path != store.root / "worktrees" / run / "integration" or not path.is_dir()
            or path.resolve() != path or observe(path, "rev-parse", "HEAD") != base):
        raise StateConflict("Architecture rejection integration baseline changed")
    if reject_gitlinks:
        for command in (("ls-tree", "-r", "-z", base), ("ls-files", "--stage", "-z")):
            _require(not any(row.startswith("160000 ") for row in observe(path, *command).split("\0")),
                     "Corrected design re-entry cannot observe an integration checkout with gitlinks")
    tree = source_manifest_hash(source_manifest(path, git_observer=git_observer))
    return {"path": str(path), "head": base, "tree": tree}


def _access(ref, purpose):
    return WorkspaceAccess(mode="read_only", purpose=purpose, candidate=ref, input_seal=ref.seal)


def _original(pending):
    return {**{key: value for key, value in pending.items()
               if key not in {"permit", "correction_request", "correction_source"}}, "granted": False}


def _reference(run, pending, phase):
    observation = {key: value for key, value in _original(pending).items() if key != "design_rejection"}
    return {"version": 1, "run": run, "evaluation": pending["evaluation"], "generation": pending["generation"],
            "phase": digest(phase), "observation": digest(observation),
            "integration": phase["native_rejection"]["integration"]}


def _transport(invocation):
    return (invocation.get("provider_receipt") or invocation).get("ordinary_transport") or {}


def capture(engine, run, integration, ref, phase):
    """Called only when publishing the negative verdict of the normal design review."""
    store, candidates = engine.store, engine.authoring.candidates
    operation = "design/review/" + ref.seal["hash"]
    with store.connect() as db:
        db.execute("BEGIN")
        get = _reader(store, db, run)
        inv_key, result_key = "invocation/" + operation, "provider-result/" + operation
        inv, published = get(inv_key) or {}, get(result_key) or {}
        claims = _claims(store, db, run, operation)
        if (_transport(inv).get("version") != 2 and _transport(published).get("version") != 2
                and not any(isinstance(row, dict) and "issuance" in row for row in claims.values())):
            return None
        provider, receipt = inv.get("execution_provider"), inv.get("provider_receipt") or {}
        if (ref.run != run or not isinstance(provider, str) or not receipt.get("attempt")
                or set(claims) != {"infra/" + operation + "/" + provider}
                or _transport(inv).get("version") != 2 or inv.get("recovered_from")):
            raise StateConflict("Architecture rejection lost its completed managed review")
        data = candidates.record(ref)
        candidate_key = candidates._key(ref.id)
        spec, generation = data["spec"], _generation(db, run)
        work, access = Path(ref.source), _access(ref, "design_review")
        with source_identity_scope(ref, spec["sensitive_paths"], data["placeholders"]):
            candidates.verify_seal(ref, ref.seal)
            source, manifest = tree_hash(work), DesignDocuments(engine).manifest(work)
            context, schema = engine._prepare_invocation_context("review", engine._design_review_context(
                ref, DocumentMetadata.model_validate(phase["metadata"]), phase["request"]),
                ReviewResult, work, run, operation, access)
            completed = engine._retained_ordinary_completion("review", context, schema, work, run, operation,
                access, source, inv, require_retired_cleanup=True, db=db)
        review = phase["review"]
        authority_key = "authority/reviews/" + digest(review)
        basis = context["controller_review_basis"]
        if (not completed or completed[4] or completed[3].model_dump() != review
                or review.get("approved") is not False or phase.get("candidate") != ref.model_dump()
                or phase.get("integrated") or data.get("acceptance") or data["status"] != "EXECUTION_AUTHORIZED"
                or spec != phase["spec"] or data != get(candidate_key) or data["baseline"]["commit"] != phase["base"]
                or (spec["stage"], spec["operation"], spec["purpose"], spec["generation"])
                    != ("design", "design", "architecture", generation + 1)
                or not manifest or manifest != phase["review_documents"] or source != phase["source_hash"]
                or phase["review_specification"] != digest(get("clarify"))
                or phase.get("review_artifact") != inv.get("artifact")
                or basis["source_identity"] != phase["authority_sources"]
                or get(authority_key) != {"version": 1, "basis": basis, "review": review, "review_hash": digest(review),
                                          "operation": operation, "owned_candidate": review_candidate("design", context)}
                or _transport(inv)["logical_attempt"] != digest([operation, ref.seal])):
            raise StateConflict("Architecture rejection lost its independent negative review")
        engine.authority.receipt(run, review)
        keys = [candidate_key, inv_key, result_key, authority_key, *claims,
                "provider-cleanup/" + receipt["attempt"], "skills/policy", "provider_research", "authority/correction"]
        return {"version": 1, "run": run, "generation": generation, "operation": operation,
                "integration": _integration(store, run, integration, phase["base"]),
                "rows": {key: digest(get(key)) for key in keys}}


@dataclass(frozen=True)
class DesignRejection:
    engine: object
    run: str
    integration: Path
    pending: dict
    phase: dict

    @classmethod
    def load(cls, engine, run, pending, integration):
        if "design_rejection" not in pending and pending.get("stage") != "design":
            return None
        phase = engine.store.get(run, DESIGN) or {}
        if "design_rejection" not in pending and "native_rejection" not in phase:
            return None
        owner = cls(engine, run, integration, pending, phase)
        owner.require()
        return owner

    @property
    def ref(self):
        return CandidateRef.model_validate(self.phase["candidate"])

    @property
    def work(self):
        return Path(self.ref.source)

    @property
    def access(self):
        return _access(self.ref, "decision")

    @property
    def pin(self):
        return "recovery/design-decision/" + digest(_original(self.pending))

    def logical_attempt(self, operation):
        return digest([operation, _original(self.pending)["design_rejection"]])

    def require(self, db=None, *, journaled=True):
        store, run, pending = self.engine.store, self.run, self.pending
        if db is None:
            with store.connect() as db:
                db.execute("BEGIN")
                self.require(db, journaled=journaled)
                return
        get = _reader(store, db, run)
        proof = self.phase.get("native_rejection")
        if (not isinstance(proof, dict) or proof.get("version") != 1 or proof.get("run") != run
                or not isinstance(proof.get("rows"), dict) or not proof.get("operation") or not proof.get("integration")
                or pending.get("stage") != "design" or pending.get("controller_owned") is not True
                or pending.get("supersede_keys") != [] or type(pending.get("granted")) is not bool
                or proof.get("generation") != pending.get("generation") or _generation(db, run) != pending["generation"]
                or type(pending.get("evaluation")) is not int
                or pending.get("design_rejection") != _reference(run, pending, self.phase)
                or get(DESIGN) != self.phase or get("recovery/active") or get("control/cancel")
                or journaled and (get(PENDING) != pending
                    or (get("replanning/progress") or {}).get("evaluations") != pending["evaluation"])):
            raise StateConflict("Architecture rejection lost its original pending review reference")
        review = self.phase.get("review") or {}
        ref, operation = self.ref, proof["operation"]
        candidates = self.engine.authoring.candidates
        candidate_key = candidates._key(ref.id)
        invocation_key = "invocation/" + operation
        inv = get(invocation_key) or {}
        receipt = inv.get("provider_receipt") or {}
        claims = _claims(store, db, run, operation)
        keys = {candidate_key, invocation_key, "provider-result/" + operation, "authority/reviews/" + digest(review),
                "provider-cleanup/" + str(receipt.get("attempt")), *claims,
                "skills/policy", "provider_research", "authority/correction"}
        if (ref.run != run or not ref.seal or operation != "design/review/" + ref.seal["hash"]
                or review.get("approved") is not False or inv.get("result") != review
                or pending["reason"] != review["summary"] + "\n" + str(review)
                or not receipt.get("cleanup_record") or os.path.lexists(receipt["cleanup_record"])
                or _transport(inv).get("version") != 2 or len(claims) != 1 or set(proof["rows"]) != keys
                or any(digest(get(key)) != value for key, value in proof["rows"].items())
                or source_identity(lambda key: store._submitted_answers(db, run)
                    if key == "authority/submitted-answers" else get(key)) != self.phase["authority_sources"]):
            raise StateConflict("Architecture rejection lost its exact managed review evidence")
        data = candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            candidates.verify_seal(ref, ref.seal)
            if (tree_hash(self.work) != self.phase["source_hash"]
                    or DesignDocuments(self.engine).manifest(self.work) != self.phase["review_documents"]):
                raise StateConflict("Architecture rejection candidate or reviewed documents changed")
        DesignDocuments(self.engine).verify_review_artifact(self.phase)
        if _integration(store, run, self.integration, self.phase["base"]) != proof["integration"]:
            raise StateConflict("Architecture rejection integration source changed")

    def authorization(self, get, request):
        from .recovery_policy import RecoveryPolicy

        try:
            model = DecisionRequest.model_validate(request)
            failure = FailureRecord.model_validate(model.evidence.get("failure"))
        except ValueError as exc:
            raise StateConflict("Architecture decision is missing its original authorization request") from exc
        original = _original(self.pending)
        scope = model.scope
        cycle = RecoveryPolicy.cycle_id(failure, {"attempt": original["evaluation"]})
        suffix = digest([cycle, "controller-replan"])
        snapshot_key = "recovery/request-snapshots/" + suffix
        binding_key = "recovery/authorization-inputs/" + suffix
        snapshot, binding = get(snapshot_key) or {}, get(binding_key)
        choices = scope.get("candidates") or {}
        if (request["kind"] != "recovery_action" or request["owner"] != "gates"
                or request["allowed_choices"] != ["approve", "ask_user"] or scope.get("one_action") is not True
                or scope.get("cycle_id") != cycle or set(choices) != {"design"} or scope.get("tasks") != []
                or scope.get("allowed_paths") != [] or scope.get("stage_transitions") != {
                    "design": transition_effects("design", None)}
                or (failure.kind, failure.component, failure.origin_id, failure.step, failure.task_id,
                    failure.obligations, failure.evidence_refs) !=
                    ("contract", "controller", "gates", "upstream", "", ["accepted_requirements"], [PENDING])
                or failure.evidence.get("pending") != original or failure.evidence.get("review") != self.phase["review"]
                or snapshot.get("request") != request or snapshot.get("binding") != binding
                or snapshot.get("basis") != decision_request_identity(model.model_copy(update={"state_identity": ""}))):
            raise StateConflict("Architecture decision lost its exact controller authorization snapshot")
        choice = RecoveryDecision.model_validate(choices["design"])
        if ((choice.action, choice.failure_id, choice.budget_owner, choice.task_ids, choice.repair_targets)
                != ("design", failure.id, "gates", [], [])
                or binding != authorization_binding(failure, {"design": choice},
                    self.phase["native_rejection"]["integration"]["tree"], digest(None), digest([[], []]))):
            raise StateConflict("Architecture decision does not own the integration-bound design action")
        return suffix, {snapshot_key: snapshot, binding_key: binding}

    @contextmanager
    def dispatch(self, request):
        from .output_limit_recovery import Incident
        from .providers import ProviderRouter

        if not isinstance(self.engine.agent, ProviderRouter) or Incident(self.engine.store, self.run).active():
            raise StateConflict("Architecture decision requires its ordinary native dispatch")
        data = self.engine.authoring.candidates.record(self.ref)
        token = _DISPATCH.set((self, request.model_dump()))
        try:
            with source_identity_scope(self.ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                yield
        finally:
            _DISPATCH.reset(token)

    def pin_request(self, request):
        store = self.engine.store
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require(db)
            get = _reader(store, db, self.run)
            _, rows = self.authorization(get, request)
            expected = digest(rows)
            pin = get(self.pin)
            if pin is None:
                store._put(db, self.run, self.pin, expected)
            elif pin != expected:
                raise StateConflict("Architecture decision changed its original request")

    def decision_inputs(self, get, request, operation, *, settled=False):
        key = "decisions/requests/" + digest(request)
        row = get(key) or {}
        attempt = row.get("attempts")
        attempt_context = {"validation_feedback": row.get("error"),
            "evidence_reference_contract": decision_reference_catalog(request["evidence"]).contract(request["evidence"])}
        frozen_key = "recovery/invocation-inputs/" + digest(["decision", operation])
        frozen = get(frozen_key) or {}
        if (type(attempt) is not int or attempt not in (1, 2) or operation != f"{key}/{attempt}"
                or row.get("request") != request or row.get("pending") is not True
                or row.get("failed") or row.get("fallback") or bool(row.get("result")) != settled
                or row.get("attempt_context") != attempt_context
                or frozen.get("source_hash") != self.phase["source_hash"]
                or frozen.get("previous_invocation") != digest({})):
            raise StateConflict("Architecture decision lost its reserved attempt or frozen source")
        context, schema = self.engine._prepare_invocation_context("decision",
            {"decision_request": request, **attempt_context}, DecisionResult, self.work, self.run, operation, self.access)
        if schema is not DecisionResult or frozen.get("context") != context:
            raise StateConflict("Architecture decision lost its exact prepared request")
        return context, {key: row, frozen_key: frozen}

    def completion(self, db, get, request, operation, *, settled):
        store = self.engine.store
        inv = get("invocation/" + operation) or {}
        transport = _transport(inv)
        provider = inv.get("provider") if "ordinary_transport" in inv else inv.get("execution_provider")
        if (transport.get("version") != 2 or transport.get("logical_attempt") != self.logical_attempt(operation)
                or not isinstance(provider, str)
                or set(_claims(store, db, self.run, operation)) != {"infra/" + operation + "/" + provider}):
            raise StateConflict("Architecture decision has no exact completed managed result")
        context, _ = self.decision_inputs(get, request, operation, settled=settled)
        ref = self.ref
        data = self.engine.authoring.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            completed = self.engine._retained_ordinary_completion("decision", context, DecisionResult,
                self.work, self.run, operation, self.access, self.phase["source_hash"], inv,
                require_retired_cleanup=settled, db=db)
        if not completed or settled and completed[4]:
            raise StateConflict("Architecture decision has incomplete managed completion")
        DecisionService.validate(DecisionRequest.model_validate(request), completed[3])
        return completed[3].model_dump()

    def _retained_terminal_error(self, get, cleanup):
        ref = get("provider-failure/" + cleanup["attempt"])
        if not isinstance(ref, dict) or ref.get("kind") != "provider_failure":
            return None
        try:
            observed = self.engine.artifacts.json(ref)
        except (KeyError, OSError, TypeError, ValueError):
            return None
        expected = {"version": 1, "authority": "provider_failure_observation", "run_id": self.run,
                    "phase": "terminal_validation", **{field: cleanup[field] for field in
                        ("attempt", "stage", "operation", "provider", "input_identity")}}
        if (isinstance(observed, dict) and all(observed.get(key) == value for key, value in expected.items())
                and type(observed.get("returncode")) is int
                and type(observed.get("decoder_error_present")) is bool
                and type(observed.get("decoder_finished")) is bool
                and (observed["returncode"] != 0 or observed["decoder_error_present"] or not observed["decoder_finished"])):
            # The native terminal check raises ProviderError for these observations.
            return ProviderError.__name__
        return None

    def check_attempt(self, request, key, saved, *, rejected=False, terminal_error=False, resume_terminal=False):
        from .provider_cleanup import require as require_cleanup

        with self.engine.store.connect() as db:
            db.execute("BEGIN")
            self.require(db)
            get = _reader(self.engine.store, db, self.run)
            _, rows = self.authorization(get, request)
            if get(self.pin) != digest(rows):
                raise StateConflict("Architecture decision lost its original request")
            if saved is not None and (saved.get("request") != request or type(saved.get("attempts")) is not int
                    or not 1 <= saved["attempts"] <= 2):
                raise StateConflict("Architecture decision reservation is incomplete")
            if not saved or not saved.get("attempts"):
                for attempt in (1, 2):
                    operation = f"{key}/{attempt}"
                    if (_claims(self.engine.store, db, self.run, operation)
                            or any(get(prefix + operation) is not None
                                   for prefix in ("invocation/", "provider-result/"))
                            or get("recovery/invocation-inputs/" + digest(["decision", operation])) is not None):
                        raise StateConflict("Architecture decision lost its existing reservation")
                return
            operation = f"{key}/{saved['attempts']}"
            claims = _claims(self.engine.store, db, self.run, operation)
            if terminal_error and (not claims or saved.get("pending") is not True or get(key) != saved):
                raise StateConflict("Architecture decision error lost its pending reservation")
            if saved.get("fallback"):
                return  # The existing terminal question is already owned by this exact request.
            if (saved.get("result") or get("invocation/" + operation) is not None
                    or get("provider-result/" + operation) is not None):
                if terminal_error:
                    raise StateConflict("Architecture decision error conflicts with retained result evidence")
                result = self.completion(db, get, request, operation, settled=bool(saved.get("result")))
                if saved.get("result") and saved["result"] != result:
                    raise StateConflict("Architecture decision differs from its committed managed result")
            elif claims:
                previous_rejection = (saved.get("pending") is False and bool(saved.get("rejections"))
                    and saved["rejections"][-1] == {"attempt": saved["attempts"], "feedback": saved.get("error")})
                resume_error = (resume_terminal and saved.get("pending") is True and not saved.get("failed")
                                and get(key) == saved)
                if (terminal_error or rejected or previous_rejection or resume_error) and len(claims) == 1:
                    (claim_key, claim), = claims.items()
                    expected = {"version": 1, "kind": "ordinary_shared_provider", "run": self.run,
                        "stage": "decision", "operation": operation, "role": "read_only",
                        "logical_attempt": self.logical_attempt(operation), "status": "reserved"}
                    if (not isinstance(claim, dict) or any(claim.get(field) != value for field, value in expected.items())
                            or claim.get("pending") is not True
                            or not isinstance(provider := claim.get("provider"), str) or not provider
                            or claim_key != "infra/" + operation + "/" + provider
                            or not isinstance(attempt := claim.get("attempt"), str) or not attempt
                            or not isinstance(issued := claim.get("issuance"), dict)):
                        raise StateConflict("Architecture decision lost its exact managed claim")
                    cleanup = require_cleanup(self.engine.store, self.run, {
                        "attempt": attempt, "operation": operation, "stage": "decision",
                        "provider": provider, "config_hash": issued.get("selection")}, db=db)
                    if (cleanup["outcome"] == "error" and cleanup["supervisor"] == claim.get("process_record")
                            and cleanup["input_identity"] == issued.get("transport_identity")):
                        try:
                            os.lstat(cleanup["supervisor"])
                        except FileNotFoundError:
                            if not resume_error:
                                return
                            if error := self._retained_terminal_error(get, cleanup):
                                return error
                        except (OSError, ValueError):
                            pass
                raise StateConflict("Architecture decision attempt is occupied without a verified result")

    def check_permit(self, db, key, permit, receipt, value):
        self.require(db)
        get = _reader(self.engine.store, db, self.run)
        request = value.get("request") or {}
        suffix, rows = self.authorization(get, request)
        choice = request["scope"]["candidates"]["design"]
        if (key != "recovery/permits/" + suffix or receipt != "decisions/applied/" + digest([key, request])
                or not value.get("applied") or value.get("actor") != permit.get("actor")
                or permit.get("action") != choice or permit.get("cycle_id") != request["scope"]["cycle_id"]
                or permit.get("authority_failure") != request["evidence"]["failure"]
                or permit.get("source_hash") != self.phase["native_rejection"]["integration"]["tree"]
                or permit.get("authority_sources") != self.phase["authority_sources"]
                or permit.get("plan_hash") != digest(None)
                or value.get("result", {}).get("selected_action") != "design"):
            raise StateConflict("Architecture return lost its exact integration permit")
        if permit["actor"] == "agent":
            result_key = "decisions/requests/" + digest(request)
            row = get(result_key) or {}
            if (get(self.pin) != digest(rows) or value.get("result_key") != result_key
                    or row.get("result") != value.get("result")):
                raise StateConflict("Architecture permit lost its exact decision result")
            if self.completion(db, get, request, f"{result_key}/{row.get('attempts')}", settled=True) != row["result"]:
                raise StateConflict("Architecture permit does not match the managed decision result")

    def application(self, db, updates, receipt, value):
        keys = [key for key in updates if key.startswith("recovery/permits/")]
        if len(keys) != 1:
            raise StateConflict("Architecture return must reserve exactly one permit")
        key, = keys
        self.check_permit(db, key, updates[key], receipt, value)
        return {}

    def consumption(self, db, pending, key):
        if pending != self.pending or not isinstance(key, str) or not key.startswith("recovery/permits/"):
            raise StateConflict("Architecture re-entry changed before consuming its permit")
        get = _reader(self.engine.store, db, self.run)
        permit = get(key) or {}
        cycle = get("recovery/cycles/" + permit.get("cycle_id", "")) or {}
        if (permit.get("phase") not in {"reserved", "started"} or cycle.get("permits") != [key]
                or cycle.get("phase") != "reserved" or cycle.get("observation") != pending["evaluation"]
                or pending.get("correction_permit")):
            raise StateConflict("Architecture return lost its one reserved permit")
        snapshot = get(key.replace("recovery/permits/", "recovery/request-snapshots/")) or {}
        receipt = "decisions/applied/" + digest([key, snapshot.get("request")])
        self.check_permit(db, key, permit, receipt, get(receipt) or {})


def bind_pending(engine, run, db, pending, phase):
    proof = phase["native_rejection"]
    pending = {**pending, "controller_owned": True, "supersede_keys": []}
    pending["design_rejection"] = _reference(run, pending, phase)
    DesignRejection(engine, run, Path(proof["integration"]["path"]), pending, phase).require(db, journaled=False)
    return pending


def corrected_rejection_reason(review):
    return "The format-corrected review rejected the sealed architecture.\n" + review["summary"] + "\n" + str(review)


def _corrected_exhaustion(review):
    return {"reason": corrected_rejection_reason(ReviewResult.model_validate(review).model_dump()),
            "excluded_actions": {"design": {"evidence": DESIGN}}}


def _require(condition, reason):
    if not condition:
        raise StateConflict(reason, phase="design")


class DesignSelectionChanged(StateConflict):
    code = "DESIGN_REENTRY_SELECTION_CHANGED"


class LegacyInvocationChanged(DesignSelectionChanged):
    code = "DESIGN_REENTRY_LEGACY_INVOCATION_CHANGED"


def _selection(engine, version):
    from .native_executable import ExecutableObservation
    from .ordinary_native_runtime import selected_linux_executable, selected_node_interpreter
    from .provider_admission import require_supported_ordinary_selection, select_provider
    from .sandbox import SandboxRunner

    cfg = engine.config.load()
    cfg.require_current_provider_settings()
    require_supported_ordinary_selection(select_provider(cfg))
    configured = SandboxRunner(engine.store.root, cfg.sandbox_binary)
    sandbox = ExecutableObservation.read(configured.binary)
    runner = engine.agent.sandbox
    _require(runner is None or (not runner.test_unconfined and runner.root == configured.root
              and runner.binary == configured.binary and ExecutableObservation.read(runner.binary) == sandbox),
             "Design re-entry sandbox differs from the configured runner")
    # Native authentication and provider environments stay outside the quote.
    invocation = cfg.model_dump(mode="json", include={
        "execution", "cleanup", "attachment_capture", "shared_cache", "prompting",
    })
    selected = {stage: engine.config.resolve_ordinary(stage, config=cfg) for stage in ("design", "review")}
    executables = {binary: selected_linux_executable(binary)
                   for binary in dict.fromkeys(row["binary"] for row in selected.values())}
    selection = {"provider": cfg.active_provider, "revision": cfg.config_revision, "sensitive_paths": digest(cfg.sensitive_paths),
                 "sandbox": digest([cfg.sandbox_binary, asdict(sandbox)]),
                 "executables": {stage: digest(asdict(executables[row["binary"]])) for stage, row in selected.items()},
                 **{stage: row["fingerprint"] for stage, row in selected.items()}}
    if version == 1:
        paths = {stage: row["command_path"] for stage, row in selected.items()}
        selection["invocation"] = digest([redact(invocation), paths])
    elif version == 2:
        interpreters = {}
        observations = {}
        for stage, row in selected.items():
            target = Path(executables[row["binary"]].path)
            node = selected_node_interpreter(target, row["command_path"])
            if node is not None and node not in observations:
                observations[node] = digest(asdict(ExecutableObservation.read(node)))
            interpreters[stage] = observations.get(node)
        selection["interpreters"] = interpreters
        selection["invocation"] = digest(redact(invocation))
    else:
        raise StateConflict("Unknown design authorization version", phase="design")
    return selection


def _checked_selection(engine, version, expected):
    try:
        selection = _selection(engine, version)
    except (ConfigurationError, PolicyViolation) as exc:
        if expected is None:
            raise
        raise DesignSelectionChanged("Could not verify the authorized design launch configuration", phase="design") from exc
    if expected is not None and selection != expected:
        if version == 1 and {**selection, "invocation": expected.get("invocation")} == expected:
            raise LegacyInvocationChanged("Legacy invocation settings or command search path changed", phase="design")
        raise DesignSelectionChanged("Design authorization launch settings changed", phase="design")
    return selection


def _upstream(store, db, run, get):
    return {"authority": source_identity(lambda key: store._submitted_answers(db, run)
                if key == "authority/submitted-answers" else get(key)),
            **{key: digest(get(key)) for key in ("authority/protocol", "authority/correction", "provider_research",
                                                 "prototype", "skills/policy", "skills/external-domain-inputs")}}


def _prototype(engine, run, integration):
    from . import prototype_admission
    from .approvals import prototype_identity
    from .candidate_prototype import CandidatePrototype
    from .candidate_workspace import execution_scope
    from .models import parse_document

    admission = prototype_admission.resolve(engine.store, engine.artifacts, run, work=integration)
    if admission:
        if not admission[3]:
            raise prototype_admission.Blocked("Design re-entry requires the published prototype approval")
        actions = [action.model_dump() for action in parse_document(admission[2]).browser_actions]
        engine._require_cached_prototype_approval(run, integration, actions)
        return admission

    prototype = engine.store.get(run, "prototype")
    if not prototype:
        if ((engine.store.get(run, "clarify") or {}).get("frontend") is True
                or engine.store.get(run, "prototype_approval") is not None):
            raise prototype_admission.Blocked("Cached prototype approval requires the original prototype checkpoint")
        return None
    actions = [action.model_dump() for action in parse_document(prototype).browser_actions]
    candidates = engine.authoring.candidates
    ref = (CandidatePrototype(engine).accepted_source(run, integration, prototype)
           if prototype.get("output_protocol") == "workspace-files-v1" else None)
    work = Path(ref.source) if ref else integration
    with (execution_scope(candidates.execution_binding(ref, []), candidates) if ref else nullcontext()):
        approval = engine._require_cached_prototype_approval(run, work, actions)
        report_ref = engine.store.get(run, "prototype_browser_report")
        own_run = ref.run == run if ref else approval["human"]["run_id"] == run
        if own_run or report_ref:
            try:
                report = engine.artifacts.json(report_ref) if report_ref else None
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise prototype_admission.Blocked("Cached prototype browser report is unavailable") from exc
            if not (engine.approvals.browser_report_current(
                    report, prototype_identity(work, actions), actions, engine.browser_check_version(),
                    expected_routes=engine.approvals.routes(work, actions))
                    and report["results"] == approval["visuals"]):
                raise prototype_admission.Blocked("Cached prototype browser report is no longer current")
    return {"approval": digest(approval), "report": report_ref}


def _quiet(engine, db, run, *, pending=None, parent_claim=None, permit=None, successor=(), starting=None,
           cleanups=None):
    from .clarify_anchor_recovery import _native_refusal, _processes
    from .coverage_rereview import superseded_reservation
    from .output_limit_recovery import Incident
    from .skill_origin import managed_observation

    store = engine.store
    get = _reader(store, db, run)
    _processes(store.root, starting=starting)
    blocked = ("control/cancel", "recovery/active", "delivery/journal", "environment/prerequisite-wait",
               "environment/prerequisite-queue", "recovery/research-acquisition/prerequisite-wait",
               "plan_revision/pending-handoff", "candidate/readme", "authority/accepted/design",
               "authority/accepted/plan", "design", "plan", "develop", "verify", "deliver")
    _require(get(PENDING) == pending and not any(get(key) for key in blocked)
             and not Incident(store, run).active()
             and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND superseded=0 AND answer IS NULL",
                                (run,)).fetchone(), "Another workflow owner, cancellation or a pending question blocks design re-entry")
    downstream = ("plan", "develop", "verify", "deliver")
    _require(not any(store.checkpoint_keys_db(db, run, prefix=prefix + stage)
                     for stage in downstream for prefix in ("candidate/", "invocation/", "provider-result/")),
             "Downstream work already owns this run")
    for namespace in ("coverage-rereview/", "research-rereview/"):
        _require(not any(key.endswith("/authorized") and not get(key.removesuffix("/authorized") + "/finished")
                         for key in store.checkpoint_keys_db(db, run, prefix=namespace)),
                 "Another operator review owns this run")
    observation = None
    if cleanups is None:
        observation = managed_observation(store, run, db=db)
        cleanups = observation.get("provider_cleanup", {})
    for key, row in store.checkpoint_rows_db(db, run, prefix="infra/"):
        if row.get("pending") or row.get("status") in {"starting", "invoking", "running"}:
            _require(key == parent_claim or row.get("operation") in successor
                     or superseded_reservation(engine.artifacts, run, get, cleanups, key, row),
                     "An unrelated managed provider call remains unresolved")
    for key, row in store.checkpoint_rows_db(db, run, prefix="recovery/permits/"):
        _require(key == permit or row.get("phase") == "completed", "An unrelated recovery permit is still open")
    for key, ref in store.checkpoint_rows_db(db, run, prefix="provider-failure/"):
        row = engine.artifacts.json(ref)
        _require(row["run_id"] == run and key == "provider-failure/" + row["attempt"]
                 and row.get("projection_complete") is True and not _native_refusal(row),
                 "A provider refusal or unowned failure blocks design re-entry")
    return observation


def _prove_corrected_review(engine, db, run, phase, ref, record):
    from .ordinary_coverage_recovery import verify_cached_design

    candidates = engine.authoring.candidates
    document = DocumentMetadata.model_validate(phase["metadata"])
    with source_identity_scope(ref, record["spec"]["sensitive_paths"], record["placeholders"]):
        candidates.verify_seal(ref, ref.seal)
        documents = DesignDocuments(engine).manifest(Path(ref.source))
        _require(documents and documents == phase["review_documents"]
                 and tree_hash(Path(ref.source)) == phase["source_hash"], "Rejected architecture documents changed")
        proof = verify_cached_design(engine, run, ref, document, phase, corrected_proof=True, db=db)
    _require(proof is not None, "The completed corrected review could not be proved")
    DesignDocuments(engine).verify_review_artifact(phase)
    return proof, documents


def _quote(engine, db, run, direction, *, version=2, expected_selection=None, pending=None, permit=None):
    from .design_documents import DESIGN_SCOPES
    from .review_authority import VERSION
    from .skill_origin import observe_git

    store, candidates = engine.store, engine.authoring.candidates
    get = _reader(store, db, run)
    phase = get(DESIGN) or {}
    review = phase.get("review") or {}
    run_row = store.run(run)
    generation = _generation(db, run)
    exhausted = get(_EXHAUSTED)
    _require(run_row["status"] == "PAUSED" and run_row["data"].get("last_error") == RecoveryPathExhausted.code
             and phase.get("output_protocol") == "workspace-files-v1" and phase.get("review_correction")
             and review.get("approved") is False and not phase.get("integrated") and "native_rejection" not in phase
             and exhausted == _corrected_exhaustion(review),
             "Run has no recorded format-corrected architecture rejection")
    selection = _checked_selection(engine, version, expected_selection)
    ref = CandidateRef.model_validate(phase["candidate"])
    record = candidates.record(ref)
    spec = record["spec"]
    integration = store.root / "worktrees" / run / "integration"
    upstream = _upstream(store, db, run, get)
    correction = get("authority/correction") or {}
    _require(get("authority/protocol") == VERSION and (not correction or correction.get("completed"))
             and phase["authority_sources"] == upstream["authority"]
             and phase["upstream_sources"] == {**{key: value for key, value in upstream["authority"].items()
                  if key not in {"design", "plan", "plan_revision/current"}},
                  "provider_research": upstream["provider_research"]}
             and phase["request"]["specification"] == get("clarify")
             and phase["review_specification"] == digest(get("clarify"))
             and ref.run == run and spec == phase["spec"] and spec["generation"] == generation + 1
             and spec["allowed_paths"] == DESIGN_SCOPES and record["baseline"]["commit"] == phase["base"]
             and get("skills/policy") and record.get("skill_policy_ref") == get("skills/policy")
             and record["status"] == "EXECUTION_AUTHORIZED" and not record.get("acceptance"),
             "Rejected architecture or upstream authority is stale")
    receipt = engine.authority.receipt(run, review)
    findings = review["authority"]["findings"]
    _require(receipt["basis"]["source_identity"] == upstream["authority"] and findings
             and not review["authority"].get("obligations")
             and all((item["kind"], item["owner"]) == ("defect", "design") for item in findings)
             and not any(row["status"] == "unverified" for row in review["authority"]["coverage"]),
             "Design re-entry requires only evidenced design defects")
    proof, documents = _prove_corrected_review(engine, db, run, phase, ref, record)
    observation = _quiet(engine, db, run, pending=pending, parent_claim=proof["parent_claim"], permit=permit)
    cleanup_keys = {*observation["writers"],
                    *("candidate-cleanup/" + value["writer"]["attempt"] for value in observation["writers"].values()),
                    *("provider-cleanup/" + attempt for attempt in observation["agent_attempts"])}
    cleanup = {key: get(key) for key in sorted(cleanup_keys)}
    _require(all(cleanup.values()), "Original managed cleanup evidence is incomplete")
    baseline = _integration(store, run, integration, phase["base"], git_observer=observe_git, reject_gitlinks=True)
    prototype = _prototype(engine, run, integration)
    successor = digest(["design", generation + 2])
    _require(not observe_git(integration, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=all")
             and not get(f"recovery/gate-history/{generation}")
             and not get("authoring/" + successor) and not get("skills/candidate-reservation/" + successor),
             "The integration baseline or single successor slot is already occupied")
    return {"version": version, "run": run, "generation": generation, "rejection": proof,
            "phase_sha256": digest(phase), "exhaustion_sha256": digest(exhausted), "candidate": ref.id,
            "seal": ref.seal, "documents": documents, "integration": baseline, "upstream": upstream,
            "prototype_admission": digest(prototype), "managed_cleanup": {key: digest(row) for key, row in cleanup.items()},
            "selection": selection, "direction": direction,
            "scope": {"candidate_generation": generation + 2, "design_attempts": 1, "read_only_reviews": 1,
                      "allowed_paths": DESIGN_SCOPES, "stop_before": "design_acceptance"}}


def _authorization(store, db, run):
    records = store.checkpoint_keys_db(db, run, prefix=CORRECTED)
    keys = [key for key in records if key.endswith("/authorized")]
    _require(len(keys) <= 1, "Competing design re-entry authorization records")
    if keys:
        key, = keys
        receipt = store.checkpoint_get_db(db, run, key)
        quote = receipt["quote"]
        _require(receipt == {"actor": "human", "decision": "authorize", "quote": quote, "sha256": digest(quote)}
                 and type(quote["version"]) is int and quote["version"] in (1, 2)
                 and isinstance(quote["selection"], dict) and quote["run"] == run
                 and key == CORRECTED + quote["rejection"]["parent"] + "/authorized"
                 and all(record.startswith(key.removesuffix("authorized")) for record in records),
                 "Operator design re-entry receipt changed")
        return key, receipt

    def marked(pending):
        return isinstance(pending, dict) and "corrected_design_reentry" in pending

    get = _reader(store, db, run)
    _require(not records and not marked(get(PENDING))
             and not marked(((get(DESIGN) or {}).get("spec") or {}).get("contracts"))
             and not any(isinstance(row, dict) and marked(row.get("pending")) for _, row in
                         store.checkpoint_rows_db(db, run, prefix="recovery/gate-history/")),
             "Retained design re-entry evidence lost its operator authorization")


def hold_unconsented_rejection(engine, requested):
    """A persisted corrected negative cannot enter the ordinary stage loop."""
    from .ordinary_coverage_recovery import reconcile_design_rejection

    store, run = engine.store, requested["id"]
    with store.connect() as db:
        get = _reader(store, db, run)
        phase, exhausted = get(DESIGN) or {}, get(_EXHAUSTED)
        review = phase.get("review") if isinstance(phase, dict) else None
        if (not isinstance(phase, dict) or not phase or phase.get("integrated")
                or review is not None and not (isinstance(review, dict) and review.get("approved") is False
                                                and phase.get("review_correction"))
                or any(key.endswith("/authorized")
                       for key in store.checkpoint_keys_db(db, run, prefix=CORRECTED))):
            return None
    early = review is None
    try:
        if early:
            phase = reconcile_design_rejection(engine, run, phase)
            if phase is None:
                return None
            review = phase["review"]
        expected = _corrected_exhaustion(review)
        if exhausted == expected and (requested["status"], requested["data"].get("pause_reason"),
                requested["data"].get("last_error")) == ("PAUSED", expected["reason"], RecoveryPathExhausted.code):
            return requested
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            get = _reader(store, db, run)
            _require(get(DESIGN) == phase and get(_EXHAUSTED) == exhausted and exhausted in (None, expected),
                     "Corrected rejection evidence changed before restoring its hold")
            if exhausted is None:
                ref = CandidateRef.model_validate(phase["candidate"])
                _prove_corrected_review(engine, db, run, phase, ref, engine.authoring.candidates.record(ref))
                store._put(db, run, _EXHAUSTED, expected)
                store._event(db, run, "recovery.path_exhausted", {"reason": expected["reason"]})
            store._update_run(db, run, status="PAUSED", pause_reason=expected["reason"],
                              last_error=RecoveryPathExhausted.code)
    except (AA2Error, *_BAD_EVIDENCE):
        # Keep the verdict and partial proof available for offline diagnosis.
        reason = ("corrected_negative_reconciliation_blocked" if early else "corrected_design_reentry_blocked")
        if requested["status"] != "PAUSED" or requested["data"].get("pause_reason") != reason:
            store.update(run, status="PAUSED", pause_reason=reason)
    return store.run(run)


def _review_launch(operation, ref, context, schema):
    return {"operation": operation, "candidate": ref.id, "seal": ref.seal,
            "request": digest([context, schema.model_json_schema()])}


def bind_corrected_ticket(router, get, rows, stage, context, schema, run, operation, access, data):
    owner = _CORRECTED_DISPATCH.get()
    marker = data["spec"]["contracts"].get("corrected_design_reentry")
    if owner is None and marker is None:
        return
    _require(owner is not None and owner.engine.agent is router and owner.run == run
             and marker == owner.receipt["sha256"] and get(owner.key) == owner.receipt
             and get(owner.slot + "/reset") and get(owner.stop_key) is None,
             "Managed design call lost its exact re-entry owner")
    rows.update({key: get(key) for key in (owner.key, owner.slot + "/reset", owner.stop_key)})
    if owner.legacy:
        admission = get(owner.admission_key)
        _require(admission and admission["authorization"] == owner.binding
                 and admission["candidate"] == access.candidate.id,
                 "Managed design call changed its preparation reservation")
        rows.update({owner.admission_key: admission, owner.slot + "/finished": get(owner.slot + "/finished")})
    generation = owner.quote["scope"]["candidate_generation"]
    _require(data["spec"]["generation"] == generation, "Managed design call lost its successor generation")
    if (stage, access.mode, access.purpose) == ("design", "candidate_write", "architecture"):
        _require(operation == f"design/workspace/{generation}", "Managed design writer crossed its reserved operation")
    else:
        ref = access.candidate
        key = owner.slot + "/review"
        launch = get(key)
        _require((stage, access.mode, access.purpose) == ("review", "read_only", "design_review")
                 and operation == "design/review/" + ref.seal["hash"]
                 and launch == _review_launch(operation, ref, context, schema),
                 "Managed design review lost its exact reserved operation")
        rows[key] = launch


def require_corrected_claim(launch, db, record):
    """Check the original source and bound successor at the ordinary claim transaction."""
    owner = _CORRECTED_DISPATCH.get()
    ticket = launch.ticket
    guards = dict(ticket.guards)
    if owner is None and not any(key.startswith(CORRECTED) for key in guards):
        return True
    _require(owner is not None and owner.key in guards, "Managed design claim lost its active re-entry owner")
    stage, context, schema, workspace, run, operation, _, access = launch.request
    owner.successor(db, claiming=launch, starting=(record, {"version": 3, "status": "starting",
                    "paths": [str(path) for path in launch.paths], "cwd": str(workspace)}))
    _require(digest(asdict(launch.projection.executable)) == owner.quote["selection"]["executables"][stage],
             "Managed design claim changed the authorized provider executable")
    get = _reader(launch.router.store, db, run)
    candidates = owner.engine.authoring.candidates
    data = get(candidates._key(access.candidate.id))
    rows = {}
    bind_corrected_ticket(launch.router, get, rows, stage, context, schema, run, operation, access, data)
    candidates.verify_seal(access.candidate, access.input_seal)
    return all(guards.get(key) == digest(value) for key, value in rows.items())


def design_reentry_quote(project, run, direction=None, *, expected=None):
    """Quote without writes, or compare and set the exact human authorization."""
    from .approvals import PrototypeApprovals
    from .artifacts import ArtifactStore
    from .candidate_workspace import CandidateWorkspace
    from .config import ConfigStore
    from .context import ContextBuilder
    from .engine import WorkflowEngine
    from .environment import EnvironmentManager
    from .providers import ProviderRouter
    from .recovery_policy import RecoveryPolicy
    from .state_connection import check_project_format
    from .store import Store
    from .workflow_authority import WorkflowAuthority

    _require(re.fullmatch(r"[A-Za-z0-9_-]+", run) and (direction is None or len(direction) <= 4096 and direction.strip())
             and (expected is None or re.fullmatch(r"[0-9a-f]{64}", expected)),
             "Design re-entry requires an exact run, bounded optional direction and exact approval hash")
    try:
        with ExitStack() as scope:
            if expected is None:
                # Require existing locks and a reconciled SQLite image. The
                # immutable URI prevents a read from creating WAL or SHM files.
                store = scope.enter_context(Store.immutable_snapshot(project))
            else:
                scope.enter_context(file_lock(project.resolve() / ".aa2/controller.lock", blocking=False, existing=True))
                check_project_format(project)
                store = Store(project)
            scope.enter_context(file_lock(store.root / "config.lock", blocking=False, existing=True))
            db = scope.enter_context(store.connect())
            db.execute("BEGIN" if expected is None else "BEGIN IMMEDIATE")
            previous = _authorization(store, db, run)
            if previous:
                key, receipt = previous
                _require(expected == receipt["sha256"] and direction == receipt["quote"]["direction"],
                         "This architecture rejection already has its one exact authorization")
                stop = store.checkpoint_get_db(db, run, key.removesuffix("/authorized") + "/finished")
                resumed = store.checkpoint_get_db(db, run, key.removesuffix("/authorized") +
                                                  "/preparation-resume/finished")
                return {**receipt, **({"stop": stop} if stop else {}),
                        **({"preparation_resume_stop": resumed} if resumed else {})}
            engine = object.__new__(WorkflowEngine)
            engine.store = store if expected is None else Store(project, readonly=True)
            engine.config = ConfigStore(project)
            engine.artifacts = ArtifactStore(store.root, store=engine.store)
            engine.contexts = ContextBuilder(engine.config.load().sensitive_paths)
            engine.authoring = SimpleNamespace(candidates=CandidateWorkspace(engine.store, None))
            engine.agent = ProviderRouter(engine.config, engine.store, None)
            engine.authority, engine.recovery_policy = WorkflowAuthority(engine), RecoveryPolicy(engine)
            engine.approvals = PrototypeApprovals(engine.store, engine.artifacts,
                                                  document_reader=engine.authority.document_text)
            engine.environments = EnvironmentManager(engine.config, None, store=engine.store)
            quote = _quote(engine, db, run, direction)
            sha = digest(quote)
            if expected is None:
                return {"quote": quote, "sha256": sha}
            _require(expected == sha, "The design re-entry quote is stale")
            receipt = {"actor": "human", "decision": "authorize", "quote": quote, "sha256": sha}
            key = CORRECTED + quote["rejection"]["parent"] + "/authorized"
            store._put(db, run, key, receipt, corrected_design_reentry=True)
            store._event(db, run, "design_reentry.authorized", {"receipt": key, "sha256": sha})
            return receipt
    except _BAD_EVIDENCE:
        raise StateConflict("Corrected architecture review evidence is unavailable or malformed", phase="design") from None


@dataclass(frozen=True)
class CorrectedDesignRejection:
    engine: object
    run: str
    key: str
    receipt: dict
    legacy: bool = False

    @property
    def quote(self):
        return self.receipt["quote"]

    @property
    def integration(self):
        return Path(self.quote["integration"]["path"])

    @property
    def binding(self):
        return {"receipt": self.key, "sha256": self.receipt["sha256"]}

    @property
    def slot(self):
        return self.key.removesuffix("/authorized")

    @property
    def admission_key(self):
        return self.slot + "/preparation-resume"

    @property
    def stop_key(self):
        return (self.admission_key if self.legacy else self.slot) + "/finished"

    @property
    def preserve(self):
        proof = self.quote["rejection"]
        return ("invocation/" + proof["parent"], "invocation/" + proof["child"], "provider-result/" + proof["child"])

    @classmethod
    def load(cls, engine, run, pending):
        if "corrected_design_reentry" not in pending:
            return None
        with engine.store.connect() as db:
            authorization = _authorization(engine.store, db, run)
        _require(authorization, "Design re-entry lost its human authorization")
        owner = cls(engine, run, *authorization)
        _require(pending["corrected_design_reentry"] == owner.binding, "Design re-entry receipt does not own this reset")
        return owner

    def require(self, db, pending=None, *, permit=None):
        get = _reader(self.engine.store, db, self.run)
        _require(get(self.key) == self.receipt and get(self.slot + "/finished") is None
                 and (pending is None or (pending.get("stage"), pending.get("generation"),
                      pending.get("corrected_design_reentry"), pending.get("reason"), pending.get("controller_owned"),
                      pending.get("supersede_keys")) == ("design", self.quote["generation"], self.binding,
                      get(_EXHAUSTED)["reason"], True, []) and not pending.get("correction_permit")
                      and pending.get("evaluation") == (get("replanning/progress") or {}).get("evaluations")),
                 "Design reset lost its exact operator authorization")
        _require(_quote(self.engine, db, self.run, self.quote["direction"], version=self.quote["version"],
                        expected_selection=self.quote["selection"], pending=pending,
                        permit=permit) == self.quote, "The authorized architecture rejection changed")

    def prepare(self):
        store = self.engine.store
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            get = _reader(store, db, self.run)
            if _generation(db, self.run) == self.quote["generation"]:
                pending = get(PENDING)
                if pending is None:
                    self.require(db)
                    store._prepare_replan(db, self.run, "design", get(_EXHAUSTED)["reason"], owner=lambda _, row: {
                        **row, "controller_owned": True, "supersede_keys": [], "corrected_design_reentry": self.binding})
                else:
                    _require(pending.get("corrected_design_reentry") == self.binding,
                             "A different controller reset already owns this run")
                return True
        return False

    def record_reset(self, db, history_key, history):
        get = _reader(self.engine.store, db, self.run)
        permit_key = history["pending"]["permit"]
        cycle_key = "recovery/cycles/" + get(permit_key)["cycle_id"]
        result = {"authorization": self.binding, "rows": {
            key: digest(get(key)) for key in (history_key, permit_key, cycle_key)}}
        self.engine.store._put(db, self.run, self.slot + "/reset", result, corrected_design_reentry=True)

    def reset_source(self, db):
        from .skill_origin import observe_git

        store, run = self.engine.store, self.run
        get = _reader(store, db, run)
        quote, proof = self.quote, self.quote["rejection"]
        generation = quote["scope"]["candidate_generation"]
        history_key = f"recovery/gate-history/{quote['generation']}"
        history = get(history_key) or {}
        pending = history.get("pending") or {}
        archived = history.get("checkpoints") or {}
        phase = archived.get(DESIGN)
        permit_key = pending.get("permit", "")
        permit = get(permit_key) or {}
        cycle_key = "recovery/cycles/" + permit.get("cycle_id", "")
        reset_rows = {key: get(key) for key in (history_key, permit_key, cycle_key)}
        cleanup = {key: get(key) for key in quote["managed_cleanup"]}
        cycle = reset_rows[cycle_key] or {}
        outcome = {"status": "gate_reset", "stage": "design"}
        replans = _generation(db, run)
        _require(type(quote["generation"]) is int and generation == quote["generation"] + 2
                 and type(replans) is int and replans == generation - 1 and get(self.key) == self.receipt
                 and not store.checkpoint_keys_db(db, run, prefix=PENDING)
                 and all(reset_rows.values()) and history["version"] == 1
                 and get(self.slot + "/reset") == {"authorization": self.binding, "rows": {
                     key: digest(value) for key, value in reset_rows.items()}}
                 and pending.get("corrected_design_reentry") == self.binding
                 and (pending["stage"], pending["generation"], pending["granted"], pending["controller_owned"],
                      pending["supersede_keys"]) == ("design", quote["generation"], True, True, [])
                 and pending["reason"] == get(_EXHAUSTED)["reason"]
                 and (permit["actor"], permit["phase"], permit["owner"], permit["action"]["action"]) ==
                     ("human", "completed", "gates", "design")
                 and permit["outcome"] == outcome and permit["outcome_hash"] == digest(outcome)
                 and permit["authority_failure"]["evidence"]["operator_receipt"] == self.binding
                 and (cycle["id"], cycle["owner"], cycle["failure_id"], cycle["observation"], cycle["phase"],
                      cycle["permits"], cycle["outcomes"]) == (permit["cycle_id"], "gates",
                      permit["action"]["failure_id"], pending["evaluation"], "completed", [permit_key], outcome)
                 and digest(phase) == quote["phase_sha256"]
                 and all(digest(get(key)) == sha for key, sha in proof["rows"].items())
                 and {key: digest(row) for key, row in cleanup.items()} == quote["managed_cleanup"]
                 and all(archived.get(key) == get(key) for key in self.preserve)
                 and digest(get(_EXHAUSTED)) == quote["exhaustion_sha256"]
                 and _upstream(store, db, run, get) == quote["upstream"]
                 and _integration(store, run, self.integration, quote["integration"]["head"],
                                  git_observer=observe_git, reject_gitlinks=True) == quote["integration"]
                 and digest(_prototype(self.engine, run, self.integration)) == quote["prototype_admission"],
                 "Design successor lost its original rejection, reset or upstream inputs")
        _checked_selection(self.engine, quote["version"], quote["selection"])
        DesignDocuments(self.engine).verify_review_artifact(phase)
        _require(self.engine.artifacts.json(proof["proposal_artifact"]) == phase["review"],
                 "The corrected response artifact is unavailable")
        candidate = CandidateRef.model_validate(phase["candidate"])
        candidates = self.engine.authoring.candidates
        data = candidates.record(candidate)
        with source_identity_scope(candidate, data["spec"]["sensitive_paths"], data["placeholders"]):
            candidates.verify_seal(candidate, candidate.seal)
        return phase, cleanup

    def expected_marker(self, db, phase):
        get = _reader(self.engine.store, db, self.run)
        upstream = _upstream(self.engine.store, db, self.run, get)
        sources = upstream["authority"]
        context = self.author_context(phase)
        _require(context["specification"] == get("clarify"), "Retained architecture specification changed")
        return self.engine._design_marker(self.run, phase["base"], context, sources,
            {**{key: value for key, value in sources.items() if key not in {"design", "plan", "plan_revision/current"}},
             "provider_research": upstream["provider_research"]}, self.quote["scope"]["candidate_generation"], reentry=self)

    def legacy_stop(self, db):
        from .design_documents import DESIGN_SCOPES

        generation = self.quote["generation"]
        stop = self.engine.store.checkpoint_get_db(db, self.run, self.slot + "/finished")
        _require(type(generation) is int and generation >= 0
                 and self.quote["scope"] == {"candidate_generation": generation + 2,
                     "design_attempts": 1, "read_only_reviews": 1,
                     "allowed_paths": DESIGN_SCOPES, "stop_before": "design_acceptance"}
                 and (self.quote["direction"] is None or isinstance(self.quote["direction"], str)
                      and self.quote["direction"].strip() and len(self.quote["direction"]) <= 4096)
                 and digest(stop) == digest({"status": "blocked", "code": StateConflict.code,
                     "authorization": self.binding, "generation": generation + 1}),
                 "Saved design stop has no legacy preparation position")
        return checkpoint_wire_sha256_db(db, self.run, self.slot + "/finished")

    def preparation_binding(self, get, wire_hash, marker, candidate):
        return {"version": 1, "authorization": self.binding, "finished_sha256": wire_hash,
                "reset_sha256": digest(get(self.slot + "/reset")), "marker_sha256": digest(marker),
                "generation": self.quote["scope"]["candidate_generation"], "candidate": candidate}

    def require_preparation_resume(self, db, phase):
        from .skill_candidates import reservation_inputs, reservation_value

        store, run = self.engine.store, self.run
        get = _reader(store, db, run)
        expected = self.expected_marker(db, phase)
        spec = CandidateSpec.model_validate(expected["spec"])
        key, legacy_key, guard, request = reservation_inputs(spec, expected["base"], None, None, None)
        admission = get(self.admission_key) or {}
        cid = admission["candidate"]
        marker = get(DESIGN)
        _require(re.fullmatch(r"candidate_[0-9a-f]{16}", cid)
                 and admission == self.preparation_binding(get, self.legacy_stop(db), expected, cid)
                 and digest({key: marker[key] for key in expected}) == digest(expected)
                 and get(key) == reservation_value(spec, expected["base"], cid, None)
                 and not store.checkpoint_keys_db(db, run, prefix=legacy_key)
                 and get(guard) == {"request": request, "candidate": cid},
                 "Design preparation resume lost its exact candidate reservation")
        return cid

    def needs_workspace(self, db, phase):
        from .skill_candidates import reservation_inputs

        store, run = self.engine.store, self.run
        get = _reader(store, db, run)
        generation = self.quote["scope"]["candidate_generation"]
        if get("authoring/" + digest(["design", generation])) is not None:
            return False
        if get(DESIGN) is None:
            return True
        marker = self.expected_marker(db, phase)
        _require(digest(get(DESIGN)) == digest(marker), "Design successor has an incomplete marker")
        spec = CandidateSpec.model_validate(marker["spec"])
        slot, legacy, guard, _ = reservation_inputs(spec, marker["base"], None, None, None)
        return not store.checkpoint_rows_db(db, run, keys=(slot, legacy, guard))

    def successor(self, db, *, starting=None, claiming=None):
        store, run = self.engine.store, self.run
        get = _reader(store, db, run)
        _require(self.stop_key not in store.checkpoint_keys_db(db, run, prefix=self.stop_key),
                 "Design successor already has a stop")
        phase, cleanup = self.reset_source(db)
        cid = self.require_preparation_resume(db, phase) if self.legacy else None
        quote = self.quote
        generation = quote["scope"]["candidate_generation"]
        successor = get(DESIGN) or {}
        if cid is not None:
            lifecycle = get(self.engine.authoring.candidates._key(cid))
            author = get("authoring/" + digest(["design", generation]))
            _require((lifecycle is None or lifecycle["spec"] == successor["spec"]
                      and lifecycle["baseline_commit"] == successor["base"])
                     and (author is None or lifecycle and author["candidate"]["id"] == cid
                          and author["candidate"]["run"] == run)
                     and (not successor.get("metadata") or author and author["status"] == "sealed"
                          and author["candidate"] == successor.get("candidate")),
                     "Design preparation resume changed its candidate or writer")
        operations = [f"design/workspace/{generation}"]
        if successor:
            _require(successor["spec"]["generation"] == generation
                     and successor["spec"]["contracts"].get("corrected_design_reentry") == self.receipt["sha256"]
                     and successor["spec"]["allowed_paths"] == quote["scope"]["allowed_paths"]
                     and successor["request"] == self.author_context(phase) and successor["base"] == phase["base"]
                     and not successor.get("integrated") and not successor.get("review"),
                     "A different candidate occupies the authorized architecture successor")
            if successor.get("candidate"):
                _require(cid is None or successor["candidate"]["id"] == cid,
                         "Design successor changed its preparation candidate")
                operations.append("design/review/" + successor["candidate"]["seal"]["hash"])
        if cid is not None:
            from .corrected_design_preparation import require_successor_launches

            require_successor_launches(self, db, operations, successor, lifecycle, author, claiming=claiming)
        # The successor may be opening its writer. Reuse the verified, quote-bound cleanup facts.
        cleanups = {key.removeprefix("provider-cleanup/"): row for key, row in cleanup.items()
                    if key.startswith("provider-cleanup/")}
        _quiet(self.engine, db, run, parent_claim=quote["rejection"]["parent_claim"], successor=operations, starting=starting,
               cleanups=cleanups)
        return phase

    def author_context(self, phase):
        return {**phase["request"], "controller_feedback": {
            "operator_direction": self.quote["direction"], "rejected_review": phase["review_artifact"],
            "rejected_documents": phase["metadata"]["document_refs"],
            "instruction": "Revise the evidenced architecture defects within the existing requirements. "
                           "Operator direction scopes this revision and does not replace the accepted specification."}}

    async def review(self, ref, document, phase):
        engine, run, store = self.engine, self.run, self.engine.store
        access = _access(ref, "design_review")
        operation = "design/review/" + ref.seal["hash"]
        work = Path(ref.source)
        context, schema = engine._prepare_invocation_context("review", engine._design_review_context(
            ref, document, phase["request"]), ReviewResult, work, run, operation, access)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.successor(db)
            get = _reader(store, db, run)
            key = self.slot + "/review"
            launch = _review_launch(operation, ref, context, schema)
            spent = get(key)
            evidence = any(store.checkpoint_keys_db(db, run, prefix=prefix + operation)
                           for prefix in ("infra/", "invocation/", "provider-result/"))
            if spent is None:
                _require(not evidence, "Design successor review has an unowned attempt")
                store._put(db, run, key, launch, corrected_design_reentry=True)
            else:
                _require(spent == launch and get("provider-result/" + operation),
                         "Design review attempt is occupied without a verified result")
        # Bypass proposal correction and dispute routing for this one call.
        review = await engine._invoke_once("review", context, schema, work, run, operation, fresh=True,
            interactive_retry=False, workspace_access=access, _persisted_only=spent is not None)
        body = review.model_dump()
        phase = {**phase, "review": body, "review_artifact": engine.artifacts.put(body, "review")}

        def verify(db, get):
            saved = get("invocation/" + operation) or {}
            selected = self.quote["selection"]
            retained = engine._retained_ordinary_completion("review", context, schema, work, run, operation, access,
                phase["source_hash"], saved, require_retired_cleanup=True, db=db)
            receipt = engine.authority.receipt(run, body)
            transport = _transport(saved)
            _require(get(key) == launch and retained and not retained[4] and retained[3].model_dump() == body
                     and transport.get("version") == 2 and transport.get("selection") == selected["review"]
                     and transport.get("logical_attempt") == digest([operation, ref.seal])
                     and phase["review_artifact"] == saved.get("artifact")
                     and receipt["operation"] == operation and receipt["basis"] == context["controller_review_basis"]
                     and store.checkpoint_keys_db(db, run, prefix="infra/" + operation + "/")
                          == ["infra/" + operation + "/" + selected["provider"]]
                     and not any(store.checkpoint_keys_db(db, run, prefix=prefix + operation + "/")
                                 for prefix in ("invocation/", "provider-result/")),
                     "Successor has no exact independently reviewed verdict")

        return self.finish("approved" if review.approved else "rejected", phase=phase, operation=operation,
                           publication=verify)

    def finish(self, status, *, phase=None, operation=None, code=None, publication=None):
        store, run = self.engine.store, self.run
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            get = _reader(store, db, run)
            _require(get(self.key) == self.receipt
                     and self.stop_key not in store.checkpoint_keys_db(db, run, prefix=self.stop_key),
                     "Design re-entry stop receipt already exists or lost its authorization")
            result = {"version": 1, "status": status, "authorization": self.binding, "generation": _generation(db, run)}
            if self.legacy:
                archived, _ = self.reset_source(db)
                self.require_preparation_resume(db, archived)
                result["preparation_resume"] = digest(get(self.admission_key))
            if phase is not None:
                self.successor(db)
                _require(get(DESIGN) == {key: value for key, value in phase.items()
                                        if key not in {"review", "review_artifact"}},
                         "Design review candidate changed before recording the stop")
                publication(db, get)
                store._put(db, run, DESIGN, phase)
                result.update(operation=operation, candidate=phase["candidate"], verdict=digest(phase["review"]),
                              artifact=phase["review_artifact"])
            if code:
                result["code"] = code
            if code in (DesignSelectionChanged.code, LegacyInvocationChanged.code):
                store._event(db, run, "design_reentry.blocked", {"code": code})
            store._put(db, run, self.stop_key, result, corrected_design_reentry=True)
            store._update_run(db, run, status="PAUSED", pause_reason="corrected_design_reentry_" + status)
        return store.run(run)


async def start_corrected_design(engine, requested, *, provider, allow_resume, stop_after):
    from .candidate_preparation import CandidatePreparation, WorkspacePreparationError
    from .corrected_design_preparation import legacy_position
    from .providers import ProviderRouter

    store, run = engine.store, requested["id"]
    owner = None
    try:
        with store.connect() as db:
            if _authorization(store, db, run) is None:
                return None
        with file_lock(store.root / "config.lock", blocking=False, existing=True):
            preparation = None
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                authorization = _authorization(store, db, run)
                _require(authorization, "Design re-entry lost its human authorization")
                key, receipt = authorization
                slot = key.removesuffix("/authorized")
                keys = set(store.checkpoint_keys_db(db, run, prefix=slot + "/"))
                owner = CorrectedDesignRejection(engine, run, key, receipt, legacy=slot + "/finished" in keys)
                if not allow_resume or owner.legacy and owner.stop_key in keys:
                    return requested
                if not owner.legacy and (any(name.startswith(owner.admission_key) for name in keys)
                        or requested["data"].get("pause_reason") == "corrected_design_reentry_blocked"):
                    return requested
                if (not isinstance(engine.agent, ProviderRouter) or stop_after is not None
                        or provider not in (None, owner.quote["selection"]["provider"])):
                    store._event(db, run, "design_reentry.blocked", {"code": "different_provider_or_boundary"})
                    return requested
                get = _reader(store, db, run)
                stop = get(slot + "/finished")
                if owner.legacy and (not isinstance(stop, dict) or "version" in stop or stop.get("status") != "blocked"):
                    return requested
                legacy_pending = owner.legacy and owner.admission_key not in keys
                reset_pending = not owner.legacy and _generation(db, run) == owner.quote["generation"]
                if legacy_pending:
                    phase, wire_hash, marker = legacy_position(owner, db)
                elif reset_pending:
                    pending = get(PENDING)
                    owner.require(db, pending, permit=(pending or {}).get("permit"))
                else:
                    phase = owner.successor(db)

                def admit(db, cid):
                    _, current_wire_hash, current_marker = legacy_position(owner, db)
                    _require((current_wire_hash, current_marker) == (wire_hash, marker),
                             "Legacy design preparation changed before reservation")
                    value = owner.preparation_binding(_reader(store, db, run), wire_hash, marker, cid)
                    store._put(db, run, owner.admission_key, value, corrected_design_reentry=True)
                    store._update_run(db, run, status="RUNNING", pause_reason=None)

                needs_preparation = legacy_pending or reset_pending or (not owner.legacy and owner.needs_workspace(db, phase))
                if needs_preparation:
                    try:
                        preparation = CandidatePreparation.probe(store.root, run,
                            owner.quote["scope"]["candidate_generation"], receipt["sha256"],
                            admit=admit if legacy_pending else None)
                    except WorkspacePreparationError as exc:
                        store._event(db, run, "design_reentry.blocked", {"code": exc.code, "reason": exc.requirement.reason})
                        if not owner.legacy and not reset_pending and requested["status"] == "RUNNING":
                            store._update_run(db, run, status="PAUSED",
                                              pause_reason="corrected_design_reentry_preparation_blocked")

            if needs_preparation and preparation is None:
                return store.run(run)
            if reset_pending and owner.prepare():
                await engine._resume_replan(run)
            if not legacy_pending:
                with store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    phase = owner.successor(db)
                    store._update_run(db, run, status="RUNNING", pause_reason=None)
            token = _CORRECTED_DISPATCH.set(owner)
            try:
                return await engine._candidate_design(run, owner.integration, owner.author_context(phase),
                                                      reentry=owner, preparation=preparation)
            finally:
                _CORRECTED_DISPATCH.reset(token)
    except BusyProject:
        return store.run(run)
    except (asyncio.CancelledError, PostCommitError) as exc:
        if owner and not store.get(run, owner.stop_key) and (not owner.legacy or store.get(run, owner.admission_key)):
            store.update(run, status="PAUSED", pause_reason="corrected_design_reentry_interrupted")
        if isinstance(exc, asyncio.CancelledError):
            raise
        return store.run(run)
    except (AA2Error, *_BAD_EVIDENCE) as exc:
        if owner and not store.get(run, owner.stop_key) and (not owner.legacy or store.get(run, owner.admission_key)) and (
                store.run(run)["data"].get("replans", 0) == owner.quote["generation"] + 1):
            status = "malformed" if isinstance(exc, InvalidStructuredResponse) else "blocked"
            try:
                return owner.finish(status, code=getattr(exc, "code", "invalid_reentry_evidence"))
            except (AA2Error, *_BAD_EVIDENCE):
                pass  # An unproved admission cannot publish a terminal receipt.
        store.event(run, "design_reentry.blocked", {"code": getattr(exc, "code", "invalid_reentry_evidence")})
        if owner is None or owner.legacy and store.run(run)["status"] == "RUNNING":
            store.update(run, status="PAUSED", pause_reason="corrected_design_reentry_blocked")
        return store.run(run)
    except Exception as exc:
        raise engine._internal_error(run, exc) from None


def current_decision(engine, run, request):
    active = _DISPATCH.get()
    if active is None:
        return None
    owner, original = active
    if (owner.engine, owner.run, original) != (engine, run, request):
        raise StateConflict("Architecture decision crossed its original controller request")
    return owner


def decision_owner(router, db, get, rows, context, schema, work, run, operation, access):
    active = _DISPATCH.get()
    if active is None:
        return None
    owner, request = active
    if ((router, run, work, access, schema) != (owner.engine.agent, owner.run, owner.work, owner.access, DecisionResult)
            or owner.pending.get("granted") is not False):
        raise StateConflict("Architecture decision crossed its original read-only candidate")
    owner.require(db)
    suffix, authorization = owner.authorization(get, request)
    permit_key = "recovery/permits/" + suffix
    vacant = [permit_key, "recovery/cycles/" + request["scope"]["cycle_id"],
              "decisions/applied/" + digest([permit_key, request])]
    if (get(owner.pin) != digest(authorization) or any(get(key) is not None for key in vacant)
            or (get("delivery/journal") or {}).get("publication_started")):
        raise StateConflict("Architecture decision lost its live authorization slot")
    expected, decision = owner.decision_inputs(get, request, operation)
    if context != expected or _claims(router.store, db, run, operation):
        raise StateConflict("Architecture decision changed its prepared request or attempt")
    rows.update({key: get(key) for key in (*owner.phase["native_rejection"]["rows"], DESIGN, PENDING,
        "replanning/progress", "recovery/active", "delivery/journal", owner.pin, *vacant)})
    rows.update(authorization)
    rows.update(decision)
    return PENDING, owner.logical_attempt(operation), owner.phase["authority_sources"]


def require_ticket_source(store, db, ticket):
    active = _DISPATCH.get()
    if active is None:
        return False
    owner, _ = active
    if ((store.root, ticket.run, ticket.workspace, ticket.logical_attempt)
            != (owner.engine.store.root, owner.run, owner.work, owner.logical_attempt(ticket.operation))):
        return False
    owner.require(db)
    return True
