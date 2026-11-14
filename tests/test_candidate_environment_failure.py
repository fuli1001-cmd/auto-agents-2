"""Failed generator observations never become successful derivations or retries."""
import asyncio
import copy
from pathlib import Path

import pytest
from test_unknown_resolution_diagnosis import configured_case

from auto_agents_2.candidate_environment_failure import require_failure, retain_lock_failure
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.environment import Environment
from auto_agents_2.faults import HumanIntervention, StateConflict
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import WorkspaceManager


def prepared(tmp_path):
    manager = WorkspaceManager(tmp_path)
    manager.initialize()
    ignore = tmp_path / '.gitignore'
    ignore.write_text((ignore.read_text() if ignore.exists() else '') + '\n.ignored-output\n')
    manager.checkpoint(tmp_path, 'refs/aa2/fixture/ignored-source', 'fixture ignored source input')
    workflow, rid, plan, base, context = configured_case(tmp_path)
    # The installer is synthetic; actual launch, mounts and cleanup use bwrap.
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.environments.sandbox = workflow.sandbox
    workflow.verifier.sandbox = workflow.sandbox
    return workflow, rid, plan, base, context


async def fail(case):
    workflow, rid, plan, base, context = case
    with pytest.raises(HumanIntervention) as observed:
        await workflow._observed_task(rid, plan.tasks[0], base, plan, context)
    saved = workflow.store.get(rid, 'develop/task/T1')
    ref = CandidateRef.model_validate(saved['candidate'])
    return observed.value, saved, ref


async def test_real_managed_lock_failure_keeps_complete_source_without_execution(tmp_path, monkeypatch):
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    boundary, saved, ref = await fail(case)
    marker = boundary.requirement.evidence['candidate_failed_generator']
    candidates = workflow.authoring.candidates
    data = candidates.record(ref)
    receipt = require_failure(candidates, ref, marker['key'])
    source = workflow.artifacts.json(receipt['source'])
    assert source['entries']['package-lock.json']['kind'] == 'file'
    assert workflow.artifacts.bytes(source['entries']['package-lock.json']['object']) == b''
    assert [row['path'] for row in receipt['delta']] == ['package-lock.json']
    assert receipt['unexpected_paths'] == []
    assert receipt['input']['cleanup']['status'] == 'cleaned'
    assert receipt['input']['cleanup']['returncode'] == receipt['input']['failure']['exit_code'] == 1
    assert data['pending_derivation'] == receipt['input']['intent']
    assert data['ref'] == ref.model_dump() and data['derivations'] == receipt['input']['candidate_record']['derivations']
    assert not data.get('acceptance') and workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert not list((workflow.store.root / 'processes').glob('*.json'))
    before = copy.deepcopy(data)
    async def no_repeat(*args, **kwargs):
        pytest.fail('Failed or unfinished installation cannot replay its native command')
    monkeypatch.setattr(workflow.environments, '_command', no_repeat)
    with pytest.raises(StateConflict):
        await workflow._observed_task(rid, plan.tasks[0], base, plan, context)
    assert candidates.record(ref) == before
    assert workflow.agent.implementations == 1 and workflow.store.get(rid, 'rounds/T1')['round'] == 1
    with pytest.raises(StateConflict):
        candidates.execution_binding(ref, [])


async def test_missing_cleanup_proof_does_not_capture_or_retry(tmp_path, monkeypatch):
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    command = workflow.environments._command
    async def lost_cleanup(*args, **kwargs):
        try:
            return await command(*args, **kwargs)
        finally:
            if kwargs.get('completion') is not None:
                kwargs['completion'].clear()  # Fault: caller lacks the actual cleanup result.
    monkeypatch.setattr(workflow.environments, '_command', lost_cleanup)
    boundary, saved, ref = await fail(case)
    assert 'candidate_failed_generator' not in boundary.requirement.evidence
    data = workflow.authoring.candidates.record(ref)
    assert data['pending_derivation'] and not data.get('failed_derivation')
    with pytest.raises(StateConflict):
        await workflow._observed_task(rid, plan.tasks[0], base, plan, context)
    assert workflow.authoring.candidates.record(ref) == data
    assert workflow.agent.implementations == 1 and workflow.store.get(rid, 'rounds/T1')['round'] == 1


async def test_interrupted_failure_capture_cannot_rediscover_changed_scene(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_failure as failure_module
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    calls = []
    def interrupted(*args, **kwargs):
        calls.append(1)
        raise asyncio.CancelledError('Failure command persisted, source capture outcome unknown')
    monkeypatch.setattr(failure_module, 'collect', interrupted)
    with pytest.raises(asyncio.CancelledError):
        await workflow._observed_task(rid, plan.tasks[0], base, plan, context)
    with workflow.store.connect() as db:
        rows = workflow.store.checkpoint_rows_db(db, rid, prefix='candidate-failed-generator/')
    assert len(rows) == 1 and rows[0][1]['phase'] == 'capturing'
    key, record = rows[0]
    original = record['input']
    ref = CandidateRef.model_validate(original['candidate'])
    (Path(ref.source) / 'package-lock.json').write_text('preserve this later user postimage\n')
    raw = original['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    with pytest.raises(StateConflict, match='unknown or changed'):
        retain_lock_failure(workflow.authoring.candidates, ref, original['intent'], original['failure'],
                            original['cleanup'], environment)
    assert calls == [1] and workflow.store.get(rid, key) == record
    assert (Path(ref.source) / 'package-lock.json').read_text() == 'preserve this later user postimage\n'
    assert workflow.agent.implementations == 1 and workflow.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('damage', ['bytes', 'mode', 'ignored_binary', 'receipt'])
async def test_completed_failure_scene_drift_never_refreshes_receipt(tmp_path, monkeypatch, damage):
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    boundary, saved, ref = await fail(case)
    key = boundary.requirement.evidence['candidate_failed_generator']['key']
    record = workflow.store.get(rid, key)
    work = Path(ref.source)
    if damage == 'bytes':
        (work / 'package-lock.json').write_text('changed')
    elif damage == 'mode':
        (work / 'package-lock.json').chmod(0o600)
    elif damage == 'ignored_binary':
        (work / '.ignored-output').write_bytes(b'\x00\xff\x01')
    else:
        altered = copy.deepcopy(record)
        altered['input']['cleanup']['returncode'] = 0
        workflow.store.checkpoint(rid, key, altered)
        record = altered
    with pytest.raises(StateConflict):
        require_failure(workflow.authoring.candidates, ref, key)
    assert workflow.store.get(rid, key) == record
    assert workflow.agent.implementations == 1 and workflow.store.get(rid, 'rounds/T1')['round'] == 1


async def test_unowned_binary_delta_is_preserved_without_generator_scope_credit(tmp_path, monkeypatch):
    from auto_agents_2.errors import EnvironmentCommandError
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    command = workflow.environments._npm_command
    async def concurrent_source(*args, **kwargs):
        try:
            return await command(*args, **kwargs)
        except EnvironmentCommandError:
            # Fault injection after native cleanup: an unrelated user postimage
            # is observed, never attributed to the permitted lock generator.
            (args[1] / '.ignored-output').write_bytes(b'\x00\xffuser-postimage')
            raise
    monkeypatch.setattr(workflow.environments, '_npm_command', concurrent_source)
    boundary, saved, ref = await fail(case)
    receipt = require_failure(workflow.authoring.candidates, ref,
        boundary.requirement.evidence['candidate_failed_generator']['key'])
    assert receipt['unexpected_paths'] == ['.ignored-output']
    source = workflow.artifacts.json(receipt['source'])
    assert workflow.artifacts.bytes(source['entries']['.ignored-output']['object']) == b'\x00\xffuser-postimage'
    assert (Path(ref.source) / '.ignored-output').read_bytes() == b'\x00\xffuser-postimage'
    with pytest.raises(StateConflict):
        workflow.authoring.candidates.execution_binding(ref, [])
    assert not workflow.authoring.candidates.record(ref).get('acceptance')


@pytest.mark.parametrize('name', ['package-lock.json', '.ignored-output'])
@pytest.mark.parametrize('damage', ['missing', 'corrupt'])
async def test_failed_file_archive_loss_cannot_be_repaired_from_live_source(tmp_path, monkeypatch, name, damage):
    from auto_agents_2 import candidate_environment_failure as failure_module
    from auto_agents_2.errors import EnvironmentCommandError
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    command = workflow.environments._npm_command
    async def include_binary(*args, **kwargs):
        try:
            return await command(*args, **kwargs)
        except EnvironmentCommandError:
            (args[1] / '.ignored-output').write_bytes(b'\x00\xffpreserved-failure')
            raise
    monkeypatch.setattr(workflow.environments, '_npm_command', include_binary)
    boundary, saved, ref = await fail(case)
    key = boundary.requirement.evidence['candidate_failed_generator']['key']
    candidates = workflow.authoring.candidates
    record = workflow.store.get(rid, key)
    receipt = require_failure(candidates, ref, key)
    snapshot = workflow.artifacts.json(receipt['source'])
    obj = snapshot['entries'][name]['object']
    archive = workflow.artifacts.root / obj['hash'][:2] / obj['hash']
    source_bytes = (Path(ref.source) / name).read_bytes()
    if damage == 'missing':
        archive.unlink()
    else:
        archive.write_bytes(b'corrupt retained object')
    collector = failure_module.collect
    def readonly_scan(*args, **kwargs):
        assert len(args) == 1 and not kwargs.get('artifacts'), 'Do not archive the current scene as replacement evidence'
        return collector(*args, **kwargs)
    def no_archive(*args, **kwargs):
        pytest.fail('Missing or corrupt immutable evidence must not be recreated')
    monkeypatch.setattr(failure_module, 'collect', readonly_scan)
    monkeypatch.setattr(candidates.artifacts, 'put', no_archive)
    monkeypatch.setattr(candidates.artifacts, 'put_stream', no_archive)
    data = candidates.record(ref)
    with pytest.raises((FileNotFoundError, ValueError, StateConflict)):
        require_failure(candidates, ref, key)
    original = record['input']
    raw = original['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    with pytest.raises((FileNotFoundError, ValueError, StateConflict)):
        retain_lock_failure(candidates, ref, original['intent'], original['failure'], original['cleanup'], environment)
    assert workflow.store.get(rid, key) == record and candidates.record(ref) == data
    assert (Path(ref.source) / name).read_bytes() == source_bytes
    assert (not archive.exists()) if damage == 'missing' else archive.read_bytes() == b'corrupt retained object'
    assert workflow.agent.implementations == 1 and workflow.store.get(rid, 'rounds/T1')['round'] == 1
