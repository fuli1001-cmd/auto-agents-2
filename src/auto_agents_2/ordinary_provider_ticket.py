"""Controller-owned, provider-neutral authorization for one prepared request.

A ticket records ownership only. It does not qualify a native runtime, reserve a
physical attempt, publish a result, or authorize a provider process.
"""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import SimpleNamespace

from . import prototype_versions, research_acquisition
from .artifacts import ArtifactStore
from .authoring import registered_author_schema
from .candidate_workspace import CandidateWorkspace
from .errors import ControllerContractError, PolicyViolation
from .models import EvidencePlanReview, ReviewResult, strict_schema
from .faults import StateConflict
from .native_ordinary_owner import bind_task_repair, ordinary_owner
from .provider_permissions import invocation_role
from .prototype_review import PrototypeReview, context_basis_current
from .review_authority import source_identity
from .research_review_operation import candidate_operation
from .skill_policy import SkillPolicyService
from .util import digest
from .workflow_authority import WorkflowAuthority


_STAGE_WRITERS = {
    "clarify": ("specification", "candidate/clarify"),
    "provider_research": ("research", "candidate/provider_research"),
    "prototype": ("prototype", "prototype/pending"),
    "design": ("architecture", "candidate/design"),
    "plan": ("initial_plan", "candidate/plan"),
    "readme": ("documentation", "candidate/readme"),
}
_STAGE_REVIEWS = {
    ("coverage_review", "coverage_review"): ("clarify", "assessment", "metadata", ReviewResult),
    ("review", "research_review"): ("provider_research", "research", "document", ReviewResult),
    ("review", "design_review"): ("design", "design", "metadata", ReviewResult),
    ("review", "plan_review"): ("plan", "plan", "metadata", EvidencePlanReview),
}
_TASK_ACTIONS = {("implement", "implementation"), ("implement", "task_repair"), ("review", "implementation_review")}
_RESEARCH_RECOVERY = ("provider_research", "research_recovery")


@dataclass(frozen=True)
class OrdinaryTicket:
    version: int
    state: Path
    run: str
    stage: str
    operation: str
    role: str
    purpose: str
    workspace: Path
    provider: str
    kind: str
    selection: str
    logical_attempt: str
    access_hash: str
    source_seal: str
    schema_hash: str
    request_hash: str
    producer: str
    guards: tuple[tuple[str, str], ...]
    review_sources: tuple[tuple[str, str], ...]
    issuance: tuple[int, str, str] | None = None

    def public_record(self):
        value = asdict(self)
        if self.issuance is None:
            value.pop("issuance")
        return {**value, "state": str(self.state), "workspace": str(self.workspace)}

    def owns(self, get):
        """Check checkpoint rows inside the caller's transaction, not a cached flag."""
        return all(digest(get(key)) == fingerprint for key, fingerprint in self.guards)

    def owns_db(self, store, db, *, claim=None):
        """Use one snapshot for the run, review sources and owned launch slot."""
        row = db.execute("SELECT status FROM runs WHERE id = ?", (self.run,)).fetchone()
        get = lambda key: store.checkpoint_get_db(db, self.run, key)
        if store.root != self.state or row is None or row[0] != "RUNNING":
            return False
        if claim is None:
            owned = self.owns(get)
        else:
            infra = "infra/" + self.operation + "/" + self.provider
            owned = (get(infra) == claim
                     and all(digest(get(key)) == fingerprint for key, fingerprint in self.guards if key != infra))
        if owned and (self.stage, self.producer) == ("decision", "replanning/pending"):
            from .design_rejection import require_ticket_source

            owned = require_ticket_source(store, db, self)
        if owned and any(key == prototype_versions.CATALOG for key, _ in self.guards):
            # Questions live outside checkpoint_records. Recheck them at both
            # reservation and publication, even when the catalog hash still matches.
            owned = _revision_parent(store, db, self.run, get(prototype_versions.CATALOG),
                                     get("prototype/pending"), _replans(db, self.run)) is not None
        return owned and (not self.review_sources
                          or _review_sources(store, db, self.run, get) == self.review_sources)

    def require(self, router, stage, context, schema, workspace, run, operation, fresh, access):
        if issue(router, stage, context, schema, workspace, run, operation, fresh, access) != self:
            raise PolicyViolation("Ordinary provider request or its controller owner changed")


@dataclass(frozen=True)
class _ProtectionSource:
    state: Path
    run: str
    operation: str
    candidate: str
    seal_hash: str
    raw_request: str
    prepared_request: str | None = None


_PROTECTION = ContextVar("aa2_ordinary_protection_source", default=None)


@contextmanager
def protection_source(store, ref, operation, request):
    """Entered by the existing protection producer, not by a caller's purpose label."""
    token = _PROTECTION.set(_ProtectionSource(store.root, ref.run, operation, ref.id, digest(ref.seal), digest(request)))
    try:
        yield
    finally:
        _PROTECTION.reset(token)


def bind_protection_wire(store, stage, run, operation, access, raw, context, schema):
    """Bind the result of the engine's exact raw-request preparation to that producer."""
    source = _PROTECTION.get()
    if (source is None or access is None or access.purpose != "protection_review"
            or (stage, store.root, run, operation) != ("review", source.state, source.run, source.operation)):
        return
    ref = access.candidate
    if (ref is None or (ref.id, digest(ref.seal)) != (source.candidate, source.seal_hash)
            or digest(raw) != source.raw_request):
        raise PolicyViolation("Protection producer lost its original candidate or request")
    prepared = digest([context, strict_schema(schema)])
    if source.prepared_request not in (None, prepared):
        raise PolicyViolation("Protection producer's prepared request changed")
    _PROTECTION.set(replace(source, prepared_request=prepared))


_PROTOTYPE_REVIEW_OPERATION = "prototype-review"


def prototype_review_operation(ref, pending):
    if pending.get("research_reassessment"):
        return _PROTOTYPE_REVIEW_OPERATION + "/reassess/" + digest([ref.seal, pending["research_reassessment"]])
    if pending.get("version_reassessment"):
        return _PROTOTYPE_REVIEW_OPERATION + "/candidate/" + digest([ref.seal, pending["version_reassessment"]])
    if pending.get("scope_reassessment"):
        return _PROTOTYPE_REVIEW_OPERATION + "/reassess/" + digest([ref.seal, pending["scope_reassessment"]])
    if pending.get("parent") or pending.get("variant"):
        return _PROTOTYPE_REVIEW_OPERATION + "/candidate/" + ref.seal["hash"]
    return _PROTOTYPE_REVIEW_OPERATION
_PROTOTYPE_REVIEW_INPUTS = (
    "prototype_browser_report", "provider_research", "ui_design/brief",
    "ui_design/sources", "ui_design/inheritance", "ui_design/source-inheritance",
)


@dataclass(frozen=True)
class _PrototypeReviewSource:
    state: Path
    ref: str
    pending: str
    raw_request: str
    inputs: tuple[tuple[str, str], ...]
    operation: str
    prepared_request: str | None = None


_PROTOTYPE_REVIEW = ContextVar("aa2_ordinary_prototype_review_source", default=None)


@contextmanager
def prototype_review_source(store, ref, pending, request, *, operation=_PROTOTYPE_REVIEW_OPERATION):
    """Only the fresh candidate producer enters after checking the browser report."""
    source = _PrototypeReviewSource(store.root, digest(ref.model_dump()), digest(pending), digest(request),
        tuple((key, digest(store.get(ref.run, key))) for key in _PROTOTYPE_REVIEW_INPUTS), operation)
    token = _PROTOTYPE_REVIEW.set(source)
    try:
        yield
    finally:
        _PROTOTYPE_REVIEW.reset(token)


def bind_prototype_review_wire(store, stage, run, operation, access, raw, context, schema):
    source = _PROTOTYPE_REVIEW.get()
    if source is None or access is None or access.purpose != "prototype_review":
        return
    ref = access.candidate
    if (ref is None or (stage, operation, ref.run) != ("review", source.operation, run)
            or store.root != source.state or digest(ref.model_dump()) != source.ref
            or digest(raw) != source.raw_request or schema is not PrototypeReview):
        raise PolicyViolation("Prototype review producer lost its original candidate or request")
    prepared = digest([context, strict_schema(schema)])
    if source.prepared_request not in (None, prepared):
        raise PolicyViolation("Prototype review producer's prepared request changed")
    _PROTOTYPE_REVIEW.set(replace(source, prepared_request=prepared))



@dataclass(frozen=True)
class _FinalReviewSource:
    state: Path
    run: str
    ref: str
    raw_request: str
    inputs: tuple
    prepared_request: str | None = None


_FINAL_REVIEW = ContextVar("aa2_ordinary_final_review_source", default=None)


@contextmanager
def final_review_source(store, ref, operation, request):
    """Bind the existing checked-source final review, not a recovery route."""
    if ref is None or operation != "final-review":
        yield
        return
    keys = ("candidate/readme", "verify/identity", "verify/checks", "verify/visuals",
            "prototype_approval", "candidate-environment/" + ref.id)
    source = _FinalReviewSource(store.root, ref.run, digest(ref.model_dump()), digest(request),
        tuple((key, digest(store.get(ref.run, key))) for key in keys))
    token = _FINAL_REVIEW.set(source)
    try:
        yield
    finally:
        _FINAL_REVIEW.reset(token)


def bind_final_review_wire(store, stage, run, operation, access, raw, context, schema):
    source = _FINAL_REVIEW.get()
    if source is None:
        return
    ref = access.candidate
    if (ref is None or (stage, operation, ref.run) != ("verify", "final-review", run)
            or (source.state, source.run, source.ref) != (store.root, run, digest(ref.model_dump()))
            or digest(raw) != source.raw_request):
        raise PolicyViolation("Ordinary final review lost its original checked request")
    prepared = digest([context, strict_schema(schema)])
    if source.prepared_request not in (None, prepared):
        raise PolicyViolation("Ordinary final review's prepared request changed")
    _FINAL_REVIEW.set(replace(source, prepared_request=prepared))


def _final_review_owner(router, get, rows, stage, context, schema, workspace, run, operation, access, data, request_hash):
    source = _FINAL_REVIEW.get()
    ref, spec = access.candidate, data["spec"]
    key = "candidate/readme"
    pending = get(key) or {}
    checks, identity = get("verify/checks"), get("verify/identity")
    environment = get("candidate-environment/" + ref.id) or {}
    observation = context.get("verification_observation") or {}
    basis = context.get("controller_review_basis") or {}
    if (source is None or (source.state, source.run, source.ref, source.prepared_request)
            != (router.store.root, run, digest(ref.model_dump()), request_hash)
            or (stage, access.mode, operation) != ("verify", "read_only", "final-review")
            or data["status"] != "EXECUTION_AUTHORIZED"
            or (spec["stage"], spec["purpose"], spec["operation"]) != ("readme", "documentation", "readme")
            or pending.get("phase") != "sealed" or pending.get("output_protocol") != "workspace-files-v1"
            or pending.get("spec") != spec or pending.get("candidate") != ref.model_dump() or not pending.get("metadata")
            or environment.get("status") != "completed" or pending.get("environment_completion") != environment
            or not identity or not checks or context.get("evidence") != checks
            or observation.get("status") != "valid_at_gate_entry" or observation.get("checks_hash") != digest(checks)
            or not basis.get("source_hash") or observation.get("source_hash") != basis["source_hash"]
            or observation.get("environment_hash") != (environment.get("environment") or {}).get("fingerprint")):
        raise PolicyViolation("Ordinary final review requires the exact checked final candidate")
    for input_key, expected in source.inputs:
        value = get(input_key)
        if digest(value) != expected:
            raise PolicyViolation("Ordinary final review input changed after preparation")
        rows[input_key] = value
    _review_basis(router, stage, run, operation, workspace, context, schema, ReviewResult, "verify")
    return key, digest([operation, ref.seal, identity, request_hash])

_COVERAGE = ContextVar("aa2_ordinary_coverage_source", default=None)


@contextmanager
def coverage_source(store, ref, operation):
    """The clarification loop owns the current review turn, not a numeric label."""
    token = _COVERAGE.set((store.root, ref.run, ref.id, digest(ref.seal), operation))
    try:
        yield
    finally:
        _COVERAGE.reset(token)


def _review_sources(store, db, run, get):
    return tuple(sorted(source_identity(
        lambda key: store._submitted_answers(db, run) if key == "authority/submitted-answers" else get(key)
    ).items()))


def legacy_design_owner(store, db, get, run, operation, context, schema, work, access, selected, *,
                        cached_owner_rows=None):
    """Reconstruct the pre-issuance design ticket owner from the recovery snapshot."""
    ref = access.candidate
    provider = selected["provider"]
    producer = "candidate/design"
    candidate_key = CandidateWorkspace(store, None)._key(ref.id)
    guards = {key: get(key) for key in (candidate_key, "skills/policy", "control/cancel", producer)}
    if cached_owner_rows is not None:
        guards[candidate_key], guards[producer] = cached_owner_rows
    # Only these slots were vacant at capture. The caller checks their actual
    # contents against the failed claim and any committed correction.
    guards.update({"infra/" + operation + "/" + provider: None, "invocation/" + operation: None,
                   "provider-result/" + operation: None})
    wire = strict_schema(schema)
    ticket = OrdinaryTicket(1, store.root, run, "review", operation, "read_only", access.purpose, work,
                            provider, selected["kind"], selected["fingerprint"], digest([operation, ref.seal]),
                            digest(access.model_dump()), digest(access.input_seal), digest(wire),
                            digest([context, wire]), producer,
                            tuple((key, digest(value)) for key, value in sorted(guards.items())),
                            _review_sources(store, db, run, get))
    value = asdict(ticket)
    del value["issuance"]
    value.update(state=str(ticket.state), workspace=str(ticket.workspace))
    return digest(value)


def _review_basis(router, stage, run, operation, workspace, context, schema, wire, scope):
    authority = WorkflowAuthority(SimpleNamespace(store=router.store, config=router.config,
                                                  artifacts=ArtifactStore(router.store.root, store=router.store)))
    expected, exact = authority.prepare(run, stage, context, wire, workspace, operation)
    basis = expected.get("controller_review_basis") or {}
    if (schema is not exact or basis.get("scope") != scope
            or any(context.get(key) != expected.get(key)
                   for key in ("controller_review_basis", "controller_review_reading"))):
        raise PolicyViolation("Ordinary review requires its exact controller-generated schema and review basis")


def _prototype_review_owner(router, get, rows, context, schema, operation, access, data, request_hash):
    from .prototype_research import require_binding

    require_binding(get, context.get("prototype_requirement_source", {}), rows)
    source = _PROTOTYPE_REVIEW.get()
    ref = access.candidate
    if data["spec"]["purpose"] == "prototype_admission_review":
        return _admitted_prototype_review_owner(router, get, rows, context, schema, operation, access, data,
                                               request_hash, source)
    phase_key = "prototype/pending"
    pending = get(phase_key) or {}
    spec = data["spec"]
    if (source is None or source.state != router.store.root or source.ref != digest(ref.model_dump())
            or source.pending != digest(pending) or source.prepared_request != request_hash
            or source.operation != operation or schema is not PrototypeReview
            or access.mode != "read_only" or data["status"] != "EXECUTION_AUTHORIZED"
            or (spec["stage"], spec["purpose"], spec["operation"]) != ("prototype", "prototype", "prototype")
            or pending.get("output_protocol") != "workspace-files-v1" or pending.get("phase") != "sealed"
            or pending.get("spec") != spec or pending.get("candidate") != ref.model_dump()
            or pending.get("refreshed_question_hash")
            or pending.get("integrated") or "review" in pending
            or context.get("review_kind") != "prototype"
            or "controller_review_basis" in context or "controller_review_reading" in context):
        raise PolicyViolation("Ordinary prototype review requires its exact current candidate producer")
    if operation != prototype_review_operation(ref, pending):
        from .prototype_rereview import bind
        bind(router, get, rows, ref, operation, request_hash)

    document = pending.get("document") or {}
    actions_hash = digest(document.get("browser_actions", []))
    visuals = pending.get("visuals")
    report_ref = pending.get("report")
    binding = pending.get("browser_started") or {}
    report = context.get("controller_browser_report") or {}
    # The producer checked the live browser inputs. Invocation role verifies the
    # same sealed workspace; do not re-scan prototype files for every ticket check.
    fingerprint = pending.get("fingerprint")
    if (not document or not visuals or not report_ref or not fingerprint
            or report_ref != get("prototype_browser_report")
            or report != ArtifactStore(router.store.root).json(report_ref)
            or binding.get("candidate") != ref.model_dump() or binding.get("seal") != ref.seal
            or binding.get("gate") != data.get("execution_gate")
            or report.get("candidate") != ref.model_dump() or report.get("execution_binding") != digest(binding)
            or report.get("version") != pending.get("browser_version") or report.get("error") != ""
            or report.get("source_hash") != fingerprint or report.get("actions_hash") != actions_hash
            or report.get("results") != visuals
            or context.get("prototype") != document or context.get("design_evidence") != pending.get("retrieved")
            or context.get("browser_evidence") != visuals):
        raise PolicyViolation("Ordinary prototype review lost its exact browser observation and candidate seal")

    basis = context.get("prototype_review_basis")
    if not context_basis_current(basis, context) or basis["candidate_hash"] != digest([fingerprint, actions_hash]):
        raise PolicyViolation("Ordinary prototype review lost its exact prototype review basis")
    if marker := pending.get("research_reassessment"):
        prior_key = "authority/prototype-reviews/" + marker["review"]
        prior = rows[prior_key] = get(prior_key) or {}
        if (marker["basis"] != basis["hash"] or digest(prior.get("review")) != marker["review"]
                or prior["review"] != context.get("feedback", {}).get("previous_rejection")):
            raise PolicyViolation("Prototype reassessment lost its previous rejection or research binding")
    from .clause_migration import schedule, slot
    specification = get("clarify") or {}
    expected_schedule = schedule(router.store, ref.run, specification, "prototype")
    if context.get("controller_acceptance_schedule") != expected_schedule:
        raise PolicyViolation("Prototype review lost the accepted clause schedule")
    if expected_schedule and specification.get("acceptance_schedule") is None:
        catalog_key = slot(specification)
        rows.update({k: get(k) for k in (catalog_key, catalog_key + "/owner")})
    if pending.get("scope_reassessment"):
        from .prototype_scope_reassessment import bind
        bind(get, rows, pending, ref, router.store.run(ref.run)["data"].get("replans", 0))
        if expected_schedule is None:
            raise PolicyViolation("Prototype re-review requires an independently accepted allocation")
    rows[phase_key] = pending
    for key, fingerprint in source.inputs:
        value = get(key)
        if (digest(value) != fingerprint or
                (key == "provider_research" and digest(value) != pending.get("research")) or
                (key == "ui_design/brief" and digest(value) != pending.get("brief"))):
            raise PolicyViolation("Ordinary prototype review source inputs changed after preparation")
        rows[key] = value
    return phase_key, digest([operation, ref.seal])


def _admitted_prototype_review_owner(router, get, rows, context, schema, operation, access, data,
                                     request_hash, source):
    from . import prototype_admission as admission

    ref = access.candidate
    inputs = {key: get(key) for key in (admission.SELECTION, admission.RECEIPT, admission.CANDIDATE,
                                        admission.REVIEW_SOURCE, admission.OBSERVATION)}
    selection = inputs[admission.SELECTION] or {}
    receipt = inputs[admission.RECEIPT] or {}
    producer = inputs[admission.REVIEW_SOURCE] or {}
    observation = inputs[admission.OBSERVATION] or {}
    report = context.get("controller_browser_report") or {}
    spec = data["spec"]
    if (source is None or source.state != router.store.root or source.ref != digest(ref.model_dump())
            or source.pending != digest(producer) or source.prepared_request != request_hash
            or selection.get("phase") != "admitted" or selection.get("destination_run") != ref.run
            or operation != source.operation or operation != admission.review_operation(selection)
            or (schema, access.mode, data["status"]) != (PrototypeReview, "read_only", "PREPARED")
            or spec != producer.get("spec") or producer.get("candidate") != ref.model_dump() or data.get("writer")
            or spec["stage"] != "prototype" or spec["operation"] != operation or spec["allowed_paths"]
            or spec["contracts"].get("prototype_admission") != producer.get("receipt")
            or producer.get("receipt") != selection.get("receipt") or digest(receipt) != selection.get("receipt")
            or data["baseline"]["commit"] != receipt["destination_git"]["head"]
            or digest(inputs[admission.CANDIDATE]) != receipt["candidate"]
            or observation.get("source") != digest(producer) or not observation.get("report")
            or observation["report"] != get("prototype_browser_report")
            or report != ArtifactStore(router.store.root).json(observation["report"])
            or report.get("error") != "" or report.get("source_hash") != receipt["binding"]["hash"]
            or report.get("actions_hash") != receipt["binding"]["actions_hash"]
            or context.get("browser_evidence") != report.get("results") or context.get("review_kind") != "prototype"
            or context.get("prototype") != inputs[admission.CANDIDATE]
            or "controller_review_basis" in context or "controller_review_reading" in context
            or not context_basis_current(context.get("prototype_review_basis"), context)
            or context["prototype_review_basis"]["candidate_hash"] != receipt["identity"]):
        raise PolicyViolation("Admitted prototype review requires its exact receipt, source seal and browser observation")
    rows.update(inputs)
    for key, fingerprint in source.inputs:
        value = get(key)
        if digest(value) != fingerprint:
            raise PolicyViolation("Admitted prototype review inputs changed before dispatch")
        rows[key] = value
    return admission.REVIEW_SOURCE, digest([operation, ref.seal])


def _phase_owner(router, get, rows, stage, context, schema, workspace, run, operation, access, data, *,
                 cached_design=None, research_answers=None):
    spec, ref = data["spec"], access.candidate
    author = access.mode == "candidate_write"
    if author and stage == "prototype" and access.purpose in {
            "visual_nomination", "visual_compositions", "visual_direction", "visual_alternatives"}:
        from .authoring import author_context
        from .visual_study import owner_slot
        owner = owner_slot(spec)
        pending = get(owner) or {}
        slot = "authoring/" + digest([spec["operation"], spec["generation"]])
        writer = get(slot) or {}
        if (pending.get("spec") != spec or spec["purpose"] != access.purpose
                or spec["contracts"].get("visual_study") != digest(pending.get("request"))
                or schema is not registered_author_schema(stage, access.purpose, spec)
                or context != author_context(SimpleNamespace(**spec), pending["request"])
                or writer.get("context") != context or writer.get("candidate") != ref.model_dump()
                or writer.get("access") != access.model_dump() or writer.get("status") != "dispatched"):
            raise PolicyViolation("Visual study lost its registered author input")
        if "reference_screens" in spec["contracts"] and spec["generation"] > 1:
            from .screen_interruption import require_successor
            require_successor(router, get, pending, data["baseline_commit"])
        rows.update({owner: pending, slot: writer})
        return slot, writer["attempt"]
    if author:
        source_stage = stage
        if registered := _STAGE_WRITERS.get(source_stage):
            action = stage, access.purpose
            if ((access.purpose != registered[0] and action != _RESEARCH_RECOVERY)
                    or registered_author_schema(*action, spec) is not schema):
                raise PolicyViolation("Ordinary phase writer lost its exact stage or schema")
        else:
            raise ControllerContractError("writer_registration")
    else:
        review = _STAGE_REVIEWS.get((stage, access.purpose))
        if review is None:
            if stage != "decision":
                raise ControllerContractError("review_registration")
            failure = context.get("decision_request", {}).get("evidence", {}).get("failure", {})
            response = failure.get("evidence", {}).get("response_contract", {})
            if ((spec["stage"], spec["purpose"]) != ("design", "architecture")
                    or response.get("operation") != "design/review/" + ref.seal["hash"]):
                raise ControllerContractError("decision_registration")
            # The original architecture format correction requires human consent.
            raise PolicyViolation("No ordinary phase review producer is registered")
        source_stage, field, metadata_key, wire = review
    purpose, phase_key = _STAGE_WRITERS[source_stage]
    if (spec["stage"], spec["purpose"]) == _RESEARCH_RECOVERY and source_stage == "provider_research":
        purpose = "research_recovery"
    pending = get(phase_key)
    if (not pending or pending.get("spec") != spec or pending.get("integrated")
            or (spec["stage"], spec["purpose"], spec["operation"]) != (source_stage, purpose, source_stage)):
        raise PolicyViolation("Ordinary phase action lost its exact stage owner")
    rows[phase_key] = pending
    if source_stage == "provider_research" and pending["request"].get("research_revision"):
        from . import research_report
        history_context = research_report.context_for_repair(get,
            router.store.run(run)["data"].get("replans", 0), pending["upstream_sources"], guard=rows)
        if not history_context or any(pending["request"].get(k) != v for k, v in history_context.items()
                                     if k != "retrieved_sources" or not pending.get("citation_predecessor")):
            raise StateConflict("研究返修丢失了上一稿或已核实的资料。")
    if source_stage == "provider_research" and pending.get("citation_predecessor"):
        from . import research_dates
        def prior_citation(key):
            value = get(key)
            rows[key] = value
            return value
        research_dates.predecessor(prior_citation, pending)
    if author:
        producer = "authoring/" + digest([spec["operation"], spec["generation"]])
        request = get(producer)
        from .authoring import author_context
        if not isinstance(pending.get("request"), dict):
            raise PolicyViolation("Ordinary phase writer lost its staged request")
        expected = author_context(SimpleNamespace(**spec), pending["request"])
        # Research preparation refreshes formal answers for the provider wire.
        # The staged request and the writer lease still bind the original input.
        prepared = {**expected, "submitted_answers": research_answers} if research_answers is not None else expected
        if (not request or request.get("status") != "dispatched" or not request.get("attempt")
                or request.get("candidate") != ref.model_dump() or request.get("access") != access.model_dump()
                or request.get("context") != expected
                or any(context.get(key) != value for key, value in prepared.items())):
            raise PolicyViolation("Ordinary phase writer lost its original dispatched request or lease")
        rows[producer] = request
        return producer, request["attempt"]
    review_kind, expected_operation = {
        "clarify": ("coverage_review", None),
        "provider_research": ("research", None),
        "design": ("design", "design/review/" + ref.seal["hash"]),
        "plan": ("plan", "plan-review"),
    }[source_stage]
    if source_stage == "provider_research":
        def lineage(key):
            value = get(key)
            rows[key] = value
            return value

        expected_operation = candidate_operation(lineage, ref, router.store.run(run)["data"].get("replans", 0))
    if pending.get("scope_reassessment"):
        from .document_reassessment import bind, operation as scope_operation
        bind(get, rows, pending, ref, router.store.run(ref.run)["data"].get("replans", 0))
        expected_operation = scope_operation(expected_operation, pending)
    if cached_design is None:
        review_matches = not pending.get("review")
    else:
        approved = (pending.get("review") or {}).get("approved")
        corrected_rejection = (approved is False
                               and pending.get("review_correction") == operation + "/response-retry/1")
        review_matches = ((stage, access.purpose) == ("review", "design_review") and pending == cached_design
                          and (approved is True or corrected_rejection) and not data.get("acceptance"))
    if (data["status"] != "EXECUTION_AUTHORIZED" or pending.get("candidate") != ref.model_dump()
            or not review_matches or not pending.get(metadata_key)
            or context.get(field) != pending.get(metadata_key)
            or (context.get("retrieved_sources") != pending.get("retrieved") if source_stage == "provider_research"
                else context.get("candidate_seal") != ref.seal)
            or (_COVERAGE.get() != (router.store.root, run, ref.id, digest(ref.seal), operation)
                if source_stage == "clarify"
                else operation != expected_operation or context.get("review_kind") != review_kind)):
        raise PolicyViolation("Ordinary phase review lost its current candidate and independent review inputs")
    _review_basis(router, stage, run, operation, workspace, context, schema, wire, review_kind)
    if source_stage == "clarify" and context["controller_review_basis"].get("intake_contract"):
        from .intake_evidence import previous_receipt
        authority = WorkflowAuthority(SimpleNamespace(store=router.store, config=router.config,
                                      artifacts=ArtifactStore(router.store.root, store=router.store)))
        previous_receipt(authority, run, pending, rows)
        if operation.endswith("/product"):
            from .intake_transition import current
            current(router.store, run, pending, operation, get=get, rows=rows)
    if source_stage == "provider_research":
        from . import research_gate

        if context["controller_review_basis"].get(research_gate.KEY):
            key = research_gate.review_key(operation)
            marker = get(key)
            if marker is None:
                raise StateConflict("研究审查失去了已登记的验收范围。")
            rows[key] = marker
    return phase_key, digest([operation, ref.seal])


def _protection_owner(router, stage, context, schema, workspace, run, operation, access, data, request_hash):
    source = _PROTECTION.get()
    ref = access.candidate
    expected_operation = "candidate-protection/" + ref.id + "/" + ref.seal["hash"]
    source_action = data["spec"]["stage"], data["spec"]["purpose"]
    if (source_action not in {(name, producer[0]) for name, producer in _STAGE_WRITERS.items()}
            and source_action not in {("implement", "implementation"), ("implement", "task_repair"),
                                      ("implement", "task_plan_recheck"), _RESEARCH_RECOVERY}):
        raise PolicyViolation("Ordinary protection review cannot borrow an unsupported source action")
    if (source is None or access.mode != "read_only" or stage != "review"
            or (source.state, source.run, source.operation, source.candidate, source.seal_hash)
            != (router.store.root, run, operation, ref.id, digest(ref.seal))
            or source.prepared_request != request_hash or operation != expected_operation
            or data["status"] != "PRECHECKED" or not data.get("precheck")
            or data.get("protection_request") != source.raw_request
            or data.get("protection_observation") or context.get("review_kind") != "test_changes"
            or context.get("precheck") != data["precheck"] or context.get("candidate_seal") != ref.seal):
        raise PolicyViolation("Ordinary protection review requires its exact prechecked protection producer")
    _review_basis(router, stage, run, operation, workspace, context, schema, ReviewResult, "test_changes")
    return "workspace-candidate/" + ref.id, digest([operation, source.raw_request])


def _bind_research_recovery(get, rows, context):
    pointer = get(research_acquisition.CURRENT) or {}
    episode_id = pointer.get("id")
    key = pointer.get("key")
    episode = get(key) if episode_id and key == research_acquisition.PREFIX + episode_id else None
    binding = {name: digest(get(name)) for name in ("capture", "clarify")}
    if (not episode or episode.get("id") != episode_id or episode.get("completed") or episode.get("collecting")
            or episode.get("binding") != binding):
        raise PolicyViolation("Ordinary research recovery lost its active acquisition episode")
    if context is not None:
        wire = context.get(research_acquisition.CONTEXT) or {}
        fields = ("binding", "claims", "original_candidate", "attempts")
        if episode.get("document_ledger_version") == 1:
            fields += ("documents",)
        if wire.get("episode_id") != episode_id or any(wire.get(name) != episode[name] for name in fields):
            raise PolicyViolation("Ordinary research recovery lost its prepared acquisition evidence")
    rows.update({research_acquisition.CURRENT: pointer, key: episode})


def _bind_clarification_parent(store, db, get, rows, ref, data, candidates):
    """Admit only the ordinary clarification loop's archived predecessor."""
    spec, parent = data["spec"], data["parent"]
    owner_key = "candidate/clarify"
    owner = get(owner_key) or {}
    if ((spec["stage"], spec["purpose"], spec["operation"]) != ("clarify", "specification", "clarify")
            or owner.get("spec") != spec or owner.get("parent") != parent
            or owner.get("base") != data["baseline_commit"] or parent.get("run") != ref.run):
        raise PolicyViolation("Ordinary provider request cannot borrow a specialized candidate")

    parent_key = candidates._key(parent["id"])
    previous = get(parent_key) or {}
    previous_spec = previous.get("spec") or {}
    initial_seal = candidates.artifacts.json(data["input_seal"])
    generation = previous_spec.get("generation")
    if (parent["id"] == ref.id or previous.get("ref") != parent
            or previous.get("skill_policy_ref") != data["skill_policy_ref"]
            or previous_spec.get("stage") != "clarify"
            or type(generation) is not int or generation >= spec["generation"]
            or initial_seal.get("origin") != "baseline"
            or initial_seal.get("candidate") != ref.id
            or initial_seal.get("predecessor") != parent.get("seal")):
        raise PolicyViolation("Ordinary provider request lost its exact clarification parent")

    prefix = owner_key + "-history/"
    for key in store.checkpoint_keys_db(db, ref.run, prefix=prefix):
        archived = get(key)
        if (isinstance(archived, dict) and archived.get("candidate") == parent
                and archived.get("spec") == previous_spec and archived.get("base") == owner["base"]
                and archived.get("phase") in {"answered", "review_rejected", "sealed", "accepted"}
                and key == prefix + digest(archived)):
            rows.update({owner_key: owner, parent_key: previous, key: archived})
            return
    raise PolicyViolation("Ordinary provider request lost its archived clarification parent")


def _replans(db, run):
    run_data, = db.execute("SELECT data FROM runs WHERE id=?", (run,)).fetchone()
    return json.loads(run_data).get("replans", 0)


def _revision_parent(store, db, run, catalog, pending, replans):
    try:
        return prototype_versions.revision_parent(store, db, run, catalog or {}, pending, replans)
    except (AttributeError, KeyError, TypeError, ValueError, OSError, StateConflict):
        return None


def _rollback_parent(get, rows, pending, generation):
    """Resolve an automatic repair only through its completed gate reset."""
    history_key = f"recovery/gate-history/{generation}"
    history = get(history_key) or {}
    reset = history.get("pending") or {}
    archived = history.get("checkpoints", {}).get("prototype/pending") or {}
    feedback = get("replan_feedback") or {}
    permit_key = reset.get("permit") or ""
    permit = get(permit_key) or {}
    source = reset.get("correction_source") or {}
    outcome = {"status": "gate_reset", "stage": "prototype"}
    if (history.get("version") != 1 or generation < 0 or reset.get("generation") != generation
            or reset.get("stage") != "prototype" or reset.get("granted") is not True
            or feedback.get("stage") != "prototype" or feedback.get("reason") != reset.get("reason")
            or not reset.get("correction_request") or feedback.get("correction_request") != reset["correction_request"]
            or reset["correction_request"].get("permit") != permit_key
            or permit.get("phase") != "completed" or permit.get("outcome") != outcome
            or permit.get("outcome_hash") != digest(outcome)
            or permit.get("action", {}).get("action") != "prototype"
            or source != {"workspace": pending.get("integration"), "hash": pending.get("baseline_hash")}
            or permit.get("source_hash") != source["hash"]):
        raise PolicyViolation("Ordinary prototype successor lost its authorized rollback and parent")
    rows.update({history_key: history, permit_key: permit, "replan_feedback": feedback})
    return archived


def _bind_prototype_reentry_parent(db, get, rows, ref, data, candidates):
    """Use the same parent selection as CandidatePrototype for author and review."""
    pending = rows["prototype/pending"]
    parent = data["parent"]
    replans = _replans(db, ref.run)
    if (pending.get("variant") or {}).get("replans") == replans:
        catalog = rows[prototype_versions.CATALOG] = get(prototype_versions.CATALOG)
        archived = _revision_parent(candidates.store, db, ref.run, catalog, pending, replans)
        if not archived:
            raise PolicyViolation("Prototype revision lost its selected version or original user answers")
    else:
        archived = _rollback_parent(get, rows, pending, replans - 1)
    if (pending.get("followup") != 0 or pending.get("refreshed_question_hash")
            or pending.get("parent") != parent or parent.get("run") != ref.run
            or archived.get("candidate") != parent or archived.get("phase") != "sealed"
            or archived.get("base") != pending.get("base") or pending["base"] != data["baseline_commit"]
            or archived.get("design_application") != pending.get("parent_design_application")):
        raise PolicyViolation("Ordinary prototype successor lost its authorized rollback and parent")

    parent_key = candidates._key(parent["id"])
    previous = get(parent_key) or {}
    initial = candidates.artifacts.json(data["input_seal"])
    if (parent["id"] == ref.id or previous.get("ref") != parent
            or previous.get("spec") != archived.get("spec") or previous.get("spec", {}).get("stage") != "prototype"
            or previous.get("skill_policy_ref") != data["skill_policy_ref"]
            or previous.get("baseline_commit") != data["baseline_commit"]
            or initial.get("origin") != "baseline" or initial.get("candidate") != ref.id
            or initial.get("predecessor") != parent.get("seal")):
        raise PolicyViolation("Ordinary prototype successor lost its exact inherited seal")
    rows[parent_key] = previous


def issue(router, stage, context, schema, workspace, run, operation, fresh, access):
    """Issue an exact ticket or refuse; never replace a missing or retained owner."""
    if stage == "recovery_diagnosis" and access is None:
        raise ControllerContractError("diagnosis_access_registration")
    if stage == "decision" and access is None:
        from .task_recovery_decision import dispatching_task
        if dispatching_task():
            raise ControllerContractError("task_decision_registration")
    if not fresh or access is None or access.candidate is None or access.input_seal is None:
        raise PolicyViolation("Ordinary provider requires an exact fresh candidate action")
    ref, store = access.candidate, router.store
    if ref.run != run or workspace != Path(ref.source):
        raise PolicyViolation("Ordinary provider request does not own that source")
    cfg = router.config.load()
    cfg.require_current_provider_settings()
    selected = router.config.resolve_ordinary(stage, config=cfg)
    policy_ref = store.get(run, "skills/policy")
    if policy_ref is None:
        raise PolicyViolation("Ordinary provider request lost its frozen skill policy")
    frozen = SkillPolicyService(store).require_policy(run, policy_ref)
    if frozen.provider_bindings.get(selected["provider"], {}).get("kind") != selected["kind"]:
        raise PolicyViolation("Ordinary provider is outside the frozen controller selection")
    candidates = CandidateWorkspace(store, None)
    data = candidates.record(ref)
    generator_recheck = (data["spec"]["stage"], data["spec"]["purpose"]) == ("implement", "task_plan_recheck")
    if (data.get("skill_policy_ref") != policy_ref or any(data.get(name) for name in
            ("inspection_owner", "pending_derivation")) or data.get("initialization") and not generator_recheck
            or any(data["spec"]["contracts"].get(name) for name in
                   ("delivery_scope_successor", "delivery_plan_reentry", "delivery_final_reentry"))):
        raise PolicyViolation("Ordinary provider request cannot borrow a specialized candidate")
    wire_schema = strict_schema(schema)
    schema_hash = digest(wire_schema)
    request_hash = digest([context, wire_schema])
    candidate_key = candidates._key(ref.id)
    rows = {candidate_key: data, "skills/policy": policy_ref}
    from .completion_dispatch import registered as supplement_registered
    task_action = (stage, access.purpose) in _TASK_ACTIONS and not supplement_registered(router, run, operation)
    task_repair = (data["spec"]["stage"], data["spec"]["purpose"]) == ("implement", "task_repair")
    if task_action:
        owner = ordinary_owner(router, stage, context, schema, workspace, run, operation, fresh, access,
                               policy_ref, rows=rows, task_repair=task_repair, generator_recheck=generator_recheck)
        if (not owner or owner["provider"] != selected["provider"] or owner["kind"] != selected["kind"]
                or owner["level"] != selected["level"]):
            raise PolicyViolation("Ordinary provider request lost its implementation task owner")
        producer, attempt, role = owner["producer"], owner["attempt"], owner["role"]
        if role == "read_only" and (schema is ReviewResult
                or (context.get("controller_review_basis") or {}).get("scope") != "implementation"):
            raise PolicyViolation("Ordinary implementation review requires its bound controller review basis")
    with store.connect() as db:
        db.execute("BEGIN")

        def get(key):
            return store.checkpoint_get_db(db, run, key)

        # Different task branches can update the display stage concurrently.
        # The exact stage here is proven by its own producer, not that UI label.
        run_row = db.execute("SELECT status FROM runs WHERE id = ?", (run,)).fetchone()
        cancel = get("control/cancel")
        if (run_row is None or run_row[0] != "RUNNING"
                or cancel not in (None, False) or any(get(key) != value for key, value in rows.items())):
            raise PolicyViolation("Ordinary provider request no longer owns the running stage")
        rows["control/cancel"] = cancel
        research_author = stage == "provider_research" and access.mode == "candidate_write"
        spec = data["spec"]
        if (spec["stage"], spec["purpose"]) == _RESEARCH_RECOVERY:
            _bind_research_recovery(get, rows, None if access.purpose == "protection_review" else context)
        from .ordinary_coverage_recovery import owner as coverage_recovery_owner
        from .clause_migration import ticket as allocation_ticket
        from .completion_dispatch import owner as contribution_owner
        recovery = contribution_owner(router, db, get, rows, stage, context, schema, workspace, run, operation, access)
        if recovery is None:
            recovery = allocation_ticket(store, db, get, rows, stage, context, schema, run, operation, access, data,
                                         provider=selected["provider"])
        if recovery is None:
            from .repair_history import ticket as repair_ticket
            recovery = repair_ticket(store, db, get, rows, stage, context, schema, run, operation, access, data)
        if recovery is None and (stage, access.purpose) == ("review", "preview_review"):
            from .preview_review_completion import owner as preview_owner
            recovery = preview_owner(router, db, get, rows, stage, context, schema, workspace, run, operation, access, data)
        scoped_read = recovery is not None
        if recovery is None:
            recovery = coverage_recovery_owner(router, db, get, rows, stage, context, schema, workspace, run,
                                           operation, access, data, _phase_owner)
            scoped_read = recovery is not None and spec["stage"] == "prototype"
        if recovery is None:
            from .plan_review_completion import owner as plan_completion_owner

            recovery = plan_completion_owner(router, db, get, rows, stage, context, schema, workspace, run,
                                             operation, access, data, _phase_owner)
        if recovery is None:
            from .research_review_completion import owner as research_completion_owner

            recovery = research_completion_owner(router, db, get, rows, stage, context, schema, workspace, run,
                                                   operation, access, data, _phase_owner)
        task_decision = False
        if recovery is None and (stage, access.purpose) == ("decision", "decision"):
            from .design_rejection import decision_owner

            recovery = decision_owner(router, db, get, rows, context, schema, workspace, run, operation, access)
            if recovery is None:
                from .task_recovery_decision import decision_owner as ordinary_task_decision
                recovery = ordinary_task_decision(candidates, db, get, rows, context, schema, operation, access, data)
                task_decision = recovery is not None
        if recovery is None and spec["purpose"] == "plan_amendment":
            from .environment_plan_repair import amendment_owner
            recovery = amendment_owner(store, get, rows, stage, context, schema, operation, access, data)
            if recovery is not None and stage == "review":
                from .plan_revision import EvidencePatchReview
                _review_basis(router, stage, run, operation, workspace, context, schema, EvidencePatchReview, "plan_patch")
        diagnosis = (stage, access.purpose) == ("recovery_diagnosis", "diagnosis")
        if (recovery is None and diagnosis
                and (spec["stage"], spec["purpose"]) in {("implement", "implementation"), ("implement", "task_repair")}):
            from .task_protection_diagnosis import owner as task_diagnosis_owner

            recovery = task_diagnosis_owner(candidates, get, rows, context, schema, operation, access, data)
        if recovery is not None:
            producer, attempt, recovery_sources = recovery
        elif access.purpose == "visual_comparison":
            from .visual_study import comparison_schema
            producer = operation + "/owner"
            pending = get(producer) or {}
            study_op = data["spec"]["operation"]
            drawn = get(study_op) or {}
            if (stage != "review" or operation != study_op + "/compare" or schema is not comparison_schema(context)
                    or access.mode != "read_only" or data["status"] != "EXECUTION_AUTHORIZED"
                    or data["spec"]["purpose"] not in {"visual_compositions", "visual_alternatives"} or data.get("parent")
                    or pending.get("candidate") != ref.model_dump() or pending.get("request") != context
                    or drawn.get("candidate") != ref.model_dump() or "choice" in drawn
                    or not drawn.get("views") or drawn["views"] != context.get("study_views")):
                raise PolicyViolation("Visual comparison lost its rendered candidate and exact request")
            rows.update({producer: pending, study_op: drawn})
            attempt = digest([operation, ref.seal])
        elif access.purpose == "protection_review":
            producer, attempt = _protection_owner(router, stage, context, schema, workspace, run, operation,
                                                  access, data, request_hash)
        elif (stage, access.purpose) == ("verify", "final_review"):
            producer, attempt = _final_review_owner(router, get, rows, stage, context, schema, workspace, run,
                                                    operation, access, data, request_hash)
        elif (stage, access.purpose) == ("review", "prototype_review"):
            producer, attempt = _prototype_review_owner(router, get, rows, context, schema,
                                                         operation, access, data, request_hash)
        elif not task_action:
            from .research_rereview import ticket_parent

            parent, child_attempt = ticket_parent(router, db, get, rows, run, stage, operation, request_hash, access)
            producer, attempt = _phase_owner(router, get, rows, stage, context, schema, workspace, run, parent,
                access, data, research_answers=store._submitted_answers(db, run) if research_author else None)
            if child_attempt is not None:
                attempt = child_attempt
        repair_sources = None
        if (stage, access.purpose) == ("review", "implementation_review"):
            task = get("develop/task/" + spec["task"]) or {}
            if task.get("unfinished_recheck"):
                from .task_rechecks import unfinished_guards
                rows.update(unfinished_guards(get, ref, task, data))
        if task_repair and (task_action or diagnosis or task_decision or access.purpose == "protection_review"):
            repair_sources = bind_task_repair(candidates, get, rows, ref, data, diagnosing=diagnosis or task_decision)
        elif generator_recheck and stage == "review" and access.purpose in {"implementation_review", "protection_review"}:
            from .environment_plan_repair import task_review_owner
            task_review_owner(get, rows, ref, data)
        elif data.get("parent") and not scoped_read:
            ordinary_clarification = (stage, access.purpose) in {
                ("clarify", "specification"), ("coverage_review", "coverage_review"),
            }
            coverage_decision = ((stage, access.purpose) == ("decision", "decision")
                                 and recovery is not None and "candidate/clarify" in rows)
            if ordinary_clarification or coverage_decision:
                _bind_clarification_parent(store, db, get, rows, ref, data, candidates)
            elif (spec["stage"] == "provider_research" and "research_edits" in spec["contracts"]
                  and (stage, access.purpose) in {("provider_research", spec["purpose"]),
                                                  ("review", "research_review"), ("review", "protection_review")}):
                from .research_edits import bind_parent
                bind_parent(get, rows, ref, data, candidates)
            elif (stage, access.purpose) in {("prototype", "prototype"), ("review", "prototype_review")}:
                if not (access.mode == "read_only" and rows["prototype/pending"].get("scope_reassessment")):
                    _bind_prototype_reentry_parent(db, get, rows, ref, data, candidates)
            else:
                raise PolicyViolation("Ordinary provider request cannot borrow a specialized candidate")
        occupied = ["infra/" + operation + "/" + selected["provider"], "invocation/" + operation,
                    "provider-result/" + operation]
        if access.mode == "candidate_write":
            occupied.append("candidate-dispatch/" + access.lease)
        from .provider_recovery import replacing
        for key in occupied:
            value = get(key)
            if value is not None and not (key == occupied[0] and replacing(store, run, operation, value)):
                raise PolicyViolation("Ordinary provider attempt is occupied; use its existing recovery owner")
            rows[key] = None
        if not task_action:
            role = invocation_role(stage, access, candidates, run=run, operation=operation, attempt=attempt)
        review_sources = ()
        if stage == "plan" and recovery is not None and spec["purpose"] == "plan_amendment":
            review_sources = _review_sources(store, db, run, get)
            if dict(review_sources) != recovery_sources:
                raise StateConflict("Ordinary plan amendment authority sources changed")
        if role == "read_only" or repair_sources is not None:
            review_sources = _review_sources(store, db, run, get)
            if repair_sources is not None and repair_sources != dict(review_sources):
                raise StateConflict("Task repair authority inputs changed before dispatch")
        if role == "read_only":
            source_inputs = (recovery_sources if recovery is not None else
                             rows[producer].get("authority_sources") if access.purpose in {"prototype_review", "visual_comparison"}
                             else context["controller_review_basis"]["source_identity"])
            if source_inputs != dict(review_sources):
                raise PolicyViolation("Ordinary review authority inputs changed during ownership capture")
        elif research_author:
            review_sources = _review_sources(store, db, run, get)
            if rows["candidate/provider_research"].get("authority_sources") != dict(review_sources):
                raise PolicyViolation("Ordinary research writer lost its current requirements or answers")
        from .design_rejection import bind_corrected_ticket

        bind_corrected_ticket(router, get, rows, stage, context, schema, run, operation, access, data)
    issuance = None
    if ((stage, access.purpose) == ("review", "design_review")
            and (producer == "candidate/design" and operation == "design/review/" + ref.seal["hash"]
                 or recovery is not None and operation == "design/review/" + ref.seal["hash"] + "/response-retry/1")
            or (stage, producer) == ("decision", "replanning/pending")):
        from .design_rejection import issue_identities

        issuance = issue_identities(stage, context, schema, workspace, cfg, selected)
    return OrdinaryTicket(1, store.root, run, stage, operation, role, access.purpose, workspace,
                          selected["provider"], selected["kind"], selected["fingerprint"], attempt,
                          digest(access.model_dump()), digest(access.input_seal), schema_hash, request_hash,
                          producer, tuple((key, digest(value)) for key, value in sorted(rows.items())),
                          review_sources, issuance)
