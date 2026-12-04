"""Documentation and final verification on one controller-owned source candidate."""
from contextlib import contextmanager
from pathlib import Path

from . import candidate_exports
from .candidate_workspace import CandidateRef, CandidateSpec, execution_scope, source_identity_scope
from .environment import Environment
from .errors import PolicyViolation
from .faults import StateConflict
from .models import DocumentMetadata, ImplementationMetadata
from .profiles import ProjectProfile
from .review_evidence import ReviewEvidence, consumer_key
from .util import digest
from .workspace import git, tree_hash

KEY = "candidate/readme"


class CandidateFinal:
    checks_gate = "formal_checks"

    def __init__(self, engine, *, key=KEY):
        self.engine, self.store, self.key = engine, engine.store, key
        self.candidates, self.artifacts = engine.authoring.candidates, engine.artifacts
        self.guards = {}

    def require_inputs(self, rid, integration, pending):
        if pending.get("answer_dependencies"):
            from .candidate_final_questions import require_binding
            with self.store.connect() as db:
                require_binding(self.store, db, rid, pending["answer_dependencies"])
        if any(self.store.get(rid, key) != value for key, value in self.guards.items()):
            raise StateConflict("Final candidate's owning operation changed; preserve its source and observations")
        if self.store.get(rid, "verify/candidate") != pending.get("publication_binding", pending.get("previous_verification_binding")):
            raise StateConflict("Final verification ownership changed; preserve both candidate bindings")
        if (self.engine.authority.identity(rid) != pending["authority_sources"]
                or digest(self.store.get(rid, "provider_research")) != pending["research"]
                or self.store.task_origin_state(rid) != pending["origin_state"]):
            raise StateConflict("Final candidate authority, answers, research or task budgets changed")
        if pending.get("candidate"):
            ref = self.candidates.derived_ref(CandidateRef.model_validate(pending["candidate"]))
            handoff = self.candidates.record(ref).get("handoff_receipt")
            if handoff and handoff.get("status") == "completed":
                self.engine.workspaces.handoff_candidate(self.candidates, ref, integration)
                return
        if (git(integration, "rev-parse", "HEAD") != pending["base"]
                or tree_hash(integration) != pending["baseline_hash"]):
            raise StateConflict("Final candidate integration input changed; retain both source versions")

    def static(self, rid, pending, name, path, render):
        step = pending.get("static", {}).get(name)
        if step and step.get("receipt"):
            return self.completed_static(pending, step)
        if step is None:
            ref = CandidateRef.model_validate(pending["candidate"])
            step = {"input": ref.model_dump(), "path": path,
                    "text": self.artifacts.put(render(Path(ref.source)).encode("utf-8"), "controller_source_output")}
            pending["static"] = {**pending.get("static", {}), name: step}
            self.save_pending(rid, pending)
        ref, receipt = self.candidates.derive_text(CandidateRef.model_validate(step["input"]),
            generator=name, version="1", path=path, text=self.artifacts.bytes(step["text"]).decode("utf-8"))
        pending.update(candidate=ref.model_dump(), static={**pending["static"], name: {**step, "receipt": receipt}})
        self.save_pending(rid, pending)
        return ref

    def completed_static(self, pending, step):
        initial = CandidateRef.model_validate(step["input"])
        ref = self.candidates.derived_ref(initial)
        data = self.candidates.record(ref)
        receipt = self.artifacts.json(step["receipt"])
        seal = self.candidates.verify_seal(ref, ref.seal)
        if (step["receipt"] not in data["derivations"] or receipt.get("input_seal") != initial.seal
                or receipt.get("outputs") != [step["path"]]
                or seal.entries.get(step["path"], {}).get("hash") != step["text"]["hash"]):
            raise StateConflict("Final static output lost its exact completed receipt")
        pending["candidate"] = ref.model_dump()
        return ref

    async def prepare(self, rid, integration, plan, context):
        from .engine import Replan
        pending = self.store.get(rid, self.key)
        if pending is None:
            if self.store.get(rid, "readme"):
                raise StateConflict("Published final documentation lost its original candidate journal; do not author again")
            if git(integration, "status", "--porcelain", "--untracked-files=all"):
                raise StateConflict("Final author requires the accepted clean integration baseline")
            profile = ProjectProfile.detect(integration, self.engine.config.load().project_profile)
            generated = ["README.md", "AGENTS.md", *[(root.relative_to(integration) / name).as_posix()
                for root in profile.node_roots for name in ("package-lock.json", "next-env.d.ts")]]
            spec = CandidateSpec.for_run(self.store, run=rid, operation="readme", stage="readme", purpose="documentation",
                generation=self.store.run(rid)["data"].get("replans", 0) + 1,
                allowed_paths=["README.md", "docs", ".env.example"], generated_paths=generated,
                sensitive_paths=self.engine.config.load().sensitive_paths,
                contracts={"authority": digest(self.engine.authority.identity(rid)), "plan": digest(plan.model_dump()),
                           candidate_exports.GENERATOR: candidate_exports.CONTRACT})
            pending = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "reserved",
                "base": git(integration, "rev-parse", "HEAD"), "baseline_hash": tree_hash(integration),
                "spec": spec.model_dump(), "authority_sources": self.engine.authority.identity(rid),
                "research": digest(self.store.get(rid, "provider_research")), "origin_state": self.store.task_origin_state(rid),
                "previous_verification_binding": self.store.get(rid, "verify/candidate"),
                "request": {**context, "project": self.engine.contexts.build(integration)}}
            self.save_pending(rid, pending)
        if (pending.get("output_protocol") != "workspace-files-v1"
                or pending.get("spec", {}).get("contracts", {}).get("plan") != digest(plan.model_dump())):
            raise StateConflict("Final documentation lost its explicit protocol or plan binding")
        self.require_inputs(rid, integration, pending)
        if not pending.get("metadata"):
            outcome = await self.engine.authoring.generate(CandidateSpec.model_validate(pending["spec"]),
                pending["base"], pending["request"],
                **({"parent": CandidateRef.model_validate(pending["parent"]),
                    **({"initialization": pending["merge"]} if pending.get("merge") else {})}
                   if pending.get("parent") else {}))
            pending.update(candidate=outcome.candidate_ref.model_dump(), metadata=outcome.metadata.model_dump(), phase="sealed")
            self.save_pending(rid, pending)
        document = (ImplementationMetadata if pending["spec"]["purpose"] in {"delivery_repair", "final_task_repair", "final_task_recheck"}
                    else DocumentMetadata).model_validate(pending["metadata"])
        if getattr(document, "recovery_request", None):
            self.author_request(rid, pending, document)
        if getattr(document, "questions", None):
            from .candidate_final_questions import continue_answers
            await continue_answers(self, rid, integration, pending, document)
            return await self.prepare(rid, integration, plan, context)
        ref = self.candidates.derived_ref(CandidateRef.model_validate(pending["candidate"]))
        data = self.candidates.record(ref)
        if data.get("acceptance"):
            return pending, ref, self.environment(rid, pending)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            if data["status"] in {"AUTHOR_SEALED", "INITIALIZED"}:
                try:
                    self.candidates.precheck(ref)
                except PolicyViolation as exc:
                    if pending["spec"]["purpose"] == "delivery_repair":
                        from .candidate_delivery_refusal import retain
                        retain(self, rid, integration, pending, exc)
                        raise StateConflict('Delivery candidate scope refused; retained source requires a new independent decision',
                            phase='runtime', evidence_refs=[self.key + '/scope-refusal']) from exc
                    if pending["spec"]["purpose"] != "documentation":
                        raise
                    pending.update(phase="rejected", precheck_error=str(exc))
                    self.save_pending(rid, pending)
                    raise Replan("readme", str(exc)) from exc
            self.candidates.document(ref, "README.md")
            if not pending.get("environment_completion"):
                ref = self.static(rid, pending, "agent_instructions", "AGENTS.md",
                                  lambda work: self.engine._agent_instruction_text(work, plan))
                ref = self.static(rid, pending, "runtime_instructions", "README.md", self.engine._runtime_instruction_text)
                if self.candidates.record(ref)["status"] == "PRECHECKED":
                    await self.engine.authoring.review_protection(ref, pending["request"])
                self.require_inputs(rid, integration, pending)
                profile = ProjectProfile.detect(Path(ref.source), self.engine.config.load().project_profile)
                if profile.has_frontend and not plan.runtime_prepare:
                    raise Replan("plan", "Frontend delivery requires runtime_prepare commands for the primary workdir")
                ref, environment = await self.prepare_environment(ref, rid, plan, pending["request"],
                    require_current=lambda: self.require_inputs(rid, integration, pending))
                pending.update(candidate=ref.model_dump(), environment_completion=self.environment_receipt(rid, ref))
                self.save_pending(rid, pending)
            environment = self.environment(rid, pending)
            export = pending.get("exports")
            if export is None:
                export = candidate_exports.reserve(self.engine, ref, environment)
                pending["exports"] = export
                self.save_pending(rid, pending)
            proof = self.artifacts.json(export)
            for path, body in sorted(proof["outputs"].items()):
                name = "environment_export/" + path
                step = pending.get("static", {}).get(name)
                if step and step.get("receipt"):
                    ref = self.completed_static(pending, step)
                    continue
                if step is None:
                    step = {"input": ref.model_dump(), "path": path, "text": body}
                    pending["static"] = {**pending.get("static", {}), name: step}
                    self.save_pending(rid, pending)
                ref, receipt = self.candidates.derive_text(CandidateRef.model_validate(step["input"]),
                    generator=candidate_exports.GENERATOR, version=candidate_exports.VERSION,
                    path=path, text=self.artifacts.bytes(body).decode("utf-8"))
                pending.update(candidate=ref.model_dump(), static={**pending["static"], name: {**step, "receipt": receipt}})
                self.save_pending(rid, pending)
            if self.candidates.record(ref)["status"] == "PRECHECKED":
                await self.engine.authoring.review_protection(ref, pending["request"])
        self.require_inputs(rid, integration, pending)
        pending["metadata"] = document.model_copy(update={"output_protocol": "workspace-files-v1",
            "document_refs": [self.candidates.document(ref, "README.md").model_dump()]}).model_dump()
        self.save_pending(rid, pending)
        return pending, ref, environment

    def save_pending(self, rid, pending):
        self.store.checkpoint(rid, self.key, pending)

    async def prepare_environment(self, ref, rid, plan, request, *, require_current):
        return await self.engine._candidate_environment(ref, rid, plan, request, require_current=require_current)

    def environment_receipt(self, rid, ref):
        return self.store.get(rid, "candidate-environment/" + ref.id)

    def environment(self, rid, pending):
        completion = pending["environment_completion"]
        if completion != self.store.get(rid, "candidate-environment/" + pending["candidate"]["id"]):
            raise StateConflict("Final candidate environment completion changed; never reinstall an uncertain outcome")
        raw = completion["environment"]
        environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
        if not self.engine.environments.valid(environment.prefix, environment.fingerprint):
            raise StateConflict("Final candidate installed environment changed")
        return environment

    async def browser(self, rid, ref, preview, environment, *, operation=None):
        from .diagnostics import references
        from .engine import inspect_application
        from .errors import PrototypeBrowserError
        from .preview_command import PORT, preview_argv_template
        from .preview_port_recovery import reserve_after_legacy_refusal
        self.candidates.verify_seal(ref, ref.seal)
        template = list(preview_argv_template(preview.command.argv))
        identity = digest([ref.model_dump(), preview.model_dump(), environment.execution_binding(),
                           self.engine.delivery.application_browser_version()])
        key = "candidate-final-browser/" + ref.id
        output = self.store.root / "visuals" / rid / "implemented" / ref.id
        if operation is not None:
            identity = digest([identity, operation])
            key += "/" + digest(operation)
            output = output / digest(operation)
        saved = self.store.get(rid, key)
        record = {"version": 2, "phase": "started", "identity": identity,
                  "candidate": ref.model_dump(), "preview_argv_template": template}
        if saved is not None and saved.get("phase") == "completed":
            if (saved.get("identity") != identity or saved.get("candidate") != ref.model_dump()
                    or saved.get("version") not in {1, 2}
                    or saved["version"] == 2 and saved.get("preview_argv_template") != template):
                raise StateConflict("Final browser observation is unfinished or changed; preserve it without repeating browser work")
            for artifact in references(saved["results"]):
                self.artifacts.bytes(artifact)
            if saved.get("error"):
                raise PrototypeBrowserError(saved["error"], saved["results"])
            return saved["results"]
        if saved is None:
            self.store.checkpoint(rid, key, record)
        else:
            legacy = {field: record[field] for field in ("phase", "identity", "candidate")}
            if (operation is not None or saved != {"version": 1, **legacy} or template == preview.command.argv
                    or any(PORT in arg for arg in preview.command.argv)):
                raise StateConflict("Final browser observation is unfinished or changed; preserve it without repeating browser work")
            history = reserve_after_legacy_refusal(self.store, rid, key, output, saved, record)
            record["preflight_history"] = history
        error = ""
        try:
            results = await inspect_application(preview, Path(ref.source),
                output, environment,
                self.engine.sandbox, self.store.root)
        except PrototypeBrowserError as exc:
            results, error = exc.results, str(exc)
        results = self.engine._archive_visuals(results)
        self.candidates.verify_seal(ref, ref.seal)
        self.store.checkpoint(rid, key, {**record, "phase": "completed", "results": results, "error": error})
        if error:
            raise PrototypeBrowserError(error, results)
        return results

    async def execute(self, rid, integration, plan, context, result, assessment, verification_only, *,
                      deliver=True, publication_guards=None, action_permit=None):
        self.guards = publication_guards or {}
        pending, ref, environment = await self.prepare(rid, integration, plan, context)
        work = Path(ref.source)
        data = self.candidates.record(ref)
        if not data.get("acceptance"):
            from .candidate_final_recovery import recheck_permit, start_recheck
            commands = self.engine._candidate_checks(plan, work)
            binding = self.candidates.execution_binding(ref, commands, environment=environment.execution_binding())
            with execution_scope(binding, self.candidates):
                recheck = start_recheck(self.engine, rid, ref, plan)
                candidate_hash = tree_hash(work)
                from .recovery import RecoveryNeeded
                try:
                    await self.implementation_gates(rid, pending, ref, plan, context, environment)
                    final = await self.engine._verify_final(rid, work, plan, context, result, assessment, verification_only,
                        None, candidate_hash, environment, candidate_ref=ref,
                        review_operation=pending.get("review_operation", "final-review"),
                        **({"inspection_episode": data["inspection_owner"]} if data.get("inspection_owner") else {}),
                        **({"defer_task_states": True} if pending["spec"]["purpose"] in {"final_task_repair", "final_task_recheck"} else {}))
                except RecoveryNeeded as exc:
                    self.require_inputs(rid, integration, pending)
                    raise RecoveryNeeded(self.failure_observation(rid, pending, ref, exc.failure)) from exc
                self.require_inputs(rid, integration, pending)
                self.revalidate_implementation(rid, pending, ref, plan, environment)
                if recheck_permit(self.engine, rid, ref, plan) != (
                        {key: recheck[key] for key in ("key", "permit", "failure")} if recheck else None):
                    raise StateConflict("Final recheck permit changed during independent verification")
                episode = {"joint_owner": pending["joint_owner"]} if pending.get("joint_owner") else {}
                checks = self.artifacts.put({"binding": binding.model_dump(), "checks": final["checks"], **episode}, "candidate_formal_checks")
                review = self.artifacts.put({**self.store.get(rid, "invocation/" + pending.get("review_operation", "final-review")), **episode},
                                            "candidate_final_review")
                self.candidates.retain_gate(ref, self.checks_gate, [checks], passed=True)
                self.candidates.retain_gate(ref, "final_review", [review], passed=True)
                pending["final"] = final
                if recheck:
                    pending["final_recheck"] = recheck
                self.save_pending(rid, pending)
                self.candidates.accept(ref, pending["metadata"])
        elif not pending.get("final"):
            raise StateConflict("Accepted final candidate lost its independently verified consumer result")
        self.require_inputs(rid, integration, pending)
        commit = self.engine.workspaces.accept_candidate(self.candidates, ref,
            self.candidates.record(ref)["acceptance"], "aa2: verified delivery candidate")
        self.engine.workspaces.handoff_candidate(self.candidates, ref, integration)
        self.require_inputs(rid, integration, pending)
        final = pending["final"]
        current = self.candidates.record(ref)
        guards = {self.key: pending, "workspace-candidate/" + ref.id: current,
            "candidate-environment/" + ref.id: pending["environment_completion"],
            "candidate-environment-exports/" + ref.id: pending["exports"],
            "provider_research": self.store.get(rid, "provider_research"),
            "verify/identity": final["verification_identity"], "verify/checks": final["checks"],
            "verify/visuals": final["visual_checkpoint"], "automation/final-round": final["observation_round"],
            "verify/candidate": pending.get("publication_binding", pending.get("previous_verification_binding"))}
        guards.update(publication_guards or {})
        guards.update(self.consumer_guards(rid, pending))
        answer_rows = [value["question"] for value in pending.get("answer_dependencies", []) if value["actor"] == "human"]
        guards.update({value["key"]: value["receipt"] for value in pending.get("answer_dependencies", []) if value["actor"] == "agent"})
        policy = self.engine.workspaces.checkout_policy(integration, sorted(self.engine.workspaces.entries(commit)))
        delivery_binding = {"version": 1, "candidate": ref.model_dump(), "acceptance": current["acceptance"],
            "commit": commit, "source_hash": final["checks"][0]["source_hash"], "handoff": current["handoff_receipt"]}
        action_outcome = {"status": "verified", "commit": commit, "source_hash": delivery_binding["source_hash"], "evidence": self.key}
        action_updates = self.engine.recovery_policy.completion_updates(rid, action_permit, action_outcome)
        if pending.get("final_recheck"):
            from .candidate_final_recovery import completion
            recheck_outcome = {"status": "verified", "observation": ["final", final["observation_round"]],
                               "evidence": "verify/checks"}
            recheck_guards, recheck_updates = completion(self.engine, rid, pending["final_recheck"], recheck_outcome)
            guards.update(recheck_guards)
            action_updates.update(recheck_updates)
        documentation = pending["metadata"]
        if pending["spec"]["purpose"] in {"delivery_repair", "final_task_repair", "final_task_recheck"}:
            # Retain the implementation proposal separately; document consumers
            # receive the original document metadata with its verified new view.
            documentation = DocumentMetadata.model_validate(pending["documentation_base"]).model_copy(
                update={"document_refs": pending["metadata"]["document_refs"]}).model_dump()
        ReviewEvidence(self.store).complete(rid, consumer_key(), final["checks"], guards=guards,
            authority_sources=pending["authority_sources"], source_candidate=ref.model_dump(), updates={
                self.key: {**pending, "phase": "published", "commit": commit, "publication_binding": delivery_binding},
                "readme": documentation,
                "verify/review": final["review"], "verify/review_identity": final["review_identity"],
                "verify/checkout_policy": policy, "verify/candidate": delivery_binding,
                **action_updates, **self.consumer_updates(rid, pending, ref, commit, delivery_binding)},
            origin_state=pending["origin_state"], **({"question_guards": answer_rows} if answer_rows else {}))
        self.engine._final_progress(rid, plan, final["observation_round"], frontend=result.frontend,
                                   visuals=final["visuals"], approved=True)
        self.engine._task_approval_context(rid, integration, context)
        self.store.update(rid, external_dependencies=bool(context.get("provider_research", {}).get("sources")))
        if not deliver:
            return {"identity_version": 3, "candidate": commit,
                "candidate_tree": self.candidates.record(ref)["commit_intent"]["tree"], "work": str(integration),
                "source_hash": tree_hash(integration), "validation": final["verification_identity"],
                "candidate_binding": delivery_binding, "environment": {"prefix": str(environment.prefix),
                    "fingerprint": environment.fingerprint, "resolution": environment.resolution}}
        return await self.engine.delivery.finish(rid, candidate=commit, work=integration, environment=environment, plan=plan,
            outcome="NO_CHANGES" if verification_only else "DELIVERED", candidate_binding=delivery_binding)

    async def implementation_gates(self, rid, pending, ref, plan, context, environment):
        """Joint repair supplies task observations before the existing final gate."""

    def author_request(self, rid, pending, document):
        raise StateConflict("Delivery author requested recovery; preserve its edited source and proposal for the existing recovery owner")

    def failure_observation(self, rid, pending, ref, failure):
        from .candidate_final_recovery import retain
        return retain(self.engine, rid, self.key, pending, ref, failure)

    def consumer_updates(self, rid, pending, ref, commit, binding):
        return {}

    def consumer_guards(self, rid, pending):
        return {}

    def revalidate_implementation(self, rid, pending, ref, plan, environment):
        """Joint consumers recheck their reviewed evidence after final commands."""


@contextmanager
def verification_source(engine, rid, journal):
    """Reassess checks on their original source; the checkout has a separate hash."""
    binding = journal["candidate_binding"]
    if (binding.get("version") != 1 or binding != engine.store.get(rid, "verify/candidate")
            or binding.get("commit") != journal["candidate"]):
        raise StateConflict("Delivery candidate lost its exact source-to-checkout binding")
    ref = CandidateRef.model_validate(binding["candidate"])
    candidates = engine.authoring.candidates
    data = candidates.execution_state(ref)
    if (ref.run != rid or data.get("status") != "INTEGRATED" or data.get("commit") != binding["commit"]
            or data.get("acceptance") != binding["acceptance"] or data.get("handoff_receipt") != binding["handoff"]
            or binding["handoff"].get("target") != journal["work"]):
        raise StateConflict("Delivery handoff differs from its independently accepted candidate")
    seal = candidates.verify_seal(ref, ref.seal)
    engine.workspaces.verify_stage_checkout(Path(journal["work"]), binding["handoff"], seal)
    completion = engine.store.get(rid, "candidate-environment/" + ref.id, {})
    raw = completion.get("environment", {})
    if (completion.get("status") != "completed"
            or {key: raw.get(key) for key in journal["environment"]} != journal["environment"]):
        raise StateConflict("Delivery environment differs from the completed candidate preparation")
    environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
    execution = candidates.execution_binding(ref, [], environment=environment.execution_binding())
    with execution_scope(execution, candidates):
        if tree_hash(Path(ref.source)) != binding["source_hash"]:
            raise StateConflict("Delivery check source identity changed")
        yield Path(ref.source), environment
