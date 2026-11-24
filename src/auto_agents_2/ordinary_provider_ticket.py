"""Controller-owned, provider-neutral authorization for one prepared request.

A ticket records ownership only. It does not qualify a native runtime, reserve a
physical attempt, publish a result, or authorize a provider process.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

from .artifacts import ArtifactStore
from .authoring import AUTHOR_SCHEMAS
from .candidate_workspace import CandidateWorkspace
from .errors import PolicyViolation
from .models import EvidencePlanReview, ReviewResult, strict_schema
from .native_ordinary_owner import ordinary_owner
from .provider_permissions import invocation_role
from .review_authority import source_identity
from .skill_policy import SkillPolicyService
from .util import digest
from .workflow_authority import WorkflowAuthority


_STAGE_WRITERS = {
    "clarify": ("specification", "candidate/clarify"),
    "provider_research": ("research", "candidate/provider_research"),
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
_TASK_ACTIONS = {("implement", "implementation"), ("review", "implementation_review")}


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


def _review_basis(router, stage, run, operation, workspace, context, schema, wire, scope):
    authority = WorkflowAuthority(SimpleNamespace(store=router.store, config=router.config,
                                                  artifacts=ArtifactStore(router.store.root)))
    expected, exact = authority.prepare(run, stage, context, wire, workspace, operation)
    basis = expected.get("controller_review_basis") or {}
    if (schema is not exact or basis.get("scope") != scope
            or any(context.get(key) != expected.get(key)
                   for key in ("controller_review_basis", "controller_review_reading"))):
        raise PolicyViolation("Ordinary review requires its exact controller-generated schema and review basis")


def _phase_owner(router, get, rows, stage, context, schema, workspace, run, operation, access, data):
    spec, ref = data["spec"], access.candidate
    author = access.mode == "candidate_write"
    if author:
        source_stage = stage
        if registered := _STAGE_WRITERS.get(source_stage):
            if access.purpose != registered[0] or AUTHOR_SCHEMAS.get((stage, access.purpose)) is not schema:
                raise PolicyViolation("Ordinary phase writer lost its exact stage or schema")
        else:
            raise PolicyViolation("No ordinary phase writer producer is registered")
    else:
        review = _STAGE_REVIEWS.get((stage, access.purpose))
        if review is None:
            raise PolicyViolation("No ordinary phase review producer is registered")
        source_stage, field, metadata_key, wire = review
    purpose, phase_key = _STAGE_WRITERS[source_stage]
    pending = get(phase_key)
    if (not pending or pending.get("spec") != spec or pending.get("integrated")
            or (spec["stage"], spec["purpose"], spec["operation"]) != (source_stage, purpose, source_stage)):
        raise PolicyViolation("Ordinary phase action lost its exact stage owner")
    rows[phase_key] = pending
    if author:
        producer = "authoring/" + digest([spec["operation"], spec["generation"]])
        request = get(producer)
        from .authoring import author_context
        if not isinstance(pending.get("request"), dict):
            raise PolicyViolation("Ordinary phase writer lost its staged request")
        expected = author_context(SimpleNamespace(**spec), pending["request"])
        if (not request or request.get("status") != "dispatched" or not request.get("attempt")
                or request.get("candidate") != ref.model_dump() or request.get("access") != access.model_dump()
                or request.get("context") != expected
                or any(context.get(key) != value for key, value in expected.items())):
            raise PolicyViolation("Ordinary phase writer lost its original dispatched request or lease")
        rows[producer] = request
        return producer, request["attempt"]
    review_kind, expected_operation = {
        "clarify": ("coverage_review", None),
        "provider_research": ("research", "research-review"),
        "design": ("design", "design/review/" + ref.seal["hash"]),
        "plan": ("plan", "plan-review"),
    }[source_stage]
    if (data["status"] != "EXECUTION_AUTHORIZED" or pending.get("candidate") != ref.model_dump()
            or pending.get("review") or not pending.get(metadata_key)
            or context.get(field) != pending.get(metadata_key)
            or (context.get("retrieved_sources") != pending.get("retrieved") if source_stage == "provider_research"
                else context.get("candidate_seal") != ref.seal)
            or (_COVERAGE.get() != (router.store.root, run, ref.id, digest(ref.seal), operation)
                if source_stage == "clarify"
                else operation != expected_operation or context.get("review_kind") != review_kind)):
        raise PolicyViolation("Ordinary phase review lost its current candidate and independent review inputs")
    _review_basis(router, stage, run, operation, workspace, context, schema, wire, review_kind)
    return phase_key, digest([operation, ref.seal])


def _protection_owner(router, stage, context, schema, workspace, run, operation, access, data, request_hash):
    source = _PROTECTION.get()
    ref = access.candidate
    expected_operation = "candidate-protection/" + ref.id + "/" + ref.seal["hash"]
    source_action = data["spec"]["stage"], data["spec"]["purpose"]
    if (source_action not in {(name, producer[0]) for name, producer in _STAGE_WRITERS.items()}
            and source_action != ("implement", "implementation")):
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


def issue(router, stage, context, schema, workspace, run, operation, fresh, access):
    """Issue an exact ticket or refuse; never replace a missing or retained owner."""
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
    if (data.get("skill_policy_ref") != policy_ref or any(data.get(name) for name in
            ("parent", "initialization", "inspection_owner", "pending_derivation"))
            or any(data["spec"]["contracts"].get(name) for name in
                   ("delivery_scope_successor", "delivery_plan_reentry", "delivery_final_reentry"))):
        raise PolicyViolation("Ordinary provider request cannot borrow a specialized candidate")
    wire_schema = strict_schema(schema)
    schema_hash = digest(wire_schema)
    request_hash = digest([context, wire_schema])
    candidate_key = candidates._key(ref.id)
    rows = {candidate_key: data, "skills/policy": policy_ref}
    task_action = (stage, access.purpose) in _TASK_ACTIONS
    if task_action:
        owner = ordinary_owner(router, stage, context, schema, workspace, run, operation, fresh, access,
                               policy_ref, rows=rows)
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
        if access.purpose == "protection_review":
            producer, attempt = _protection_owner(router, stage, context, schema, workspace, run, operation,
                                                  access, data, request_hash)
        elif not task_action:
            producer, attempt = _phase_owner(router, get, rows, stage, context, schema, workspace, run, operation,
                                             access, data)
        occupied = ["infra/" + operation + "/" + selected["provider"], "invocation/" + operation,
                    "provider-result/" + operation]
        if access.mode == "candidate_write":
            occupied.append("candidate-dispatch/" + access.lease)
        for key in occupied:
            if get(key) is not None:
                raise PolicyViolation("Ordinary provider attempt is occupied; use its existing recovery owner")
            rows[key] = None
        if not task_action:
            role = invocation_role(stage, access, candidates, run=run, operation=operation, attempt=attempt)
        review_sources = ()
        if role == "read_only":
            review_sources = _review_sources(store, db, run, get)
            if context["controller_review_basis"]["source_identity"] != dict(review_sources):
                raise PolicyViolation("Ordinary review authority inputs changed during ownership capture")
    return OrdinaryTicket(1, store.root, run, stage, operation, role, access.purpose, workspace,
                          selected["provider"], selected["kind"], selected["fingerprint"], attempt,
                          digest(access.model_dump()), digest(access.input_seal), schema_hash, request_hash,
                          producer, tuple((key, digest(value)) for key, value in sorted(rows.items())),
                          review_sources)
