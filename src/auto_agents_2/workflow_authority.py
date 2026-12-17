"""Controller adapters for the shared finite review-authority contract."""
from __future__ import annotations

import re

from .errors import AA2Error, RecoveryPathExhausted
from .faults import HumanIntervention, HumanRequirement, StateConflict
from .models import ReviewResult, parse_plan
from .review_authority import (
    KINDS,
    InvalidAuthorityReview,
    coverage_schema,
    dispute_targets,
    make_basis,
    review_schema,
    scope,
    source_identity,
    validate_review,
)
from .util import digest

REVIEW_CANDIDATES = {"coverage_review": "assessment", "research": "research", "design": "design",
                     "plan": "plan", "plan_patch": "plan", "test_changes": "candidate_changes"}
CORRECTION_OWNERS = {"clarify", "provider_research", "prototype", "design", "plan"}
MIXED_SOURCE_OWNERS = "Mixed source owners require a single explicit correction mapping"


def review_candidate(kind, context):
    key = REVIEW_CANDIDATES.get(kind)
    if key and not isinstance(context.get(key), dict):
        raise InvalidAuthorityReview("missing_review_candidate", {"scope": kind, "required": key})
    return context[key] if key else None


SOURCE_CORRECTION_EXHAUSTED = (
    "Repeated source correction has no new relevant evidence; preserve the disputed contract for diagnosis."
)


def source_correction_facts(basis):
    return digest([basis["source_identity"]["capture"], basis["source_identity"].get("authority/submitted-answers"),
                   basis.get("correction_facts")])


def _kept_schedule_dispute(basis, finding):
    """A historical method can still be present verbatim in the pending draft."""
    revision = basis["revision"]
    key = finding["method_source"]
    source = basis["sources"][key]
    ident = source.get("revision_item_id")
    if not ident or key != f"revision:old:{ident}" or ident not in revision["kept"]:
        return False
    old = revision["old"][ident]
    current_key = f"revision:new:{ident}"
    current = basis["sources"].get(current_key, {})
    if (old["field"] != "acceptance_clause"
            or source.get("revision_binding") != revision["binding"]
            or source.get("root") != "reentry_previous:" + old["source_document_hash"]
            or current.get("kind") != "proposal" or current.get("revision_item_id") != ident
            or source.get("value") != old["value"] or current.get("value") != old["value"]
            or current.get("text") != source["text"]):
        return False
    if "intake_evidence" in basis:
        targets = basis["intake_evidence"]["targets"]
        return any(targets[link["target"]].get("criterion") == current_key for link in finding["obligations"])
    return True


class WorkflowAuthority:
    def invocation_identities(self, stage, context, schema, workspace, config, source, execution, saved):
        """Current identity plus the one explicitly supported authority-reading encoding."""
        from .evidence import invocation_identity
        from .review_authority import valid_basis
        from .review_reading import reading_contract
        identities = {invocation_identity(stage, context, schema, workspace, config, source, execution)}
        basis = context.get('controller_review_basis')
        if (context.get('controller_review_reading') and self.consumes(schema) and valid_basis(basis)
                and context['controller_review_reading'] == reading_contract(basis)):
            legacy = {name: value for name, value in context.items() if name != 'controller_review_reading'}
            old = invocation_identity(stage, legacy, schema, workspace, config, source, execution)
            if saved.get('identity') == old and saved.get('result'):
                try:
                    validate_review(saved['result'], basis)
                except InvalidAuthorityReview:
                    pass
                else:
                    identities.add(old)
        return identities

    def __init__(self, engine):
        self.engine, self.store = engine, engine.store

    def identity(self, rid):
        return source_identity(lambda name: self.store.authority_get(rid, name))

    def document_text(self, value):
        """Read exact sealed quotation bytes while retaining their original source role."""
        from pathlib import Path

        from .candidate_workspace import DocumentRef, SourceSeal, canonical
        from .readview import sensitive
        try:
            ref = DocumentRef.model_validate(value)
            canonical(ref.path)
            if sensitive(Path(ref.path), self.engine.config.load().sensitive_paths):
                raise ValueError("Document path is not admitted")
            seal = SourceSeal.model_validate(self.engine.artifacts.json(ref.seal))
            source = Path(seal.source)
            run_id = source.parent.parent.name
            owned = self.store.get(run_id, "workspace-candidate/" + seal.candidate, {})
            entry = seal.entries.get(ref.path, {})
            if (source.name != "source" or source.parent.name != seal.candidate
                    or owned.get("protocol") != "workspace-files-v1" or owned.get("version") != 1
                    or owned.get("ref", {}).get("id") != seal.candidate
                    or owned.get("spec", {}).get("run") != run_id or ref.seal not in owned.get("seals", [])
                    or entry.get("kind") != "file" or entry.get("object") != ref.object
                    or entry.get("hash") != ref.object.get("hash")):
                raise ValueError("Document object/seal ownership mismatch")
            raw = self.engine.artifacts.bytes(ref.object)
            if len(raw) != ref.object.get("bytes"):
                raise ValueError("Document byte count changed")
            return raw.decode("utf-8")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict("Review document reference is unavailable, unowned or changed; preserve its original evidence") from exc

    def author_scope(self, rid, stage):
        correction = self.store.get(rid, "authority/correction")
        from .clause_migration import schedule
        from .intake_contract import verification_cases
        cases = verification_cases(lambda key: self.store.get(rid, key), stage)
        clauses = schedule(self.store, rid, self.store.get(rid, "clarify") or {}, stage)
        return {"version": 1, "owner": stage,
            **({"verification_cases": cases} if cases else {}),
            **({"acceptance_schedule": clauses} if clauses is not None else {}),
            "meaning": "Produce only this stage's owned proposal. Usage notes, research, suggested methods and review "
                       "instructions are not user statements, mandatory acceptance or permission. Technical selections "
                       "require independent adoption; do not label a chosen method as an explicit input requirement.",
            "correction": correction if correction and not correction.get("completed") and correction["owner"] == stage else None}

    def correction_evidence(self, rid, pending, correction):
        if not correction or correction.get("completed") or correction.get("reason") != pending["reason"]:
            return {}
        if correction["owner"] != pending["stage"] or correction["source_identity"] != self.identity(rid):
            raise StateConflict("Source correction identity changed before authorization")
        record = self.store.get(rid, correction["review_key"])
        if not record:
            raise StateConflict("Source correction lost its independent review")
        validate_review(record["review"], record["basis"])
        evidence = {"authority_correction": correction, "review": record["review"]}
        key = "authority/correction-diagnosis/" + correction["id"]
        if required := self.store.get(rid, key):
            if required != self._source_diagnosis_basis(rid, correction):
                raise StateConflict("上一轮修订记录或来源审查依据已变化。")
            evidence["source_correction_diagnosis"] = required
        return evidence

    @staticmethod
    def consumes(schema):
        nested = schema.model_fields.get("review")
        return (issubclass(schema, ReviewResult) or nested is not None
                and isinstance(nested.annotation, type) and issubclass(nested.annotation, ReviewResult))

    def prepare(self, rid, stage, context, schema, work, operation):
        if not self.consumes(schema):
            return context, schema
        kind = scope(stage, context, operation)
        if kind == "prototype":
            # Its finite, already-versioned protocol is the adapter for this
            # scope. Preserve existing matching human consent and observations.
            return context, schema
        if kind not in KINDS:
            raise InvalidAuthorityReview("unregistered_review_consumer", {"stage": stage, "kind": kind})
        review_candidate(kind, context)  # Reject incomplete controller input before a provider call.
        from .workspace import tree_hash
        capture = self.store.get(rid, "capture")
        original = ""
        if capture:
            original = self.engine.artifacts.read(capture["artifact"])
        elif kind != "doctor":
            raise InvalidAuthorityReview("missing_original_input", {})
        specification = self.store.get(rid, "clarify") or {}
        design = self.store.get(rid, "design")
        accepted = self.store.get(rid, "authority/accepted/design", {})
        choices = []
        if accepted and accepted.get("artifact_hash") == digest(design):
            record = self.store.get(rid, accepted["review_key"])
            if not record or record["review_hash"] != accepted["review_hash"]:
                raise StateConflict("Accepted technical choices have lost their review identity")
            assessment = validate_review(record["review"], record["basis"])
            choices = [c.model_dump() for c in assessment.technical_choices]
        from .contract_reentry import make_revision
        owner = {"coverage_review": "clarify", "plan": "plan"}.get(kind)
        revision = make_revision(lambda key: self.store.get(rid, key), owner,
            review_candidate(kind, context), self.store.submitted_answers(rid),
            self.store.get(rid, "authority/correction")) if owner else None
        from .clause_migration import schedule
        context = {k: v for k, v in context.items() if k != "controller_acceptance_schedule"}
        clauses = schedule(self.store, rid, specification, kind)
        if clauses is not None:
            context = {**context, "controller_acceptance_schedule": clauses}
        if kind == "research":
            from . import research_dates, research_gate, research_operations, research_report
            context = research_dates.review_context(lambda k: self.store.get(rid, k), context)
            context.pop("controller_research_report", None)
            context.pop("research_revision", None)
            context.pop(research_operations.REVIEW, None)
            context.pop(research_gate.KEY, None)
            context.pop(research_gate.ACQUISITION, None)
            pending = self.store.get(rid, "candidate/provider_research") or {}
            if (pending.get("spec", {}).get("contracts", {}).get(research_gate.ACQUISITION)
                    == research_gate.ACQUISITION_VERSION and pending.get("document") == context["research"]
                    and pending.get("retrieved") == context.get("retrieved_sources")):
                context[research_gate.ACQUISITION] = True
            if (research_report.active(pending) and pending.get("document") == context["research"]
                    and pending.get("retrieved") == context.get("retrieved_sources")):
                if not pending.get("capture_appendix"):
                    raise StateConflict("研究报告尚未绑定自动生成的采集记录。")
                research_report.collection_document(self.engine.artifacts, pending)
                context["controller_research_report"] = research_report.version(pending)
                if operation_scope := research_operations.checked_scope(pending):
                    if (operation_scope != research_operations.research_scope(specification, clauses)
                            or research_operations.preflight(pending)):
                        raise StateConflict("接口核对清单还未与当前研究要求及报告对应。")
                    context[research_operations.REVIEW] = {
                        "scope": operation_scope, **pending["document"]["research_operations"]}
                    if policy := research_gate.policy(self.store, rid, operation, pending, operation_scope, schedule=clauses):
                        if policy.get("targeted"):
                            from .research_inspection import inspection
                            if focus := inspection(self, rid, pending):
                                policy["inspection"] = focus
                        context[research_gate.KEY] = policy
                if revision_context := pending["request"].get("research_revision"):
                    context["research_revision"] = revision_context
        from .intake_contract import verification_cases
        cases = verification_cases(lambda key: self.store.get(rid, key), kind, context.get("task"))
        basis = make_basis(kind, context, original=original, specification=specification, verification_cases=cases,
            accepted_design=design if kind != "design" else None,
            accepted_plan=self.store.get(rid, "plan"), design_adoptions=choices,
            source_hash=tree_hash(work), source_identity=self.identity(rid),
            submitted_answers=self.store.submitted_answers(rid),
            correction=self.store.get(rid, "authority/correction"), revision=revision,
            document_reader=self.document_text)
        if kind == "coverage_review":
            from . import intake_contract, intake_evidence
            pending = self.store.get(rid, "candidate/clarify") or {}
            version = pending.get("spec", {}).get("contracts", {}).get("intake_evidence")
            if version and context.get("candidate_seal"):
                if (version not in (intake_evidence.VERSION, intake_contract.VERSION)
                        or pending["metadata"] != context["assessment"]
                        or pending["candidate"]["seal"] != context["candidate_seal"]):
                    raise StateConflict("需求复审与本轮候选或证据协议不符。")
                previous = intake_evidence.previous_receipt(self, rid, pending, {})
                checks = pending["spec"]["contracts"].get("intake_crosscheck")
                if checks not in (None, intake_evidence.CROSSCHECK):
                    raise StateConflict("未知的需求交叉核对协议。")
                transition = None
                if operation.endswith("/product") and version == intake_evidence.VERSION:
                    from .intake_transition import current
                    transition = current(self.store, rid, pending, operation)
                if version == intake_contract.VERSION or transition:
                    basis = intake_contract.extend(basis, context["assessment"], previous, pending, transition)
                else:
                    basis = intake_evidence.extend_basis(basis, context["assessment"], previous,
                                                         crosscheck=checks is not None)
                if "intake_plan" in pending["spec"]["contracts"] and not transition:
                    from . import intake_plan
                    if not checks or pending["spec"]["contracts"]["intake_plan"] not in intake_plan.SUPPORTED:
                        raise StateConflict("无法核对本版需求的分批审查协议。")
                    basis = intake_plan.extend(basis, context["assessment"], previous, pending)
        from .review_reading import reading_contract
        context = {**context, "controller_review_basis": basis}
        # A new disclosed reading contract changes only this review request. Old
        # exhausted requests, receipts and aggregate counters remain recorded.
        context.pop("controller_review_reading", None)
        reading = reading_contract(basis)
        if reading:
            context["controller_review_reading"] = reading
        if "intake_evidence" in basis or "intake_contract" in basis:
            return context, coverage_schema(schema, basis, revision=revision is not None)
        return context, review_schema(schema, revision is not None)

    def validate(self, rid, result, context):
        from .authority_completion import Contribution
        from .plan_review_completion import PlanReviewPart
        from .research_review_completion import ResearchReviewPart

        basis = context.get("controller_review_basis")
        assessment = None if isinstance(result, (PlanReviewPart, ResearchReviewPart, Contribution)) else validate_review(result, basis)
        if assessment and "citation_documents" in basis:
            from .research_dates import validate_citations
            from .research_gate import acquisition_choices, acquisition_identifiers
            def fail(code):
                raise InvalidAuthorityReview(code, result.model_dump())
            validate_citations(assessment, basis, self.engine.artifacts, fail)
            if identifiers := acquisition_identifiers(basis):
                linked = acquisition_choices(basis, context)
                if any(row.status == "satisfied" and row.criterion_id in identifiers
                       and row.criterion_id not in linked for row in assessment.coverage):
                    fail("acceptance_clause_needs_observed_result")
        current_sources = self.identity(rid)
        if basis["source_identity"] != current_sources:
            # A valid response to an old request is not a schema-format failure.
            # Preserve it, but never spend a format retry against changed input.
            observation = {"version": 1, "response": result.model_dump(), "basis": basis,
                           "current_source_identity": current_sources}
            ref = self.engine.artifacts.put(observation, "stale_authority_review")
            key = "authority/source-drift/" + digest(observation)
            self.store.checkpoint(rid, key, ref)
            raise StateConflict("Review authority inputs changed during review; preserve the response and current answers",
                                phase=basis["scope"], evidence_refs=[key])
        from .contract_reentry import current_revision
        if basis["scope"] in {"coverage_review", "plan"}:
            current_revision(lambda key: self.store.get(rid, key), basis,
                review_candidate(basis["scope"], context), self.store.submitted_answers(rid))
        return assessment

    def record(self, rid, result, context, operation):
        from .authority_completion import Contribution
        from .plan_review_completion import PlanReviewPart
        from .research_review_completion import ResearchReviewPart

        from .prototype_review_completion import PrototypePart

        if isinstance(result, (PlanReviewPart, ResearchReviewPart, PrototypePart, Contribution)):
            return None
        basis = context.get("controller_review_basis")
        if not basis:
            prototype_basis = context.get("prototype_review_basis")
            if prototype_basis:
                from .prototype_review import validate_review as validate_prototype
                raw = result.model_dump()
                source = context["prototype_requirement_source"]
                validate_prototype(raw, prototype_basis, source)
                self.store.checkpoint(rid, "authority/prototype-reviews/" + digest(raw),
                    {"review": raw, "basis": prototype_basis, "source": source,
                     "source_identity": self.identity(rid)})
            return None
        assessment = self.validate(rid, result, context)
        raw = result.model_dump()
        review = raw if "approved" in raw else raw["review"]
        key = "authority/reviews/" + digest(review)
        record = {"version": 1, "basis": basis, "review": review,
                  "review_hash": digest(review), "operation": operation}
        candidate = review_candidate(basis["scope"], context)
        if basis["scope"] == "test_changes":
            record["reviewed_changes"] = candidate
        elif candidate is not None:
            record["owned_candidate"] = candidate
        old = self.store.get(rid, key)
        if old and old != record:
            # The same complete response includes the same basis hash; it cannot
            # silently be attached to a different review operation.
            if any(old.get(k) != record[k] for k in ("basis", "review", "review_hash")):
                raise StateConflict("Review authority receipt changed")
        else:
            self.store.checkpoint(rid, key, record)
        return key, assessment

    def context(self, rid, review, context):
        raw = review.model_dump() if hasattr(review, "model_dump") else review
        record = self.receipt(rid, raw)
        return {**context, "controller_review_basis": record["basis"]}

    def receipt(self, rid, raw):
        record = self.store.get(rid, "authority/reviews/" + digest(raw))
        if not record or record.get("review") != raw or record.get("review_hash") != digest(raw):
            raise StateConflict("Independent review has no matching controller authority receipt")
        validate_review(raw, record["basis"])
        return record

    def acceptance(self, rid, owner, document, review):
        """Return an update for the caller's existing atomic checkpoint batch."""
        raw = review.model_dump() if hasattr(review, "model_dump") else review
        key = "authority/reviews/" + digest(raw)
        record = self.store.get(rid, key)
        if not record or record["review"] != raw or not raw.get("approved"):
            raise StateConflict("Artifact acceptance requires its exact independent authority review")
        validate_review(raw, record["basis"])
        if record["basis"]["source_identity"] != self.identity(rid):
            raise StateConflict("Artifact authority sources changed before acceptance")
        updates = {"authority/accepted/" + owner: {"version": 1, "artifact_hash": digest(document),
                "review_hash": digest(raw), "review_key": key}}
        correction = record["basis"].get("correction")
        if correction:
            if correction != self.store.get(rid, "authority/correction"):
                raise StateConflict("Correction changed before its owner's acceptance")
            updates["authority/correction"] = {**correction, "completed": {
                "review_key": key, "artifact_hash": digest(document)}}
        return updates

    def commit(self, rid, owner, document, review, updates, work, *, publication=None):
        """Accept rebuilt sources and their preservation receipt in one CAS."""
        from .contract_reentry import ACTIVE
        from .workspace import tree_hash
        proof = self.receipt(rid, review.model_dump())
        if self.store.get(rid, ACTIVE) and proof["basis"]["source_hash"] != tree_hash(work):
            raise StateConflict("Contract rebuild source changed after independent review")
        self.store.accept_contract(rid, owner, document, review.model_dump(), updates, publication=publication)

    def accepted(self, rid, owner, document):
        accepted = self.store.get(rid, "authority/accepted/" + owner, {})
        if accepted.get("artifact_hash") != digest(document):
            return False
        record = self.store.get(rid, accepted.get("review_key", ""))
        if not record or accepted.get("review_hash") != record.get("review_hash"):
            return False
        return self.reusable(rid, record["review"], current=False) and record["review"]["approved"]

    async def reaudit_plan(self, rid, work, data, context):
        from .engine import Replan
        from .evidence_admission import (
            admission_context,
            validate_admission_review,
            validate_obligations,
        )
        from .models import EvidencePlanReview
        plan = parse_plan(data)
        if plan.evidence_contract is None:
            raise Replan("plan", "Retain the legacy plan; formally map its evidence obligations before new acceptance.")
        context = {**context, **admission_context(lambda key: self.store.get(rid, key),
            shared_browsers=self.engine.config.load().shared_cache.enabled), "review_kind": "plan",
            "plan": data, "evidence_candidate_hash": digest(data)}
        context["unsupported_evidence_obligations"] = validate_obligations(plan, context)
        review = await self.engine._invoke("review", context, EvidencePlanReview, work, rid,
            "plan/authority-reaudit/" + digest(data), fresh=True)
        context = self.context(rid, review, context)
        validate_admission_review(plan, review, context)
        from .check_production import activation_updates, mapping_changed
        from .evidence_admission import admission_record
        # Accepted but not yet integrated consumers are absent from develop/done.
        # A reaudit has no transaction to invalidate them (or final-only evidence).
        if mapping_changed(plan, context.get("accepted_check_production"),
                           review.evidence_assessment.check_production):
            from .recovery import FailureRecord, RecoveryNeeded
            raise RecoveryNeeded(FailureRecord.create(kind="contract", component="plan_review", origin_id="final",
                step="check_production_mapping", evidence_refs=["plan"],
                obligations=[*[value for task in plan.tasks for value in task.acceptance],
                             *[digest(command.model_dump()) for command in plan.final_checks]],
                evidence={"reason": "Changed closure mapping requires a formal PlanPatch with task invalidation",
                          "plan": data, "review": review.model_dump()}))
        record = admission_record(plan, review, context)
        self.store.checkpoints(rid, {**self.acceptance(rid, "plan", data, review), **activation_updates(record)})

    def superseded_capability_waits(self, rid):
        """Only an exact old admission observation can be retired by a new permit."""
        blocked = self.store.get(rid, "evidence_admission/blocked")
        if not blocked:
            return []
        from .evidence_admission import validate_admission_review
        try:
            validate_admission_review(parse_plan(blocked["plan"]),
                                      blocked["review"], blocked["context"])
        except HumanIntervention as exc:
            identity = digest([exc.reason_code, exc.phase, exc.requirement.model_dump()])
            return [q["key"] for q in self.store.pending(rid)
                    if q["answer"] is None and q["key"].startswith("prerequisite/" + identity + "/")]
        except (AA2Error, ValueError, KeyError):
            return []
        return []

    def reusable(self, rid, raw, *, current=True):
        if not isinstance(raw, dict) or not raw.get("authority"):
            return False
        record = self.store.get(rid, "authority/reviews/" + digest(raw))
        if not record or record.get("review") != raw:
            return False
        try:
            validate_review(raw, record["basis"])
            if current:
                from .clause_migration import require_review_schedule
                require_review_schedule(lambda k: self.store.authority_get(rid, k), record["basis"]["scope"], record["basis"])
        except (InvalidAuthorityReview, StateConflict):
            return False
        return not current or record["basis"]["source_identity"] == self.identity(rid)

    def retain_task(self, rid, task, saved, *, work=None):
        """Retain implementation/history, invalidate only an unsupported verdict."""
        if not self.store.get(rid, "authority/protocol"):
            return saved
        if saved.get("review", {}).get("approved") and self.reusable(rid, saved["review"]):
            return saved
        if saved.get("output_protocol") == "workspace-files-v1":
            from .task_plan_continuity import retain_native_design
            continued = retain_native_design(self.engine, rid, task, saved, work)
            if continued is not None:
                return continued
        from .task_plan_continuity import retain
        continued = retain(self.engine, rid, task, saved, work)
        if continued is not None:
            return continued
        if not saved.get("commit"):
            return saved
        if saved.get("output_protocol") == "workspace-files-v1":
            from .task_reaudits import reserve
            return reserve(self.engine, rid, task, saved, work)
        key = "develop/task/" + task.id
        state = self.store.get(rid, "task_state/" + task.id, {"version": 1, "revision": 1})
        retained = {**{name: saved[name] for name in ("workspace", "source_hash", "revision") if name in saved},
                    "phase": "reverify", "resume_base": saved["commit"], "previous_evidence": saved,
                    "feedback": {"authority_reassessment": "Retain accepted implementation; obtain a current grounded verdict."}}
        self.store.checkpoints(rid, {"authority/task-history/" + task.id + "/" + digest(saved): saved,
            key: retained, "task_state/" + task.id: {**state, "implementation": "accepted", "evidence": "stale"},
            "develop/done": [t for t in self.store.get(rid, "develop/done", []) if t != task.id]})
        return retained

    async def reaudit_task(self, rid, saved, task, work):
        """Adopt an untouched first proposal under today's formally accepted task.

        This is a new assessment, never a reconstructed historical permission.
        Partial writes and old recovery grants need reconciliation of their
        original inputs; hashes alone cannot recreate the original source text.
        """
        if (not self.store.get(rid, "authority/protocol") or saved.get("phase") != "implementing"
                or saved.get("authority_sources")):
            return saved
        from .models import ImplementationResult
        from .source_history import SourceHistory
        from .workspace import prepare_changes, tree_hash
        plan = parse_plan(self.store.get(rid, "plan"))
        rounds = self.store.get(rid, "rounds/" + (task.origin_id or task.id), {})
        state = self.store.get(rid, "task_state/" + task.id, {})
        if (saved.get("recovery_permit") or rounds.get("round") != 1 or state.get("revision", 1) != 1
                or saved.get("source_hash") != tree_hash(work)
                or task.model_dump() not in [t.model_dump() for t in plan.tasks]
                or not self.accepted(rid, "plan", plan.model_dump())):
            raise StateConflict("Legacy implementing candidate needs its original input/authorization reconciled; "
                                "preserve partial writes, proposal, counters and consent")
        original = dict(saved)
        sources = self.identity(rid)
        if saved.get("implementation"):
            # Match this completed call, not any older presentation with the
            # same operation name. The root hash is of the full original task.
            operation = "develop/task/" + task.id
            call = self.store.get(rid, "invocation/" + operation, {})
            from .context_plan import CONTEXT_VERSION
            prefix = "presentation/" + operation + "/" + call.get("identity", "")
            proven = False
            for name in (prefix, prefix + "/" + CONTEXT_VERSION):
                retained = self.store.get(rid, name, {})
                if not retained or retained.get("identity") != call.get("identity"):
                    continue
                view = self.engine.artifacts.json(retained["artifact"])
                identities = {(row.get("source_ref"), row.get("identity"))
                    for row in view.get("selections", []) if row.get("presentation") != "not_selected"}
                proven |= (view.get("payload", {}).get("task") == task.model_dump()
                           or ("task", digest(task.model_dump())) in identities)
            if call.get("result") != saved["implementation"] or not proven:
                raise StateConflict("Legacy candidate lacks its exact completed call and original full task binding")
            change = ImplementationResult.model_validate(saved["implementation"])
            patch = prepare_changes(work, change.changes, task.allowed_paths, protected=False)
            if saved.get("patch") is not None and saved["patch"] != patch:
                raise StateConflict("Legacy candidate does not reproduce its original prepared preimage")
            context = {"review_kind": "test_changes", "task": task.model_dump(), "plan": plan.model_dump(),
                "candidate_changes": change.model_dump(), "project": self.engine.contexts.build(work),
                "source_history": SourceHistory(self.engine).collect_task(rid, work, task),
                "purpose": "Reassess this exact untouched initial candidate against the current accepted task. "
                    "Preserve business goals and existing assertions. This is not an old repair grant or task acceptance."}
            review = await self.engine._invoke("review", context, ReviewResult, work, rid,
                "authority/retained-candidate/" + task.id + "/" + digest(original), fresh=True)
            if not review.approved:
                from .recovery import FailureRecord, RecoveryNeeded
                # Retain the candidate as unapplied; normal diagnosis selects a
                # new, explicitly scoped action based on this fresh verdict.
                raise RecoveryNeeded(FailureRecord.create(kind="proposal", component="implementation",
                    origin_id=task.origin_id or task.id, task_id=task.id, step="candidate",
                    obligations=task.requirement_ids, evidence_refs=["develop/task/" + task.id],
                    evidence={"review": review.model_dump(), "task": task.model_dump()},
                    proposal=change.model_dump()))
            saved = {**saved, "patch": patch, "protected_review": review.model_dump(),
                     "protected_patch_hash": digest(patch)}
        if sources != self.identity(rid) or original["source_hash"] != tree_hash(work):
            raise StateConflict("Retained candidate inputs changed during its independent reassessment")
        saved = {**saved, "authority_sources": sources}
        self.store.checkpoints(rid, {"authority/task-history/" + task.id + "/" + digest(original): original,
                                    "develop/task/" + task.id: saved})
        return saved

    def prepared_task(self, rid, saved, task):
        """Validate the durable grant before an unapplied or partial batch resumes."""
        if not self.store.get(rid, "authority/protocol"):
            return
        if saved.get("authority_sources") != self.identity(rid):
            raise StateConflict("Prepared task requires current authority reassessment; preserve its patch and preimage")
        if saved.get("recovery_permit"):
            self.engine.recovery_policy.validate_consumption(rid, saved["recovery_permit"], expected={"repair"})
        from .workspace import protected_change_path
        if not any(protected_change_path(row["path"]) for row in saved["patch"]):
            return
        raw = saved.get("protected_review")
        if not raw or not raw.get("approved") or not self.reusable(rid, raw):
            raise StateConflict("Prepared protected changes require independent authority reassessment")
        receipt = self.receipt(rid, raw)
        if (receipt["basis"]["scope"] != "test_changes"
                or receipt.get("reviewed_changes") != saved.get("implementation")
                or receipt["basis"]["source_hash"] != saved.get("source_hash")
                or saved.get("protected_patch_hash") != digest(saved["patch"])):
            raise StateConflict("Prepared protected changes lost their exact reviewed candidate binding")

    async def reaudit_delivery(self, rid, journal):
        """A retained publication is not permission to reuse an ungrounded verdict."""
        if journal["phase"] in {"reintegrating", "repairing_runtime"}:
            # These phases retain the OLD candidate until existing merge/patch
            # reconciliation and _reintegrate_delivery's checks plus independent
            # current-authority review finish. The interim worktree is expected
            # to differ; it is not a stable candidate allowed to be published.
            return
        if journal.get("identity_version") == 3:
            return await self._reaudit_candidate_delivery(rid, journal)
        from pathlib import Path

        from .faults import ApprovalBoundary
        from .source_history import SourceHistory
        from .workspace import git, legacy_tree_hash, tree_hash
        work = Path(journal["work"])
        before = tree_hash(work)
        # The delivery coordinator still owns legacy publication interpretation
        # and full revalidation. Do not mistake its old hash algorithm for drift
        # before it can run, and do not rewrite the journal as a side effect.
        known_source = before == journal["source_hash"] or (
            journal.get("identity_version") in {None, 1} and legacy_tree_hash(work) == journal["source_hash"])
        if not known_source or git(work, "rev-parse", "HEAD") != journal["candidate"]:
            raise StateConflict("Pending delivery authority source changed; preserve published work")
        raw = self.store.get(rid, "verify/review")
        supplement = self.store.get(rid, "delivery/authority-review", {})
        if supplement.get("candidate") == journal["candidate"]:
            raw = supplement.get("review")
        if self.reusable(rid, raw):
            proof = self.receipt(rid, raw)
            if raw["approved"] and proof["basis"]["source_hash"] == before:
                return
        plan = parse_plan(journal["plan"]) if journal.get("plan") else None
        history = SourceHistory(self.engine)
        context = {"project": self.engine.contexts.build(work), "plan": journal.get("plan"),
            "specification": self.store.get(rid, "clarify"), "previous_verdict": raw,
            "evidence": self.store.get(rid, "verify/checks", []),
            "implemented_visuals": self.store.get(rid, "verify/visuals", []),
            "source_history": history.collect_plan(rid, work, plan) if plan else history.collect_protected(rid, work),
            "controller_feedback": "Reassess the exact retained delivery under current requirement authority. "
                "Old approval is historical evidence, not a current verdict; runtime validation still follows."}
        review = await self.engine._invoke("verify", context, ReviewResult, work, rid,
            "delivery/authority-reaudit/" + journal["candidate"], fresh=True)
        if tree_hash(work) != before:
            raise StateConflict("Delivery changed during authority reassessment")
        self.store.checkpoint(rid, "delivery/authority-review", {
            "candidate": journal["candidate"], "source_hash": before, "review": review.model_dump()})
        if not review.approved:
            # Publication has already occurred: do not let a new review create
            # implicit write authority or mark completion. Existing delivery
            # recovery can assess the retained, grounded failure.
            raise ApprovalBoundary("Pending delivery requires resolution of its independently grounded review")

    async def _reaudit_candidate_delivery(self, rid, journal):
        """Review the accepted source, then CAS its separate handoff consumer."""
        from .candidate_final import verification_source
        from .candidate_workspace import CandidateRef, WorkspaceAccess
        from .faults import ApprovalBoundary
        from .review_evidence import ReviewEvidence
        from .source_history import SourceHistory
        from .workspace import tree_hash
        binding = journal["candidate_binding"]
        ref = CandidateRef.model_validate(binding["candidate"])
        supplement = self.store.get(rid, "delivery/authority-review")
        raw = self.store.get(rid, "verify/review")
        if supplement and supplement.get("candidate_binding") == binding:
            raw = supplement.get("review")
        checks = self.store.get(rid, "verify/checks", [])
        visuals = self.store.get(rid, "verify/visuals", [])
        guards = {"delivery/journal": journal, "verify/candidate": binding, "verify/checks": checks,
                  "verify/visuals": self.store.get(rid, "verify/visuals"),
                  "verify/review": self.store.get(rid, "verify/review"), "delivery/authority-review": supplement,
                  "rounds/delivery": self.store.get(rid, "rounds/delivery"),
                  "authority/accepted/design": self.store.get(rid, "authority/accepted/design")}
        sources = self.identity(rid)
        origins = self.store.task_origin_state(rid)
        with verification_source(self.engine, rid, journal) as (work, _environment):
            before = tree_hash(work)
            if self.reusable(rid, raw):
                proof = self.receipt(rid, raw)
                if raw["approved"] and proof["basis"]["source_hash"] == before:
                    return
            evidence = ReviewEvidence(self.store)
            if not evidence.retain(rid, "verify/review-evidence", checks):
                raise StateConflict("Delivery authority review requires retained formal evidence; no automatic re-execution")
            plan = parse_plan(journal["plan"]) if journal.get("plan") else None
            history = SourceHistory(self.engine)
            context = {"project": self.engine.contexts.build(work), "plan": journal.get("plan"),
                "specification": self.store.get(rid, "clarify"), "previous_verdict": raw, "evidence": checks,
                "implemented_visuals": visuals,
                "source_history": history.collect_plan(rid, work, plan) if plan else history.collect_protected(rid, work),
                "controller_feedback": "Reassess this exact accepted candidate under current requirement authority. "
                    "The Git handoff is a separate publication consumer, not replacement execution source."}
            review = await self.engine._invoke("verify", context, ReviewResult, work, rid,
                "delivery/authority-reaudit/" + journal["candidate"], fresh=True, interactive_retry=False,
                workspace_access=WorkspaceAccess(mode="read_only", purpose="final_review", candidate=ref, input_seal=ref.seal))
            if tree_hash(work) != before:
                raise StateConflict("Delivery candidate changed during authority reassessment")
            evidence.complete(rid, "verify/review-evidence", checks,
                guards=guards, authority_sources=sources, source_candidate=ref.model_dump(), origin_state=origins,
                integration_source={"path": journal["work"], "head": journal["candidate"], "source_hash": journal["source_hash"]},
                updates={"delivery/authority-review": {"candidate": journal["candidate"], "candidate_binding": binding,
                    "source_hash": before, "review": review.model_dump()}})
        if not review.approved:
            raise ApprovalBoundary("Pending delivery requires resolution of its independently grounded review")

    def _disputes_in_current_clarification_draft(self, rid, proof, findings):
        """Keep disputes about the same rejected draft in the clarification loop."""
        basis = proof["basis"]
        revision = basis.get("revision") or {}
        if basis["scope"] != "coverage_review" or revision.get("owner") != "clarify":
            return False
        pending = self.store.get(rid, "candidate/clarify") or {}
        if (pending.get("phase") not in {"sealed", "review_rejected"}
                or not pending.get("candidate") or not pending.get("metadata")
                or pending["metadata"] != proof.get("owned_candidate")
                or pending.get("authority_sources") != basis["source_identity"]):
            return False
        historical = 0
        for finding in findings:
            key = finding["method_source"]
            source = basis["sources"][key]
            if finding["owner"] != "clarify":
                return False
            if source["kind"] == "accepted_interpretation" and _kept_schedule_dispute(basis, finding):
                historical += 1
                continue
            if source["kind"] != "proposal":
                return False
            if key == "candidate":
                continue
            ident = source.get("revision_item_id")
            leaf = revision["new"].get(ident)
            if key != f"revision:new:{ident}" or leaf is None or leaf["value"] != source["value"]:
                return False
        if historical:
            if historical == len(findings):
                return False  # Preserve the existing correction path for a historical source alone.
            # Rebuild the kept set from the active baseline and the exact current
            # candidate. This affects routing only, never the saved findings.
            from .contract_reentry import current_revision
            current_revision(lambda key: self.store.get(rid, key), basis, pending["metadata"],
                             self.store.submitted_answers(rid))
        return True

    def source_correction_request(self, rid, raw):
        if raw.get("approved") or not raw.get("authority"):
            return
        proof = self.receipt(rid, raw)
        if proof["basis"]["source_identity"] != self.identity(rid):
            raise StateConflict("Source correction cannot consume a stale review")
        findings = [f for f in raw["authority"]["findings"] if f["kind"] == "source_dispute"]
        if not findings:
            return
        if proof["basis"]["scope"] == "research":
            from .research_dates import local_only
            if local_only(proof, self.store.get(rid, "candidate/provider_research")):
                return
        owners = {f["owner"] for f in findings}
        if len(owners) != 1 or not owners <= CORRECTION_OWNERS:
            raise HumanIntervention(HumanRequirement(kind="external_input",
                reason="Independent review found a source dispute with more than one responsible stage.",
                action="Resolve the retained source mapping before choosing a correction stage.",
                resume_condition="A single source-bound correction target is independently established."),
                reason_code="requirement_source_unresolved", phase="review")
        owner = next(iter(owners))
        if self._disputes_in_current_clarification_draft(rid, proof, findings):
            # The existing rejection path retains the verdict and hands all
            # findings to a successor draft, without replacing accepted sources.
            return
        method_sources = {proof["basis"]["sources"][f["method_source"]].get("root", f["method_source"])
                          for f in findings}
        if len(method_sources) != 1:
            raise StateConflict(MIXED_SOURCE_OWNERS)
        method_source = next(iter(method_sources))
        previous_kind = proof["basis"]["sources"][method_source]["kind"]
        previous = (proof.get("owned_candidate") if method_source == "candidate"
                    else (proof["basis"].get("correction") or {}).get("previous")
                    if method_source == "previous_contract" else self.store.get(rid, owner))
        historical = proof["basis"]["sources"][method_source]
        if historical.get("revision_binding"):
            from .contract_reentry import ACTIVE
            if historical["revision_binding"] != self.store.get(rid, ACTIVE):
                raise StateConflict("Historical source dispute changed its accepted baseline")
            previous = historical["value"]
        if previous is None:
            raise StateConflict("Source correction lost its responsible candidate")
        basis = proof["basis"]
        clauses = sorted({f["method_quote"] for f in findings})
        preserve = sorted(c["id"] for c in basis["criteria"]
                          if c["kind"] in {"submitted_requirement", "accepted_interpretation"})
        request = {"version": 1, "owner": owner, "previous": previous, "clauses": clauses,
            "mapped_clauses": dispute_targets(validate_review(raw, basis).findings, basis),
            "previous_kind": previous_kind,
            "preserve_ids": preserve, "review_key": "authority/reviews/" + digest(raw),
            "source_identity": basis["source_identity"], "source_hash": basis["source_hash"],
            "meaning": "Return to the responsible author for reviewed correction, not waived acceptance or permission."}
        if owner == "design" and method_source == "accepted_design":
            request["retained_choices"] = [c for c in basis["criteria"]
                if c["kind"] == "accepted_technical_contract" and c["owner"] == "design"
                and c["statement"] not in clauses]
        revision_targets = sorted({proof["basis"]["sources"][f["method_source"]]["revision_item_id"]
            for f in findings if proof["basis"]["sources"][f["method_source"]].get("revision_item_id")})
        if revision_targets:
            request["revision_targets"] = revision_targets
            request["revision_binding"] = proof["basis"]["revision"]["binding"]
        request["id"] = digest(request)
        return request, basis

    def route_dispute(self, rid, result, *, publication=None):
        raw = result.model_dump()
        raw = raw if "approved" in raw else raw.get("review", {})
        correction = self.source_correction_request(rid, raw)
        if correction is None:
            return
        request, basis = correction
        owner = request["owner"]
        # Rewording or renewed acceptance cannot create a fresh budget. New
        # submitted inputs or actually executed checks can justify reassessment;
        # this finite identity check does not claim semantic progress detection.
        previous_request = self.store.get(rid, "authority/correction", {})
        if not isinstance(previous_request, dict):
            raise StateConflict("Source correction has a malformed current request")
        facts = source_correction_facts(basis)
        continuing = previous_request.get("progress_facts") == facts
        progress = (previous_request.get("lineage", previous_request.get("id"))
                    if continuing else request["id"])
        if not isinstance(progress, str) or not re.fullmatch(r"[0-9a-f]{64}", progress):
            raise StateConflict("Source correction has a malformed no-progress lineage")
        reason = "Source-bound correction " + request["id"] + ": " + raw["summary"]
        request["lineage"] = progress
        request["progress_facts"] = facts
        request["reason"] = reason
        key = "authority/no-progress/" + progress
        attempts = self.store.get(rid, key, [])
        if (not isinstance(attempts, list)
                or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item) for item in attempts)
                or len(set(attempts)) != len(attempts) or (attempts and attempts[0] != progress)
                or (continuing and previous_request.get("id") not in attempts)):
            raise StateConflict("Source correction has a malformed no-progress ledger")
        missing = object()
        receipt_key = "authority/corrections/" + request["id"]
        archived = self.store.get(rid, receipt_key, missing)
        if archived is not missing and (archived != request or request["id"] not in attempts):
            raise StateConflict("Source correction does not match its retained attempt")

        # Keep one lineage across stage returns. Only a verified receipt from
        # another owner can be excluded from this owner's budget.
        owner_attempts = 0
        for item in attempts:
            receipt = archived if item == request["id"] else self.store.get(rid, "authority/corrections/" + item, missing)
            if receipt is missing:
                # The reservation is written before the receipt. Charge an
                # unclassified attempt until its exact request is replayed.
                owner_attempts += 1
                continue
            if (not isinstance(receipt, dict) or receipt.get("version") != 1
                    or receipt.get("id") != item or receipt.get("lineage") != progress
                    or receipt.get("progress_facts") != facts or not isinstance(receipt.get("owner"), str)
                    or receipt["owner"] not in CORRECTION_OWNERS
                    or digest({k: v for k, v in receipt.items() if k not in {"id", "lineage", "progress_facts", "reason"}}) != item):
                raise StateConflict("Source correction has a malformed attempt receipt")
            owner_attempts += receipt["owner"] == owner
        updates = {"authority/correction": request}
        diagnosis = None
        if request["id"] not in attempts:
            from .plan_repair_progress import assess, current_review

            plan_review = (current_review(self.engine, rid, raw)
                           if owner == "plan" and basis["scope"] == "plan" else None)
            if owner_attempts >= 2 and not (plan_review and assess(plan_review)):
                diagnosis = self._source_diagnosis_basis(rid, request)
                if diagnosis is None:
                    raise RecoveryPathExhausted({owner: {"evidence": key}}, SOURCE_CORRECTION_EXHAUSTED)
                updates["authority/correction-diagnosis/" + request["id"]] = diagnosis
            updates[key] = [*attempts, request["id"]]
        if archived is missing:
            updates[receipt_key] = request
        superseded = self.superseded_capability_waits(rid)
        if diagnosis and publication is None and not self.store.get(rid, "recovery/active"):
            # A restart after recording this correction must enter diagnosis with
            # the sealed review that rejected the draft and its original basis.
            def publication(db, _):
                def get(name):
                    if name == "authority/submitted-answers":
                        return self.store._submitted_answers(db, rid)
                    return self.store.checkpoint_get_db(db, rid, name)
                if (get("authority/correction") != previous_request or (get(key) or []) != attempts
                        or source_identity(get) != request["source_identity"]
                        or get("control/cancel") or get("recovery/active") or get("delivery/journal")
                        or get("replanning/pending") or any(
                            digest(get(name)) != value for name, value in diagnosis["bindings"].items())):
                    raise StateConflict("来源争议进入诊断前，已保存的修订记录发生了变化。")
                pending = self.store._prepare_replan(db, rid, owner, reason, repair_review=digest(raw))
                return {"replanning/pending": {**pending, "controller_owned": True, "supersede_keys": superseded}}
        self.store.checkpoints(rid, updates,
                               **({"publication": publication} if publication is not None else {}))
        active = self.store.get(rid, "recovery/active")
        if active:
            # Retire the old operation, not its history. The new stage still
            # needs _grant_replan; an old plan-patch permit cannot authorize it.
            self.engine.recovery._finish(rid, active, {}, replan=(owner, reason))
        from .engine import Replan
        raise Replan(owner, reason, supersede_keys=superseded)

    def _source_diagnosis_basis(self, rid, request):
        """Use the actual preceding repair, including a return for an ordinary defect."""
        from .action_authority import STAGE_REENTRY_ACTIONS

        generation = self.store.run(rid)["data"].get("replans", 0)
        history_key = f"recovery/gate-history/{generation - 1}"
        history = self.store.get(rid, history_key) or {}
        reset = history.get("pending") or {}
        permit_key = reset.get("permit")
        owner = request["owner"]
        if (not permit_key or owner not in STAGE_REENTRY_ACTIONS
                or reset.get("generation") != generation - 1 or not reset.get("granted")
                or reset.get("stage") != owner):
            return None
        permit = self.store.get(rid, permit_key) or {}
        failed = (permit.get("authority_failure") or {}).get("evidence", {}).get("pending") or {}
        method_key = "repair/method/" + permit_key
        method = self.store.get(rid, method_key)
        outcome = {"status": "gate_reset", "stage": owner}
        if (permit.get("phase") != "completed" or permit.get("outcome") != outcome
                or permit.get("outcome_hash") != digest(outcome)
                or permit.get("action", {}).get("action") != owner or failed.get("granted") is not False
                or any(failed.get(k) != reset[k] for k in ("stage", "evaluation", "generation", "reason"))
                or not method):
            return None
        if trial := permit.get("method_trial"):
            if (trial.get("method") != digest(method) or not trial.get("keys")
                    or any(self.store.get(rid, key) != permit_key for key in trial["keys"])):
                raise StateConflict("上一轮修法的授权记录已变化。")
        review_key = request["review_key"]
        review = self.store.get(rid, review_key) or {}
        if (not review or review.get("review_hash") != digest(review.get("review"))
                or review_key != "authority/reviews/" + review["review_hash"]):
            return None
        return {"version": 1, "review": review_key, "bindings": {
            history_key: digest(history), permit_key: digest(permit), method_key: digest(method), review_key: digest(review)}}

    def patch_transition(self, rid, active, failure):
        """Only the controller's activated transaction can change a failure's parents."""
        key = f"plan_revision/journal/{failure.id}/{active['attempt']}"
        journal = self.store.get(rid, key, {})
        from .delivery_design_reentry import current_published_plan_consumer
        published = current_published_plan_consumer(self.engine, rid)
        owner = published.get("delivery_design_reentry") if published is not None else None
        if (owner or journal.get("delivery_design_reentry")) and journal.get("delivery_design_reentry") != owner:
            raise StateConflict("Plan transition lost its immutable published source owner")
        if journal.get("phase") != "activated" or journal.get("plan") != self.store.get(rid, "plan"):
            raise StateConflict("Plan follow-up lacks the exact activated transaction")
        raw = (journal.get("authority_reassessment") or journal).get("review")
        proof = self.receipt(rid, raw)
        before, after = proof["basis"]["source_identity"], self.identity(rid)
        reassessed_after = journal.get("authority_reassessment", {}).get("phase") == "activated"
        history = self.store.get(rid, f"plan_revision/history/{journal['base_revision']}", {})
        if (not raw.get("approved") or proof["basis"]["scope"] != "plan_patch"
                or proof["basis"]["candidate_hash"] != digest({k: journal[k] for k in ("plan", "patch", "previous_plan")})
                or any(before[k] != after[k] for k in before if k not in {"plan", "plan_revision/current"})
                or (before != after or history.get("plan") != journal["previous_plan"] if reassessed_after
                    else digest(journal["previous_plan"]) != before["plan"])
                or self.store.get(rid, "plan_revision/current", {}).get("revision") != journal["base_revision"] + 1):
            raise StateConflict("Plan follow-up has unrelated authority changes")
        result = {"journal": key, "failure_id": failure.id, "before": before, "after": after,
                  "review_hash": digest(raw), "reassessed_after": reassessed_after}
        if journal.get("delivery_design_reentry"):
            from .delivery_design_reentry import DeliveryDesignReentry
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                pointer, mapping = DeliveryDesignReentry(self.engine).require_task_transition_db(
                    db, rid, journal["delivery_design_reentry"])
                if (mapping["journal"] != key or mapping["journal_hash"] != digest(journal)
                        or mapping["sources"]["design"] != before or mapping["sources"]["after"] != after):
                    raise StateConflict("Plan follow-up lost its exact approved design bridge")
                result["design_transition"] = pointer
        return result

    def valid_transition(self, rid, failure, transition, *, db=None):
        if not transition or transition.get("failure_id") != failure.id:
            return False
        def get(name, default=None):
            if db is not None:
                return (self.store._submitted_answers(db, rid) if name == "authority/submitted-answers"
                    else self.store.checkpoint_get_db(db, rid, name, default))
            return self.store.authority_get(rid, name) if name == "authority/submitted-answers" else self.store.get(rid, name, default)
        journal = get(transition.get("journal", ""), {})
        from .delivery_design_reentry import authority_read_snapshot, current_published_plan_consumer
        published = current_published_plan_consumer(self.engine, rid, db=db)
        owner = published.get("delivery_design_reentry") if published is not None else None
        if ((owner or journal.get("delivery_design_reentry")) and journal.get("delivery_design_reentry") != owner
                or not owner and transition.get("design_transition")):
            raise StateConflict("Retained plan transition cannot downgrade its published design owner")
        if journal.get("delivery_design_reentry"):
            from .delivery_design_reentry import DeliveryDesignReentry
            with authority_read_snapshot(self.store, db) as snapshot:
                pointer, mapping = DeliveryDesignReentry(self.engine).require_task_transition_db(
                    snapshot, rid, journal["delivery_design_reentry"])
                if (transition.get("design_transition") != pointer or mapping["journal"] != transition["journal"]
                        or mapping["journal_hash"] != digest(journal)
                        or mapping["sources"]["design"] != transition.get("before")
                        or mapping["sources"]["after"] != transition.get("after")):
                    return False
        raw = (journal.get("authority_reassessment") or journal).get("review")
        from .review_authority import source_identity
        if (journal.get("phase") != "activated" or journal.get("plan") != get("plan")
                or transition.get("after") != source_identity(get) or digest(raw) != transition.get("review_hash")):
            return False
        proof = self.receipt(rid, raw)
        if get("authority/reviews/" + digest(raw)) != proof:
            return False
        before, after = proof["basis"]["source_identity"], transition["after"]
        reassessed_after = journal.get("authority_reassessment", {}).get("phase") == "activated"
        history = get(f"plan_revision/history/{journal['base_revision']}", {})
        return (raw.get("approved") and proof["basis"]["scope"] == "plan_patch"
            and proof["basis"]["candidate_hash"] == digest({k: journal[k] for k in ("plan", "patch", "previous_plan")})
            and before == transition.get("before") and reassessed_after == transition.get("reassessed_after", False)
            and (before == after and history.get("plan") == journal["previous_plan"] if reassessed_after
                 else digest(journal["previous_plan"]) == before["plan"])
            and get("plan_revision/current", {}).get("revision") == journal["base_revision"] + 1
            and all(before[k] == after[k] for k in before if k not in {"plan", "plan_revision/current"}))

    def validate_prepared_migration(self, rid, permit_key, permit, failure):
        """Supplement an old grant with fresh review; never replace its frozen consent."""
        from .recovery_identity import action_contract, binding_matches_failure
        from .review_authority import validate_journal_authority
        from .stage_responsibilities import validate_correction_request
        journal = self.store.get(rid, permit.get("authority_patch", "")) or {}
        cycle = self.store.get(rid, "recovery/cycles/" + permit.get("cycle_id", "")) or {}
        binding = self.store.get(rid, (permit_key or "").replace("recovery/permits/", "recovery/authorization-inputs/", 1)) or {}
        suffix = (permit_key or "").removeprefix("recovery/permits/")
        snapshot = self.store.get(rid, "recovery/request-snapshots/" + suffix) or {}
        frozen = snapshot.get("request", {}).get("scope", {})
        tasks = journal.get("previous_plan", {}).get("tasks", [])
        scoped = [t for t in tasks if t["id"] in permit.get("task_scopes", {})]
        selected = frozen.get("candidates", {}).get("plan_patch", {})
        context = self.store.get(rid, f"recovery/patch-context/{failure.id}/{cycle.get('observation')}") or {}
        reassessment = journal.get("authority_reassessment", {})
        if (permit.get("action", {}).get("action") != "plan_patch" or permit["action"].get("failure_id") != failure.id
                or journal.get("phase") != "prepared" or permit.get("source_hash") != journal.get("source_hash")
                or permit.get("plan_hash") != digest(journal.get("previous_plan"))
                or permit_key not in cycle.get("permits", [])
                or not binding_matches_failure(binding, failure.model_dump())
                or binding.get("source_hash") != permit["source_hash"] or binding.get("plan_hash") != permit["plan_hash"]
                or permit.get("authority_sources") != self.identity(rid)
                or cycle.get("failure_id") != failure.id or cycle.get("owner") != failure.origin_id
                or cycle.get("id") != permit.get("cycle_id")
                or cycle.get("id") != digest([failure.origin_id, failure.id, cycle.get("observation")])
                or permit.get("owner") != failure.origin_id
                or permit.get("authority_patch") != f"plan_revision/journal/{failure.id}/{cycle.get('observation')}"
                or permit.get("task_scopes") != {t["id"]: t["allowed_paths"] for t in scoped}
                or binding.get("scope_hash") != digest([scoped, failure.evidence.get("allowed_paths", [])])
                or snapshot.get("binding") != binding or frozen.get("cycle_id") != cycle.get("id")
                or frozen.get("tasks") != scoped or frozen.get("allowed_paths") != failure.evidence.get("allowed_paths", [])
                or not selected or action_contract(selected) != action_contract(permit["action"])
                or action_contract(context.get("recovery_decision", {})) != action_contract(permit["action"])
                or reassessment.get("journal") != permit.get("authority_patch")
                or reassessment.get("permit") != permit_key or reassessment.get("phase") != "prepared"):
            raise StateConflict("Legacy prepared action lost its exact frozen authorization; preserve it for reassessment")
        expected_candidates = (digest({k: action_contract(v) for k, v in frozen["candidates"].items()})
                               if binding.get("version") == 2 else digest(frozen["candidates"]))
        if binding.get("candidates") != expected_candidates:
            raise StateConflict("Legacy prepared candidate choices no longer match their frozen authorization")
        validate_correction_request(journal.get("correction_request", {}),
                                    lambda key: self.store.get(rid, key), action="plan_patch")
        # Legacy contracts did not freeze separate submitted-answer identities.
        # Do not invent proof of which answers an old grant considered.
        if self.store.submitted_answers(rid):
            raise StateConflict("Legacy prepared consent lacks submitted-answer binding; retain it for reassessment")
        validate_journal_authority(journal, lambda name: self.store.authority_get(rid, name))

    def require_failure(self, rid, failure, action, *, transition=None, db=None):
        """Advice cannot become repair permission through an unvalidated review."""
        readonly = action in {"diagnose", "recheck", "prototype_recheck", "preview_recheck"}
        transitioned = action in {"repair", "recheck"} and self.valid_transition(rid, failure, transition,
            **({"db": db} if db is not None else {}))
        if transition and not transitioned:
            raise StateConflict("Recovery follow-up lost its reviewed version transition")
        reviews = [failure.evidence.get(name) for name in ("review", "patch_review", "test_review")]
        for raw in reviews:
            if not isinstance(raw, dict) or "approved" not in raw:
                continue
            if raw.get("basis_hash") and raw.get("coverage"):
                # PrototypeReview uses its existing source-bound protocol. A
                # lookalike dictionary cannot bypass the shared consumer gate.
                from .prototype_review import validate_review as validate_prototype
                record = self.store.get(rid, "authority/prototype-reviews/" + digest(raw))
                if record and record.get("review") == raw:
                    validate_prototype(raw, record["basis"], record["source"])
                    if readonly or record.get("source_identity") == self.identity(rid):
                        continue
            if not self.reusable(rid, raw, current=False):
                if transitioned:
                    continue  # New independent old/new review, not rehabilitation of this historical verdict.
                if not readonly:
                    raise StateConflict("Legacy or ungrounded review needs reassessment before contract or source mutation")
                continue
            proof = self.receipt(rid, raw)
            if proof["basis"]["source_identity"] != self.identity(rid) and not readonly:
                if not transitioned or (not transition.get("reassessed_after")
                                         and proof["basis"]["source_identity"] != transition["before"]):
                    raise StateConflict("Review authority sources changed; reassessment is required before mutation")
            assessment = raw["authority"]
            owners = {item["owner"] for item in assessment["findings"] if item["kind"] == "source_dispute"}
            expected = {"plan_patch" if owner == "plan" else owner for owner in owners}
            if expected and action not in expected | {"diagnose", "recheck"} and not transitioned:
                raise StateConflict("Source dispute must return to its evidenced owner, not another repair scope")
