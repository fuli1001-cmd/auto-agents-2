"""Actual initial Conda failure is evidence, never admission to retry or edit."""
import sys
from pathlib import Path

import pytest
from authority_review_fixtures import seed_original
from test_delivery import commit
from test_manifest_references import plan as source_plan
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_initial_resolution import KIND, PREFIX, finish
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.environment import EnvironmentManager
from auto_agents_2.faults import StateConflict
from auto_agents_2.util import write_json


def prepared(tmp_path, *, manifest_scope=False):
    project = tmp_path / 'project'
    project.mkdir()
    workflow = engine(project, CodingAgent())
    executable = tmp_path / 'fixture-conda'
    executable.write_text(f'#!{sys.executable}\nimport sys\nprint("PackagesNotFoundError: missing fixture")\nsys.exit(1)\n')
    executable.chmod(0o755)
    config = workflow.config.load().model_dump(mode='json')
    config['environment']['conda'] = str(executable)
    write_json(workflow.config.path, config)
    (project / 'environment.yml').write_text('dependencies:\n  - python=3.12\n')
    commit(project)
    rid = workflow.store.admit('Initial resolver source observation', {})['id']
    seed_original(workflow, rid)
    plan = source_plan(environment_file='environment.yml')
    if manifest_scope:
        plan.tasks[0].allowed_paths.append('environment.yml')
    workflow.store.checkpoint(rid, 'plan', plan.model_dump())
    base = workflow.workspaces.committed_baseline(rid, 'main')
    workflow.workspaces.allocate(rid, 'integration', base)
    # Real environment management and child process; synthetic executable and
    # scenario agents. This is not an installed/native capability observation.
    workflow.environments = EnvironmentManager(workflow.config, workflow.sandbox)
    return workflow, rid, plan, base


async def captured(workflow, rid, plan, base, monkeypatch):
    """Stop after real source-receipt completion, before the next owner consumes it."""
    import asyncio

    from auto_agents_2 import candidate_initial_resolution
    completed = candidate_initial_resolution.finish

    def after_completion(*args):
        completed(*args)
        raise asyncio.CancelledError('Real source producer completed; diagnosis handover has not begun')

    with monkeypatch.context() as patch:
        patch.setattr(candidate_initial_resolution, 'finish', after_completion)
        with pytest.raises(asyncio.CancelledError):
            await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})


async def test_actual_initial_resolver_failure_is_retained_and_blocks_formal_use(tmp_path, monkeypatch):
    workflow, rid, plan, base = prepared(tmp_path)
    await captured(workflow, rid, plan, base, monkeypatch)
    saved = workflow.store.get(rid, 'develop/task/T1')
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    record = workflow.store.get(rid, key)
    assert record['phase'] == 'completed'
    assert workflow.artifacts.json(record['receipt']) == record['input']
    failure = record['input']['failure']
    completion = record['input']['completion']
    assert failure['classification'] == 'declared_resolution'
    assert completion['observation'] == failure and completion['cleanup_confirmed'] is True
    assert failure['exit_code'] == completion['returncode'] == 1
    assert failure['cwd'] == ref.source and failure['capture_status'] == 'complete'
    assert not Path(completion['cleanup_record']).exists()
    assert any(b'PackagesNotFoundError' in workflow.artifacts.bytes(pointer) for pointer in failure['logs'])
    candidates = workflow.authoring.candidates
    data = candidates.record(ref)
    assert data['failed_initial_resolution']['key'] == key
    assert data['writer']['status'] == 'cleaned' and data['author_seal'] == ref.seal
    candidates.verify_seal(ref, ref.seal)

    async def no_repeat(*args, **kwargs):
        pytest.fail('Completed failure cannot rerun installation or authoring')

    monkeypatch.setattr(workflow.environments, '_command', no_repeat)
    monkeypatch.setattr(workflow.authoring, 'generate', no_repeat)
    def no_record(*args, **kwargs):
        pytest.fail('Completed receipt consumption cannot reproduce artifacts')
    monkeypatch.setattr(workflow.artifacts, 'put', no_record)
    assert finish(workflow, key, rid) == record['receipt']
    for action in (lambda: candidates.execution_binding(ref, []),
                   lambda: candidates.accept(ref, {'summary': 'must refuse'}),
                   lambda: candidates.begin_write(ref, attempt='must-not-reserve')):
        with pytest.raises(StateConflict, match='Initial resolver failure'):
            action()
    assert candidates.record(ref) == data
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    assert not workflow.store.get(rid, 'recovery/active')
    assert not data.get('acceptance') and not saved.get('checks') and not saved.get('commit')


@pytest.mark.parametrize('damage', ['source', 'origin', 'receipt', 'log', 'seal_object', 'marker'])
async def test_retained_initial_resolution_proof_loss_never_reexecutes_or_recaptures(tmp_path, monkeypatch, damage):
    workflow, rid, plan, base = prepared(tmp_path)
    await captured(workflow, rid, plan, base, monkeypatch)
    ref = CandidateRef.model_validate(workflow.store.get(rid, 'develop/task/T1')['candidate'])
    key = PREFIX + ref.id
    record = workflow.store.get(rid, key)
    if damage == 'source':
        (Path(ref.source) / 'calc.py').write_text('preserve this later source\n')
    elif damage == 'origin':
        workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
    elif damage in {'receipt', 'log', 'seal_object'}:
        pointer = (record['receipt'] if damage == 'receipt' else record['input']['failure']['logs'][0]
            if damage == 'log' else workflow.artifacts.json(ref.seal)['entries']['calc.py']['object'])
        (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    else:
        data = workflow.authoring.candidates.record(ref)
        del data['failed_initial_resolution']
        workflow.store.checkpoint(rid, 'workspace-candidate/' + ref.id, data)
        with pytest.raises(StateConflict, match='Initial resolver failure'):
            workflow.authoring.candidates.execution_binding(ref, [])

    def forbidden(*args, **kwargs):
        pytest.fail('Lost original failure evidence must not be rebuilt')
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    for _ in range(2):
        with pytest.raises(StateConflict):
            finish(workflow, key, rid)
    assert workflow.store.get(rid, key) == record
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    if damage == 'source':
        assert (Path(ref.source) / 'calc.py').read_text() == 'preserve this later source\n'
    if damage == 'origin':
        assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}


@pytest.mark.parametrize('drift', ['answer', 'origin', 'candidate'])
async def test_initial_resolution_receipt_return_drift_cannot_publish_completed(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base = prepared(tmp_path)
    put = workflow.artifacts.put
    replacements = []

    def change_after_artifact(value, kind='document'):
        pointer = put(value, kind)
        if kind == KIND:
            ref = CandidateRef.model_validate(value['input']['candidate'])
            if drift == 'answer':
                question = workflow.store.request(rid, 'clarify/91/0', 'New fixture input', 'frozen-input')
                workflow.store.answer(question['id'], 'Preserve this submitted answer')
                replacements.append(lambda: workflow.store.question(question['id'])['answer'] == 'Preserve this submitted answer')
            else:
                key = 'rounds/another-origin' if drift == 'origin' else 'workspace-candidate/' + ref.id
                changed = ({'round': 9, 'stalled': 7} if drift == 'origin' else
                    {**workflow.store.get(rid, key), 'concurrent': 'Preserve candidate control replacement'})
                workflow.store.checkpoint(rid, key, changed)
                replacements.append(lambda: workflow.store.get(rid, key) == changed)
        return pointer

    monkeypatch.setattr(workflow.artifacts, 'put', change_after_artifact)
    with pytest.raises(StateConflict, match='source, producer, authority or budgets changed'):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert len(replacements) == 1 and replacements[0]()
    ref = CandidateRef.model_validate(workflow.store.get(rid, 'develop/task/T1')['candidate'])
    record = workflow.store.get(rid, PREFIX + ref.id)
    assert record['phase'] == 'recording' and not record.get('receipt')
    assert not workflow.store.get(rid, 'recovery/active')
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    with pytest.raises(StateConflict, match='Initial resolver failure'):
        workflow.authoring.candidates.execution_binding(ref, [])


@pytest.mark.parametrize('cut', ['before_put', 'after_put'])
async def test_known_resolver_observation_recording_restart_does_not_repeat_command(tmp_path, monkeypatch, cut):
    import asyncio

    workflow, rid, plan, base = prepared(tmp_path)
    put = workflow.artifacts.put
    reached = []

    def interrupted(value, kind='document'):
        if kind != KIND:
            return put(value, kind)
        reached.append(True)
        if cut == 'after_put':
            put(value, kind)
        raise asyncio.CancelledError('Known command/source observed; deterministic receipt publication interrupted')

    with monkeypatch.context() as patch:
        patch.setattr(workflow.artifacts, 'put', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert reached == [True]
    ref = CandidateRef.model_validate(workflow.store.get(rid, 'develop/task/T1')['candidate'])
    key = PREFIX + ref.id
    record = workflow.store.get(rid, key)
    assert record['phase'] == 'recording'
    candidates = workflow.authoring.candidates
    for action in (lambda: candidates.execution_binding(ref, []),
                   lambda: candidates.accept(ref, {'summary': 'must refuse'})):
        with pytest.raises(StateConflict, match='Initial resolver failure'):
            action()

    def forbidden(*args, **kwargs):
        pytest.fail('Known resolver command/author or completed receipt cannot replay')
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    if cut == 'after_put':
        monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    pointer = finish(workflow, key, rid)
    assert workflow.artifacts.json(pointer) == record['input']
    assert finish(workflow, key, rid) == pointer
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('drift', ['origin', 'candidate'])
async def test_initial_resolution_first_reservation_preserves_concurrent_controls(tmp_path, monkeypatch, drift):
    from auto_agents_2 import candidate_initial_resolution

    workflow, rid, plan, base = prepared(tmp_path)
    observed = candidate_initial_resolution._observed
    replacements = []

    def after_observation(engine, value):
        ref = observed(engine, value)
        if not replacements:
            key = 'rounds/another-origin' if drift == 'origin' else 'workspace-candidate/' + ref.id
            changed = ({'round': 9, 'stalled': 7} if drift == 'origin' else
                {**workflow.store.get(rid, key), 'concurrent': 'Preserve before-reservation replacement'})
            workflow.store.checkpoint(rid, key, changed)
            replacements.append((key, changed))
        return ref

    monkeypatch.setattr(candidate_initial_resolution, '_observed', after_observation)
    with pytest.raises(StateConflict, match='before its original source reservation'):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert len(replacements) == 1
    key, changed = replacements[0]
    assert workflow.store.get(rid, key) == changed
    ref = CandidateRef.model_validate(workflow.store.get(rid, 'develop/task/T1')['candidate'])
    assert workflow.store.get(rid, PREFIX + ref.id) is None
    assert not workflow.authoring.candidates.record(ref).get('failed_initial_resolution')
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
