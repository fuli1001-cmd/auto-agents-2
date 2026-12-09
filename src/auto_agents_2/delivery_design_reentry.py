"""Frozen inputs for the normal design owner after delivery-target advancement.

This cursor grants no approval or execution permission. Production dispatch is
connected only with the complete design/plan/task/final continuation.
"""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from typing import Literal

from pydantic import model_validator

from .candidate_final import CandidateFinal
from .candidate_workspace import CandidateRef, CandidateSpec
from .design_documents import DESIGN_SCOPES, DesignDocuments
from .faults import StateConflict
from .models import DocumentMetadata, Record, ReviewResult, UserQuestion
from .util import digest
from .workspace import git, path_allowed, tree_hash

PREFIX = "delivery/design-reentry/"
_design_dispatch = ContextVar("delivery_design_dispatch", default=None)
_plan_dispatch = ContextVar("delivery_design_plan_dispatch", default=None)
_plan_review_dispatch = ContextVar("delivery_design_plan_review_dispatch", default=None)
_plan_activation_dispatch = ContextVar("delivery_design_plan_activation_dispatch", default=None)
_task_inspection_dispatch = ContextVar("delivery_design_task_inspection_dispatch", default=None)
_final_creation = ContextVar("delivery_design_final_creation", default=None)
_final_preparation = ContextVar("delivery_design_final_preparation", default=None)
_final_checks_guard = ContextVar("delivery_design_final_checks_guard", default=None)
_final_review_dispatch = ContextVar("delivery_design_final_review_dispatch", default=None)
_final_acceptance = ContextVar("delivery_design_final_acceptance", default=None)
KEYS = ("capture", "clarify", "clarify_context", "provider_research", "prototype", "prototype_approval",
        "design", "candidate/design", "design/review-receipt", "authority/accepted/design",
        "plan", "plan_revision/current", "authority/accepted/plan", "evidence_admission/active",
        "develop/done", "task_origins", "readme", "verify/candidate", "candidate/readme", "delivery/journal",
        "recovery/active", "replanning/pending", "control/cancel")
PREFIXES = ("develop/task/", "task_state/", "rounds/", "budget_grants/", "recovery/budgets/",
            "recovery/count/", "recovery/diagnosis_grants/", "recovery/cycles/", "recovery/permits/",
            "automation/progress/", "verify/", "invocation/readme", "invocation/verify",
            "provider-result/readme", "provider-result/verify")
ARCHIVE_KEYS = {"design", "candidate/design", "design/review-receipt", "authority/accepted/design",
                "readme", "candidate/readme", "verify/candidate"}
ARCHIVE_PREFIXES = ("invocation/", "provider-result/", "verify/")


async def resume_final_adoption(engine, rid, journal):
    """Consume an existing final owner before opening the old delivery view.

    Discovery is not approval: adopt_final still verifies the full original
    episode. Earlier owner stages deliberately cannot fall through to delivery.
    """
    owner = DeliveryDesignReentry(engine)
    keys = set()
    binding = journal.get("candidate_binding")
    try:
        if journal.get("phase") == "reintegrating" and binding and journal.get("incoming"):
            key = PREFIX + digest([binding, journal["incoming"]])
            if engine.store.get(rid, key) is not None or engine.store.get(rid, key + "/input") is not None:
                keys.add(key)
        if binding:
            ref = CandidateRef.model_validate(binding["candidate"])
            baseline = engine.artifacts.json(ref.baseline)
            key = baseline.get("contracts", {}).get("delivery_final_reentry")
            if key:
                if ref.run != rid or not isinstance(key, str) or not key.startswith(PREFIX):
                    raise StateConflict("Delivery final source names a different continuation owner")
                keys.add(key)
        if not keys:
            return False
        if len(keys) != 1:
            raise StateConflict("Delivery cannot choose between different retained owners")
        key = keys.pop()
        cursor = engine.store.get(rid, key)
        producer = engine.store.get(rid, key + "/input")
        if not cursor or producer != {"version": 1, "input": cursor.get("input")}:
            raise StateConflict("Delivery continuation lost its original independent owner input")
        value = owner.require_publication_artifact(cursor["input"])
        original = value["journal"]
        if (value.get("run") != rid or key != PREFIX + digest([original["candidate_binding"], original["incoming"]])):
            raise StateConflict("Delivery continuation owner differs from its original journal")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise StateConflict("Delivery continuation input is missing or corrupt; preserve it without fallback") from exc
    adopted = (await owner.adopt_final(rid, key) if engine.store.get(rid, key + "/final-verified") is not None
               else await owner.continue_owner(rid, key))
    if engine.store.get(rid, "delivery/journal") != adopted["journal"]:
        raise StateConflict("Original delivery journal changed after its verified adoption")
    return True


class DesignSubmission(Record):
    version: Literal[1] = 1
    input_hash: str
    disposition: Literal["submit_existing", "requires_revision"]
    summary: str
    questions: list[str | UserQuestion] = []
    revision_paths: list[str] = []
    revision_reason: str = ""

    @model_validator(mode="after")
    def exact_disposition(self):
        if self.disposition == "requires_revision" and (not self.revision_paths or not self.revision_reason):
            raise ValueError("Design revision needs exact paths and a grounded reason")
        if self.disposition == "submit_existing" and (self.revision_paths or self.revision_reason):
            raise ValueError("Existing-document submission cannot request simultaneous edits")
        return self


class DesignChangeAssessment(Record):
    change_id: str
    status: Literal["preserved", "changed", "unverified"]
    previous_quote: str = ""
    current_quote: str = ""
    reason: str


class DesignChoiceAssessment(Record):
    choice_id: str
    status: Literal["preserved", "changed", "removed", "unverified"]
    reason: str


class DesignTransitionAssessment(Record):
    input_hash: str
    changes: list[DesignChangeAssessment]
    previous_choices: list[DesignChoiceAssessment]
    all_commitments_reviewed: bool
    plan_obligations: list[str]


class DesignReassessmentReview(ReviewResult):
    transition: DesignTransitionAssessment


class DeliveryDesignReentry:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.candidates, self.artifacts = engine.authoring.candidates, engine.artifacts

    async def continue_owner(self, rid, key):
        """Compose the existing guarded stages on this episode's private source.

        The normal task scheduler retains or inspects accepted work. Repair and
        revision episodes keep their existing refusals until their own source-
        bound continuation is implemented; this method grants no writer scope.
        """
        from .models import parse_plan
        if self.store.get(rid, key + "/final-verified") is not None:
            return await self.adopt_final(rid, key)
        if self.store.get(rid, key + "/plan-completion") is None:
            await self.publish_design(rid, key)
            await self.complete_plan(rid, key)
        self.require_current(rid, key)
        if self.store.get(rid, key + "/task-followup-dispatch") is None:
            await self.dispatch_task_followup(rid, key)
        with authority_read_snapshot(self.store) as db:
            self.require_current_db(db, rid, key)
            _, mapping = self.require_task_transition_db(db, rid, key)
            plan = parse_plan(self.store.checkpoint_get_db(db, rid, "plan"))
            activation = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
            if any(row["disposition"] == "repair" for row in mapping["tasks"].values()):
                raise StateConflict("Delivery design continuation awaits its scoped task repair and final-input consumer")
            work = Path(activation["journal"]["integration"])
            context = {"specification": self.store.checkpoint_get_db(db, rid, "clarify"),
                "design": self.store.checkpoint_get_db(db, rid, "design"),
                "provider_research": self.store.checkpoint_get_db(db, rid, "provider_research"),
                "prototype": self.store.checkpoint_get_db(db, rid, "prototype")}
        await self.engine._develop(rid, work, plan, context)
        self.prepare_final_source(rid, key)
        await self.publish_final_verified(rid, key)
        return await self.adopt_final(rid, key)

    def _guards(self, db, rid, extra):
        values = {name: self.store.checkpoint_get_db(db, rid, name) for name in (*KEYS, *extra)}
        # Resolve references from this same snapshot, never a preceding get().
        for marker_key in ("authority/accepted/design", "authority/accepted/plan"):
            marker = values.get(marker_key) or {}
            if marker.get("review_key"):
                values[marker["review_key"]] = self.store.checkpoint_get_db(db, rid, marker["review_key"])
        design = values.get("candidate/design") or {}
        if design.get("candidate"):
            name = "workspace-candidate/" + design["candidate"]["id"]
            values[name] = self.store.checkpoint_get_db(db, rid, name)
        for prefix in PREFIXES:
            values.update(self.store.checkpoint_rows_db(db, rid, prefix=prefix))
        values["authority/submitted-answers"] = self.store._submitted_answers(db, rid)
        values["run/replans"] = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0]).get("replans", 0)
        return values

    def _sources(self, rid, value):
        from .candidate_delivery import CandidateDelivery
        original = value["guards"].get("candidate/design") or value["guards"].get("design/review-receipt") or {}
        DesignDocuments(self.engine).verify_review_artifact(original)
        parent = CandidateDelivery(self.engine).require_inputs(rid, value["journal"], value["pending"])
        ref = CandidateRef.model_validate(value["pending"]["candidate"])
        data = self.candidates.record(ref)
        pending, journal = value["pending"], value["journal"]
        merge = pending["merge"]
        if (pending.get("parent") != parent.model_dump() or data.get("parent") != parent.model_dump()
                or data.get("spec") != pending.get("spec") or pending.get("base") != journal["incoming"]
                or data["baseline"]["commit"] != journal["incoming"] or merge.get("incoming") != journal["incoming"]
                or data.get("initialization") != merge.get("receipt")
                or self.artifacts.json(data["initialization"]) != {key: row for key, row in merge.items() if key != "receipt"}):
            raise StateConflict("Design reentry pending lost its exact initialized merge source")
        if (data.get("writer") or data.get("acceptance") or data.get("pending_derivation")
                or data["status"] != "INITIALIZED" or value["pending"]["merge"].get("conflicts")):
            raise StateConflict("Design reentry requires its unchanged closed merge input")
        self.candidates._delivery_recheck_paths(ref, data, CandidateSpec.model_validate(data["spec"]))
        for candidate in (parent, ref):
            self.candidates.verify_seal(candidate, candidate.seal)
        work = Path(value["pending"]["integration"])
        key = PREFIX + digest([journal["candidate_binding"], journal["incoming"]])
        handoff = self.store.get(rid, key + "/design-handoff-input")
        completed = False
        if handoff is not None:
            frozen_handoff = self.artifacts.json(handoff)
            child = self.candidates.record(CandidateRef.model_validate(frozen_handoff["before"]["ref"]))
            completed = child.get("status") == "INTEGRATED" or child.get("handoff_receipt") is not None
        if completed or git(work, "rev-parse", "HEAD") != value["pending"]["base"]:
            self.require_handoff_scene(rid, value, work)
        elif tree_hash(work) != value["pending"]["baseline_hash"]:
            raise StateConflict("Design reentry private integration changed")
        elif value.get("integration_scene") is not None:
            from .candidate_task_handoff import snapshot
            if snapshot(self.engine, work, pending["base"]) != value["integration_scene"]:
                raise StateConflict("Design reentry integration identity or complete source changed")
        design = value["guards"].get("design")
        if isinstance(design, dict) and design.get("output_protocol") == "workspace-files-v1":
            marker = value["guards"].get("authority/accepted/design") or {}
            proof = self.engine.authority.receipt(rid, original.get("review", {}))
            old_ref = CandidateRef.model_validate(original["candidate"])
            old = self.store.get(rid, "workspace-candidate/" + old_ref.id, {})
            acceptance = self.artifacts.json(old["acceptance"])
            gate = self.artifacts.json(old["gates"]["design_review"])
            context = DesignDocuments(self.engine).context(rid, Path(parent.source))
            if (not original.get("integrated") or old.get("commit") != original.get("commit")
                    or acceptance.get("candidate") != old_ref.id or acceptance.get("seal") != old_ref.seal
                    or acceptance.get("spec_hash") != digest(old["spec"])
                    or self.artifacts.json(acceptance["metadata"]) != design
                    or marker.get("artifact_hash") != digest(design) or marker.get("review_hash") != digest(original["review"])
                    or marker.get("review_key") != "authority/reviews/" + digest(original["review"])
                    or proof.get("owned_candidate") != design or proof["basis"]["scope"] != "design"
                    or context.get("status") != "approved" or context.get("documents") != original.get("review_documents")
                    or not gate.get("passed") or gate.get("seal") != old_ref.seal
                    or original["review_artifact"] not in gate.get("evidence", [])):
                raise StateConflict("Design reentry lost the original published design acceptance")
        return parent, ref

    def reserve(self, rid, journal, pending_key, pending):
        expected_key = "candidate/delivery-recheck/" + digest([journal["candidate_binding"], journal["incoming"]])
        if (pending_key != expected_key or journal.get("phase") != "reintegrating"
                or journal.get("publication_started") or journal.get("runtime_failure")):
            raise StateConflict("Design reentry cannot replace publication or another delivery operation")
        key = PREFIX + digest([journal["candidate_binding"], journal["incoming"]])
        if self.store.get(rid, key) is not None:
            record = self.require_current(rid, key)
            frozen = self.artifacts.json(record["input"])
            if frozen["journal"] != journal or frozen["pending_key"] != pending_key or frozen["pending"] != pending:
                raise StateConflict("Design reentry cannot replace its original input preimage")
            return key, record
        extra = [pending_key]
        for raw in (pending["parent"], pending["candidate"]):
            extra.append("workspace-candidate/" + raw["id"])
        with self.store.connect() as db:
            original_keys = [name for name in self.store.checkpoint_keys_db(db, rid)
                             if name in ARCHIVE_KEYS or name.startswith(ARCHIVE_PREFIXES)]
            extra.extend(name for name in original_keys if name not in extra)
            guards = self._guards(db, rid, extra)
            original_wires = {name: self.store.checkpoint_wire_bytes_db(db, rid, name) for name in original_keys}
        if guards[pending_key] != pending or guards["delivery/journal"] != journal:
            raise StateConflict("Design reentry no longer names its original delivery inputs")
        value = {"version": 1, "run": rid, "journal": deepcopy(journal), "pending_key": pending_key,
                 "pending": deepcopy(pending), "guards": guards, "guard_extra": extra}
        value["original_wires"] = {name: self.artifacts.put(raw, "checkpoint_wire")
                                   for name, raw in original_wires.items()}
        from .candidate_task_handoff import snapshot
        value["integration_scene"] = snapshot(self.engine, Path(pending["integration"]), pending["base"])
        parent, ref = self._sources(rid, value)
        bundles = []
        for candidate in (parent, ref):
            entries = self.candidates.verify_seal(candidate, candidate.seal).entries
            documents = {path: {"entry": row, "document": self.candidates.document(candidate, path).model_dump()}
                for path, row in entries.items() if row["kind"] == "file" and path.endswith(".md")
                and path_allowed(path, DESIGN_SCOPES)}
            bundles.append({"candidate": candidate.model_dump(), "documents": documents})
        value.update(old_design_bundle=bundles[0], proposed_design_bundle=bundles[1])
        record = {"version": 1, "phase": "frozen",
                  "input": self.artifacts.put(value, "delivery_design_reentry_input")}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, rid, key) is not None
                    or self._guards(db, rid, extra) != guards):
                raise StateConflict("Design reentry inputs changed before freezing")
            self._sources(rid, value)
            self.require_original_wires(db, rid, value)
            self.store._put(db, rid, key + "/input", {"version": 1, "input": record["input"]})
            self.store._put(db, rid, key, record)
        return key, record

    def require_current(self, rid, key):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.require_current_db(db, rid, key)

    def require_current_db(self, db, rid, key):
        record = self.store.checkpoint_get_db(db, rid, key)
        if record and record.get("phase") == "design_accepted":
            self.require_published_design_db(db, rid, key, record)
            return record
        if not record or record.get("version") != 1 or record.get("phase") not in {"frozen", "design_permission_reserved", "design_pending"}:
            raise StateConflict("Design reentry cursor is missing or cannot consume frozen inputs")
        if self.store.checkpoint_get_db(db, rid, key + "/input") != {"version": 1, "input": record["input"]}:
            raise StateConflict("Design reentry lost its immutable input producer")
        value = self.artifacts.json(record["input"])
        expected, extra = self.expected_state(db, rid, key, record, value)
        if (value.get("version") != 1 or value.get("run") != rid
                or key != PREFIX + digest([value["journal"]["candidate_binding"], value["journal"]["incoming"]])
                or self._guards(db, rid, extra) != expected):
            raise StateConflict("Frozen design reentry authority, delivery or budget inputs changed")
        self._sources(rid, value)
        self.require_original_wires(db, rid, value)
        return record

    def require_original_wires(self, db, rid, value, *, replaced=()):
        """Historical bytes stay authoritative; decoded equality is insufficient."""
        for name, pointer in value.get("original_wires", {}).items():
            try:
                raw = self.artifacts.bytes(pointer)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise StateConflict("Original delivery stage wire archive is missing or corrupt") from exc
            if name not in replaced and self.store.checkpoint_wire_bytes_db(db, rid, name) != raw:
                raise StateConflict("Original delivery stage wire changed; preserve the concurrent record")

    def expected_state(self, db, rid, key, cursor, value):
        """Derive legal afterimages from independent normal-operation producers."""
        expected, extra = deepcopy(value["guards"]), list(value["guard_extra"])
        if cursor["phase"] == "frozen":
            if any(name in cursor for name in ("postimages", "guard_extra", "design_permission", "design_decision")):
                raise StateConflict("Frozen design input cannot acquire caller-supplied postimages")
            return expected, extra
        producer = self.store.checkpoint_get_db(db, rid, key + "/design-permission")
        if (not producer or producer.get("input") != cursor["input"]
                or producer.get("permit") != cursor.get("design_permission")
                or producer.get("decision") != cursor.get("design_decision")
                or self.store.checkpoint_get_db(db, rid, producer["decision"]) != producer["decision_value"]):
            raise StateConflict("Design permission lost its immutable normal decision producer")
        expected.update(producer["afterimages"])
        extra.append(producer["decision"])
        if cursor["phase"] == "design_pending":
            started = self.store.checkpoint_get_db(db, rid, key + "/design-start")
            permit_key = producer["permit"]
            if (not started or started != {"version": 1, "input": cursor["input"], "permission": digest(producer),
                    "updates": {permit_key: {**expected[permit_key], "phase": "started"}}}):
                raise StateConflict("Design owner start lost its exact normal action afterimage")
            expected.update(started["updates"])
        if cursor.get("postimages") != expected or cursor.get("guard_extra") != extra:
            raise StateConflict("Design owner cursor cannot refresh its frozen authority or budgets")
        return expected, extra

    async def authorize_design(self, rid, key):
        """Reserve the existing controller-owned design action; no proposal yet."""
        from .candidate_workspace import source_identity_scope
        from .models import parse_plan
        from .recovery import FailureRecord, RecoveryDecision

        cursor = self.require_current(rid, key)
        if cursor.get("design_permission"):
            permit = self.engine.recovery_policy.validate_consumption(rid, cursor["design_permission"], expected={"design"})
            if permit != cursor["postimages"][cursor["design_permission"]]:
                raise StateConflict("Design permission no longer matches its owning publication")
            return cursor
        value = self.artifacts.json(cursor["input"])
        ref = CandidateRef.model_validate(value["pending"]["candidate"])
        data = self.candidates.record(ref)
        problem = FailureRecord.create(kind="contract", component="controller", origin_id="gates", step="upstream",
            obligations=["accepted_requirements"], evidence_refs=[key + "/input"],
            evidence={"delivery_design_reentry": key, "input": cursor["input"],
                      "reason": "The real delivery merge changed the architecture document set; return to its owner."})
        action = RecoveryDecision(failure_id=problem.id, action="design", budget_owner="gates",
            reason="Submit the frozen architecture to its normal independent design gate", evidence_refs=problem.evidence_refs)
        def publish(db, updates, receipt, receipt_value):
            if (self.store.checkpoint_get_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, key + "/input") != {"version": 1, "input": cursor["input"]}
                    or self._guards(db, rid, value["guard_extra"]) != value["guards"]):
                raise StateConflict("Design owner input changed before normal action reservation")
            self._sources(rid, value)
            permits = [(name, row) for name, row in updates.items() if name.startswith("recovery/permits/")]
            if len(permits) != 1 or permits[0][1]["action"] != action.model_dump():
                raise StateConflict("Design owner reservation belongs to another responsibility")
            permit_key, permit = permits[0]
            expected = deepcopy(value["guards"])
            expected.update({name: deepcopy(row) for name, row in updates.items()
                             if any(name.startswith(prefix) for prefix in PREFIXES) or name in KEYS})
            expected[receipt] = deepcopy(receipt_value)
            producer = {"version": 1, "input": cursor["input"], "permit": permit_key, "decision": receipt,
                "decision_value": deepcopy(receipt_value),
                "afterimages": {name: row for name, row in expected.items() if name not in value["guards"]}}
            if self.store.checkpoint_get_db(db, rid, key + "/design-permission") is not None:
                raise StateConflict("Design permission already has an immutable producer")
            updated = {**cursor, "phase": "design_permission_reserved", "design_permission": permit_key,
                "design_failure": problem.model_dump(), "design_decision": receipt,
                "guard_extra": [*value["guard_extra"], receipt], "postimages": expected}
            return {key: updated, key + "/design-permission": producer}
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            await self.engine.recovery_policy.authorize(rid, problem, {"attempt": 1}, Path(ref.source),
                parse_plan(value["guards"]["plan"]) if value["guards"]["plan"] else None, action,
                operation=key + "/design-owner", controller_owned=True, candidates={"design": action}, publication=publish)
        return self.require_current(rid, key)

    async def submit_design(self, rid, key, *, consume_only=False):
        """The design role submits exact documents readonly; review is separate."""
        from .candidate_workspace import WorkspaceAccess, source_identity_scope

        initial = self.prepare_design_source(rid, key)
        if self.candidates.record(initial)["status"] == "INITIALIZED":
            self.candidates.precheck(initial)
        cursor = await self.authorize_design(rid, key)
        value = self.artifacts.json(cursor["input"])
        ref = self.prepare_design_source(rid, key)
        data = self.candidates.record(ref)
        permit_key = cursor["design_permission"]
        def start(db, updates):
            if (self.store.checkpoint_get_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, key + "/input") != {"version": 1, "input": cursor["input"]}
                    or self._guards(db, rid, cursor["guard_extra"]) != cursor["postimages"]):
                raise StateConflict("Design input changed before starting its scoped action")
            self._sources(rid, value)
            self.expected_state(db, rid, key, cursor, value)
            permission = self.store.checkpoint_get_db(db, rid, key + "/design-permission")
            if updates != {permit_key: {**cursor["postimages"][permit_key], "phase": "started"}}:
                raise StateConflict("Design owner cannot start another action")
            expected = {**cursor["postimages"], **deepcopy(updates)}
            return {key: {**cursor, "phase": "design_pending", "postimages": expected},
                key + "/design-start": {"version": 1, "input": cursor["input"], "permission": digest(permission),
                                        "updates": deepcopy(updates)}}
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            self.engine.recovery_policy.start(rid, permit_key, publication=start)
        cursor = self.require_current(rid, key)
        if self.candidates.record(ref)["status"] == "PRECHECKED":
            access = WorkspaceAccess(mode="read_only", purpose="protection_review", candidate=ref, input_seal=ref.seal)
            operation = "candidate-protection/" + ref.id + "/" + ref.seal["hash"]
            token = _design_dispatch.set((self, rid, key, ref, access, operation))
            try:
                await self.engine.authoring.review_protection(ref, self.protection_context(cursor))
            finally:
                _design_dispatch.reset(token)
            self.require_current(rid, key)
        documents = {path: {"entry": self.candidates.verify_seal(ref, ref.seal).entries[path],
                           "document": self.candidates.document(ref, path).model_dump()}
                     for path in value["proposed_design_bundle"]["documents"]}
        request = {"delivery_design_input": cursor["input"], "input_hash": cursor["input"]["hash"],
            "instruction": "Submit the exact current complete architecture documents readonly. "
                "Their incoming origin is a proposal, not approval. Request specific revisions if necessary; do not edit.",
            "old_design": value["old_design_bundle"], "current_design": {"candidate": ref.model_dump(), "documents": documents},
            "specification": value["guards"]["clarify"], "original_input": value["guards"]["capture"],
            "original_design": value["guards"]["design"],
            "original_review": value["guards"]["design/review-receipt"],
            "project": self.engine.contexts.build(Path(ref.source))}
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            operation = key + "/design-submission"
            access = WorkspaceAccess(mode="read_only", purpose="architecture_reassessment", candidate=ref, input_seal=ref.seal)
            normalized, schema = self.engine._prepare_invocation_context("design", request, DesignSubmission,
                Path(ref.source), rid, operation, access)
            cached = self.submission_receipt(rid, operation, ref, access, normalized, schema)
            if consume_only and cached is None:
                raise StateConflict("Completed design submission lost its original invocation")
            token = _design_dispatch.set((self, rid, key, ref, access, operation))
            try:
                result = (schema.model_validate(cached["result"]) if cached is not None else
                    await self.engine._invoke("design", request, DesignSubmission, Path(ref.source), rid,
                        operation, interactive_retry=False, workspace_access=access))
            finally:
                _design_dispatch.reset(token)
            saved = self.submission_receipt(rid, operation, ref, access, normalized, schema)
            if saved is None or saved["result"] != result.model_dump() or cached is not None and saved != cached:
                raise StateConflict("Design submission changed its exact completed invocation")
        self.require_current(rid, key)
        require_design_source(self.candidates, ref, self.candidates.record(ref))
        if result.input_hash != cursor["input"]["hash"]:
            raise StateConflict("Design submission describes another frozen input")
        return ref, result

    def protection_context(self, cursor):
        frozen = self.artifacts.json(cursor["input"])
        return {"specification": frozen["guards"]["clarify"], "delivery_design_input": cursor["input"],
                "scope": "Read-only design submission retains the exact merged source; no writer is permitted."}

    def submission_receipt(self, rid, operation, ref, access, request, schema):
        saved = self.invocation_receipt(rid, "design", operation, ref, access, request, schema)
        if saved is not None and schema.model_validate(saved["result"]).input_hash != request["input_hash"]:
            raise StateConflict("Design submission describes another frozen input")
        return saved

    def invocation_receipt(self, rid, stage, operation, ref, access, request, schema, *, correction_pending=False):
        """Consume only this operation's fully bound native/structured receipt."""
        from .providers import ProviderRouter
        saved = self.store.get(rid, "invocation/" + operation)
        if saved is None:
            return None
        cfg = self.engine.config.load()
        execution = self.engine.agent.execution_identity(stage) if isinstance(self.engine.agent, ProviderRouter) else None
        identities = self.engine.authority.invocation_identities(stage, request, schema, Path(ref.source), cfg,
            tree_hash(Path(ref.source)), execution, saved)
        try:
            raw = self.artifacts.json(saved["artifact"])
            schema.model_validate(raw)
            valid = (saved.get("identity") in identities and saved.get("result") == raw
                and saved.get("candidate_seal") == ref.seal and saved.get("workspace_access") == digest(access.model_dump())
                and saved.get("execution_provider", saved.get("provider", cfg.active_provider)) == cfg.active_provider)
            if stage in {"review", "verify"}:
                authority = self.engine.authority.receipt(rid, raw)
                valid = (valid and authority["operation"] == operation
                         and authority["basis"] == request["controller_review_basis"])
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict("Design invocation artifact or authority is missing or corrupt") from exc
        if not valid:
            raise StateConflict("Design invocation no longer matches its exact request/source/provider")
        if saved.get("cleanup_record"):
            self.engine.sandbox.confirm_record(saved["cleanup_record"])
        from .delivery_review_correction import review_operation
        if saved.get("recovered_from") and review_operation(stage, operation, access):
            self.final_review_transport(rid, operation, saved, ref, request, schema, require_completed=not correction_pending)
        else:
            self.invocation_transport(rid, operation, saved, stage=stage, request=request, schema=schema, workspace=Path(ref.source))
        return saved

    def final_review_transport(self, rid, operation, saved, ref, request, schema, *, require_completed=True):
        from .delivery_review_correction import corrected_receipt
        work = Path(ref.source)
        actual_operation, actual_request = operation, request
        if saved.get("recovered_from"):
            actual_operation, actual_request, _, _ = corrected_receipt(self.engine, rid, "verify", operation, request, schema,
                work, self.engine._final_review_access(ref), saved, require_completed=require_completed)
        return self.invocation_transport(rid, actual_operation, saved, stage="verify",
            request=actual_request, schema=schema, workspace=work)

    def invocation_transport(self, rid, operation, saved, *, stage=None, request=None, schema=None, workspace=None):
        """Consume the actual nested native completion, not just Engine's row."""
        from .providers import ProviderRouter
        native = isinstance(self.engine.agent, ProviderRouter)
        receipt = saved.get("provider_receipt")
        response = self.store.get(rid, "provider-result/" + operation)
        if receipt is None:
            if native or response is not None:
                raise StateConflict("Native review lost its original transport completion")
            return {"mode": "synthetic_shared_adapter", "provider_result": None}
        if (not isinstance(receipt, dict) or receipt.get("version") != 1
                or any(not isinstance(receipt.get(field), str) or not receipt[field]
                       for field in ("attempt", "identity", "cleanup_record"))
                or not isinstance(response, dict) or response.get("attempt") != receipt["attempt"]
                or response.get("artifact") != receipt.get("artifact") or receipt.get("artifact") != saved.get("artifact")):
            raise StateConflict("Review transport result or cleanup binding changed")
        if not native or stage is None or request is None or schema is None or workspace is None:
            raise StateConflict("Native review transport needs its exact original semantic invocation")
        # Router._call binds the semantic context before presentation/material
        # transformation, not the public view path or Engine's saved identity.
        config = self.engine.config.load()
        effective = self.engine.agent.effective(stage, config.active_provider)
        execution = digest(["selected-provider-v1", effective["provider"], effective["fingerprint"]])
        compatible = self.engine.authority.invocation_identities(stage, request, schema, Path(workspace),
            config, tree_hash(Path(workspace)), execution,
            {"identity": receipt["identity"], "result": saved["result"]})
        if receipt["identity"] not in compatible:
            raise StateConflict("Native review transport identity differs from its exact semantic request/schema/source/provider")
        if self.require_publication_artifact(receipt["artifact"]) != saved["result"]:
            raise StateConflict("Review transport response artifact changed")
        self.engine.sandbox.confirm_record(receipt["cleanup_record"])
        return {"mode": "native_transport", "receipt": receipt, "provider_result": response}

    def changes(self, value):
        old, new = value["old_design_bundle"]["documents"], value["proposed_design_bundle"]["documents"]
        result = []
        for path in sorted(old.keys() | new.keys()):
            before, after = old.get(path), new.get(path)
            def identity(row):
                return {name: row["entry"].get(name) for name in ("kind", "hash", "mode")} if row else None
            if identity(before) != identity(after):
                result.append({"id": digest([path, identity(before), identity(after)]), "path": path,
                               "before": before, "after": after})
        return result

    def design_review_context(self, cursor, ref, metadata):
        value = self.artifacts.json(cursor["input"])
        context = {"specification": value["guards"]["clarify"], "design": metadata.model_dump(),
            "delivery_design_transition": {"input_hash": cursor["input"]["hash"], "changes": self.changes(value),
                "previous_design": value["guards"]["design"],
                "previous_review": value["guards"]["design/review-receipt"]},
            "instruction": "Review the COMPLETE architecture and prior commitments, including prose outside "
                "technical_choices. Cover every change and old choice. Uncertainty cannot be approved. "
                "This review cannot replace user product choices or human prototype approval."}
        return context

    async def review_design(self, rid, key, *, consume_only=False):
        """Normal independent design review, with additional transition coverage."""
        from .candidate_workspace import WorkspaceAccess, source_identity_scope
        ref, proposal = await self.submit_design(rid, key, consume_only=consume_only)
        if proposal.disposition != "submit_existing" or proposal.questions:
            raise StateConflict("Retained design proposal requires its scoped revision/question continuation")
        cursor = self.require_current(rid, key)
        value = self.artifacts.json(cursor["input"])
        data = self.candidates.record(ref)
        documents = [self.candidates.document(ref, path).model_dump()
                     for path in value["proposed_design_bundle"]["documents"]]
        metadata = DocumentMetadata(output_protocol="workspace-files-v1", summary=proposal.summary, document_refs=documents)
        catalog = self.changes(value)
        if not catalog:
            raise StateConflict("Design owner reentry has no changed architecture input")
        if "docs/aa2/design.md" not in value["proposed_design_bundle"]["documents"]:
            raise StateConflict("Design cannot accept a document set missing its entry document")
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            context = self.design_review_context(cursor, ref, metadata)
            operation = key + "/design-review"
            access = WorkspaceAccess(mode="read_only", purpose="design_review", candidate=ref, input_seal=ref.seal)
            request = self.engine._design_review_context(ref, metadata, context)
            normalized, schema = self.engine._prepare_invocation_context("review", request, DesignReassessmentReview,
                Path(ref.source), rid, operation, access)
            cached = self.invocation_receipt(rid, "review", operation, ref, access, normalized, schema)
            if consume_only and cached is None:
                raise StateConflict("Completed design review lost its original invocation")
            token = _design_dispatch.set((self, rid, key, ref, access, operation))
            try:
                raw = (schema.model_validate(cached["result"]) if cached is not None else
                    await self.engine._independent_design_review(rid, ref, metadata, context,
                        operation, schema=DesignReassessmentReview))
            finally:
                _design_dispatch.reset(token)
            invocation = self.invocation_receipt(rid, "review", operation, ref, access, normalized, schema)
            if (invocation is None or invocation["result"] != raw.model_dump()
                    or cached is not None and invocation != cached):
                raise StateConflict("Design review changed its exact completed invocation")
        review = DesignReassessmentReview.model_validate(raw.model_dump())
        self.require_current(rid, key)
        require_design_source(self.candidates, ref, self.candidates.record(ref))
        assessment = review.transition
        if (assessment.input_hash != cursor["input"]["hash"]
                or {row.change_id for row in assessment.changes} != {row["id"] for row in catalog}
                or len(assessment.changes) != len(catalog)):
            raise StateConflict("Design review lacks exact transition/change coverage")
        prior = (value["guards"]["design/review-receipt"] or {}).get("review", {}).get("authority", {})
        prior_choices = prior.get("technical_choices", [])
        if (len(assessment.previous_choices) != len(prior_choices)
                or {row.choice_id for row in assessment.previous_choices} != {row["id"] for row in prior_choices}):
            raise StateConflict("Design review omitted a prior technical choice")
        by_id = {row["id"]: row for row in catalog}
        for row in assessment.changes:
            for side, quote in (("before", row.previous_quote), ("after", row.current_quote)):
                document = by_id[row.change_id][side]
                body = self.artifacts.bytes(document["document"]["object"]).decode("utf-8") if document else ""
                if (document is not None and (not quote or quote not in body)) or (document is None and quote):
                    raise StateConflict("Design transition quote does not match its exact sealed document")
        if review.approved and (not assessment.all_commitments_reviewed
                or any(row.status == "unverified" for row in [*assessment.changes, *assessment.previous_choices])):
            raise StateConflict("Unresolved design commitments cannot be approved")
        return ref, metadata, review

    async def accept_design_candidate(self, rid, key):
        """Accept D normally; global design adoption still waits for Git publication."""
        ref, metadata, review = await self.review_design(rid, key)
        if not review.approved:
            raise StateConflict("Rejected design review remains retained for scoped recovery")
        cursor = self.require_current(rid, key)
        operation = key + "/design-review"
        invocation = self.require_design_invocation(rid, key, ref, metadata, review, cursor)
        authority = self.engine.authority.receipt(rid, review.model_dump())
        authority_key = "authority/reviews/" + digest(review.model_dump())
        if authority["operation"] != operation or authority.get("owned_candidate") != metadata.model_dump():
            raise StateConflict("Design acceptance lost its exact independent review candidate/operation")
        def publisher(previous):
            def publish(current_ref, after, receipt):
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if (self.require_current_db(db, rid, key) != cursor
                            or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != previous
                            or self.store.checkpoint_get_db(db, rid, "invocation/" + operation) != invocation
                            or self.store.checkpoint_get_db(db, rid, authority_key) != authority):
                        raise StateConflict("Design source or reviewed evidence changed before acceptance")
                    if self.artifacts.json(invocation["artifact"]) != review.model_dump():
                        raise StateConflict("Design review artifact changed before acceptance")
                    require_design_source(self.candidates, current_ref, previous)
                    self.require_protection_evidence(db, rid, key, current_ref, previous)
                    self.require_design_gate(db, rid, key, current_ref, after, metadata, review, invocation)
                    self.store._put(db, rid, "workspace-candidate/" + current_ref.id, after)
            return publish
        data = self.candidates.record(ref)
        if not data.get("acceptance"):
            if not data.get("gates", {}).get("design_review"):
                self.candidates.retain_gate(ref, "design_review", [invocation["artifact"]], passed=True,
                    publication=publisher(data))
                data = self.candidates.record(ref)
        # The ordinary acceptance validator also reconstructs the exact receipt
        # on completed replay; the cursor alone cannot certify its metadata/gates.
        self.candidates.accept(ref, metadata.model_dump(), publication=publisher(data))
        accepted = self.candidates.record(ref)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.require_current_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != accepted
                    or self.store.checkpoint_get_db(db, rid, "invocation/" + operation) != invocation
                    or self.store.checkpoint_get_db(db, rid, authority_key) != authority):
                raise StateConflict("Completed design acceptance lost its exact owner or review")
            self.require_accepted_design(db, rid, key, ref, accepted, metadata, review, invocation)
        return ref, metadata, review, accepted["acceptance"]

    def require_accepted_design(self, db, rid, key, ref, data, metadata, review, invocation):
        """Read-only terminal consumer proof; no review or command is repeated."""
        from .candidate_workspace import AcceptanceReceipt
        require_design_source(self.candidates, ref, data)
        receipt = self.artifacts.json(data["acceptance"])
        expected = AcceptanceReceipt(candidate=ref.id, seal=ref.seal, spec_hash=digest(data["spec"]),
            metadata=receipt["metadata"], gates=data["gates"], contracts=data["spec"]["contracts"]).model_dump()
        if (data["status"] not in {"ACCEPTED", "COMMITTED", "INTEGRATED"} or receipt != expected
                or self.artifacts.json(receipt["metadata"]) != metadata.model_dump()):
            raise StateConflict("Completed design acceptance differs from its exact metadata/gates")
        self.require_design_gate(db, rid, key, ref, data, metadata, review, invocation)
        self.require_protection_evidence(db, rid, key, ref, data)

    def require_design_invocation(self, rid, key, ref, metadata, review, cursor):
        from .candidate_workspace import WorkspaceAccess, source_identity_scope
        data = self.candidates.record(ref)
        operation = key + "/design-review"
        access = WorkspaceAccess(mode="read_only", purpose="design_review", candidate=ref, input_seal=ref.seal)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            context = self.design_review_context(cursor, ref, metadata)
            request = self.engine._design_review_context(ref, metadata, context)
            prepared, schema = self.engine._prepare_invocation_context("review", request, DesignReassessmentReview,
                Path(ref.source), rid, operation, access)
            invocation = self.invocation_receipt(rid, "review", operation, ref, access, prepared, schema)
        if not invocation or invocation["result"] != review.model_dump():
            raise StateConflict("Design acceptance lost the fully verified independent invocation")
        return invocation

    def require_design_gate(self, db, rid, key, ref, data, metadata, review, invocation):
        cursor = self.store.checkpoint_get_db(db, rid, key)
        if (self.require_design_invocation(rid, key, ref, metadata, review, cursor) != invocation
                or self.store.checkpoint_get_db(db, rid, "invocation/" + key + "/design-review") != invocation):
            raise StateConflict("Design review invocation changed before gate consumption")
        gate = self.artifacts.json(data["gates"]["design_review"])
        if gate != {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": "design_review",
                    "passed": True, "evidence": [invocation["artifact"]], "spec_hash": digest(data["spec"])}:
            raise StateConflict("Design gate does not bind this exact independent review evidence")

    def require_protection_evidence(self, db, rid, key, ref, data, *, context=None):
        from .authoring import protection_context
        from .candidate_workspace import source_identity_scope
        precheck = self.artifacts.json(data["precheck"])
        if precheck["protected_paths"]:
            cursor = self.store.checkpoint_get_db(db, rid, key)
            request = protection_context(ref, self.protection_context(cursor) if context is None else context,
                self.candidates.verify_seal(ref, ref.seal), data["precheck"])
            operation = "candidate-protection/" + ref.id + "/" + ref.seal["hash"]
            saved = self.store.checkpoint_get_db(db, rid, "invocation/" + operation)
            proof = self.require_publication_artifact(data["gates"]["protection"])
            if (not saved or data.get("protection_observation") != data["gates"]["protection"]
                    or data.get("protection_request") != digest(request)
                    or proof != {"version": 1, "candidate": ref.id, "seal": ref.seal,
                        "request": digest(request), "operation": operation, "invocation": saved, "approved": True}
                    or self.require_publication_artifact(saved["artifact"]) != saved["result"]):
                raise StateConflict("Completed design acceptance lost its actual protection producer")
            with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                authority = self.engine.authoring.agent.require_protection_invocation(ref, request, ReviewResult, saved)
            if self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(saved["result"])) != authority:
                raise StateConflict("Completed design protection authority changed")

    async def commit_design_candidate(self, rid, key):
        """Ordinary private-index Git acceptance, without global design adoption."""
        from .candidate_workspace import directory_identity
        from .workspace import CandidateGit
        ref, metadata, review, acceptance = await self.accept_design_candidate(rid, key)
        cursor = self.require_current(rid, key)
        operation = key + "/design-review"
        invocation = self.require_design_invocation(rid, key, ref, metadata, review, cursor)
        authority = self.engine.authority.receipt(rid, review.model_dump())
        git_key = key + "/design-git"
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / rid / ref.id)
        message = "aa2: accepted delivery architecture"
        repository = {"path": str(controller.git_dir), "identity": directory_identity(controller.git_dir)}
        control = {"path": str(controller.control), "identity": directory_identity(controller.control),
                   "index": str(controller.index)}
        def require_inputs(db):
            if (self.require_current_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, "invocation/" + operation) != invocation
                    or self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(review.model_dump())) != authority
                    or repository["identity"] != directory_identity(controller.git_dir)
                    or control["identity"] != directory_identity(controller.control)):
                raise StateConflict("Design private commit lost its exact owner/repository/review")
            data = self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id)
            self.require_accepted_design(db, rid, key, ref, data, metadata, review, invocation)
            return data
        original = self.store.get(rid, git_key)
        if original is None:
            before = self.candidates.record(ref)
            if before["status"] != "ACCEPTED" or before.get("commit_intent") or before.get("commit"):
                raise StateConflict("Design commit cannot invent a journal for an existing Git result")
            frozen = {"version": 1, "input": cursor["input"], "before": before,
                "repository": repository, "control": control, "message": message,
                "invocation": invocation, "authority": authority}
            input_ref = self.artifacts.put(frozen, "delivery_design_git_input")
        else:
            input_ref = self.store.get(rid, key + "/design-git-input")
            frozen = self.artifacts.json(input_ref)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            before = require_inputs(db)
            if self.store.checkpoint_get_db(db, rid, git_key) != original:
                raise StateConflict("Design Git reservation changed before publication")
            if original is None:
                if before != frozen["before"]:
                    raise StateConflict("Design Git input changed after artifact capture")
                if self.store.checkpoint_get_db(db, rid, key + "/design-git-input") is not None:
                    raise StateConflict("Design commit lost its original reserved journal")
                record = {"version": 1, "phase": "reserved", "input": input_ref}
                self.store._put(db, rid, key + "/design-git-input", input_ref)
                self.store._put(db, rid, git_key, record)
        def expected(db, journal):
            if (journal.get("input") != input_ref or self.store.checkpoint_get_db(db, rid, key + "/design-git-input") != input_ref
                    or self.artifacts.json(input_ref) != frozen or frozen.get("input") != cursor["input"]
                    or frozen.get("repository") != repository or frozen.get("control") != control
                    or frozen.get("message") != message or frozen.get("invocation") != invocation
                    or frozen.get("authority") != authority):
                raise StateConflict("Design Git journal changed its immutable accepted input")
            data = deepcopy(frozen["before"])
            if journal == {"version": 1, "phase": "reserved", "input": input_ref}:
                return data
            if journal.get("phase") not in {"intent", "committed"}:
                raise StateConflict("Design Git outcome is unknown; preserve it without replay")
            producer = self.store.checkpoint_get_db(db, rid, key + "/design-git-intent")
            intent = journal.get("intent")
            if (journal.get("intent_receipt") != producer or self.artifacts.json(producer) != {
                    "version": 1, "input": input_ref, "intent": intent}
                    or set(intent) != {"version", "seal", "acceptance", "tree", "parents", "message", "date", "ref", "before"}
                    or intent["version"] != 1 or intent["seal"] != ref.seal or intent["acceptance"] != acceptance
                    or intent["parents"] != self.design_commit_parents(rid, key, ref, data)
                    or intent["message"] != message + "\n" or intent["before"] != ""
                    or intent["ref"] != f"refs/aa2/{rid}/candidates/{ref.id}"):
                raise StateConflict("Design Git fixed intent lost its exact source/parents/producer")
            shape = {"version": 1, "phase": journal["phase"], "input": input_ref,
                     "intent": intent, "intent_receipt": producer}
            data["commit_intent"] = intent
            controller.require_tree(intent["tree"], data["baseline"], self.candidates.verify_seal(ref, ref.seal), self.artifacts)
            controller.require_checkout_bytes(intent["tree"], self.candidates.verify_seal(ref, ref.seal))
            if journal["phase"] == "committed":
                commit = journal.get("commit")
                shape["commit"] = commit
                controller.require_commit(intent, commit)
                if controller.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip() != commit:
                    raise StateConflict("Design private ref differs from its completed commit")
                data.update(status="COMMITTED", commit=commit)
            if journal != shape:
                raise StateConflict("Design Git journal has an unrelated postimage")
            return data
        def publish(current_ref, after):
            original = self.store.get(rid, git_key)
            receipt = (self.artifacts.put({"version": 1, "input": input_ref, "intent": after.get("commit_intent")},
                       "candidate_commit_intent") if original["phase"] == "reserved" else None)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (current_ref != ref or self.store.checkpoint_get_db(db, rid, git_key) != original
                        or require_inputs(db) != expected(db, original)):
                    raise StateConflict("Design Git candidate or journal changed before publication")
                if original["phase"] == "reserved":
                    intent = after.get("commit_intent")
                    if self.store.checkpoint_get_db(db, rid, key + "/design-git-intent") is not None:
                        raise StateConflict("Design Git already has a fixed intent")
                    self.store._put(db, rid, key + "/design-git-intent", receipt)
                    updated = {**original, "phase": "intent", "intent": intent, "intent_receipt": receipt}
                elif original["phase"] == "intent":
                    updated = {**original, "phase": "committed", "commit": after.get("commit")}
                else:
                    raise StateConflict("Completed design Git publication cannot be replaced")
                if after != expected(db, updated):
                    raise StateConflict("Design Git attempted an unrelated candidate afterimage")
                self.store._put(db, rid, git_key, updated)
                self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
        def before_git(current_ref, data, *args):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                journal = self.store.checkpoint_get_db(db, rid, git_key)
                if current_ref != ref or require_inputs(db) != data or data != expected(db, journal):
                    raise StateConflict("Design source or intent changed before private Git")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = self.store.checkpoint_get_db(db, rid, git_key)
            data = require_inputs(db)
            if data != expected(db, record):
                raise StateConflict("Design Git candidate changed from its owned journal")
            if record["phase"] == "committed":
                return ref, metadata, review, acceptance, record["commit"]
        if record["phase"] == "intent":
            # A known ref/object proves Git finished before Store publication.
            commit = controller.run("for-each-ref", "--format=%(objectname)", record["intent"]["ref"]).decode().strip()
            if commit:
                controller.require_commit(record["intent"], commit)
                publish(ref, {**data, "status": "COMMITTED", "commit": commit})
                return ref, metadata, review, acceptance, commit
        commit = self.engine.workspaces.accept_candidate(self.candidates, ref, acceptance, message,
            publication=publish, before_tree=before_git, before_commit=before_git)
        return ref, metadata, review, acceptance, commit

    def design_commit_parents(self, rid, key, ref, data):
        require_design_source(self.candidates, ref, data)
        frozen = self.artifacts.json(self.store.get(rid, key)["input"])
        parent = self.candidates.record(CandidateRef.model_validate(frozen["pending"]["parent"]))
        return [frozen["journal"]["incoming"], parent["commit"]]

    async def commit_plan_candidate(self, rid, key):
        """Ordinary private-index Git acceptance, without global plan activation."""
        from .candidate_workspace import directory_identity
        from .workspace import CandidateGit
        ref, metadata, acceptance, approved = await self.accept_plan_metadata(rid, key)
        review = approved["review"]
        cursor = self.require_current(rid, key)
        operation = approved["authority"]["operation"]
        invocation = approved["invocation"]
        authority = approved["authority"]
        git_key = key + "/plan-git"
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / rid / ref.id)
        message = "aa2: accepted design-impact plan amendment"
        repository = {"path": str(controller.git_dir), "identity": directory_identity(controller.git_dir)}
        control = {"path": str(controller.control), "identity": directory_identity(controller.control),
                   "index": str(controller.index)}
        def require_inputs(db):
            if (self.require_current_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, "invocation/" + operation) != invocation
                    or self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(review)) != authority
                    or repository["identity"] != directory_identity(controller.git_dir)
                    or control["identity"] != directory_identity(controller.control)):
                raise StateConflict("Plan private commit lost its exact owner/repository/review")
            data = self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id)
            self.require_plan_acceptance(db, rid, key, ref, data, approved)
            return data
        original = self.store.get(rid, git_key)
        if original is None:
            before = self.candidates.record(ref)
            if before["status"] != "ACCEPTED" or before.get("commit_intent") or before.get("commit"):
                raise StateConflict("Plan commit cannot invent a journal for an existing Git result")
            frozen = {"version": 1, "input": cursor["input"], "before": before,
                "repository": repository, "control": control, "message": message,
                "invocation": invocation, "authority": authority}
            input_ref = self.artifacts.put(frozen, "delivery_design_plan_git_input")
        else:
            input_ref = self.store.get(rid, key + "/plan-git-input")
            frozen = self.artifacts.json(input_ref)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            before = require_inputs(db)
            if self.store.checkpoint_get_db(db, rid, git_key) != original:
                raise StateConflict("Plan Git reservation changed before publication")
            if original is None:
                if before != frozen["before"]:
                    raise StateConflict("Plan Git input changed after artifact capture")
                if self.store.checkpoint_get_db(db, rid, key + "/plan-git-input") is not None:
                    raise StateConflict("Plan commit lost its original reserved journal")
                record = {"version": 1, "phase": "reserved", "input": input_ref}
                self.store._put(db, rid, key + "/plan-git-input", input_ref)
                self.store._put(db, rid, git_key, record)
        def expected(db, journal):
            if (journal.get("input") != input_ref or self.store.checkpoint_get_db(db, rid, key + "/plan-git-input") != input_ref
                    or self.artifacts.json(input_ref) != frozen or frozen.get("input") != cursor["input"]
                    or frozen.get("repository") != repository or frozen.get("control") != control
                    or frozen.get("message") != message or frozen.get("invocation") != invocation
                    or frozen.get("authority") != authority):
                raise StateConflict("Plan Git journal changed its immutable accepted input")
            data = deepcopy(frozen["before"])
            if journal == {"version": 1, "phase": "reserved", "input": input_ref}:
                return data
            if journal.get("phase") not in {"intent", "committed"}:
                raise StateConflict("Plan Git outcome is unknown; preserve it without replay")
            producer = self.store.checkpoint_get_db(db, rid, key + "/plan-git-intent")
            intent = journal.get("intent")
            if (journal.get("intent_receipt") != producer or self.artifacts.json(producer) != {
                    "version": 1, "input": input_ref, "intent": intent}
                    or set(intent) != {"version", "seal", "acceptance", "tree", "parents", "message", "date", "ref", "before"}
                    or intent["version"] != 1 or intent["seal"] != ref.seal or intent["acceptance"] != acceptance
                    or intent["parents"] != [data["baseline"]["commit"]]
                    or intent["message"] != message + "\n" or intent["before"] != ""
                    or intent["ref"] != f"refs/aa2/{rid}/candidates/{ref.id}"):
                raise StateConflict("Plan Git fixed intent lost its exact source/parents/producer")
            shape = {"version": 1, "phase": journal["phase"], "input": input_ref,
                     "intent": intent, "intent_receipt": producer}
            data["commit_intent"] = intent
            controller.require_tree(intent["tree"], data["baseline"], self.candidates.verify_seal(ref, ref.seal), self.artifacts)
            controller.require_checkout_bytes(intent["tree"], self.candidates.verify_seal(ref, ref.seal))
            if journal["phase"] == "committed":
                commit = journal.get("commit")
                shape["commit"] = commit
                controller.require_commit(intent, commit)
                if controller.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip() != commit:
                    raise StateConflict("Plan private ref differs from its completed commit")
                data.update(status="COMMITTED", commit=commit)
            if journal != shape:
                raise StateConflict("Plan Git journal has an unrelated postimage")
            return data
        def publish(current_ref, after):
            original = self.store.get(rid, git_key)
            receipt = (self.artifacts.put({"version": 1, "input": input_ref, "intent": after.get("commit_intent")},
                       "candidate_commit_intent") if original["phase"] == "reserved" else None)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (current_ref != ref or self.store.checkpoint_get_db(db, rid, git_key) != original
                        or require_inputs(db) != expected(db, original)):
                    raise StateConflict("Plan Git candidate or journal changed before publication")
                if original["phase"] == "reserved":
                    intent = after.get("commit_intent")
                    if self.store.checkpoint_get_db(db, rid, key + "/plan-git-intent") is not None:
                        raise StateConflict("Plan Git already has a fixed intent")
                    self.store._put(db, rid, key + "/plan-git-intent", receipt)
                    updated = {**original, "phase": "intent", "intent": intent, "intent_receipt": receipt}
                elif original["phase"] == "intent":
                    updated = {**original, "phase": "committed", "commit": after.get("commit")}
                else:
                    raise StateConflict("Completed design Git publication cannot be replaced")
                if after != expected(db, updated):
                    raise StateConflict("Plan Git attempted an unrelated candidate afterimage")
                self.store._put(db, rid, git_key, updated)
                self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
        def before_git(current_ref, data, *args):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                journal = self.store.checkpoint_get_db(db, rid, git_key)
                if current_ref != ref or require_inputs(db) != data or data != expected(db, journal):
                    raise StateConflict("Plan source or intent changed before private Git")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = self.store.checkpoint_get_db(db, rid, git_key)
            data = require_inputs(db)
            if data != expected(db, record):
                raise StateConflict("Plan Git candidate changed from its owned journal")
            if record["phase"] == "committed":
                return ref, metadata, acceptance, record["commit"], review
        if record["phase"] == "intent":
            # A known ref/object proves Git finished before Store publication.
            commit = controller.run("for-each-ref", "--format=%(objectname)", record["intent"]["ref"]).decode().strip()
            if commit:
                controller.require_commit(record["intent"], commit)
                publish(ref, {**data, "status": "COMMITTED", "commit": commit})
                return ref, metadata, acceptance, commit, review
        commit = self.engine.workspaces.accept_candidate(self.candidates, ref, acceptance, message,
            publication=publish, before_tree=before_git, before_commit=before_git)
        return ref, metadata, acceptance, commit, review

    async def prepare_plan_activation(self, rid, key):
        """Prepare the real normal journal; this receipt alone cannot activate it."""
        from .evidence_admission import admission_record
        from .models import parse_plan
        from .plan_candidates import PlanCandidates
        from .plan_proposals import DesignPlanReview
        from .safe_files import read_regular
        ref, plan, acceptance, commit, _ = await self.commit_plan_candidate(rid, key)
        pointer = self.store.get(rid, key + "/plan-review")
        record = self.require_publication_artifact(pointer)
        review = DesignPlanReview.model_validate(record["review"])
        identity = record["authority"]["operation"].removeprefix("recovery/patch-review/")
        reservation = PlanCandidates.key(identity)
        pending = self.store.get(rid, reservation)
        previous = parse_plan(record["context"]["previous_plan"])
        from .plan_revision import parse_plan_patch
        patch = parse_plan_patch(record["patch"])
        if patch.timing_corrections or patch.contract_corrections or previous.mode == "verification_only":
            raise StateConflict("Design-plan correction/coverage activation requires its exact existing specialized proof")
        impact = record["controller_impact"]
        work = Path(pending["integration"])
        document = work / "docs/aa2/plan.md"
        snapshots = {}
        for task_id in impact["affected"]:
            saved = self.store.get(rid, "develop/task/" + task_id)
            if saved and (saved.get("output_protocol") == "workspace-files-v1"
                    or task_id not in self.store.get(rid, "develop/done", [])):
                snapshot, _ = PlanCandidates(self.engine).snapshot_task(rid, task_id, saved)
                snapshots[task_id] = snapshot
        journal = {"version": 1, "phase": "prepared", "base_revision": pending["context"]["base_revision"],
            "previous_plan": previous.model_dump(), "plan": plan.model_dump(), "patch": record["patch"],
            "review": record["review"], "affected": impact["affected"], "reopen": impact["repair"],
            "reason": patch.reason, "snapshots": snapshots,
            "source_hash": pending["source_hash"], "base_commit": pending["base_commit"],
            "document_preimage": {"path": "docs/aa2/plan.md", "before": digest(read_regular(document, 4 * 1024 * 1024)),
                                  "mode": document.stat().st_mode & 0o7777},
            "proposal_materialization": record["materialization"],
            "materialized_candidate": record["context"]["plan_materialized_candidate"],
            "evidence_admission": admission_record(plan, review, record["context"], previous=previous, patch=patch,
                affected=impact["affected"], reopen=impact["repair"]),
            "output_protocol": "workspace-files-v1", "candidate": ref.model_dump(),
            "candidate_source_hash": PlanCandidates(self.engine).source_hash(pending),
            "candidate_commit": commit, "candidate_acceptance": acceptance,
            "candidate_reservation": reservation, "integration": str(work),
            "delivery_design_reentry": key, "delivery_design_plan_review": pointer}
        value = {"version": 1, "journal_id": identity, "journal": journal, "review": pointer,
                 "input": self.store.get(rid, key + "/plan-input"), "controller_impact": impact,
                 "git": self.store.get(rid, key + "/plan-git")}
        result = self.artifacts.put(value, "delivery_design_plan_activation_input")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_plan_acceptance(db, rid, key, ref, self.candidates.record(ref), record)
            if (self.store.checkpoint_get_db(db, rid, key + "/plan-review") != pointer
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-input") != value["input"]
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-git") != value["git"]
                    or self.require_publication_artifact(result) != value):
                raise StateConflict("Design-plan activation input changed before reservation")
            def get(name, default=None):
                return (self.store._submitted_answers(db, rid) if name == "authority/submitted-answers"
                    else self.store.checkpoint_get_db(db, rid, name, default))
            self.validate_plan_activation_journal(rid, value, get)
            existing = self.store.checkpoint_get_db(db, rid, key + "/plan-activation-input")
            if existing not in (None, result):
                raise StateConflict("Design-plan activation cannot refresh its original journal")
            self.store._put(db, rid, key + "/plan-activation-input", result)
        return value

    def validate_plan_activation_journal(self, rid, value, get):
        from .contract_corrections import validate_contract_journal
        from .evidence_admission import validate_admission_journal
        from .plan_candidates import validate_candidate_journal
        from .plan_proposals import validate_materialization
        from .plan_revision import require_original_patch_approval, validate_timing_journal
        from .review_authority import validate_journal_authority
        journal = value["journal"]
        require_original_patch_approval(journal)
        validate_candidate_journal(self.store, rid, journal, get)
        validate_materialization(journal, get, self.store.root, value["journal_id"])
        validate_timing_journal(journal)
        validate_contract_journal(journal, get)
        validate_journal_authority(journal, get)
        validate_admission_journal(journal, get, shared_browsers=self.engine.config.load().shared_cache.enabled,
                                   design_impact=value["controller_impact"])

    async def activate_plan(self, rid, key):
        """Run the ordinary activation CAS, retaining its exact controlled afterimage."""
        existing = self.store.get(rid, key + "/plan-activation")
        if existing is not None:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.require_current_db(db, rid, key)
                self.require_plan_activation_result(db, rid, key, existing)
                return existing["journal"]
        value = await self.prepare_plan_activation(rid, key)
        pointer = self.store.get(rid, key + "/plan-activation-input")
        journal_key = "plan_revision/journal/" + value["journal_id"]
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_plan_activation_input(db, rid, key, pointer, value)
            previous = self.store.checkpoint_get_db(db, rid, journal_key)
            if previous not in (None, value["journal"]):
                raise StateConflict("Plan activation journal already has another retained operation")
            self.store._put(db, rid, journal_key, value["journal"])
        scope = {"service": self, "run": rid, "key": key, "input": pointer, "value": value}
        token = _plan_activation_dispatch.set(scope)
        try:
            self.store.activate_plan_patch(rid, value["journal_id"])
        finally:
            _plan_activation_dispatch.reset(token)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_current_db(db, rid, key)
            result = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
            self.require_plan_activation_result(db, rid, key, result)
            return result["journal"]

    def require_plan_activation_input(self, db, rid, key, pointer, value):
        if (self.store.checkpoint_get_db(db, rid, key + "/plan-activation-input") != pointer
                or self.require_publication_artifact(pointer) != value
                or value["journal"]["delivery_design_reentry"] != key
                or self.store.checkpoint_get_db(db, rid, key + "/plan-review") != value["review"]
                or self.store.checkpoint_get_db(db, rid, key + "/plan-input") != value["input"]
                or self.store.checkpoint_get_db(db, rid, key + "/plan-git") != value["git"]):
            raise StateConflict("Plan activation lost its exact independent prepared input")
        record = self.require_publication_artifact(value["review"])
        ref = CandidateRef.model_validate(value["journal"]["candidate"])
        data = self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id)
        self.require_plan_acceptance(db, rid, key, ref, data, record)
        if (value["controller_impact"] != record["controller_impact"]
                or data.get("commit") != value["journal"]["candidate_commit"]
                or value["journal"]["review"] != record["review"]
                or value["journal"]["plan"] != record["plan"]):
            raise StateConflict("Plan activation cannot replace its independent review/commit/impact")
        self.require_plan_activation_git(rid, ref, data, value["git"])
        return ref, data, record

    def require_plan_activation_git(self, rid, ref, data, journal):
        from .candidate_workspace import directory_identity
        from .workspace import CandidateGit
        controller = CandidateGit(self.engine.project, Path(ref.source), self.store.root / "candidate-control" / rid / ref.id)
        key = data["spec"]["contracts"]["delivery_plan_reentry"]
        pointer = self.store.get(rid, key + "/plan-git-input")
        original = self.require_publication_artifact(pointer)
        intent = journal["intent"]
        if (journal.get("phase") != "committed" or journal.get("input") != pointer
                or journal.get("commit") != data.get("commit") or data.get("commit_intent") != intent
                or original["repository"] != {"path": str(controller.git_dir), "identity": directory_identity(controller.git_dir)}
                or original["control"] != {"path": str(controller.control), "identity": directory_identity(controller.control), "index": str(controller.index)}
                or self.store.get(rid, key + "/plan-git-intent") != journal["intent_receipt"]
                or self.require_publication_artifact(journal["intent_receipt"]) != {"version": 1, "input": pointer, "intent": intent}
                or {**original["before"], "status": "COMMITTED", "commit": data["commit"], "commit_intent": intent} != data):
            raise StateConflict("Plan activation lost its exact fixed Git input/intent/source")
        seal = self.candidates.verify_seal(ref, ref.seal)
        controller.require_tree(intent["tree"], data["baseline"], seal, self.artifacts)
        controller.require_checkout_bytes(intent["tree"], seal)
        controller.require_commit(intent, data["commit"])
        if controller.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip() != data["commit"]:
            raise StateConflict("Plan activation private ref changed")

    def require_plan_activation_result(self, db, rid, key, result):
        if (not result or result.get("version") != 1
                or self.store.checkpoint_get_db(db, rid, key + "/plan-activation") != result
                or self.store.checkpoint_get_db(db, rid, key + "/plan-activation-input") != result["input"]):
            raise StateConflict("Plan activation lost its immutable completion producer")
        value = self.require_publication_artifact(result["input"])
        expected, extra = self.plan_activation_expected(db, rid, key, result)
        if (result["journal"] != {**value["journal"], "phase": "activated"}
                or self.store.checkpoint_get_db(db, rid, result["journal_key"]) != expected[result["journal_key"]]
                or self._guards(db, rid, extra) != expected):
            raise StateConflict("Plan activation completion has an unexplained consumer/budget afterimage")
        for pointer in result["objects"]:
            self.require_publication_bytes(pointer)
        ref = CandidateRef.model_validate(value["journal"]["candidate"])
        data = result["after"]["workspace-candidate/" + ref.id]
        self.require_plan_activation_git(rid, ref, data, value["git"])
        return value

    def plan_activation_expected(self, db, rid, key, result):
        expected, extra = deepcopy(result["after"]), list(result["extra"])
        producer = self.store.checkpoint_get_db(db, rid, key + "/plan-handoff-input")
        if producer is None:
            return self.with_final_progress_expected(db, rid, key, expected, extra)
        saved = self.require_publication_artifact(producer)
        ref = CandidateRef.model_validate(result["journal"]["candidate"])
        name = "workspace-candidate/" + ref.id
        before = result["after"][name]
        intent = saved.get("intent")
        current = self.store.checkpoint_get_db(db, rid, name)
        pending = {**before, "handoff_intent": intent}
        completed = {**pending, "status": "INTEGRATED", "handoff_receipt": {**intent, "status": "completed"}}
        published = self.store.checkpoint_get_db(db, rid, key + "/plan-publication")
        if (saved.get("version") != 1 or saved.get("activation") != digest(result)
                or saved.get("before") != before or saved.get("journal") != result["journal"]
                or intent != self.plan_handoff_intent(result["journal"], before)
                or current not in (before, pending, completed)):
            raise StateConflict("Plan handoff changed its immutable activation/source/intent")
        if published is not None and current != completed:
            raise StateConflict("Published plan cannot downgrade its completed handoff source")
        expected[name] = current
        expected[key + "/plan-handoff-input"] = producer
        extra.append(key + "/plan-handoff-input")
        if "candidate_plan_before" not in saved or "candidate_plan_wire" not in saved:
            raise StateConflict("Plan handoff lacks its original consumer preimage; do not refresh it")
        expected["candidate/plan"] = saved["candidate_plan_before"]
        extra.append("candidate/plan")
        if published is not None:
            updates = self.plan_publication_updates(db, rid, key, result)
            history = {"version": 1, "input": producer, "candidate_plan": saved["candidate_plan_before"],
                       "candidate_plan_wire": saved["candidate_plan_wire"]}
            if (published != {"version": 1, "input": producer, "activation": digest(result), "updates": updates, "history": history}
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-publication-history") != history):
                raise StateConflict("Plan publication lost its exact normal consumer/history producer")
            if saved["candidate_plan_wire"] is not None:
                raw = self.require_publication_bytes(saved["candidate_plan_wire"])
                if json.loads(raw) != saved["candidate_plan_before"]:
                    raise StateConflict("Original plan consumer wire archive changed")
            expected.update(updates)
            expected[key + "/plan-publication-history"] = history
            extra.extend([*updates, key + "/plan-publication-history"])
            completed = self.store.checkpoint_get_db(db, rid, key + "/plan-completion")
            if completed is not None:
                changes, outcome = self.plan_completion_updates(key, result)
                if completed != {"version": 1, "publication": digest(published), "outcome": outcome, "updates": changes}:
                    raise StateConflict("Plan completion lost its exact normal terminal producer")
                expected.update(changes)
                followup = self.store.checkpoint_get_db(db, rid, key + "/task-followup")
                if followup is not None:
                    pointer = self.store.checkpoint_get_db(db, rid, key + "/task-transition")
                    mapping = self.require_publication_artifact(pointer)
                    targets = mapping["controller_impact"]["affected"]
                    grant = followup.get("afterimages", {}).get(followup.get("permit"), {})
                    scopes = {task["id"]: task["allowed_paths"] for task in result["journal"]["plan"]["tasks"] if task["id"] in targets}
                    if (followup.get("version") != 1 or followup.get("input") != pointer
                            or followup.get("completion") != digest(completed) or followup.get("publication") != digest(published)
                            or self.store.checkpoint_get_db(db, rid, followup.get("decision", "")) != followup.get("decision_value")
                            or grant.get("phase") != "reserved" or grant.get("action") != followup.get("action")
                            or grant.get("action", {}).get("action") != "repair" or grant["action"].get("task_ids") != targets
                            or grant.get("task_scopes") != scopes
                            or grant.get("plan_hash") != digest(result["journal"]["plan"])
                            or grant.get("authority_transition", {}).get("design_transition") != pointer
                            or grant["authority_transition"].get("before") != mapping["sources"]["design"]
                            or grant["authority_transition"].get("after") != mapping["sources"]["after"]):
                        raise StateConflict("Task follow-up lost its exact normal reviewed scope/decision/transition")
                    expected.update(followup["afterimages"])
                    expected[followup["decision"]] = followup["decision_value"]
                    extra.extend([*followup["afterimages"], followup["decision"]])
                    dispatched = self.store.checkpoint_get_db(db, rid, key + "/task-followup-dispatch")
                    if dispatched is not None:
                        updates = self.task_dispatch_updates(result, followup, mapping)
                        if dispatched != {"version": 1, "authorization": digest(followup), "input": pointer, "updates": updates}:
                            raise StateConflict("Task dispatch lost its exact normal permit/cycle/consumer afterimages")
                        expected.update(updates)
                        extra.extend(updates)
                        terminal_results, terminal_controls = {}, []
                        for task_id in targets:
                            prepared_key = key + "/task-prepared/" + task_id
                            prepared = self.store.checkpoint_get_db(db, rid, prepared_key)
                            if prepared is None:
                                continue
                            record = self.store.checkpoint_get_db(db, rid, prepared.get("episode", ""))
                            name = "develop/task/" + task_id
                            consumer = prepared.get("consumer", {})
                            if (prepared.get("version") != 1 or prepared.get("dispatch") != digest(dispatched)
                                    or prepared.get("input") != pointer or prepared.get("before") != updates[name]
                                    or not record or digest(record) != prepared.get("record_hash")
                                    or record.get("previous") != updates[name] or record.get("task", {}).get("id") != task_id
                                    or record.get("permit") != followup["permit"] or record.get("phase") != "initialized"
                                    or consumer.get("plan_recheck") != prepared["episode"]
                                    or consumer.get("candidate") != record.get("candidate")
                                    or consumer.get("phase") != "sealed" or consumer.get("recovery_permit") != followup["permit"]):
                                raise StateConflict("Task preparation lost its exact normal readonly afterimage")
                            expected[name] = consumer
                            for phase in ("environment", "checks", "review"):
                                phase_key = key + "/task-phase/" + task_id + "/" + phase
                                produced = self.store.checkpoint_get_db(db, rid, phase_key)
                                if produced is None:
                                    continue
                                if (produced.get("version") != 1 or produced.get("input") != pointer
                                        or produced.get("episode") != prepared["episode"]
                                        or produced.get("before") != expected[name] or produced.get("phase") != phase):
                                    raise StateConflict("Task phase lost its exact controlled preparation chain")
                                for source, value in produced["rows"].items():
                                    if self.store.checkpoint_get_db(db, rid, source) != value:
                                        raise StateConflict("Task phase independent producer changed")
                                for obj in produced["objects"]:
                                    self.require_publication_bytes(obj)
                                expected[name] = produced["consumer"]
                            terminal = self.store.checkpoint_get_db(db, rid, key + "/task-terminal/" + task_id)
                            if terminal is not None:
                                if (terminal.get("version") != 1 or terminal.get("input") != pointer
                                        or terminal.get("episode") != prepared["episode"] or terminal.get("before") != expected[name]
                                        or terminal.get("updates", {}).get(name, {}).get("phase") != "accepted"):
                                    raise StateConflict("Task terminal handoff lost its exact readonly inspection producer")
                                child = terminal["candidate"]
                                if self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + child["ref"]["id"]) != child:
                                    raise StateConflict("Task accepted candidate changed after terminal publication")
                                from .models import TaskSpec
                                from .plan_task_recheck import require_completed
                                try:
                                    require_completed(self.engine, TaskSpec.model_validate(record["task"]), terminal["updates"][name],
                                        CandidateRef.model_validate(child["ref"]), child, terminal["updates"][followup["permit"]])
                                except (OSError, ValueError, KeyError, TypeError) as exc:
                                    raise StateConflict("Task terminal lost its actual source/initialization/acceptance/gate evidence") from exc
                                permit_key = followup["permit"]
                                cycle_key = "recovery/cycles/" + updates[permit_key]["cycle_id"]
                                terminal_results[task_id] = {"status": "verified", "commit": child["commit"],
                                    "source_hash": terminal["updates"][name]["source_hash"], "evidence": name}
                                terminal_controls.append((task_id, {source: terminal["updates"][source]
                                    for source in (permit_key, cycle_key)}))
                                expected.update(terminal["updates"])
                                extra.extend(terminal["updates"])
                                progress = self.store.checkpoint_get_db(db, rid, key + "/task-progress/" + task_id)
                                if progress is not None:
                                    receipt = progress["receipt"]
                                    owner = child["spec"]["origin"]
                                    budget_key = "rounds/" + owner
                                    state_key = "automation/progress/" + owner
                                    observation_key = "automation/observations/" + owner + "/" + digest(receipt["token"])
                                    if (progress.get("terminal") != digest(terminal)
                                            or receipt.get("observation") != self.store.checkpoint_get_db(db, rid,
                                                key + "/task-phase/" + task_id + "/checks").get("progress_observation")
                                            or receipt.get("token") != record["observation_id"]
                                            or receipt.get("approved") is not True or receipt.get("budget_before") != expected[budget_key]
                                            or receipt.get("budget_after") != {**receipt["budget_before"], "stalled": receipt["state"].get("stalled", 0)}
                                            or self.store.checkpoint_get_db(db, rid, observation_key) != receipt):
                                        raise StateConflict("Task progress lost its unique actual observation/budget afterimage")
                                    expected.update({budget_key: receipt["budget_after"], state_key: receipt["state"], observation_key: receipt})
                                    extra.extend([budget_key, state_key, observation_key])
                        if terminal_results:
                            for task_id, controls in terminal_controls:
                                subset = controls[followup["permit"]].get("outcome", {}).get("tasks", {})
                                if (task_id not in subset or any(terminal_results.get(target) != outcome
                                        for target, outcome in subset.items())
                                        or controls != shared_task_outcomes(self.engine, rid, updates, followup["permit"], subset)):
                                    raise StateConflict("Task terminal contains outcomes without their genuine independent terminal producers")
                            expected.update(shared_task_outcomes(self.engine, rid, updates, followup["permit"], terminal_results))
                        handoff = self.task_handoff_state(db, rid, key)
                        if handoff is not None:
                            operation, record, pointer, _ = handoff
                            expected.update({operation: record, operation + "/intent": pointer})
                            extra.extend([operation, operation + "/intent"])
                            if record["phase"] == "completed":
                                expected["develop/done"] = sorted(set(expected["develop/done"]) | {operation.rsplit("/", 1)[1]})
                            for name in (key + "/task-integration-anchor/input", key + "/task-integration-anchor"):
                                expected[name] = self.store.checkpoint_get_db(db, rid, name)
                                extra.append(name)
        return self.with_final_progress_expected(db, rid, key, expected, extra)

    def task_handoff_state(self, db, rid, key):
        """Validate one ordinary merge episode from its independent fixed intent."""
        from .candidate_task_handoff import expected_entries, expected_modes, snapshot, verify_after
        mapping = self.store.checkpoint_get_db(db, rid, key + "/task-transition")
        if mapping is None:
            return None
        targets = self.require_publication_artifact(mapping)["controller_impact"]["affected"]
        active = [(key + "/task-handoff/" + task, self.store.checkpoint_get_db(db, rid, key + "/task-handoff/" + task))
                  for task in targets]
        active = [(operation, record) for operation, record in active if record is not None]
        if not active:
            return None
        if len(active) != 1:
            raise StateConflict("Serial task handoff chaining requires its additional baseline continuation")
        operation, record = active[0]
        pointer = self.store.checkpoint_get_db(db, rid, operation + "/intent")
        body = self.require_publication_artifact(pointer)
        task_id = operation.rsplit("/", 1)[1]
        terminal = self.store.checkpoint_get_db(db, rid, key + "/task-terminal/" + task_id)
        activation = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
        consumer = self.store.checkpoint_get_db(db, rid, "develop/task/" + task_id)
        work = Path(activation["journal"]["integration"])
        before = body.get("before", {})
        if (not terminal or body.get("version") != 1 or body.get("success") != digest(terminal)
                or body.get("consumer") != terminal["updates"].get("develop/task/" + task_id)
                or body.get("consumer") != consumer or body.get("commit") != terminal["candidate"]["commit"]
                or before.get("path") != str(work) or before.get("head") != activation["journal"]["candidate_commit"]
                or record.get("intent") != pointer or record.get("phase") not in {"prepared", "completed"}
                or {name: value for name, value in record.items() if name not in {"intent", "phase", "after"}} != body
                or record["phase"] == "prepared" and "after" in record):
            raise StateConflict("Task handoff lost its original terminal/source/intent binding")
        if (body["expected_entries"] != expected_entries(self.engine, work, before, body["commit"], consumer["base"])
                or body["expected_modes"] != expected_modes(self.engine, consumer, before, body["expected_entries"])):
            raise StateConflict("Task handoff changed its accepted membership or mode postimage")
        from .models import TaskSpec
        episode = self.store.checkpoint_get_db(db, rid, consumer["plan_recheck"])
        self.require_task_commit(TaskSpec.model_validate(episode["task"]), consumer)
        final_frame = self.final_handoff_frame(db, rid, key)
        if final_frame is not None and final_frame["after"]:
            # This is the recorded task handoff's historical afterimage, not
            # an observation pretending the later final checkout is that tree.
            if record["phase"] != "completed" or record.get("after") != final_frame["value"]["before"]:
                raise StateConflict("Final FF lost its original completed task-integration source")
            scene = record["after"]
        elif record["phase"] == "prepared" and git(work, "rev-parse", "HEAD") == before["head"]:
            scene = snapshot(self.engine, work, before["head"])
            if scene != before:
                raise StateConflict("Task integration no longer matches its complete frozen preimage")
        else:
            scene = verify_after(self.engine, record)
        self.require_task_anchor(db, rid, key, record, scene)
        return operation, record, pointer, scene

    def require_task_anchor(self, db, rid, key, handoff, scene):
        from .workspace import CandidateGit
        name = key + "/task-integration-anchor"
        pointer = self.store.checkpoint_get_db(db, rid, name + "/input")
        completed = self.store.checkpoint_get_db(db, rid, name)
        if pointer is None:
            if completed is not None:
                raise StateConflict("Task integration anchor lost its immutable input")
            return None
        body = self.require_publication_artifact(pointer)
        expected = {"version": 1, "handoff": digest(handoff), "scene": scene,
            "ref": f"refs/aa2/{rid}/design-reentry/{key.rsplit('/', 1)[1]}/integration",
            "commit": scene["head"], "before": ""}
        if handoff["phase"] != "completed" or body != expected:
            raise StateConflict("Task integration anchor changed its fixed accepted source")
        reader = CandidateGit(self.engine.project, Path(scene["path"]), self.store.root / "candidate-control/anchor-reader", readonly=True)
        actual = reader.run("for-each-ref", "--format=%(objectname)", body["ref"]).decode().strip()
        result = {"version": 1, "input": pointer, "ref": body["ref"], "commit": body["commit"]}
        if actual not in ({body["commit"]} if completed is not None else {"", body["commit"]}) or completed not in (None, result):
            raise StateConflict("Task integration anchor has no exact original Git postimage")
        return body

    def finish_task_batch(self, rid, key):
        """Retain the accepted HEAD; never stage or commit the current files."""
        from .workspace import CandidateGit
        name = key + "/task-integration-anchor"
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_current_db(db, rid, key)
            state = self.task_handoff_state(db, rid, key)
            if state is None or state[1]["phase"] != "completed":
                raise StateConflict("Task batch has no completed accepted integration scene")
            _, handoff, _, scene = state
            body = {"version": 1, "handoff": digest(handoff), "scene": scene,
                "ref": f"refs/aa2/{rid}/design-reentry/{key.rsplit('/', 1)[1]}/integration",
                "commit": scene["head"], "before": ""}
            pointer = self.store.checkpoint_get_db(db, rid, name + "/input")
        if pointer is None:
            pointer = self.artifacts.put(body, "accepted_task_integration_anchor")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.require_current_db(db, rid, key)
                if self.task_handoff_state(db, rid, key) != state or self.store.checkpoint_get_db(db, rid, name + "/input") is not None:
                    raise StateConflict("Task batch source changed before anchor reservation")
                reader = CandidateGit(self.engine.project, Path(scene["path"]), self.store.root / "candidate-control/anchor-reader", readonly=True)
                if reader.run("for-each-ref", "--format=%(objectname)", body["ref"]).strip():
                    raise StateConflict("An unowned task integration anchor already exists")
                if self.require_publication_artifact(pointer) != body:
                    raise StateConflict("Task integration anchor artifact changed")
                self.store._put(db, rid, name + "/input", pointer)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_current_db(db, rid, key)
            if self.require_task_anchor(db, rid, key, handoff, scene) != body:
                raise StateConflict("Task batch changed its accepted anchor input")
            ref = CandidateRef.model_validate(handoff["consumer"]["candidate"])
            controller = CandidateGit(self.engine.project, Path(scene["path"]), self.store.root / "candidate-control" / rid / ref.id)
            actual = controller.run("for-each-ref", "--format=%(objectname)", body["ref"]).decode().strip()
            if not actual:
                controller.run("update-ref", body["ref"], body["commit"], "0" * len(body["commit"]))
            self.require_current_db(db, rid, key)
            if self.store.checkpoint_get_db(db, rid, name + "/input") != pointer:
                raise StateConflict("Task batch anchor producer changed after Git")
            self.require_task_anchor(db, rid, key, handoff, scene)
            if controller.run("for-each-ref", "--format=%(objectname)", body["ref"]).decode().strip() != body["commit"]:
                raise StateConflict("Task integration anchor disappeared before completion publication")
            result = {"version": 1, "input": pointer, "ref": body["ref"], "commit": body["commit"]}
            self.store._put(db, rid, name, result)
        return result

    def final_input(self, db, rid, key):
        """Read the proven task-complete input; this grants no final gate."""
        from .candidate_task_handoff import snapshot
        from .models import parse_plan
        from .plan_task_recheck import require_completed
        cursor = self.require_current_db(db, rid, key)
        mapping_pointer, mapping = self.require_task_transition_db(db, rid, key)
        plan = parse_plan(self.store.checkpoint_get_db(db, rid, "plan"))
        targets = {task.id for task in plan.tasks}
        if set(self.store.checkpoint_get_db(db, rid, "develop/done") or []) != targets:
            raise StateConflict("Final continuation requires every current task's accepted evidence")
        activation = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
        work = Path(activation["journal"]["integration"])
        scene = self.require_current_integration(rid, key, self.artifacts.json(cursor["input"]), work, db=db)
        tasks = {}
        for task in plan.tasks:
            saved = self.store.checkpoint_get_db(db, rid, "develop/task/" + task.id)
            state = self.store.checkpoint_get_db(db, rid, "task_state/" + task.id)
            if (not saved or saved.get("phase") != "accepted" or not saved.get("commit")
                    or not state or state.get("implementation") != "accepted" or state.get("evidence") != "valid"):
                raise StateConflict("Final continuation cannot borrow an unaccepted or stale task")
            disposition = mapping["tasks"][task.id]["disposition"]
            if disposition == "retain":
                from .task_plan_continuity import require_native_design_continuity
                proof = require_native_design_continuity(self.engine, db, rid, task, saved, work, key, mapping_pointer, mapping)
            elif disposition == "recheck":
                ref = CandidateRef.model_validate(saved["candidate"])
                data = self.candidates.record(ref)
                require_completed(self.engine, task, saved, ref, data,
                    self.store.checkpoint_get_db(db, rid, saved["recovery_permit"]))
                self.require_task_commit(task, saved)
                proof = {"candidate": data, "terminal": self.store.checkpoint_get_db(db, rid, key + "/task-terminal/" + task.id),
                    "progress": self.store.checkpoint_get_db(db, rid, key + "/task-progress/" + task.id)}
                if not proof["terminal"] or not proof["progress"]:
                    raise StateConflict("Final continuation requires the exact completed inspection and progress producers")
                proof["checks"] = self.require_task_observation(db, rid, key, task, saved)
            else:
                raise StateConflict("Final continuation awaits its narrowly scoped task repair")
            tasks[task.id] = {"consumer": saved, "state": state, "proof": proof}
        if snapshot(self.engine, work, scene["head"]) != scene:
            raise StateConflict("Final continuation input changed during task proof consumption")
        return {"version": 1, "run": rid, "owner": key, "cursor": cursor,
            "mapping": mapping_pointer, "plan": plan.model_dump(), "tasks": tasks, "scene": scene,
            "guards": self._final_input_guards(db, rid, key)}

    def _final_input_guards(self, db, rid, key):
        """Recover the original frozen input only from exact own correction controls."""
        from .delivery_review_correction import project_controls

        guards = self._guards(db, rid, ())
        correction, extra = {}, []
        project_controls(self.engine, db, rid, key, correction, extra)
        for name, value in correction.items():
            if guards.get(name) != value:
                raise StateConflict("Final input lost its exact independently produced correction controls")
            guards.pop(name)
        return guards

    def reserve_final_input(self, rid, key):
        """Freeze once after real task completion, before final initialization."""
        name = key + "/final-input"
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            value = self.final_input(db, rid, key)
            existing = self.store.checkpoint_get_db(db, rid, name)
            if existing is not None:
                if self.require_publication_artifact(existing) != value:
                    raise StateConflict("Final continuation cannot replace its frozen input")
                return existing, value
        pointer = self.artifacts.put(value, "delivery_final_input")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.store.checkpoint_get_db(db, rid, name) is not None or self.final_input(db, rid, key) != value:
                raise StateConflict("Final continuation input changed before reservation")
            self.require_publication_artifact(pointer, value)
            self.store._put(db, rid, name, pointer)
        return pointer, value

    def require_recorded_final_input(self, db, rid, key, frozen):
        """Revalidate historical task facts without relabelling their checkout.

        This is not an integration afterimage check. The handoff consumer must
        separately prove its fixed FF and current final-source evidence before
        it can use these original input facts after moving integration HEAD.
        """
        try:
            return self._require_recorded_final_input(db, rid, key, frozen)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict("Recorded final input evidence is missing/corrupt; preserve its original sources") from exc

    def _require_recorded_final_input(self, db, rid, key, frozen):
        from .models import parse_plan
        from .plan_task_recheck import require_completed
        from .task_plan_continuity import _native_design_evidence
        mapping_pointer, mapping = self.require_task_transition_db(db, rid, key)
        plan = parse_plan(self.store.checkpoint_get_db(db, rid, "plan"))
        guards = self._final_input_guards(db, rid, key)
        for image in (self.final_progress_projection(db, rid, key), self.final_publication_projection(db, rid, key),
                      self.final_adoption_projection(db, rid, key)):
            if image is None:
                continue
            for name, before in image["before"].items():
                if name in guards:
                    if guards[name] != image["after"][name]:
                        raise StateConflict("Final consumer lost its exact current owned afterimage")
                    if name in frozen["guards"]:
                        guards[name] = before
                    else:
                        guards.pop(name)
        if (frozen.get("version") != 1 or frozen.get("run") != rid or frozen.get("owner") != key
                or frozen["cursor"] != self.require_current_db(db, rid, key)
                or frozen["mapping"] != mapping_pointer or frozen["plan"] != plan.model_dump()
                or frozen["guards"] != guards
                or set(frozen["tasks"]) != {task.id for task in plan.tasks}):
            raise StateConflict("Recorded final input changed its original authority, tasks or cumulative budgets")
        for task in plan.tasks:
            original = frozen["tasks"][task.id]
            saved = self.store.checkpoint_get_db(db, rid, "develop/task/" + task.id)
            state = self.store.checkpoint_get_db(db, rid, "task_state/" + task.id)
            if saved != original["consumer"] or state != original["state"]:
                raise StateConflict("Recorded final task input changed its exact original consumer/state")
            disposition = mapping["tasks"][task.id]["disposition"]
            if disposition == "retain":
                evidence = _native_design_evidence(self.engine, db, rid, task, saved, key, mapping)
                if (evidence != original["proof"]["original"] or self.store.checkpoint_get_db(
                        db, rid, "authority/task-continuity/" + task.id) != original["proof"]["continuity"]):
                    raise StateConflict("Recorded retained-task evidence lost its original source/applicability proof")
            elif disposition == "recheck":
                ref = CandidateRef.model_validate(saved["candidate"])
                data = self.candidates.record(ref)
                require_completed(self.engine, task, saved, ref, data,
                    self.store.checkpoint_get_db(db, rid, saved["recovery_permit"]))
                self.require_task_commit(task, saved)
                proof = {"candidate": data, "terminal": self.store.checkpoint_get_db(db, rid, key + "/task-terminal/" + task.id),
                    "progress": self.store.checkpoint_get_db(db, rid, key + "/task-progress/" + task.id),
                    "checks": self.require_task_observation(db, rid, key, task, saved)}
                if proof != original["proof"]:
                    raise StateConflict("Recorded inspected-task evidence lost its exact original producer chain")
            else:
                raise StateConflict("Recorded final input awaits its scoped task repair; no inherited write authority")
        return frozen

    def require_current_final_input(self, db, rid, key, frozen):
        frame = self.final_handoff_frame(db, rid, key)
        if frame is not None and frame["after"]:
            self.require_recorded_final_input(db, rid, key, frozen)
            previous = self.task_handoff_state(db, rid, key)
            if previous is not None and previous[3] != frozen["scene"]:
                raise StateConflict("Final FF differs from its recorded task-complete input")
            return frozen
        if self.final_input(db, rid, key) != frozen:
            raise StateConflict("Final input differs from its complete live preimage")
        return frozen

    def require_task_observation(self, db, rid, key, task, saved):
        """Read original verification artifacts; metadata alone is not a result."""
        from .candidate_workspace import ExecutionBinding, execution_scope
        from .environment import Environment
        from .models import CheckResult, Command
        checked = self.store.checkpoint_get_db(db, rid, key + "/task-phase/" + task.id + "/checks")
        prepared_environment = self.store.checkpoint_get_db(db, rid, key + "/task-phase/" + task.id + "/environment")
        if not checked or not prepared_environment:
            raise StateConflict("Final input lost its task check/environment producers")
        rows = [(name, row) for name, row in checked["rows"].items() if name.startswith("candidate-verification/")]
        if len(rows) != 1:
            raise StateConflict("Final input has no unique original verifier producer")
        name, verifier = rows[0]
        binding = ExecutionBinding.model_validate(verifier["binding"])
        raw = prepared_environment["rows"]["candidate-environment/" + binding.candidate.id]["environment"]
        environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
        commands = [Command.model_validate(row) for row in binding.commands]
        checks = [CheckResult.model_validate(row) for row in saved["checks"]]
        actual = task_checks_observation(self.engine, binding.candidate, binding, environment, commands, checks)
        with execution_scope(binding, self.candidates):
            operation = self.engine._verification_operation(rid, commands, Path(binding.candidate.source), environment, task)
        if (binding.candidate.model_dump() != saved["candidate"] or verifier.get("status") != "completed"
                or name != "candidate-verification/" + digest([binding.model_dump(), operation])
                or verifier.get("checks") != saved["checks"] or self.store.checkpoint_get_db(db, rid, name) != verifier
                or actual != checked.get("progress_observation") or not actual["comparable"]):
            raise StateConflict("Final input lost its actual completed task report/log/resolution evidence")
        return {"producer": name, "verifier": verifier, "observation": actual}

    def prepare_final_source(self, rid, key):
        """Initialize one fresh, no-writer final source from the proven HEAD."""
        from . import candidate_exports
        pointer, frozen = self.reserve_final_input(rid, key)
        name = key + "/final"
        existing = self.store.get(rid, name)
        first = existing is None
        if first:
            generated = ["README.md", "AGENTS.md", *[(Path(path).parent / output).as_posix()
                for path in frozen["scene"]["entries"] if Path(path).name == "package.json"
                for output in ("package-lock.json", "next-env.d.ts")]]
            spec = CandidateSpec.for_run(self.store, run=rid, operation=name, stage="readme", purpose="delivery_continuation",
                generation=frozen["guards"]["plan_revision/current"]["revision"],
                allowed_paths=["README.md", "docs", ".env.example"], generated_paths=generated,
                sensitive_paths=self.engine.config.load().sensitive_paths,
                contracts={"delivery_final_reentry": key, "delivery_final_input": pointer["hash"],
                    "plan": digest(frozen["plan"]),
                    "authority": digest(self.require_publication_artifact(frozen["mapping"])["sources"]["after"]),
                    candidate_exports.GENERATOR: candidate_exports.CONTRACT})
            body = {"version": 1, "input": pointer, "spec": spec.model_dump(), "base": frozen["scene"]["head"]}
            producer = self.artifacts.put(body, "delivery_final_source_input")
            existing = {**body, "phase": "creating", "producer": producer}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.final_input(db, rid, key) != frozen or self.store.checkpoint_get_db(db, rid, name) is not None
                        or self.store.checkpoint_get_db(db, rid, name + "/input") is not None):
                    raise StateConflict("Final source changed before its unique creation reservation")
                self.require_publication_artifact(producer, body)
                self.store._put(db, rid, name + "/input", producer)
                self.store._put(db, rid, name, existing)
        body = self.require_publication_artifact(existing.get("producer"))
        if (body != {field: existing[field] for field in ("version", "input", "spec", "base")}
                or body["input"] != pointer or body["base"] != frozen["scene"]["head"]
                or self.store.get(rid, name + "/input") != existing["producer"]):
            raise StateConflict("Final source lost its exact independent creation producer")
        if first:
            token = _final_creation.set((self, rid, key, existing, frozen))
            try:
                ref = self.candidates.create(CandidateSpec.model_validate(body["spec"]), body["base"])
            finally:
                _final_creation.reset(token)
        else:
            with self.store.connect() as db:
                rows = [row for _, row in self.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
                    if row.get("spec") == body["spec"] and row.get("baseline_commit") == body["base"]]
            if len(rows) != 1 or not rows[0].get("ref") or rows[0].get("status") in {"RESERVED", "INITIALIZING"}:
                raise StateConflict("Final creation has an unknown or ambiguous outcome; no replacement candidate")
            ref = CandidateRef.model_validate(rows[0]["ref"])
        data = self.candidates.record(ref)
        if existing["phase"] == "initialized":
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                initialized = self.require_publication_artifact(self.store.checkpoint_get_db(db, rid, name + "/initialization"))
                if (self.final_input(db, rid, key) != frozen or self.store.checkpoint_get_db(db, rid, name) != existing
                        or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != data
                        or data != initialized.get("candidate") or existing != initialized.get("consumer")):
                    raise StateConflict("Completed final initialization changed its exact candidate/consumer postimage")
                require_final_source(self.candidates, ref, data)
            return ref
        if existing["phase"] != "creating" or data["status"] != "PREPARED":
            raise StateConflict("Final source cannot restart an unfinished or different lifecycle")
        require_final_source(self.candidates, ref, data, owner={**existing, "candidate": ref.model_dump()})
        observation_body = {"version": 1, "kind": "controller_delivery_continuation",
            "candidate": ref.model_dump(), "spec_hash": digest(data["spec"]), "baseline": ref.baseline,
            "owner": name, "input": existing["producer"]}
        consumer = {**existing, "phase": "initialized", "candidate": ref.model_dump()}
        observation = self.artifacts.reference(observation_body, "candidate_initialization_observation")
        after = {**data, "status": "INITIALIZED", "initialization_observation": observation}
        produced = {"version": 1, "before": data, "candidate": after, "consumer": consumer}
        initialized = self.artifacts.reference(produced, "delivery_final_source_initialization")
        start_key = name + "/initialization-start"
        started = {"version": 1, "source": ref.model_dump(), "candidate": data, "input": existing["producer"],
            "outputs": {"observation": observation, "initialization": initialized}}
        def current(db):
            if (self.final_input(db, rid, key) != frozen or self.store.checkpoint_get_db(db, rid, name) != existing
                    or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != data):
                raise StateConflict("Final initialization changed its complete frozen input")
            require_final_source(self.candidates, ref, data, owner={**existing, "candidate": ref.model_dump()})
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current(db)
            previous = self.store.checkpoint_get_db(db, rid, start_key)
            prepared = self.store.checkpoint_get_db(db, rid, name + "/initialization-prepared")
            if prepared not in (None, initialized) or prepared is not None and previous != started:
                raise StateConflict("Final initialization changed its original completed production proof")
            if previous is None:
                self.store._put(db, rid, start_key, started)
            elif previous != started:
                raise StateConflict("Final initialization cannot refresh its deterministic started input")
        def record(value, pointer):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current(db)
                if self.store.checkpoint_get_db(db, rid, start_key) != started:
                    raise StateConflict("Final initialization lost its original started producer")
                if self.store.checkpoint_get_db(db, rid, name + "/initialization-prepared") != prepared:
                    raise StateConflict("Final initialization prepared producer changed before output consumption")
                if prepared is not None:
                    require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
                    return
                registered = data_registered(db, rid, pointer)
                if registered:
                    require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
            if not registered:
                # No committed registration means this exact deterministic data
                # step was unfinished. An existing file still must match in put.
                try:
                    actual = self.artifacts.put(value, pointer["kind"])
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    raise StateConflict("Unfinished final record production cannot replace inconsistent bytes") from exc
                if actual != pointer:
                    raise StateConflict("Final initialization produced a different deterministic identity")
        record(observation_body, observation)
        record(produced, initialized)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current(db)
            if self.store.checkpoint_get_db(db, rid, start_key) != started:
                raise StateConflict("Final initialization lost its fixed start before retaining outputs")
            require_registered_data(self.store, self.artifacts, db, rid, observation, observation_body)
            require_registered_data(self.store, self.artifacts, db, rid, initialized, produced)
            previous = self.store.checkpoint_get_db(db, rid, name + "/initialization-prepared")
            if previous != prepared:
                raise StateConflict("Final initialization prepared producer changed before its CAS")
            if previous is None:
                self.store._put(db, rid, name + "/initialization-prepared", initialized)
            elif previous != initialized:
                raise StateConflict("Final initialization cannot replace its prepared output identity")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.final_input(db, rid, key) != frozen or self.store.checkpoint_get_db(db, rid, name) != existing
                    or self.store.checkpoint_get_db(db, rid, name + "/input") != existing["producer"]
                    or self.store.checkpoint_get_db(db, rid, name + "/initialization-prepared") != initialized
                    or self.store.checkpoint_get_db(db, rid, start_key) != started
                    or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != data
                    or self.store.checkpoint_get_db(db, rid, name + "/initialization") is not None):
                raise StateConflict("Final source changed before initialization publication")
            require_final_source(self.candidates, ref, data, owner={**existing, "candidate": ref.model_dump()})
            require_registered_data(self.store, self.artifacts, db, rid, observation, observation_body)
            require_registered_data(self.store, self.artifacts, db, rid, initialized, produced)
            self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
            self.store._put(db, rid, name, consumer)
            self.store._put(db, rid, name + "/initialization", initialized)
        return ref

    def require_task_commit(self, task, consumer):
        """Consume the original complete private commit proof without Git writes."""
        from .workspace import CandidateGit
        ref = CandidateRef.model_validate(consumer["candidate"])
        data = self.candidates.record(ref)
        baseline = self.require_publication_artifact(ref.baseline)
        intent = data.get("commit_intent", {})
        if (data.get("baseline") != baseline or data.get("commit") != consumer.get("commit")
                or set(intent) != {"version", "seal", "acceptance", "tree", "parents", "message", "date", "ref", "before"}
                or intent.get("version") != 1 or intent.get("seal") != ref.seal
                or intent.get("acceptance") != data.get("acceptance")
                or intent.get("parents") != [baseline["commit"]] or intent.get("before") != ""
                or intent.get("message") != f"aa2: {task.title}".rstrip("\n") + "\n"
                or intent.get("ref") != f"refs/aa2/{ref.run}/candidates/{ref.id}"):
            raise StateConflict("Task handoff lost its original fixed private commit input")
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / ref.run / ref.id, readonly=True)
        seal = self.candidates.verify_seal(ref, ref.seal)
        controller.require_tree(intent["tree"], baseline, seal, self.artifacts)
        controller.require_checkout_bytes(intent["tree"], seal)
        controller.require_commit(intent, consumer["commit"])
        if controller.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip() != consumer["commit"]:
            raise StateConflict("Task handoff private ref is missing or moved")
        return consumer["commit"]

    async def prepare_final_environment(self, rid, key):
        """Use the normal final static/environment path on the initialized source."""
        from .models import parse_plan
        from .skill_origin import observe_git
        from .workspace import source_manifest, source_manifest_hash
        name = key + "/final-preparation"
        pointer = self.store.get(rid, name + "/input")
        if pointer is None:
            frozen_pointer = self.store.get(rid, key + "/final-input")
            frozen = self.require_publication_artifact(frozen_pointer)
            initialization = self.store.get(rid, key + "/final/initialization")
            initialized = self.require_publication_artifact(initialization)
            ref = CandidateRef.model_validate(initialized["candidate"]["ref"])
            work = Path(frozen["scene"]["path"])
            current = self.candidates.record(ref)
            if current != initialized["candidate"]:
                raise StateConflict("Final preparation requires its exact completed initialized source")
            require_final_source(self.candidates, ref, current)
            request = {"specification": self.store.get(rid, "clarify"), "design": self.store.get(rid, "design"),
                "plan": frozen["plan"], "provider_research": self.store.get(rid, "provider_research") or {},
                "prototype": self.store.get(rid, "prototype") or {}, "prototype_approval": self.store.get(rid, "prototype_approval") or {},
                "incoming": self.require_publication_artifact(frozen["cursor"]["input"])["journal"]["incoming"],
                "delivery_merge": self.require_publication_artifact(frozen["cursor"]["input"])["pending"]["merge"]["receipt"],
                "delivery_design_transition": frozen["mapping"], "project": self.engine.contexts.build(Path(ref.source)),
                **self.engine._task_design_context(rid, Path(ref.source))}
            pending = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "initialized",
                "candidate": ref.model_dump(), "spec": current["spec"], "base": frozen["scene"]["head"],
                "baseline_hash": source_manifest_hash(source_manifest(work, git_observer=observe_git)),
                "authority_sources": self.require_publication_artifact(frozen["mapping"])["sources"]["after"],
                "research": digest(self.store.get(rid, "provider_research")), "origin_state": self.store.task_origin_state(rid),
                "previous_verification_binding": self.store.get(rid, "verify/candidate"), "request": request,
                "metadata": DocumentMetadata(summary="Controller final verification after approved design/plan continuation",
                    output_protocol="workspace-files-v1", document_refs=[self.candidates.document(ref, "README.md").model_dump()]).model_dump()}
            config = self.engine.config.load()
            value = {"version": 1, "run": rid, "owner": key, "input": frozen_pointer, "initialization": initialization,
                "pending": pending, "config": {"environment": config.environment.model_dump(),
                    "project_profile": config.project_profile, "sensitive_paths": config.sensitive_paths}}
            pointer = self.artifacts.put(value, "delivery_final_preparation_input")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.final_input(db, rid, key) != frozen or self.store.checkpoint_get_db(db, rid, name) is not None
                        or self.store.checkpoint_get_db(db, rid, name + "/input") is not None
                        or self.store.checkpoint_get_db(db, rid, key + "/final/initialization") != initialization
                        or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != current):
                    raise StateConflict("Final preparation changed before its normal consumer reservation")
                self.require_publication_artifact(pointer, value)
                self.store._put(db, rid, name + "/input", pointer)
                self.store._put(db, rid, name, pending)
        value = self.require_publication_artifact(pointer)
        preparer = FinalPreparation(self, rid, key, pointer, value)
        token = _final_preparation.set(preparer.guard)
        try:
            pending, ref, environment = await preparer.prepare(rid, Path(self.require_publication_artifact(value["input"])["scene"]["path"]),
                parse_plan(value["pending"]["request"]["plan"]), value["pending"]["request"])
            preparer.guard()
            return pending, ref, environment
        finally:
            _final_preparation.reset(token)

    async def check_final_candidate(self, rid, key):
        """Run the normal final verification contract; do not review or accept."""
        from .candidate_workspace import execution_scope
        from .models import CheckResult, parse_plan
        pending, ref, environment = await self.prepare_final_environment(rid, key)
        parent = key + "/final-preparation"
        pointer = self.store.get(rid, parent + "/input")
        preparer = FinalPreparation(self, rid, key, pointer, self.require_publication_artifact(pointer))
        plan = parse_plan(pending["request"]["plan"])
        commands = self.engine._candidate_checks(plan, Path(ref.source))
        operation = key + "/final-checks"
        token = _final_preparation.set(preparer.guard)
        try:
            preparer.guard()
            binding = self.candidates.execution_binding(ref, commands, environment=environment.execution_binding())
            with execution_scope(binding, self.candidates):
                identity = self.engine._verification_operation(rid, commands, Path(ref.source), environment,
                    phase="final", operation=operation)
                producer = "candidate-verification/" + digest([binding.model_dump(), identity])
                value = {"version": 1, "preparation": pointer,
                    "environment": self.store.get(rid, parent + "/environment"), "candidate": ref.model_dump(),
                    "execution": binding.model_dump(), "operation": operation, "producer": producer,
                    "final_action": self.store.get(rid, "recovery/final-action"), "review_owner": operation + "/review-evidence"}
                input_pointer = self.store.get(rid, operation + "/input")
                if input_pointer is None:
                    if (self.store.get(rid, operation) is not None or self.store.get(rid, producer) is not None
                            or self.store.get(rid, "verification/batches/" + producer) is not None):
                        raise StateConflict("Existing final verification lost its original input; do not reproduce it")
                    input_pointer = self.artifacts.put(value, "delivery_final_checks_input")
                    with self.store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        preparer.guard(db=db)
                        if (self.store.checkpoint_get_db(db, rid, operation + "/input") is not None
                                or self.store.checkpoint_get_db(db, rid, "recovery/final-action") != value["final_action"]):
                            raise StateConflict("Final checks changed before their source-bound reservation")
                        self.require_publication_artifact(input_pointer, value)
                        self.store._put(db, rid, operation + "/input", input_pointer)
                self.require_publication_artifact(input_pointer, value)
                def current_checks(db=None):
                    with authority_read_snapshot(self.store, db) as connection:
                        if (self.store.checkpoint_get_db(connection, rid, operation + "/input") != input_pointer
                                or self.store.checkpoint_get_db(connection, rid, "recovery/final-action") != value["final_action"]
                                or self.candidates.execution_binding(ref, commands, environment=environment.execution_binding()) != binding):
                            raise StateConflict("Final check dispatch changed its fixed input/action/execution binding")
                        self.require_publication_artifact(input_pointer, value)
                check_token = _final_checks_guard.set(current_checks)
                known = self.store.get(rid, operation)
                try:
                    existing = self.store.get(rid, producer)
                    if existing and existing.get("status") == "completed":
                        checks = [CheckResult.model_validate(row) for row in existing["checks"]]
                    elif known is not None:
                        raise StateConflict("Completed final checks lost their original verifier wrapper")
                    else:
                        checks = await self.engine._checks(rid, commands, Path(ref.source), environment,
                            phase="final", operation=operation, review_owner=value["review_owner"])
                finally:
                    _final_checks_guard.reset(check_token)
                preparer.guard()
                canonical = {"version": 1, "status": "completed", "binding": binding.model_dump(),
                    "checks": [row.model_dump() for row in checks]}
                if self.store.get(rid, producer) != canonical:
                    raise StateConflict("Final checks lost their exact independent verifier producer")
                batch_key = "verification/batches/" + producer
                batch = {"phase": "completed", "source_hash": tree_hash(Path(ref.source)),
                    "environment_hash": environment.fingerprint, "commands": binding.commands, "checks": canonical["checks"]}
                if self.store.get(rid, batch_key) != batch:
                    raise StateConflict("Final checks wrapper differs from its immutable original verification batch")
                problem = self.engine._verification_problem(rid, commands, checks, Path(ref.source), environment,
                    phase="final", expected_source=batch["source_hash"], publish=False)
                if problem:
                    problem = problem.model_copy(update={"evidence_refs": [operation, batch_key]})
                result = {"version": 1, "input": input_pointer, "candidate": ref.model_dump(), "producer": producer,
                    "execution": binding.model_dump(), "checks": canonical["checks"],
                    "passed": problem is None, "failure": problem.model_dump() if problem else None}
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    preparer.guard(db=db)
                    current_checks(db)
                    if (self.store.checkpoint_get_db(db, rid, operation + "/input") != input_pointer
                            or self.store.checkpoint_get_db(db, rid, producer) != canonical
                            or self.store.checkpoint_get_db(db, rid, batch_key) != batch
                            or self.store.checkpoint_get_db(db, rid, parent + "/environment") != value["environment"]
                            or self.store.checkpoint_get_db(db, rid, "recovery/final-action") != value["final_action"]
                            or self.store.checkpoint_get_db(db, rid, operation) not in (None, result)):
                        raise StateConflict("Final checks changed before their completed observation publication")
                    self.require_publication_artifact(input_pointer, value)
                    final_problem = self.engine._verification_problem(rid, commands, checks, Path(ref.source), environment,
                        phase="final", expected_source=batch["source_hash"], publish=False)
                    if final_problem:
                        final_problem = final_problem.model_copy(update={"evidence_refs": [operation, batch_key]})
                    if (final_problem.model_dump() if final_problem else None) != result["failure"]:
                        raise StateConflict("Actual final-check evidence changed before its outcome publication")
                    self.store._put(db, rid, operation, result)
                return result
        finally:
            _final_preparation.reset(token)

    def require_final_checks(self, db, rid, key):
        """Consume the completed verifier and actual evidence without execution."""
        from .candidate_workspace import execution_scope
        from .models import CheckResult, parse_plan
        parent, operation = key + "/final-preparation", key + "/final-checks"
        pointer = self.store.checkpoint_get_db(db, rid, parent + "/input")
        preparer = FinalPreparation(self, rid, key, pointer, self.require_publication_artifact(pointer))
        preparer.guard(db=db)
        pending = self.store.checkpoint_get_db(db, rid, parent)
        ref = CandidateRef.model_validate(pending["candidate"])
        environment = preparer.environment(rid, pending)
        plan = parse_plan(pending["request"]["plan"])
        commands = self.engine._candidate_checks(plan, Path(ref.source))
        binding = self.candidates.execution_binding(ref, commands, environment=environment.execution_binding())
        with execution_scope(binding, self.candidates):
            identity = self.engine._verification_operation(rid, commands, Path(ref.source), environment,
                phase="final", operation=operation)
            producer = "candidate-verification/" + digest([binding.model_dump(), identity])
            value = {"version": 1, "preparation": pointer,
                "environment": self.store.checkpoint_get_db(db, rid, parent + "/environment"), "candidate": ref.model_dump(),
                "execution": binding.model_dump(), "operation": operation, "producer": producer,
                "final_action": self.store.checkpoint_get_db(db, rid, "recovery/final-action"),
                "review_owner": operation + "/review-evidence"}
            input_pointer = self.store.checkpoint_get_db(db, rid, operation + "/input")
            self.require_publication_artifact(input_pointer, value)
            result = self.store.checkpoint_get_db(db, rid, operation)
            if not result:
                raise StateConflict("Final review requires its completed source-bound checks")
            checks = [CheckResult.model_validate(row) for row in result["checks"]]
            canonical = {"version": 1, "status": "completed", "binding": binding.model_dump(),
                "checks": [row.model_dump() for row in checks]}
            batch = {"phase": "completed", "source_hash": tree_hash(Path(ref.source)),
                "environment_hash": environment.fingerprint, "commands": binding.commands, "checks": canonical["checks"]}
            if (self.store.checkpoint_get_db(db, rid, producer) != canonical
                    or self.store.checkpoint_get_db(db, rid, "verification/batches/" + producer) != batch):
                raise StateConflict("Final review lost its original complete verification batch")
            production = {}
            problem = self.engine._verification_problem(rid, commands, checks, Path(ref.source), environment,
                phase="final", expected_source=batch["source_hash"], production_out=production, publish=False)
            if problem:
                problem = problem.model_copy(update={"evidence_refs": [operation, "verification/batches/" + producer]})
            expected = {"version": 1, "input": input_pointer, "candidate": ref.model_dump(), "producer": producer,
                "execution": binding.model_dump(), "checks": canonical["checks"],
                "passed": problem is None, "failure": problem.model_dump() if problem else None}
            if result != expected:
                raise StateConflict("Final check outcome no longer matches its original actual evidence")
        return preparer, pending, ref, environment, plan, commands, checks, production, result

    def final_history_inputs(self, rid):
        from .source_history import SourceHistory
        with self.store.connect() as db:
            responses = {str(seq): digest(json.loads(raw)) for seq, raw in db.execute(
                "SELECT seq,data FROM events WHERE run_id=? AND kind='artifact.created' ORDER BY seq", (rid,))
                if json.loads(raw).get("stage") == "implement"}
        return {"baseline": self.store.get(rid, "baseline"),
            "records": {name: digest(value) for name, value in SourceHistory(self.engine)._records(rid)},
            "responses": responses}

    def prepare_final_review_history(self, rid, key):
        """Collect once outside any writer transaction, then freeze its real producer."""
        from .candidate_workspace import source_identity_scope
        from .diagnostics import references
        from .source_history import SourceHistory
        name = key + "/final-review/history"
        if self.store.get(rid, name) is not None:
            with authority_read_snapshot(self.store) as db:
                return self.require_final_review_history(db, rid, key)
        if self.store.get(rid, key + "/final-review/input") is not None or self.store.get(rid, key + "/final-review") is not None:
            raise StateConflict("Final review lost its original source-history producer")
        with authority_read_snapshot(self.store) as db:
            values = self.require_final_checks(db, rid, key)
        ref, plan, checked = values[2], values[4], values[-1]
        before = self.final_history_inputs(rid)
        producer = {}
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            record = SourceHistory(self.engine).collect_plan(rid, Path(ref.source), plan, producer_out=producer)
        manifest = self.require_publication_artifact(record["artifact"])
        objects = sorted({digest(pointer): pointer for pointer in references(manifest)}.values(), key=digest)
        for pointer in objects:
            self.artifacts.bytes(pointer)
        value = {"version": 1, "candidate": ref.model_dump(), "checks": checked, "inputs": before,
            "key": producer["key"], "record": record, "manifest": manifest, "objects": objects,
            "scopes": sorted({path for task in plan.tasks for path in task.allowed_paths})}
        pointer = self.artifacts.put(value, "delivery_final_source_history")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.require_final_checks(db, rid, key)[-1] != checked or self.final_history_inputs(rid) != before
                    or self.store.checkpoint_get_db(db, rid, name) is not None):
                raise StateConflict("Final source history changed before its original producer publication")
            self.require_publication_artifact(pointer, value)
            self.require_final_review_history(db, rid, key, proposed=(pointer, value))
            self.store._put(db, rid, name, pointer)
        return record

    def require_final_review_history(self, db, rid, key, *, proposed=None):
        from .candidate_workspace import source_identity_scope
        from .diagnostics import references
        from .skill_origin import observe_git
        name = key + "/final-review/history"
        pointer = proposed[0] if proposed else self.store.checkpoint_get_db(db, rid, name)
        value = self.require_publication_artifact(pointer, proposed[1] if proposed else None)
        checked = self.store.checkpoint_get_db(db, rid, key + "/final-checks")
        plan = self.store.checkpoint_get_db(db, rid, "plan")
        scopes = sorted({path for task in plan["tasks"] for path in task["allowed_paths"]})
        if (value.get("version") != 1 or value["checks"] != checked or value["candidate"] != checked["candidate"]
                or value["inputs"] != self.final_history_inputs(rid) or value["scopes"] != scopes
                or self.store.checkpoint_get_db(db, rid, value["key"]) != value["record"]):
            raise StateConflict("Final review source-history producer or original inputs changed")
        manifest = self.require_publication_artifact(value["record"]["artifact"], value["manifest"])
        ref = CandidateRef.model_validate(value["candidate"])
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            actual_source = tree_hash(Path(ref.source))
        if (manifest.get("version") != 4 or manifest.get("scope") != scopes or manifest.get("source_hash") != actual_source):
            raise StateConflict("Final review source history no longer describes its exact source")
        if value["objects"] != sorted({digest(item): item for item in references(manifest)}.values(), key=digest):
            raise StateConflict("Final review source history lost its original complete artifact set")
        for reference in value["objects"]:
            try:
                self.artifacts.bytes(reference)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise StateConflict("Final review source-history artifact is missing or corrupt") from exc
        for label, commit in value["record"]["anchors"].items():
            selected = value["inputs"]["baseline"] if label == "baseline" else label
            if observe_git(self.engine.project, "rev-parse", "--verify", selected + "^{commit}") != commit:
                raise StateConflict("Final review source-history Git anchor changed")
        return value["record"]

    def final_review_materials(self, db, rid, key):
        """Use the normal final review's source, design and verification materials."""
        from .preview_evidence import PreviewEvidence
        from .profiles import ProjectProfile
        values = self.require_final_checks(db, rid, key)
        _, pending, ref, environment, plan, commands, checks, production, result = values
        if not result["passed"]:
            raise StateConflict("Failed final checks cannot authorize an independent acceptance review")
        if (ProjectProfile.detect(Path(ref.source), self.engine.config.load().project_profile).has_frontend
                and not pending["request"]["specification"].get("frontend")):
            from .engine import Replan
            raise Replan("clarify", "Implementation introduced a frontend without a prototype and browser verification contract")
        if pending["request"]["specification"].get("frontend"):
            raise StateConflict("Final continuation still requires its separately bound browser observation")
        context = {**pending["request"], "verification_contract": self.engine._verification_contract(commands),
            "verification_observation": self.engine._verification_observation(commands, checks, environment, production),
            **self.engine._task_design_context(rid, Path(ref.source), db=db),
            "source_history": self.require_final_review_history(db, rid, key),
            "preview_contracts": PreviewEvidence(self.engine).contracts(rid, plan),
            "project": self.engine.contexts.build(Path(ref.source)), "evidence": result["checks"],
            "implemented_visuals": [],
            "approved_prototype_visuals": pending["request"].get("prototype_approval", {}).get("visuals", [])}
        return ref, context, result

    def require_final_review_receipt(self, rid, key, *, db=None):
        """Fail early on lost completed proof; this never replaces input checks."""
        operation = key + "/final-review"
        with authority_read_snapshot(self.store, db) as connection:
            result = self.store.checkpoint_get_db(connection, rid, operation)
            if not result:
                raise StateConflict("Final review has no completed original consumer")
            pointer = self.store.checkpoint_get_db(connection, rid, operation + "/input")
            frozen = self.require_publication_artifact(pointer)
            invocation = self.store.checkpoint_get_db(connection, rid, "invocation/" + operation)
            if (result.get("version") != 1 or result.get("input") != pointer
                    or result.get("candidate") != frozen.get("candidate") or result.get("checks") != frozen.get("checks")
                    or invocation != result.get("invocation") or not invocation
                    or invocation.get("result") != result.get("review")
                    or self.require_publication_artifact(invocation["artifact"]) != result["review"]
                    or self.store.checkpoint_get_db(connection, rid, operation + "/history") != frozen.get("history")):
                raise StateConflict("Completed final review lost its original input/invocation/artifact")
            authority = self.engine.authority.receipt(rid, result["review"])
            if (authority != result.get("authority") or authority["operation"] != operation
                    or authority["basis"] != frozen["request"]["controller_review_basis"]):
                raise StateConflict("Completed final review lost its original authority")
            transport = result.get("transport")
            if invocation.get("recovered_from"):
                from .candidate_workspace import source_identity_scope
                from .review_authority import review_schema
                ref = CandidateRef.model_validate(frozen["candidate"])
                data = self.candidates.record(ref)
                schema = review_schema(ReviewResult, bool(frozen["request"]["controller_review_basis"].get("revision")))
                with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                    if self.final_review_transport(rid, operation, invocation, ref, frozen["request"], schema) != transport:
                        raise StateConflict("Completed final review lost its actual corrected transport")
            elif transport == {"mode": "synthetic_shared_adapter", "provider_result": None}:
                if invocation.get("provider_receipt") is not None or self.store.checkpoint_get_db(
                        connection, rid, "provider-result/" + operation) is not None:
                    raise StateConflict("Completed synthetic review acquired another transport receipt")
            elif (not isinstance(transport, dict) or transport.get("mode") != "native_transport"
                    or transport.get("receipt") != invocation.get("provider_receipt")
                    or self.store.checkpoint_get_db(connection, rid, "provider-result/" + operation) != transport.get("provider_result")):
                raise StateConflict("Completed final review lost its original transport completion")
            if isinstance(transport, dict) and transport.get("mode") == "native_transport":
                self.engine.sandbox.confirm_record(transport["receipt"]["cleanup_record"])
            if invocation.get("cleanup_record"):
                self.engine.sandbox.confirm_record(invocation["cleanup_record"])
            self.require_final_review_history(connection, rid, key)
            return result

    async def review_final_candidate(self, rid, key):
        """Run only the independent review; acceptance/publication stay downstream."""
        from .candidate_workspace import source_identity_scope
        if self.store.get(rid, key + "/final-review") is not None:
            self.require_final_review_receipt(rid, key)
        await self.check_final_candidate(rid, key)
        self.prepare_final_review_history(rid, key)
        with authority_read_snapshot(self.store) as db:
            ref, context, checked = self.final_review_materials(db, rid, key)
        operation = key + "/final-review"
        access = self.engine._final_review_access(ref)
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            request, schema = self.engine._prepare_invocation_context("verify", context, ReviewResult,
                Path(ref.source), rid, operation, access)
            value = {"version": 1, "candidate": ref.model_dump(), "checks": checked,
                "operation": operation, "access": access.model_dump(), "request": request,
                "history": self.store.get(rid, operation + "/history")}
            pointer = self.store.get(rid, operation + "/input")
            if pointer is None:
                if self.store.get(rid, operation) is not None:
                    raise StateConflict("Completed final review lost its original input; do not reproduce it")
                pointer = self.artifacts.put(value, "delivery_final_review_input")
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if (self.final_review_materials(db, rid, key) != (ref, context, checked)
                            or self.store.checkpoint_get_db(db, rid, operation + "/input") is not None):
                        raise StateConflict("Final review materials changed before reservation")
                    self.require_publication_artifact(pointer, value)
                    self.store._put(db, rid, operation + "/input", pointer)
            self.require_publication_artifact(pointer, value)
            def current(db=None):
                with authority_read_snapshot(self.store, db) as connection:
                    if (self.store.checkpoint_get_db(connection, rid, operation + "/input") != pointer
                            or self.store.checkpoint_get_db(connection, rid, operation + "/history") != value["history"]
                            or self.final_review_materials(connection, rid, key) != (ref, context, checked)):
                        raise StateConflict("Final review lost its original input, checks or owner")
                    self.require_publication_artifact(pointer, value)
                    normalized, current_schema = self.engine._prepare_invocation_context("verify", context, ReviewResult,
                        Path(ref.source), rid, operation, access)
                    if normalized != request or current_schema.model_json_schema() != schema.model_json_schema():
                        raise StateConflict("Final review request or authority changed")
            current.request = (request, schema.model_json_schema())
            current()
            completed = self.store.get(rid, operation)
            cached = self.invocation_receipt(rid, "verify", operation, ref, access, request, schema,
                correction_pending=completed is None)
            if cached and cached.get("recovered_from") and completed is None:
                from .delivery_review_correction import corrected_receipt, reconcile
                _, _, recovery_key, recovery = corrected_receipt(self.engine, rid, "verify", operation, request, schema,
                    Path(ref.source), access, cached, require_completed=False)
                token = _final_review_dispatch.set((current, rid, ref, access, operation))
                try:
                    reconcile(self.engine, rid, current, cached, recovery_key, recovery, access)
                finally:
                    _final_review_dispatch.reset(token)
            if completed is not None and cached is None:
                raise StateConflict("Completed final review lost its original invocation; do not repeat it")
            token = _final_review_dispatch.set((current, rid, ref, access, operation))
            try:
                review = (schema.model_validate(cached["result"]) if cached is not None else
                    await self.engine._invoke("verify", context, ReviewResult, Path(ref.source), rid, operation,
                        fresh=True, interactive_retry=False, workspace_access=access))
            finally:
                _final_review_dispatch.reset(token)
            invocation = self.invocation_receipt(rid, "verify", operation, ref, access, request, schema)
            if (invocation is None or invocation["result"] != review.model_dump()
                    or cached is not None and cached != invocation):
                raise StateConflict("Final review changed its exact original response")
            authority = self.engine.authority.receipt(rid, review.model_dump())
            result = {"version": 1, "input": pointer, "candidate": ref.model_dump(), "checks": checked,
                "review": review.model_dump(), "invocation": invocation, "authority": authority,
                "transport": self.final_review_transport(rid, operation, invocation, ref, request, schema)}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current(db)
                if (self.store.checkpoint_get_db(db, rid, "invocation/" + operation) != invocation
                        or self.invocation_receipt(rid, "verify", operation, ref, access, request, schema) != invocation
                        or self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(review.model_dump())) != authority
                        or self.invocation_transport(rid, operation, invocation,
                            stage="verify", request=request, schema=schema, workspace=Path(ref.source)) != result["transport"]
                        or self.store.checkpoint_get_db(db, rid, operation) not in (None, result)):
                    raise StateConflict("Final review evidence changed before its completed publication")
                self.store._put(db, rid, operation, result)
        return result

    def require_final_review_result(self, db, rid, key):
        """Full current-input consumption for gates, never just the saved verdict."""
        from .candidate_workspace import source_identity_scope
        result = self.require_final_review_receipt(rid, key, db=db)
        ref, context, checked = self.final_review_materials(db, rid, key)
        operation, access = key + "/final-review", self.engine._final_review_access(ref)
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            request, schema = self.engine._prepare_invocation_context("verify", context, ReviewResult,
                Path(ref.source), rid, operation, access)
            value = {"version": 1, "candidate": ref.model_dump(), "checks": checked,
                "operation": operation, "access": access.model_dump(), "request": request,
                "history": self.store.checkpoint_get_db(db, rid, operation + "/history")}
            self.require_publication_artifact(result["input"], value)
            invocation = self.invocation_receipt(rid, "verify", operation, ref, access, request, schema)
            if (invocation != result["invocation"] or self.engine.authority.receipt(rid, result["review"]) != result["authority"]
                    or self.invocation_transport(rid, operation, invocation,
                        stage="verify", request=request, schema=schema, workspace=Path(ref.source)) != result["transport"]):
                raise StateConflict("Final acceptance lost its original full independent review")
        return ref, result

    def final_acceptance_state(self, db, rid, key, pointer):
        """Derive only actual owned gate/acceptance postimages from frozen input."""
        ref, reviewed = self.require_final_review_result(db, rid, key)
        actual = self.final_acceptance_projection(db, rid, key, pointer)
        if actual[0] != ref or actual[1]["review"] != reviewed:
            raise StateConflict("Final acceptance projection changed its fully verified review")
        return actual

    def final_acceptance_projection(self, db, rid, key, pointer):
        """Exact own afterimage only; callers still require full current inputs."""
        ref, value, expected, completed = self.final_acceptance_base(db, rid, key, pointer)
        if completed is not None:
            expected = self.final_git_projection(db, rid, key, expected)
        if self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != expected:
            raise StateConflict("Final candidate changed outside its exact gate/acceptance postimages")
        return ref, value, expected, completed

    def final_acceptance_base(self, db, rid, key, pointer):
        """Original acceptance facts, before later owned Git/checkout transitions."""
        name = key + "/final-acceptance"
        value = self.require_publication_artifact(pointer)
        ref = CandidateRef.model_validate(value["candidate"])
        reviewed = self.require_final_review_receipt(rid, key, db=db)
        pending = self.store.checkpoint_get_db(db, rid, key + "/final-preparation")
        if (self.store.checkpoint_get_db(db, rid, name + "/input") != pointer
                or value.get("version") != 1 or value["candidate"] != ref.model_dump()
                or value["review"] != reviewed or not reviewed["review"]["approved"]
                or value["metadata"] != pending["metadata"] or value["before"]["ref"] != ref.model_dump()
                or value["before"]["spec"] != pending["spec"]):
            raise StateConflict("Final acceptance changed its original metadata, source, review or input")
        bodies = {"formal_checks": {"binding": reviewed["checks"]["execution"], "checks": reviewed["checks"]["checks"], "owner": key},
                  "final_review": {**reviewed["invocation"], "owner": key}}
        expected = deepcopy(value["before"])
        if (expected.get("acceptance") or expected.get("commit")
                or {"formal_checks", "final_review"} & expected.get("gates", {}).keys()):
            raise StateConflict("Final acceptance cannot adopt gates predating its original reservation")
        for gate in ("formal_checks", "final_review"):
            kind = "candidate_formal_checks" if gate == "formal_checks" else "candidate_final_review"
            if value["evidence"][gate] != self.artifacts.reference(bodies[gate], kind):
                raise StateConflict("Final gate evidence differs from its exact original producer identity")
            self.require_publication_artifact(value["evidence"][gate], bodies[gate])
            published = self.store.checkpoint_get_db(db, rid, name + "/gates/" + gate)
            if published is None:
                if gate == "formal_checks" and self.store.checkpoint_get_db(db, rid, name + "/gates/final_review") is not None:
                    raise StateConflict("Final gate publication lost its original preceding checks gate")
                continue
            body = {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": gate, "passed": True,
                "evidence": [value["evidence"][gate]], "spec_hash": digest(expected["spec"])}
            if published != {"version": 1, "input": pointer, "gate": published.get("gate")}:
                raise StateConflict("Final gate producer changed its exact owner/input")
            self.require_publication_artifact(published["gate"], body)
            if published["gate"] != self.artifacts.reference(body, "candidate_gate"):
                raise StateConflict("Final gate receipt differs from its fixed producer output")
            expected.setdefault("gate_history", []).append(published["gate"])
            expected["gates"] = {**expected.get("gates", {}), gate: published["gate"]}
        completed = self.store.checkpoint_get_db(db, rid, name)
        if completed is not None:
            if not all(self.store.checkpoint_get_db(db, rid, name + "/gates/" + gate)
                       for gate in ("formal_checks", "final_review")):
                raise StateConflict("Completed final acceptance lost an original gate producer")
            if completed != {"version": 1, "input": pointer, "candidate": ref.model_dump(), "acceptance": completed.get("acceptance")}:
                raise StateConflict("Final acceptance consumer changed its exact original input")
            receipt = self.require_publication_artifact(completed["acceptance"])
            metadata = self.artifacts.reference(value["metadata"], "accepted_candidate_metadata")
            if (receipt != {"version": 1, "candidate": ref.id, "seal": ref.seal, "spec_hash": digest(expected["spec"]),
                    "metadata": metadata, "gates": expected["gates"], "contracts": expected["spec"]["contracts"]}
                    or completed["acceptance"] != self.artifacts.reference(receipt, "candidate_acceptance")
                    or self.require_publication_artifact(metadata) != value["metadata"]):
                raise StateConflict("Final acceptance receipt changed its original metadata/contracts/gates")
            expected.update(status="ACCEPTED", acceptance=completed["acceptance"])
        return ref, value, expected, completed

    async def accept_final_candidate(self, rid, key):
        """Publish normal gates and one same-source acceptance, without Git."""
        reviewed = await self.review_final_candidate(rid, key)
        if not reviewed["review"]["approved"]:
            raise StateConflict("Rejected final review cannot accept the retained candidate")
        name, ref = key + "/final-acceptance", CandidateRef.model_validate(reviewed["candidate"])
        pointer = self.store.get(rid, name + "/input")
        if pointer is None:
            before = self.candidates.record(ref)
            metadata = self.store.get(rid, key + "/final-preparation")["metadata"]
            evidence = {"formal_checks": self.artifacts.put({"binding": reviewed["checks"]["execution"],
                "checks": reviewed["checks"]["checks"], "owner": key}, "candidate_formal_checks"),
                "final_review": self.artifacts.put({**reviewed["invocation"], "owner": key}, "candidate_final_review")}
            value = {"version": 1, "candidate": ref.model_dump(), "before": before,
                "metadata": metadata, "review": reviewed, "evidence": evidence}
            pointer = self.artifacts.put(value, "delivery_final_acceptance_input")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.require_final_review_result(db, rid, key) != (ref, reviewed)
                        or self.store.checkpoint_get_db(db, rid, name + "/input") is not None
                        or self.store.checkpoint_get_db(db, rid, key + "/final-preparation")["metadata"] != metadata
                        or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != before):
                    raise StateConflict("Final acceptance changed before its original reservation")
                self.require_publication_artifact(pointer, value)
                self.require_publication_artifact(evidence["formal_checks"], {"binding": reviewed["checks"]["execution"],
                    "checks": reviewed["checks"]["checks"], "owner": key})
                self.require_publication_artifact(evidence["final_review"], {**reviewed["invocation"], "owner": key})
                if (evidence["formal_checks"] != self.artifacts.reference({"binding": reviewed["checks"]["execution"],
                        "checks": reviewed["checks"]["checks"], "owner": key}, "candidate_formal_checks")
                        or evidence["final_review"] != self.artifacts.reference({**reviewed["invocation"], "owner": key}, "candidate_final_review")):
                    raise StateConflict("Final acceptance evidence changed its fixed producer identity")
                if before.get("acceptance") or before.get("commit") or {"formal_checks", "final_review"} & before.get("gates", {}).keys():
                    raise StateConflict("Unowned final gates cannot become an acceptance input")
                self.store._put(db, rid, name + "/input", pointer)
        token = _final_acceptance.set((self, rid, key, pointer))
        try:
            for gate in ("formal_checks", "final_review"):
                with authority_read_snapshot(self.store) as db:
                    _, value, before, completed = self.final_acceptance_state(db, rid, key, pointer)
                    known = self.store.checkpoint_get_db(db, rid, name + "/gates/" + gate)
                if completed is not None:
                    return completed
                if known is not None:
                    continue
                def publish_gate(candidate, after, receipt, selected=gate, previous=before):
                    with self.store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        _, original, expected, _ = self.final_acceptance_state(db, rid, key, pointer)
                        wanted = deepcopy(previous)
                        wanted.setdefault("gate_history", []).append(receipt)
                        wanted["gates"] = {**wanted.get("gates", {}), selected: receipt}
                        body = {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": selected, "passed": True,
                            "evidence": [original["evidence"][selected]], "spec_hash": digest(previous["spec"])}
                        if (candidate != ref or expected != previous or after != wanted
                                or self.store.checkpoint_get_db(db, rid, name + "/gates/" + selected) is not None):
                            raise StateConflict("Final gate changed before its exact publication")
                        self.require_publication_artifact(receipt, body)
                        if receipt != self.artifacts.reference(body, "candidate_gate"):
                            raise StateConflict("Final gate publication changed its fixed receipt identity")
                        self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
                        self.store._put(db, rid, name + "/gates/" + selected, {"version": 1, "input": pointer, "gate": receipt})
                self.candidates.retain_gate(ref, gate, [value["evidence"][gate]], passed=True, publication=publish_gate)
            with authority_read_snapshot(self.store) as db:
                _, value, before, _ = self.final_acceptance_state(db, rid, key, pointer)
            def publish_acceptance(candidate, after, receipt):
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    _, original, expected, _ = self.final_acceptance_state(db, rid, key, pointer)
                    wanted = {**before, "status": "ACCEPTED", "acceptance": receipt}
                    body = self.require_publication_artifact(receipt)
                    metadata = self.artifacts.reference(original["metadata"], "accepted_candidate_metadata")
                    if (candidate != ref or expected != before or after != wanted
                            or body != {"version": 1, "candidate": ref.id, "seal": ref.seal, "spec_hash": digest(before["spec"]),
                                "metadata": metadata, "gates": before["gates"], "contracts": before["spec"]["contracts"]}
                            or receipt != self.artifacts.reference(body, "candidate_acceptance")
                            or self.require_publication_artifact(body["metadata"]) != original["metadata"]):
                        raise StateConflict("Final acceptance changed before its exact publication")
                    self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
                    self.store._put(db, rid, name, {"version": 1, "input": pointer,
                        "candidate": ref.model_dump(), "acceptance": receipt})
            self.candidates.accept(ref, value["metadata"], publication=publish_acceptance)
            with authority_read_snapshot(self.store) as db:
                return self.final_acceptance_state(db, rid, key, pointer)[-1]
        finally:
            _final_acceptance.reset(token)

    def require_final_git_input(self, db, rid, key, pointer, *, proposed=None):
        """Read the exact accepted input before any private index/object write."""
        from .candidate_workspace import directory_identity
        from .workspace import CandidateGit
        name = key + "/final-git"
        value = self.require_publication_artifact(pointer, proposed)
        acceptance_input = self.store.checkpoint_get_db(db, rid, key + "/final-acceptance/input")
        ref, _, before, accepted = self.final_acceptance_state(db, rid, key, acceptance_input)
        if accepted is None:
            raise StateConflict("Final Git reservation requires its original accepted, uncommitted source")
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / rid / ref.id)
        expected = {"version": 1, "run": rid, "owner": key, "acceptance_input": acceptance_input,
            "acceptance": accepted, "before": before if proposed is not None else value["before"],
            "repository": {"path": str(controller.git_dir), "identity": directory_identity(controller.git_dir)},
            "control": {"path": str(controller.control), "identity": directory_identity(controller.control),
                        "index": str(controller.index)},
            "message": "aa2: verified delivery after design continuation"}
        if value != expected:
            raise StateConflict("Final Git input changed its accepted source/repository/control/owner")
        if proposed is not None:
            if before["status"] != "ACCEPTED" or before.get("commit_intent") or before.get("commit"):
                raise StateConflict("Final Git cannot freeze an input after an unknown earlier write")
        elif self.store.checkpoint_get_db(db, rid, name + "-input") != pointer:
            raise StateConflict("Final Git reservation lost its exact independent input")
        return value

    def final_git_projection(self, db, rid, key, accepted, *, proposed=None, intent_receipt=None, include_handoff=True):
        """Read only the exact fixed Git postimage; never create tree/commit/ref."""
        from .candidate_workspace import directory_identity
        from .workspace import CandidateGit
        name = key + "/final-git"
        pointer = self.store.checkpoint_get_db(db, rid, name + "-input")
        actual = self.store.checkpoint_get_db(db, rid, name)
        if pointer is None and actual is None and proposed is None:
            return accepted
        value = self.require_publication_artifact(pointer)
        ref = CandidateRef.model_validate(accepted["ref"])
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / rid / ref.id, readonly=True)
        if (value.get("version") != 1 or value.get("run") != rid or value.get("owner") != key
                or value.get("before") != accepted
                or value.get("acceptance_input") != self.store.checkpoint_get_db(db, rid, key + "/final-acceptance/input")
                or value.get("acceptance") != self.store.checkpoint_get_db(db, rid, key + "/final-acceptance")
                or value.get("repository") != {"path": str(controller.git_dir), "identity": directory_identity(controller.git_dir)}
                or value.get("control") != {"path": str(controller.control), "identity": directory_identity(controller.control), "index": str(controller.index)}
                or value.get("message") != "aa2: verified delivery after design continuation"):
            raise StateConflict("Final Git projection lost its original accepted input/repository/control/owner")
        journal = proposed if proposed is not None else actual
        if journal == {"version": 1, "phase": "reserved", "input": pointer}:
            return accepted
        if not isinstance(journal, dict) or journal.get("phase") not in {"intent", "committed"}:
            raise StateConflict("Final Git outcome is missing/unknown; preserve without replay")
        producer = intent_receipt or self.store.checkpoint_get_db(db, rid, name + "-intent")
        intent = journal.get("intent")
        if (self.require_publication_artifact(producer) != {"version": 1, "input": pointer, "intent": intent}
                or journal.get("intent_receipt") != producer
                or not isinstance(intent, dict)
                or set(intent) != {"version", "seal", "acceptance", "tree", "parents", "message", "date", "ref", "before"}
                or intent["version"] != 1 or intent["seal"] != ref.seal or intent["acceptance"] != accepted["acceptance"]
                or intent["parents"] != [accepted["baseline"]["commit"]] or intent["message"] != value["message"] + "\n"
                or intent["before"] != "" or intent["ref"] != f"refs/aa2/{rid}/candidates/{ref.id}"):
            raise StateConflict("Final Git fixed intent changed its source, parents, message or producer")
        seal = self.candidates.verify_seal(ref, ref.seal)
        controller.require_tree(intent["tree"], accepted["baseline"], seal, self.artifacts)
        controller.require_checkout_bytes(intent["tree"], seal)
        result = deepcopy(accepted)
        result["commit_intent"] = intent
        shape = {"version": 1, "phase": journal["phase"], "input": pointer,
            "intent": intent, "intent_receipt": producer}
        current_ref = controller.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip()
        if current_ref:
            controller.require_commit(intent, current_ref)
        if journal["phase"] == "committed":
            commit = journal.get("commit")
            controller.require_commit(intent, commit)
            if current_ref != commit:
                raise StateConflict("Completed final Git private ref is missing or changed")
            shape["commit"] = commit
            result.update(status="COMMITTED", commit=commit)
        if journal != shape:
            raise StateConflict("Final Git journal contains an unrelated postimage")
        if journal["phase"] == "committed" and include_handoff:
            result, _ = self.final_handoff_projection(db, rid, key, result)
        return result

    async def commit_final_candidate(self, rid, key):
        """Ordinary fixed-intent private Git commit, without integration handoff."""
        from .workspace import CandidateGit
        pointer, value = await self.reserve_final_git(rid, key)
        ref, name = CandidateRef.model_validate(value["before"]["ref"]), key + "/final-git"
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / rid / ref.id)
        def require_inputs(db):
            if self.require_final_git_input(db, rid, key, pointer) != value:
                raise StateConflict("Final private commit changed its frozen input")
            return self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id)
        def publish(current_ref, after):
            original = self.store.get(rid, name)
            receipt = (self.artifacts.put({"version": 1, "input": pointer, "intent": after.get("commit_intent")},
                "candidate_commit_intent") if original["phase"] == "reserved" else None)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                before = require_inputs(db)
                if current_ref != ref or self.store.checkpoint_get_db(db, rid, name) != original:
                    raise StateConflict("Final Git journal changed before candidate publication")
                if original["phase"] == "reserved":
                    if self.store.checkpoint_get_db(db, rid, name + "-intent") is not None:
                        raise StateConflict("Final Git already has another fixed intent")
                    updated = {**original, "phase": "intent", "intent": after.get("commit_intent"), "intent_receipt": receipt}
                elif original["phase"] == "intent":
                    updated = {**original, "phase": "committed", "commit": after.get("commit")}
                else:
                    raise StateConflict("Completed final Git is consumed read-only")
                expected = self.final_git_projection(db, rid, key, value["before"], proposed=updated, intent_receipt=receipt)
                if after != expected or before != self.final_git_projection(db, rid, key, value["before"]):
                    raise StateConflict("Final private Git attempted an unrelated source afterimage")
                if receipt is not None:
                    self.store._put(db, rid, name + "-intent", receipt)
                self.store._put(db, rid, name, updated)
                self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
        def before_git(current_ref, data, *args):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if current_ref != ref or require_inputs(db) != data:
                    raise StateConflict("Final source or fixed intent changed before private Git")
        with authority_read_snapshot(self.store) as db:
            data = require_inputs(db)
            journal = self.store.checkpoint_get_db(db, rid, name)
        if journal["phase"] == "committed":
            return ref, journal["commit"]
        if journal["phase"] == "intent":
            commit = controller.run("for-each-ref", "--format=%(objectname)", journal["intent"]["ref"]).decode().strip()
            if commit:
                publish(ref, {**data, "status": "COMMITTED", "commit": commit})
                return ref, commit
        commit = self.engine.workspaces.accept_candidate(self.candidates, ref, data["acceptance"], value["message"],
            publication=publish, before_tree=before_git, before_commit=before_git)
        return ref, commit

    async def reserve_final_git(self, rid, key):
        """Freeze the next private Git operation; do not build a tree or commit."""
        accepted = await self.accept_final_candidate(rid, key)
        name = key + "/final-git"
        pointer, journal = self.store.get(rid, name + "-input"), self.store.get(rid, name)
        if pointer is not None or journal is not None:
            if pointer is None or journal is None:
                raise StateConflict("Final Git lost part of its original reservation; do not recreate it")
            with authority_read_snapshot(self.store) as db:
                return pointer, self.require_final_git_input(db, rid, key, pointer)
        from .candidate_workspace import directory_identity
        from .workspace import CandidateGit
        ref = CandidateRef.model_validate(accepted["candidate"])
        before = self.candidates.record(ref)
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / rid / ref.id)
        value = {"version": 1, "run": rid, "owner": key,
            "acceptance_input": self.store.get(rid, key + "/final-acceptance/input"), "acceptance": accepted, "before": before,
            "repository": {"path": str(controller.git_dir), "identity": directory_identity(controller.git_dir)},
            "control": {"path": str(controller.control), "identity": directory_identity(controller.control), "index": str(controller.index)},
            "message": "aa2: verified delivery after design continuation"}
        pointer = self.artifacts.put(value, "delivery_final_git_input")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, rid, name) is not None
                    or self.store.checkpoint_get_db(db, rid, name + "-input") is not None):
                raise StateConflict("Final Git reservation changed before its original publication")
            self.require_final_git_input(db, rid, key, pointer, proposed=value)
            self.store._put(db, rid, name + "-input", pointer)
            self.store._put(db, rid, name, {"version": 1, "phase": "reserved", "input": pointer})
        return pointer, value

    def final_handoff_projection(self, db, rid, key, committed, *, journal_override=None):
        """Exact ordinary FF before/after image, never a lineage-only exception."""
        from .candidate_task_handoff import snapshot
        from .skill_origin import observe_git
        name = key + "/final-handoff"
        pointer = self.store.checkpoint_get_db(db, rid, name + "-input")
        actual = self.store.checkpoint_get_db(db, rid, name)
        if pointer is None and actual is None and journal_override is None:
            return committed, None
        value = self.require_publication_artifact(pointer)
        frozen = self.require_publication_artifact(self.store.checkpoint_get_db(db, rid, key + "/final-input"))
        ref = CandidateRef.model_validate(committed["ref"])
        if (committed["status"] != "COMMITTED" or value.get("version") != 1
                or value.get("run") != rid or value.get("owner") != key or value.get("candidate") != committed
                or value.get("git_input") != self.store.checkpoint_get_db(db, rid, key + "/final-git-input")
                or value.get("git") != self.store.checkpoint_get_db(db, rid, key + "/final-git")
                or value.get("before") != frozen["scene"]
                or committed["baseline"]["commit"] != frozen["scene"]["head"]):
            raise StateConflict("Final handoff projection lost its original commit/source/beforeimage")
        intent = self.plan_handoff_intent({"integration": frozen["scene"]["path"], "base_commit": frozen["scene"]["head"]}, committed)
        if value["intent"] != intent:
            raise StateConflict("Final handoff changed its fixed ordinary FF intent")
        journal = journal_override if journal_override is not None else actual
        if not isinstance(journal, dict) or journal.get("phase") not in {"reserved", "intent", "completed"}:
            raise StateConflict("Final handoff outcome is unknown; preserve it without replay")
        phase = journal["phase"]
        shape = {"version": 1, "phase": phase, "input": pointer}
        expected = deepcopy(committed)
        if phase != "reserved":
            shape["intent"] = intent
            expected["handoff_intent"] = intent
        if phase == "completed":
            shape["receipt"] = {**intent, "status": "completed"}
            expected.update(status="INTEGRATED", handoff_receipt=shape["receipt"])
        if journal != shape:
            raise StateConflict("Final handoff journal has an unrelated source/receipt postimage")
        target = Path(intent["target"])
        head = observe_git(target, "rev-parse", "HEAD")
        if head == intent["before"]:
            if phase == "completed":
                raise StateConflict("Completed final handoff refuses user rollback; do not FF again")
            scene = snapshot(self.engine, target, head)
            if scene != value["before"]:
                raise StateConflict("Final handoff integration no longer matches its complete preimage")
        elif head == intent["commit"]:
            if phase == "reserved":
                raise StateConflict("Final integration moved before its durable handoff intent")
            seal = self.candidates.verify_seal(ref, ref.seal)
            self.engine.workspaces.verify_stage_checkout(target, intent, seal)
            scene = snapshot(self.engine, target, head)
            if any(scene[field] != value["before"][field] for field in ("path", "root", "marker", "marker_hash")):
                raise StateConflict("Final handoff replaced the original integration root/Git marker")
            for path, mode in scene["modes"].items():
                entry = seal.entries.get(path)
                if entry is not None:
                    wanted = entry["mode"]
                elif scene["entries"].get(path) == value["before"]["entries"].get(path):
                    wanted = value["before"]["modes"].get(path)
                else:
                    raise StateConflict("Final handoff inherited an unexplained source entry")
                if mode != wanted:
                    raise StateConflict("Final handoff mode differs from its verified source")
        else:
            raise StateConflict("Final handoff has a third user Git postimage; preserve it")
        if journal_override is None and self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != expected:
            raise StateConflict("Final handoff candidate differs from its exact journal phase")
        return expected, scene

    def final_handoff_frame(self, db, rid, key):
        pointer = self.store.checkpoint_get_db(db, rid, key + "/final-handoff-input")
        journal = self.store.checkpoint_get_db(db, rid, key + "/final-handoff")
        if pointer is None and journal is None:
            return None
        if pointer is None or journal is None:
            raise StateConflict("Final handoff lost one of its independent records")
        _, _, accepted, completed = self.final_acceptance_base(db, rid, key,
            self.store.checkpoint_get_db(db, rid, key + "/final-acceptance/input"))
        if completed is None:
            raise StateConflict("Final handoff has no original acceptance producer")
        committed = self.final_git_projection(db, rid, key, accepted, include_handoff=False)
        expected, scene = self.final_handoff_projection(db, rid, key, committed)
        value = self.require_publication_artifact(pointer)
        return {"input": pointer, "value": value, "candidate": expected, "scene": scene,
                "phase": journal["phase"], "after": scene["head"] == value["intent"]["commit"]}

    def require_final_handoff_input(self, db, rid, key, pointer, *, proposed=None):
        """Only the complete original integration preimage may reserve an FF."""
        from .candidate_task_handoff import snapshot
        value = self.require_publication_artifact(pointer, proposed)
        git_pointer = self.store.checkpoint_get_db(db, rid, key + "/final-git-input")
        self.require_final_git_input(db, rid, key, git_pointer)
        journal = self.store.checkpoint_get_db(db, rid, key + "/final-git")
        if not journal or journal.get("phase") != "committed":
            raise StateConflict("Final handoff requires its exact completed private commit")
        frozen = self.require_publication_artifact(self.store.checkpoint_get_db(db, rid, key + "/final-input"))
        target = Path(frozen["scene"]["path"])
        ref = CandidateRef.model_validate(value["candidate"]["ref"])
        current = self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id)
        original = value["candidate"]
        if (original["status"] != "COMMITTED" or original.get("handoff_intent") or original.get("handoff_receipt")
                or original["baseline"]["commit"] != frozen["scene"]["head"]):
            raise StateConflict("Final handoff cannot freeze an unrelated candidate/earlier Git result")
        frame = self.final_handoff_frame(db, rid, key) if proposed is None else None
        scene = frame["value"]["before"] if frame else snapshot(self.engine, target, frozen["scene"]["head"])
        intent = self.plan_handoff_intent({"integration": str(target), "base_commit": scene["head"]}, original)
        expected = {"version": 1, "run": rid, "owner": key, "git_input": git_pointer, "git": journal,
            "candidate": original, "before": frozen["scene"], "intent": intent}
        if scene != frozen["scene"] or value != expected or proposed is not None and current != original:
            raise StateConflict("Final handoff input changed its full integration/source/root/marker beforeimage")
        if proposed is None and (frame is None or frame["input"] != pointer):
            raise StateConflict("Final handoff lost its original input/reservation")
        return value

    async def reserve_final_handoff(self, rid, key):
        """Freeze ordinary handoff input; do not move integration HEAD."""
        ref, _ = await self.commit_final_candidate(rid, key)
        name = key + "/final-handoff"
        pointer, journal = self.store.get(rid, name + "-input"), self.store.get(rid, name)
        if pointer is not None or journal is not None:
            if pointer is None or journal is None:
                raise StateConflict("Final handoff lost half of its original reservation; do not recreate it")
            with authority_read_snapshot(self.store) as db:
                return pointer, self.require_final_handoff_input(db, rid, key, pointer)
        frozen = self.require_publication_artifact(self.store.get(rid, key + "/final-input"))
        current = self.candidates.record(ref)
        value = {"version": 1, "run": rid, "owner": key, "git_input": self.store.get(rid, key + "/final-git-input"),
            "git": self.store.get(rid, key + "/final-git"), "candidate": current, "before": frozen["scene"],
            "intent": self.plan_handoff_intent({"integration": frozen["scene"]["path"],
                "base_commit": frozen["scene"]["head"]}, current)}
        pointer = self.artifacts.put(value, "delivery_final_handoff_input")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, rid, name) is not None
                    or self.store.checkpoint_get_db(db, rid, name + "-input") is not None):
                raise StateConflict("Final handoff changed before its original input publication")
            self.require_final_handoff_input(db, rid, key, pointer, proposed=value)
            self.store._put(db, rid, name + "-input", pointer)
            self.store._put(db, rid, name, {"version": 1, "phase": "reserved", "input": pointer})
        return pointer, value

    async def handoff_final_candidate(self, rid, key):
        """Use the ordinary fixed FF, retaining only its exact durable images."""
        pointer, value = await self.reserve_final_handoff(rid, key)
        ref, name = CandidateRef.model_validate(value["candidate"]["ref"]), key + "/final-handoff"
        target, commit = Path(value["intent"]["target"]), value["intent"]["commit"]
        def require(db):
            if self.require_final_handoff_input(db, rid, key, pointer) != value:
                raise StateConflict("Final FF lost its frozen source/authority/input")
            frame = self.final_handoff_frame(db, rid, key)
            if frame is None or frame["input"] != pointer:
                raise StateConflict("Final FF lost its exact handoff frame")
            return frame
        def publish(current_ref, after):
            previous = self.store.get(rid, name)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                frame = require(db)
                if current_ref != ref or self.store.checkpoint_get_db(db, rid, name) != previous:
                    raise StateConflict("Final FF source/journal changed before publication")
                if previous["phase"] == "reserved":
                    updated = {**previous, "phase": "intent", "intent": value["intent"]}
                elif previous["phase"] == "intent":
                    updated = {**previous, "phase": "completed", "receipt": {**value["intent"], "status": "completed"}}
                else:
                    raise StateConflict("Completed final FF is consumed read-only")
                expected, _ = self.final_handoff_projection(db, rid, key, value["candidate"], journal_override=updated)
                if after != expected or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != frame["candidate"]:
                    raise StateConflict("Final FF attempted an unrelated candidate afterimage")
                self.store._put(db, rid, name, updated)
                self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
        def before_git(current_ref, data):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                frame = require(db)
                if current_ref != ref or frame["candidate"] != data:
                    raise StateConflict("Final FF changed source, owner or inputs before Git")
        with authority_read_snapshot(self.store) as db:
            frame = require(db)
            if frame["phase"] == "completed":
                return ref, commit
            if frame["phase"] == "intent" and frame["after"]:
                expected, _ = self.final_handoff_projection(db, rid, key, value["candidate"],
                    journal_override={"version": 1, "phase": "completed", "input": pointer,
                        "intent": value["intent"], "receipt": {**value["intent"], "status": "completed"}})
            else:
                expected = None
        if expected is not None:
            publish(ref, expected)
            with authority_read_snapshot(self.store) as db:
                if require(db)["phase"] != "completed":
                    raise StateConflict("Known final FF has no completed consumer publication")
            return ref, commit
        actual = self.engine.workspaces.handoff_candidate(self.candidates, ref, target,
            publication=publish, before_handoff=before_git)
        with authority_read_snapshot(self.store) as db:
            frame = require(db)
            if actual != commit or frame["phase"] != "completed":
                raise StateConflict("Final FF lacks its exact completed source/receipt")
        return ref, commit

    def final_verified_result(self, db, rid, key):
        """Build the complete final result from original, still-valid producers."""
        from .skill_origin import observe_git
        from .workspace import source_manifest, source_manifest_hash
        ref, reviewed = self.require_final_review_result(db, rid, key)
        values = self.require_final_checks(db, rid, key)
        _, pending, checked_ref, environment, plan, _, _, _, checked = values
        pointer = self.store.checkpoint_get_db(db, rid, key + "/final-acceptance/input")
        accepted_ref, _, candidate, acceptance = self.final_acceptance_state(db, rid, key, pointer)
        handoff_input = self.store.checkpoint_get_db(db, rid, key + "/final-handoff-input")
        self.require_final_handoff_input(db, rid, key, handoff_input)
        frame = self.final_handoff_frame(db, rid, key)
        if (ref != checked_ref or ref != accepted_ref or acceptance is None or not reviewed["review"]["approved"]
                or frame is None or frame["phase"] != "completed" or not frame["after"]
                or candidate != frame["candidate"] or candidate["status"] != "INTEGRATED" or not checked["checks"]):
            raise StateConflict("Final result requires its exact accepted and integrated source")
        binding = {"version": 1, "candidate": ref.model_dump(), "acceptance": candidate["acceptance"],
            "commit": candidate["commit"], "source_hash": checked["checks"][0]["source_hash"],
            "handoff": candidate["handoff_receipt"]}
        work = Path(frame["scene"]["path"])
        validation = digest([checked["execution"], checked["producer"]])
        result = {"identity_version": 3, "candidate": candidate["commit"],
            "candidate_tree": candidate["commit_intent"]["tree"], "work": str(work),
            "source_hash": source_manifest_hash(source_manifest(work, git_observer=observe_git)),
            "validation": validation, "candidate_binding": binding, "plan": plan.model_dump(),
            "environment": {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
                "resolution": environment.resolution}}
        return {"version": 1, "run": rid, "owner": key, "result": result,
            "final_input": self.store.checkpoint_get_db(db, rid, key + "/final-input"),
            "candidate": candidate, "acceptance": acceptance,
            "handoff_input": handoff_input, "handoff": self.store.checkpoint_get_db(db, rid, key + "/final-handoff"),
            "checks": checked, "review": reviewed, "metadata": pending["metadata"],
            "checkout_policy": self.engine.workspaces.checkout_policy(work, sorted(frame["scene"]["entries"]),
                git_observer=observe_git)}

    def require_final_verified(self, db, rid, key, *, proposed=None):
        pointer = self.store.checkpoint_get_db(db, rid, key + "/final-verified")
        value = self.require_publication_artifact(pointer) if proposed is None else proposed
        consumer = self.store.checkpoint_get_db(db, rid, key + "/final-checks/review-evidence")
        expected = {"phase": "consumed", "observation": digest(value["checks"]["checks"])}
        if proposed is None and consumer != expected:
            raise StateConflict("Verified final result lost its completed evidence consumer")
        if value != self.final_verified_result(db, rid, key):
            raise StateConflict("Verified final result lost its exact current source/evidence/owner")
        return value

    async def publish_final_verified(self, rid, key):
        """Consume the final observation atomically; journal adoption is separate."""
        from .review_evidence import ReviewEvidence
        name = key + "/final-verified"
        if self.store.get(rid, name) is not None:
            with authority_read_snapshot(self.store) as db:
                return self.require_final_verified(db, rid, key)
        consumer_key = key + "/final-checks/review-evidence"
        if (self.store.get(rid, consumer_key) or {}).get("phase") == "consumed":
            raise StateConflict("Completed final consumer lost its immutable result; do not reproduce it")
        if (self.store.get(rid, key + "/final-handoff") or {}).get("phase") != "completed":
            await self.handoff_final_candidate(rid, key)
        with authority_read_snapshot(self.store) as db:
            value = self.final_verified_result(db, rid, key)
            consumer = self.store.checkpoint_get_db(db, rid, consumer_key)
            if consumer != {"phase": "pending", "observation": digest(value["checks"]["checks"]),
                    "checks": value["checks"]["checks"]}:
                raise StateConflict("Final result requires its original pending review observation")
        pointer = self.artifacts.reference(value, "delivery_final_verified")
        with authority_read_snapshot(self.store) as db:
            registered = data_registered(db, rid, pointer)
            if registered:
                require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
        if not registered and self.artifacts.put(value, "delivery_final_verified") != pointer:
            raise StateConflict("Final result changed its original deterministic artifact identity")
        def publish(db, updates):
            if (updates or self.store.checkpoint_get_db(db, rid, name) is not None
                    or self.store.checkpoint_get_db(db, rid, consumer_key) != consumer):
                raise StateConflict("Final result changed before its original consumer publication")
            self.require_publication_artifact(pointer, value)
            require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
            self.require_final_verified(db, rid, key, proposed=value)
            return {name: pointer}
        ReviewEvidence(self.store).complete(rid, consumer_key, value["checks"]["checks"], publication=publish)
        with authority_read_snapshot(self.store) as db:
            return self.require_final_verified(db, rid, key)

    def final_adoption_input(self, db, rid, key):
        """Freeze the original journal and complete terminal-consumer beforeimage."""
        verified = self.require_final_verified(db, rid, key)
        cursor = self.store.checkpoint_get_db(db, rid, key)
        producer = self.store.checkpoint_get_db(db, rid, key + "/input")
        if not cursor or producer != {"version": 1, "input": cursor.get("input")}:
            raise StateConflict("Final adoption lost its original immutable owner input producer")
        original = self.require_publication_artifact(cursor["input"])
        journal = self.store.checkpoint_get_db(db, rid, "delivery/journal")
        adopted = self.final_adoption_projection(db, rid, key)
        if adopted is not None:
            if journal != adopted["after"]["delivery/journal"]:
                raise StateConflict("Adopted delivery journal lost its exact controlled postimage")
            journal = adopted["before"]["delivery/journal"]
        if (journal != original["journal"] or journal.get("phase") != "reintegrating"
                or not journal.get("incoming") or journal.get("publication_started")):
            raise StateConflict("Final adoption requires its exact original unpublished delivery journal")
        names = {"delivery/journal", "candidate/readme", "readme", "verify/identity", "verify/checks",
            "verify/review", "verify/review_identity", "verify/visuals", "verify/candidate", "verify/checkout_policy",
            "verify/review-evidence", "automation/final-round", "automation/progress/final", "rounds/final",
            "replanning/evidence/final-checks", "recovery/final-action"}
        action = self.store.checkpoint_get_db(db, rid, "recovery/final-action")
        if action:
            permit = self.store.checkpoint_get_db(db, rid, action)
            if not isinstance(permit, dict) or not permit.get("cycle_id"):
                raise StateConflict("Final adoption lost its existing action/cycle proof")
            names.update((action, "recovery/cycles/" + permit["cycle_id"]))
        before = {name: self.store.checkpoint_get_db(db, rid, name) for name in sorted(names)}
        for image in (self.final_progress_projection(db, rid, key), self.final_publication_projection(db, rid, key), adopted):
            if image is None:
                continue
            for name, original_value in image["before"].items():
                if before[name] != image["after"][name]:
                    raise StateConflict("Final adoption lost its exact owned consumer postimage")
                before[name] = original_value
        origins = {"origins": self.store.checkpoint_get_db(db, rid, "task_origins") or {},
            "budgets": {name.removeprefix("rounds/"): value for name, value in
                self.store.checkpoint_rows_db(db, rid, prefix="rounds/") if name != "rounds/delivery"}}
        return {"version": 1, "run": rid, "owner": key,
            "verified": self.store.checkpoint_get_db(db, rid, key + "/final-verified"),
            "original": cursor["input"], "original_producer": producer,
            "before": before, "origin_state": origins,
            "journal_after": {**journal, **verified["result"], "old": journal["incoming"], "phase": "ready"}}

    def require_final_adoption_input(self, db, rid, key, pointer):
        value = self.require_publication_artifact(pointer)
        started = self.store.checkpoint_get_db(db, rid, key + "/final-adoption/start")
        if started is not None and started != {"version": 1, "input": pointer, "value": value}:
            raise StateConflict("Final adoption lost its original once-only input start")
        if value != self.final_adoption_input(db, rid, key):
            raise StateConflict("Final adoption input lost its original result/journal/consumer/budget binding")
        return value

    async def reserve_final_adoption(self, rid, key):
        """Reserve the final journal CAS without publishing any terminal slots."""
        name = key + "/final-adoption/input"
        pointer = self.store.get(rid, name)
        if pointer is not None:
            with authority_read_snapshot(self.store) as db:
                return pointer, self.require_final_adoption_input(db, rid, key, pointer)
        if self.store.get(rid, key + "/final-verified") is None:
            await self.publish_final_verified(rid, key)
        with authority_read_snapshot(self.store) as db:
            started = self.store.checkpoint_get_db(db, rid, key + "/final-adoption/start")
            value = self.final_adoption_input(db, rid, key)
            pointer = self.artifacts.reference(value, "delivery_final_adoption_input")
            expected_start = {"version": 1, "input": pointer, "value": value}
            if started is not None and started != expected_start:
                raise StateConflict("Started final adoption cannot refresh its frozen beforeimage")
        if started is None:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.store.checkpoint_get_db(db, rid, key + "/final-adoption/start") is not None
                        or self.store.checkpoint_get_db(db, rid, name) is not None
                        or self.final_adoption_input(db, rid, key) != value):
                    raise StateConflict("Final adoption changed before its one-time start")
                self.store._put(db, rid, key + "/final-adoption/start", expected_start)
        with authority_read_snapshot(self.store) as db:
            if self.store.checkpoint_get_db(db, rid, key + "/final-adoption/start") != expected_start:
                raise StateConflict("Final adoption start changed before record production")
            registered = data_registered(db, rid, pointer)
            if registered:
                require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
        if not registered and self.artifacts.put(value, "delivery_final_adoption_input") != pointer:
            raise StateConflict("Final adoption input changed its fixed output identity")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, rid, name) is not None
                    or self.store.checkpoint_get_db(db, rid, key + "/final-adoption/start") != expected_start):
                raise StateConflict("Final adoption input already has another producer")
            require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
            self.require_final_adoption_input(db, rid, key, pointer)
            self.store._put(db, rid, name, pointer)
        return pointer, value

    def final_progress_input(self, db, rid, key):
        """Bind the ordinary final measurement to the actual accepted checks."""
        from .candidate_workspace import ExecutionBinding
        adoption_pointer = self.store.checkpoint_get_db(db, rid, key + "/final-adoption/input")
        adoption = self.require_final_adoption_input(db, rid, key, adoption_pointer)
        _, _, ref, environment, _, commands, checks, _, checked = self.require_final_checks(db, rid, key)
        binding = ExecutionBinding.model_validate(checked["execution"])
        observation = task_checks_observation(self.engine, ref, binding, environment, commands, checks)
        if not observation["comparable"]:
            raise StateConflict("Final progress requires its actual complete check observation")
        before = adoption["before"]
        counter = before["automation/final-round"]
        if counter is not None and (type(counter) is not int or counter < 0):
            raise StateConflict("Final observation counter has an unknown historical shape")
        after = (counter or 0) + 1
        token = ["final", after]
        receipt = "automation/observations/final/" + digest(token)
        existing = self.store.checkpoint_get_db(db, rid, receipt)
        completed = self.final_progress_projection(db, rid, key)
        if existing is not None and (completed is None or completed["after"].get(receipt) != existing):
            raise StateConflict("Final observation token already has an outcome; do not recount it")
        return {"version": 1, "run": rid, "owner": key, "adoption": adoption_pointer,
            "verified": adoption["verified"], "candidate": ref.model_dump(), "checks": checked,
            "token": token, "receipt": receipt, "observation": observation, "approved": True, "phase": "checks",
            "prior": before["automation/progress/final"], "legacy_budget": before["rounds/final"],
            "counter_before": counter, "counter_after": after}

    def require_final_progress_input(self, db, rid, key, pointer):
        value = self.require_publication_artifact(pointer)
        if value != self.final_progress_input(db, rid, key):
            raise StateConflict("Final progress input changed its actual observation or counter preimage")
        return value

    async def reserve_final_progress(self, rid, key):
        """Freeze one observation invocation; do not measure or advance gates."""
        name = key + "/final-progress/input"
        pointer = self.store.get(rid, name)
        if pointer is not None:
            with authority_read_snapshot(self.store) as db:
                return pointer, self.require_final_progress_input(db, rid, key, pointer)
        await self.reserve_final_adoption(rid, key)
        with authority_read_snapshot(self.store) as db:
            value = self.final_progress_input(db, rid, key)
            pointer = self.artifacts.reference(value, "delivery_final_progress_input")
            registered = data_registered(db, rid, pointer)
            if registered:
                require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
        if not registered and self.artifacts.put(value, "delivery_final_progress_input") != pointer:
            raise StateConflict("Final progress record changed its fixed identity")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.store.checkpoint_get_db(db, rid, name) is not None:
                raise StateConflict("Final progress already has another invocation input")
            self.require_final_progress_input(db, rid, key, pointer)
            require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
            self.store._put(db, rid, name, pointer)
        return pointer, value

    def final_progress_projection(self, db, rid, key, *, proposed=None):
        """Pure owned accounting image; full source/report validation remains required."""
        from .convergence import Convergence
        from .models import CheckResult, Command
        from .replanning import check_criteria
        record = proposed if proposed is not None else self.store.checkpoint_get_db(db, rid, key + "/final-progress/result")
        if record is None:
            return None
        pointer = self.store.checkpoint_get_db(db, rid, key + "/final-progress/input")
        value = self.require_publication_artifact(pointer)
        adoption_pointer = self.store.checkpoint_get_db(db, rid, key + "/final-adoption/input")
        adoption = self.require_publication_artifact(adoption_pointer)
        verified_pointer = self.store.checkpoint_get_db(db, rid, key + "/final-verified")
        verified = self.require_publication_artifact(verified_pointer)
        checked = verified["checks"]
        if (pointer != self.artifacts.reference(value, "delivery_final_progress_input")
                or adoption_pointer != self.artifacts.reference(adoption, "delivery_final_adoption_input")
                or verified_pointer != self.artifacts.reference(verified, "delivery_final_verified")
                or adoption["verified"] != verified_pointer
                or checked != self.store.checkpoint_get_db(db, rid, key + "/final-checks")
                or verified["review"] != self.store.checkpoint_get_db(db, rid, key + "/final-review")
                or not checked["passed"] or not verified["review"]["review"]["approved"]):
            raise StateConflict("Final accounting lost its original approved/check producers")
        before = adoption["before"]
        counter = before["automation/final-round"]
        if counter is not None and (type(counter) is not int or counter < 0):
            raise StateConflict("Final accounting lost its original counter")
        token = ["final", (counter or 0) + 1]
        receipt_key = "automation/observations/final/" + digest(token)
        commands = [Command.model_validate(row) for row in checked["execution"]["commands"]]
        checks = [CheckResult.model_validate(row) for row in checked["checks"]]
        source = verified["result"]["candidate_binding"]["source_hash"]
        environment = verified["result"]["environment"]["fingerprint"]
        observation = {"criteria": check_criteria(commands, checks, source, environment),
            "progress_criteria": check_criteria(commands, checks, source, environment, process_exit=True),
            "source_hash": source, "environment_hash": environment, "comparable": True}
        expected_input = {"version": 1, "run": rid, "owner": key, "adoption": adoption_pointer,
            "verified": verified_pointer, "candidate": verified["candidate"]["ref"], "checks": checked,
            "token": token, "receipt": receipt_key, "observation": observation, "approved": True, "phase": "checks",
            "prior": before["automation/progress/final"], "legacy_budget": before["rounds/final"],
            "counter_before": counter, "counter_after": token[1]}
        if value != expected_input or not observation["criteria"]:
            raise StateConflict("Final accounting changed its source observation or token")
        prior = value["prior"] if value["prior"] is not None else (
            {"stalled": value["legacy_budget"]["stalled"]} if value["legacy_budget"] and value["legacy_budget"].get("stalled") else {})
        state, decision = Convergence.comparable_state(prior, observation, True, canonical=True, legacy_missing=True)
        state.update(observations=prior.get("observations", 0) + 1, last=decision)
        context = {"delivery_design_reentry": key, "input": pointer}
        receipt = {"token": token, "valid": True, "decision": decision, "version": 1, "state": state,
            "prior": value["prior"], "legacy_budget": value["legacy_budget"], "observation": observation,
            "approved": True, "phase": "checks", "context": context}
        expected = {"version": 1, "input": pointer, "receipt": receipt}
        if record != expected:
            raise StateConflict("Final accounting result differs from the ordinary unique measurement")
        return {"record": expected, "input": value,
            "before": {"automation/progress/final": value["prior"], "automation/final-round": counter},
            "after": {"automation/progress/final": state, "automation/final-round": token[1], receipt_key: receipt}}

    def require_final_progress_result(self, db, rid, key):
        projection = self.final_progress_projection(db, rid, key)
        if projection is None:
            raise StateConflict("Final progress lost its original completed owner result")
        if any(self.store.checkpoint_get_db(db, rid, name) != value for name, value in projection["after"].items()):
            raise StateConflict("Final progress lost its exact observation/state/counter afterimage")
        self.require_final_progress_input(db, rid, key, projection["record"]["input"])
        return projection["record"]

    def with_final_progress_expected(self, db, rid, key, expected, extra):
        """Every activation reader consumes the same strictly derived accounting image."""
        from .delivery_review_correction import project_controls

        project_controls(self.engine, db, rid, key, expected, extra)
        progress = self.final_progress_projection(db, rid, key)
        if progress is not None:
            for name, before in progress["before"].items():
                if name in expected and expected[name] != before:
                    raise StateConflict("Final progress cannot replace its original owner accounting input")
            expected.update(progress["after"])
            extra.extend(progress["after"])
        publication = self.final_publication_projection(db, rid, key)
        if publication is not None:
            for name, before in publication["before"].items():
                if name in expected and expected[name] != before:
                    raise StateConflict("Final publication cannot replace its original consumer input")
            expected.update(publication["after"])
            extra.extend(publication["after"])
        adopted = self.final_adoption_projection(db, rid, key)
        if adopted is not None:
            for name, before in adopted["before"].items():
                if name in expected and expected[name] != before:
                    raise StateConflict("Final journal adoption cannot replace its original delivery input")
            expected.update(adopted["after"])
            extra.extend(adopted["after"])
        return expected, extra

    async def observe_final_progress(self, rid, key):
        """Measure one actual final observation; no author round or delivery adoption."""
        name = key + "/final-progress/result"
        if self.store.get(rid, name) is not None:
            with authority_read_snapshot(self.store) as db:
                return self.require_final_progress_result(db, rid, key)
        pointer, value = await self.reserve_final_progress(rid, key)
        def publish(db, receipt):
            self.require_final_progress_input(db, rid, key, pointer)
            if self.store.checkpoint_get_db(db, rid, name) is not None:
                raise StateConflict("Final progress cannot publish another measurement")
            record = {"version": 1, "input": pointer, "receipt": receipt}
            projection = self.final_progress_projection(db, rid, key, proposed=record)
            return {name: projection["record"], "automation/final-round": value["counter_after"]}
        def replay(db, receipt):
            if self.require_final_progress_result(db, rid, key)["receipt"] != receipt:
                raise StateConflict("Final progress replay belongs to another owner")
        self.engine.convergence.observe(rid, "final", value["token"], value["observation"], approved=True,
            receipt_context={"delivery_design_reentry": key, "input": pointer}, publication=publish, replay=replay)
        with authority_read_snapshot(self.store) as db:
            return self.require_final_progress_result(db, rid, key)

    def final_publication_updates(self, value, verified):
        """Compile ordinary global consumers from the already-approved final result."""
        original = self.require_publication_artifact(value["preparation"])["pending"]
        pending = value["pending"]
        if (pending["spec"] != original["spec"] or pending["metadata"] != verified["metadata"]
                or pending["candidate"] != verified["candidate"]["ref"]
                or original["spec"] != verified["candidate"]["spec"]):
            raise StateConflict("Final global consumer lost its readonly preparation contract")
        if verified["result"]["plan"].get("preview") is not None:
            raise StateConflict("Final publication still requires its separately bound browser observation")
        progress = value["progress"]
        final = {"review": verified["review"]["review"], "checks": verified["checks"]["checks"],
            "review_identity": verified["review"]["invocation"]["identity"],
            "verification_identity": verified["result"]["validation"],
            "observation_round": progress["receipt"]["token"][1], "visuals": [], "visual_checkpoint": []}
        # Only normal preparation fields enter the global consumer. Private
        # unknown extensions cannot become workflow rules or recovery owners.
        consumer = {**original, **{name: pending[name] for name in
            ("candidate", "metadata", "static", "environment_completion", "exports")},
            "phase": "published", "final": final, "commit": verified["result"]["candidate"],
            "publication_binding": verified["result"]["candidate_binding"]}
        return {"candidate/readme": consumer, "readme": verified["metadata"],
            "verify/identity": final["verification_identity"], "verify/checks": final["checks"],
            "verify/review": final["review"], "verify/review_identity": final["review_identity"],
            "verify/visuals": [], "verify/candidate": verified["result"]["candidate_binding"],
            "verify/checkout_policy": verified["checkout_policy"],
            "verify/review-evidence": {"phase": "consumed", "observation": digest(final["checks"])},
            "replanning/evidence/final-checks": progress["receipt"]["observation"]}

    def final_publication_input(self, db, rid, key):
        measured = self.require_final_progress_result(db, rid, key)
        adoption_pointer = self.store.checkpoint_get_db(db, rid, key + "/final-adoption/input")
        adoption = self.require_final_adoption_input(db, rid, key, adoption_pointer)
        if adoption["before"]["recovery/final-action"] is not None:
            # The existing final recovery gate binds that action to its failed
            # source. A new continuation must not settle it without its own
            # matching failure/inspection reservation.
            raise StateConflict("Final continuation cannot settle an unmatched source-bound recovery action")
        return {"version": 1, "run": rid, "owner": key, "adoption": adoption_pointer,
            "verified": adoption["verified"], "progress": measured,
            "preparation": self.store.checkpoint_get_db(db, rid, key + "/final-preparation/input"),
            "pending": self.store.checkpoint_get_db(db, rid, key + "/final-preparation")}

    def require_final_publication_input(self, db, rid, key, pointer):
        value = self.require_publication_artifact(pointer)
        if value != self.final_publication_input(db, rid, key):
            raise StateConflict("Final publication changed its approved source or consumer reservation")
        return value

    def final_publication_projection(self, db, rid, key, *, proposed=None):
        """Exact global consumer image, independently of mutable current slots."""
        record = proposed if proposed is not None else self.store.checkpoint_get_db(db, rid, key + "/final-publication")
        if record is None:
            return None
        pointer = self.store.checkpoint_get_db(db, rid, key + "/final-publication/input")
        value = self.require_publication_artifact(pointer)
        adoption = self.require_publication_artifact(value["adoption"])
        verified = self.require_publication_artifact(value["verified"])
        progress = self.final_progress_projection(db, rid, key)
        if (pointer != self.artifacts.reference(value, "delivery_final_publication_input")
                or value.get("version") != 1 or value.get("run") != rid or value.get("owner") != key
                or value["adoption"] != self.store.checkpoint_get_db(db, rid, key + "/final-adoption/input")
                or value["verified"] != self.store.checkpoint_get_db(db, rid, key + "/final-verified")
                or adoption["verified"] != value["verified"] or adoption["before"]["recovery/final-action"] is not None
                or progress is None or value["progress"] != progress["record"]
                or value["preparation"] != self.store.checkpoint_get_db(db, rid, key + "/final-preparation/input")
                or value["pending"] != self.store.checkpoint_get_db(db, rid, key + "/final-preparation")):
            raise StateConflict("Final publication lost its independent input/progress/preparation producers")
        updates = self.final_publication_updates(value, verified)
        expected = {"version": 1, "input": pointer, "updates": updates}
        if record != expected:
            raise StateConflict("Final publication changed its normal exact consumer postimage")
        return {"record": expected, "input": value,
            "before": {name: adoption["before"][name] for name in updates}, "after": updates}

    async def publish_final_consumers(self, rid, key):
        """Publish readme/verify atomically, keeping journal adoption separate."""
        from .review_evidence import ReviewEvidence
        name = key + "/final-publication"
        if self.store.get(rid, name) is not None:
            with authority_read_snapshot(self.store) as db:
                return self.require_final_publication_result(db, rid, key)
        pointer = self.store.get(rid, name + "/input")
        if pointer is None:
            await self.observe_final_progress(rid, key)
            with authority_read_snapshot(self.store) as db:
                value = self.final_publication_input(db, rid, key)
                pointer = self.artifacts.reference(value, "delivery_final_publication_input")
                registered = data_registered(db, rid, pointer)
                if registered:
                    require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
            if not registered and self.artifacts.put(value, "delivery_final_publication_input") != pointer:
                raise StateConflict("Final publication input changed its deterministic identity")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if self.store.checkpoint_get_db(db, rid, name + "/input") is not None:
                    raise StateConflict("Final publication already has another input")
                self.require_final_publication_input(db, rid, key, pointer)
                require_registered_data(self.store, self.artifacts, db, rid, pointer, value)
                self.store._put(db, rid, name + "/input", pointer)
        with authority_read_snapshot(self.store) as db:
            value = self.require_final_publication_input(db, rid, key, pointer)
            verified = self.require_final_verified(db, rid, key)
        def publish(db, incoming):
            if incoming or self.store.checkpoint_get_db(db, rid, name) is not None:
                raise StateConflict("Final global consumers already belong to another publication")
            if self.require_final_publication_input(db, rid, key, pointer) != value:
                raise StateConflict("Final global publication changed its complete source/authority/evidence")
            record = {"version": 1, "input": pointer, "updates": self.final_publication_updates(value, verified)}
            image = self.final_publication_projection(db, rid, key, proposed=record)
            if any(self.store.checkpoint_get_db(db, rid, slot) != before for slot, before in image["before"].items()):
                raise StateConflict("Final global consumer beforeimage changed inside publication")
            return {**image["after"], name: record}
        ReviewEvidence(self.store).complete(rid, key + "/final-checks/review-evidence", verified["checks"]["checks"],
            source_candidate=verified["candidate"]["ref"], publication=publish)
        with authority_read_snapshot(self.store) as db:
            return self.require_final_publication_result(db, rid, key)

    def require_final_publication_result(self, db, rid, key):
        image = self.final_publication_projection(db, rid, key)
        if image is None or any(self.store.checkpoint_get_db(db, rid, name) != value for name, value in image["after"].items()):
            raise StateConflict("Final global consumers lost their exact completed publication")
        self.require_final_publication_input(db, rid, key, image["record"]["input"])
        return image["record"]

    def final_adoption_projection(self, db, rid, key, *, proposed=None):
        """The single original-journal successor, never an arbitrary live lineage."""
        record = proposed if proposed is not None else self.store.checkpoint_get_db(db, rid, key + "/final-adoption/result")
        if record is None:
            return None
        pointer = self.store.checkpoint_get_db(db, rid, key + "/final-adoption/input")
        value = self.require_publication_artifact(pointer)
        verified = self.require_publication_artifact(value["verified"])
        publication = self.final_publication_projection(db, rid, key)
        original = value["before"]["delivery/journal"]
        after = {**original, **verified["result"], "old": original["incoming"], "phase": "ready"}
        expected = {"version": 1, "input": pointer,
            "publication": digest(publication["record"]) if publication is not None else None, "journal": after}
        if (pointer != self.artifacts.reference(value, "delivery_final_adoption_input")
                or value.get("version") != 1 or value.get("run") != rid or value.get("owner") != key
                or publication is None or publication["input"]["adoption"] != pointer
                or publication["input"]["verified"] != value["verified"]
                or original.get("phase") != "reintegrating" or original.get("publication_started")
                or value["journal_after"] != after or record != expected):
            raise StateConflict("Final journal adoption lost its exact original input/result/publication")
        return {"record": expected, "before": {"delivery/journal": original}, "after": {"delivery/journal": after}}

    def require_final_adoption_result(self, db, rid, key):
        image = self.final_adoption_projection(db, rid, key)
        if image is None or self.store.checkpoint_get_db(db, rid, "delivery/journal") != image["after"]["delivery/journal"]:
            raise StateConflict("Original delivery journal lost its exact completed adoption")
        self.require_final_publication_result(db, rid, key)
        self.require_final_adoption_input(db, rid, key, image["record"]["input"])
        return image["record"]

    async def adopt_final(self, rid, key):
        """Atomically adopt into the retained original delivery journal; no new Git."""
        name = key + "/final-adoption/result"
        if self.store.get(rid, name) is not None:
            with authority_read_snapshot(self.store) as db:
                return self.require_final_adoption_result(db, rid, key)
        if self.store.get(rid, key + "/final-publication") is None:
            await self.publish_final_consumers(rid, key)
        with authority_read_snapshot(self.store) as db:
            publication = self.require_final_publication_result(db, rid, key)
            pointer = self.store.checkpoint_get_db(db, rid, key + "/final-adoption/input")
            value = self.require_final_adoption_input(db, rid, key, pointer)
        record = {"version": 1, "input": pointer, "publication": digest(publication), "journal": value["journal_after"]}
        updates = {"delivery/journal": value["journal_after"]}
        def publish(db, proposed):
            if (proposed != updates or self.store.checkpoint_get_db(db, rid, name) is not None
                    or self.require_final_publication_result(db, rid, key) != publication
                    or self.require_final_adoption_input(db, rid, key, pointer) != value):
                raise StateConflict("Final journal adoption changed its full approved source/authority/budget input")
            if db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0] != "RUNNING":
                raise StateConflict("New final journal adoption requires its running controller episode")
            image = self.final_adoption_projection(db, rid, key, proposed=record)
            if self.store.checkpoint_get_db(db, rid, "delivery/journal") != image["before"]["delivery/journal"]:
                raise StateConflict("Original delivery journal changed before adoption publication")
            return {name: image["record"]}
        self.store.checkpoints(rid, updates, publication=publish)
        with authority_read_snapshot(self.store) as db:
            return self.require_final_adoption_result(db, rid, key)

    def plan_handoff_intent(self, journal, data):
        from .skill_candidates import verify_anchors
        ref = CandidateRef.model_validate(data["ref"])
        seal = self.candidates.verify_seal(ref, ref.seal)
        anchors = verify_anchors(self.candidates, ref, data)
        omitted = sorted(name for name in anchors if not any(
            path.startswith(name + "/") and entry["kind"] != "directory" for path, entry in seal.entries.items()))
        if data["spec"]["contracts"].get("legacy_plan_document"):
            raise StateConflict("Design-transition legacy plan mode handoff requires its exact dedicated continuation")
        intent = {"version": 1, "target": journal["integration"], "before": journal["base_commit"],
                  "commit": data["commit"], "tree": data["commit_intent"]["tree"],
                  "seal": ref.seal, "acceptance": data["acceptance"]}
        if omitted:
            intent["git_omitted_anchors"] = omitted
        return intent

    def require_current_integration(self, rid, key, value, work, *, db=None):
        """Only the frozen design preimage or exact owned plan FF may exist."""
        from .candidate_task_handoff import snapshot
        pointer = self.store.get(rid, key + "/plan-handoff-input")
        if pointer is None:
            return self.require_handoff_scene(rid, value, work)
        self.require_design_handoff_producer(rid, value)
        with authority_read_snapshot(self.store, db) as db:
            final_frame = self.final_handoff_frame(db, rid, key)
            if final_frame is not None:
                scene = final_frame["scene"]
                if scene["path"] != str(work):
                    raise StateConflict("Final handoff belongs to another integration root")
                saved_plan = self.require_publication_artifact(pointer)
                before_plan, plan_intent = saved_plan["before"], saved_plan["intent"]
                plan_ref = CandidateRef.model_validate(before_plan["ref"])
                expected_plan = {**before_plan, "handoff_intent": plan_intent, "status": "INTEGRATED",
                    "handoff_receipt": {**plan_intent, "status": "completed"}}
                if self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + plan_ref.id) != expected_plan:
                    raise StateConflict("Final handoff lost its original completed plan source")
                self.require_plan_activation_git(rid, plan_ref, before_plan,
                    self.store.checkpoint_get_db(db, rid, key + "/plan-git"))
                previous = self.task_handoff_state(db, rid, key)
                if previous is not None and previous[3] != final_frame["value"]["before"]:
                    raise StateConflict("Final handoff changed its original task-integration boundary")
                if previous is None and final_frame["value"]["before"]["head"] != plan_intent["commit"]:
                    raise StateConflict("Final handoff baseline has no completed plan/task predecessor")
                return scene
            task_handoff = self.task_handoff_state(db, rid, key)
        if task_handoff is not None:
            if task_handoff[3]["path"] != str(work):
                raise StateConflict("Task handoff belongs to another integration directory")
            return task_handoff[3]
        saved = self.require_publication_artifact(pointer)
        ref = CandidateRef.model_validate(saved["before"]["ref"])
        current = self.candidates.record(ref)
        intent = saved["intent"]
        completed = {**saved["before"], "handoff_intent": intent, "status": "INTEGRATED",
                     "handoff_receipt": {**intent, "status": "completed"}}
        if current != completed and git(work, "rev-parse", "HEAD") == intent["before"]:
            scene = self.require_handoff_scene(rid, value, work)
            if scene != saved["scene"]:
                raise StateConflict("Plan handoff changed its exact integration preimage")
            return scene
        if current.get("handoff_intent") != intent:
            raise StateConflict("Plan integration advanced before its durable owned intent")
        seal = self.candidates.verify_seal(ref, ref.seal)
        self.engine.workspaces.verify_stage_checkout(work, intent, seal)
        scene = snapshot(self.engine, work, intent["commit"])
        if any(scene[name] != saved["scene"][name] for name in ("path", "root", "marker", "marker_hash")):
            raise StateConflict("Plan handoff replaced the original integration root/Git marker")
        for name, mode in scene["modes"].items():
            entry = seal.entries.get(name)
            if entry is not None:
                expected = entry["mode"]
            elif scene["entries"].get(name) == saved["scene"]["entries"].get(name):
                expected = saved["scene"]["modes"].get(name)
            else:
                raise StateConflict("Plan handoff has an unexplained inherited source entry")
            if mode != expected:
                raise StateConflict("Plan handoff mode differs from its accepted source")
        return scene

    def prepare_task_handoff(self, rid, key, task):
        """Freeze the existing ordinary task-handoff intent before any Git write."""
        from .candidate_task_handoff import expected_entries, expected_modes, snapshot
        from .plan_task_recheck import require_completed
        name = "develop/task/" + task.id
        intent_key = key + "/task-handoff/" + task.id + "/intent"
        def inputs(db):
            self.require_current_db(db, rid, key)
            published = current_published_plan_consumer(self.engine, rid, db=db)
            if not published or published.get("delivery_design_reentry") != key:
                raise StateConflict("Task handoff requires its actual published design-plan owner")
            terminal = self.store.checkpoint_get_db(db, rid, key + "/task-terminal/" + task.id)
            progress = self.store.checkpoint_get_db(db, rid, key + "/task-progress/" + task.id)
            consumer = self.store.checkpoint_get_db(db, rid, name)
            if (not terminal or not progress or progress.get("terminal") != digest(terminal)
                    or terminal["updates"].get(name) != consumer):
                raise StateConflict("Task handoff lacks its completed terminal and actual progress producer")
            ref = CandidateRef.model_validate(consumer["candidate"])
            data = self.candidates.record(ref)
            permit = self.store.checkpoint_get_db(db, rid, consumer["recovery_permit"])
            require_completed(self.engine, task, consumer, ref, data, permit)
            self.require_task_commit(task, consumer)
            activation = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
            work = Path(activation["journal"]["integration"])
            before = snapshot(self.engine, work, activation["journal"]["candidate_commit"])
            entries = expected_entries(self.engine, work, before, consumer["commit"], consumer["base"])
            return {"version": 1, "success": digest(terminal), "consumer": consumer,
                "before": before, "commit": consumer["commit"], "expected_entries": entries,
                "expected_modes": expected_modes(self.engine, consumer, before, entries)}
        with authority_read_snapshot(self.store) as db:
            value = inputs(db)
            retained = self.store.checkpoint_get_db(db, rid, intent_key)
        if retained is not None:
            if self.require_publication_artifact(retained) != value:
                raise StateConflict("Task handoff cannot replace its original fixed source/intent")
            return retained
        pointer = self.artifacts.put(value, "candidate_task_handoff_intent")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if inputs(db) != value or self.store.checkpoint_get_db(db, rid, intent_key) is not None:
                raise StateConflict("Task handoff inputs changed before its immutable reservation")
            if self.require_publication_artifact(pointer) != value:
                raise StateConflict("Task handoff intent object changed before reservation")
            self.store._put(db, rid, intent_key, pointer)
        return pointer

    def integrate_task(self, rid, key, task):
        """Consume the normal task merge journal and publish done atomically."""
        from .candidate_task_handoff import integrate
        from .plan_task_recheck import require_completed
        operation = key + "/task-handoff/" + task.id
        pointer = self.store.get(rid, operation + "/intent") or self.prepare_task_handoff(rid, key, task)
        body = self.require_publication_artifact(pointer)
        consumer = body["consumer"]
        terminal = self.store.get(rid, key + "/task-terminal/" + task.id)
        def require(engine, run, selected, saved, *, transaction):
            if engine is not self.engine or run != rid or selected != task or saved != consumer:
                raise StateConflict("Task merge cannot borrow another inspection owner")
            self.require_current_db(transaction, rid, key)
            record = self.store.checkpoint_get_db(transaction, rid, consumer["plan_recheck"])
            if (transaction.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0] != "RUNNING"
                    or record.get("task") != task.model_dump()
                    or self.store.checkpoint_get_db(transaction, rid, operation + "/intent") != pointer
                    or self.require_publication_artifact(pointer) != body
                    or self.store.checkpoint_get_db(transaction, rid, key + "/task-terminal/" + task.id) != terminal
                    or self.store.checkpoint_get_db(transaction, rid, "develop/task/" + task.id) != consumer):
                raise StateConflict("Task merge lost its exact running owner/consumer/intent")
            ref = CandidateRef.model_validate(consumer["candidate"])
            require_completed(engine, task, consumer, ref, self.candidates.record(ref),
                self.store.checkpoint_get_db(transaction, rid, consumer["recovery_permit"]))
            self.require_task_commit(task, consumer)
            progress = self.store.checkpoint_get_db(transaction, rid, key + "/task-progress/" + task.id)
            selected_progress = task_progress_publication(engine, rid, task, consumer)
            if not progress or selected_progress is None:
                raise StateConflict("Task merge lost its actual completed progress evidence")
            selected_progress[1](transaction, progress["receipt"])
            return consumer["commit"]
        def publication(db, before, after):
            require(self.engine, rid, task, consumer, transaction=db)
            if before["phase"] == "completed":
                return {}
            if after != {**before, "phase": "completed", "after": after["after"]}:
                raise StateConflict("Task merge cannot publish an unrelated completion")
            return {"develop/done": sorted(set(self.store.checkpoint_get_db(db, rid, "develop/done")) | {task.id})}
        return integrate(self.engine, rid, task, consumer, Path(body["before"]["path"]), body["before"],
            _owner={"key": operation, "success": terminal, "require": require, "publication": publication})

    async def handoff_plan_candidate(self, rid, key):
        """Normal stage FF only; task/delivery consumers still require publication."""
        from .candidate_task_handoff import snapshot
        producer = self.store.get(rid, key + "/plan-handoff-input")
        if producer is None:
            journal = await self.activate_plan(rid, key)
            activation = self.store.get(rid, key + "/plan-activation")
            ref = CandidateRef.model_validate(journal["candidate"])
            before = self.candidates.record(ref)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.require_current_db(db, rid, key)
                old_plan = self.store.checkpoint_get_db(db, rid, "candidate/plan")
                old_wire = self.store.checkpoint_wire_bytes_db(db, rid, "candidate/plan")
            old_wire_ref = self.artifacts.put(old_wire, "checkpoint_wire") if old_wire is not None else None
            saved = {"version": 1, "activation": digest(activation), "journal": journal, "before": before,
                     "intent": self.plan_handoff_intent(journal, before),
                     "scene": snapshot(self.engine, Path(journal["integration"]), journal["base_commit"]),
                     "candidate_plan_before": old_plan, "candidate_plan_wire": old_wire_ref}
            producer = self.artifacts.put(saved, "delivery_design_plan_handoff_input")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.require_current_db(db, rid, key)
                if (self.store.checkpoint_get_db(db, rid, key + "/plan-activation") != activation
                        or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != before
                        or self.store.checkpoint_get_db(db, rid, key + "/plan-handoff-input") is not None
                        or self.store.checkpoint_get_db(db, rid, "candidate/plan") != old_plan
                        or self.store.checkpoint_wire_bytes_db(db, rid, "candidate/plan") != old_wire
                        or self.require_publication_artifact(producer) != saved
                        or snapshot(self.engine, Path(journal["integration"]), journal["base_commit"]) != saved["scene"]):
                    raise StateConflict("Plan handoff input changed before its one-time reservation")
                self.store._put(db, rid, key + "/plan-handoff-input", producer)
        else:
            saved = self.require_publication_artifact(producer)
            ref = CandidateRef.model_validate(saved["before"]["ref"])
        before, intent = saved["before"], saved["intent"]
        pending = {**before, "handoff_intent": intent}
        completed = {**pending, "status": "INTEGRATED", "handoff_receipt": {**intent, "status": "completed"}}
        def require(db):
            self.require_current_db(db, rid, key)
            if (self.store.checkpoint_get_db(db, rid, key + "/plan-handoff-input") != producer
                    or self.require_publication_artifact(producer) != saved):
                raise StateConflict("Plan handoff lost its original immutable producer")
            data = self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id)
            if data not in (before, pending, completed):
                raise StateConflict("Plan handoff has an unrelated candidate postimage")
            return data
        def publish(actual, after):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                previous = require(db)
                if actual != ref or after not in (pending, completed) or previous == completed and after != completed:
                    raise StateConflict("Plan handoff attempted an unrelated or repeated transition")
                self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
        def before_git(actual, data):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if actual != ref or require(db) != data:
                    raise StateConflict("Plan handoff owner/source changed before Git")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if require(db) == completed:
                return ref, intent["commit"]
        commit = self.engine.workspaces.handoff_candidate(self.candidates, ref, Path(intent["target"]),
            publication=publish, before_handoff=before_git)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if require(db) != completed:
                raise StateConflict("Plan handoff lost its exact completed source receipt")
        return ref, commit

    def plan_publication_updates(self, db, rid, key, activation):
        journal = activation["journal"]
        pending = activation["after"][journal["candidate_reservation"]]
        sources = {**pending["authority_sources"], "plan": digest(journal["plan"]),
            "plan_revision/current": digest({"version": 1, "revision": journal["base_revision"] + 1})}
        upstream = {name: value for name, value in sources.items() if name not in {"plan", "plan_revision/current"}}
        upstream["provider_research"] = digest(activation["after"]["provider_research"])
        return {"candidate/plan": {"output_protocol": "workspace-files-v1", "metadata": journal["plan"],
            "candidate": journal["candidate"], "commit": journal["candidate_commit"], "integrated": True,
            "authority_sources": sources, "upstream_sources": upstream, "delivery_design_reentry": key},
            activation["journal_key"]: {**journal, "handoff_completed": True}, "plan_revision/pending-handoff": None}

    async def publish_plan(self, rid, key):
        """Publish the normal integrated-plan consumers; no task permit is granted."""
        if self.store.get(rid, key + "/plan-publication") is not None:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.require_current_db(db, rid, key)
                return self.store.checkpoint_get_db(db, rid, "plan")
        ref, _ = await self.handoff_plan_candidate(rid, key)
        activation = self.store.get(rid, key + "/plan-activation")
        journal = activation["journal"]
        pointer = {"journal": activation["journal_key"], "candidate": journal["candidate"], "commit": journal["candidate_commit"]}
        source = self.candidates.record(ref)
        producer = self.store.get(rid, key + "/plan-handoff-input")
        saved = self.require_publication_artifact(producer)
        history = {"version": 1, "input": producer, "candidate_plan": saved["candidate_plan_before"],
                   "candidate_plan_wire": saved["candidate_plan_wire"]}
        def publish(db, updates):
            self.require_current_db(db, rid, key)
            if (self.store.checkpoint_get_db(db, rid, key + "/plan-activation") != activation
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-handoff-input") != producer
                    or self.require_publication_artifact(producer) != saved
                    or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != source
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-publication") is not None
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-publication-history") is not None
                    or updates != self.plan_publication_updates(db, rid, key, activation)):
                raise StateConflict("Plan consumer changed before normal handoff publication")
            if saved["candidate_plan_wire"] is not None:
                raw = self.require_publication_bytes(saved["candidate_plan_wire"])
                if (json.loads(raw) != saved["candidate_plan_before"]
                        or self.store.checkpoint_wire_bytes_db(db, rid, "candidate/plan") != raw):
                    raise StateConflict("Original plan consumer wire changed before publication")
            result = {"version": 1, "input": producer, "activation": digest(activation), "updates": updates, "history": history}
            return {key + "/plan-publication": result, key + "/plan-publication-history": history}
        self.store.finish_plan_candidate_handoff(rid, pointer, journal, source, publication=publish)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_current_db(db, rid, key)
            return self.store.checkpoint_get_db(db, rid, "plan")

    def plan_completion_updates(self, key, activation):
        permission = activation["after"][key + "/plan-permission"]
        permit_key = permission["permit"]
        permit = activation["after"][permit_key]
        cycle_key = "recovery/cycles/" + permit["cycle_id"]
        cycle = activation["after"][cycle_key]
        if permit["phase"] != "started" or permit["action"]["action"] != "plan_patch":
            raise StateConflict("Plan completion cannot consume another action or terminal permit")
        outcome = {"status": "applied", "plan_revision": activation["journal"]["base_revision"] + 1}
        return {permit_key: {**permit, "phase": "completed", "outcome": outcome, "outcome_hash": digest(outcome)},
                cycle_key: {**cycle, "phase": "completed", "outcomes": outcome}}, outcome

    async def complete_plan(self, rid, key):
        """Finish only the original PlanPatch action after its real normal publication."""
        await self.publish_plan(rid, key)
        activation = self.store.get(rid, key + "/plan-activation")
        publication = self.store.get(rid, key + "/plan-publication")
        updates, outcome = self.plan_completion_updates(key, activation)
        result = {"version": 1, "publication": digest(publication), "outcome": outcome, "updates": updates}
        existing = self.store.get(rid, key + "/plan-completion")
        if existing is not None:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.require_current_db(db, rid, key)
                if self.store.checkpoint_get_db(db, rid, key + "/plan-completion") != result:
                    raise StateConflict("Plan completion cannot replace its retained terminal result")
            return outcome
        permit_key = activation["after"][key + "/plan-permission"]["permit"]
        if self.engine.recovery_policy.completion_updates(rid, permit_key, outcome) != updates:
            raise StateConflict("Plan completion differs from the normal permit/cycle afterimage")
        def publish(db, proposed):
            self.require_current_db(db, rid, key)
            if (proposed != updates or self.store.checkpoint_get_db(db, rid, key + "/plan-publication") != publication
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-activation") != activation
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-completion") is not None
                    or any(self.store.checkpoint_get_db(db, rid, name) != activation["after"][name] for name in updates)):
                raise StateConflict("Plan permit/cycle changed before atomic normal completion")
            return {key + "/plan-completion": result}
        self.store.checkpoints(rid, updates, publication=publish)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_current_db(db, rid, key)
        return outcome

    def task_transition_value(self, db, rid, key):
        """Rebuild the exact mapping from its actual controller producers."""
        from .models import parse_plan
        from .plan_revision import implementation_changed
        from .review_authority import source_identity
        cursor = self.require_current_db(db, rid, key)
        original = self.require_publication_artifact(cursor["input"])
        design = self.require_publication_artifact(cursor["publication"])
        activation = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
        publication = self.store.checkpoint_get_db(db, rid, key + "/plan-publication")
        completion = self.store.checkpoint_get_db(db, rid, key + "/plan-completion")
        review_pointer = self.store.checkpoint_get_db(db, rid, key + "/plan-review")
        review = self.require_publication_artifact(review_pointer)
        before = source_identity(original["guards"].get)
        middle = source_identity(design["expected"].get)
        after = source_identity(activation["after"].get)
        current = source_identity(lambda name: self.store._submitted_answers(db, rid)
            if name == "authority/submitted-answers" else self.store.checkpoint_get_db(db, rid, name))
        if (set(before) != set(middle) or set(middle) != set(after)
                or any(before[name] != middle[name] for name in before if name != "design")
                or any(middle[name] != after[name] for name in middle if name not in {"plan", "plan_revision/current"})
                or design["authority"]["basis"]["source_identity"] != before
                or review["authority"]["basis"]["source_identity"] != middle or after != current):
            raise StateConflict("Task continuation lost the exact original/design/plan authority chain")
        old_plan = parse_plan(activation["journal"]["previous_plan"])
        new_plan = parse_plan(activation["journal"]["plan"])
        old = {task.id: task for task in old_plan.tasks}
        new = {task.id: task for task in new_plan.tasks}
        impact = review["controller_impact"]
        tasks = {}
        history = self.store.checkpoint_get_db(db, rid, "plan_revision/history/" + str(activation["journal"]["base_revision"]))
        for task_id in sorted(old.keys() | new.keys()):
            previous, following = old.get(task_id), new.get(task_id)
            disposition = ("removed" if following is None else "repair" if previous is None or task_id in impact["repair"]
                else "recheck" if task_id in impact["recheck"] else "retain")
            tasks[task_id] = {"before": previous.model_dump() if previous else None,
                "after": following.model_dump() if following else None, "disposition": disposition,
                "method_contract_unchanged": bool(previous and following and not implementation_changed(previous, following)),
                "previous_record_hash": digest(history["tasks"].get("develop/task/" + task_id)),
                "previous_state": history["tasks"].get("task_state/" + task_id)}
        value = {"version": 1, "input": cursor["input"], "design_publication": cursor["publication"],
            "plan_activation_input": self.store.checkpoint_get_db(db, rid, key + "/plan-activation-input"),
            "plan_publication": digest(publication), "plan_completion": digest(completion), "review": review_pointer,
            "journal": activation["journal_key"], "journal_hash": digest(self.store.checkpoint_get_db(db, rid, activation["journal_key"])),
            "sources": {"before": before, "design": middle, "after": after}, "tasks": tasks,
            "controller_impact": impact,
            "meaning": "Reviewed design/plan mapping only; original task gates, current source proof and task permission remain required."}
        return value

    def require_task_transition_db(self, db, rid, key):
        pointer = self.store.checkpoint_get_db(db, rid, key + "/task-transition")
        value = self.require_publication_artifact(pointer)
        if value != self.task_transition_value(db, rid, key):
            raise StateConflict("Task continuation mapping differs from its original reviewed producers")
        return pointer, value

    async def task_transition(self, rid, key):
        """Bind the two approved source transitions; this is not task acceptance."""
        await self.complete_plan(rid, key)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            value = self.task_transition_value(db, rid, key)
        pointer = self.artifacts.put(value, "delivery_design_task_transition")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.task_transition_value(db, rid, key) != value
                    or self.require_publication_artifact(pointer) != value):
                raise StateConflict("Task transition changed before its source-bound mapping publication")
            previous = self.store.checkpoint_get_db(db, rid, key + "/task-transition")
            if previous not in (None, pointer):
                raise StateConflict("Task transition cannot refresh its original source/contract mapping")
            self.store._put(db, rid, key + "/task-transition", pointer)
        return value

    async def authorize_task_followup(self, rid, key):
        """Normal patch-followup reservation; no task starts or writer leases here."""
        from .models import parse_plan
        from .recovery import FailureRecord, RecoveryDecision
        mapping = await self.task_transition(rid, key)
        targets = mapping["controller_impact"]["affected"]
        if not targets:
            return None
        existing = self.store.get(rid, key + "/task-followup")
        if existing is not None:
            self.require_current(rid, key)
            self.engine.recovery_policy.validate_consumption(rid, existing["permit"], expected={"repair"})
            return existing
        pointer = self.store.get(rid, key + "/task-transition")
        publication = self.store.get(rid, key + "/plan-publication")
        completion = self.store.get(rid, key + "/plan-completion")
        plan = parse_plan(self.store.get(rid, "plan"))
        permission = self.store.get(rid, key + "/plan-permission")
        failure = FailureRecord.model_validate(permission["failure"])
        active = {"attempt": 1, "patch_permit": permission["permit"]}
        action = RecoveryDecision(failure_id=failure.id, action="repair", task_ids=targets,
            budget_owner=failure.origin_id, budget_owners=sorted({task.origin_id or task.id for task in plan.tasks if task.id in targets}),
            evidence_refs=failure.evidence_refs,
            reason="Implement or reverify only the independently approved plan impact; accepted non-reopened tasks remain read-only inspections")
        scopes = {task.id: task.allowed_paths for task in plan.tasks if task.id in targets}
        def publish(db, updates, receipt, receipt_value):
            actual_pointer, actual_mapping = self.require_task_transition_db(db, rid, key)
            permits = [(name, value) for name, value in updates.items() if name.startswith("recovery/permits/")]
            if (actual_pointer != pointer or actual_mapping != mapping
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-publication") != publication
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-completion") != completion
                    or self.store.checkpoint_get_db(db, rid, key + "/task-followup") is not None
                    or len(permits) != 1 or permits[0][1]["action"] != action.model_dump()
                    or permits[0][1]["phase"] != "reserved"
                    or permits[0][1]["task_scopes"] != scopes
                    or permits[0][1]["plan_hash"] != digest(plan.model_dump())
                    or permits[0][1]["authority_transition"].get("design_transition") != pointer):
                raise StateConflict("Task follow-up changed before its normal authorization transaction")
            return {key + "/task-followup": {"version": 1, "input": pointer, "publication": digest(publication),
                "completion": digest(completion), "permit": permits[0][0], "action": action.model_dump(),
                "decision": receipt, "decision_value": receipt_value, "afterimages": deepcopy(updates)}}
        await self.engine.recovery_policy.authorize(rid, failure, active,
            Path(self.store.get(rid, key + "/plan-activation")["journal"]["integration"]), plan, action,
            operation="patch-followup", established=True, candidates={"repair": action}, publication=publish)
        self.require_current(rid, key)
        return self.store.get(rid, key + "/task-followup")

    def task_dispatch_updates(self, activation, followup, mapping):
        targets = mapping["controller_impact"]["affected"]
        permit_key = followup["permit"]
        permit = followup["afterimages"][permit_key]
        cycle_key = "recovery/cycles/" + permit["cycle_id"]
        cycle = followup["afterimages"][cycle_key]
        updates = {permit_key: {**permit, "phase": "started", "outcome": {"expected_tasks": targets, "tasks": {}}},
                   cycle_key: {**cycle, "phase": "verifying"}}
        for task_id in targets:
            name = "develop/task/" + task_id
            previous = activation["after"][name]
            updates[name] = {**previous, "recovery_permit": permit_key}
        return updates

    async def dispatch_task_followup(self, rid, key):
        """Normal dispatch of exactly the reviewed task obligations, not another author."""
        followup = await self.authorize_task_followup(rid, key)
        if followup is None:
            return None
        activation = self.store.get(rid, key + "/plan-activation")
        mapping = self.require_publication_artifact(followup["input"])
        updates = self.task_dispatch_updates(activation, followup, mapping)
        result = {"version": 1, "authorization": digest(followup), "input": followup["input"], "updates": updates}
        existing = self.store.get(rid, key + "/task-followup-dispatch")
        if existing is not None:
            self.require_current(rid, key)
            if existing != result:
                raise StateConflict("Task dispatch cannot replace its retained scoped obligations")
            return followup["permit"]
        targets = mapping["controller_impact"]["affected"]
        normal = self.engine.recovery_policy.dispatch_updates(rid, {"permit": followup["permit"]}, targets)
        controls = {name: value for name, value in updates.items() if not name.startswith("develop/task/")}
        if normal != controls:
            raise StateConflict("Task dispatch differs from the normal recovery permit/cycle contract")
        def publish(db, proposed):
            pointer, current_mapping = self.require_task_transition_db(db, rid, key)
            if (pointer != followup["input"] or current_mapping != mapping or proposed != updates
                    or self.store.checkpoint_get_db(db, rid, key + "/task-followup") != followup
                    or self.store.checkpoint_get_db(db, rid, key + "/task-followup-dispatch") is not None
                    or any(self.store.checkpoint_get_db(db, rid, name) != followup["afterimages"][name] for name in controls)
                    or any(self.store.checkpoint_get_db(db, rid, "develop/task/" + task) != activation["after"]["develop/task/" + task] for task in targets)):
                raise StateConflict("Task scopes or original control records changed before normal dispatch")
            return {key + "/task-followup-dispatch": result}
        self.store.checkpoints(rid, updates, publication=publish)
        self.require_current(rid, key)
        return followup["permit"]

    def require_design_handoff_producer(self, rid, value):
        """Historical design proof remains mandatory after later stage handoffs."""
        key = PREFIX + digest([value["journal"]["candidate_binding"], value["journal"]["incoming"]])
        producer = self.store.get(rid, key + "/design-handoff-input")
        if not producer:
            raise StateConflict("Design reentry integration advanced without its owned handoff")
        saved = self.artifacts.json(producer)
        before, intent = saved["before"], saved["intent"]
        ref = CandidateRef.model_validate(before["ref"])
        current = self.candidates.record(ref)
        with_intent = {**before, "handoff_intent": intent}
        completed = {**with_intent, "status": "INTEGRATED", "handoff_receipt": {**intent, "status": "completed"}}
        if (saved.get("version") != 1 or saved.get("input") != self.store.get(rid, key)["input"]
                or saved.get("scene") != value["integration_scene"] or current not in (with_intent, completed)
                or intent != self.design_handoff_intent(value, before)
                or self.store.get(rid, key + "/design-git") != saved["git"]
                or self.store.get(rid, key + "/design-git-input") != saved["git_input"]
                or self.store.get(rid, key + "/design-git-intent") != saved["git_intent"]):
            raise StateConflict("Design handoff lost its immutable accepted source/intent")
        require_design_source(self.candidates, ref, current)
        controller = self.require_handoff_commit(saved, ref)
        seal = self.candidates.verify_seal(ref, ref.seal)
        controller.require_tree(intent["tree"], before["baseline"], seal, self.artifacts)
        return saved, seal

    def require_handoff_scene(self, rid, value, work):
        """Admit only this design's exact fixed FF postimage, never new lineage."""
        from .candidate_task_handoff import snapshot
        saved, seal = self.require_design_handoff_producer(rid, value)
        intent = saved["intent"]
        self.engine.workspaces.verify_stage_checkout(work, intent, seal)
        scene = snapshot(self.engine, work, intent["commit"])
        original = value["integration_scene"]
        if any(scene[name] != original[name] for name in ("path", "root", "marker", "marker_hash")):
            raise StateConflict("Design handoff replaced its original integration root/Git marker")
        for name, mode in scene["modes"].items():
            entry = seal.entries.get(name)
            if entry is not None:
                expected = entry["mode"]
            elif scene["entries"].get(name) == original["entries"].get(name):
                expected = original["modes"].get(name)
            else:
                raise StateConflict("Design handoff has an unexplained inherited source entry")
            if mode != expected:
                raise StateConflict("Design handoff mode differs from its exact accepted source")
        return scene

    def require_handoff_commit(self, saved, ref):
        from .candidate_workspace import directory_identity
        from .workspace import CandidateGit
        before = saved["before"]
        try:
            frozen = self.artifacts.json(saved["git_input"])
            fixed = self.artifacts.json(saved["git_intent"])
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict("Design handoff private Git producer artifact is missing or corrupt") from exc
        intent, commit = before["commit_intent"], before["commit"]
        key = before["spec"]["contracts"]["delivery_design_reentry"]
        invocation = self.store.get(ref.run, "invocation/" + key + "/design-review")
        authority = self.store.get(ref.run, "authority/reviews/" + digest(frozen["authority"]["review"]))
        expected = {**frozen["before"], "commit_intent": intent, "commit": commit, "status": "COMMITTED"}
        if (frozen.get("version") != 1 or frozen.get("input") != saved["input"]
                or frozen.get("invocation") != invocation or frozen.get("authority") != authority
                or fixed != {"version": 1, "input": saved["git_input"], "intent": intent} or expected != before
                or saved["git"] != {"version": 1, "phase": "committed", "input": saved["git_input"],
                    "intent": intent, "intent_receipt": saved["git_intent"], "commit": commit}):
            raise StateConflict("Design handoff lost its original accepted Git producer chain")
        controller = CandidateGit(self.engine.project, Path(ref.source),
            self.store.root / "candidate-control" / ref.run / ref.id)
        if (frozen["repository"] != {"path": str(controller.git_dir), "identity": directory_identity(controller.git_dir)}
                or frozen["control"] != {"path": str(controller.control), "identity": directory_identity(controller.control),
                                          "index": str(controller.index)}):
            raise StateConflict("Design handoff private Git repository/control changed")
        controller.require_commit(intent, commit)
        controller.require_tree(intent["tree"], before["baseline"], self.candidates.verify_seal(ref, ref.seal), self.artifacts)
        if controller.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip() != commit:
            raise StateConflict("Design handoff private commit ref changed")
        return controller

    def design_handoff_intent(self, value, data):
        from .skill_candidates import verify_anchors
        ref = CandidateRef.model_validate(data["ref"])
        seal = self.candidates.verify_seal(ref, ref.seal)
        anchors = verify_anchors(self.candidates, ref, data)
        omitted = sorted(name for name in anchors if not any(
            path.startswith(name + "/") and entry["kind"] != "directory" for path, entry in seal.entries.items()))
        intent = {"version": 1, "target": value["pending"]["integration"], "before": value["journal"]["incoming"],
            "commit": data["commit"], "tree": data["commit_intent"]["tree"],
            "seal": data["ref"]["seal"], "acceptance": data["acceptance"]}
        if omitted:
            intent["git_omitted_anchors"] = omitted
        return intent

    async def handoff_design_candidate(self, rid, key):
        """Use the normal stage FF, retaining global design and delivery consumers."""
        producer = self.store.get(rid, key + "/design-handoff-input")
        if producer is None:
            ref, metadata, review, _, _ = await self.commit_design_candidate(rid, key)
            cursor = self.require_current(rid, key)
            value = self.artifacts.json(cursor["input"])
            before = self.candidates.record(ref)
            saved = {"version": 1, "input": cursor["input"], "before": before,
                "intent": self.design_handoff_intent(value, before), "scene": value["integration_scene"],
                "git": self.store.get(rid, key + "/design-git"),
                "git_input": self.store.get(rid, key + "/design-git-input"),
                "git_intent": self.store.get(rid, key + "/design-git-intent")}
            producer = self.artifacts.put(saved, "delivery_design_handoff_input")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.require_current_db(db, rid, key) != cursor
                        or self.store.checkpoint_get_db(db, rid, key + "/design-handoff-input") is not None
                        or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != before
                        or any(self.store.checkpoint_get_db(db, rid, key + suffix) != saved[name] for suffix, name in (
                            ("/design-git", "git"), ("/design-git-input", "git_input"), ("/design-git-intent", "git_intent")))):
                    raise StateConflict("Design handoff input changed before reservation")
                invocation = self.require_design_invocation(rid, key, ref, metadata, review, cursor)
                self.require_accepted_design(db, rid, key, ref, before, metadata, review, invocation)
                self.require_handoff_commit(saved, ref)
                self.store._put(db, rid, key + "/design-handoff-input", producer)
        else:
            # Reconstruct through the original controller reference producer.
            # Artifact JSON key sorting is not a new quotation presentation or
            # permission to reauthor/review a completed operation.
            ref, metadata, review = await self.review_design(rid, key, consume_only=True)
            cursor = self.require_current(rid, key)
            value = self.artifacts.json(cursor["input"])
            saved = self.artifacts.json(producer)
            before = saved["before"]
            if ref.model_dump() != before["ref"]:
                raise StateConflict("Design handoff cannot replace its original reviewed source")
        intent = saved["intent"]
        pending = {**before, "handoff_intent": intent}
        completed = {**pending, "status": "INTEGRATED", "handoff_receipt": {**intent, "status": "completed"}}
        def require(db):
            if (self.require_current_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, key + "/design-handoff-input") != producer
                    or self.artifacts.json(producer) != saved
                    or any(self.store.checkpoint_get_db(db, rid, key + suffix) != saved[name] for suffix, name in (
                        ("/design-git", "git"), ("/design-git-input", "git_input"), ("/design-git-intent", "git_intent")))):
                raise StateConflict("Design handoff owner or fixed producer changed")
            data = self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id)
            if data not in (before, pending, completed):
                raise StateConflict("Design handoff has an unknown candidate afterimage")
            invocation = self.require_design_invocation(rid, key, ref, metadata, review, cursor)
            self.require_accepted_design(db, rid, key, ref, data, metadata, review, invocation)
            self.require_handoff_commit(saved, ref)
            return data
        def publish(current_ref, after):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                previous = require(db)
                if current_ref != ref or after not in (pending, completed) or previous == completed and after != completed:
                    raise StateConflict("Design handoff attempted an unrelated stage transition")
                self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
        def before_git(current_ref, data):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if current_ref != ref or require(db) != data:
                    raise StateConflict("Design handoff inputs changed before Git")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if require(db) == completed:
                # A completed consumer has no remaining write authority, even
                # when a user deliberately restores the original clean base.
                self.require_handoff_scene(rid, value, Path(intent["target"]))
                return ref, metadata, review, intent["commit"]
        commit = self.engine.workspaces.handoff_candidate(self.candidates, ref, Path(intent["target"]),
            publication=publish, before_handoff=before_git)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if require(db) != completed:
                raise StateConflict("Design handoff lost its exact completed receipt")
        return ref, metadata, review, commit

    async def publish_design(self, rid, key):
        """Normal design stage CAS; retain tasks/final history for plan impact."""
        from .candidate_workspace import source_identity_scope
        current = self.store.get(rid, key, {})
        if current.get("phase") == "design_accepted":
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                return self.require_published_design_db(db, rid, key, current)["metadata"]
        ref, metadata, review, commit = await self.handoff_design_candidate(rid, key)
        cursor = self.require_current(rid, key)
        value = self.artifacts.json(cursor["input"])
        wires = value.get("original_wires", {})
        if not {"candidate/design", "design", "readme", "candidate/readme", "verify/candidate"} <= wires.keys():
            raise StateConflict("Retained design input lacks original stage wires; preserve it without recapture")
        data = self.candidates.record(ref)
        invocation = self.require_design_invocation(rid, key, ref, metadata, review, cursor)
        authority = self.engine.authority.receipt(rid, review.model_dump())
        sources = self.engine.authority.identity(rid)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            authority_updates = self.engine.authority.acceptance(rid, "design", metadata.model_dump(), review)
        permit_key = cursor["design_permission"]
        permit = cursor["postimages"][permit_key]
        cycle_key = "recovery/cycles/" + permit["cycle_id"]
        cycle = cursor["postimages"][cycle_key]
        outcome = {"status": "verified", "stage": "design", "candidate": ref.model_dump(),
                   "acceptance": data["acceptance"], "commit": commit, "metadata": digest(metadata.model_dump())}
        completed = {permit_key: {**permit, "phase": "completed", "outcome": outcome, "outcome_hash": digest(outcome)},
                     cycle_key: {**cycle, "phase": "completed", "outcomes": outcome}}
        if self.engine.recovery_policy.completion_updates(rid, permit_key, outcome) != completed:
            raise StateConflict("Design publication cannot complete a different permit/cycle")
        history_key = "recovery/gate-history/delivery-design-" + cursor["input"]["hash"]
        history = {"version": 1, "pending": {"stage": "design", "generation": value["guards"]["run/replans"],
            "reason": "Reassess architecture after delivery target advancement", "permit": permit_key,
            "controller_owned": True, "delivery_design_reentry": key},
            "checkpoints": {name: json.loads(self.artifacts.bytes(pointer)) for name, pointer in wires.items()},
            "raw_wires": wires, "recovery_refs": [cursor["input"], self.store.get(rid, key + "/design-handoff-input")]}
        manifest = DesignDocuments(self.engine).manifest(Path(ref.source))
        pending = {"output_protocol": "workspace-files-v1", "spec": data["spec"], "base": data["baseline"]["commit"],
            "candidate": ref.model_dump(), "metadata": metadata.model_dump(), "authority_sources": sources,
            "upstream_sources": {**{name: item for name, item in sources.items() if name not in {
                "design", "plan", "plan_revision/current"}}, "provider_research": digest(value["guards"]["provider_research"])},
            "request": self.design_review_context(cursor, ref, metadata), "source_hash": tree_hash(Path(ref.source)),
            "review_documents": manifest, "review_specification": digest(value["guards"]["clarify"]),
            "review": review.model_dump(), "review_artifact": invocation["artifact"], "commit": commit,
            "integrated": True, "delivery_design_reentry": key}
        updates = {"design": metadata.model_dump(), "candidate/design": pending,
            "design/review-receipt": {name: pending[name] for name in (
                "source_hash", "review_documents", "review_specification", "review", "review_artifact")},
            history_key: history, **authority_updates, **completed}
        expected = {**cursor["postimages"], **updates,
                    "workspace-candidate/" + ref.id: data, "authority/reviews/" + digest(review.model_dump()): authority,
                    "run/replans": value["guards"]["run/replans"] + 1}
        extra = [*cursor["guard_extra"], *(name for name in expected if name not in {
            "run/replans", "authority/submitted-answers"})]
        result = {"version": 1, "input": cursor["input"], "before": cursor, "candidate": ref.model_dump(),
            "metadata": metadata.model_dump(), "review": review.model_dump(), "invocation": invocation,
            "authority": authority, "updates": updates, "expected": expected, "extra": extra,
            "handoff": self.store.get(rid, key + "/design-handoff-input"), "history": history_key}
        result["gate_chain"] = self.publication_gate_chain(rid, key, ref, data, cursor)
        result_ref = self.artifacts.put(result, "delivery_design_publication")
        after = {**cursor, "phase": "design_accepted", "publication": result_ref}
        def publish(db, proposed):
            self.require_publication_artifact(result_ref, result)
            if (proposed != updates or self.require_current_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, key + "/design-publication") is not None
                    or self.store.checkpoint_get_db(db, rid, history_key) is not None
                    or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != data
                    or self.store.checkpoint_get_db(db, rid, "invocation/" + key + "/design-review") != invocation
                    or self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(review.model_dump())) != authority):
                raise StateConflict("Design stage changed before atomic publication/history/permit completion")
            self.require_original_wires(db, rid, value)
            self.require_accepted_design(db, rid, key, ref, data, metadata, review, invocation)
            self.require_publication_gate_chain(db, rid, result["gate_chain"])
            self.require_handoff_scene(rid, value, Path(data["handoff_receipt"]["target"]))
            row = db.execute("SELECT status,data FROM runs WHERE id=?", (rid,)).fetchone()
            body = json.loads(row[1])
            if row[0] != "RUNNING" or body.get("replans", 0) != value["guards"]["run/replans"]:
                raise StateConflict("Design stage return lost its current run/cumulative counter")
            body["replans"] = expected["run/replans"]
            db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(body, ensure_ascii=True), rid))
            return {key: after, key + "/design-publication": result_ref}
        # The ordinary slot is still the real old global preimage. Its successor
        # is published with the new accepted candidate in this same stage CAS.
        self.store.publish_candidate_stage(rid, "design", value["guards"]["candidate/design"], data, sources,
                                           updates, publication=publish)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.require_published_design_db(db, rid, key, after)["metadata"]

    def require_published_design_db(self, db, rid, key, cursor):
        """Validate this known stage afterimage without borrowing old authority."""
        producer = self.store.checkpoint_get_db(db, rid, key + "/design-publication")
        if (self.store.checkpoint_get_db(db, rid, key) != cursor
                or cursor.get("phase") != "design_accepted" or cursor.get("publication") != producer
                or self.store.checkpoint_get_db(db, rid, key + "/input") != {"version": 1, "input": cursor["input"]}):
            raise StateConflict("Accepted design stage lost its independent publication producer")
        result = self.require_publication_artifact(producer)
        expected, extra = self.published_expected(db, rid, key, cursor, result)
        if (result.get("version") != 1 or result.get("input") != cursor["input"]
                or cursor != {**result["before"], "phase": "design_accepted", "publication": producer}
                or self._guards(db, rid, extra) != expected):
            raise StateConflict("Accepted design stage has an unexplained authority/budget afterimage")
        value = self.artifacts.json(cursor["input"])
        activated = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
        replaced = set(result["updates"]) | (set(activated["changed"]) if activated is not None else set())
        final = self.final_publication_projection(db, rid, key)
        if final is not None:
            replaced.update(final["after"])
        self.require_original_wires(db, rid, value, replaced=replaced)
        ref = CandidateRef.model_validate(result["candidate"])
        data = self.candidates.record(ref)
        if (self.store.checkpoint_get_db(db, rid, key + "/design-handoff-input") != result["handoff"]
                or self.store.checkpoint_get_db(db, rid, "invocation/" + key + "/design-review") != result["invocation"]
                or self.engine.authority.receipt(rid, result["review"]) != result["authority"]
                or self.artifacts.json(result["invocation"]["artifact"]) != result["review"]):
            raise StateConflict("Accepted design stage lost its original independent invocation/authority")
        self.require_publication_gate_chain(db, rid, result["gate_chain"])
        self.require_current_integration(rid, key, value, Path(data["handoff_receipt"]["target"]), db=db)
        parent = CandidateRef.model_validate(value["pending"]["parent"])
        original = self.candidates.execution_state(parent)
        merged = CandidateRef.model_validate(value["pending"]["candidate"])
        self.candidates.verify_seal(merged, merged.seal)
        if (original["commit"] != value["journal"]["candidate"]
                or original["acceptance"] != value["journal"]["candidate_binding"]["acceptance"]
                or self.artifacts.json(self.artifacts.json(data["acceptance"])["metadata"]) != result["metadata"]):
            raise StateConflict("Accepted design stage changed original delivery acceptance or design metadata")
        return result

    def published_expected(self, db, rid, key, cursor, result):
        """Only a real normal plan permission may extend the design afterimage."""
        expected, extra = deepcopy(result["expected"]), list(result["extra"])
        owner = self.store.checkpoint_get_db(db, rid, key + "/plan-permission")
        if owner is None:
            return expected, extra
        from .models import parse_plan
        from .review_authority import source_identity
        permit = owner.get("afterimages", {}).get(owner.get("permit"), {})
        if (owner.get("version") != 1 or owner.get("publication") != cursor["publication"]
                or self.store.checkpoint_get_db(db, rid, owner.get("decision", "")) != owner.get("decision_value")
                or permit.get("phase") != "reserved" or permit.get("action", {}).get("action") != "plan_patch"
                or permit.get("plan_hash") != digest(parse_plan(expected["plan"]).model_dump())
                or permit.get("authority_sources") != source_identity(expected.get)):
            raise StateConflict("Plan permission lost its exact published design/normal decision producer")
        expected.update(owner["afterimages"])
        expected[owner["decision"]] = owner["decision_value"]
        extra.append(owner["decision"])
        started = self.store.checkpoint_get_db(db, rid, key + "/plan-start")
        if started is not None:
            changes = {owner["permit"]: {**permit, "phase": "started"}}
            if started != {"version": 1, "permission": digest(owner), "updates": changes}:
                raise StateConflict("Plan start lost its exact normal permission afterimage")
            expected.update(changes)
        activated = self.store.checkpoint_get_db(db, rid, key + "/plan-activation")
        if activated is not None:
            if any(activated["before"].get(name) != value for name, value in expected.items()):
                raise StateConflict("Plan activation cannot replace its original design/permission preimage")
            self.require_plan_activation_result(db, rid, key, activated)
            expected, extra = self.plan_activation_expected(db, rid, key, activated)
        return expected, extra

    async def authorize_plan(self, rid, key):
        """Normal bounded plan_patch authority, before any plan writer or change."""
        from .candidate_workspace import source_identity_scope
        from .models import parse_plan
        from .recovery import FailureRecord, RecoveryDecision
        cursor = self.require_current(rid, key)
        if cursor["phase"] != "design_accepted":
            raise StateConflict("Plan impact requires the newly published complete design approval")
        existing = self.store.get(rid, key + "/plan-permission")
        if existing is not None:
            self.engine.recovery_policy.validate_consumption(rid, existing["permit"], expected={"plan_patch"})
            return existing
        result = self.require_publication_artifact(cursor["publication"])
        plan = parse_plan(result["expected"]["plan"]) if result["expected"].get("plan") else None
        if plan is None:
            raise StateConflict("No-plan design continuation requires the independent coverage route, not a fabricated plan")
        ref = CandidateRef.model_validate(result["candidate"])
        data = self.candidates.record(ref)
        problem = FailureRecord.create(kind="contract", component="controller", origin_id="gates", step="upstream",
            obligations=["accepted_requirements"], evidence_refs=[key + "/design-publication"],
            evidence={"delivery_design_reentry": key, "publication": cursor["publication"],
                "reason": "The newly accepted design requires normal plan impact review before reusing task or final acceptance."})
        action = RecoveryDecision(failure_id=problem.id, action="plan_patch", budget_owner="gates",
            reason="Review the full plan impact and task continuity against the newly accepted design",
            evidence_refs=problem.evidence_refs)
        def publish(db, updates, receipt, receipt_value):
            if (self.require_current_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-permission") is not None):
                raise StateConflict("Plan impact input changed before its normal permission")
            permits = [(name, row) for name, row in updates.items() if name.startswith("recovery/permits/")]
            if len(permits) != 1 or permits[0][1]["action"] != action.model_dump():
                raise StateConflict("Plan impact cannot reserve another action or task writer")
            permit_key, _ = permits[0]
            owner = {"version": 1, "publication": cursor["publication"], "permit": permit_key,
                "decision": receipt, "decision_value": deepcopy(receipt_value), "failure": problem.model_dump(),
                "afterimages": {name: deepcopy(row) for name, row in updates.items()
                                if name in KEYS or any(name.startswith(prefix) for prefix in PREFIXES)}}
            return {key + "/plan-permission": owner}
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            await self.engine.recovery_policy.authorize(rid, problem, {"attempt": 1}, Path(ref.source), plan, action,
                operation=key + "/plan-owner", established=True, controller_owned=True,
                candidates={"plan_patch": action}, publication=publish)
        self.require_current(rid, key)
        return self.store.get(rid, key + "/plan-permission")

    async def start_plan(self, rid, key):
        owner = await self.authorize_plan(rid, key)
        def publish(db, updates):
            self.require_current_db(db, rid, key)
            if (self.store.checkpoint_get_db(db, rid, key + "/plan-permission") != owner
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-start") is not None
                    or updates != {owner["permit"]: {**owner["afterimages"][owner["permit"]], "phase": "started"}}):
                raise StateConflict("Plan owner cannot start another or replaced permission")
            return {key + "/plan-start": {"version": 1, "permission": digest(owner), "updates": deepcopy(updates)}}
        self.engine.recovery_policy.start(rid, owner["permit"], publication=publish)
        self.require_current(rid, key)
        return self.store.get(rid, owner["permit"])

    def plan_input(self, rid, key):
        from .models import parse_plan
        from .plan_proposals import design_impact_catalog
        cursor = self.require_current(rid, key)
        owner = self.store.get(rid, key + "/plan-permission")
        permit = self.engine.recovery_policy.validate_consumption(rid, owner["permit"], expected={"plan_patch"}) if owner else None
        if not permit or permit["phase"] != "started" or self.store.get(rid, key + "/plan-start") is None:
            raise StateConflict("Plan input requires its exact normally started plan permission")
        result = self.require_publication_artifact(cursor["publication"])
        plan = parse_plan(result["expected"]["plan"])
        ref = CandidateRef.model_validate(result["candidate"])
        target = self.artifacts.json(result["handoff"])["intent"]["target"]
        body = {"version": 1, "reentry": key, "publication": cursor["publication"], "permit": owner["permit"],
            "integration": target, "commit": self.candidates.record(ref)["commit"], "source_hash": tree_hash(Path(target)),
            "plan_hash": digest(plan.model_dump()),
            "base_revision": (result["expected"].get("plan_revision/current") or {}).get("revision", 1),
            **design_impact_catalog(plan)}
        value = {**body, "binding": digest(body)}
        previous = self.store.get(rid, key + "/plan-input")
        if previous is not None:
            if self.artifacts.json(previous) != value:
                raise StateConflict("Plan input cannot refresh its original publication/source/catalog")
            return value
        pointer = self.artifacts.put(value, "delivery_design_plan_input")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.require_current_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, key + "/plan-input") is not None):
                raise StateConflict("Plan input changed before its one-time reservation")
            self.store._put(db, rid, key + "/plan-input", pointer)
        return value

    async def prepare_plan_proposal(self, rid, key):
        from .evidence_admission import admission_context
        from .models import parse_plan
        from .plan_candidates import PlanCandidates
        from .plan_proposals import PROTOCOL_KEY, materialize, protocol
        await self.start_plan(rid, key)
        transition = self.plan_input(rid, key)
        owner = self.store.get(rid, key + "/plan-permission")
        plan = parse_plan(self.store.get(rid, "plan"))
        publication = self.require_publication_artifact(self.store.get(rid, key)["publication"])
        original = self.artifacts.json(publication["input"])
        retained = {name: value for name, value in original["guards"].items()
                    if name.startswith(("develop/task/", "task_state/")) or name == "develop/done"}
        history = self.artifacts.put(retained, "design_plan_task_history")
        context = {**admission_context(lambda name: self.store.get(rid, name),
            shared_browsers=self.engine.config.load().shared_cache.enabled),
            PROTOCOL_KEY: protocol("workspace-files-v1", design_impact=True), "plan_patch": True,
            "plan": plan.model_dump(), "base_revision": transition["base_revision"],
            "plan_proposal_base": {"plan_hash": digest(plan.model_dump()),
                "evidence_hash": digest(plan.evidence_contract.model_dump() if plan.evidence_contract else None)},
            "specification": self.store.get(rid, "clarify"), "design": self.store.get(rid, "design"),
            "design_review": DesignDocuments(self.engine).context(rid, Path(transition["integration"])),
            "previous_design": original["guards"]["design"], "previous_design_review": original["guards"]["design/review-receipt"],
            "accepted_task_history": history, "delivery_design_transition": transition,
            "failure": owner["failure"],
            "recovery_decision": self.store.get(rid, owner["permit"])["action"],
            "instruction": "Edit only the resulting plan document. Preserve all source/user/prototype gates. "
                "Propose retain/recheck/repair for EVERY old task and global obligation using the exact catalog. "
                "Uncertainty needs recheck; an impact claim never accepts code or grants a task writer."}
        identity = owner["failure"]["id"] + "/1"
        context_key = "recovery/patch-context/" + identity
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_current_db(db, rid, key)
            previous = self.store.checkpoint_get_db(db, rid, context_key)
            if previous is not None and previous != context:
                raise StateConflict("Design plan author cannot refresh its frozen normal patch context")
            if previous is None:
                self.store._put(db, rid, context_key, context)
        plans = PlanCandidates(self.engine)
        proposal, ref, pending = await plans.author(rid, identity, Path(transition["integration"]), context,
                                                  permit=owner["permit"])
        patch = materialize(proposal, plan, context)
        receipt = plans.materialization(rid, identity, pending, plan, proposal, patch, context, transition["source_hash"])
        return proposal, ref, pending, patch, receipt

    async def review_plan_proposal(self, rid, key):
        from .contract_corrections import validate_contract_review
        from .errors import AA2Error
        from .evidence_admission import validate_admission_review, validate_obligations
        from .models import parse_plan
        from .plan_candidates import PlanCandidates
        from .plan_proposals import DesignPlanReview, design_impact_sets, validate_design_impact
        from .plan_revision import (
            EvidencePatchReview,
            apply_patch,
            validate_timing_review,
        )
        proposal, ref, pending, patch, materialization = await self.prepare_plan_proposal(rid, key)
        previous = parse_plan(self.store.get(rid, "plan"))
        context = pending["context"]
        if previous.mode == "verification_only":
            raise StateConflict("Verification-only design impact requires its existing source-bound coverage execution")
        candidate, affected, reopen = apply_patch(previous, patch, proposal.base_revision, set(proposal.failure_ids),
            self.store.get(rid, "task_origins", {}), coverage_verified=False)
        artifact = self.artifacts.put(candidate.model_dump(), "materialized_plan_candidate")
        review_context = {**context, "review_kind": "plan_patch", "previous_plan": previous.model_dump(),
            "plan": candidate.model_dump(), "patch": patch.model_dump(),
            "plan_patch_proposal": proposal.model_dump(), "plan_patch_materialization": materialization,
            "plan_materialized_candidate": artifact, "unsupported_evidence_obligations": validate_obligations(candidate, context),
            "evidence_candidate_hash": digest(candidate.model_dump()),
            "affected": sorted(affected), "reopen": sorted(reopen), "project": self.engine.contexts.build(Path(ref.source)),
            "proposed_design_impact_hash": digest(proposal.design_impact.model_dump()),
            "instruction": "Independently review the COMPLETE materialized plan and EVERY old task/global obligation. "
                "Return a complete design_impact table; the author's table is only a proposal. "
                "Use recheck for uncertainty; do not infer repair or erase implementation/rounds. "
                "Preserve user requirements, new accepted design choices and independent/human prototype gates."}
        identity = pending["spec"]["operation"].removeprefix("recovery/patch/")
        review, invocation, authority = await PlanCandidates(self.engine).review(
            rid, pending, review_context, DesignPlanReview, "recovery/patch-review/" + identity)
        normalized = self.engine.authority.context(rid, review, review_context)
        # The normal admission contract has no design-impact fields. Keep its
        # exact view while retaining the FULL review in invocation/authority and
        # the separately checked impact result below.
        admission_view = EvidencePatchReview.model_validate(review.model_dump(exclude={
            "design_impact", "proposed_impact_hash"}))
        admission_error = None
        try:
            validate_admission_review(candidate, admission_view, normalized)
            validate_timing_review(patch, review, normalized)
            validate_contract_review(patch, review, normalized)
        except AA2Error as exc:
            admission_error = str(exc)  # Real rejected assessment, never an approval override.
        validate_design_impact(review, context)
        if review.proposed_impact_hash != digest(proposal.design_impact.model_dump()):
            raise StateConflict("Plan impact review lost the exact complete author proposal")
        from .candidate_workspace import delta
        from .check_production import additional_affected
        value = self.artifacts.json(self.store.get(rid, key)["input"])
        parent = CandidateRef.model_validate(value["pending"]["parent"])
        changed = delta(self.candidates.verify_seal(parent, parent.seal).entries,
                        self.candidates.verify_seal(ref, ref.seal).entries)
        production = additional_affected(previous, candidate, context.get("accepted_check_production"),
                                         review.evidence_assessment.check_production)
        obligations = (design_impact_sets(previous, candidate, review, structural=affected, reopen=reopen,
            production=production, changed_paths=[row["path"] for row in changed])
            if review.approved and admission_error is None else None)
        invocation_key = "invocation/recovery/patch-review/" + identity
        record = {"version": 1, "input": self.store.get(rid, key + "/plan-input"), "candidate": ref.model_dump(),
            "materialization": materialization, "plan": candidate.model_dump(), "patch": patch.model_dump(),
            "review": review.model_dump(), "invocation": invocation, "authority": authority,
            "structural_affected": sorted(affected), "structural_reopen": sorted(reopen),
            "controller_impact": obligations, "actual_delta": changed,
            "context": normalized, "admission_error": admission_error,
            "phase": "reviewed" if review.approved and admission_error is None else "rejected"}
        pointer = self.artifacts.put(record, "delivery_design_plan_review")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            require_plan_review_materials(db, self.engine, rid, pending, normalized)
            self.require_publication_artifact(invocation["artifact"], review.model_dump())
            if (self.store.checkpoint_get_db(db, rid, "recovery/patch-materialization/" + identity) != materialization
                    or self.store.checkpoint_get_db(db, rid, invocation_key) != invocation
                    or self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(review.model_dump())) != authority
                    or self.artifacts.json(pointer) != record):
                raise StateConflict("Plan impact review input/evidence changed before readonly publication")
            existing = self.store.checkpoint_get_db(db, rid, key + "/plan-review")
            if existing not in (None, pointer):
                raise StateConflict("Plan impact already has another retained review outcome")
            self.store._put(db, rid, key + "/plan-review", pointer)
        return record

    def require_plan_review(self, db, rid, key, record):
        """Consume an approved independent review without accepting a proposal."""
        from .plan_candidates import PlanCandidates
        from .plan_proposals import DesignPlanReview, validate_design_impact
        pointer = self.store.checkpoint_get_db(db, rid, key + "/plan-review")
        if not pointer or self.artifacts.json(pointer) != record or record.get("phase") != "reviewed":
            raise StateConflict("Plan acceptance requires its exact approved review consumer")
        review = DesignPlanReview.model_validate(record["review"])
        if not review.approved or record.get("admission_error") or record.get("controller_impact") is None:
            raise StateConflict("Rejected or unresolved plan review cannot advance acceptance")
        if record["controller_impact"]["unassigned_repair_obligations"]:
            raise StateConflict("Global repair obligations need exact task/owner resolution before activation")
        operation = record["authority"]["operation"]
        identity = operation.removeprefix("recovery/patch-review/")
        pending = self.store.checkpoint_get_db(db, rid, PlanCandidates.key(identity))
        require_plan_review_materials(db, self.engine, rid, pending, record["context"])
        self.require_publication_artifact(record["invocation"]["artifact"], record["review"])
        if (self.store.checkpoint_get_db(db, rid, "invocation/" + operation) != record["invocation"]
                or self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(record["review"])) != record["authority"]):
            raise StateConflict("Plan acceptance review invocation/authority changed")
        validate_design_impact(review, pending["context"])
        ref = CandidateRef.model_validate(record["candidate"])
        if pending["candidate"] != ref.model_dump():
            raise StateConflict("Plan acceptance changed the actual reviewed candidate")
        return ref, pending

    async def accept_plan_metadata(self, rid, key):
        """Normal source-bound plan gate and acceptance; no activation yet."""
        from .candidate_workspace import AcceptanceReceipt, source_identity_scope
        from .models import parse_plan
        record = await self.review_plan_proposal(rid, key)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            ref, pending = self.require_plan_review(db, rid, key, record)
        plan = parse_plan(record["plan"])
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            self.engine.authority.acceptance(rid, "plan", plan.model_dump(), record["review"])
        def publish(previous):
            def persist(current_ref, after, receipt):
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    actual, _ = self.require_plan_review(db, rid, key, record)
                    if (actual != current_ref or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != previous):
                        raise StateConflict("Plan source changed before normal gate/acceptance publication")
                    gate = self.artifacts.json(after["gates"]["plan_review"])
                    if gate != {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": "plan_review",
                                "passed": True, "evidence": [record["invocation"]["artifact"]], "spec_hash": digest(after["spec"])}:
                        raise StateConflict("Plan gate must bind this exact independent full impact review")
                    self.require_plan_gates(db, rid, key, current_ref, after, record)
                    self.store._put(db, rid, "workspace-candidate/" + ref.id, after)
            return persist
        if not data.get("acceptance") and not data.get("gates", {}).get("plan_review"):
            self.candidates.retain_gate(ref, "plan_review", [record["invocation"]["artifact"]], passed=True,
                                        publication=publish(data))
            data = self.candidates.record(ref)
        acceptance = self.candidates.accept(ref, plan.model_dump(), publication=publish(data))
        current = self.candidates.record(ref)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_plan_review(db, rid, key, record)
            if self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != current:
                raise StateConflict("Accepted plan candidate changed before consumer return")
            self.require_plan_acceptance(db, rid, key, ref, current, record)
            receipt = AcceptanceReceipt.model_validate(self.artifacts.json(acceptance))
            if (receipt.candidate != ref.id or receipt.seal != ref.seal or receipt.spec_hash != digest(current["spec"])
                    or receipt.gates != current["gates"] or receipt.contracts != current["spec"]["contracts"]
                    or self.artifacts.json(receipt.metadata) != record["plan"]):
                raise StateConflict("Plan acceptance changed its exact metadata/source/gates")
        return ref, plan, acceptance, record

    def require_plan_gates(self, db, rid, key, ref, data, record):
        """Consume the original baseline and actual review producers, never new claims."""
        _, pending = self.require_plan_review(db, rid, key, record)
        self.require_plan_precheck(db, rid, key, ref, data, pending)
        gate = self.require_publication_artifact(data["gates"]["plan_review"])
        if gate != {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": "plan_review",
                    "passed": True, "evidence": [record["invocation"]["artifact"]], "spec_hash": digest(data["spec"])}:
            raise StateConflict("Plan gate lost its original independent review evidence")
        self.require_plan_protection(db, rid, key, ref, data, pending)

    def require_plan_precheck(self, db, rid, key, ref, data, pending):
        """Original classification is required before choosing a protection branch."""
        baseline = self.require_publication_artifact(ref.baseline)
        transition = self.require_publication_artifact(
            self.store.checkpoint_get_db(db, rid, key + "/plan-input"))
        if (data.get("baseline") != baseline or baseline.get("commit") != transition["commit"]
                or pending["base_commit"] != transition["commit"]):
            raise StateConflict("Plan baseline differs from its immutable original input")
        precheck = self.require_publication_artifact(
            self.store.checkpoint_get_db(db, rid, key + "/plan-precheck-input"))
        if (precheck.get("candidate") != ref.model_dump() or precheck.get("input") != transition["binding"]
                or precheck.get("precheck") != data.get("precheck")
                or self.require_publication_artifact(data["precheck"]) != precheck.get("result")):
            raise StateConflict("Plan precheck differs from its original controller producer")
        return precheck["result"]

    def require_plan_protection(self, db, rid, key, ref, data, pending):
        precheck = self.require_plan_precheck(db, rid, key, ref, data, pending)
        self.require_protection_evidence(db, rid, key, ref, data, context=pending["context"])
        pointer = self.store.checkpoint_get_db(db, rid, key + "/plan-protection-input")
        if precheck["protected_paths"] or pointer is not None:
            chain = self.require_publication_artifact(pointer)
            proof = self.artifacts.json(data["gates"]["protection"])
            if (chain.get("candidate") != ref.model_dump() or chain.get("proof") != proof
                    or chain.get("precheck") != data["precheck"]
                    or self.store.checkpoint_get_db(db, rid, "invocation/" + proof["operation"]) != chain["invocation"]
                    or self.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(proof["invocation"]["result"])) != chain["authority"]):
                raise StateConflict("Plan protection differs from its immutable actual producer")

    def require_plan_acceptance(self, db, rid, key, ref, data, record):
        from .candidate_workspace import AcceptanceReceipt
        actual, _ = self.require_plan_review(db, rid, key, record)
        if actual != ref or data.get("status") not in {"ACCEPTED", "COMMITTED", "INTEGRATED"}:
            raise StateConflict("Plan commit requires its exact reviewed accepted candidate")
        self.require_plan_gates(db, rid, key, ref, data, record)
        receipt = AcceptanceReceipt.model_validate(self.artifacts.json(data["acceptance"]))
        gate = self.artifacts.json(data["gates"]["plan_review"])
        if (receipt.candidate != ref.id or receipt.seal != ref.seal or receipt.spec_hash != digest(data["spec"])
                or receipt.gates != data["gates"] or receipt.contracts != data["spec"]["contracts"]
                or self.artifacts.json(receipt.metadata) != record["plan"]
                or gate != {"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": "plan_review", "passed": True,
                            "evidence": [record["invocation"]["artifact"]], "spec_hash": digest(data["spec"])}):
            raise StateConflict("Plan acceptance lost its complete metadata or exact review gate")
        precheck = self.artifacts.json(data["precheck"])
        if precheck["seal"] != ref.seal:
            raise StateConflict("Plan acceptance precheck belongs to another source")
        for pointer in data["gates"].values():
            value = self.artifacts.json(pointer)
            if value.get("seal") != ref.seal:
                raise StateConflict("Plan acceptance gate changed its sealed source")
            for child in value.get("evidence", []):
                self.artifacts.bytes(child)

    def require_publication_artifact(self, pointer, expected=None):
        try:
            value = self.artifacts.json(pointer)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict("Design publication artifact is missing or corrupt; preserve its original outcome") from exc
        if expected is not None and value != expected:
            raise StateConflict("Design publication artifact differs from its prepared producer")
        return value

    def require_publication_bytes(self, pointer):
        try:
            return self.artifacts.bytes(pointer)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict("Retained plan production object is missing or corrupt; no replay is authorized") from exc

    def publication_gate_chain(self, rid, key, ref, data, cursor):
        """Freeze the actual old-basis gate chain before changing global design."""
        from .authoring import protection_context
        chain = {"version": 1, "objects": {}, "rows": {}, "authorities": {}, "protection_request": None}
        def artifact(pointer):
            chain["objects"][digest(pointer)] = {"reference": pointer, "value": self.artifacts.json(pointer)}
        for pointer in [data["precheck"], data["acceptance"], *data["gates"].values(), data["execution_gate"]]:
            artifact(pointer)
        artifact(self.artifacts.json(data["acceptance"])["metadata"])
        operations = [key + "/design-review"]
        if data["gates"].get("protection"):
            proof = self.artifacts.json(data["gates"]["protection"])
            operations.append(proof["operation"])
            chain["protection_request"] = protection_context(ref, self.protection_context(cursor),
                self.candidates.verify_seal(ref, ref.seal), data["precheck"])
        for operation in operations:
            row = self.store.get(rid, "invocation/" + operation)
            chain["rows"]["invocation/" + operation] = row
            authority = self.engine.authority.receipt(rid, row["result"])
            name = "authority/reviews/" + digest(row["result"])
            chain["rows"][name] = authority
            chain["authorities"][name] = authority
            artifact(row["artifact"])
        return chain

    def require_publication_gate_chain(self, db, rid, chain):
        """Validate historical producers, never rebind them to new global design."""
        from .review_authority import validate_review
        if chain.get("version") != 1:
            raise StateConflict("Unknown design publication gate chain")
        for item in chain["objects"].values():
            if self.require_publication_artifact(item["reference"]) != item["value"]:
                raise StateConflict("Published design gate content changed")
        for name, before in chain["rows"].items():
            if self.store.checkpoint_get_db(db, rid, name) != before:
                raise StateConflict("Published design gate invocation or authority changed")
            if name.startswith("invocation/") and before.get("cleanup_record"):
                self.engine.sandbox.confirm_record(before["cleanup_record"])
        for receipt in chain["authorities"].values():
            validate_review(receipt["review"], receipt["basis"])
            if not receipt["review"]["approved"]:
                raise StateConflict("A rejected historical gate cannot approve design publication")

    def prepare_design_source(self, rid, key):
        """Prepare D from the proven M; no model, writer or design approval."""
        cursor = self.require_current(rid, key)
        value = self.artifacts.json(cursor["input"])
        expected_guards = cursor.get("postimages", value["guards"])
        guard_extra = cursor.get("guard_extra", value["guard_extra"])
        owner_key = key + "/design-source"
        owner = self.store.get(rid, owner_key)
        fresh = owner is None
        if fresh:
            spec = CandidateSpec.for_run(self.store, run=rid, operation=owner_key, stage="design",
                purpose="architecture_reassessment", generation=value["journal"]["reintegrations"],
                allowed_paths=DESIGN_SCOPES, sensitive_paths=value["pending"]["spec"]["sensitive_paths"],
                contracts={"delivery_design_reentry": key, "delivery_design_input": cursor["input"]["hash"]})
            owner = {"version": 1, "phase": "creating", "input": cursor["input"], "spec": spec.model_dump(),
                     "parent": value["pending"]["parent"], "merge": value["pending"]["merge"]}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.store.checkpoint_get_db(db, rid, owner_key) is not None
                        or self._guards(db, rid, guard_extra) != expected_guards):
                    raise StateConflict("Design source input changed before initialization reservation")
                self._sources(rid, value)
                self.store._put(db, rid, owner_key, owner)
        if owner.get("phase") == "initialized":
            ref = CandidateRef.model_validate(owner["candidate"])
            require_design_source(self.candidates, ref, self.candidates.record(ref))
            return ref
        if owner.get("phase") != "creating" or owner.get("input") != cursor["input"]:
            raise StateConflict("Design source creation has an unknown or changed owner")
        if fresh:
            ref = self.candidates.create(CandidateSpec.model_validate(owner["spec"]), value["journal"]["incoming"],
                parent=CandidateRef.model_validate(owner["parent"]), initialization=owner["merge"])
        else:
            from .candidate_delivery import CandidateDelivery
            ref = CandidateDelivery(self.engine).recover_creation(rid, owner)
        if self.candidates.record(ref)["status"] == "PREPARED":
            self.candidates.initialize_recheck(ref)
        self.require_current(rid, key)
        updated = {**owner, "phase": "initialized", "candidate": ref.model_dump()}
        prepared = self.candidates.record(ref)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, rid, owner_key) != owner
                    or self.store.checkpoint_get_db(db, rid, key) != cursor
                    or self.store.checkpoint_get_db(db, rid, key + "/input") != {"version": 1, "input": cursor["input"]}
                    or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != prepared
                    or self._guards(db, rid, guard_extra) != expected_guards):
                raise StateConflict("Design source owner changed before completion")
            self._sources(rid, value)
            require_design_source(self.candidates, ref, prepared, owner=updated)
            self.store._put(db, rid, owner_key, updated)
        require_design_source(self.candidates, ref, self.candidates.record(ref))
        return ref


class FinalPreparation(CandidateFinal):
    """Normal final preparation with this finite continuation's original input."""

    def __init__(self, service, rid, owner, pointer, value):
        super().__init__(service.engine, key=owner + "/final-preparation")
        self.service, self.rid, self.owner, self.pointer, self.value = service, rid, owner, pointer, value
        self.completed_environment = None
        self.pending_image = deepcopy(self.store.get(rid, self.key))

    def guard(self, *, db=None):
        with authority_read_snapshot(self.store, db) as db:
            frozen = self.service.require_publication_artifact(self.value["input"])
            config = self.engine.config.load()
            current_config = {"environment": config.environment.model_dump(),
                "project_profile": config.project_profile, "sensitive_paths": config.sensitive_paths}
            if (self.store.checkpoint_get_db(db, self.rid, self.key + "/input") != self.pointer
                    or self.service.require_publication_artifact(self.pointer) != self.value
                    or self.service.require_current_final_input(db, self.rid, self.owner, frozen) != frozen or current_config != self.value["config"]
                    or self.store.checkpoint_get_db(db, self.rid, self.owner + "/final/initialization") != self.value["initialization"]):
                raise StateConflict("Final preparation changed its immutable owner/source/authority/budget input")
            pending = self.store.checkpoint_get_db(db, self.rid, self.key)
            seed = self.value["pending"]
            mutable = {"candidate", "metadata", "static", "environment_completion", "exports"}
            if (not isinstance(pending, dict)
                    or {key: value for key, value in pending.items() if key not in mutable}
                       != {key: value for key, value in seed.items() if key not in mutable}
                    or {key: value for key, value in pending["metadata"].items() if key != "document_refs"}
                       != {key: value for key, value in seed["metadata"].items() if key != "document_refs"}):
                raise StateConflict("Final preparation cannot replace its original normal request/spec/metadata")
            initial = CandidateRef.model_validate(seed["candidate"])
            ref = self.candidates.derived_ref(initial)
            claimed = CandidateRef.model_validate(pending["candidate"])
            if self.candidates.derived_ref(claimed) != ref:
                raise StateConflict("Final preparation lost its same-directory completed derivation chain")
            data = self.candidates.record(ref)
            require_final_source(self.candidates, ref, data)
            if data.get("acceptance"):
                pointer = self.store.checkpoint_get_db(db, self.rid, self.owner + "/final-acceptance/input")
                actual, _, expected, completed = self.service.final_acceptance_projection(db, self.rid, self.owner, pointer)
                if actual != ref or expected != data or completed is None:
                    raise StateConflict("Environment preparation cannot consume an unproven acceptance afterimage")
            self.require_statics(db, pending, ref)
            if (self.store.checkpoint_get_db(db, self.rid, self.key + "/protection/" + ref.seal["hash"]) is not None
                    or data.get("protection_observation") or data.get("gates", {}).get("protection")):
                self.require_protection(db, self.engine.authoring, ref, data)
            self.environment_proof(db, pending)
            return ref

    def environment_proof(self, db, pending):
        pointer = self.store.checkpoint_get_db(db, self.rid, self.key + "/environment")
        if pointer is None:
            if pending.get("environment_completion") is not None:
                raise StateConflict("Final environment consumer lost its original completion producer")
            return None
        value = self.service.require_publication_artifact(pointer)
        initial = CandidateRef.model_validate(self.value["pending"]["candidate"])
        before = CandidateRef.model_validate(value["input_candidate"])
        after = CandidateRef.model_validate(value["candidate"])
        actual = self.candidates.derived_ref(initial)
        completion = value["completion"]
        raw = completion["environment"]
        expected = {"version": 1, "status": "completed", "final_seal": after.seal,
            "plan_hash": digest(self.value["pending"]["request"]["plan"]),
            "environment": {field: raw[field] for field in ("prefix", "fingerprint", "resolution", "candidate_source")}}
        if (value["version"] != 1 or value["input"] != self.pointer or before.seal != value["input_seal"]
                or before.model_copy(update={"seal": initial.seal}) != initial
                or after.model_copy(update={"seal": initial.seal}) != initial
                or value["source"]["ref"] != after.model_dump() or value["source"]["spec"] != self.value["pending"]["spec"]
                or completion != expected or self.store.checkpoint_get_db(db, self.rid, "candidate-environment/" + after.id) != completion
                or self.candidates.derived_ref(before) != actual or self.candidates.derived_ref(after) != actual
                or pending.get("environment_completion") not in (None, completion)
                or pending.get("environment_completion") is None and pending != value["before_pending"]):
            raise StateConflict("Final environment lost its exact original input/plan/completion envelope")
        # The only source-producing work after the completed environment in
        # CandidateFinal.prepare is its already reserved finite lock export.
        from . import candidate_exports
        from .candidate_workspace import DerivationReceipt
        data = self.candidates.record(actual)
        seal = after.seal
        for pointer in data["derivations"]:
            receipt = DerivationReceipt.model_validate(self.service.require_publication_artifact(pointer))
            if receipt.input_seal != seal:
                continue
            if receipt.generator != candidate_exports.GENERATOR or receipt.generator_version != candidate_exports.VERSION:
                raise StateConflict("Post-environment final source needs its exact export derivation")
            for path in receipt.outputs:
                candidate_exports.output_proof(self.candidates, actual, data, receipt.generator, receipt.generator_version, path)
            seal = receipt.output_seal
        if seal != actual.seal:
            raise StateConflict("Final environment cannot adopt an unproven subsequent source")
        return value

    def require_inputs(self, rid, integration, pending):
        if rid != self.rid or str(integration) != self.service.require_publication_artifact(self.value["input"])["scene"]["path"]:
            raise StateConflict("Final preparation cannot change its run/integration binding")
        return self.guard()

    def save_pending(self, rid, pending, *, producers=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.guard(db=db)
            if rid != self.rid or self.store.checkpoint_get_db(db, rid, self.key) != self.pending_image:
                raise StateConflict("Final preparation consumer changed before its exact pending CAS")
            mutable = {"candidate", "metadata", "static", "environment_completion", "exports"}
            seed = self.value["pending"]
            if ({key: value for key, value in pending.items() if key not in mutable}
                    != {key: value for key, value in seed.items() if key not in mutable}
                    or {key: value for key, value in pending["metadata"].items() if key != "document_refs"}
                    != {key: value for key, value in seed["metadata"].items() if key != "document_refs"}):
                raise StateConflict("Final pending publication cannot replace its original contract")
            self.environment_proof(db, pending)
            ref = self.candidates.derived_ref(CandidateRef.model_validate(self.value["pending"]["candidate"]))
            self.require_statics(db, pending, ref, producers=producers)
            for key, value in (producers or {}).items():
                if self.store.checkpoint_get_db(db, rid, key) not in (None, value):
                    raise StateConflict("Final static completion cannot replace its original producer")
                self.store._put(db, rid, key, value)
            self.store._put(db, rid, self.key, pending)
        self.pending_image = deepcopy(pending)

    def require_statics(self, db, pending, current, *, producers=None):
        from .candidate_workspace import DerivationReceipt
        expected = CandidateRef.model_validate(self.value["pending"]["candidate"])
        data = self.candidates.record(current)
        seal = self.candidates.verify_seal(current, current.seal)
        incomplete = False
        for name, path in (("agent_instructions", "AGENTS.md"), ("runtime_instructions", "README.md")):
            prefix = self.key + "/static/" + name
            source = self.store.checkpoint_get_db(db, self.rid, prefix + "/input")
            output = (producers or {}).get(prefix + "/completed", self.store.checkpoint_get_db(db, self.rid, prefix + "/completed"))
            step = pending.get("static", {}).get(name)
            owned = [item for item in data["derivations"] if self.service.require_publication_artifact(item).get("generator") == name]
            if len(owned) > 1:
                raise StateConflict("Final fixed generator has more than its unique original receipt")
            if incomplete and (source is not None or output is not None or step is not None):
                raise StateConflict("Final fixed static sequence lost its preceding completion")
            if source is None:
                if output is not None or step is not None or owned:
                    raise StateConflict("Final fixed static source input is missing; never rerender a completed step")
                incomplete = True
                continue
            if source != {"version": 1, "input": self.pointer, "candidate": expected.model_dump(),
                    "generator": name, "generator_version": "1", "path": path, "text": source["text"]}:
                raise StateConflict("Final fixed static input changed its original source/path/generator")
            self.service.require_publication_bytes(source["text"])
            journal_key = "candidate-static/" + digest([expected.id, expected.seal, name, "1", path])
            journal = self.store.checkpoint_get_db(db, self.rid, journal_key)
            if journal is not None:
                reserved = {"version": 1, "status": "reserved", "input": expected.model_dump(), "output": source["text"],
                    "generator": name, "generator_version": "1", "path": path}
                if (journal.get("status") not in {"reserved", "completed"} or {
                        key: value for key, value in journal.items() if key not in {"status", "candidate", "receipt"}}
                        != {key: value for key, value in reserved.items() if key != "status"}):
                    raise StateConflict("Final fixed static journal changed its exact original invocation")
                if journal["status"] == "reserved" and journal != reserved:
                    raise StateConflict("Reserved final static journal contains an unproven completion")
            elif owned or output is not None:
                raise StateConflict("Final fixed static lost its original candidate-static journal")
            if output is None:
                if step is not None:
                    raise StateConflict("Final static consumer lost its independent completion producer")
                incomplete = True
                continue
            receipt = self.service.require_publication_artifact(output["receipt"])
            successor = CandidateRef.model_validate(output["candidate"])
            wanted = {"input": expected.model_dump(), "path": path, "text": source["text"], "receipt": output["receipt"]}
            if (output != {"version": 1, "input": digest(source), "candidate": successor.model_dump(), "receipt": output["receipt"]}
                    or step != wanted or output["receipt"] not in owned
                    or receipt["generator"] != name or receipt["generator_version"] != "1" or receipt["outputs"] != [path]
                    or receipt["input_seal"] != expected.seal or receipt["output_seal"] != successor.seal
                    or self.candidates.derived_ref(successor) != current
                    or seal.entries.get(path, {}).get("hash") != source["text"]["hash"]):
                raise StateConflict("Final fixed static completion/consumer differs from its unique original receipt")
            if len(owned) != 1 or journal is None:
                raise StateConflict("Final fixed static completion has no exact singleton original journal/receipt")
            if journal["status"] == "completed" and journal != {**reserved, "status": "completed",
                    "candidate": successor.model_dump(), "receipt": output["receipt"]}:
                raise StateConflict("Completed final static journal changed its original candidate/receipt")
            DerivationReceipt.model_validate(receipt)
            expected = successor

    def static(self, rid, pending, name, path, render):
        fixed = {"agent_instructions": "AGENTS.md", "runtime_instructions": "README.md"}
        if rid != self.rid or fixed.get(name) != path:
            raise StateConflict("Final preparation only owns the two fixed normal static steps")
        current = self.guard()
        prefix = self.key + "/static/" + name
        source = self.store.get(rid, prefix + "/input")
        expected = CandidateRef.model_validate(self.value["pending"]["candidate"])
        if name == "runtime_instructions":
            previous = self.store.get(rid, self.key + "/static/agent_instructions/completed")
            if not previous:
                raise StateConflict("Runtime instructions require their original preceding static step")
            expected = CandidateRef.model_validate(previous["candidate"])
        if source is None:
            if current != expected:
                raise StateConflict("Final static source advanced without its frozen input; do not render again")
            text = self.artifacts.put(render(Path(current.source)).encode("utf-8"), "controller_source_output")
            source = {"version": 1, "input": self.pointer, "candidate": expected.model_dump(),
                "generator": name, "generator_version": "1", "path": path, "text": text}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.guard(db=db) != current or self.store.checkpoint_get_db(db, rid, self.key) != self.pending_image
                        or self.store.checkpoint_get_db(db, rid, prefix + "/input") is not None):
                    raise StateConflict("Final static input changed before its once-only reservation")
                self.service.require_publication_bytes(text)
                self.store._put(db, rid, prefix + "/input", source)
        completed = self.store.get(rid, prefix + "/completed")
        if completed is not None:
            with authority_read_snapshot(self.store) as db:
                self.require_statics(db, pending, current)
            return current
        data = self.candidates.record(current)
        matches = [item for item in data["derivations"] if (lambda row:
            row.get("generator") == name and row.get("generator_version") == "1"
            and row.get("input_seal") == expected.seal and row.get("outputs") == [path])(
                self.service.require_publication_artifact(item))]
        if matches:
            if len(matches) != 1:
                raise StateConflict("Final static completion is ambiguous; preserve every receipt")
            receipt = matches[0]
            successor = expected.model_copy(update={"seal": self.service.require_publication_artifact(receipt)["output_seal"]})
        else:
            if current != expected:
                raise StateConflict("Final static generation lacks its original completed prefix")
            successor, receipt = self.candidates.derive_text(expected, generator=name, version="1", path=path,
                text=self.service.require_publication_bytes(source["text"]).decode("utf-8"))
        completed = {"version": 1, "input": digest(source), "candidate": successor.model_dump(), "receipt": receipt}
        proposed = {**pending, "candidate": successor.model_dump(), "static": {**pending.get("static", {}), name: {
            "input": expected.model_dump(), "path": path, "text": source["text"], "receipt": receipt}}}
        self.save_pending(rid, proposed, producers={prefix + "/completed": completed})
        pending.clear()
        pending.update(proposed)
        return self.candidates.derived_ref(successor)

    def precheck_producer(self, ref):
        self.guard()
        before = self.candidates.record(ref)
        captured = {}
        self.candidates.precheck(ref, publication=lambda actual, after, receipt: captured.update(ref=actual, receipt=receipt))
        if captured.get("ref") != ref or captured.get("receipt") != before.get("precheck"):
            raise StateConflict("Final protection classification differs from the actual controller precheck")
        value = {"version": 1, "input": self.pointer, "candidate": ref.model_dump(), "precheck": before["precheck"],
            "result": self.service.require_publication_artifact(before["precheck"])}
        pointer = self.artifacts.put(value, "delivery_final_precheck")
        name = self.key + "/precheck/" + ref.seal["hash"]
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.guard(db=db)
            if (self.store.checkpoint_get_db(db, self.rid, "workspace-candidate/" + ref.id) != before
                    or self.store.checkpoint_get_db(db, self.rid, self.key) != self.pending_image
                    or self.store.checkpoint_get_db(db, self.rid, name) not in (None, pointer)):
                raise StateConflict("Final precheck changed before its immutable protection input publication")
            self.service.require_publication_artifact(pointer, value)
            self.store._put(db, self.rid, name, pointer)
        return pointer

    def require_protection(self, db, authoring, ref, data):
        from .authoring import protection_context, validate_protection_authority
        precheck_key = self.key + "/precheck/" + ref.seal["hash"]
        precheck = self.service.require_publication_artifact(self.store.checkpoint_get_db(db, ref.run, precheck_key))
        if precheck != {"version": 1, "input": self.pointer, "candidate": ref.model_dump(), "precheck": data["precheck"],
                "result": self.service.require_publication_artifact(data["precheck"])}:
            raise StateConflict("Final protection lost its original controller classification")
        name = self.key + "/protection/" + ref.seal["hash"]
        pointer = self.store.checkpoint_get_db(db, ref.run, name)
        if not precheck["result"]["protected_paths"] and pointer is None:
            return
        value = self.service.require_publication_artifact(pointer)
        request = protection_context(ref, self.value["pending"]["request"], self.candidates.verify_seal(ref, ref.seal), data["precheck"])
        proof, saved, authority = value["proof"], value["invocation"], value["authority"]
        if (value["input"] != self.pointer or value["candidate"] != ref.model_dump() or value["request"] != request
                or proof != self.service.require_publication_artifact(data["protection_observation"])
                or proof["invocation"] != saved or proof["request"] != digest(request)
                or self.store.checkpoint_get_db(db, ref.run, "invocation/" + proof["operation"]) != saved
                or self.store.checkpoint_get_db(db, ref.run, "authority/reviews/" + digest(saved["result"])) != authority
                or self.service.require_publication_artifact(saved["artifact"]) != saved["result"]
                or validate_protection_authority(self.candidates, ref, request, proof["operation"], saved) != authority):
            raise StateConflict("Final protection lost its exact original invocation/authority/artifact chain")
        if proof["approved"] and data.get("gates", {}).get("protection") != data["protection_observation"]:
            raise StateConflict("Final protection gate no longer matches the approved observation")

    def publish_protection(self, authoring, ref, before, after, request):
        from .authoring import protection_context
        expected = protection_context(ref, self.value["pending"]["request"], self.candidates.verify_seal(ref, ref.seal), before["precheck"])
        proof = self.service.require_publication_artifact(after["protection_observation"])
        saved = self.store.get(ref.run, "invocation/" + proof["operation"])
        authority = authoring.agent.require_protection_invocation(ref, request, ReviewResult, saved)
        value = {"version": 1, "input": self.pointer, "candidate": ref.model_dump(), "request": request,
            "proof": proof, "invocation": saved, "authority": authority}
        pointer = self.artifacts.put(value, "delivery_final_protection")
        name = self.key + "/protection/" + ref.seal["hash"]
        wanted = {**before, "protection_observation": after["protection_observation"]}
        if proof["approved"]:
            wanted["gates"] = {**before.get("gates", {}), "protection": after["protection_observation"]}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.guard(db=db)
            if (request != expected or after != wanted or self.store.checkpoint_get_db(db, ref.run, "workspace-candidate/" + ref.id) != before
                    or self.store.checkpoint_get_db(db, ref.run, self.key) != self.pending_image
                    or self.store.checkpoint_get_db(db, ref.run, name) not in (None, pointer)):
                raise StateConflict("Final protection changed before its actual gate publication CAS")
            self.service.require_publication_artifact(pointer, value)
            self.store._put(db, ref.run, name, pointer)
            self.require_protection(db, authoring, ref, after)
            self.store._put(db, ref.run, "workspace-candidate/" + ref.id, after)

    def execution_publication(self, authoring, ref):
        self.precheck_producer(ref)
        before = self.candidates.record(ref)
        def publish(actual, after, receipt):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.guard(db=db)
                self.require_protection(db, authoring, ref, before)
                protected = self.service.require_publication_artifact(before["precheck"])["protected_paths"]
                if (actual != ref or self.store.checkpoint_get_db(db, ref.run, "workspace-candidate/" + ref.id) != before
                        or self.store.checkpoint_get_db(db, ref.run, self.key) != self.pending_image
                        or after != {**before, "status": "EXECUTION_AUTHORIZED", "execution_gate": receipt}
                        or protected and receipt != before["gates"]["protection"]
                        or not protected and self.service.require_publication_artifact(receipt) != {
                            "version": 1, "candidate": ref.id, "seal": ref.seal,
                            "kind": "no_protected_delta", "precheck": before["precheck"]}):
                    raise StateConflict("Final execution authorization changed its exact protected beforeimage")
                self.store._put(db, ref.run, "workspace-candidate/" + ref.id, after)
        return publish

    async def prepare_environment(self, ref, rid, plan, request, *, require_current):
        with authority_read_snapshot(self.store) as db:
            self.guard(db=db)
            pending_before = self.store.checkpoint_get_db(db, rid, self.key)
            known = self.environment_proof(db, pending_before)
        if known is not None:
            from .environment import Environment
            raw = known["completion"]["environment"]
            environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
            if not self.engine.environments.valid(environment.prefix, environment.fingerprint):
                raise StateConflict("Completed final environment changed; do not reinstall it")
            self.completed_environment = known["completion"]
            return CandidateRef.model_validate(known["candidate"]), environment
        def completion_publication(updated, environment, completion, *, cached):
            if cached:
                # A mutable completed row alone cannot recover a lost original
                # producer. Real interrupted publications commit the pair below.
                raise StateConflict("Completed final environment lost its original owner publication")
            expected = {"version": 1, "status": "completed", "final_seal": updated.seal,
                "plan_hash": digest(plan.model_dump()), "environment": {"prefix": str(environment.prefix),
                    "fingerprint": environment.fingerprint, "resolution": environment.resolution,
                    "candidate_source": environment.candidate_source}}
            if completion != expected:
                raise StateConflict("Final environment changed its actual returned complete envelope")
            source = self.candidates.record(updated)
            value = {"version": 1, "input": self.pointer, "input_candidate": ref.model_dump(), "input_seal": ref.seal,
                "candidate": updated.model_dump(), "source": source, "completion": deepcopy(expected), "before_pending": pending_before}
            pointer = self.artifacts.put(value, "delivery_final_environment_completion")
            started = {"version": 1, "status": "started", "input_seal": ref.seal, "plan_hash": digest(plan.model_dump())}
            def publish(db, updates):
                self.guard(db=db)
                if (updates != {"candidate-environment/" + ref.id: completion}
                        or self.store.checkpoint_get_db(db, rid, self.key) != pending_before
                        or self.store.checkpoint_get_db(db, rid, "candidate-environment/" + ref.id) != started
                        or self.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != source
                        or self.store.checkpoint_get_db(db, rid, self.key + "/environment") is not None):
                    raise StateConflict("Final environment changed before its actual atomic completed publication")
                self.service.require_publication_artifact(pointer, value)
                return {self.key + "/environment": pointer}
            return publish
        captured = {}
        updated, environment = await self.engine._candidate_environment(ref, rid, plan, request,
            require_current=require_current, completion_out=captured, completion_publication=completion_publication)
        with authority_read_snapshot(self.store) as db:
            value = self.environment_proof(db, self.store.checkpoint_get_db(db, rid, self.key))
        if (value is None or value["completion"] != captured.get("receipt")
                or value["candidate"] != updated.model_dump() or value["before_pending"] != pending_before):
            raise StateConflict("Final environment lost its original completed publication before adapter consumption")
        expected = value["completion"]
        self.completed_environment = deepcopy(expected)
        return updated, environment

    def environment_receipt(self, rid, ref):
        with authority_read_snapshot(self.store) as db:
            value = self.environment_proof(db, self.store.checkpoint_get_db(db, rid, self.key))
        if (value is None or self.completed_environment != value["completion"]
                or self.completed_environment != super().environment_receipt(rid, ref)):
            raise StateConflict("Final environment producer changed after its actual completion")
        return self.completed_environment

    def environment(self, rid, pending):
        with authority_read_snapshot(self.store) as db:
            if self.environment_proof(db, pending) is None:
                raise StateConflict("Final environment has no independently completed producer")
        return super().environment(rid, pending)


def require_final_export_source(candidates, ref, data, *, publish=False):
    require_final_source(candidates, ref, data)
    key = candidates.artifacts.json(ref.baseline)["contracts"]["delivery_final_reentry"]
    pointer = candidates.store.get(ref.run, key + "/final-preparation/input")
    try:
        value = candidates.artifacts.json(pointer)
        if (value["owner"] != key or value["run"] != ref.run or value["pending"]["spec"] != data["spec"]
                or value["initialization"] != candidates.store.get(ref.run, key + "/final/initialization")
                or value["input"] != candidates.store.get(ref.run, key + "/final-input")):
            raise StateConflict("Final export lost its exact normal preparation/source reservation")
        if publish:
            guard = _final_preparation.get()
            selected = getattr(guard, "__self__", None)
            if selected is None or selected.owner != key or selected.candidates is not candidates or selected.pointer != pointer:
                raise StateConflict("Final exports require their active controller preparation scope")
            guard()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Final export preparation evidence is missing/corrupt") from exc


def final_protection_preparer(authoring, ref):
    key = authoring.candidates.artifacts.json(ref.baseline).get("contracts", {}).get("delivery_final_reentry")
    if not key:
        return None
    selected = getattr(_final_preparation.get(), "__self__", None)
    if (selected is None or selected.owner != key or selected.rid != ref.run
            or selected.candidates is not authoring.candidates
            or selected.value["pending"]["candidate"]["id"] != ref.id):
        raise StateConflict("Final protection lost its active original preparation owner")
    return selected


def data_registered(db, rid, pointer):
    kinds = {row[0] for row in db.execute("SELECT kind FROM artifact_kinds WHERE hash=?", (pointer["hash"],))}
    owners = {row[0] for row in db.execute("SELECT run_id FROM artifact_owners WHERE hash=?", (pointer["hash"],))}
    if (kinds or owners) and (pointer["kind"] not in kinds or rid not in owners):
        raise StateConflict("Final record registration is incomplete or belongs to another producer")
    return bool(kinds or owners)


def require_registered_data(store, artifacts, db, rid, pointer, expected):
    if not data_registered(db, rid, pointer):
        raise StateConflict("Final record lost its completed artifact registration")
    try:
        if artifacts.reference(expected, pointer["kind"]) != pointer or artifacts.json(pointer) != expected:
            raise StateConflict("Final record differs from its original deterministic bytes")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Registered final record is missing/corrupt; it cannot be regenerated") from exc


def require_final_creation(candidates, spec, commit, parent, initialization):
    selected = _final_creation.get()
    if selected is None:
        raise StateConflict("Final continuation creation requires its unique controller reservation")
    service, rid, key, owner, frozen = selected
    with service.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (service.candidates is not candidates or rid != spec.run or parent is not None or initialization is not None
                or owner["spec"] != spec.model_dump() or owner["base"] != commit
                or service.final_input(db, rid, key) != frozen
                or service.store.checkpoint_get_db(db, rid, key + "/final") != owner
                or service.store.checkpoint_get_db(db, rid, key + "/final/input") != owner["producer"]
                or service.require_publication_artifact(owner["producer"]) != {
                    field: owner[field] for field in ("version", "input", "spec", "base")}):
            raise StateConflict("Final creation lost its original controller/input reservation")


def require_final_source(candidates, ref, data, *, owner=None):
    """Consume only the exact no-author initial source and its durable producer."""
    from .candidate_workspace import SourceSeal
    from .skill_candidates import verify_anchors
    from .workspace import CandidateGit
    store, artifacts = candidates.store, candidates.artifacts
    try:
        spec = data["spec"]
        baseline = artifacts.json(ref.baseline)
        key = baseline["contracts"]["delivery_final_reentry"]
        name = key + "/final"
        published = owner is None
        owner = owner if owner is not None else store.get(ref.run, name, {})
        producer = store.get(ref.run, name + "/input")
        body = artifacts.json(producer)
        frozen = artifacts.json(body["input"])
        initial = ref.model_copy(update={"seal": data["input_seal"]})
        if (producer != owner.get("producer") or store.get(ref.run, key + "/final-input") != body["input"]
                or owner.get("candidate") != initial.model_dump()
                or {field: owner[field] for field in ("version", "input", "spec", "base")} != body
                or body["spec"] != spec or spec["stage"] != "readme" or spec["purpose"] != "delivery_continuation"
                or spec["operation"] != name or spec["run"] != ref.run or spec["contracts"] != baseline["contracts"]
                or spec["contracts"].get("delivery_final_input") != body["input"]["hash"]
                or spec["contracts"].get("plan") != digest(frozen["plan"])
                or frozen["run"] != ref.run or frozen["owner"] != key or body["base"] != frozen["scene"]["head"]
                or data["baseline"] != baseline or baseline["commit"] != body["base"]
                or data.get("writer") or data.get("parent") or data.get("initialization")):
            raise StateConflict("Final source changed its original no-author ownership/baseline")
        if published:
            initialization = store.get(ref.run, name + "/initialization")
            initialized = artifacts.json(initialization)
            expected = initialized["candidate"]
            if (store.get(ref.run, name + "/initialization-prepared") != initialization
                    or store.get(ref.run, name + "/initialization-start") != {
                        "version": 1, "source": initial.model_dump(), "candidate": initialized["before"], "input": producer,
                        "outputs": {"observation": expected["initialization_observation"], "initialization": initialization}}
                    or owner != initialized["consumer"] or owner["phase"] != "initialized"
                    or initialized["version"] != 1 or expected["ref"] != initial.model_dump()
                    or expected["status"] != "INITIALIZED" or expected["spec"] != spec
                    or data.get("initialization_observation") != expected["initialization_observation"]
                    or artifacts.json(expected["initialization_observation"]) != {
                        "version": 1, "kind": "controller_delivery_continuation", "candidate": initial.model_dump(),
                        "spec_hash": digest(spec), "baseline": ref.baseline, "owner": name, "input": producer}):
                raise StateConflict("Final source lost its independent initialization producer")
            with store.connect() as db:
                require_registered_data(store, artifacts, db, ref.run, initialization, initialized)
                require_registered_data(store, artifacts, db, ref.run, expected["initialization_observation"], {
                    "version": 1, "kind": "controller_delivery_continuation", "candidate": initial.model_dump(),
                    "spec_hash": digest(spec), "baseline": ref.baseline, "owner": name, "input": producer})
        elif owner.get("phase") != "creating" or data["status"] != "PREPARED":
            raise StateConflict("Final source cannot adopt another initialization phase")
        seal = SourceSeal.model_validate(artifacts.json(initial.seal))
        candidates.verify_seal(ref, ref.seal)
        controller = CandidateGit(store.root.parent, Path(ref.source), store.root / "candidate-control" / ref.run / ref.id, readonly=True)
        anchors = verify_anchors(candidates, ref, data)
        created = set()
        for path, row in anchors.items():
            owned = store.get(ref.run, "skills/anchor/" + ref.id + "/" + digest(path), {})
            if (row.get("created") is True and not row.get("inherited") and row.get("version") == 1
                    and row.get("mode") == 0o755 and baseline["accepted_entries"].get(path) is None
                    and owned.get("receipt") in data.get("mount_anchors", [])
                    and artifacts.json(owned["receipt"]) == row
                    and owned == {**{field: value for field, value in row.items() if field != "identity"},
                                  "receipt": owned["receipt"]}):
                created.add(path)
        scaffold = {path for path, entry in seal.entries.items() if path not in frozen["scene"]["modes"]
            and entry == {"kind": "directory", "mode": 0o755}
            and path in created}
        if (baseline["public"] | baseline["inherited"] != frozen["scene"]["entries"]
                or baseline["tree"] != controller.tree(body["base"]) or seal.root_mode != frozen["scene"]["root"][2]
                or seal.author_delta or any(row != {"path": row["path"], "before": None,
                    "after": {"kind": "directory", "mode": 0o755}} or row["path"] not in scaffold for row in seal.delta)):
            raise StateConflict("Final source differs from its complete accepted integration tree/root")
        for path, entry in seal.entries.items():
            if path not in frozen["scene"]["modes"]:
                if (not any(path == root or root.startswith(path + "/") for root in anchors)
                        or entry != {"kind": "directory", "mode": 0o755}):
                    raise StateConflict("Final source contains an unexplained initial member")
            elif entry["mode"] != frozen["scene"]["modes"][path]:
                raise StateConflict("Final source lost an original source mode")
        controller.require_tree(baseline["tree"], baseline, seal, artifacts)
        return set()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Final initialization evidence is missing/corrupt; do not recreate it") from exc


@contextmanager
def authority_read_snapshot(store, db=None):
    """Reuse a consumer's transaction; standalone proof reads need no writer lock."""
    if db is not None:
        if not db.in_transaction:
            raise StateConflict("Authority proof requires the caller's active state snapshot")
        yield db
        return
    with store.connect() as current:
        current.execute("BEGIN")
        yield current


def record_task_preparation(engine, db, rid, task, record, previous, updated):
    key = record["journal"].get("delivery_design_reentry")
    if not key:
        return
    service = DeliveryDesignReentry(engine)
    pointer, mapping = service.require_task_transition_db(db, rid, key)
    dispatch = engine.store.checkpoint_get_db(db, rid, key + "/task-followup-dispatch")
    name = "develop/task/" + task.id
    episode = updated["plan_recheck"]
    producer_key = key + "/task-prepared/" + task.id
    if (not dispatch or dispatch["input"] != pointer or dispatch["updates"].get(name) != previous
            or engine.store.checkpoint_get_db(db, rid, name) != previous
            or engine.store.checkpoint_get_db(db, rid, episode) != record
            or record.get("phase") != "initialized" or record.get("previous") != previous
            or record.get("task") != task.model_dump() or record.get("candidate") != updated.get("candidate")
            or record.get("permit") != previous.get("recovery_permit")
            or mapping["tasks"][task.id]["disposition"] != "recheck"
            or updated.get("phase") != "sealed" or engine.store.checkpoint_get_db(db, rid, producer_key) is not None):
        raise StateConflict("Task preparation cannot publish an unrelated normal inspection consumer")
    engine.store._put(db, rid, producer_key, {"version": 1, "input": pointer, "dispatch": digest(dispatch),
        "episode": episode, "record_hash": digest(record), "before": previous, "consumer": updated})


def task_current_guard(engine, rid, task, saved, base, plan):
    if not saved.get("plan_recheck"):
        return None
    published = current_published_plan_consumer(engine, rid)
    if published is None:
        return None
    key = published["delivery_design_reentry"]
    def guard():
        from .plan_task_recheck import require
        with authority_read_snapshot(engine.store) as db:
            DeliveryDesignReentry(engine).require_current_db(db, rid, key)
            current = engine.store.checkpoint_get_db(db, rid, "develop/task/" + task.id)
            require(engine, rid, task, base, plan, current, db=db)
    guard()
    return guard


@contextmanager
def task_inspection_scope(engine, rid, task, saved, base, plan):
    guard = task_current_guard(engine, rid, task, saved, base, plan)
    if guard is None:
        yield
        return
    token = _task_inspection_dispatch.set((engine, rid, task, guard))
    try:
        yield
    finally:
        _task_inspection_dispatch.reset(token)


def require_task_inspection_dispatch(stage=None, work=None, rid=None, operation=None, access=None, *, context=None, schema=None):
    from .candidate_environment_prerequisite import require_readiness_dispatch
    require_readiness_dispatch()
    final_guard = _final_preparation.get()
    if final_guard is not None:
        final_guard()
    checks_guard = _final_checks_guard.get()
    if checks_guard is not None:
        checks_guard()
    final_review = _final_review_dispatch.get()
    if final_review is not None:
        guard, run, ref, expected, op = final_review
        guard()
        if rid is not None and (rid != run or stage != "material_probe"):
            from .delivery_review_correction import require_dispatch as require_correction_dispatch
            request, expected_schema = guard.request
            if not require_correction_dispatch(stage, work, rid, operation, access, context, schema,
                    run, ref, expected, op, request, expected_schema):
                if rid != run or stage != "verify" or str(work) != ref.source or operation != op or access != expected:
                    raise StateConflict("Final review dispatch lost its exact readonly operation/source/access")
                if context != request or schema is None or schema.model_json_schema() != expected_schema:
                    raise StateConflict("Final review dispatch changed its actual outgoing request/schema")
    selected = _task_inspection_dispatch.get()
    if selected is None:
        return
    engine, run, task, guard = selected
    guard()
    if rid is not None and rid != run:
        raise StateConflict("Task inspection dispatch belongs to another run")
    if stage == "review":
        from .candidate_workspace import WorkspaceAccess
        saved = engine.store.get(run, "develop/task/" + task.id)
        ref = CandidateRef.model_validate(saved["candidate"])
        expected = "develop/task/" + task.id + "/candidate-review/" + digest([
            ref.seal, saved.get("observation_id"), saved.get("recovery_permit")])
        if (str(work) != ref.source or operation != expected or saved.get("phase") != "tested"
                or access != WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)):
            raise StateConflict("Task inspection review lost its exact readonly operation/source/access")


def require_final_acceptance_owner(candidates, ref, *, publication, gate=None):
    """An immutable readonly final type cannot use an unowned gate/accept path."""
    baseline = candidates.artifacts.json(ref.baseline)
    key = baseline.get("contracts", {}).get("delivery_final_reentry")
    if not key:
        return
    selected = _final_acceptance.get()
    if selected is None or publication is None:
        raise StateConflict("Readonly final gates/acceptance require their original owner publication guard")
    service, rid, owner, pointer = selected
    if service.store.root != candidates.store.root or rid != ref.run or owner != key:
        raise StateConflict("Final gate/acceptance belongs to another owner/source")
    with authority_read_snapshot(candidates.store) as db:
        actual, _, _, completed = service.final_acceptance_state(db, rid, key, pointer)
        prefix = key + "/final-acceptance/gates/"
        if actual != ref or completed is not None:
            raise StateConflict("Completed final acceptance is consumed read-only, never repeated")
        if gate is not None:
            if (gate not in {"formal_checks", "final_review"}
                    or candidates.store.checkpoint_get_db(db, rid, prefix + gate) is not None
                    or gate == "final_review" and candidates.store.checkpoint_get_db(db, rid, prefix + "formal_checks") is None):
                raise StateConflict("Final gate cannot replace or skip its exact original predecessor")
        elif any(candidates.store.checkpoint_get_db(db, rid, prefix + name) is None
                 for name in ("formal_checks", "final_review")):
            raise StateConflict("Final acceptance requires both original gate producers")


def task_phase_record(engine, rid, task, saved, phase):
    if not saved.get("plan_recheck"):
        return None
    pending = current_published_plan_consumer(engine, rid)
    if pending is None:
        return None
    key = pending["delivery_design_reentry"]
    return engine.store.get(rid, key + "/task-phase/" + task.id + "/" + phase)


def task_checks_observation(engine, ref, binding, environment, commands, checks):
    from .candidate_workspace import execution_scope
    from .evidence import assess_observation
    from .replanning import check_criteria
    with execution_scope(binding, engine.authoring.candidates):
        source = tree_hash(Path(ref.source))
        assessments = [assess_observation(command, result, Path(ref.source), environment, engine.artifacts)
                       for command, result in zip(commands, checks, strict=True)]
        return {"criteria": check_criteria(commands, checks, source, environment.fingerprint),
            "progress_criteria": check_criteria(commands, checks, source, environment.fingerprint, process_exit=True),
            "source_hash": source, "environment_hash": environment.fingerprint,
            "comparable": all(row.valid for row in assessments)}


def publish_task_phase(engine, rid, task, saved, phase, environment, *, commands=None, binding=None, review_key=None, review_context=None, environment_receipt=None):
    """Persist ordinary consumer progress only with the actual completed producers."""
    if not saved.get("plan_recheck"):
        return False
    pending = current_published_plan_consumer(engine, rid)
    if pending is None:
        return False
    key = pending["delivery_design_reentry"]
    service = DeliveryDesignReentry(engine)
    ref = CandidateRef.model_validate(saved["candidate"])
    record = engine.store.get(rid, saved["plan_recheck"])
    if record.get("journal", {}).get("delivery_design_reentry") != key:
        raise StateConflict("Task progress cannot downgrade its immutable published design owner")
    data = engine.authoring.candidates.record(ref)
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    env_key = "candidate-environment/" + ref.id
    completion = engine.store.get(rid, env_key)
    expected_environment = {"version": 1, "status": "completed", "final_seal": ref.seal,
        "plan_hash": digest(record["plan"]), "environment": {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
            "resolution": environment.resolution, "candidate_source": environment.candidate_source},
        **({"inspection_owner": data["inspection_owner"]} if data.get("inspection_owner") else {})}
    if (completion != expected_environment or phase == "environment" and completion != environment_receipt
            or data.get("writer") or data["spec"]["purpose"] != "task_plan_recheck"):
        raise StateConflict("Task progress lacks its completed same-source readonly environment")
    rows, objects = {env_key: completion}, []
    if phase == "environment":
        if saved["phase"] != "execution_ready":
            raise StateConflict("Environment progress has an invalid consumer phase")
    elif phase == "checks":
        if saved["phase"] != "tested" or commands is None or binding is None:
            raise StateConflict("Task checks progress lacks its exact execution")
        operation = engine._verification_operation(rid, commands, Path(ref.source), environment, task)
        producer_key = "candidate-verification/" + digest([binding.model_dump(), operation])
        verified = engine.store.get(rid, producer_key)
        if verified != {"version": 1, "status": "completed", "binding": binding.model_dump(), "checks": saved["checks"]}:
            raise StateConflict("Task checks consumer differs from its exact independent verifier")
        rows[producer_key] = verified
    elif phase == "review":
        from .candidate_workspace import WorkspaceAccess, source_identity_scope
        from .providers import ProviderRouter
        invocation = engine.store.get(rid, "invocation/" + review_key) if review_key else None
        authority = engine.authority.receipt(rid, saved["review"])
        if (not invocation or invocation.get("result") != saved["review"]
                or authority.get("operation") != review_key
                or service.require_publication_artifact(invocation["artifact"]) != saved["review"]):
            raise StateConflict("Task review progress lost its actual independent invocation")
        access = WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            request, schema = engine._prepare_invocation_context("review", review_context, ReviewResult,
                Path(ref.source), rid, review_key, access)
            config = engine.config.load()
            execution = engine.agent.execution_identity("review") if isinstance(engine.agent, ProviderRouter) else None
            identities = engine.authority.invocation_identities("review", request, schema, Path(ref.source), config,
                tree_hash(Path(ref.source)), execution, invocation)
        if (invocation.get("identity") not in identities or invocation.get("workspace_access") != digest(access.model_dump())
                or invocation.get("candidate_seal") != ref.seal or authority.get("basis") != request["controller_review_basis"]
                or invocation.get("execution_provider", invocation.get("provider", config.active_provider)) != config.active_provider):
            raise StateConflict("Task review progress changed its exact normalized request/provider/source/access")
        rows.update({"invocation/" + review_key: invocation, "authority/reviews/" + digest(saved["review"]): authority})
        objects.append(invocation["artifact"])
    else:
        raise StateConflict("Unknown task progress phase")
    name = "develop/task/" + task.id
    previous = engine.store.get(rid, name)
    immutable = {key: value for key, value in previous.items() if key not in {"candidate", "source_hash", "phase", "checks", "review"}}
    if immutable != {key: value for key, value in saved.items() if key not in {"candidate", "source_hash", "phase", "checks", "review"}}:
        raise StateConflict("Task phase cannot modify its original contract/request/permission")
    proof = {"version": 1, "input": engine.store.get(rid, key + "/task-transition"), "episode": saved["plan_recheck"],
        "phase": phase, "before": previous, "consumer": saved, "rows": rows, "objects": objects}
    if phase == "checks":
        from .models import CheckResult
        proof["progress_observation"] = task_checks_observation(engine, ref, binding, environment, commands,
            [CheckResult.model_validate(row) for row in saved["checks"]])
    producer_key = key + "/task-phase/" + task.id + "/" + phase
    retained = engine.store.get(rid, producer_key)
    if retained is not None:
        if (retained["consumer"] != saved or retained["rows"] != rows or retained["objects"] != objects):
            raise StateConflict("Completed task phase cannot replace its original source/evidence envelope")
        return True
    def publish(db, updates):
        service.require_current_db(db, rid, key)
        from .models import parse_plan
        from .plan_task_recheck import require
        require(engine, rid, task, saved["base"], parse_plan(
            engine.store.checkpoint_get_db(db, rid, "plan")), saved, db=db)
        if (updates != {name: saved} or engine.store.checkpoint_get_db(db, rid, name) != previous
                or engine.store.checkpoint_get_db(db, rid, producer_key) is not None
                or any(engine.store.checkpoint_get_db(db, rid, source) != value for source, value in rows.items())):
            raise StateConflict("Task progress changed before controlled consumer publication")
        for obj in objects:
            service.require_publication_bytes(obj)
        return {producer_key: proof}
    engine.store.checkpoints(rid, {name: saved}, publication=publish)
    return True


def shared_task_outcomes(engine, rid, dispatched, permit_key, outcomes):
    """Rebuild shared controls once from dispatch and actual terminal outcomes."""
    permit = dispatched[permit_key]
    cycle_key = "recovery/cycles/" + permit["cycle_id"]
    cycle = dispatched[cycle_key]
    for task_id, outcome in sorted(outcomes.items()):
        updates = engine.recovery_policy.task_outcome_updates(rid, {"recovery_permit": permit_key}, task_id, outcome,
            permit_snapshot=(permit_key, permit), cycle_snapshot=(cycle_key, cycle))
        permit, cycle = updates[permit_key], updates[cycle_key]
    return {permit_key: permit, cycle_key: cycle}


def sibling_progress_origins(engine, rid, task, record, origins, *, db=None):
    """Only this published owner's verified sibling observations advance budgets."""
    with authority_read_snapshot(engine.store, db) as db:
        pending = current_published_plan_consumer(engine, rid, db=db)
        if pending is None:
            return origins
        key = pending["delivery_design_reentry"]
        if record.get("journal", {}).get("delivery_design_reentry") != key:
            raise StateConflict("Task inspection cannot borrow another design owner's progress")
        mapping = DeliveryDesignReentry(engine).require_publication_artifact(
            engine.store.checkpoint_get_db(db, rid, key + "/task-transition"))
        tasks = {row["id"]: row for row in record["plan"]["tasks"]}
        for sibling in mapping["controller_impact"]["affected"]:
            if sibling == task.id:
                continue
            proof = engine.store.checkpoint_get_db(db, rid, key + "/task-progress/" + sibling)
            if proof is None:
                continue
            # current_published_plan_consumer verified this complete producer,
            # its terminal, actual child evidence and observation in this snapshot.
            receipt = proof["receipt"]
            owner = tasks[sibling].get("origin_id") or sibling
            if origins["budgets"].get(owner) not in (receipt["budget_before"], receipt["budget_after"]):
                raise StateConflict("Sibling progress cannot replace an unrelated cumulative budget")
            origins["budgets"][owner] = receipt["budget_after"]
        return origins


def task_terminal_publication(engine, rid, task, saved):
    if not saved.get("plan_recheck"):
        return None
    pending = current_published_plan_consumer(engine, rid)
    if pending is None:
        return None
    key = pending["delivery_design_reentry"]
    service = DeliveryDesignReentry(engine)
    before = engine.store.get(rid, "develop/task/" + task.id)
    ref = CandidateRef.model_validate(saved["candidate"])
    def publish(db, updates):
        service.require_current_db(db, rid, key)
        from .models import parse_plan
        from .plan_task_recheck import require, require_completed
        plan = parse_plan(engine.store.checkpoint_get_db(db, rid, "plan"))
        record, permit = require(engine, rid, task, saved["base"], plan, before, db=db)
        data = engine.authoring.candidates.execution_state(ref)
        name = "develop/task/" + task.id
        state_key = "task_state/" + task.id
        cycle_key = "recovery/cycles/" + permit["cycle_id"]
        cycle = engine.store.checkpoint_get_db(db, rid, cycle_key)
        result = {"status": "verified", "commit": data["commit"], "source_hash": saved["source_hash"], "evidence": name}
        controls = engine.recovery_policy.task_outcome_updates(rid, saved, task.id, result, cycle_snapshot=(cycle_key, cycle))
        expected_consumer = {**before, "commit": data["commit"], "phase": "accepted", "candidate": ref.model_dump(), "workspace": ref.source}
        expected_state = {**record["task_state"], "implementation": "accepted", "evidence": "valid"}
        if (saved != expected_consumer or updates != {name: expected_consumer, state_key: expected_state, **controls}
                or engine.store.checkpoint_get_db(db, rid, name) != before
                or engine.store.checkpoint_get_db(db, rid, key + "/task-terminal/" + task.id) is not None):
            raise StateConflict("Task terminal cannot replace source, implementation, state or permit outcome")
        require_completed(engine, task, saved, ref, data, controls[saved["recovery_permit"]])
        return {key + "/task-terminal/" + task.id: {"version": 1,
            "input": engine.store.checkpoint_get_db(db, rid, key + "/task-transition"), "episode": saved["plan_recheck"],
            "before": before, "updates": updates, "candidate": data}}
    return publish


def task_progress_publication(engine, rid, task, consumer):
    if not consumer.get("plan_recheck"):
        return None
    pending = current_published_plan_consumer(engine, rid)
    if pending is None:
        return None
    key = pending["delivery_design_reentry"]
    service, store = DeliveryDesignReentry(engine), engine.store
    producer_key = key + "/task-progress/" + task.id
    evidence_key = "replanning/evidence/task/" + (task.origin_id or task.id)
    def inputs(db):
        from .candidate_workspace import ExecutionBinding
        from .environment import Environment
        from .models import CheckResult, Command
        checked = store.checkpoint_get_db(db, rid, key + "/task-phase/" + task.id + "/checks")
        environment = store.checkpoint_get_db(db, rid, key + "/task-phase/" + task.id + "/environment")
        if not checked or not environment:
            raise StateConflict("Task progress lost its original completed check/environment producers")
        verifier = [row for name, row in checked["rows"].items() if name.startswith("candidate-verification/")]
        if len(verifier) != 1:
            raise StateConflict("Task progress has no unique original verifier")
        binding = ExecutionBinding.model_validate(verifier[0]["binding"])
        raw = environment["rows"]["candidate-environment/" + binding.candidate.id]["environment"]
        actual = task_checks_observation(engine, binding.candidate, binding,
            Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"]),
            [Command.model_validate(row) for row in binding.commands],
            [CheckResult.model_validate(row) for row in verifier[0]["checks"]])
        if (checked.get("progress_observation") != actual
                or store.checkpoint_get_db(db, rid, evidence_key) != actual):
            raise StateConflict("Task progress observation differs from the sealed actual command/environment evidence")
        return actual
    with authority_read_snapshot(store) as db:
        observation = inputs(db)
    def validate(db, progress_receipt):
        service.require_current_db(db, rid, key)
        record = store.checkpoint_get_db(db, rid, consumer["plan_recheck"])
        terminal = store.checkpoint_get_db(db, rid, key + "/task-terminal/" + task.id)
        if (inputs(db) != observation or progress_receipt.get("observation") != observation
                or not terminal or terminal["updates"]["develop/task/" + task.id] != consumer
                or progress_receipt["token"] != record["observation_id"] or progress_receipt["approved"] is not True
                or progress_receipt["budget_before"] != record["origin_state"]["budgets"][task.origin_id or task.id]):
            raise StateConflict("Task progress cannot remeasure or refresh an unrelated inspection")
        return {"version": 1, "terminal": digest(terminal), "receipt": progress_receipt}
    def publish(db, progress_receipt):
        proof = validate(db, progress_receipt)
        if store.checkpoint_get_db(db, rid, producer_key) is not None:
            raise StateConflict("Task inspection progress already has its immutable producer")
        return {producer_key: proof}
    def replay(db, progress_receipt):
        if store.checkpoint_get_db(db, rid, producer_key) != validate(db, progress_receipt):
            raise StateConflict("Existing observation has no exact task-owned immutable progress producer")
    return publish, replay, observation


def current_published_plan_consumer(engine, rid, *, db=None):
    """Locate the owner from real document/seal/baseline, never mutable review shape."""
    from .candidate_workspace import AcceptanceReceipt, DocumentRef, SourceSeal
    service = DeliveryDesignReentry(engine)
    with authority_read_snapshot(engine.store, db) as db:
        plan = engine.store.checkpoint_get_db(db, rid, "plan")
        if plan is None:
            return None
        if not isinstance(plan, dict) or plan.get("output_protocol") not in (None, "workspace-files-v1"):
            raise StateConflict("Current plan has an unknown source protocol; no new author is authorized")
        if not plan.get("document_refs"):
            marker = engine.store.checkpoint_get_db(db, rid, "authority/accepted/plan") or {}
            if plan.get("output_protocol") or marker and marker.get("artifact_hash") != digest(plan):
                raise StateConflict("Current plan lost its original approved document sources")
            return None  # Genuine historical JSON has no native document references.
        owners = set()
        try:
            documents = [DocumentRef.model_validate(value) for value in plan["document_refs"]]
            if not documents:
                raise ValueError("Native current plan has no real document source")
            for document in documents:
                seal = SourceSeal.model_validate(service.require_publication_artifact(document.seal))
                data = engine.store.checkpoint_get_db(db, rid, "workspace-candidate/" + seal.candidate)
                ref = CandidateRef.model_validate(data["ref"])
                baseline = service.require_publication_artifact(ref.baseline)
                acceptance = AcceptanceReceipt.model_validate(service.require_publication_artifact(data["acceptance"]))
                entry = seal.entries.get(document.path, {})
                if (ref.run != rid or ref.id != seal.candidate or ref.source != seal.source
                        or ref.directory_identity != seal.directory_identity
                        or data["baseline"] != baseline or data["spec"]["contracts"] != baseline["contracts"]
                        or data["spec"]["stage"] != "plan" or acceptance.candidate != ref.id
                        or acceptance.seal != ref.seal or acceptance.spec_hash != digest(data["spec"])
                        or service.require_publication_artifact(acceptance.metadata) != plan
                        or entry.get("kind") != "file" or entry.get("object") != document.object):
                    raise ValueError("Current plan document belongs to another accepted source/baseline")
                body = service.require_publication_bytes(document.object)
                if len(body) != entry["size"] or digest(body) != entry["hash"]:
                    raise ValueError("Current plan document object changed")
                owners.add(baseline["contracts"].get("delivery_plan_reentry"))
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict("Current native plan lost its exact document/source/baseline association") from exc
        if len(owners) != 1:
            raise StateConflict("Current plan mixes different source owners")
        key = owners.pop()
        marker = engine.store.checkpoint_get_db(db, rid, "authority/accepted/plan") or {}
        receipt = engine.store.checkpoint_get_db(db, rid, marker.get("review_key", "")) or {}
        if (marker.get("artifact_hash") != digest(plan) or not receipt.get("review")
                or marker.get("review_hash") != receipt.get("review_hash")
                or marker["review_hash"] != digest(receipt["review"])
                or marker.get("review_key") != "authority/reviews/" + marker["review_hash"]):
            raise StateConflict("Current native plan lost its exact accepted authority")
        if key is None:
            return None
        if not key.startswith(PREFIX):
            raise StateConflict("Current plan has an unknown controller source owner")
        operation = receipt.get("operation", "")
        if not operation.startswith("recovery/patch-review/"):
            raise StateConflict("Published design-plan review lost its original operation association")
        identity = operation.removeprefix("recovery/patch-review/")
        materialization = engine.store.checkpoint_get_db(db, rid, "recovery/patch-materialization/" + identity) or {}
        transition = materialization.get("design_transition", {})
        if materialization.get("version") != 3 or transition.get("reentry") != key:
            raise StateConflict("Published design plan lost its exact materialization owner")
        activation = engine.store.checkpoint_get_db(db, rid, key + "/plan-activation") or {}
        publication = engine.store.checkpoint_get_db(db, rid, key + "/plan-publication") or {}
        pending = engine.store.checkpoint_get_db(db, rid, "candidate/plan")
        if (activation.get("journal", {}).get("plan") != plan
                or activation.get("journal_key") != "plan_revision/journal/" + identity
                or publication.get("activation") != digest(activation)
                or not pending or publication.get("updates", {}).get("candidate/plan") != pending):
            raise StateConflict("Published plan consumer is missing or replaced; no fallback writer is authorized")
        service.require_current_db(db, rid, key)
        return pending


def validate_plan_activation(store, db, rid, journal):
    """Only this verified owner may enter the ordinary activation transaction."""
    key = journal.get("delivery_design_reentry")
    if not key:
        return None
    scope = _plan_activation_dispatch.get()
    if scope is None or scope["run"] != rid or scope["key"] != key or scope["service"].store is not store:
        raise StateConflict("Design-plan activation requires its exact retained controller owner")
    service, value = scope["service"], scope["value"]
    if journal["phase"] == "activated":
        service.require_current_db(db, rid, key)
        service.require_plan_activation_result(db, rid, key, store.checkpoint_get_db(db, rid, key + "/plan-activation"))
        return value["controller_impact"]
    if journal != value["journal"]:
        raise StateConflict("Design-plan activation journal changed before the normal CAS")
    ref, data, record = service.require_plan_activation_input(db, rid, key, scope["input"], value)
    cursor = service.require_current_db(db, rid, key)
    publication = service.require_publication_artifact(cursor["publication"])
    _, extra = service.published_expected(db, rid, key, cursor, publication)
    from .check_production import activation_updates
    extra = [*extra, *activation_updates(journal["evidence_admission"])]
    pending = store.checkpoint_get_db(db, rid, journal["candidate_reservation"])
    operation = pending["spec"]["operation"]
    extra = sorted(set(extra) | {journal["candidate_reservation"], "workspace-candidate/" + ref.id,
        "plan_revision/journal/" + value["journal_id"], "plan_revision/pending-handoff",
        "plan_revision/history/" + str(journal["base_revision"]),
        "authoring/" + digest([operation, pending["spec"]["generation"]]),
        "invocation/" + operation + "/workspace/" + str(pending["spec"]["generation"]),
        "invocation/" + record["authority"]["operation"], "authority/reviews/" + digest(record["review"]),
        "recovery/patch-materialization/" + value["journal_id"],
        "recovery/patch-context/" + value["journal_id"],
        "candidate-cleanup/" + data["writer"]["attempt"],
        *(key + suffix for suffix in ("/plan-input", "/plan-permission", "/plan-start", "/plan-writer-input",
            "/plan-author-result", "/plan-precheck-input", "/plan-protection-input", "/plan-review",
            "/plan-git", "/plan-git-input", "/plan-git-intent", "/plan-activation-input")),
        *(prefix + task["id"] for task in journal["plan"]["tasks"] for prefix in ("develop/task/", "task_state/"))})
    protected = store.checkpoint_get_db(db, rid, key + "/plan-protection-input")
    if protected:
        chain = service.require_publication_artifact(protected)
        extra.extend(("invocation/" + chain["proof"]["operation"], "authority/reviews/" + digest(chain["invocation"]["result"])))
    before = service._guards(db, rid, extra)
    objects = {}
    def references(item):
        if isinstance(item, dict):
            if {"hash", "kind", "bytes"} <= item.keys():
                service.require_publication_bytes(item)
                objects[digest(item)] = item
            else:
                for child in item.values():
                    references(child)
        elif isinstance(item, list):
            for child in item:
                references(child)
    references([value, record, data, before])
    receipt = service.artifacts.json(data["acceptance"])
    references(receipt)
    scope["prepared"] = {"before": before, "extra": sorted(set(extra)), "objects": list(objects.values()),
                         "candidate": ref.model_dump(), "data": data}
    return value["controller_impact"]


def record_plan_activation(store, db, rid, journal, journal_key):
    if not journal.get("delivery_design_reentry"):
        return
    scope = _plan_activation_dispatch.get()
    if scope is None or scope["run"] != rid or scope["key"] != journal["delivery_design_reentry"] or "prepared" not in scope:
        raise StateConflict("Plan activation lost its validated transaction owner")
    service, value, prepared = scope["service"], scope["value"], scope["prepared"]
    before = prepared["before"]
    after = service._guards(db, rid, prepared["extra"])
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    from .check_production import activation_updates
    allowed = {"plan", "task_origins", "develop/done", "plan_revision/current", "authority/accepted/plan",
        "readme", "candidate/readme", "verify/candidate", "plan_revision/pending-handoff", journal_key,
        "plan_revision/history/" + str(journal["base_revision"]),
        *activation_updates(journal["evidence_admission"]),
        *(prefix + task for task in journal["affected"] for prefix in ("develop/task/", "task_state/"))}
    allowed |= {name for name in changed if name.startswith("verify/") and after.get(name) is None}
    origins = {**before.get("task_origins", {}), **{task["id"]: task["origin_id"] for task in journal["plan"]["tasks"]}}
    done = sorted((set(before.get("develop/done") or []) - set(journal["affected"])) & {task["id"] for task in journal["plan"]["tasks"]})
    if (not changed <= allowed or after["task_origins"] != origins or after["develop/done"] != done
            or after["plan"] != journal["plan"] or after["plan_revision/current"] != {"version": 1, "revision": journal["base_revision"] + 1}
            or after["authority/accepted/plan"] != {"version": 1, "artifact_hash": digest(journal["plan"]),
                "review_hash": digest(journal["review"]), "review_key": "authority/reviews/" + digest(journal["review"]) }
            or after[journal_key] != {**journal, "phase": "activated"}):
        raise StateConflict("Normal plan activation produced an unrelated authority/budget/source afterimage")
    for pointer in prepared["objects"]:
        service.require_publication_bytes(pointer)
    ref = CandidateRef.model_validate(prepared["candidate"])
    if store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != prepared["data"]:
        raise StateConflict("Plan source changed during activation")
    service.require_plan_activation_git(rid, ref, prepared["data"], value["git"])
    cursor = store.checkpoint_get_db(db, rid, scope["key"])
    original = service.artifacts.json(cursor["input"])
    service.require_handoff_scene(rid, original, Path(journal["integration"]))
    result = {"version": 1, "input": scope["input"], "journal_key": journal_key,
              "journal": {**journal, "phase": "activated"}, "before": before, "after": after,
              "extra": prepared["extra"], "changed": sorted(changed), "objects": prepared["objects"]}
    store._put(db, rid, scope["key"] + "/plan-activation", result)


def require_design_source(candidates, ref, data, *, owner=None):
    """Only the frozen merge inheritance is exempted; no author writes exist."""
    from .candidate_workspace import _shape
    spec = data["spec"]
    key = spec.get("contracts", {}).get("delivery_design_reentry", "")
    cursor = candidates.store.get(ref.run, key, {})
    producer = candidates.store.get(ref.run, key + "/input", {})
    owner = owner if owner is not None else candidates.store.get(ref.run, key + "/design-source", {})
    if (cursor.get("version") != 1 or cursor.get("phase") not in {"frozen", "design_permission_reserved", "design_pending", "design_accepted"}
            or producer.get("input") != cursor.get("input")
            or owner.get("input") != cursor.get("input") or owner.get("spec") != spec
            or owner.get("phase") != "initialized" or owner.get("candidate") != ref.model_dump()
            or spec["stage"] != "design" or spec["purpose"] != "architecture_reassessment"
            or spec["contracts"].get("delivery_design_input") != cursor["input"]["hash"]
            or data.get("writer") or data.get("parent") != owner["parent"]
            or data.get("initialization") != owner["merge"]["receipt"]):
        raise StateConflict("Read-only design source lost its exact frozen initialization owner")
    candidates.require_initialization_observation(ref, data)
    frozen = candidates.artifacts.json(cursor["input"])
    expected = candidates.artifacts.json(frozen["pending"]["candidate"]["seal"])
    seal = candidates.verify_seal(ref, ref.seal)
    if seal.author_delta or _shape(seal.entries) != _shape(expected["entries"]):
        raise StateConflict("Read-only design source differs from the frozen merged files")
    return {row["path"] for row in seal.delta}


def require_dispatch(stage, work, rid, operation, access):
    selected = _design_dispatch.get()
    if selected is None:
        return
    service, run, key, ref, expected, op = selected
    expected_stage = "design" if expected.purpose == "architecture_reassessment" else "review"
    if rid != run or stage != "material_probe" and (stage != expected_stage or operation != op or str(work) != ref.source or access != expected):
        raise StateConflict("Readonly design dispatch lost its exact operation/source/access")
    cursor = service.require_current(rid, key)
    permit = service.engine.recovery_policy.validate_consumption(rid, cursor["design_permission"], expected={"design"})
    if cursor["phase"] != "design_pending" or permit.get("phase") != "started":
        raise StateConflict("Readonly design dispatch has no exact started owner permission")
    require_design_source(service.candidates, ref, service.candidates.record(ref))


def _require_plan_pending(db, engine, rid, pending):
    transition = pending["context"]["delivery_design_transition"]
    key = transition["reentry"]
    service = DeliveryDesignReentry(engine)
    service.require_current_db(db, rid, key)
    pointer = engine.store.checkpoint_get_db(db, rid, key + "/plan-input")
    spec = pending["spec"]
    operation = spec["operation"]
    reservation = "candidate/plan-amendment/" + operation.removeprefix("recovery/patch/")
    if (engine.artifacts.json(pointer) != transition
            or engine.store.checkpoint_get_db(db, rid, reservation) != pending
            or spec["stage"] != "plan" or spec["purpose"] != "plan_amendment"
            or spec["contracts"].get("delivery_plan_reentry") != key
            or spec["contracts"].get("delivery_plan_input") != transition["binding"]
            or spec["permits"] != [transition["permit"]] or spec["allowed_paths"] != ["docs/aa2/plan.md"]
            or pending["base_commit"] != transition["commit"] or pending["integration"] != transition["integration"]
            or pending["source_hash"] != transition["source_hash"]):
        raise StateConflict("Plan writer lost its exact publication, permission, reservation or source")
    return key, pointer


@contextmanager
def plan_author_scope(engine, rid, pending):
    if (not pending["spec"]["contracts"].get("delivery_plan_reentry")
            and pending["context"].get("controller_plan_proposal", {}).get("version") != 3):
        yield
        return
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _require_plan_pending(db, engine, rid, pending)
    token = _plan_dispatch.set((engine, rid, deepcopy(pending)))
    try:
        yield
    finally:
        _plan_dispatch.reset(token)


def begin_plan_writer(candidates, ref, attempt):
    from .candidate_workspace import WorkspaceAccess
    from .util import identifier
    selected = _plan_dispatch.get()
    if selected is None or selected[1] != ref.run:
        raise StateConflict("Design plan writer requires its exact normal source scope")
    engine, rid, pending = selected
    before = candidates.record(ref)
    if (before["status"] != "PREPARED" or before.get("writer") or before["spec"] != pending["spec"]
            or before.get("input_seal") != ref.seal or before["baseline"]["commit"] != pending["base_commit"]):
        raise StateConflict("Design plan cannot reserve another or changed writer")
    candidates.verify_seal(ref, ref.seal)
    lease = identifier("lease")
    after = {**before, "status": "WRITING", "writer": {"lease": lease, "attempt": attempt, "status": "reserved"}}
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        key, pointer = _require_plan_pending(db, engine, rid, pending)
        journal = candidates.store.checkpoint_get_db(db, rid,
            "authoring/" + digest([pending["spec"]["operation"], pending["spec"]["generation"]]))
        if (candidates.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != before
                or not journal or journal.get("status") != "prepared" or journal.get("attempt") != attempt
                or journal.get("candidate") != ref.model_dump() or candidates.store.checkpoint_get_db(db, rid, key + "/plan-writer-input") is not None):
            raise StateConflict("Design plan already has another candidate/attempt/lease or producer")
        candidates.verify_seal(ref, ref.seal)
        candidates.store._put(db, rid, key + "/plan-writer-input", {"version": 1, "input": pointer,
            "candidate": ref.model_dump(), "spec": before["spec"], "attempt": attempt, "lease": lease, "producer": journal})
        candidates.store._put(db, rid, "workspace-candidate/" + ref.id, after)
    return WorkspaceAccess(mode="candidate_write", purpose="plan_amendment", candidate=ref, lease=lease, input_seal=ref.seal)


def require_plan_dispatch(stage, work, rid, operation, access, *, context=None, schema=None):
    review = _plan_review_dispatch.get()
    if review is not None:
        _require_plan_review_dispatch(review, stage, work, rid, operation, access, context, schema)
        return
    selected = _plan_dispatch.get()
    if selected is None:
        if access and access.candidate and (stage == "plan" or stage == "review" and access.purpose == "protection_review"):
            # An immutable typed candidate cannot silently become ordinary plan
            # authoring by losing a mutable marker or the orchestration scope.
            from .candidate_workspace import CandidateWorkspace
            from .store import Store
            reader = CandidateWorkspace(Store(Path(access.candidate.source).parents[4], readonly=True), None)
            if reader.artifacts.json(access.candidate.baseline).get("contracts", {}).get("delivery_plan_reentry"):
                raise StateConflict("Design plan dispatch lost its controller scope")
        return
    engine, run, pending = selected
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        key, pointer = _require_plan_pending(db, engine, run, pending)
        if rid != run:
            raise StateConflict("Design plan material/author dispatch belongs to another run")
        if stage == "material_probe":
            return
        if stage == "review" and access and access.purpose == "protection_review":
            from .authoring import protection_context
            from .candidate_workspace import WorkspaceAccess, source_identity_scope
            ref = CandidateRef.model_validate(pending["candidate"])
            data = engine.authoring.candidates.record(ref)
            service = DeliveryDesignReentry(engine)
            require_plan_author_receipts(db, engine, run, pending, proposal=pending["proposal"])
            service.require_plan_precheck(db, run, key, ref, data, pending)
            if engine.store.checkpoint_get_db(db, run, key + "/plan-protection-input") is not None:
                service.require_plan_protection(db, run, key, ref, data, pending)
            op = "candidate-protection/" + ref.id + "/" + ref.seal["hash"]
            expected_access = WorkspaceAccess(mode="read_only", purpose="protection_review", candidate=ref, input_seal=ref.seal)
            request = protection_context(ref, pending["context"], engine.authoring.candidates.verify_seal(ref, ref.seal), data["precheck"])
            if (str(work) != ref.source or operation != op or access != expected_access
                    or data["status"] != "PRECHECKED" or data.get("protection_request") != digest(request)):
                raise StateConflict("Plan protection dispatch lost its exact readonly operation/precheck/source")
            with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                prepared, expected_schema = engine._prepare_invocation_context(
                    "review", request, ReviewResult, Path(ref.source), run, op, expected_access)
            if context != prepared or schema is None or schema.model_json_schema() != expected_schema.model_json_schema():
                raise StateConflict("Plan protection dispatch changed its exact normalized request/schema")
            return
        if (rid != run or stage != "plan" or not access or access.mode != "candidate_write"
                or operation != pending["spec"]["operation"] + "/workspace/" + str(pending["spec"]["generation"])):
            raise StateConflict("Design plan dispatch lost its exact role/operation/write access")
        ref = access.candidate
        data = engine.authoring.candidates.record(ref)
        owner = engine.store.checkpoint_get_db(db, run, key + "/plan-writer-input") or {}
        journal = engine.store.checkpoint_get_db(db, run,
            "authoring/" + digest([pending["spec"]["operation"], pending["spec"]["generation"]])) or {}
        if (str(work) != ref.source or ref.run != run or owner.get("input") != pointer
                or owner.get("candidate") != ref.model_dump() or owner.get("lease") != access.lease
                or data.get("status") != "WRITING" or data.get("spec") != pending["spec"]
                or data.get("input_seal") != access.input_seal or access.input_seal != ref.seal
                or data.get("writer") != {"lease": access.lease, "attempt": owner.get("attempt"), "status": "reserved"}
                or journal != {**owner.get("producer", {}), "status": "dispatched", "access": access.model_dump()}
                or owner["producer"].get("request") != digest([data["spec"], data["baseline"]["commit"],
                    owner["producer"]["context"], data.get("parent")])):
            raise StateConflict("Design plan writer/producer/lease changed before native dispatch")
        engine.authoring.candidates.verify_seal(ref, access.input_seal)
        if context is not None or schema is not None:
            from .candidate_workspace import source_identity_scope
            from .plan_proposals import metadata_schema
            with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                request, expected_schema = engine._prepare_invocation_context("plan", owner["producer"]["context"],
                    metadata_schema(data["spec"]), Path(ref.source), run, operation, access)
            if context != request or schema is None or schema.model_json_schema() != expected_schema.model_json_schema():
                raise StateConflict("Design plan dispatch request/schema differs from its original prepared producer")


def require_plan_author_receipts(db, engine, rid, pending, *, proposal=None):
    """Exact typed native receipt, including cached author consumption."""
    from .candidate_workspace import WorkspaceAccess, source_identity_scope
    from .plan_proposals import metadata_schema
    from .providers import ProviderRouter
    key, pointer = _require_plan_pending(db, engine, rid, pending)
    owner = engine.store.checkpoint_get_db(db, rid, key + "/plan-writer-input") or {}
    spec = pending["spec"]
    operation = spec["operation"] + "/workspace/" + str(spec["generation"])
    original = CandidateRef.model_validate(owner.get("candidate", {}))
    access = WorkspaceAccess(mode="candidate_write", purpose="plan_amendment", candidate=original,
                             input_seal=original.seal, lease=owner.get("lease"))
    author = engine.store.checkpoint_get_db(db, rid, "authoring/" + digest([spec["operation"], spec["generation"]]))
    invocation = engine.store.checkpoint_get_db(db, rid, "invocation/" + operation)
    if not author or not invocation or not invocation.get("result"):
        raise StateConflict("Design plan has no exact completed author/invocation evidence")
    authored = CandidateRef.model_validate(author.get("candidate", {}))
    current = engine.authoring.candidates.derived_ref(authored)
    data = engine.authoring.candidates.record(current)
    if pending.get("candidate") is not None and (
            pending.get("phase") != "sealed" or pending["candidate"] != current.model_dump()):
        raise StateConflict("Cached design plan candidate is not the exact sealed author-derived source")
    if (owner.get("input") != pointer or owner.get("spec") != spec
            or authored.model_copy(update={"seal": original.seal}) != original
            or data.get("spec") != spec or data.get("author_seal") != authored.seal
            or data.get("writer") != {"lease": owner["lease"], "attempt": owner["attempt"], "status": "cleaned"}
            or author != {**owner["producer"], "access": access.model_dump(), "status": "sealed",
                          "metadata": invocation["result"], "candidate": authored.model_dump()}
            or invocation.get("workspace_access") != digest(access.model_dump())
            or engine.artifacts.json(invocation.get("artifact", {})) != invocation["result"]):
        raise StateConflict("Design plan author producer, cleanup, request or artifact changed")
    schema = metadata_schema(spec)
    with source_identity_scope(original, spec["sensitive_paths"], data["placeholders"]):
        request, prepared_schema = engine._prepare_invocation_context("plan", owner["producer"]["context"], schema,
            Path(original.source), rid, operation, access)
        config = engine.config.load()
        execution = engine.agent.execution_identity("plan") if isinstance(engine.agent, ProviderRouter) else None
        identities = engine.authority.invocation_identities("plan", request, prepared_schema, Path(original.source),
            config, digest(access.input_seal), execution, invocation)
        if (invocation.get("identity") not in identities
                or invocation.get("execution_provider", invocation.get("provider", config.active_provider)) != config.active_provider
                or owner["producer"].get("request") != digest([spec, data["baseline"]["commit"],
                    owner["producer"]["context"], data.get("parent")])):
            raise StateConflict("Design plan invocation differs from the exact normalized request/schema/provider")
    metadata = schema.model_validate(invocation["result"]).model_copy(update={"output_protocol": "workspace-files-v1",
        "document_refs": [engine.authoring.candidates.document(current, "docs/aa2/plan.md").model_dump()]})
    if proposal is not None and proposal != metadata.model_dump():
        raise StateConflict("Design plan proposal differs from its complete native author metadata")
    snapshot = {"version": 1, "input": pointer, "owner": owner, "author": author, "invocation": invocation}
    retained = engine.store.checkpoint_get_db(db, rid, key + "/plan-author-result")
    if retained is not None and engine.artifacts.json(retained) != snapshot:
        raise StateConflict("Design plan author differs from its original immutable result")
    return snapshot


def publish_plan_proposal(engine, rid, previous, updated):
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        snapshot = require_plan_author_receipts(db, engine, rid, previous, proposal=updated["proposal"])
    pointer = engine.artifacts.put(snapshot, "delivery_design_plan_author_result")
    key = previous["spec"]["contracts"]["delivery_plan_reentry"]
    reservation = "candidate/plan-amendment/" + previous["spec"]["operation"].removeprefix("recovery/patch/")
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (require_plan_author_receipts(db, engine, rid, previous, proposal=updated["proposal"]) != snapshot
                or engine.artifacts.json(pointer) != snapshot
                or updated != {**previous, "candidate": snapshot["author"]["candidate"],
                               "proposal": updated["proposal"], "phase": "sealed"}):
            raise StateConflict("Design plan evidence changed before typed proposal publication")
        existing = engine.store.checkpoint_get_db(db, rid, key + "/plan-author-result")
        if existing not in (None, pointer):
            raise StateConflict("Design plan already has another native result producer")
        engine.store._put(db, rid, key + "/plan-author-result", pointer)
        engine.store._put(db, rid, reservation, updated)


def plan_materialization_publication(engine, rid, pending, proposal, key, previous):
    """Guard normal materializer output with this exact author's frozen result."""
    def publish(db, updates):
        snapshot = require_plan_author_receipts(db, engine, rid, pending, proposal=proposal.model_dump())
        owner_key = pending["spec"]["contracts"]["delivery_plan_reentry"]
        pointer = engine.store.checkpoint_get_db(db, rid, owner_key + "/plan-author-result")
        if (not pointer or engine.artifacts.json(pointer) != snapshot
                or engine.store.checkpoint_get_db(db, rid, key) != previous):
            raise StateConflict("Design plan materialization lost its exact source/author/previous receipt")
        return {}
    return publish


@contextmanager
def plan_protection_scope(authoring, ref):
    baseline = authoring.candidates.artifacts.json(ref.baseline)
    if not baseline.get("contracts", {}).get("delivery_plan_reentry"):
        yield
        return
    engine = authoring.agent.engine
    operation = authoring.candidates.record(ref)["spec"]["operation"]
    pending = engine.store.get(ref.run, "candidate/plan-amendment/" + operation.removeprefix("recovery/patch/"))
    with plan_author_scope(engine, ref.run, pending):
        yield


def plan_execution_publication(authoring, ref):
    """Check before branch selection and again in the execution authorization CAS."""
    baseline = authoring.candidates.artifacts.json(ref.baseline)
    if baseline.get("contracts", {}).get("delivery_final_reentry"):
        return final_protection_preparer(authoring, ref).execution_publication(authoring, ref)
    key = baseline.get("contracts", {}).get("delivery_plan_reentry")
    if not key:
        return None
    engine = authoring.agent.engine
    service = DeliveryDesignReentry(engine)
    def current(db):
        data = engine.store.checkpoint_get_db(db, ref.run, "workspace-candidate/" + ref.id)
        operation = data["spec"]["operation"]
        pending = engine.store.checkpoint_get_db(db, ref.run,
            "candidate/plan-amendment/" + operation.removeprefix("recovery/patch/"))
        actual, _ = _require_plan_pending(db, engine, ref.run, pending)
        if actual != key:
            raise StateConflict("Plan protection changed its immutable source owner")
        require_plan_author_receipts(db, engine, ref.run, pending, proposal=pending["proposal"])
        service.require_plan_precheck(db, ref.run, key, ref, data, pending)
        if engine.store.checkpoint_get_db(db, ref.run, key + "/plan-protection-input") is not None:
            service.require_plan_protection(db, ref.run, key, ref, data, pending)
        return data, pending
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        before, _ = current(db)
    def publish(actual, after, receipt):
        with engine.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous, pending = current(db)
            service.require_plan_protection(db, ref.run, key, ref, previous, pending)
            protected = service.artifacts.json(previous["precheck"])["protected_paths"]
            if (actual != ref or previous != before
                    or after != {**before, "status": "EXECUTION_AUTHORIZED", "execution_gate": receipt}
                    or protected and receipt != before["gates"]["protection"]
                    or not protected and service.require_publication_artifact(receipt) != {
                        "version": 1, "candidate": ref.id, "seal": ref.seal,
                        "kind": "no_protected_delta", "precheck": before["precheck"]}):
                raise StateConflict("Plan execution authorization changed its exact protected preimage")
            engine.store._put(db, ref.run, "workspace-candidate/" + ref.id, after)
    return publish


def plan_precheck_publication(engine, rid, pending, before):
    """Freeze the controller's original protection classification atomically."""
    def publish(ref, after, receipt):
        service = DeliveryDesignReentry(engine)
        result = service.require_publication_artifact(receipt)
        record = {"version": 1, "candidate": ref.model_dump(),
                  "input": pending["context"]["delivery_design_transition"]["binding"],
                  "precheck": receipt, "result": result}
        pointer = engine.artifacts.put(record, "delivery_design_plan_precheck")
        with engine.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            key, _ = _require_plan_pending(db, engine, rid, pending)
            require_plan_author_receipts(db, engine, rid, pending, proposal=pending["proposal"])
            if (engine.store.checkpoint_get_db(db, rid, "workspace-candidate/" + ref.id) != before
                    or after != {**before, "status": "PRECHECKED", "precheck": receipt}
                    or result.get("candidate") != ref.id or result.get("seal") != ref.seal
                    or result.get("spec") != digest(before["spec"])
                    or service.require_publication_artifact(pointer) != record
                    or service.require_publication_artifact(receipt) != result
                    or engine.store.checkpoint_get_db(db, rid, key + "/plan-precheck-input") is not None):
                raise StateConflict("Plan precheck changed before its original producer publication")
            engine.store._put(db, rid, key + "/plan-precheck-input", pointer)
            engine.store._put(db, rid, "workspace-candidate/" + ref.id, after)
    return publish


def publish_plan_protection(authoring, ref, previous, updated, request):
    """Archive the actual protection producer in the transaction publishing its gate."""
    if authoring.candidates.artifacts.json(ref.baseline).get("contracts", {}).get("delivery_final_reentry"):
        return final_protection_preparer(authoring, ref).publish_protection(authoring, ref, previous, updated, request)
    engine = authoring.agent.engine
    service = DeliveryDesignReentry(engine)
    key = previous["spec"]["contracts"]["delivery_plan_reentry"]
    operation = previous["spec"]["operation"]
    reservation = "candidate/plan-amendment/" + operation.removeprefix("recovery/patch/")
    proof = service.require_publication_artifact(updated["protection_observation"])
    saved = engine.store.get(ref.run, "invocation/" + proof["operation"])
    authority = authoring.agent.require_protection_invocation(ref, request, ReviewResult, saved)
    snapshot = {"version": 1, "candidate": ref.model_dump(), "precheck": previous["precheck"],
                "request": request, "proof": proof, "invocation": saved, "authority": authority}
    pointer = engine.artifacts.put(snapshot, "delivery_design_plan_protection")
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        pending = engine.store.checkpoint_get_db(db, ref.run, reservation)
        require_plan_author_receipts(db, engine, ref.run, pending, proposal=pending["proposal"])
        if (engine.store.checkpoint_get_db(db, ref.run, "workspace-candidate/" + ref.id) != previous
                or engine.store.checkpoint_get_db(db, ref.run, "invocation/" + proof["operation"]) != saved
                or engine.store.checkpoint_get_db(db, ref.run, "authority/reviews/" + digest(saved["result"])) != authority
                or proof["invocation"] != saved or proof["request"] != digest(request)
                or service.require_publication_artifact(saved["artifact"]) != saved["result"]
                or service.require_publication_artifact(pointer) != snapshot):
            raise StateConflict("Plan protection producer changed before gate publication")
        existing = engine.store.checkpoint_get_db(db, ref.run, key + "/plan-protection-input")
        if existing not in (None, pointer):
            raise StateConflict("Plan protection cannot replace its original producer")
        engine.store._put(db, ref.run, key + "/plan-protection-input", pointer)
        engine.store._put(db, ref.run, "workspace-candidate/" + ref.id, updated)


def publish_plan_review_binding(engine, rid, previous, updated, context):
    key = "candidate/plan-amendment/" + previous["spec"]["operation"].removeprefix("recovery/patch/")
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        require_plan_review_materials(db, engine, rid, previous, context)
        if updated != {**previous, "review_binding": updated["review_binding"]}:
            raise StateConflict("Design plan review binding attempted an unrelated source update")
        engine.store._put(db, rid, key, updated)


def _plan_review_receipt(engine, rid, pending, request, schema, operation, access):
    from .providers import ProviderRouter
    ref = access.candidate
    saved = engine.store.get(rid, "invocation/" + operation)
    completed = engine.store.get(rid, pending["spec"]["contracts"]["delivery_plan_reentry"] + "/plan-review")
    if saved is None:
        if completed is not None:
            raise StateConflict("Completed plan review lost its exact invocation; no redispatch is authorized")
        return None
    config = engine.config.load()
    execution = engine.agent.execution_identity("review") if isinstance(engine.agent, ProviderRouter) else None
    identities = engine.authority.invocation_identities("review", request, schema, Path(ref.source), config,
                                                       tree_hash(Path(ref.source)), execution, saved)
    try:
        result = engine.artifacts.json(saved["artifact"])
        schema.model_validate(result)
        authority = engine.authority.receipt(rid, result)
        valid = (saved.get("result") == result and saved.get("identity") in identities
            and saved.get("workspace_access") == digest(access.model_dump()) and saved.get("candidate_seal") == ref.seal
            and saved.get("execution_provider", saved.get("provider", config.active_provider)) == config.active_provider
            and authority["operation"] == operation and authority["basis"] == request["controller_review_basis"])
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict("Design plan independent review evidence is missing or corrupt") from exc
    if not valid:
        raise StateConflict("Design plan independent review changed its exact prepared request/provider/source")
    if completed is not None:
        try:
            original = engine.artifacts.json(completed)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict("Completed plan review result is missing or corrupt") from exc
        if (original.get("invocation") != saved or original.get("authority") != authority
                or original.get("candidate") != ref.model_dump()
                or original.get("materialization") != request["plan_patch_materialization"]):
            raise StateConflict("Completed plan review cannot acquire another invocation or materialization")
    if saved.get("cleanup_record"):
        engine.sandbox.confirm_record(saved["cleanup_record"])
    return saved, authority


def _require_plan_review_dispatch(selected, stage, work, rid, operation, access, context, schema):
    engine, run, pending, request, expected_schema, op, expected_access = selected
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        require_plan_review_materials(db, engine, run, pending, request)
        if rid != run:
            raise StateConflict("Design plan review/probe belongs to another run")
        if stage == "material_probe":
            return
        ref = expected_access.candidate
        if (stage != "review" or str(work) != ref.source or operation != op or access != expected_access
                or context != request or schema is None or schema.model_json_schema() != expected_schema.model_json_schema()):
            raise StateConflict("Design plan review lost its exact readonly candidate/request/schema")
        engine.authoring.candidates.execution_state(ref)
        engine.authoring.candidates.verify_seal(ref, ref.seal)


async def call_design_plan_review(engine, rid, pending, context, schema, operation):
    from .candidate_workspace import WorkspaceAccess, source_identity_scope
    ref = CandidateRef.model_validate(pending["candidate"])
    data = engine.authoring.candidates.record(ref)
    access = WorkspaceAccess(mode="read_only", purpose="plan_review", candidate=ref, input_seal=ref.seal)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        request, prepared_schema = engine._prepare_invocation_context("review", context, schema, Path(ref.source), rid, operation, access)
        with engine.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            require_plan_review_materials(db, engine, rid, pending, request)
        cached = _plan_review_receipt(engine, rid, pending, request, prepared_schema, operation, access)
        token = _plan_review_dispatch.set((engine, rid, deepcopy(pending), request, prepared_schema, operation, access))
        try:
            result = (prepared_schema.model_validate(cached[0]["result"]) if cached is not None else
                      await engine._invoke("review", context, schema, Path(ref.source), rid, operation, fresh=True,
                                           interactive_retry=False, workspace_access=access))
        finally:
            _plan_review_dispatch.reset(token)
        receipt = _plan_review_receipt(engine, rid, pending, request, prepared_schema, operation, access)
        if not receipt or receipt[0]["result"] != result.model_dump() or cached is not None and receipt != cached:
            raise StateConflict("Design plan review result changed from its exact invocation")
        saved, authority = receipt
        with engine.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            require_plan_review_materials(db, engine, rid, pending, request)
            if (engine.store.checkpoint_get_db(db, rid, "invocation/" + operation) != saved
                    or engine.store.checkpoint_get_db(db, rid, "authority/reviews/" + digest(result.model_dump())) != authority):
                raise StateConflict("Design plan review changed before readonly consumption")
        return result, saved, authority


def require_plan_review_materials(db, engine, rid, pending, context):
    """Recompute the actual unaccepted materialization, never run a command."""
    from .errors import AA2Error
    from .plan_proposals import validate_materialization
    require_plan_author_receipts(db, engine, rid, pending, proposal=pending["proposal"])
    identity = pending["spec"]["operation"].removeprefix("recovery/patch/")
    record = context.get("plan_patch_materialization")
    if (engine.store.checkpoint_get_db(db, rid, "recovery/patch-materialization/" + identity) != record
            or context.get("plan_patch_proposal") != pending["proposal"]):
        raise StateConflict("Plan independent review lost its actual author/materialization consumer")
    journal = {"proposal_materialization": record, "source_hash": pending["source_hash"],
        "base_revision": context["base_revision"], "previous_plan": context["previous_plan"],
        "patch": context["patch"], "plan": context["plan"], "materialized_candidate": context["plan_materialized_candidate"],
        "output_protocol": "workspace-files-v1", "candidate": pending["candidate"]}
    try:
        validate_materialization(journal, lambda name: engine.store.checkpoint_get_db(db, rid, name),
                                 engine.store.root, identity)
    except (AA2Error, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict("Plan review materialization or candidate artifact is unavailable or changed") from exc
