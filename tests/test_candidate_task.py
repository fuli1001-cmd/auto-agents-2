"""Production task entry, real source/checks, synthetic author and reviewer only."""
import asyncio
import sys
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_recovery_policy import ready

from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Command, ImplementationMetadata, PlanResult, TaskSpec
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import git


class DirectAgent:
    def __init__(self, *, reject=False, interrupt=False):
        self.calls = []
        self.reject, self.interrupt = reject, interrupt

    async def invoke(self, stage, context, schema, workspace, rid, operation, fresh=False, *, access):
        self.calls.append((stage, context.get("review_kind"), workspace, access.mode))
        if stage == "implement":
            assert schema is ImplementationMetadata and access.mode == "candidate_write"
            (workspace / "part.py").write_text("value = 7\n")
            (workspace / "tests").mkdir(exist_ok=True)
            (workspace / "tests/test_part.py").write_text("from part import value\ndef test_value(): assert value == 7\n")
            (workspace / "payload.bin").write_bytes(b"\x00\xff")
            data = self.engine.authoring.candidates.record(access.candidate)
            attempt = data["writer"]["attempt"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + attempt,
                {"version": 1, "status": "cleaned", "attempt": attempt,
                 "supervisor": "synthetic-author-fixture", "lease": access.lease})
            return ImplementationMetadata(summary="Edited actual files")
        assert access.mode == "read_only" and fresh
        if context.get("review_kind") == "implementation" and self.interrupt:
            self.interrupt = False
            raise asyncio.CancelledError()
        return authority_review(context, approved=not self.reject, summary="fixture review")


def fixture(tmp_path, monkeypatch, **agent_options):
    agent = DirectAgent(**agent_options)
    project = tmp_path / "project"
    project.mkdir()
    workflow, rid, work, _, _ = ready(project, agent)
    agent.engine = workflow
    (work / ".gitignore").write_text("*.bin\n")
    base = workflow.workspaces.checkpoint(work, f"refs/aa2/{rid}/fixture", "fixture baseline")
    task = TaskSpec(id="T3", title="direct edit", description="actual files", requirement_ids=["R1"],
        allowed_paths=["part.py", "tests", "payload.bin"], acceptance=["value is seven"],
        checks=[Command(argv=[sys.executable, "-m", "pytest", "-q", "tests"], expected_tests=1)])
    plan = PlanResult(summary="fixture", document="# Fixture", tasks=[task], final_checks=task.checks)
    workflow.store.checkpoints(rid, {"plan": plan.model_dump(), "recovery/active": None})
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    prepared = []
    async def environment(binding, *args):
        data = workflow.authoring.candidates.record(binding.candidate)
        assert data["execution_gate"] == binding.gate
        prepared.append(binding.candidate.source)
        return Environment(Path(sys.prefix), "fixture-environment")
    monkeypatch.setattr(workflow.environments, "ensure_candidate", environment)
    monkeypatch.setattr(workflow.environments, "valid", lambda prefix, identity:
                        prefix == Path(sys.prefix) and identity == "fixture-environment")
    async def resolution(work, environment):
        assert current_execution().candidate.source == str(work)
        return environment
    monkeypatch.setattr(workflow.environments, "with_resolution", resolution)
    def forbidden(*args, **kwargs):
        raise AssertionError("new author must never apply a JSON patch")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", forbidden)
    monkeypatch.setattr("auto_agents_2.engine.prepare_changes", forbidden)
    return workflow, rid, base, task, plan, agent, prepared


async def test_new_task_same_source_checks_independent_review_and_private_git(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    commit = await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T3")
    assert saved["commit"] == commit and saved["output_protocol"] == "workspace-files-v1"
    assert "changes" not in saved["implementation"] and "patch" not in saved
    assert [call[:2] for call in agent.calls] == [
        ("implement", None), ("review", "test_changes"), ("review", "implementation")]
    assert {str(call[2]) for call in agent.calls} == {saved["workspace"]} == set(prepared)
    check = saved["checks"][0]
    assert check["exit_code"] == 0 and len(check["passed_test_ids"]) == 1
    assert git(workflow.project, "show", commit + ":part.py") == "value = 7"
    assert git(workflow.project, "show", commit + ":payload.bin").encode(errors="surrogateescape") == b"\x00\xff"
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1
    assert not (workflow.project / "part.py").exists()
    assert await workflow._task(rid, task, base, plan, {"specification": {}}) == commit
    assert len(agent.calls) == 3 and len(prepared) == 1


async def test_protection_rejection_runs_no_formal_environment_or_checks(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch, reject=True)
    with pytest.raises(RecoveryNeeded):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T3")
    assert not prepared and "checks" not in saved and "commit" not in saved
    ref = CandidateRef.model_validate(saved["candidate"])
    assert (Path(ref.source) / "payload.bin").read_bytes() == b"\x00\xff"
    assert workflow.authoring.candidates.record(ref)["holds"]
    with pytest.raises(RecoveryNeeded):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert len(agent.calls) == 2 and workflow.store.get(rid, "rounds/T3")["round"] == 1


@pytest.mark.parametrize("damage", [None, "candidate", "source"])
async def test_protection_history_restart_keeps_exact_candidate_without_reauthoring(tmp_path, monkeypatch, damage):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    checkpoint = workflow.store.checkpoint
    retained = []
    def interrupt(run, key, value):
        checkpoint(run, key, value)
        if key.startswith("candidate-protection-history/"):
            retained.append(key)
            raise asyncio.CancelledError("history saved before independent protection review")
    monkeypatch.setattr(workflow.store, "checkpoint", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    monkeypatch.setattr(workflow.store, "checkpoint", checkpoint)
    assert len(retained) == 1 and len(agent.calls) == 1 and not prepared
    key = retained[0]
    history = workflow.store.get(rid, key)
    candidate = history["candidate"]
    rounds = workflow.store.get(rid, "rounds/T3")
    if damage == "candidate":
        history["candidate"]["id"] += "-unrelated"
    elif damage == "source":
        history["history"]["source_hash"] = "0" * 64
    if damage:
        checkpoint(rid, key, history)
        with pytest.raises(StateConflict, match="Protection history"):
            await workflow._task(rid, task, base, plan, {"specification": {}})
        assert workflow.store.get(rid, key) == history and len(agent.calls) == 1 and not prepared
        assert not workflow.store.get(rid, "develop/task/T3").get("commit")
    else:
        await workflow._task(rid, task, base, plan, {"specification": {}})
        assert workflow.store.get(rid, key) == history
        assert workflow.store.get(rid, "develop/task/T3")["candidate"] == candidate
        assert len(agent.calls) == 3 and prepared == [candidate["source"]]
    assert workflow.store.get(rid, "rounds/T3") == rounds


@pytest.mark.parametrize("protocol", [None, "workspace-files-unknown"])
async def test_candidate_without_exact_protocol_cannot_fall_back_to_legacy(tmp_path, monkeypatch, protocol):
    workflow, rid, base, task, plan, agent, _ = fixture(tmp_path, monkeypatch)
    await workflow._task(rid, task, base, plan, {"specification": {}})
    key = "develop/task/" + task.id
    saved = workflow.store.get(rid, key)
    if protocol is None:
        saved.pop("output_protocol")
    else:
        saved["output_protocol"] = protocol
    workflow.store.checkpoint(rid, key, saved)
    rounds, calls = workflow.store.get(rid, "rounds/T3"), len(agent.calls)
    async def forbidden(*args, **kwargs):
        raise AssertionError("A candidate cannot become a legacy operation by losing its protocol")
    monkeypatch.setattr(workflow, "_legacy_task", forbidden)
    with pytest.raises(StateConflict, match="protocol"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert workflow.store.get(rid, key) == saved and workflow.store.get(rid, "rounds/T3") == rounds
    assert len(agent.calls) == calls


async def test_review_interruption_reuses_author_and_completed_real_checks(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch, interrupt=True)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    original = workflow.store.get(rid, "develop/task/T3")
    async def no_checks(*args, **kwargs):
        raise AssertionError("completed check batch must not execute again")
    monkeypatch.setattr(workflow.verifier, "run", no_checks)
    await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T3")
    assert saved["candidate"] == original["candidate"] and saved["checks"] == original["checks"]
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1
    assert len(prepared) == 1


async def test_environment_unknown_completion_is_retained_without_reinstall(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, agent, _ = fixture(tmp_path, monkeypatch)
    calls = []
    async def interrupted(binding, *args):
        calls.append(binding.model_dump())
        raise OSError("injected environment recording interruption")
    monkeypatch.setattr(workflow.environments, "ensure_candidate", interrupted)
    with pytest.raises(OSError, match="recording interruption"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T3")
    with pytest.raises(StateConflict, match="unfinished"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert len(calls) == 1 and len(agent.calls) == 2
    assert Path(saved["workspace"]).is_dir()
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1


async def test_git_completion_record_interruption_reconciles_without_reaccepting(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    save = candidates._save
    def interrupt(ref, data):
        if data["status"] == "COMMITTED":
            raise OSError("injected post-Git interruption")
        save(ref, data)
    monkeypatch.setattr(candidates, "_save", interrupt)
    with pytest.raises(OSError, match="post-Git"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T3")
    ref = CandidateRef.model_validate(saved["candidate"])
    record = candidates.record(ref)
    commit = git(workflow.project, "rev-parse", record["commit_intent"]["ref"])
    monkeypatch.setattr(candidates, "_save", save)
    assert await workflow._task(rid, task, base, plan, {"specification": {}}) == commit
    assert len(agent.calls) == 3 and len(prepared) == 1
    assert candidates.record(ref)["acceptance"] == record["acceptance"]


async def test_sealed_source_drift_never_reauthors_or_overwrites(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, agent, _ = fixture(tmp_path, monkeypatch, interrupt=True)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T3")
    path = Path(saved["workspace"]) / "payload.bin"
    path.write_bytes(b"third user postimage")
    with pytest.raises(StateConflict, match="drifted"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert path.read_bytes() == b"third user postimage"
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1


async def test_recheck_cannot_use_prior_acceptance_as_new_verification(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    await workflow._task(rid, task, base, plan, {"specification": {}})
    key = "develop/task/T3"
    saved = workflow.store.get(rid, key)
    saved.pop("commit")
    saved["phase"] = "reverify"
    workflow.store.checkpoint(rid, key, saved)
    with pytest.raises(StateConflict, match="Prior acceptance"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert len(agent.calls) == 3 and len(prepared) == 1
    assert "commit" not in workflow.store.get(rid, key)


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
@pytest.mark.parametrize("invalid_metadata", [False, True, "correction"])
async def test_production_task_with_native_script_transport_and_real_bwrap(tmp_path, monkeypatch, kind, invalid_metadata):
    import json

    from auto_agents_2.decisions import DecisionResult
    from auto_agents_2.errors import InvalidStructuredResponse
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.transports import AntigravityTransport
    from auto_agents_2.util import write_json

    workflow, rid, base, task, plan, _, prepared = fixture(tmp_path, monkeypatch)
    native = tmp_path / "native-fixture"
    native.mkdir()
    binary = tmp_path / "native-script"
    decision = DecisionResult(action="approve", selected_action="recheck", reason="Controlled fixture decision",
        expected_result="One read-only metadata correction").model_dump()
    binary.write_text(f"#!{sys.executable}\nKIND={kind!r}\nINVALID={invalid_metadata!r}\nDECISION={decision!r}\n"
        f"REVIEW={ReviewResult(approved=True, summary='fixture').model_dump()!r}\n" + r'''
import json, pathlib, sys
args = sys.argv[1:]
if args == ['--version']:
    print('controlled-task-fixture 1')
    sys.exit(0)
wire = sys.stdin.read()
if KIND == 'antigravity':
    wire = json.loads(wire)['message']['content']
if '<request_file>' in wire:
    entry = json.loads(wire.split('<request_file>\n')[1].split('\n</request_file>')[0])
    wire = pathlib.Path(entry['path']).read_text()
context = json.loads(wire.split('<context>\n')[1].split('\n</context>')[0])
if context.get('decision_request'):
    response = dict(DECISION)
    response['evidence_refs'] = list(context['decision_request']['evidence'])
elif context.get('workspace_metadata_correction'):
    if KIND == 'codex':
        assert args[args.index('-s') + 1] == 'read-only'
    assert pathlib.Path('part.py').read_text() == 'value = 7\n'
    response = {'summary': 'corrected metadata for the retained files', 'recovery_request': None}
    if INVALID == 'correction':
        response = {'summary': 17}
elif context.get('workspace_authoring'):
    if KIND == 'codex':
        assert args[args.index('-s') + 1] == 'workspace-write'
    pathlib.Path('part.py').write_text('value = 7\n')
    pathlib.Path('tests').mkdir(exist_ok=True)
    pathlib.Path('tests/test_part.py').write_text('from part import value\ndef test_value(): assert value == 7\n')
    pathlib.Path('payload.bin').write_bytes(b'\x00\xff')
    response = {'summary': 'actual native script edit', 'recovery_request': None}
    if INVALID:
        response = {'summary': 17}
elif 'context_files' in context and not context.get('review_kind'):
    response = {'text_token': pathlib.Path(context['context_files'][0]).read_text(), 'image_token': ''}
else:
    if KIND == 'codex':
        assert args[args.index('-s') + 1] == 'read-only'
    assert pathlib.Path('part.py').read_text() == 'value = 7\n'
    response = dict(REVIEW)
    basis = context.get('controller_review_basis')
    if basis:
        criteria = basis['criteria']
        if isinstance(criteria, dict):
            criteria = json.loads(pathlib.Path(criteria['artifact']['location']).read_text())
        response['authority'] = {'version': 1, 'basis_hash': basis['hash'], 'candidate_hash': basis['candidate_hash'],
            'coverage': [{'criterion_id': row['id'], 'status': 'satisfied', 'reason': 'controlled fixture'} for row in criteria],
            'findings': [], 'choices_complete': True, 'requirements_preserved': True,
            'technical_choices': [], 'obligations': [], 'amendments': [], 'explanation': 'synthetic test review'}
        if basis.get('revision'):
            response['authority']['revision_dispositions'] = []
if KIND == 'codex':
    pathlib.Path(args[args.index('-o') + 1]).write_text(json.dumps(response))
    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))
else:
    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': response,
        'usage': {'input_tokens': 1, 'output_tokens': 1}, 'denied_actions': []}}))
''')
    binary.chmod(0o755)
    config = workflow.config.load().model_dump(mode="json")
    config["active_provider"] = kind
    config["providers"] = {kind: config["providers"][kind]}
    config["providers"][kind].update(binary=str(binary), environment={"CODEX_HOME": str(native)})
    config["providers"][kind]["profile_map"] = {level: {"model": "fixture", "effort": "high"}
                                               for level in ("balanced", "deep", "max")}
    write_json(workflow.config.path, config)
    transports = {}
    if kind == "antigravity":
        transport = AntigravityTransport()
        transport.native_home = lambda _: native
        transports[kind] = transport
    workflow.agent = ProviderRouter(workflow.config, workflow.store, workflow.sandbox, transports=transports)
    if invalid_metadata == "correction":
        from auto_agents_2.util import digest
        with pytest.raises(InvalidStructuredResponse):
            await workflow._task(rid, task, base, plan, {"specification": {}})
        with pytest.raises(RecoveryNeeded):
            await workflow._task(rid, task, base, plan, {"specification": {}})
        operation = "develop/task/T3/workspace/1/metadata-correction"
        failed = workflow.store.get(rid, "candidate-invalid-correction/" + digest(operation))
        assert failed["response"]["kind"] == "unaccepted_candidate_metadata_correction"
        assert workflow.artifacts.read(failed["response"])
        calls = [row["data"].get("operation") for row in workflow.store.events(rid) if row["kind"] == "agent.started"]
        assert calls.count(operation) == 1 and calls.count("develop/task/T3/workspace/1") == 1
        assert not prepared and not workflow.store.get(rid, "develop/task/T3").get("commit")
        return
    commit = await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/T3")
    assert saved["workspace"] in prepared
    assert saved["checks"][0]["exit_code"] == 0
    assert "value = 7" in git(workflow.project, "show", commit + ":part.py")
    assert not list((workflow.store.root / "processes").glob("*.json"))
    assert json.loads(workflow.config.path.read_text())["providers"][kind]["profile_map"]["deep"]["effort"] == "high"
    operations = [row["data"].get("operation", "") for row in workflow.store.events(rid) if row["kind"] == "agent.started"]
    assert sum(op == "develop/task/T3/workspace/1" for op in operations) == 1
    assert sum(op.endswith("/metadata-correction") for op in operations) == int(invalid_metadata)
