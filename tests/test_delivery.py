import asyncio
import json
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.config import Cleanup, ConfigStore
from auto_agents_2.errors import AA2Error
from auto_agents_2.resources import ResourceManager
from auto_agents_2.store import Store
from auto_agents_2.util import digest
from auto_agents_2.workspace import WorkspaceManager, git


def commit(project, message="user commit"):
    git(project, "add", "-A")
    git(project, "-c", "user.name=User", "-c", "user.email=user@example.test", "commit", "-m", message)
    return git(project, "rev-parse", "HEAD")


def fixture(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    requirements = tmp_path / "requirements.md"
    requirements.write_text("Addition")
    return project, requirements


def pause_at_boundary(workflow, expected):
    async def pause(question):
        assert expected in question["prompt"]
        assert "继续条件" in question["prompt"]
        return "n"
    workflow.question_handler = pause


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["main", "master", "release"])
async def test_delivers_root_and_reuses_target_without_run_branches(tmp_path, branch):
    project, requirements = fixture(tmp_path)
    workflow = engine(project, CodingAgent())
    (project / "existing.txt").write_text("keep")
    commit(project)
    if branch != "main":
        git(project, "branch", "-m", branch)
    run = await workflow.start(str(requirements))
    assert run["data"]["branch"] == branch
    assert git(project, "rev-parse", "HEAD") == run["data"]["delivery_commit"]
    assert (project / "calc.py").exists()
    assert (project / "existing.txt").read_text() == "keep"
    assert not git(project, "status", "--porcelain")
    assert not git(project, "for-each-ref", "refs/heads/aa2")
    retained = workflow.store.get(run["id"], "candidate-lifecycle-retention")
    refs = dict(line.split(" ", 1) for line in git(project, "for-each-ref",
        "--format=%(refname) %(objectname)", "refs/aa2").splitlines())
    assert refs == retained["owned_refs"]
    assert retained["delivery_receipt"] == workflow.store.get(run["id"], "delivery/receipt")["digest"]
    assert all(name.startswith(f"refs/aa2/{run['id']}/") for name in refs)
    assert not run["data"]["cleanup_pending"]
    head = git(project, "rev-parse", "HEAD")
    calls = len(workflow.agent.calls)
    second = await workflow.start(str(requirements))
    assert second["data"]["outcome"] == "NO_CHANGES"
    assert git(project, "rev-parse", "HEAD") == head
    assert [stage for stage, _ in workflow.agent.calls[calls:]] == ["verify"]
    assert (project / ".aa2/runtime.sh").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["unstaged", "staged", "untracked"])
async def test_dirty_user_work_is_not_captured(tmp_path, kind):
    project, requirements = fixture(tmp_path)
    workflow = engine(project, CodingAgent())
    (project / "user.txt").write_text("original")
    original = commit(project)
    path = project / ("other.txt" if kind == "untracked" else "user.txt")
    path.write_text("private edits")
    if kind == "staged":
        git(project, "add", "user.txt")
    status = git(project, "status", "--porcelain")
    pause_at_boundary(workflow, "未提交")
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(requirements))
    assert git(project, "rev-parse", "HEAD") == original
    assert git(project, "status", "--porcelain") == status
    assert path.read_text() == "private edits"
    assert workflow.agent.calls == []


@pytest.mark.asyncio
async def test_ignored_collision_never_overwritten(tmp_path):
    project, requirements = fixture(tmp_path)
    workflow = engine(project, CodingAgent())
    (project / ".gitignore").write_text("calc.py\n")
    commit(project)
    (project / "calc.py").write_text("ignored user file")
    pause_at_boundary(workflow, "发布路径与基线不符")
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(requirements))
    assert (project / "calc.py").read_text() == "ignored user file"
    run = Store(project).current()
    assert run["status"] == "PAUSED"
    task = workflow.store.get(run["id"], "develop/task/T1")
    assert task["phase"] == "accepted" and all(row["exit_code"] == 0 for row in task["checks"])
    assert "return a + b" in git(project, "show", task["commit"] + ":calc.py")
    assert not workflow.store.get(run["id"], "delivery/journal").get("publication_started")


def test_tracked_excluded_files_survive_checkpoint(tmp_path):
    project, _ = fixture(tmp_path)
    ConfigStore(project).initialize()
    manager = WorkspaceManager(project)
    manager.initialize()
    (project / ".env").write_text("USER_SECRET=preserved")
    (project / "app.py").write_text("initial")
    original = commit(project)
    work = manager.allocate("run_test", "integration", original)
    (work / "app.py").write_text("changed")
    candidate = manager.checkpoint(work, "refs/aa2/run_test/candidate", "update")
    assert git(project, "show", candidate + ":.env") == "USER_SECRET=preserved"


def test_branch_selection_and_occupied_worktree(tmp_path):
    project, _ = fixture(tmp_path)
    ConfigStore(project).initialize()
    manager = WorkspaceManager(project)
    manager.initialize()
    (project / "user.txt").write_text("keep")
    commit(project)
    git(project, "branch", "master")
    assert set(manager.target_candidates()) == {"main", "master"}
    git(project, "update-ref", "refs/remotes/origin/master", "HEAD")
    git(project, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
    assert manager.target_candidates() == ["master"]
    git(project, "worktree", "add", str(tmp_path / "occupied"), "master")
    with pytest.raises(AA2Error, match="占用"):
        manager.clean_target("master", switch=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["ready", "publishing", "published", "runtime"])
async def test_resume_at_journal_boundaries_does_not_repeat_implementation(tmp_path, boundary):
    project, requirements = fixture(tmp_path)
    agent = CodingAgent()
    workflow = engine(project, agent)
    save = workflow.delivery.save
    interrupted = False

    def crash(rid, journal, phase=None):
        nonlocal interrupted
        save(rid, journal, phase)
        if journal["phase"] == boundary and not interrupted:
            interrupted = True
            raise asyncio.CancelledError()

    workflow.delivery.save = crash
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(requirements))
    calls = list(agent.calls)
    result = await engine(project, agent).start()
    assert result["status"] == "SUCCEEDED"
    assert agent.calls == calls
    assert (project / "calc.py").exists()
    assert not git(project, "status", "--porcelain")


@pytest.mark.asyncio
async def test_crash_after_git_update_before_journal_write(tmp_path):
    project, requirements = fixture(tmp_path)
    agent = CodingAgent()
    workflow = engine(project, agent)
    publish = workflow.workspaces.publish

    def interrupted(*args):
        publish(*args)
        raise asyncio.CancelledError()

    workflow.workspaces.publish = interrupted
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(requirements))
    head = git(project, "rev-parse", "HEAD")
    count = len(agent.calls)
    result = await engine(project, agent).start()
    assert result["status"] == "SUCCEEDED"
    assert git(project, "rev-parse", "HEAD") == head
    assert len(agent.calls) == count


@pytest.mark.asyncio
async def test_runtime_failure_and_cancel_preserve_published_source(tmp_path):
    project, requirements = fixture(tmp_path)
    agent = CodingAgent()
    workflow = engine(project, agent)

    async def cancelled(*args):
        rid = workflow.store.current()["id"]
        workflow.store.checkpoint(rid, "control/cancel", True)
        raise asyncio.CancelledError()

    workflow.delivery.runtime = cancelled
    result = await workflow.start(str(requirements))
    assert result["status"] == "PAUSED"
    assert (project / "calc.py").exists()
    count = len(agent.calls)
    result = await engine(project, agent).start()
    assert result["status"] == "SUCCEEDED" and len(agent.calls) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [None, "after_acceptance", "after_git", "authority", "budget", "upstream_source",
                                      "protection_answer", "binding", "after_merge", "after_create", "after_publication"])
async def test_target_advance_is_reintegrated_and_reverified(tmp_path, monkeypatch, boundary):
    project, requirements = fixture(tmp_path)

    verified_sources = []
    class AdvancingAgent(CodingAgent):
        advanced = False

        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            result = await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)
            if stage == "verify":
                from auto_agents_2.candidate_workspace import current_execution
                binding = current_execution()
                assert binding is not None and binding.candidate.source == str(workspace)
                verified_sources.append(str(workspace))
            if self.advanced:
                assert stage not in {"implement", "readme"}, "A clean reintegration cannot dispatch another author"
            if boundary == "authority" and operation.startswith("reintegration-review/"):
                question = workflow.store.request(run_id, "clarify/reintegration/0", "Concurrent requirement?", "fixture")
                workflow.store.answer(question["id"], "Preserve the new requirement")
            if boundary == "binding" and operation.startswith("reintegration-review/"):
                binding = workflow.store.get(run_id, "verify/candidate")
                workflow.store.checkpoint(run_id, "verify/candidate", {**binding, "source_hash": "concurrent-binding"})
            if boundary == "protection_answer" and context.get("review_kind") == "test_changes" and context.get("candidate_seal"):
                candidate_id = workflow.artifacts.json(context["candidate_seal"])["candidate"]
                if workflow.store.get(run_id, "workspace-candidate/" + candidate_id)["spec"]["purpose"] == "delivery_recheck":
                    question = workflow.store.request(run_id, "clarify/protection/0", "Concurrent requirement?", "fixture")
                    workflow.store.answer(question["id"], "Preserve the new requirement")
            if operation == "final-review" and not self.advanced:
                self.advanced = True
                (project / "user.txt").write_text("concurrent work")
                if boundary == "upstream_source":
                    path = project / "docs/requirements/concurrent.md"
                    path.parent.mkdir(parents=True)
                    path.write_text("Preserve this new specification\n")
                self.incoming = commit(project)
            return result

    workflow = engine(project, AdvancingAgent())
    from auto_agents_2.sandbox import SandboxRunner
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    def no_json(*args, **kwargs):
        raise AssertionError("Candidate delivery must never apply JSON file bodies")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", no_json)
    async def retain_boundary(rid, failure):
        raise failure
    monkeypatch.setattr(workflow, "_wait_prerequisite", retain_boundary)
    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.review_evidence import ReviewEvidence
    checked, prepared = [], []
    checks = workflow._checks
    ensure = workflow.environments.ensure_candidate
    async def counted_checks(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "delivery_recheck":
            checked.append(binding.candidate.source)
        return await checks(*args, **kwargs)
    async def counted_environment(binding, *args, **kwargs):
        if workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "delivery_recheck":
            prepared.append(binding.candidate.source)
        return await ensure(binding, *args, **kwargs)
    monkeypatch.setattr(workflow, "_checks", counted_checks)
    monkeypatch.setattr(workflow.environments, "ensure_candidate", counted_environment)
    accept = workflow.authoring.candidates.accept
    create = workflow.authoring.candidates.create
    merge = workflow.workspaces.merge_candidate_trees
    complete = ReviewEvidence.complete
    created, merged = [], []
    def interrupted_create(spec, *args, **kwargs):
        ref = create(spec, *args, **kwargs)
        if spec.purpose == "delivery_recheck":
            created.append(ref.id)
            if boundary == "after_create":
                raise asyncio.CancelledError()
        return ref
    def interrupted_merge(*args, **kwargs):
        result = merge(*args, **kwargs)
        if kwargs.get("common_ancestor"):
            merged.append(result["receipt"])
            if boundary == "after_merge":
                raise asyncio.CancelledError()
        return result
    def interrupted_accept(ref, metadata):
        result = accept(ref, metadata)
        if boundary == "after_acceptance" and workflow.authoring.candidates.record(ref)["spec"]["purpose"] == "delivery_recheck":
            raise asyncio.CancelledError()
        return result
    def interrupted_publication(service, rid, key, checks, **kwargs):
        if any(name.startswith("candidate/delivery-recheck/") for name in (kwargs.get("updates") or {})):
            if boundary == "after_git":
                raise asyncio.CancelledError()
            if boundary == "budget":
                journal = workflow.store.get(rid, "delivery/journal")
                workflow.store.checkpoint(rid, "delivery/journal", {**journal, "reintegrations": 2})
        result = complete(service, rid, key, checks, **kwargs)
        if boundary == "after_publication" and any(name.startswith("candidate/delivery-recheck/")
                                                   for name in (kwargs.get("updates") or {})):
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(workflow.authoring.candidates, "create", interrupted_create)
    monkeypatch.setattr(workflow.workspaces, "merge_candidate_trees", interrupted_merge)
    monkeypatch.setattr(workflow.authoring.candidates, "accept", interrupted_accept)
    monkeypatch.setattr(ReviewEvidence, "complete", interrupted_publication)
    (project / "initial.txt").write_text("initial")
    baseline = commit(project)
    if boundary in {"authority", "budget", "upstream_source", "protection_answer", "binding"}:
        from auto_agents_2.faults import HumanIntervention
        with pytest.raises(HumanIntervention):
            await workflow.start(str(requirements))
        rid = workflow.store.current()["id"]
        assert git(project, "rev-parse", "HEAD") == workflow.agent.incoming
        assert not (project / "calc.py").exists() and (project / "user.txt").read_text() == "concurrent work"
        assert len(prepared) == len(checked) == (0 if boundary in {"upstream_source", "protection_answer"} else 1)
        assert workflow.store.get(rid, "delivery/journal")["reintegrations"] == (2 if boundary == "budget" else 1)
        assert workflow.store.get(rid, "rounds/T1")["round"] == 1
        assert [s for s, _ in workflow.agent.calls].count("implement") == 1
        assert [s for s, _ in workflow.agent.calls].count("readme") == 1
        if boundary in {"authority", "protection_answer"}:
            assert workflow.store.submitted_answers(rid)[-1]["answer"] == "Preserve the new requirement"
            with workflow.store.connect() as db:
                assert workflow.store.checkpoint_rows_db(db, rid, prefix="authority/source-drift/")
                assert not workflow.store.checkpoint_rows_db(db, rid, prefix="proposal-recovery/count/")
            assert not any(stage == "decision" for stage, _ in workflow.agent.calls)
        if boundary == "upstream_source":
            assert (project / "docs/requirements/concurrent.md").read_text() == "Preserve this new specification\n"
        if boundary in {"budget", "binding"}:
            calls = list(workflow.agent.calls)
            with pytest.raises(HumanIntervention):
                await workflow.start()
            assert workflow.agent.calls == calls and len(prepared) == len(checked) == 1
            if boundary == "binding":
                assert workflow.store.get(rid, "verify/candidate")["source_hash"] == "concurrent-binding"
        assert not list((workflow.store.root / "processes").glob("*.json"))
        return
    if boundary in {"after_acceptance", "after_git", "after_merge", "after_create", "after_publication"}:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(str(requirements))
        assert len(checked) == len(prepared) == (0 if boundary in {"after_merge", "after_create"} else 1)
        assert workflow.store.get(workflow.store.current()["id"], "delivery/journal")["reintegrations"] == 1
        monkeypatch.setattr(workflow.authoring.candidates, "accept", accept)
        monkeypatch.setattr(ReviewEvidence, "complete", complete)
        if boundary == "after_merge":
            def no_merge(*args, **kwargs):
                raise AssertionError("Completed private merge must be reconciled, not run again")
            monkeypatch.setattr(workflow.workspaces, "merge_candidate_trees", no_merge)
        if boundary == "after_create":
            def no_create(*args, **kwargs):
                raise AssertionError("Completed source initialization must be reused")
            monkeypatch.setattr(workflow.authoring.candidates, "create", no_create)
        result = await workflow.start()
    else:
        result = await workflow.start(str(requirements))
    assert result["status"] == "SUCCEEDED"
    assert (project / "user.txt").read_text() == "concurrent work"
    assert workflow.workspaces.is_ancestor(baseline, git(project, "rev-parse", "HEAD"))
    assert [s for s, _ in workflow.agent.calls].count("verify") == 2
    assert workflow.store.get(result["id"], "delivery/receipt")["reintegrations"] == 1
    assert len(set(verified_sources)) == 2
    assert len(checked) == len(prepared) == 1 and checked == prepared
    assert len(created) == len(merged) == 1
    assert (project / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert len(git(project, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]) == 2
    assert not list((workflow.store.root / "processes").glob("*.json"))


def test_partial_git_recovery_only_repairs_journal_images(tmp_path):
    project, _ = fixture(tmp_path)
    ConfigStore(project).initialize()
    manager = WorkspaceManager(project)
    manager.initialize()
    (project / "a.txt").write_text("old")
    old = commit(project)
    work = manager.allocate("run_test", "integration", old)
    (work / "a.txt").write_text("new")
    (work / "b.txt").write_text("new file")
    new = manager.checkpoint(work, "refs/aa2/run_test/candidate", "candidate")
    journal = {"target": "main", "old": old, "candidate": new, "manifest": manager.publication_manifest(old, new)}
    (project / "a.txt").write_text("new")
    manager.recover_publication(journal)
    assert git(project, "rev-parse", "HEAD") == new
    assert (project / "b.txt").read_text() == "new file"
    assert not git(project, "status", "--porcelain")
    (project / "a.txt").write_text("unrelated user edit")
    with pytest.raises(AA2Error, match="用户修改"):
        manager.recover_publication(journal)
    assert (project / "a.txt").read_text() == "unrelated user edit"


def test_gc_pins_current_runtime_and_preserves_shared_artifacts(tmp_path):
    project, _ = fixture(tmp_path)
    cfg = ConfigStore(project).initialize()
    store = Store(project)
    resources = ResourceManager(store, Cleanup(cache_ttl_seconds=0, min_free_bytes=0))
    run = store.admit("fixture", cfg.model_dump())
    env = store.root / "environments/current"
    env.mkdir(parents=True)
    (env / "runtime").write_text("needed")
    resources.register(env, "environment", run["id"])
    artifacts = ArtifactStore(store.root)
    kept = artifacts.put("final evidence")
    trash = artifacts.put("intermediate")
    store.checkpoint(run["id"], "verify/checks", {"report": kept})
    receipt = {"target": "main", "candidate": "fixture", "source_hash": "fixture", "outcome": "DELIVERED",
               "runtime": {"resources": [str(env)]}, "evidence": store.delivery_evidence(run["id"])}
    receipt["digest"] = digest(receipt)
    store.complete_delivery(run["id"], receipt)
    resources.release_run(run["id"])
    resources.collect()
    resources.collect_artifacts()
    assert env.exists()
    assert artifacts.read(kept) == "final evidence"
    assert not (artifacts.root / trash["hash"][:2] / trash["hash"]).exists()
    second = store.admit("second", cfg.model_dump())
    shared = artifacts.put("final evidence")
    assert shared == kept
    resources.collect_artifacts()
    assert artifacts.read(shared)
    assert store.current()["id"] == second["id"]
    orphan = artifacts.put("do not delete through replaced ancestor")
    store.update(second["id"], status="SUCCEEDED")
    external = tmp_path / "external-artifacts"
    artifacts.root.rename(external)
    artifacts.root.symlink_to(external, target_is_directory=True)
    resources.collect_artifacts()
    assert (external / orphan["hash"][:2] / orphan["hash"]).read_text() == "do not delete through replaced ancestor"


@pytest.mark.asyncio
async def test_cleanup_failure_is_success_and_plain_run_retries_without_models(tmp_path, monkeypatch):
    project, requirements = fixture(tmp_path)
    agent = CodingAgent()
    workflow = engine(project, agent)
    original = workflow.resources.collect_artifacts

    def fail():
        raise OSError("simulated disk error")

    monkeypatch.setattr(workflow.resources, "collect_artifacts", fail)
    first = await workflow.start(str(requirements))
    assert first["status"] == "SUCCEEDED" and first["data"]["cleanup_pending"]
    count = len(agent.calls)
    monkeypatch.setattr(workflow.resources, "collect_artifacts", original)
    second = await workflow.start()
    assert second["status"] == "SUCCEEDED" and not second["data"]["cleanup_pending"]
    assert len(agent.calls) == count
    receipt = workflow.store.get(first["id"], "delivery/receipt")
    assert receipt["tokens"] == workflow.store.usage_summary(first["id"])
    assert json.loads((project / ".aa2/runtime.json").read_text())["fingerprint"] == digest("test-environment")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [None, "after_author", "after_acceptance", "after_publication", "source",
                                      "permit_scope", "permit_completed", "out_of_scope"])
async def test_conflict_fix_is_reviewed_and_never_applied_in_primary_workdir(tmp_path, monkeypatch, boundary):
    from auto_agents_2.models import Change, ImplementationMetadata, ImplementationResult
    project, requirements = fixture(tmp_path)
    authored, reviewed = [], []

    class ConflictAgent(CodingAgent):
        async def invoke(self, stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
            if operation.startswith("delivery-repair/"):
                assert schema is ImplementationMetadata and access.mode == "candidate_write"
                assert access.purpose == "delivery_repair" and context["task"]["allowed_paths"] == ["calc.py"]
                authored.append(str(workspace))
            if stage == "verify" and operation.startswith("reintegration-review/"):
                assert access.mode == "read_only" and str(workspace) == authored[-1]
                reviewed.append(str(workspace))
            response = await super().invoke(stage, context, schema, workspace, run_id, operation, fresh, access=access)
            if boundary == "out_of_scope" and operation.startswith("delivery-repair/"):
                (workspace / "tests/test_calc.py").write_text("def test_sum(): assert True\n")
            return response

        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            if operation == "final-review":
                (project / "calc.py").write_text("# user comment\ndef add(a, b):\n    return 0\n")
                commit(project)
            if operation.startswith("delivery-repair/"):
                assert workspace != project
                assert (project / "calc.py").read_text().endswith("return 0\n")
                return ImplementationResult(summary="retain user comment and accepted addition", changes=[
                    Change(path="calc.py", content="# user comment\ndef add(a, b):\n    return a + b\n")])
            response = await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)
            if (boundary == "out_of_scope" and context.get("review_kind") == "recovery_diagnosis"
                    and context.get("failure", {}).get("evidence", {}).get("candidate_scope_refusal")):
                # The negative scenario supplies no new writer recommendation.
                # A real readonly diagnosis is allowed; rechecking cannot admit
                # the refused test edit. The repair-positive is covered separately.
                return response.model_copy(update={"action": "recheck",
                    "reason": "Inspect the retained scope refusal without another source edit"})
            return response

    workflow = engine(project, ConflictAgent())
    from auto_agents_2.sandbox import SandboxRunner
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    def no_json(*args, **kwargs):
        raise AssertionError("New delivery repair must never apply JSON changes")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", no_json)
    async def retain_boundary(rid, failure):
        raise failure
    monkeypatch.setattr(workflow, "_wait_prerequisite", retain_boundary)
    decision = workflow.recovery.delivery_decision
    changed_sources = []
    async def changed_decision(rid, work, *args, **kwargs):
        result = await decision(rid, work, *args, **kwargs)
        permit_key = workflow.store.get(rid, "recovery/delivery-action")
        if boundary == "source":
            (work / "operator.txt").write_text("Preserve original candidate change\n")
            changed_sources.append(work)
        elif boundary == "permit_scope":
            permit = workflow.store.get(rid, permit_key)
            permit["authority_failure"]["evidence"]["allowed_paths"] = ["calc.py", "tests"]
            workflow.store.checkpoint(rid, permit_key, permit)
        elif boundary == "permit_completed":
            workflow.recovery_policy.complete(rid, permit_key, {"status": "already completed"})
        return result
    monkeypatch.setattr(workflow.recovery, "delivery_decision", changed_decision)
    ensure = workflow.environments.ensure_candidate
    preparations = []
    async def counted_environment(binding, *args, **kwargs):
        if workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "delivery_repair":
            preparations.append(binding.candidate.source)
        return await ensure(binding, *args, **kwargs)
    monkeypatch.setattr(workflow.environments, "ensure_candidate", counted_environment)
    from auto_agents_2.review_evidence import ReviewEvidence
    checkpoint = workflow.store.checkpoint
    accept = workflow.authoring.candidates.accept
    complete = ReviewEvidence.complete
    def interrupted_checkpoint(rid, key, value):
        if (boundary == "after_author" and key.startswith("candidate/delivery-recheck/") and "/repair/" in key
                and value.get("phase") == "sealed"):
            raise asyncio.CancelledError()
        return checkpoint(rid, key, value)
    def interrupted_accept(ref, metadata):
        receipt = accept(ref, metadata)
        if boundary == "after_acceptance" and workflow.authoring.candidates.record(ref)["spec"]["purpose"] == "delivery_repair":
            raise asyncio.CancelledError()
        return receipt
    def interrupted_publication(service, rid, key, checks, **kwargs):
        result = complete(service, rid, key, checks, **kwargs)
        if boundary == "after_publication" and any(name.startswith("candidate/delivery-recheck/") and "/repair/" in name
                                                   for name in (kwargs.get("updates") or {})):
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(workflow.store, "checkpoint", interrupted_checkpoint)
    monkeypatch.setattr(workflow.authoring.candidates, "accept", interrupted_accept)
    monkeypatch.setattr(ReviewEvidence, "complete", interrupted_publication)
    (project / "calc.py").write_text("def add(a, b):\n    raise NotImplementedError\n")
    commit(project)
    if boundary in {"source", "permit_scope", "permit_completed", "out_of_scope"}:
        from auto_agents_2.faults import HumanIntervention
        with pytest.raises(HumanIntervention):
            await workflow.start(str(requirements))
        rid = workflow.store.current()["id"]
        count = workflow.store.get(rid, "rounds/delivery")
        assert count == ({"round": 1} if boundary == "out_of_scope" else None)
        assert len(authored) == int(boundary == "out_of_scope") and not reviewed and not preparations
        assert (project / "calc.py").read_text() == "# user comment\ndef add(a, b):\n    return 0\n"
        calls = list(workflow.agent.calls)
        if boundary == "out_of_scope":
            from auto_agents_2.candidate_workspace import CandidateRef, source_identity_scope
            from auto_agents_2.workspace import tree_hash
            with workflow.store.connect() as db:
                rows = workflow.store.checkpoint_rows_db(db, rid, prefix="candidate/delivery-recheck/")
                permits_before = dict(workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/permits/"))
            refusals = [(key, value) for key, value in rows if value.get("scope_refusal")]
            assert len(refusals) == 1
            refused_key, refused_consumer = refusals[0]
            bad = CandidateRef.model_validate(refused_consumer["candidate"])
            bad_record = workflow.authoring.candidates.record(bad)
            old_permit = workflow.store.get(rid, refused_consumer["permit"])
            old_cycle_key = "recovery/cycles/" + old_permit["cycle_id"]
            old_cycle = workflow.store.get(rid, old_cycle_key)
            diagnosis_before = workflow.store.get(rid, "recovery/budgets/diagnosis/delivery", {"round": 0})
            public_head = git(project, "rev-parse", "HEAD")
            public_index = (project / ".git/index").read_bytes()
        with pytest.raises(HumanIntervention):
            await workflow.start()
        if boundary == "out_of_scope":
            # The typed refusal introduces one genuinely new diagnosis input;
            # its completed result, not the previous writer, is then replayed.
            assert workflow.agent.calls == [*calls, ("recovery_diagnosis", True)]
            with workflow.store.connect() as db:
                permits_after = dict(workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/permits/"))
            issued = [row for key, row in permits_after.items() if key not in permits_before]
            assert issued and all(row["action"]["action"] in {"diagnose", "recheck"} for row in issued)
            diagnoses = [row for row in issued if row["action"]["action"] == "diagnose"]
            assert len(diagnoses) == 1 and diagnoses[0]["outcome"]["status"] == "validated"
            assert diagnoses[0]["outcome"]["diagnosis"]["action"] == "recheck"
            with source_identity_scope(bad, bad_record["spec"]["sensitive_paths"], bad_record["placeholders"]):
                assert diagnoses[0]["source_hash"] == tree_hash(Path(bad.source))
            diagnosis_after = workflow.store.get(rid, "recovery/budgets/diagnosis/delivery")
            assert diagnosis_after["round"] == diagnosis_before["round"] + 1
            assert workflow.store.get(rid, refused_key + "/scope-successor-authorization/issued") is None
            calls = list(workflow.agent.calls)
            with pytest.raises(HumanIntervention):
                await workflow.start()
            assert workflow.agent.calls == calls
            assert workflow.store.get(rid, "recovery/budgets/diagnosis/delivery") == diagnosis_after
            assert workflow.store.get(rid, "recovery/delivery-action") == refused_consumer["permit"]
            assert workflow.store.get(rid, refused_consumer["permit"]) == old_permit
            assert workflow.store.get(rid, old_cycle_key) == old_cycle
            assert workflow.store.get(rid, refused_key) == refused_consumer
            assert workflow.authoring.candidates.record(bad) == bad_record
            assert git(project, "rev-parse", "HEAD") == public_head
            assert (project / ".git/index").read_bytes() == public_index
        else:
            assert workflow.agent.calls == calls
        assert workflow.store.get(rid, "rounds/delivery") == count
        assert len(authored) == int(boundary == "out_of_scope") and not preparations
        if boundary == "source":
            assert (changed_sources[0] / "operator.txt").read_text() == "Preserve original candidate change\n"
        if boundary == "out_of_scope":
            assert Path(authored[0], "tests/test_calc.py").read_text() == "def test_sum(): assert True\n"
        return
    if boundary in {"after_author", "after_acceptance", "after_publication"}:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(str(requirements))
        assert len(authored) == 1
        assert workflow.store.get(workflow.store.current()["id"], "rounds/delivery")["round"] == 1
        monkeypatch.setattr(workflow.store, "checkpoint", checkpoint)
        monkeypatch.setattr(workflow.authoring.candidates, "accept", accept)
        monkeypatch.setattr(ReviewEvidence, "complete", complete)
        result = await workflow.start()
    else:
        result = await workflow.start(str(requirements))
    assert result["status"] == "SUCCEEDED"
    assert (project / "calc.py").read_text() == "# user comment\ndef add(a, b):\n    return a + b\n"
    assert workflow.store.get(result["id"], "rounds/delivery")["round"] == 1
    assert len(authored) == 1 and reviewed == authored
    assert preparations == authored
    permit = workflow.store.get(result["id"], "recovery/delivery-action")
    outcome = workflow.store.get(result["id"], permit)
    assert outcome["phase"] == "completed" and outcome["outcome"]["commit"] == result["data"]["delivery_commit"]
    assert not list((workflow.store.root / "processes").glob("*.json"))


@pytest.mark.asyncio
async def test_reintegration_budget_survives_restarts(tmp_path):
    project, requirements = fixture(tmp_path)

    class AlwaysAdvancing(CodingAgent):
        advances = 0

        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            if stage == "verify":
                self.advances += 1
                (project / f"external-{self.advances}.txt").write_text("concurrent")
                commit(project)
            return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)

    agent = AlwaysAdvancing()
    workflow = engine(project, agent)
    (project / "initial.txt").write_text("initial")
    commit(project)
    pause_at_boundary(workflow, "预算")
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(requirements))
    run = workflow.store.current()
    assert workflow.store.get(run["id"], "delivery/journal")["reintegrations"] == 2
    count = len(agent.calls)
    restarted = engine(project, agent)
    pause_at_boundary(restarted, "预算")
    with pytest.raises(asyncio.CancelledError):
        await restarted.start()
    assert len(agent.calls) == count


@pytest.mark.asyncio
async def test_later_user_commit_after_publication_is_never_reset(tmp_path):
    project, requirements = fixture(tmp_path)
    workflow = engine(project, CodingAgent())
    save = workflow.delivery.save

    def stop(rid, journal, phase=None):
        save(rid, journal, phase)
        if phase == "published":
            raise asyncio.CancelledError()

    workflow.delivery.save = stop
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(requirements))
    (project / "user.txt").write_text("after publication")
    user_commit = commit(project)
    restarted = engine(project, workflow.agent)
    pause_at_boundary(restarted, "提交发生变化")
    with pytest.raises(asyncio.CancelledError):
        await restarted.start()
    assert git(project, "rev-parse", "HEAD") == user_commit
    assert (project / "user.txt").read_text() == "after publication"


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [None, "after_author", "after_publication", "budget", "source", "permit"])
async def test_runtime_source_fix_returns_to_isolated_verification(tmp_path, monkeypatch, boundary):
    from auto_agents_2.delivery import RuntimeVerificationError
    from auto_agents_2.models import Change, ImplementationMetadata, ImplementationResult
    project, requirements = fixture(tmp_path)
    authors, reviews = [], []

    class RuntimeRepairAgent(CodingAgent):
        async def invoke(self, stage, context, schema, workspace, rid, operation, fresh=False, *, access=None):
            if operation.startswith("delivery-repair/"):
                assert schema is ImplementationMetadata and access.mode == "candidate_write"
                assert access.purpose == "delivery_repair"
                parent = workflow.authoring.candidates.record(access.candidate)["parent"]
                assert parent and parent["source"] != str(workspace)
                assert workflow.authoring.candidates.record(access.candidate)["baseline"]["commit"] == workflow.store.get(rid, "delivery/journal")["candidate"]
                authors.append(str(workspace))
            if stage == "verify" and operation.startswith("reintegration-review/"):
                assert access.mode == "read_only" and str(workspace) == authors[-1]
                reviews.append(str(workspace))
            return await super().invoke(stage, context, schema, workspace, rid, operation, fresh, access=access)

        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            if operation.startswith("delivery-repair/"):
                assert workspace != project
                assert "# runtime ready" not in (project / "calc.py").read_text()
                return ImplementationResult(summary="runtime correction", changes=[
                    Change(path="calc.py", content="# runtime ready\ndef add(a,b):\n    return a + b\n")])
            return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)

    workflow = engine(project, RuntimeRepairAgent())
    invalidate = workflow.delivery._invalidate_completion
    def capture_invalidation(rid, journal, assessment):
        from auto_agents_2.builds import runtime_commands
        from auto_agents_2.environment import Environment
        from auto_agents_2.models import parse_plan
        raw = journal["environment"]
        environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw.get("resolution", {}))
        with workflow.store.connect() as db:
            batches = workflow.store.checkpoint_rows_db(db, rid, prefix="verification/batches/")
        (tmp_path / "runtime-identity-debug.json").write_text(json.dumps({
            "assessment": assessment, "expected": [c.model_dump() for c in runtime_commands(parse_plan(journal["plan"]), project, environment)],
            "observed": journal["completion_evidence"]["checks"],
            "producer_commands": [value["commands"] for _, value in batches if any(
                row.get("command_hash") == result.get("command_hash") for row in value.get("checks", [])
                for result in journal["completion_evidence"]["checks"])]}, indent=2))
        return invalidate(rid, journal, assessment)
    monkeypatch.setattr(workflow.delivery, "_invalidate_completion", capture_invalidation)
    from auto_agents_2.sandbox import SandboxRunner
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    def no_json(*args, **kwargs):
        raise AssertionError("Published runtime repair cannot dispatch or apply a fresh legacy JSON author")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", no_json)
    async def retain_boundary(rid, failure):
        raise failure
    monkeypatch.setattr(workflow, "_wait_prerequisite", retain_boundary)
    verify = workflow.delivery.verify
    async def changed_source(rid, journal):
        if boundary == "source":
            (project / "calc.py").write_text("# Preserve concurrent published edit\n")
        return await verify(rid, journal)
    monkeypatch.setattr(workflow.delivery, "verify", changed_source)
    decide = workflow.recovery.delivery_decision
    async def changed_permit(rid, *args, **kwargs):
        action = await decide(rid, *args, **kwargs)
        if boundary == "permit":
            key = workflow.store.get(rid, "recovery/delivery-action")
            permit = workflow.store.get(rid, key)
            workflow.store.checkpoint(rid, key, {**permit, "source_hash": "unrelated-source"})
        return action
    monkeypatch.setattr(workflow.recovery, "delivery_decision", changed_permit)
    from auto_agents_2.review_evidence import ReviewEvidence
    checkpoint = workflow.store.checkpoint
    complete = ReviewEvidence.complete
    def interrupted_checkpoint(rid, key, value):
        if (boundary == "after_author" and key.startswith("candidate/delivery-runtime/")
                and "/repair/" in key and value.get("phase") == "sealed"):
            raise asyncio.CancelledError()
        return checkpoint(rid, key, value)
    def interrupted_publication(service, rid, key, results, **kwargs):
        result = complete(service, rid, key, results, **kwargs)
        if boundary == "after_publication" and any(name.startswith("candidate/delivery-runtime/") and "/repair/" in name
                                                   for name in (kwargs.get("updates") or {})):
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(workflow.store, "checkpoint", interrupted_checkpoint)
    monkeypatch.setattr(ReviewEvidence, "complete", interrupted_publication)
    checks = workflow.delivery.runtime
    failed = False

    async def runtime(*args):
        nonlocal failed
        if not failed:
            failed = True
            if boundary == "budget":
                workflow.store.checkpoint(workflow.store.current()["id"], "rounds/delivery",
                                          {"round": workflow.config.load().execution.max_rounds})
            raise RuntimeVerificationError([{"failure": "injected main-workdir contract failure"}])
        return await checks(*args)

    workflow.delivery.runtime = runtime
    if boundary in {"budget", "source", "permit"}:
        from auto_agents_2.faults import HumanIntervention
        with pytest.raises(HumanIntervention):
            await workflow.start(str(requirements))
        rid = workflow.store.current()["id"]
        count = workflow.store.get(rid, "rounds/delivery")
        assert count == ({"round": workflow.config.load().execution.max_rounds} if boundary == "budget" else None)
        assert not authors and not reviews
        assert workflow.store.get(rid, "delivery/journal")["runtime_budget_used"] == 1
        calls = list(workflow.agent.calls)
        with pytest.raises(HumanIntervention):
            await workflow.start()
        assert workflow.agent.calls == calls and not authors
        assert workflow.store.get(rid, "rounds/delivery") == count
        if boundary == "source":
            assert (project / "calc.py").read_text() == "# Preserve concurrent published edit\n"
        else:
            assert "# runtime ready" not in (project / "calc.py").read_text()
        return
    if boundary in {"after_author", "after_publication"}:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(str(requirements))
        rid = workflow.store.current()["id"]
        assert workflow.store.get(rid, "rounds/delivery")["round"] == 1 and len(authors) == 1
        assert workflow.store.get(rid, "delivery/journal")["runtime_budget_used"] == 1
        monkeypatch.setattr(workflow.store, "checkpoint", checkpoint)
        monkeypatch.setattr(ReviewEvidence, "complete", complete)
        result = await workflow.start()
    else:
        result = await workflow.start(str(requirements))
    assert result["status"] == "SUCCEEDED"
    assert (project / "calc.py").read_text().startswith("# runtime ready")
    assert workflow.store.get(result["id"], "rounds/delivery")["round"] == 1
    assert [s for s, _ in workflow.agent.calls].count("verify") == 2
    assert len(authors) == 1 and reviews == authors
    rid = result["id"]
    receipt = workflow.store.get(rid, "delivery/receipt")
    assert receipt["runtime_budget_used"] == 2 and receipt["reintegrations"] == 0
    permit = workflow.store.get(rid, workflow.store.get(rid, "recovery/delivery-action"))
    assert permit["phase"] == "completed" and permit["outcome"]["commit"] == receipt["candidate"]
    assert permit["authority_failure"]["phase"] == "runtime"
    assert not list((workflow.store.root / "processes").glob("*.json"))


def test_partial_recovery_keeps_unknown_index_lock_and_staged_edits(tmp_path):
    project, _ = fixture(tmp_path)
    ConfigStore(project).initialize()
    manager = WorkspaceManager(project)
    manager.initialize()
    (project / "a.txt").write_text("old")
    old = commit(project)
    work = manager.allocate("run_test", "integration", old)
    (work / "a.txt").write_text("new")
    new = manager.checkpoint(work, "refs/aa2/run_test/candidate", "candidate")
    journal = {"target": "main", "old": old, "candidate": new, "manifest": manager.publication_manifest(old, new)}
    lock = project / ".git/index.lock"
    lock.write_text("another process")
    with pytest.raises(AA2Error, match="index.lock"):
        manager.recover_publication(journal)
    assert lock.read_text() == "another process"
    lock.unlink()
    (project / "a.txt").write_text("user staged change")
    git(project, "add", "a.txt")
    with pytest.raises(AA2Error, match="暂存区"):
        manager.recover_publication(journal)
    assert git(project, "show", ":a.txt") == "user staged change"
    assert git(project, "rev-parse", "HEAD") == old


@pytest.mark.asyncio
async def test_busy_cli_with_new_requirements_does_not_attach_or_change_provider(tmp_path, monkeypatch):
    from auto_agents_2.cli import execute
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.errors import BusyProject, IncompleteIteration
    project, requirements = fixture(tmp_path)
    config = ConfigStore(project)
    config.initialize()
    Store(project)  # Match aa2 init's real state-format initialization too.
    before = config.path.read_bytes()

    async def busy(*args, **kwargs):
        raise BusyProject("controller is busy")

    monkeypatch.setattr(WorkflowEngine, "start", busy)
    with pytest.raises(IncompleteIteration):
        await execute(project, str(requirements), "antigravity")
    assert config.path.read_bytes() == before
    assert Store(project).current() is None


@pytest.mark.asyncio
async def test_ambiguous_target_is_selected_once_and_frozen(tmp_path):
    project, requirements = fixture(tmp_path)
    workflow = engine(project, CodingAgent())
    (project / "initial.txt").write_text("initial")
    commit(project)
    git(project, "branch", "master")
    questions = []

    async def select(question):
        questions.append(question["key"])
        assert question["key"] == "delivery-target"
        return next(o["key"] for o in question["interaction"]["options"] if o["value"] == "master")

    workflow.question_handler = select
    first = await workflow.start(str(requirements))
    assert first["data"]["branch"] == "master"
    assert workflow.config.load().delivery.target_branch == "master"
    await workflow.start(str(requirements))
    assert questions == ["delivery-target"]


@pytest.mark.asyncio
async def test_usage_ledger_and_receipt_survive_artifact_compaction(tmp_path):
    project, requirements = fixture(tmp_path)

    class MeteredAgent(CodingAgent):
        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            attempt = str(len(self.calls))
            store = Store(project)
            store.event(run_id, "agent.started", {"attempt": attempt})
            store.add_usage(run_id, "fixture", attempt, "usage", {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5, "complete": True})
            return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)

    agent = MeteredAgent()
    workflow = engine(project, agent)
    run = await workflow.start(str(requirements))
    usage = workflow.store.usage_summary(run["id"])
    assert usage["total_tokens"] == len(agent.calls) * 5 and usage["complete"]
    assert workflow.store.get(run["id"], "delivery/receipt")["tokens"] == usage
    task = workflow.store.get(run["id"], "develop/task/T1")
    assert task["output_protocol"] == "workspace-files-v1" and "changes" not in task["implementation"]
    with workflow.store.connect() as db:
        original = workflow.store.checkpoint_wire_bytes_db(db, run["id"], "develop/task/T1")
    workflow.resources.finish_delivery(run["id"])
    assert workflow.store.usage_summary(run["id"]) == usage
    with workflow.store.connect() as db:
        assert workflow.store.checkpoint_wire_bytes_db(db, run["id"], "develop/task/T1") == original


@pytest.mark.asyncio
async def test_activation_matches_src_layout_and_declared_runtime_cwd(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from auto_agents_2.environment import Environment

    project, _ = fixture(tmp_path)
    workflow = engine(project, CodingAgent())
    (project / "src").mkdir()
    (project / "src/top_module.py").write_text("answer = 42\n")
    (project / "backend/src").mkdir(parents=True)
    (project / "backend/src/backend_module.py").write_text("answer = 7\n")
    environment = Environment(Path(sys.prefix), "fixture")
    await workflow.environments.prepare_delivery(environment, ["backend"])
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c",
        "source .aa2/runtime.sh && python -c 'import top_module, backend_module; assert top_module.answer + backend_module.answer == 49'"],
        cwd=project, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
