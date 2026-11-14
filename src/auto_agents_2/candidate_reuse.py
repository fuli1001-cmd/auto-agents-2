"""No-author verification of an accepted baseline on this run's own candidate."""
from pathlib import Path

from .candidate_final import CandidateFinal
from .candidate_workspace import CandidateRef, CandidateSpec, execution_scope
from .faults import StateConflict
from .models import DocumentMetadata
from .profiles import ProjectProfile
from .review_evidence import ReviewEvidence, consumer_key
from .util import digest
from .workspace import git, tree_hash

KEY = "candidate/readme"


class CandidateReuse:
    def __init__(self, engine, *, key=KEY):
        self.engine, self.store, self.candidates = engine, engine.store, engine.authoring.candidates
        self.key = key

    def inputs(self, rid, source_run, evidence_run):
        return {"source_run": source_run, "coverage_evidence": evidence_run,
            "source_receipt": digest(self.store.get(source_run, "delivery/receipt")) if source_run else None,
            "capture": digest(self.store.get(rid, "capture")), "coverage": digest(self.store.get(rid, "clarify"))}

    def require_inputs(self, rid, integration, pending):
        if pending.get("delivery_input"):
            from .candidate_delivery import CandidateDelivery
            CandidateDelivery(self.engine).require_inputs(rid, pending["delivery_input"], pending)
            if pending["spec"]["purpose"] != "delivery_recheck" or self.store.get(rid, "plan") is not None:
                raise StateConflict("No-plan delivery inspection cannot consume another operation or contract")
        else:
            original = pending["input"]
            if original != self.inputs(rid, original["source_run"], original["coverage_evidence"]):
                raise StateConflict("No-changes verification inputs changed")
        if pending["spec"]["contracts"]["plan"] != digest(self.store.get(rid, "plan")):
            raise StateConflict("No-changes verification input or inherited contract changed")
        CandidateFinal(self.engine).require_inputs(rid, integration, pending)

    async def execute(self, rid, integration, plan, approval, source_run, evidence_run, inherited):
        pending = self.store.get(rid, self.key)
        if pending is None:
            with self.store.connect() as db:
                retained = self.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
            if any(row.get("spec", {}).get("purpose") == "reuse_verification" for _, row in retained):
                raise StateConflict("No-changes candidate lost its owning consumer journal; no replacement allocated")
            if git(integration, "status", "--porcelain", "--untracked-files=all"):
                raise StateConflict("No-changes verification requires its clean accepted integration input")
            profile = ProjectProfile.detect(integration, self.engine.config.load().project_profile)
            inputs = self.inputs(rid, source_run, evidence_run)
            spec = CandidateSpec.for_run(self.store, run=rid, operation="no-changes", stage="readme", purpose="reuse_verification",
                generation=1, allowed_paths=[], sensitive_paths=self.engine.config.load().sensitive_paths,
                generated_paths=[(root.relative_to(integration) / name).as_posix()
                                 for root in profile.node_roots for name in ("package-lock.json", "next-env.d.ts")],
                contracts={"reuse_input": digest(inputs), "plan": digest(self.store.get(rid, "plan")),
                           "authority": digest(self.engine.authority.identity(rid))})
            pending = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "reserved", "input": inputs,
                "spec": spec.model_dump(), "base": git(integration, "rev-parse", "HEAD"), "baseline_hash": tree_hash(integration),
                "authority_sources": self.engine.authority.identity(rid), "origin_state": self.store.task_origin_state(rid),
                "research": digest(self.store.get(rid, "provider_research")),
                "previous_verification_binding": self.store.get(rid, "verify/candidate"),
                "request": {**approval, "specification": self.store.get(rid, "clarify"),
                            "provider_research": self.store.get(rid, "provider_research"), "project": self.engine.contexts.build(integration)}}
            self.store.checkpoint(rid, self.key, pending)
        if pending.get("spec", {}).get("purpose") != "reuse_verification":
            raise StateConflict("No-changes continuation belongs to another final candidate owner")
        self.require_inputs(rid, integration, pending)
        if not pending.get("candidate"):
            ref = self.candidates.create(CandidateSpec.model_validate(pending["spec"]), pending["base"])
            if self.candidates.record(ref)["status"] == "PREPARED":
                self.candidates.initialize_baseline_inspection(ref, self.key)
            else:
                self.candidates.require_initialization_observation(ref, self.candidates.record(ref))
            pending.update(candidate=ref.model_dump(), phase="initialized")
            self.store.checkpoint(rid, self.key, pending)
        return await self.verify(rid, integration, plan, approval, evidence_run, inherited, pending)

    async def verify(self, rid, integration, plan, approval, evidence_run, inherited, pending, *, deliver=True):
        self.require_inputs(rid, integration, pending)
        review_operation = pending.get("review_operation", "no-change-review")
        ref = self.candidates.derived_ref(CandidateRef.model_validate(pending["candidate"]))
        data = self.candidates.record(ref)
        work = Path(ref.source)
        commands = self.engine._reuse_commands(rid, work, plan)
        if data["status"] == "INITIALIZED":
            self.candidates.precheck(ref)
        if self.candidates.record(ref)["status"] == "PRECHECKED":
            await self.engine.authoring.review_protection(ref, pending["request"])
        ref, environment = await self.engine._candidate_environment(ref, rid, plan, pending["request"], coverage_commands=commands,
            require_current=lambda: self.require_inputs(rid, integration, pending))
        pending.update(candidate=ref.model_dump(), environment_completion=self.store.get(rid, "candidate-environment/" + ref.id))
        self.store.checkpoint(rid, self.key, pending)
        data = self.candidates.record(ref)
        binding = self.candidates.execution_binding(ref, commands, environment=environment.execution_binding())
        if not data.get("acceptance"):
            from .candidate_final_recovery import recheck_permit, start_recheck
            from .recovery import RecoveryNeeded
            with execution_scope(binding, self.candidates):
                recheck = start_recheck(self.engine, rid, ref, plan)
                try:
                    final = await self.engine._verify_reused_source(rid, work, evidence_run, inherited, plan, approval,
                                                                  environment, candidate_ref=ref, review_operation=review_operation,
                                                                  review_context=pending["request"])
                except RecoveryNeeded as exc:
                    from .candidate_final_recovery import retain
                    self.require_inputs(rid, integration, pending)
                    raise RecoveryNeeded(retain(self.engine, rid, self.key, pending, ref, exc.failure)) from exc
                self.require_inputs(rid, integration, pending)
                if recheck_permit(self.engine, rid, ref, plan) != (
                        {name: recheck[name] for name in ("key", "permit", "failure")} if recheck else None):
                    raise StateConflict("No-changes recheck permit changed during verification")
            checks = self.engine.artifacts.put({"binding": binding.model_dump(), "checks": final["checks"]}, "candidate_formal_checks")
            review = self.engine.artifacts.put(self.store.get(rid, "invocation/" + review_operation), "candidate_final_review")
            self.candidates.retain_gate(ref, "formal_checks", [checks], passed=True)
            self.candidates.retain_gate(ref, "final_review", [review], passed=True)
            pending.update(final=final, metadata=DocumentMetadata(summary="Verified existing implementation", output_protocol="workspace-files-v1").model_dump())
            if recheck:
                pending["final_recheck"] = recheck
            self.store.checkpoint(rid, self.key, pending)
            self.candidates.accept(ref, pending["metadata"])
        elif not pending.get("final"):
            raise StateConflict("Accepted no-changes candidate lost its independent verification result")
        self.require_inputs(rid, integration, pending)
        commit = self.engine.workspaces.accept_candidate(self.candidates, ref, self.candidates.record(ref)["acceptance"],
                                                        "aa2: verify existing implementation")
        self.engine.workspaces.handoff_candidate(self.candidates, ref, integration)
        self.require_inputs(rid, integration, pending)
        current, final = self.candidates.record(ref), pending["final"]
        delivery = {"version": 1, "candidate": ref.model_dump(), "acceptance": current["acceptance"],
                    "commit": commit, "source_hash": final["source_hash"], "handoff": current["handoff_receipt"]}
        research = pending["request"]["provider_research"]
        if digest(research) != pending["research"]:
            raise StateConflict("No-changes publication lost its frozen research input")
        guards = {self.key: pending, self.candidates._key(ref.id): current,
                  "candidate-environment/" + ref.id: pending["environment_completion"],
                  "provider_research": research,
                  "verify/candidate": pending.get("publication_binding", pending.get("previous_verification_binding"))}
        if pending.get("delivery_input"):
            guards["delivery/journal"] = pending["delivery_input"]
        updates = {}
        if pending.get("final_recheck"):
            from .candidate_final_recovery import completion
            more, updates = completion(self.engine, rid, pending["final_recheck"],
                {"status": "verified", "observation": ["final", self.store.get(rid, "automation/final-round", 0)], "evidence": "verify/checks"})
            guards.update(more)
        ReviewEvidence(self.store).complete(rid, consumer_key(), final["checks"], guards=guards,
            authority_sources=pending["authority_sources"], origin_state=pending["origin_state"], source_candidate=ref.model_dump(), updates={
                self.key: {**pending, "phase": "published", "commit": commit, "publication_binding": delivery},
                "readme": pending["metadata"], "verify/candidate": delivery, "verify/identity": final["identity"],
                "verify/checks": final["checks"], "verify/review": final["review"], "verify/visuals": final["visuals"],
                "verify/checkout_policy": self.engine.workspaces.checkout_policy(integration, sorted(self.engine.workspaces.entries(commit))), **updates})
        if not deliver:
            return {"identity_version": 3, "candidate": commit,
                "candidate_tree": current["commit_intent"]["tree"], "work": str(integration),
                "source_hash": tree_hash(integration), "validation": final["identity"],
                "candidate_binding": delivery, "environment": {"prefix": str(environment.prefix),
                    "fingerprint": environment.fingerprint, "resolution": environment.resolution}}
        self.store.update(rid, coverage_evidence=evidence_run, external_dependencies=inherited.get("external_dependencies", False))
        return await self.engine.delivery.finish(rid, candidate=commit, work=integration, environment=environment,
            plan=plan, outcome="NO_CHANGES", candidate_binding=delivery)
