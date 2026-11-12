"""Owned source reservations for plan amendments; activation remains a separate gate."""
from pathlib import Path

from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
from .faults import StateConflict
from .plan_proposals import EvidencePlanMetadata
from .util import digest
from .workspace import git, tree_hash

UPSTREAM = ("provider_research", "authority/accepted/clarify", "authority/accepted/provider_research",
            "authority/accepted/design", "authority/accepted/plan")


class PlanCandidates:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.candidates = engine.authoring.candidates

    @staticmethod
    def key(identity):
        return "candidate/plan-amendment/" + identity

    def require_inputs(self, rid, integration, pending):
        if (str(integration) != pending["integration"]
                or git(integration, "rev-parse", "HEAD") != pending["base_commit"]
                or tree_hash(integration) != pending["source_hash"]
                or self.engine.authority.identity(rid) != pending["authority_sources"]
                or {key: digest(self.store.get(rid, key)) for key in UPSTREAM} != pending["upstream_receipts"]
                or self.store.task_origin_state(rid) != pending["origin_state"]):
            raise StateConflict("Plan author baseline, authority, answers or task budgets changed; preserve its reservation")
        if pending.get("candidate"):
            ref = CandidateRef.model_validate(pending["candidate"])
            self.candidates.verify_seal(ref, ref.seal)

    async def author(self, rid, identity, integration, context, *, permit=None):
        key = self.key(identity)
        pending = self.store.get(rid, key)
        if pending is None:
            # A stage author never adopts an unrecorded dirty integration tree.
            # Existing recovery snapshot owners must reconcile it before entry.
            if git(integration, "status", "--porcelain", "--untracked-files=all"):
                raise StateConflict("Plan author needs its accepted integration baseline; preserve unfinished source for its recovery owner")
            operation = "recovery/patch/" + identity
            spec = CandidateSpec(run=rid, operation=operation, stage="plan", purpose="plan_amendment",
                generation=1, allowed_paths=["docs/aa2/plan.md"], sensitive_paths=self.engine.config.load().sensitive_paths,
                permits=[permit] if permit else [],
                contracts={"base_plan": digest(self.store.get(rid, "plan")),
                           "authority": digest(self.engine.authority.identity(rid))})
            pending = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "reserved",
                "spec": spec.model_dump(), "integration": str(integration),
                "base_commit": git(integration, "rev-parse", "HEAD"), "source_hash": tree_hash(integration),
                "authority_sources": self.engine.authority.identity(rid),
                "upstream_receipts": {key: digest(self.store.get(rid, key)) for key in UPSTREAM},
                "origin_state": self.store.task_origin_state(rid), "context": context}
            self.store.checkpoint(rid, key, pending)
        if (pending.get("version") != 1 or pending.get("output_protocol") != "workspace-files-v1"
                or pending.get("context") != context or pending["spec"]["permits"] != ([permit] if permit else [])):
            raise StateConflict("Plan author reservation differs from its frozen request or permit")
        self.require_inputs(rid, integration, pending)
        if not pending.get("proposal"):
            outcome = await self.engine.authoring.generate(CandidateSpec.model_validate(pending["spec"]),
                                                           pending["base_commit"], pending["context"])
            ref = outcome.candidate_ref
            proposal = outcome.metadata.model_copy(update={"output_protocol": "workspace-files-v1",
                "document_refs": [self.candidates.document(ref, "docs/aa2/plan.md").model_dump()]})
            pending.update(candidate=ref.model_dump(), proposal=proposal.model_dump(), phase="sealed")
            self.require_inputs(rid, integration, pending)
            self.store.checkpoint(rid, key, pending)
        ref = CandidateRef.model_validate(pending["candidate"])
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            if data["status"] == "AUTHOR_SEALED":
                self.candidates.precheck(ref)
            if self.candidates.record(ref)["status"] == "PRECHECKED":
                await self.engine.authoring.review_protection(ref, pending["context"])
        self.require_inputs(rid, integration, pending)
        return EvidencePlanMetadata.model_validate(pending["proposal"]), ref, pending

    def author_receipts(self, rid, pending):
        spec = pending["spec"]
        operation = spec["operation"]
        author = self.store.get(rid, "authoring/" + digest([operation, spec["generation"]]))
        invocation = self.store.get(rid, "invocation/" + operation + "/workspace/" + str(spec["generation"]))
        if not author or not invocation:
            raise StateConflict("Plan amendment lost its saved author receipts")
        return {"candidate": CandidateRef.model_validate(pending["candidate"]), "authoring": author,
                "invocation": invocation, "generation": spec["generation"]}

    def source_hash(self, pending):
        ref = CandidateRef.model_validate(pending["candidate"])
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            return tree_hash(Path(ref.source))

    def project(self, pending):
        ref = CandidateRef.model_validate(pending["candidate"])
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            return self.engine.contexts.build(Path(ref.source))

    def snapshot_task(self, rid, task_id, saved):
        ref = CandidateRef.model_validate(saved["candidate"])
        data = self.candidates.record(ref)
        self.candidates.verify_seal(ref, ref.seal)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            source = tree_hash(Path(ref.source))
            if saved.get("source_hash") != source or saved.get("workspace") != ref.source or ref.run != rid:
                raise StateConflict("Retained task candidate changed before plan activation")
            snapshot = {"output_protocol": "workspace-files-v1", "candidate": ref.model_dump(),
                "workspace": ref.source, "source_hash": source, "state_hash": digest(saved),
                "task_id": task_id, "baseline_commit": data["baseline"]["commit"]}
            return snapshot, self.engine.contexts.build(Path(ref.source))

    async def review(self, rid, pending, context, schema, operation):
        ref = CandidateRef.model_validate(pending["candidate"])
        self.require_inputs(rid, Path(pending["integration"]), pending)
        from .models import strict_schema
        binding = {"version": 1, "operation": operation, "context_hash": digest(context),
                   "schema_hash": digest(strict_schema(schema)), "source_hash": self.source_hash(pending)}
        if pending.get("review_binding") not in (None, binding):
            raise StateConflict("Plan review no longer matches its reserved candidate view")
        if not pending.get("review_binding"):
            pending["review_binding"] = binding
            self.store.checkpoint(rid, self.key(pending["spec"]["operation"].removeprefix("recovery/patch/")), pending)
        data = self.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            result = await self.engine._invoke("review", context, schema, Path(ref.source), rid, operation,
                fresh=True, interactive_retry=False,
                workspace_access=WorkspaceAccess(mode="read_only", purpose="plan_review", candidate=ref, input_seal=ref.seal))
        self.require_inputs(rid, Path(pending["integration"]), pending)
        return result


    @staticmethod
    def require_review_views(journal, get):
        """Admit the author preimage and reviewer postimage only by exact receipts."""
        from .authoring import author_context
        pending = get(journal.get("candidate_reservation", "")) or {}
        binding = pending.get("review_binding", {})
        operation = pending.get("spec", {}).get("operation", "")
        context = dict(journal.get("contract_review_context", {}))
        basis = context.pop("controller_review_basis", None)
        receipt = get("authority/reviews/" + digest(journal.get("review"))) or {}
        spec = CandidateSpec.model_validate(pending.get("spec", {}))
        author = get("authoring/" + digest([spec.operation, spec.generation])) or {}
        expected_author = author_context(spec, pending["context"])
        if (expected_author != journal.get("contract_author_context") or author.get("context") != expected_author
                or pending.get("candidate") != journal.get("candidate")
                or binding.get("version") != 1
                or binding.get("operation") != operation.replace("recovery/patch/", "recovery/patch-review/", 1)
                or receipt.get("review") != journal.get("review") or basis != receipt.get("basis")
                or binding.get("context_hash") != digest(context)
                or binding.get("source_hash") != journal.get("candidate_source_hash")):
            raise StateConflict("Plan correction lost its exact author and candidate review views")

    def accept(self, rid, pending, plan, review):
        self.require_inputs(rid, Path(pending["integration"]), pending)
        self.engine.authority.acceptance(rid, "plan", plan.model_dump(), review)
        ref = CandidateRef.model_validate(pending["candidate"])
        if not self.candidates.record(ref).get("acceptance"):
            self.candidates.retain_gate(ref, "plan_review",
                [self.engine.artifacts.put(review.model_dump(), "review")], passed=True)
            self.candidates.accept(ref, plan.model_dump())
        data = self.candidates.record(ref)
        commit = self.engine.workspaces.accept_candidate(self.candidates, ref, data["acceptance"], "aa2: accepted plan amendment")
        return {"output_protocol": "workspace-files-v1", "candidate": ref.model_dump(),
                "candidate_source_hash": self.source_hash(pending), "candidate_commit": commit,
                "candidate_acceptance": self.candidates.record(ref)["acceptance"],
                "candidate_reservation": self.key(pending["spec"]["operation"].removeprefix("recovery/patch/")),
                "integration": pending["integration"]}


def validate_candidate_journal(store, rid, journal, get):
    """Recheck the sealed private commit before the existing activation CAS."""
    if "output_protocol" not in journal:
        return
    from .candidate_workspace import CandidateWorkspace
    if journal["output_protocol"] != "workspace-files-v1":
        raise StateConflict("Unknown plan activation output protocol")
    candidates = CandidateWorkspace(store, None)
    try:
        ref = CandidateRef.model_validate(journal["candidate"])
        data = candidates.record(ref)
        candidates.verify_seal(ref, ref.seal)
        acceptance = candidates.artifacts.json(data.get("acceptance", {}))
        if not isinstance(acceptance, dict):
            raise ValueError("Invalid candidate acceptance")
        metadata = candidates.artifacts.json(acceptance["metadata"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Plan activation candidate evidence is missing or corrupt; preserve its journal and source") from exc
    pending = get(journal["candidate_reservation"]) or {}
    if (pending.get("candidate") != ref.model_dump() or pending.get("base_commit") != journal["base_commit"]
            or pending.get("source_hash") != journal["source_hash"]
            or data.get("status") not in {"COMMITTED", "INTEGRATED"}
            or data.get("commit") != journal["candidate_commit"]
            or data.get("acceptance") != journal["candidate_acceptance"]
            or acceptance.get("seal") != ref.seal or metadata != journal["plan"]):
        raise StateConflict("Plan activation lost its exact accepted source candidate and private commit")
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        if tree_hash(Path(ref.source)) != journal["candidate_source_hash"]:
            raise StateConflict("Plan review source changed before activation")
    if journal["phase"] != "activated":
        integration = Path(journal["integration"])
        if (tree_hash(integration) != journal["source_hash"]
                or git(integration, "rev-parse", "HEAD") != journal["base_commit"]
                or {key: digest(get(key)) for key in UPSTREAM} != pending["upstream_receipts"]
                or pending["origin_state"] != store.task_origin_state(rid)):
            raise StateConflict("Plan activation integration baseline or cumulative budgets changed")
        for snapshot in journal.get("snapshots", {}).values():
            validate_snapshot(store, rid, snapshot)
            if (snapshot.get("output_protocol") == "workspace-files-v1"
                    and digest(get("develop/task/" + snapshot["task_id"])) != snapshot["state_hash"]):
                raise StateConflict("Retained task state changed before plan activation")


def validate_snapshot(store, rid, snapshot):
    if "output_protocol" not in snapshot:
        path = Path(snapshot["workspace"])
        if not path.is_dir() or tree_hash(path) != snapshot["source_hash"]:
            raise StateConflict("Retained legacy candidate changed before plan activation")
        return
    from .candidate_workspace import CandidateWorkspace
    if snapshot["output_protocol"] != "workspace-files-v1":
        raise StateConflict("Unknown retained task snapshot protocol")
    ref = CandidateRef.model_validate(snapshot["candidate"])
    candidates = CandidateWorkspace(store, None)
    data = candidates.record(ref)
    candidates.verify_seal(ref, ref.seal)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        if ref.run != rid or ref.source != snapshot["workspace"] or tree_hash(Path(ref.source)) != snapshot["source_hash"]:
            raise StateConflict("Retained task snapshot no longer matches its exact candidate")


def finish_handoff(store, rid, work):
    """Complete an already activated plan's exact Git intent, never render JSON."""
    from .candidate_workspace import CandidateWorkspace
    from .workspace import WorkspaceManager
    pointer = store.get(rid, "plan_revision/pending-handoff")
    if not pointer:
        return
    journal = store.get(rid, pointer["journal"], {})
    if (journal.get("output_protocol") != "workspace-files-v1" or journal.get("phase") != "activated"
            or journal.get("integration") != str(work) or journal.get("plan") != store.get(rid, "plan")
            or store.get(rid, "plan_revision/current", {}).get("revision") != journal["base_revision"] + 1):
        raise StateConflict("Plan Git handoff no longer matches its exact activated metadata")
    validate_candidate_journal(store, rid, journal, lambda key: store.get(rid, key))
    ref = CandidateRef.model_validate(journal["candidate"])
    candidates = CandidateWorkspace(store, None)
    WorkspaceManager(store.root.parent).handoff_candidate(candidates, ref, work)
    store.finish_plan_candidate_handoff(rid, pointer, journal, candidates.record(ref))


def validate_integrated_source(store, rid, journal, work):
    """Read-only proof of the exact published plan checkout, without replaying Git."""
    from .candidate_workspace import CandidateWorkspace
    from .workspace import WorkspaceManager
    if (journal.get("output_protocol") != "workspace-files-v1" or not journal.get("handoff_completed")
            or journal.get("integration") != str(work)):
        raise StateConflict("Plan continuation lacks its completed candidate handoff")
    validate_candidate_journal(store, rid, journal, lambda key: store.get(rid, key))
    ref = CandidateRef.model_validate(journal["candidate"])
    candidates = CandidateWorkspace(store, None)
    data = candidates.record(ref)
    seal = candidates.verify_seal(ref, ref.seal)
    WorkspaceManager.verify_stage_checkout(work, data["handoff_receipt"], seal)
