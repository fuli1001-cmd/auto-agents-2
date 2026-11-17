from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .config import ConfigStore
from .environment import Environment
from .errors import AA2Error
from .faults import ResourceBoundary, StateConflict
from .models import parse_plan
from .util import digest, identifier, write_json
from .workspace import git, legacy_tree_hash, tree_hash


class RuntimeVerificationError(AA2Error):
    def __init__(self, evidence):
        self.evidence = {"checks": evidence, "visuals": []} if isinstance(evidence, list) else evidence
        super().__init__("主目录运行检查失败，需要在隔离工作区诊断修复")


@dataclass(frozen=True)
class AdoptedDeliveryJournal:
    """Controller-only result of an already completed original-journal CAS."""
    run: str
    owner: str
    result: dict


class DeliveryCoordinator:
    """Durable publication; no provider transport, dependency installation or GC policy."""

    def __init__(self, store, workspaces, resources, environments, verify, runtime, *, browser_version=None, final_evidence=None):
        self.store, self.workspaces, self.resources = store, workspaces, resources
        self.environments, self.verify, self.runtime = environments, verify, runtime
        self.browser_version = browser_version
        self.final_evidence = final_evidence

    def require_final_evidence(self, rid, journal, *, fresh=False):
        if self.final_evidence is None:
            raise StateConflict("Final delivery evidence validator is unavailable", phase="delivery")
        return self.final_evidence(rid, journal, fresh=fresh)

    def application_browser_version(self):
        version = self.browser_version() if self.browser_version else None
        if not isinstance(version, (str, int)) or not version or isinstance(version, bool):
            raise StateConflict("Application browser checker identity is unavailable", phase="completion")
        return version

    def save(self, rid, journal, phase=None):
        if phase:
            journal["phase"] = phase
        self.store.checkpoint(rid, "delivery/journal", journal)
        self.store.update(rid, stage="deliver", delivery_phase=journal["phase"])

    def clean_target(self, rid, journal):
        from .skill_retention import FIELD, prepare
        receipt = prepare(self.store, rid, journal)
        if receipt is not None:
            if journal.get(FIELD) != receipt:
                if journal.get(FIELD):
                    journal.setdefault("skill_retention_history", []).append(journal[FIELD])
                journal[FIELD] = receipt
                self.save(rid, journal)
            return self.workspaces.clean_target(journal["target"], publication=(rid, journal))
        return self.workspaces.clean_target(journal["target"])

    def _retained_reads(self, journal):
        from contextlib import nullcontext

        from .skill_origin import observe_git
        from .workspace import manifest_observation
        run = (journal.get("candidate_binding") or {}).get("candidate", {}).get("run")
        if journal.get("retained_skill_inputs") or run and self.store.get(run, "skills/policy"):
            return manifest_observation([self.workspaces.project, Path(journal["work"])], observe_git)
        return nullcontext()

    @staticmethod
    def budget_boundary(reason, setting="delivery.max_runtime_retries"):
        return ResourceBoundary(reason, action=f"处理已记录的运行故障，或明确增加 {setting}。",
            condition="控制器核对新的运行输入或增加后的预算；重启和确认不清零历史消耗。", phase="runtime")

    def published_source(self, rid, journal):
        """Keep candidate identity separate from the actual main-directory execution identity."""
        with self._retained_reads(journal):
            return self._published_source(rid, journal)

    def _published_source(self, rid, journal):
        current = tree_hash(self.workspaces.project)
        binding = journal.get("publication_inputs")
        if binding and binding.get("candidate") == journal["candidate"]:
            current = self.workspaces.published_input_hash(journal, binding)
        elif binding and current == journal["source_hash"]:
            # A newly verified candidate now covers every current execution input.
            # The previous candidate's preservation proof is history, not authority.
            journal.setdefault("publication_input_history", []).append(binding)
            journal.pop("publication_inputs")
            journal["runtime_source_hash"] = current
            self.save(rid, journal)
        elif current != journal["source_hash"]:
            baseline = self.store.get(rid, "baseline")
            snapshot = self.store.get(rid, "baseline/source_snapshot")
            initial = self.store.run(rid)["data"].get("project_source_hash") or (snapshot or {}).get("source_hash")
            if not baseline or not initial:
                raise StateConflict("Verified runtime source changed; 主目录源码与验证版本不符，缺少入场输入证明", phase="delivery")
            new_binding = self.workspaces.bind_published_inputs(journal, baseline, initial, snapshot)
            current = self.workspaces.published_input_hash(journal, new_binding)
            if binding:
                journal.setdefault("publication_input_history", []).append(binding)
            journal["publication_inputs"] = new_binding
            journal["runtime_source_hash"] = current
            self.save(rid, journal)
            self.store.event(rid, "delivery.inputs_preserved", {"candidate": journal["candidate"],
                "retained_inputs": len(new_binding["retained_paths"]), "proof": new_binding["proof"]})
        return current

    async def finish(self, rid, *, candidate=None, work=None, environment=None, plan=None, outcome="DELIVERED",
                     candidate_binding=None):
        if self.store.run(rid)["status"] == "SUCCEEDED":
            self.resources.finish_delivery(rid)
            return self.store.run(rid)
        journal = self.store.get(rid, "delivery/journal")
        if not journal:
            run = self.store.run(rid)
            with self._retained_reads({"candidate_binding": candidate_binding, "work": str(work)}):
                initial_hash = tree_hash(work)
            journal = {"identity_version": 2, "phase": "ready", "target": run["data"]["target_branch"],
                       "old": self.store.get(rid, "target_base", ""), "candidate": candidate,
                       "work": str(work), "plan": plan.model_dump() if plan else None,
                       "environment": {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
                                       "resolution": environment.resolution},
                       "outcome": outcome, "reintegrations": 0, "runtime_budget_used": 0,
                       "source_hash": initial_hash, "validation": self.store.get(rid, "verify/identity"),
                       "candidate_tree": git(work, "rev-parse", f"{candidate}^{{tree}}")}
            if candidate_binding is not None:
                journal.update(identity_version=3, candidate_binding=candidate_binding)
            self.save(rid, journal)
        while True:
            with self._retained_reads(journal):
                result = await self._advance(rid, journal)
            if result is not None:
                return result
            journal = self.store.get(rid, "delivery/journal")

    async def _advance(self, rid, journal):
        project = self.workspaces.project
        saved_environment = journal["environment"]
        prefix = Path(saved_environment["prefix"])
        version = journal.get("identity_version")
        if version not in {None, 1, 2, 3} or version == 3 and not journal.get("candidate_binding"):
            raise StateConflict("Unknown or unbound delivery source identity; preserve its journal")
        if (version == 3 and prefix.is_relative_to(self.store.root / "environments")
                and not self.environments.valid(prefix, saved_environment["fingerprint"])):
            raise StateConflict("Accepted candidate environment changed; reconcile it without a legacy reinstall")
        if journal["phase"] == "completion_pending":
            return self.complete_pending(rid, journal)
        if journal["phase"] == "runtime_blocked":
            limit = ConfigStore(project).load().delivery.max_runtime_retries + 1
            if (limit <= journal["blocked_limit"]
                    and self.runtime_identity(journal) == journal["blocked_inputs"]):
                raise self.budget_boundary("同一运行输入已重复失败；处理故障或明确增加 delivery.max_runtime_retries 后继续")
            journal.pop("runtime_attempt_id", None)
            self.save(rid, journal, "runtime")
        if (journal.get("identity_version") == 2 and journal["phase"] in {"ready", "published", "runtime"}
                and prefix.is_relative_to(self.store.root / "environments")
                and not self.environments.valid(prefix, saved_environment["fingerprint"])):
            if tree_hash(Path(journal["work"])) != journal["source_hash"]:
                raise StateConflict("Candidate changed while its environment was unavailable; preserving recovery data")
            was_published = journal["phase"] in {"published", "runtime"}
            old_candidate = journal["candidate"]
            if was_published and self.workspaces.head(journal["target"]) != old_candidate:
                raise StateConflict("Target advanced after publication; preserving user commits")
            self.store.checkpoint(rid, "delivery/environment-recovery", dict(journal))
            journal["incoming"] = old_candidate
            journal.update(await self.verify(rid, journal))
            if was_published:
                journal["old"] = old_candidate
                journal["phase"] = "published" if journal["candidate"] == old_candidate else "ready"
            self.save(rid, journal)
        if journal.get("identity_version") in {None, 1} and journal["phase"] != "publishing":
            await self.upgrade_legacy(rid, journal)
        if journal["phase"] == "repairing_runtime" and "runtime_budget_used" not in journal:
            journal["runtime_budget_used"] = ConfigStore(project).load().delivery.max_runtime_retries + 1
            journal["legacy_runtime_budget_unknown"] = True
            self.save(rid, journal)
            raise self.budget_boundary("旧交付运行预算无法核实；已保留现场，明确增加 delivery.max_runtime_retries 后续跑")
        if journal["phase"] == "repairing_runtime":
            if journal["runtime_budget_used"] >= ConfigStore(project).load().delivery.max_runtime_retries + 1:
                raise self.budget_boundary("主目录运行重试预算已耗尽；明确增加 delivery.max_runtime_retries 后继续")
            self.clean_target(rid, journal)
            if self.workspaces.head(journal["target"]) != journal["old"]:
                raise StateConflict("运行修复期间目标分支变化，请先人工核对")
            result = await self.verify(rid, journal)
            journal.update(result)
            journal.pop("runtime_failure", None)
            self.save(rid, journal, "ready")
        if journal["phase"] in {"ready", "reintegrating"}:
            self.clean_target(rid, journal)
            current = self.workspaces.head(journal["target"])
            if current != journal["old"] or journal["phase"] == "reintegrating":
                if journal["phase"] != "reintegrating":
                    limit = ConfigStore(project).load().delivery.max_reintegrations
                    if journal["reintegrations"] >= limit:
                        raise self.budget_boundary("目标分支再次变化，自动重集成预算已耗尽；请稳定目标分支并明确增加 delivery.max_reintegrations 后继续，重启不会清零计数", "delivery.max_reintegrations")
                    if not current:
                        raise StateConflict("目标分支被删除，请恢复后继续")
                    journal.update(reintegrations=journal["reintegrations"] + 1, incoming=current)
                    self.save(rid, journal, "reintegrating")
                result = await self.verify(rid, journal)
                if isinstance(result, AdoptedDeliveryJournal):
                    if (result.run != rid or result.result.get("journal", {}).get("phase") != "ready"
                            or self.store.get(rid, result.owner + "/final-adoption/result") != result.result
                            or self.store.get(rid, "delivery/journal") != result.result["journal"]):
                        raise StateConflict("Adopted delivery journal changed before coordinator consumption")
                    # The owner already published this exact journal atomically.
                    # Do not overwrite a concurrent value with our old local copy.
                    return None
                journal.update(result, old=journal["incoming"])
                self.save(rid, journal, "ready")
                # Check again after potentially slow verification; bounded across restarts.
                return None
            if (tree_hash(Path(journal["work"])) != journal["source_hash"]
                    or git(Path(journal["work"]), "rev-parse", "HEAD") != journal["candidate"]
                    or git(Path(journal["work"]), "diff", "--name-only", "HEAD")):
                raise StateConflict("已验证候选工作区发生变化，不能发布")
            # Every new publication consumes the full final observation, including
            # a new candidate after a previous publication or a target-advance race.
            self.require_final_evidence(rid, journal, fresh=True)
            from .skill_origin import observe_git
            observation = {"git_observer": observe_git} if journal.get("retained_skill_inputs") else {}
            policy = self.workspaces.checkout_policy(Path(journal["work"]), sorted(self.workspaces.entries(journal["candidate"])), **observation)
            expected = self.store.get(rid, "verify/checkout_policy")
            if expected is not None and policy != expected:
                raise StateConflict("Publication conversion policy changed after verification")
            journal["checkout_policy"] = policy
            journal["manifest"] = self.workspaces.publication_manifest(journal["old"], journal["candidate"], Path(journal["work"]), **observation)
            self.workspaces.check_publication_paths(journal["manifest"], **observation)
            journal["index_before"] = (observe_git if observation else git)(project, "write-tree")
            journal["publication_started"] = True
            self.save(rid, journal, "publishing")
            try:
                self.workspaces.publish(journal["target"], journal["old"], journal["candidate"],
                    **({"publication": (rid, journal)} if journal.get("retained_skill_inputs") else {}))
                # Git may leave canonical-equal files untouched after an attribute change.
                self.workspaces.recover_publication(journal)
            except AA2Error:
                # A clean external commit won the race before Git touched our candidate.
                current = self.workspaces.head(journal["target"])
                if current != journal["old"] and not self.workspaces.is_ancestor(journal["candidate"], current):
                    self.clean_target(rid, journal)
                    self.save(rid, journal, "ready")
                    return None
                raise
            self.save(rid, journal, "published")
        elif journal["phase"] == "publishing":
            self.workspaces.recover_publication(journal)
            self.save(rid, journal, "published")
        if journal["phase"] in {"published", "runtime"}:
            if journal.get("identity_version") in {None, 1}:
                await self.upgrade_legacy(rid, journal)
                if journal["phase"] == "ready":
                    return None
            self.require_final_evidence(rid, journal)
            self.clean_target(rid, journal)
            if self.workspaces.head(journal["target"]) != journal["candidate"]:
                raise StateConflict("发布后的目标提交发生变化；保留用户提交，需人工核对后继续完成环境交接")
            runtime_source = self.published_source(rid, journal)
            limit = ConfigStore(project).load().delivery.max_runtime_retries + 1
            if "runtime_budget_used" not in journal:
                uncertain = journal["phase"] == "runtime" or bool(self.store.get(rid, "delivery/runtime_repaired"))
                journal["runtime_budget_used"] = limit if uncertain else 0
                journal["legacy_runtime_budget_unknown"] = uncertain
                self.save(rid, journal)
            if journal["phase"] != "runtime" or not journal.get("runtime_attempt_id"):
                if journal["runtime_budget_used"] >= limit:
                    raise self.budget_boundary("主目录运行重试预算已耗尽或旧预算无法核实；保留交付现场，明确增加 delivery.max_runtime_retries 可授予有限额外尝试")
                journal["runtime_budget_used"] += 1
                journal["runtime_attempt_id"] = identifier("runtime")
                journal["runtime_source_hash"] = runtime_source
                self.save(rid, journal, "runtime")
            env = Environment(Path(journal["environment"]["prefix"]), journal["environment"]["fingerprint"],
                          journal["environment"].get("resolution", {}))
            plan = journal["plan"] or {}
            commands = plan.get("runtime_prepare", []) + plan.get("runtime_probes", [])
            if plan.get("preview"):
                commands.append(plan["preview"]["command"])
            await self.environments.prepare_delivery(env, [c.get("cwd", ".") for c in commands])
            try:
                evidence = await self.runtime(rid, journal, env)
            except RuntimeVerificationError as exc:
                # Repair source only in the retained isolated checkout, then reverify and FF again.
                # Exclude capture timing, log addresses and changing diagnostic prose.
                rows = exc.evidence.get("checks", [])
                failure = [{k: row.get(k) for k in ("argv", "cwd", "exit_code", "process_exit_code", "failure_reasons",
                    "test_ids", "passed_test_ids", "report_status", "input_hash")} for row in rows]
                visuals = [{k: row.get(k) for k in ("route", "viewport", "status", "actions", "failed_action")}
                           for row in exc.evidence.get("visuals", [])]
                identity = digest([journal["candidate"], self.runtime_identity(journal), failure, visuals])
                repeated = identity in journal.get("runtime_failed_inputs", [])
                journal.setdefault("runtime_failed_inputs", []).append(identity)
                journal.setdefault("runtime_failures", []).append({"attempt": journal["runtime_attempt_id"],
                    "identity": identity, "evidence": exc.evidence})
                journal.update(runtime_failure=exc.evidence, old=journal["candidate"], incoming=journal["candidate"])
                if repeated:
                    journal.update(blocked_inputs=self.runtime_identity(journal), blocked_limit=limit)
                self.save(rid, journal, "runtime_blocked" if repeated else "repairing_runtime")
                if repeated:
                    raise self.budget_boundary("同一候选和运行输入重复失败，停止自动交付并保留证据") from exc
                return None
            self.clean_target(rid, journal)
            if (self.workspaces.head(journal["target"]) != journal["candidate"]
                    or self.published_source(rid, journal) != journal.get("runtime_source_hash", journal["source_hash"])):
                raise StateConflict("运行环境准备期间源码或目标提交发生变化，保留现场")
            journal.update(completion_evidence=evidence, completion_inputs=self.runtime_identity(journal))
            self.save(rid, journal, "completion_pending")
            return self.complete_pending(rid, journal)
        self.resources.finish_delivery(rid)
        return self.store.run(rid)

    def runtime_identity(self, journal):
        with self._retained_reads(journal):
            return self._runtime_identity(journal)

    def _runtime_identity(self, journal):
        from .builds import generated_entry, runtime_commands, verification_commands
        from .evidence import input_identity, runtime_configuration
        from .util import contained
        project = self.workspaces.project
        env = Environment(Path(journal["environment"]["prefix"]), journal["environment"]["fingerprint"],
                          journal["environment"].get("resolution", {}))
        plan = parse_plan(journal["plan"]) if journal.get("plan") else None
        commands = runtime_commands(plan, project, env)
        if plan and plan.preview:
            commands = verification_commands([*commands, plan.preview.command], project)
        integrity = self.environments.integrity(env.prefix) if env.prefix.is_relative_to(self.store.root / "environments") else None
        inputs = [tree_hash(project), journal["environment"], integrity, plan.preview.model_dump() if plan and plan.preview else None,
            [(c.model_dump(), input_identity(project, c), runtime_configuration(project, c, env),
              [(p, generated_entry(contained(project, p), project)) for p in c.outputs]) for c in commands]]
        if plan and plan.preview:
            inputs.append({"application_browser_version": self.application_browser_version()})
        from .review_authority import VERSION
        inputs.append({"review_authority_version": VERSION})
        return digest(inputs)

    def complete_pending(self, rid, journal):
        with self._retained_reads(journal):
            return self._complete_pending(rid, journal)

    def _complete_pending(self, rid, journal):
        from .artifacts import ArtifactStore
        from .builds import runtime_commands
        from .evidence import reusable
        from .models import CheckResult
        self.clean_target(rid, journal)
        prefix = Path(journal["environment"]["prefix"])
        if (self.workspaces.head(journal["target"]) != journal["candidate"]
                or self.published_source(rid, journal) != journal.get("runtime_source_hash", journal["source_hash"])):
            raise StateConflict("Verified runtime source changed before completion; pending evidence retained", phase="completion")
        if (self.runtime_identity(journal) != journal["completion_inputs"]
                or prefix.is_relative_to(self.store.root / "environments")
                and not self.environments.valid(prefix, journal["environment"]["fingerprint"])):
            self._invalidate_completion(rid, journal, {"code": "runtime_inputs_changed", "category": "evidence"})
            return None
        evidence = journal["completion_evidence"]
        artifacts = ArtifactStore(self.store.root)
        rows = [CheckResult.model_validate(row) for row in evidence.get("checks", [])]
        env = Environment(prefix, journal["environment"]["fingerprint"], journal["environment"].get("resolution", {}))
        plan = parse_plan(journal["plan"]) if journal["plan"] else None
        if plan and plan.preview and evidence.get("browser_version") != self.application_browser_version():
            self._invalidate_completion(rid, journal, {"code": "application_browser_version_changed", "category": "evidence"})
            return None
        assessment = reusable(runtime_commands(plan, self.workspaces.project, env), rows,
                              self.workspaces.project, env, artifacts)
        if not assessment.allowed:
            if any(issue.category == "state_conflict" for issue in assessment.issues):
                raise StateConflict("Pending runtime evidence source changed", phase="completion")
            self._invalidate_completion(rid, journal, assessment.record())
            return None
        final = self.require_final_evidence(rid, journal)
        receipt = journal.get("completion_receipt")
        if receipt is None:
            receipt = {"version": 1, "run_id": rid, "target": journal["target"], "candidate": journal["candidate"],
                       "tree": journal["candidate_tree"], "source_hash": journal["source_hash"],
                       "validation": journal["validation"], "outcome": journal["outcome"],
                       "reintegrations": journal["reintegrations"], "runtime_budget_used": journal["runtime_budget_used"],
                       "runtime": {**journal["environment"], "resources": [str(prefix)]
                           if prefix.is_relative_to(self.store.root / "environments") else [], "evidence": evidence},
                       "tokens": self.store.usage_summary(rid), "evidence": self.store.delivery_evidence(rid)}
            if journal.get("publication_inputs"):
                receipt.update(publication_inputs=journal["publication_inputs"],
                               runtime_source_hash=journal["runtime_source_hash"])
            receipt["owned_refs"] = dict(line.split(" ", 1) for line in git(self.workspaces.project, "for-each-ref",
                "--format=%(refname) %(objectname)", f"refs/aa2/{rid}/").splitlines())
            receipt["digest"] = digest(receipt)
            journal["completion_receipt"] = receipt
            self.save(rid, journal)
        if digest({k: v for k, v in receipt.items() if k != "digest"}) != receipt["digest"]:
            raise StateConflict("Pending delivery receipt integrity mismatch")
        if any(receipt["evidence"].get(key) != value for key, value in final.items()):
            raise StateConflict("Pending receipt no longer matches its final evidence", phase="completion")
        # Only the current final and runtime observations are required here.
        # Historical failed observations are retained history, not fresh gates.
        with ExitStack() as readers:
            try:
                readers.enter_context(artifacts.reading({"runtime": receipt["runtime"]["evidence"], "final": final}, rid))
            except (OSError, ValueError) as exc:
                raise StateConflict("Required delivery artifacts changed before completion", phase="completion",
                                    evidence_refs=tuple(final)) from exc
            write_json(self.store.root / "runtime.json", receipt["runtime"])
            self.store.complete_delivery(rid, receipt)
        self.resources.finish_delivery(rid)
        return self.store.run(rid)

    def _invalidate_completion(self, rid, journal, assessment):
        """Retain successful old evidence; a fresh probe consumes the existing runtime budget."""
        previous = {key: journal[key] for key in ("completion_evidence", "completion_inputs", "completion_receipt") if key in journal}
        previous["assessment"] = assessment
        journal.setdefault("completion_history", []).append(previous)
        for key in ("completion_evidence", "completion_inputs", "completion_receipt"):
            journal.pop(key, None)
        journal.pop("runtime_attempt_id", None)
        self.save(rid, journal, "runtime")
        self.store.event(rid, "evidence.invalidated", {"phase": "completion", **assessment})

    async def upgrade_legacy(self, rid, journal):
        """Interpret legacy side effects first; append v2 proof without rewriting history."""
        if journal.get("identity_version") not in {None, 1} or journal.get("candidate_binding"):
            raise StateConflict("Candidate delivery cannot be reinterpreted as a historical publication")
        published = journal["phase"] in {"published", "runtime"}
        source = self.workspaces.project if published else Path(journal["work"])
        if (journal["source_hash"] not in {legacy_tree_hash(source), tree_hash(source)}
                or git(source, "rev-parse", "HEAD") != journal["candidate"]):
            raise StateConflict("Legacy delivery cannot be reconstructed safely; preserving user and recovery data")
        self.store.checkpoint(rid, "delivery/legacy-journal", dict(journal))
        original = journal["candidate"]
        journal.setdefault("incoming", original)
        result = await self.verify(rid, journal)
        journal.update(result, identity_version=2)
        if published:
            journal["old"] = original
            journal["phase"] = "published" if result["candidate"] == original else "ready"
        self.save(rid, journal)
