import asyncio
import sys
from pathlib import Path

import pytest
from authority_review_fixtures import seed_original
from test_manifest_references import plan
from test_runtime import configured
from test_workflow import CodingAgent, engine

from auto_agents_2.environment import EnvironmentManager
from auto_agents_2.errors import AA2Error, DependencyResolutionError
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import atomic_write, write_json


@pytest.mark.asyncio
@pytest.mark.parametrize("message,stream,mode,repairable", [
    ("WARNING conda.models.version: Using .* is deprecated\nResolvePackageNotFound:\n  - nodejs=22.20", "stderr", "manifest", True),
    ("PackagesNotFoundError: nodejs=22.20", "stdout", "manifest", True),
    ("UnsatisfiableError: incompatible dependencies", "stderr", "manifest", True),
    ("LibMambaUnsatisfiableError: incompatible dependencies", "stderr", "manifest", True),
    ("CondaHTTPError: unavailable channel", "stderr", "manifest", False),
    ("PermissionError: cache is read-only", "stderr", "manifest", False),
    ("WARNING: PackagesNotFoundError: example only", "stderr", "manifest", False),
    ("PackagesNotFoundError: nodejs=22.20", "stderr", "default", False),
    ("PackagesNotFoundError: missing locked package", "stderr", "lock", False),
])
async def test_conda_failure_classification_uses_manifest_and_actual_error(tmp_path, message, stream, mode, repairable):
    config, store = configured(tmp_path)
    rid = store.admit("dependency repair", {})["id"]
    executable = tmp_path / "fixture-conda"
    executable.write_text(f"#!{sys.executable}\nimport sys\n"
                          f"print({message!r}, file=sys.{stream})\nsys.exit(1)\n")
    executable.chmod(0o755)
    body = config.load().model_dump(mode="json")
    body["environment"]["conda"] = str(executable)
    write_json(config.path, body)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if mode != "default":
        (workspace / "environment.yml").write_text("dependencies:\n  - python=3.12\n  - nodejs=22.20\n")
    manager = EnvironmentManager(config, SandboxRunner(store.root, _test_unconfined=True))
    if mode == "lock":
        prepare = manager._prepare

        async def locked(prefix, ready, fingerprint, *args):
            atomic_write(store.root / "environment-records" / fingerprint / "conda.lock", "@EXPLICIT\n")
            atomic_write(store.root / "environment-records" / fingerprint / "pip.lock", "")
            return await prepare(prefix, ready, fingerprint, *args)

        manager._prepare = locked
    with pytest.raises(AA2Error) as caught:
        await manager.ensure(workspace, "python")
    assert isinstance(caught.value, DependencyResolutionError) == repairable
    assert message in str(caught.value)
    if repairable:
        from auto_agents_2.artifacts import ArtifactStore
        assert caught.value.evidence["exit_code"] == 1
        assert any(message in ArtifactStore(store.root).read(r) for r in caught.value.evidence["logs"])
        completion = caught.value.command_completion
        assert completion == caught.value.__cause__.command_completion
        assert completion is not caught.value.__cause__.command_completion
        assert completion['observation'] == caught.value.evidence
        assert completion['cleanup_confirmed'] is True and completion['returncode'] == 1
        assert not Path(completion['cleanup_record']).exists()

    if repairable:
        assert "Conda manifest environment.yml" in str(caught.value)
    assert not list((store.root / "environments").glob("*/aa2-ready.json"))
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM checkpoint_records WHERE run_id=? AND key LIKE 'environment/logs/%'",
                          (rid,)).fetchone()[0]


async def test_conda_annotation_cannot_invent_unconfirmed_command_completion(tmp_path, monkeypatch):
    config, store = configured(tmp_path)
    store.admit('Conda cleanup observation', {})
    executable = tmp_path / 'fixture-conda'
    executable.write_text(f'#!{sys.executable}\nimport sys\nprint("PackagesNotFoundError: missing fixture")\nsys.exit(1)\n')
    executable.chmod(0o755)
    body = config.load().model_dump(mode='json')
    body['environment']['conda'] = str(executable)
    write_json(config.path, body)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'environment.yml').write_text('dependencies:\n  - python=3.12\n')
    runner = SandboxRunner(store.root, _test_unconfined=True)
    manager = EnvironmentManager(config, runner)
    stop, spawn = runner.stop, runner.spawn
    launched = []

    async def actual_spawn(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        launched.append(process)
        return process

    async def lost_confirmation(process):
        await stop(process)
        process.cleanup_confirmed = False  # Fault: caller has no cleanup confirmation.

    monkeypatch.setattr(runner, 'spawn', actual_spawn)
    monkeypatch.setattr(runner, 'stop', lost_confirmation)
    with pytest.raises(DependencyResolutionError) as caught:
        await manager.ensure(workspace, 'python')
    assert len(launched) == 1 and launched[0].returncode == 1
    assert caught.value.evidence == caught.value.__cause__.evidence
    assert not hasattr(caught.value, 'command_completion')
    assert not hasattr(caught.value.__cause__, 'command_completion')
    assert not list((store.root / 'environments').glob('*/aa2-ready.json'))


@pytest.mark.asyncio
async def test_dependency_failure_scrubs_credentials_and_keeps_stdout(tmp_path):
    config, store = configured(tmp_path)
    manager = EnvironmentManager(config, SandboxRunner(store.root, _test_unconfined=True))
    executable = tmp_path / "fixture"
    executable.write_text(f"#!{sys.executable}\nimport sys\n"
                          "print('PackagesNotFoundError: nodejs=22.20')\n"
                          "print('https://user:private-pass@example.test/channel?token=private-token', file=sys.stderr)\n"
                          "print('private-value', file=sys.stderr)\nsys.exit(1)\n")
    executable.chmod(0o755)
    with pytest.raises(DependencyResolutionError) as caught:
        await manager._command([str(executable)], tmp_path, {"API_KEY": "private-value"}, [tmp_path],
                               conda_manifest=True)
    assert "nodejs=22.20" in str(caught.value)
    assert all(secret not in str(caught.value) for secret in ("private-pass", "private-token", "private-value"))


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [False, True])
async def test_resolution_failure_is_repaired_and_verified_after_resume(tmp_path, monkeypatch, interrupt):
    """Exercise the tracked direct-edit and managed resolver path, not a legacy JSON patch."""
    from test_initial_repair_environment_runtime import managed_runtime_fixture

    from auto_agents_2 import candidate_initial_checks

    workflow, rid, proposal, base, failed_ref, failed_data, launches, task, before, owner, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch))
    store, candidates = workflow.store, workflow.authoring.candidates
    context = {"specification": {}}
    failure_key = failed_data["failed_initial_resolution"]["key"]
    failure = store.get(rid, failure_key)
    assert failure["phase"] == "completed" and failure["input"]["input"]["candidate"] == failed_ref.model_dump()
    assert workflow.artifacts.json(failure["receipt"]) == failure["input"]
    assert failure["input"]["completion"]["cleanup_confirmed"] is True
    assert not failed_data.get("acceptance") and not failed_data.get("commit")
    assert (Path(failed_ref.source) / "environment.yml").read_text() == "dependencies:\n  - python=3.12\n"
    assert (Path(ref.source) / "environment.yml").read_text() == "dependencies:\n  - python=3.11\n"

    if interrupt:
        async def stop_after_complete_runtime(*args, **kwargs):
            assert store.get(rid, owner + "/environment-runtime/result")["status"] == "completed"
            raise asyncio.CancelledError("fixture interrupt after exact managed runtime receipt, before checks")

        with monkeypatch.context() as interruption:
            interruption.setattr(candidate_initial_checks, "run", stop_after_complete_runtime)
            with pytest.raises(asyncio.CancelledError):
                await workflow._task(rid, task, base, proposal, context)
        assert store.get(rid, "rounds/T1")["round"] == 2
        assert store.get(rid, "develop/task/T1") == before
        assert launches.read_text().splitlines() == ["old", "new"]

        async def forbidden(*args, **kwargs):
            pytest.fail("A complete runtime cannot be started again during exact resume")

        # Recreate the same controller against the persisted state, not a new run.
        workflow = engine(workflow.project, workflow.agent)
        workflow.environments = EnvironmentManager(workflow.config, workflow.sandbox)
        monkeypatch.setattr(workflow.environments, "_command", forbidden)
    commit = await workflow._task(rid, task, base, proposal, context)
    assert store.get(rid, "rounds/T1")["round"] == 2
    assert launches.read_text().splitlines() == ["old", "new"]
    repaired_data = workflow.authoring.candidates.record(ref)
    assert repaired_data["writer"]["status"] == failed_data["writer"]["status"] == "cleaned"
    assert repaired_data["writer"]["attempt"] != failed_data["writer"]["attempt"]
    with store.connect() as db:
        assert len(store.checkpoint_rows_db(db, rid, prefix="authoring/")) == 2
    saved = store.get(rid, "develop/task/T1")
    assert saved["commit"] == commit and saved["candidate"] == ref.model_dump()
    assert saved["source_hash"] != record["inputs"]["source"]["source_hash"]
    assert all(row["exit_code"] == 0 for row in saved["checks"]) and any(row["tests"] for row in saved["checks"])
    assert candidates.record(failed_ref) == failed_data
    store.prepare_replan(rid, "plan", "exercise recovery retention")
    store.complete_replan(rid, ["plan", "develop"], [])
    assert store.get(rid, failure_key) == failure

@pytest.mark.asyncio
async def test_infrastructure_failure_keeps_applied_candidate_for_retry(tmp_path):
    agent = CodingAgent()
    workflow = engine(tmp_path, agent)
    rid = workflow.store.admit("addition", {})["id"]
    seed_original(workflow, rid)
    proposal = plan()
    base = workflow.workspaces.committed_baseline(rid, "main")
    environment = workflow._candidate_environment

    async def unavailable(ref, run, *args, **kwargs):
        # This is a known prelaunch infrastructure boundary. An unfinished
        # environment command would require its own recovery episode instead.
        assert workflow.store.get(run, "candidate-environment/" + ref.id) is None
        raise AA2Error("CondaHTTPError: channel unavailable")

    workflow._candidate_environment = unavailable
    with pytest.raises(AA2Error, match="CondaHTTPError"):
        await workflow._task(rid, proposal.tasks[0], base, proposal, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T1")
    assert saved["phase"] == "sealed" and "environment_error" not in saved
    assert saved["output_protocol"] == "workspace-files-v1"
    from pathlib import Path

    from auto_agents_2.candidate_workspace import CandidateRef
    ref = CandidateRef.model_validate(saved["candidate"])
    candidates = workflow.authoring.candidates
    data = candidates.record(ref)
    assert data["writer"]["status"] == "cleaned" and data["author_seal"] == ref.seal
    candidates.verify_seal(ref, ref.seal)
    assert (Path(ref.source) / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert workflow.store.get(rid, "candidate-environment/" + saved["candidate"]["id"]) is None
    workflow._candidate_environment = environment
    await workflow._task(rid, proposal.tasks[0], base, proposal, {"specification": {}})
    assert workflow.store.get(rid, "develop/task/T1")["candidate"]["id"] == saved["candidate"]["id"]
    assert sum(stage == "implement" for stage, _ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T1")["round"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("max_rounds,expected,rounds", [(4, RecoveryNeeded, 1), (2, RecoveryNeeded, 1)])
async def test_dependency_repair_preserves_round_and_stall_budgets(tmp_path, monkeypatch, max_rounds, expected, rounds):
    from test_candidate_initial_resolution import prepared

    from auto_agents_2.decisions import DecisionResult

    workflow, rid, proposal, base = prepared(tmp_path, manifest_scope=True)
    body = workflow.config.load().model_dump(mode="json")
    body["execution"]["max_rounds"] = max_rounds
    write_json(workflow.config.path, body)
    task, agent = proposal.tasks[0], workflow.agent
    invoke = agent.invoke
    choices = []

    async def choose(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if stage == "decision":
            request = context["decision_request"]
            assert request["scope"]["candidates"]["repair"]["action"] == "repair"
            choices.append(operation)
            return DecisionResult(action="approve", reason="Choose the independently observed existing scoped repair",
                selected_action="repair", expected_result="Verify an exact new resolver recipe; never replay the retained command",
                evidence_refs=list(request["evidence"]))
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)

    monkeypatch.setattr(agent, "invoke", choose)
    with pytest.raises(expected) as caught:
        await workflow._task(rid, task, base, proposal, {"specification": {}})
    assert caught.value.failure.kind == "environment"
    assert caught.value.failure.evidence["candidate_environment_failure"]["failure_kind"] == "initial_resolution"
    counters = workflow.store.get(rid, "rounds/T1")
    assert counters["round"] == rounds
    saved = workflow.store.get(rid, "develop/task/T1")
    assert not saved.get("commit") and not saved.get("checks")
    assert workflow.convergence.state(rid, "T1")["missing"] == 0
    assert workflow.convergence.state(rid, "T1")["stage_failures"]["environment"] == 1
    before = len(agent.calls)
    workflow.recovery.submit(rid, caught.value.failure)
    await workflow.recovery.resume(rid)
    assert len(agent.calls) > before or choices
    assert workflow.store.get(rid, "recovery/active") is None
    assert workflow.store.get(rid, "rounds/T1") == counters
    after = workflow.store.get(rid, "develop/task/T1")
    assert after["candidate"] == saved["candidate"] and after["phase"] == "rejected"
    assert workflow.store.get(rid, after["recovery_permit"])["phase"] == "started"
