"""Owned source reservations for plan amendments; activation remains a separate gate."""
from pathlib import Path

from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
from .faults import StateConflict
from .plan_proposals import metadata_schema
from .util import digest
from .workspace import git, tree_hash

UPSTREAM = ("provider_research", "authority/accepted/clarify", "authority/accepted/provider_research",
            "authority/accepted/design", "authority/accepted/plan")


def require_environment_completion(rid, pending, get):
    transition = pending.get("environment_transition")
    if transition:
        ref = CandidateRef.model_validate(pending["candidate"])
        completion = get("candidate-environment/" + ref.id) or {}
        if (ref.run != rid or transition.get("output") != ref.model_dump()
                or completion.get("status") != "completed" or completion.get("final_seal") != ref.seal
                or transition.get("completion_hash") != digest(completion)):
            raise StateConflict("Recorded plan environment completion changed; preserve it without reinstalling")


class PlanCandidates:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.candidates = engine.authoring.candidates

    @staticmethod
    def key(identity):
        return "candidate/plan-amendment/" + identity

    def require_inputs(self, rid, integration, pending, *, verify_source=True):
        require_environment_completion(rid, pending, lambda key: self.store.get(rid, key))
        from .legacy_plan_document import require
        require(integration, pending)
        if (str(integration) != pending["integration"]
                or git(integration, "rev-parse", "HEAD") != pending["base_commit"]
                or tree_hash(integration) != pending["source_hash"]
                or self.engine.authority.identity(rid) != pending["authority_sources"]
                or {key: digest(self.store.get(rid, key)) for key in UPSTREAM} != pending["upstream_receipts"]
                or self.store.task_origin_state(rid) != pending["origin_state"]):
            raise StateConflict("Plan author baseline, authority, answers or task budgets changed; preserve its reservation")
        if verify_source and pending.get("candidate"):
            ref = CandidateRef.model_validate(pending["candidate"])
            self.candidates.verify_seal(ref, ref.seal)

    def environment_outcome(self, rid, pending, ref):
        """Consume only a completed owned derivation; never retry environment work."""
        original = CandidateRef.model_validate(pending["candidate"])
        completion = self.store.get(rid, "candidate-environment/" + original.id, {})
        transition = pending.get("environment_transition")
        if transition and (transition.get("output") != original.model_dump()
                or transition.get("completion_hash") != digest(completion)):
            raise StateConflict("Recorded plan environment completion changed; preserve it without reinstalling")
        if ref == original:
            return pending
        self.require_inputs(rid, Path(pending["integration"]), pending, verify_source=False)
        if (pending.get("review_binding") or completion.get("status") != "completed"
                or completion.get("plan_hash") != pending["spec"]["contracts"]["base_plan"]
                or completion.get("final_seal") != ref.seal
                or self.candidates.derived_ref(original) != ref):
            raise StateConflict("Plan environment derivation is incomplete or no longer matches its original inputs")
        data = self.candidates.record(ref)
        if data.get("acceptance") or data.get("pending_derivation"):
            raise StateConflict("Plan environment cannot reinterpret an accepted or unfinished candidate")
        old = pending["proposal"].get("document_refs", [])
        document = self.candidates.document(ref, "docs/aa2/plan.md").model_dump()
        if (len(old) != 1 or old[0].get("seal") != original.seal
                or old[0].get("object") != document["object"] or old[0].get("path") != document["path"]):
            raise StateConflict("Environment generation changed the authored plan document")
        key = self.key(pending["spec"]["operation"].removeprefix("recovery/patch/"))
        with self.store.connect() as db:
            previous_wire = self.store.checkpoint_wire_bytes_db(db, rid, key)
        history = {"input": original.model_dump(), "output": ref.model_dump(),
            "completion_hash": digest(completion),
            "previous_wire": self.engine.artifacts.put(previous_wire, "plan_environment_consumer_history")}
        updated = {**pending, "candidate": ref.model_dump(),
            "proposal": {**pending["proposal"], "document_refs": [document]}, "environment_transition": history}
        self.require_inputs(rid, Path(pending["integration"]), updated)
        self.store.checkpoint(rid, key, updated)
        return updated

    def materialization(self, rid, identity, pending, previous, proposal, patch, context, source_hash):
        """Advance only the document seal of a completed environment derivation."""
        from .plan_proposals import materialize, record_materialization
        operation = "recovery/patch/" + identity
        key = "recovery/patch-materialization/" + identity
        receipts = self.author_receipts(rid, pending)
        typed = bool(pending["spec"]["contracts"].get("delivery_plan_reentry"))
        if typed:
            from .delivery_design_reentry import require_plan_author_receipts
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                require_plan_author_receipts(db, self.engine, rid, pending, proposal=proposal.model_dump())
        current = record_materialization(self.engine.artifacts, operation, source_hash,
            previous, proposal, patch, context, **receipts)
        saved = self.store.get(rid, key)
        if saved is not None and saved != current:
            if not pending.get("environment_transition") or saved.get("version") != 2:
                raise StateConflict("Frozen plan materialization changed")
            old_ref = CandidateRef.model_validate(saved["candidate"])
            old = metadata_schema(pending["spec"]).model_validate(self.engine.artifacts.json(saved["proposal"]))
            if (self.candidates.derived_ref(old_ref) != receipts["candidate"]
                    or old.model_dump(exclude={"document_refs"}) != proposal.model_dump(exclude={"document_refs"})
                    or len(old.document_refs) != 1 or old.document_refs[0].get("seal") != old_ref.seal
                    or old.document_refs[0].get("object") != proposal.document_refs[0].get("object")):
                raise StateConflict("Plan materialization cannot replace a different authored proposal")
            expected = record_materialization(self.engine.artifacts, operation, source_hash, previous,
                old, materialize(old, previous, context), context, **{**receipts, "candidate": old_ref})
            if saved != expected:
                raise StateConflict("Prior plan materialization no longer matches its frozen author")
            with self.store.connect() as db:
                old_wire = self.store.checkpoint_wire_bytes_db(db, rid, key)
            history = {"record": saved, "wire": self.engine.artifacts.put(old_wire, "plan_materialization_history")}
            values = {key: current, "recovery/patch-materialization-history/" + identity + "/" + digest(saved): history}
            if typed:
                from .delivery_design_reentry import plan_materialization_publication
                self.store.checkpoints(rid, values, publication=plan_materialization_publication(
                    self.engine, rid, pending, proposal, key, saved))
            else:
                self.store.checkpoints(rid, values)
        elif saved is None:
            if typed:
                from .delivery_design_reentry import plan_materialization_publication
                self.store.checkpoints(rid, {key: current}, publication=plan_materialization_publication(
                    self.engine, rid, pending, proposal, key, None))
            else:
                self.store.checkpoint(rid, key, current)
        if typed:
            from .delivery_design_reentry import plan_materialization_publication
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                plan_materialization_publication(self.engine, rid, pending, proposal, key, current)(db, {})
        return current

    async def author(self, rid, identity, integration, context, *, permit=None):
        transition = context.get("delivery_design_transition")
        if transition is not None:
            from .delivery_design_reentry import DeliveryDesignReentry
            service = DeliveryDesignReentry(self.engine)
            if service.plan_input(rid, transition["reentry"]) != transition or transition["permit"] != permit:
                raise StateConflict("Plan author lost its exact accepted design transition")
        key = self.key(identity)
        pending = self.store.get(rid, key)
        if pending is None:
            # A stage author never adopts an unrecorded dirty integration tree.
            # Existing recovery snapshot owners must reconcile it before entry.
            if git(integration, "status", "--porcelain", "--untracked-files=all"):
                raise StateConflict("Plan author needs its accepted integration baseline; preserve unfinished source for its recovery owner")
            operation = "recovery/patch/" + identity
            from .profiles import ProjectProfile
            profile = ProjectProfile.detect(integration, self.engine.config.load().project_profile)
            generated = [(root.relative_to(integration) / name).as_posix() for root in profile.node_roots
                         for name in ("package-lock.json", "next-env.d.ts")]
            from .legacy_plan_document import observe
            legacy_document = observe(integration, self.store.get(rid, "plan"))
            spec = CandidateSpec.for_run(self.store, run=rid, operation=operation, stage="plan", purpose="plan_amendment",
                generation=1, allowed_paths=["docs/aa2/plan.md"], sensitive_paths=self.engine.config.load().sensitive_paths,
                generated_paths=generated,
                permits=[permit] if permit else [],
                contracts={"base_plan": digest(self.store.get(rid, "plan")),
                           **({"delivery_plan_reentry": transition["reentry"], "delivery_plan_input": transition["binding"]}
                              if transition else {}),
                           **({"legacy_plan_document": digest(legacy_document)} if legacy_document else {}),
                           "authority": digest(self.engine.authority.identity(rid))})
            pending = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "reserved",
                "spec": spec.model_dump(), "integration": str(integration),
                "base_commit": git(integration, "rev-parse", "HEAD"), "source_hash": tree_hash(integration),
                "authority_sources": self.engine.authority.identity(rid),
                "upstream_receipts": {key: digest(self.store.get(rid, key)) for key in UPSTREAM},
                "origin_state": self.store.task_origin_state(rid), "context": context}
            if legacy_document:
                pending["legacy_plan_document"] = legacy_document
            self.store.checkpoint(rid, key, pending)
        if (pending.get("version") != 1 or pending.get("output_protocol") != "workspace-files-v1"
                or pending.get("context") != context or pending["spec"]["permits"] != ([permit] if permit else [])):
            raise StateConflict("Plan author reservation differs from its frozen request or permit")
        if pending.get("candidate"):
            if transition:
                from .delivery_design_reentry import require_plan_author_receipts
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    require_plan_author_receipts(db, self.engine, rid, pending, proposal=pending.get("proposal"))
            current = self.candidates.derived_ref(CandidateRef.model_validate(pending["candidate"]))
            pending = self.environment_outcome(rid, pending, current)
        self.require_inputs(rid, integration, pending)
        if not pending.get("proposal"):
            from .candidate_environment_failure import plan_author_scope
            from .delivery_design_reentry import plan_author_scope as design_plan_author_scope
            with (plan_author_scope(self.engine, rid, key, pending, permit),
                  design_plan_author_scope(self.engine, rid, pending)):
                outcome = await self.engine.authoring.generate(CandidateSpec.model_validate(pending["spec"]),
                                                               pending["base_commit"], pending["context"])
            ref = outcome.candidate_ref
            proposal = outcome.metadata.model_copy(update={"output_protocol": "workspace-files-v1",
                "document_refs": [self.candidates.document(ref, "docs/aa2/plan.md").model_dump()]})
            updated = {**pending, "candidate": ref.model_dump(), "proposal": proposal.model_dump(), "phase": "sealed"}
            self.require_inputs(rid, integration, updated)
            if transition:
                from .delivery_design_reentry import publish_plan_proposal
                publish_plan_proposal(self.engine, rid, pending, updated)
            else:
                self.store.checkpoint(rid, key, updated)
            pending = updated
        ref = CandidateRef.model_validate(pending["candidate"])
        data = self.candidates.record(ref)
        if transition:
            from .delivery_design_reentry import require_plan_author_receipts
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                require_plan_author_receipts(db, self.engine, rid, pending, proposal=pending["proposal"])
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            if data["status"] == "AUTHOR_SEALED":
                if transition:
                    from .delivery_design_reentry import plan_precheck_publication
                    self.candidates.precheck(ref, publication=plan_precheck_publication(self.engine, rid, pending, data))
                else:
                    self.candidates.precheck(ref)
            if self.candidates.record(ref)["status"] == "PRECHECKED":
                await self.engine.authoring.review_protection(ref, pending["context"])
        self.require_inputs(rid, integration, pending)
        return metadata_schema(pending["spec"]).model_validate(pending["proposal"]), ref, pending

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
        failed = saved.get('candidate_environment_failure')
        if failed:
            from .candidate_environment_failure import require_diagnosis_source, require_owner
            with self.store.connect() as db:
                require_owner(self.store, db, rid, failed)
            if require_diagnosis_source(self.candidates, failed) != ref or failed['task_key'] != 'develop/task/' + task_id:
                raise StateConflict('Plan snapshot lost its exact retained failed task source')
        else:
            self.candidates.verify_seal(ref, ref.seal)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            source = tree_hash(Path(ref.source))
            if saved.get("source_hash") != source or saved.get("workspace") != ref.source or ref.run != rid:
                raise StateConflict("Retained task candidate changed before plan activation")
            snapshot = {"output_protocol": "workspace-files-v1", "candidate": ref.model_dump(),
                "workspace": ref.source, "source_hash": source, "state_hash": digest(saved),
                "task_id": task_id, "baseline_commit": data["baseline"]["commit"]}
            if failed:
                snapshot['failed_environment_source'] = failed
                active = self.store.get(rid, 'recovery/active')
                snapshot['failed_environment_owner'] = self.store.get(rid, failed['owner'])
                snapshot['failed_environment_active'] = active
                snapshot['failed_environment_permit_key'] = active['permit']
                snapshot['failed_environment_permit'] = self.store.get(rid, active['permit'])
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
            updated = {**pending, "review_binding": binding}
            if pending["spec"]["contracts"].get("delivery_plan_reentry"):
                from .delivery_design_reentry import publish_plan_review_binding
                publish_plan_review_binding(self.engine, rid, pending, updated, context)
            else:
                self.store.checkpoint(rid, self.key(pending["spec"]["operation"].removeprefix("recovery/patch/")), updated)
            pending.update(updated)
        if pending["spec"]["contracts"].get("delivery_plan_reentry"):
            from .delivery_design_reentry import call_design_plan_review
            return await call_design_plan_review(self.engine, rid, pending, context, schema, operation)
        data = self.candidates.record(ref)
        from .candidate_environment_failure import plan_review_scope
        from .environment_plan_repair import review_source as generator_plan_review
        key = self.key(pending['spec']['operation'].removeprefix('recovery/patch/'))
        with plan_review_scope(self.engine, rid, key, pending), generator_plan_review(self.store, ref, operation, context), source_identity_scope(
                ref, data["spec"]["sensitive_paths"], data["placeholders"]):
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
    from .environment_plan_repair import require_activation as require_generator_activation
    require_generator_activation(journal, get)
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
    require_environment_completion(rid, pending, get)
    if journal["phase"] != "activated":
        from .legacy_plan_document import require
        require(Path(journal["integration"]), pending)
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
    if snapshot.get('failed_environment_source'):
        from .candidate_environment_failure import require_diagnosis_source
        failed = snapshot['failed_environment_source']
        if (require_diagnosis_source(candidates, failed) != ref or failed['source_hash'] != snapshot['source_hash']
                or failed['task_key'] != 'develop/task/' + snapshot['task_id']):
            raise StateConflict('Retained plan failure snapshot lost its exact non-execution observation')
    else:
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
    if journal.get("delivery_design_reentry"):
        raise StateConflict("Design-transition plan handoff requires its exact controller continuation")
    if (journal.get("output_protocol") != "workspace-files-v1" or journal.get("phase") != "activated"
            or journal.get("integration") != str(work) or journal.get("plan") != store.get(rid, "plan")
            or store.get(rid, "plan_revision/current", {}).get("revision") != journal["base_revision"] + 1):
        raise StateConflict("Plan Git handoff no longer matches its exact activated metadata")
    validate_candidate_journal(store, rid, journal, lambda key: store.get(rid, key))
    from .failed_environment_plan import validate_activation as validate_failed_activation
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        validate_failed_activation(store, db, rid, journal)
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
