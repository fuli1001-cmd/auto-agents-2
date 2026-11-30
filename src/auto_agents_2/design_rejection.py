"""Own the automated return from one newly rejected native architecture."""
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .action_authority import transition_effects
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .decisions import (
    DecisionRequest,
    DecisionResult,
    DecisionService,
    decision_reference_catalog,
    decision_request_identity,
)
from .design_documents import DesignDocuments
from .errors import ProviderError
from .evidence import invocation_identity
from .faults import StateConflict
from .models import DocumentMetadata, ReviewResult
from .recovery import FailureRecord, RecoveryDecision
from .recovery_identity import authorization_binding
from .review_authority import source_identity
from .util import digest
from .workflow_authority import review_candidate
from .workspace import git, tree_hash

PENDING = "replanning/pending"
DESIGN = "candidate/design"
_DISPATCH = ContextVar("native_design_rejection", default=None)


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


def _integration(store, run, path, base):
    if (path != store.root / "worktrees" / run / "integration" or not path.is_dir()
            or path.resolve() != path or git(path, "rev-parse", "HEAD") != base):
        raise StateConflict("Architecture rejection integration baseline changed")
    return {"path": str(path), "head": base, "tree": tree_hash(path)}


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
