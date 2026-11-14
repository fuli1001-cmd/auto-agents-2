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


@pytest.mark.parametrize('action', ['repair', 'recheck'])
async def test_failed_candidate_enters_normal_readonly_diagnosis_without_retry(tmp_path, monkeypatch, action):
    from auto_agents_2.provider_permissions import invocation_role
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    boundary, original, ref = await fail(case)
    marker = boundary.requirement.evidence['candidate_failed_generator']
    initial = workflow.authoring.candidates.record(ref)
    original_rounds = workflow.store.get(rid, 'rounds/T1')
    await workflow._wait_prerequisite(rid, boundary)
    active = workflow.store.get(rid, 'recovery/active')
    binding = active['failure']['evidence']['candidate_environment_failure']
    assert binding['candidate'] == ref.model_dump() and binding['observation'] == marker
    assert active['failure']['kind'] == 'environment' and not workflow.store.pending(rid)
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert saved['phase'] == 'rejected' and saved['author_input'] == original['author_input']
    assert saved['source_hash'] == binding['source_hash']
    invoke = workflow.agent.invoke
    seen = []
    async def diagnosis(stage, request, schema, work, run, operation, fresh=False, *, access=None):
        assert stage in {'decision', 'recovery_diagnosis'}
        assert work == Path(ref.source) and [work.stat().st_dev, work.stat().st_ino] == ref.directory_identity
        assert access.mode == 'read_only' and not access.lease and access.input_seal == binding['source']
        assert invocation_role(stage, access, workflow.authoring.candidates, run=rid,
                               operation=operation, attempt='controlled-readonly-diagnosis') == 'read_only'
        seen.append(stage)
        result = await invoke(stage, request, schema, work, run, operation, fresh, access=access)
        return result.model_copy(update={'action': action}) if stage == 'recovery_diagnosis' else result
    async def forbidden(*args, **kwargs):
        pytest.fail('Diagnosis is not permission to repeat installation or dispatch another writer')
    monkeypatch.setattr(workflow.agent, 'invoke', diagnosis)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    await workflow.recovery.resume(rid)
    assert seen == ['recovery_diagnosis'] and len(workflow.agent.diagnoses) == 1
    assert workflow.agent.implementations == 1 and workflow.store.get(rid, 'rounds/T1') == original_rounds
    saved = workflow.store.get(rid, 'develop/task/T1')
    permit = workflow.store.get(rid, saved['recovery_permit'])
    assert permit['phase'] == 'started' and permit['action']['action'] == action
    assert permit['outcome']['tasks'] == {} and permit['resolution_diagnosis']['diagnosis_permit']
    assert workflow.authoring.candidates.record(ref) == initial
    assert not saved.get('commit') and not initial.get('acceptance')
    if action == 'recheck':
        assert saved['observation_id'] == ['recheck', active['failure']['id'], active['attempt'], 'T1']
        assert saved['phase'] == 'reverify'


@pytest.mark.parametrize('drift', ['source', 'answer', 'new_budget', 'environment', 'capture', 'archive'])
async def test_failed_candidate_admission_cas_preserves_new_inputs(tmp_path, monkeypatch, drift):
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    boundary, saved, ref = await fail(case)
    marker = boundary.requirement.evidence['candidate_failed_generator']
    admit = workflow.store.admit_resolution_diagnosis
    retained = {}
    answered = []
    def compete(run, key, record, guards, updates, question_keys, questions):
        names = set(guards) | set(updates) | {key}
        if drift == 'source':
            (Path(ref.source) / '.ignored-output').write_bytes(b'\x00concurrent-user-input')
        elif drift == 'answer':
            question = workflow.store.request(rid, 'clarify/concurrent/0', 'Fixture requirement input', 'fixture-answer')
            workflow.store.answer(question['id'], 'Preserve the new user requirement')
            answered.append(question['id'])
        elif drift == 'new_budget':
            name = 'rounds/concurrent_origin'
            workflow.store.checkpoint(rid, name, {'round': 9, 'stalled': 2})
            names.add(name)
        elif drift == 'environment':
            name = 'candidate-environment/' + ref.id
            old = workflow.store.get(rid, name)
            workflow.store.checkpoint(rid, name, {**old, 'concurrent_unknown_outcome': True})
        elif drift == 'capture':
            old = workflow.store.get(rid, marker['key'])
            workflow.store.checkpoint(rid, marker['key'], {**old, 'phase': 'capturing'})
        else:
            receipt = workflow.artifacts.json(marker['receipt'])
            source = workflow.artifacts.json(receipt['source'])
            obj = source['entries']['package-lock.json']['object']
            (workflow.artifacts.root / obj['hash'][:2] / obj['hash']).unlink()
        retained.update({name: workflow.store.get(rid, name) for name in names})
        return admit(run, key, record, guards, updates, question_keys, questions)
    monkeypatch.setattr(workflow.store, 'admit_resolution_diagnosis', compete)
    with pytest.raises((StateConflict, FileNotFoundError, ValueError)):
        await workflow._wait_prerequisite(rid, boundary)
    assert retained and {name: workflow.store.get(rid, name) for name in retained} == retained
    assert workflow.store.get(rid, 'recovery/active') is None
    assert workflow.store.get(rid, 'develop/task/T1') == saved
    assert workflow.agent.implementations == 1 and not workflow.agent.diagnoses
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    if answered:
        assert workflow.store.question(answered[0])['answer'] == 'Preserve the new user requirement'
    if drift == 'source':
        assert (Path(ref.source) / '.ignored-output').read_bytes() == b'\x00concurrent-user-input'


@pytest.mark.parametrize('cut', ['admitted', 'provider_return', 'finish'])
@pytest.mark.parametrize('drift', ['task', 'state', 'answer', 'new_budget'])
async def test_diagnostic_consumer_and_authority_drift_cannot_dispatch(tmp_path, monkeypatch, cut, drift):
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    boundary, original, ref = await fail(case)
    await workflow._wait_prerequisite(rid, boundary)
    active = workflow.store.get(rid, 'recovery/active')
    binding = active['failure']['evidence']['candidate_environment_failure']
    original_counts = workflow.store.get(rid, 'rounds/T1')
    changed = {}
    answers = []
    def mutate():
        assert not changed and not answers
        if drift == 'answer':
            question = workflow.store.request(rid, 'clarify/during-diagnosis/0', 'Concurrent user input', 'fixture-answer')
            workflow.store.answer(question['id'], 'Retain this new answer')
            answers.append(question['id'])
        else:
            key = {'task': 'develop/task/T1', 'state': 'task_state/T1', 'new_budget': 'rounds/new-origin'}[drift]
            previous = workflow.store.get(rid, key, {})
            value = ({**previous, 'revision': previous.get('revision', 0) + 1} if drift == 'state' else
                     {'round': 7, 'stalled': 2} if drift == 'new_budget' else
                     {**previous, 'concurrent_task_replacement': True})
            workflow.store.checkpoint(rid, key, value)
            changed[key] = value
    invoke, finish = workflow.agent.invoke, workflow.store.finish_recovery
    async def after_provider(*args, **kwargs):
        result = await invoke(*args, **kwargs)
        if args[0] == 'recovery_diagnosis':
            mutate()
        return result
    def before_finish(*args, **kwargs):
        mutate()
        return finish(*args, **kwargs)
    if cut == 'admitted':
        mutate()
    elif cut == 'provider_return':
        monkeypatch.setattr(workflow.agent, 'invoke', after_provider)
    else:
        monkeypatch.setattr(workflow.store, 'finish_recovery', before_finish)
    with pytest.raises(StateConflict):
        await workflow.recovery.resume(rid)
    assert {key: workflow.store.get(rid, key) for key in changed} == changed
    if answers:
        assert workflow.store.question(answers[0])['answer'] == 'Retain this new answer'
    assert workflow.store.get(rid, 'rounds/T1') == original_counts
    assert workflow.agent.implementations == 1
    owner = workflow.store.get(rid, binding['owner'])
    assert owner['phase'] == 'admitted'
    with workflow.store.connect() as db:
        permits = workflow.store.checkpoint_rows_db(db, rid, prefix='recovery/permits/')
    own = [(key, value) for key, value in permits if value.get('authority_failure', {}).get('evidence', {}).get(
        'candidate_environment_failure') == binding]
    assert not any(value.get('outcome', {}).get('expected_tasks') for _, value in own)
    if cut != 'finish':
        assert not any(value['phase'] == 'completed' or value['action']['action'] != 'diagnose' for _, value in own)
    for key, value in own:
        if value['action']['action'] != 'diagnose':
            with pytest.raises(StateConflict):
                workflow.recovery_policy.validate_consumption(rid, key)
    assert workflow.store.get(rid, 'recovery/completed/' + active['failure']['id'] + '/' + str(active['attempt'])) is None
    assert len(workflow.agent.diagnoses) == (0 if cut == 'admitted' else 1)


async def test_failed_source_privacy_drift_blocks_before_file_read(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_failure as failure_module
    from auto_agents_2.util import write_json
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    boundary, saved, ref = await fail(case)
    marker = boundary.requirement.evidence['candidate_failed_generator']
    record = workflow.store.get(rid, marker['key'])
    configuration = workflow.config.load().model_dump(mode='json')
    configuration['sensitive_paths'] = ['package.json']
    write_json(workflow.config.path, configuration)
    def forbidden(*args, **kwargs):
        pytest.fail('Changed privacy must be rejected before collecting any source body')
    monkeypatch.setattr(failure_module, 'collect', forbidden)
    with pytest.raises(StateConflict, match='privacy policy changed'):
        require_failure(workflow.authoring.candidates, ref, marker['key'])
    assert workflow.store.get(rid, marker['key']) == record
    assert workflow.config.load().sensitive_paths == ['package.json']
    assert workflow.agent.implementations == 1 and not workflow.agent.diagnoses


@pytest.mark.parametrize('action', ['repair', 'recheck'])
async def test_failed_dispatch_cannot_substitute_recheck_observation_id(tmp_path, monkeypatch, action):
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    boundary, saved, ref = await fail(case)
    await workflow._wait_prerequisite(rid, boundary)
    before = workflow.store.get(rid, 'develop/task/T1')
    counts = workflow.store.get(rid, 'rounds/T1')
    respond = workflow.agent._respond
    async def choice(stage, *args, **kwargs):
        result = await respond(stage, *args, **kwargs)
        return result.model_copy(update={'action': action}) if stage == 'recovery_diagnosis' else result
    finish = workflow.store.finish_recovery
    def wrong_observation(run, updates, pending, **kwargs):
        changed = copy.deepcopy(updates)
        changed['develop/task/T1']['observation_id'] = ['recheck', 'unrelated-failure', 99, 'T1']
        return finish(run, changed, pending, **kwargs)
    monkeypatch.setattr(workflow.agent, '_respond', choice)
    monkeypatch.setattr(workflow.store, 'finish_recovery', wrong_observation)
    with pytest.raises(StateConflict):
        await workflow.recovery.resume(rid)
    assert workflow.store.get(rid, 'develop/task/T1') == before
    assert workflow.store.get(rid, 'rounds/T1') == counts and workflow.agent.implementations == 1
    assert workflow.authoring.candidates.record(ref)['pending_derivation']
