"""Preserve accepted source while validating an advanced delivery target."""
from copy import deepcopy
from pathlib import Path

from . import candidate_exports
from .candidate_final import CandidateFinal
from .candidate_workspace import CandidateRef, CandidateSpec
from .faults import StateConflict
from .models import DocumentMetadata, parse_intake, parse_plan
from .stage_responsibilities import _owned_path
from .util import digest
from .workspace import CandidateGit, git, tree_hash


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
        for path in before.keys() | after.keys():
            if (_owned_path(path) in {"clarify", "design", "prototype"}
                    or path in {"docs/aa2/plan.md", "docs/aa2/provider_research.md"}):
                if before.get(path) != after.get(path):
                    raise StateConflict("Advanced target changed an upstream contract or approved prototype; return to its owner")

    async def reintegrate(self, rid, journal):
        journal = deepcopy(journal)
        if journal.get("phase") != "reintegrating" or journal.get("runtime_failure"):
            raise StateConflict("Candidate runtime repair needs its scoped direct-source continuation; preserve the journal")
        if not journal.get("candidate_binding") or journal["candidate_binding"].get("commit") != journal["candidate"]:
            raise StateConflict("Delivery merge lacks its exact candidate binding")
        plan = parse_plan(journal["plan"])
        if plan != parse_plan(self.store.get(rid, "plan")):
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
            raise StateConflict("Delivery conflict retained in its private index; scoped direct author repair remains required")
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
            spec = CandidateSpec(run=rid, operation=key, stage="readme", purpose="delivery_recheck",
                generation=journal["reintegrations"], allowed_paths=["README.md", "docs", ".env.example"],
                generated_paths=generated, sensitive_paths=self.engine.config.load().sensitive_paths,
                contracts={"plan": digest(plan.model_dump()), "authority": digest(pending["authority_sources"]),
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
        self.require_contract_source(parent, ref)
        self.engine._task_design_context(rid, Path(ref.source))
        self.engine._task_approval_context(rid, Path(ref.source), pending["request"])
        return await CandidateFinal(self.engine, key=key).execute(rid, Path(pending["integration"]), plan,
            dict(pending["request"]), parse_intake(self.store.get(rid, "clarify")), self.store.get(rid, "clarify"),
            plan.mode == "verification_only", deliver=False, publication_guards={"delivery/journal": journal})
