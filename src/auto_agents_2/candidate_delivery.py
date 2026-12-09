"""Preserve accepted source while validating an advanced delivery target."""
from copy import deepcopy
from pathlib import Path

from . import candidate_exports
from .candidate_final import CandidateFinal
from .candidate_workspace import CandidateRef, CandidateSpec, source_identity_scope
from .faults import ResourceBoundary, StateConflict
from .models import DocumentMetadata, parse_intake, parse_plan
from .stage_responsibilities import _owned_path, validate_stage_writes
from .util import digest
from .workspace import CandidateGit, git, tree_hash


class DeliveryContractChanged(StateConflict):
    """Exact owner classification after both sealed sources were verified."""

    def __init__(self, owners):
        self.owners = frozenset(owners)
        super().__init__("Advanced target changed an upstream contract or approved prototype; return to its owner")


class CandidateDelivery:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.candidates, self.artifacts = engine.authoring.candidates, engine.artifacts

    def require_inputs(self, rid, journal, pending):
        if (self.store.get(rid, "delivery/journal") != journal or pending["delivery_input"] != journal
                or self.engine.authority.identity(rid) != pending["authority_sources"]
                or self.store.task_origin_state(rid) != pending["origin_state"]
                or digest(self.store.get(rid, "provider_research")) != pending["research"]):
            raise StateConflict("Delivery merge inputs, authority or cumulative budgets changed")
        parent = CandidateRef.model_validate(journal["candidate_binding"]["candidate"])
        data = self.candidates.execution_state(parent)
        self.candidates.verify_seal(parent, parent.seal)
        if (data.get("acceptance") != journal["candidate_binding"]["acceptance"]
                or data.get("commit") != journal["candidate"]):
            raise StateConflict("Delivery merge lost its original accepted source")
        return parent

    def recover_merge(self, rid, parent, snapshot, incoming):
        with self.store.connect() as db:
            rows = self.store.checkpoint_rows_db(db, rid, prefix="candidate-baseline-merge/")
        matches = [row for _, row in rows if row.get("candidate") == parent.model_dump()
                   and row.get("snapshot") == snapshot["commit"] and row.get("incoming") == incoming]
        if len(matches) != 1:
            raise StateConflict("Delivery merge completion is unknown or ambiguous; preserve its private workspaces")
        receipt = matches[0]["receipt"]
        result = self.artifacts.json(receipt)
        if result.get("ancestry", {}).get("kind") != "accepted_delivery_common_ancestor":
            raise StateConflict("Retained merge does not prove delivery ancestry")
        return {**result, "receipt": receipt}

    def recover_creation(self, rid, pending):
        with self.store.connect() as db:
            rows = self.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
        matches = [row for _, row in rows if row.get("spec") == pending["spec"]
                   and row.get("parent") == pending["parent"]
                   and row.get("initialization") == pending["merge"]["receipt"]]
        if len(matches) != 1 or matches[0].get("status") == "INITIALIZING" or not matches[0].get("ref"):
            raise StateConflict("Delivery source initialization is unknown; preserve its reservation")
        ref = CandidateRef.model_validate(matches[0]["ref"])
        self.candidates.record(ref)
        self.candidates.verify_seal(ref, ref.seal)
        return ref

    def require_contract_source(self, parent, ref):
        before = self.candidates.verify_seal(parent, parent.seal).entries
        after = self.candidates.verify_seal(ref, ref.seal).entries
        owners = set()
        for path in before.keys() | after.keys():
            owner = {"docs/aa2/plan.md": "plan", "docs/aa2/provider_research.md": "provider_research"}.get(path, _owned_path(path))
            if owner in {"clarify", "design", "prototype", "plan", "provider_research"} and before.get(path) != after.get(path):
                owners.add(owner)
        if owners:
            raise DeliveryContractChanged(owners)

    def require_contract_tree(self, parent, tree):
        before = self.candidates.verify_seal(parent, parent.seal).entries
        controller = CandidateGit(self.engine.project, Path(parent.source),
            self.store.root / "candidate-control" / parent.run / parent.id)
        entries = controller.entries(tree)
        for path in before.keys() | entries.keys():
            if (_owned_path(path) not in {"clarify", "design", "prototype"}
                    and path not in {"docs/aa2/plan.md", "docs/aa2/provider_research.md"}):
                continue
            old, new = before.get(path), entries.get(path)
            if old and old["kind"] == "directory":
                continue
            if (not old or not new or new["mode"] != old.get("git_mode")
                    or digest(controller.blob(new["oid"])) != old["hash"]):
                raise StateConflict("Delivery merge changed an upstream contract or approved prototype before author dispatch")

    async def reintegrate(self, rid, journal):
        journal = deepcopy(journal)
        if journal.get("phase") == "repairing_runtime" and journal.get("runtime_failure"):
            return await self.repair_runtime(rid, journal)
        if journal.get("phase") != "reintegrating" or journal.get("runtime_failure"):
            raise StateConflict("Candidate runtime repair needs its scoped direct-source continuation; preserve the journal")
        if not journal.get("candidate_binding") or journal["candidate_binding"].get("commit") != journal["candidate"]:
            raise StateConflict("Delivery merge lacks its exact candidate binding")
        plan_data = journal["plan"]
        plan = parse_plan(plan_data) if plan_data is not None else None
        current_plan = self.store.get(rid, "plan")
        if plan != (parse_plan(current_plan) if current_plan is not None else None):
            raise StateConflict("Delivery cannot merge across an unreviewed plan change")
        # A changed counter is not a new source or permission to abandon an old
        # observation. The frozen journal below still binds its cumulative count.
        identity = digest([journal["candidate_binding"], journal["incoming"]])
        key = "candidate/delivery-recheck/" + identity
        pending = self.store.get(rid, key)
        new_merge = pending is None
        if pending is None:
            if self.store.get(rid, "verify/candidate") != journal["candidate_binding"]:
                raise StateConflict("Delivery merge input is not the currently published verification binding")
            parent = CandidateRef.model_validate(journal["candidate_binding"]["candidate"])
            pending = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "merging",
                "delivery_input": dict(journal), "authority_sources": self.engine.authority.identity(rid),
                "origin_state": self.store.task_origin_state(rid), "research": digest(self.store.get(rid, "provider_research")),
                "parent": parent.model_dump(), "previous_verification_binding": journal["candidate_binding"]}
            self.store.checkpoint(rid, key, pending)
        parent = self.require_inputs(rid, journal, pending)
        if not pending.get("merge"):
            snapshot = self.engine.workspaces.snapshot_candidate(self.candidates, parent)
            merged = (self.engine.workspaces.merge_candidate_trees(self.candidates, parent, snapshot,
                journal["incoming"], common_ancestor=True) if new_merge else
                self.recover_merge(rid, parent, snapshot, journal["incoming"]))
            pending.update(merge=merged, phase="merged")
            self.store.checkpoint(rid, key, pending)
        if pending["merge"]["conflicts"]:
            self.require_contract_tree(parent, pending["merge"]["conflict_tree"])
            if plan is None:
                raise StateConflict("No-plan delivery merge has conflicts; preserve the source without inventing a repair scope")
            return await self.repair_conflict(rid, journal, key, pending, parent, plan)
        new_source = "spec" not in pending
        if new_source:
            target = self.engine.workspaces.allocate(rid, "delivery-" + identity[:16], journal["incoming"])
            self.engine.resources.register(target, "worktree", rid)
            if (git(target, "rev-parse", "HEAD") != journal["incoming"]
                    or git(target, "status", "--porcelain", "--untracked-files=all")):
                raise StateConflict("Delivery checkout has an unknown preimage")
            controller = CandidateGit(self.engine.project, Path(parent.source),
                self.store.root / "candidate-control" / rid / parent.id)
            entries = controller.entries(pending["merge"]["tree"])
            generated = ["AGENTS.md", "README.md", *[(Path(path).parent / name).as_posix()
                for path in entries if Path(path).name == "package.json" for name in ("package-lock.json", "next-env.d.ts")]]
            spec = CandidateSpec.for_run(self.store, run=rid, operation=key, stage="readme", purpose="delivery_recheck",
                generation=journal["reintegrations"], allowed_paths=["README.md", "docs", ".env.example"],
                generated_paths=generated, sensitive_paths=self.engine.config.load().sensitive_paths,
                contracts={"plan": digest(plan.model_dump() if plan else None), "authority": digest(pending["authority_sources"]),
                           "delivery_input": digest(journal), candidate_exports.GENERATOR: candidate_exports.CONTRACT})
            pending.update(spec=spec.model_dump(), base=journal["incoming"], baseline_hash=tree_hash(target),
                integration=str(target), phase="creating", review_operation=f"reintegration-review/{journal['reintegrations']}")
            self.store.checkpoint(rid, key, pending)
        if not pending.get("candidate"):
            ref = (self.candidates.create(CandidateSpec.model_validate(pending["spec"]), pending["base"],
                parent=parent, initialization=pending["merge"]) if new_source else self.recover_creation(rid, pending))
            if self.candidates.record(ref)["status"] == "PREPARED":
                self.candidates.initialize_recheck(ref)
            else:
                self.candidates.require_initialization_observation(ref, self.candidates.record(ref))
            original = self.store.get(rid, "candidate/readme", {})
            if not original.get("request"):
                raise StateConflict("Delivery lost its original final review context")
            pending.update(candidate=ref.model_dump(), phase="initialized",
                metadata=DocumentMetadata(summary="Controller verification of accepted merged source",
                                          output_protocol="workspace-files-v1").model_dump(),
                request={**original["request"], "project": self.engine.contexts.build(Path(ref.source)),
                         "incoming": journal["incoming"], "delivery_merge": pending["merge"]["receipt"]})
            self.store.checkpoint(rid, key, pending)
        ref = self.candidates.derived_ref(CandidateRef.model_validate(pending["candidate"]))
        self.require_inputs(rid, journal, pending)
        try:
            self.require_contract_source(parent, ref)
        except DeliveryContractChanged as exc:
            if exc.owners != {"design"}:
                raise
            from .delivery import AdoptedDeliveryJournal
            from .delivery_design_reentry import DeliveryDesignReentry
            owner = DeliveryDesignReentry(self.engine)
            owner_key, _ = owner.reserve(rid, journal, key, pending)
            return AdoptedDeliveryJournal(rid, owner_key, await owner.continue_owner(rid, owner_key))
        if plan is None:
            from .candidate_reuse import CandidateReuse
            # A real external baseline has no implementation plan to fabricate.
            # Keep the merge/inspection owner and run its original coverage
            # contract on this candidate before independent acceptance.
            return await CandidateReuse(self.engine, key=key).verify(rid, Path(pending["integration"]),
                None, {}, self.store.run(rid)["data"].get("coverage_evidence"), {}, pending, deliver=False)
        self.engine._task_design_context(rid, Path(ref.source))
        self.engine._task_approval_context(rid, Path(ref.source), pending["request"])
        return await CandidateFinal(self.engine, key=key).execute(rid, Path(pending["integration"]), plan,
            dict(pending["request"]), parse_intake(self.store.get(rid, "clarify")), self.store.get(rid, "clarify"),
            plan.mode == "verification_only", deliver=False, publication_guards={"delivery/journal": journal})

    async def repair_runtime(self, rid, journal):
        if (not journal.get("candidate_binding") or not journal.get("runtime_attempt_id")
                or not journal.get("runtime_failures") or journal.get("incoming") != journal["candidate"]
                or self.engine.workspaces.head(journal["target"]) != journal["candidate"]
                or self.engine.delivery.published_source(rid, journal) != journal.get("runtime_source_hash")):
            raise StateConflict("Runtime repair lost its exact published source and completed failure")
        observation = journal["runtime_failures"][-1]
        if observation.get("attempt") != journal["runtime_attempt_id"] or observation.get("evidence") != journal["runtime_failure"]:
            raise StateConflict("Runtime failure belongs to another published attempt")
        key = "candidate/delivery-runtime/" + digest([journal["candidate_binding"], observation["attempt"], observation["identity"]])
        pending = self.store.get(rid, key)
        if pending is None:
            if self.store.get(rid, "verify/candidate") != journal["candidate_binding"]:
                raise StateConflict("Runtime repair lost current verification ownership")
            pending = {"version": 1, "output_protocol": "workspace-files-v1", "delivery_input": journal,
                "authority_sources": self.engine.authority.identity(rid), "origin_state": self.store.task_origin_state(rid),
                "research": digest(self.store.get(rid, "provider_research"))}
            self.store.checkpoint(rid, key, pending)
        parent = self.require_inputs(rid, journal, pending)
        plan = parse_plan(journal["plan"])
        if plan != parse_plan(self.store.get(rid, "plan")):
            raise StateConflict("Published runtime repair cannot change the accepted plan")
        seal = self.candidates.verify_seal(parent, parent.seal)
        scopes = sorted(path for path, entry in seal.entries.items() if entry["kind"] == "file" and _owned_path(path) is None)
        feedback = {"runtime_failure": journal["runtime_failure"], "runtime_observation": observation["identity"],
                    "published_candidate": journal["candidate"], "runtime_attempt": journal["runtime_attempt_id"]}
        return await self.repair_conflict(rid, journal, key, pending, parent, plan, scopes=scopes, feedback=feedback)

    async def repair_conflict(self, rid, journal, key, pending, parent, plan, *, scopes=None, feedback=None):
        from .recovery import ExecutionContract
        from .source_history import SourceHistory
        merge = pending.get("merge")
        scopes = scopes if scopes is not None else sorted({row["path"] for row in merge["conflicts"]})
        feedback = feedback if feedback is not None else {"conflicts": scopes, "incoming": journal["incoming"],
            "merge_receipt": merge["receipt"], "conflict_inputs": merge["conflicts"]}
        # Upstream contracts and prototype consent remain with their own owners.
        validate_stage_writes("implement", [{"path": path} for path in scopes], scopes)
        parent_data = self.candidates.record(parent)
        with source_identity_scope(parent, parent_data["spec"]["sensitive_paths"], parent_data["placeholders"]):
            source_hash = tree_hash(Path(parent.source))
            if pending.get("recheck"):
                from .candidate_runtime_recheck import complete
                return await complete(self, rid, journal, key, pending, parent, plan, scopes, feedback)
            if not pending.get("repair"):
                if (journal.get("publication_started") and self.store.get(rid, "rounds/delivery", {"round": 0})["round"]
                        >= self.engine.config.load().execution.max_rounds):
                    raise ResourceBoundary("主分支集成修复预算耗尽，请人工核对规划", action="核对交付故障并明确增加 execution.max_rounds。",
                        condition="发布后修复预算已明确增加，原候选和历史消耗仍可核对。", phase="runtime")
                action = await self.engine.recovery.delivery_decision(rid, Path(parent.source), feedback, scopes,
                    observation=digest([key, feedback]))
                if action == "recheck" and merge is None:
                    from .candidate_runtime_recheck import complete
                    return await complete(self, rid, journal, key, pending, parent, plan, scopes, feedback)
                if action != "repair":
                    raise StateConflict("A retained merge conflict requires scoped repair; inspection cannot resolve it")
                permit_key = self.store.get(rid, "recovery/delivery-action")
                permit = self.engine.recovery_policy.validate_consumption(rid, permit_key, expected={"repair"})
                self.require_repair_permit(permit, source_hash, scopes, feedback)
                self.require_inputs(rid, journal, pending)
                budget = self.store.get(rid, "rounds/delivery", {"round": 0})
                reserved = {**budget, "round": budget["round"] + 1}
                repair_key = key + "/repair/" + str(reserved["round"])
                target = self.engine.workspaces.allocate(rid, "delivery-repair-" + digest(repair_key)[:16], journal["incoming"])
                self.engine.resources.register(target, "worktree", rid)
                if (git(target, "rev-parse", "HEAD") != journal["incoming"]
                        or git(target, "status", "--porcelain", "--untracked-files=all")):
                    raise StateConflict("Delivery repair checkout has an unknown preimage")
                controller = CandidateGit(self.engine.project, Path(parent.source),
                    self.store.root / "candidate-control" / rid / parent.id)
                entries = controller.entries(merge["conflict_tree"] if merge else journal["candidate"])
                generated = ["AGENTS.md", "README.md", *[(Path(path).parent / name).as_posix()
                    for path in entries if Path(path).name == "package.json" for name in ("package-lock.json", "next-env.d.ts")]]
                spec = CandidateSpec.for_run(self.store, run=rid, operation="delivery-repair/" + str(reserved["round"]),
                    stage="implement", purpose="delivery_repair", task="delivery", origin="delivery",
                    generation=reserved["round"], allowed_paths=scopes, generated_paths=generated, permits=[permit_key],
                    sensitive_paths=self.engine.config.load().sensitive_paths,
                    contracts={"plan": digest(plan.model_dump()), "authority": digest(pending["authority_sources"]),
                        "delivery_input": digest(journal), "permit": digest(permit),
                        candidate_exports.GENERATOR: candidate_exports.CONTRACT})
                original = self.store.get(rid, "candidate/readme", {})
                if not original.get("request"):
                    raise StateConflict("Delivery repair lost its original final review context")
                request = {**original["request"], "task": {"id": "delivery", "allowed_paths": scopes,
                    "description": "Repair the recorded delivery failure while retaining accepted behaviour and target changes"},
                    "feedback": feedback, "project": self.engine.contexts.build(Path(parent.source), scopes=scopes),
                    "source_history": SourceHistory(self.engine).collect(rid, Path(parent.source), scopes),
                    "execution_contract": ExecutionContract(task_id="delivery", origin_id="delivery", allowed_paths=scopes,
                        plan_revision=self.store.get(rid, "plan_revision/current", {}).get("revision", 1)).model_dump()}
                method = self.store.get(rid, "repair/method/" + permit_key)
                if method:
                    request["repair_assessment"] = method
                repair = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "reserved",
                    "spec": spec.model_dump(), "base": journal["incoming"], "baseline_hash": tree_hash(target),
                    "integration": str(target), "parent": parent.model_dump(), **({"merge": merge} if merge else {}),
                    "request": request, "authority_sources": pending["authority_sources"],
                    "final_context": original["request"],
                    "origin_state": pending["origin_state"], "research": pending["research"],
                    "previous_verification_binding": journal["candidate_binding"], "permit": permit_key,
                    "permit_record": permit, "reserved_budget": reserved, "documentation_base": self.store.get(rid, "readme"),
                    "review_operation": f"reintegration-review/{journal['reintegrations']}/repair/{reserved['round']}"}
                pending = {**pending, "repair": repair_key}
                self.store.checkpoints(rid, {key: pending, repair_key: repair, "rounds/delivery": reserved})
        repair_key = pending["repair"]
        repair = self.store.get(rid, repair_key, {})
        if repair.get("scope_successor"):
            from .candidate_delivery_successor import execute
            return await execute(self, rid, journal, key, pending, repair_key, repair, plan)
        if (repair.get("parent") != parent.model_dump() or repair.get("merge") != merge
                or repair.get("spec", {}).get("allowed_paths") != scopes
                or self.store.get(rid, "rounds/delivery") != repair.get("reserved_budget")):
            raise StateConflict("Delivery repair source, scope or cumulative budget changed")
        if repair.get("phase") == "rejected" and repair.get("scope_refusal"):
            from .candidate_delivery_refusal import authorize_successor
            authorization, authorized = await authorize_successor(self, rid, repair_key, repair)
            from .candidate_delivery_successor import reserve
            successor_key, successor = reserve(self, rid, key, pending, repair_key, repair, authorization, authorized)
            from .candidate_delivery_successor import execute
            return await execute(self, rid, journal, key, self.store.get(rid, key), successor_key, successor, plan)
        permit_key = repair["permit"]
        permit = self.engine.recovery_policy.validate_consumption(rid, permit_key, expected={"repair"})
        if repair.get("phase") == "published":
            expected = {"status": "verified", "commit": repair["commit"],
                "source_hash": repair["publication_binding"]["source_hash"], "evidence": repair_key}
            if self.engine.recovery_policy.completed_outcome(rid, permit_key) != expected:
                raise StateConflict("Published delivery repair lost its exact action completion")
        else:
            self.require_repair_permit(permit, source_hash, scopes, feedback)
            if permit != repair["permit_record"]:
                raise StateConflict("Delivery repair permit changed after author reservation")
        cycle_key = "recovery/cycles/" + permit["cycle_id"]
        guards = {"delivery/journal": journal, key: pending, "rounds/delivery": repair["reserved_budget"],
                  "recovery/delivery-action": permit_key, permit_key: permit, cycle_key: self.store.get(rid, cycle_key)}
        return await CandidateFinal(self.engine, key=repair_key).execute(rid, Path(repair["integration"]), plan,
            {**repair["final_context"], "delivery_repair": {"scope": scopes, "feedback": feedback}},
            parse_intake(self.store.get(rid, "clarify")), self.store.get(rid, "clarify"),
            plan.mode == "verification_only", deliver=False, publication_guards=guards, action_permit=permit_key)

    @staticmethod
    def require_repair_permit(permit, source_hash, scopes, feedback):
        evidence = (permit or {}).get("authority_failure", {}).get("evidence", {})
        if (not permit or permit.get("phase") != "started" or permit.get("owner") != "delivery"
                or permit.get("source_hash") != source_hash or permit.get("plan_hash") != digest(None)
                or evidence.get("allowed_paths") != scopes or any(evidence.get(key) != value for key, value in feedback.items())):
            raise StateConflict("Delivery conflict repair lacks its exact unused source/scope authorization")
