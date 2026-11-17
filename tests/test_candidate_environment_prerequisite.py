"""Known failed initial preparation is durable evidence, never retry authority."""
import asyncio
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_environment_prerequisite import (
    PREFIX,
    bind_question,
    finish,
    require,
    require_question,
    retain,
)
from auto_agents_2.candidate_workspace import CandidateRef, ExecutionBinding, execution_scope
from auto_agents_2.errors import EnvironmentCommandError
from auto_agents_2.faults import StateConflict


async def failed_case(tmp_path, monkeypatch, *, cut=False, after_command=None, after_output=None,
                      after_question=None, expected=asyncio.CancelledError):
    project = tmp_path / 'project'
    project.mkdir()
    workflow = engine(project, CodingAgent())
    commands, errors, produced = [], [], []

    async def fail(binding, *args):
        work = Path(binding.candidate.source)
        commands.append(binding)
        with execution_scope(binding, workflow.authoring.candidates):
            try:
                await workflow.environments._command(
                    [sys.executable, '-c', "print('UNKNOWN_PREPARATION_WITNESS'); raise SystemExit(7)"],
                    work, {}, [], [work])
            except EnvironmentCommandError as error:
                errors.append(error)
                if after_command:
                    after_command(workflow, binding, error)
                raise

    async def pause(question):
        raise asyncio.CancelledError('Original external prerequisite remains unanswered')

    put = workflow.artifacts.put
    def after_receipt(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_environment_prerequisite':
            produced.append(pointer)
            if after_output:
                after_output(workflow, body, pointer)
            if cut:
                raise asyncio.CancelledError('Actual registered failure artifact before publication')
        if kind == 'candidate_environment_question' and after_question:
            after_question(workflow, body, pointer)
        return pointer

    monkeypatch.setattr(workflow.environments, 'ensure_candidate', fail)
    monkeypatch.setattr(workflow, 'question_handler', pause)
    monkeypatch.setattr(workflow.artifacts, 'put', after_receipt)
    with pytest.raises(expected):
        await workflow.start(requirements_text='Add numbers')
    rid = workflow.store.current()['id']
    saved = workflow.store.get(rid, 'develop/task/T1')
    ref = CandidateRef.model_validate(saved['candidate'])
    assert len(commands) == len(errors) == 1
    assert len(produced) == (0 if after_command else 1)
    return workflow, rid, ref, commands, errors, produced


async def test_real_unknown_preparation_freezes_cleaned_failure_and_blocks_execution(tmp_path, monkeypatch):
    workflow, rid, ref, commands, errors, _ = await failed_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    body = require(workflow, ref, key)
    record = workflow.store.get(rid, key)
    data = workflow.authoring.candidates.record(ref)
    assert body['failure']['classification'] == 'unknown'
    assert body['failure']['exit_code'] == body['completion']['returncode'] == 7
    assert body['completion']['cleanup_confirmed'] is True
    assert workflow.store.get(rid, 'environment/prerequisite-wait') == body['wait']
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed'
    assert data['failed_preparation']['key'] == key and data['writer']['status'] == 'cleaned'
    assert not data.get('acceptance') and not data.get('pending_derivation')
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    budgets = workflow.store.task_origin_state(rid)
    def no_new_record(*args, **kwargs):
        pytest.fail('Completed failure proof cannot be recreated')
    monkeypatch.setattr(workflow.artifacts, 'put', no_new_record)
    assert retain(workflow, body['input'], errors[0]) == {'key': key, 'receipt': record['receipt']}
    candidates = workflow.authoring.candidates
    with pytest.raises(StateConflict, match='Failed preparation'):
        candidates.execution_binding(ref, [])
    with pytest.raises(StateConflict, match='Failed preparation'):
        candidates.authorize_execution(ref)
    with pytest.raises(StateConflict, match='Failed preparation'):
        candidates.accept(ref, {'summary': 'No acceptance', 'output_protocol': 'workspace-files-v1'})
    with pytest.raises(StateConflict, match='Failed preparation'):
        with execution_scope(ExecutionBinding.model_validate(body['input']['execution']), candidates):
            pass
    assert candidates.record(ref) == data and len(commands) == 1
    assert workflow.store.task_origin_state(rid) == budgets


async def test_original_preparation_question_is_bound_without_answer_or_retry_authority(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    pointer = workflow.store.get(rid, key + '/question')
    value = workflow.artifacts.json(pointer)
    pending = workflow.store.pending(rid)
    assert len(pending) == 1 and pending[0]['answer'] is None
    for field in ('artifact_hash', 'prompt', 'interaction'):
        assert pending[0][field] == value[field]
    assert pending[0]['key'] == value['question_key']
    assert value['wait'] == workflow.store.get(rid, 'environment/prerequisite-wait')
    assert value['failure'] == workflow.store.get(rid, key)['receipt']
    assert value['counter_before'] is None
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    def no_new_record(*args, **kwargs):
        pytest.fail('Question binding consumption cannot regenerate evidence or grant a retry')
    monkeypatch.setattr(workflow.artifacts, 'put', no_new_record)
    assert bind_question(workflow, rid, value['wait'], value['question_key'], value['prompt'], value['interaction']) == pointer
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        assert require_question(workflow, rid, ref, key, value, db=db) == pointer
    assert workflow.store.pending(rid) == pending
    assert workflow.store.get(rid, key + '/revalidation') is None
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed'
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1


async def test_registered_question_output_cut_recovers_without_new_material_or_preparation(tmp_path, monkeypatch):
    captured = {}
    def before_pointer(workflow, body, pointer):
        captured.update(body=deepcopy(body), pointer=pointer)
        raise asyncio.CancelledError('Original question artifact registered before pointer publication')
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch, after_question=before_pointer)
    key = PREFIX + ref.id
    assert captured and workflow.store.get(rid, key + '/question') is None
    assert workflow.store.pending(rid) == []
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    def no_put(*args, **kwargs):
        pytest.fail('Registered original question output cannot be recreated')
    async def no_work(*args, **kwargs):
        pytest.fail('Question record recovery cannot dispatch preparation or a model')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, 'ensure_candidate', no_work)
    monkeypatch.setattr(workflow.agent, 'invoke', no_work)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, key + '/question') == captured['pointer']
    pending = workflow.store.pending(rid)
    assert len(pending) == 1 and pending[0]['artifact_hash'] == captured['body']['artifact_hash']
    assert pending[0]['prompt'] == captured['body']['prompt'] and pending[0]['answer'] is None
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1


@pytest.mark.parametrize('damage', ['counter', 'wait', 'artifact'])
async def test_question_publication_preserves_pre_begin_drift_without_issuing_question(tmp_path, monkeypatch, damage):
    changed = {}
    def before_question_begin(workflow, body, pointer):
        rid = workflow.store.current()['id']
        changed.update(body=deepcopy(body), pointer=pointer)
        if damage == 'counter':
            slot = body['question_key'].rsplit('/', 1)[0]
            workflow.store.checkpoint(rid, slot, 47)
            changed['slot'] = slot
        elif damage == 'wait':
            from auto_agents_2.util import digest
            pending = deepcopy(body['wait'])
            pending['requirement']['reason'] = 'Concurrent external observation'
            pending['identity'] = digest([pending['reason_code'], pending['phase'], pending['requirement']])
            workflow.store.checkpoint(rid, 'environment/prerequisite-wait', pending)
            changed['wait'] = pending
        else:
            path = workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']
            path.unlink()
            changed['path'] = path
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch,
        after_question=before_question_begin, expected=StateConflict)
    assert changed and workflow.store.get(rid, PREFIX + ref.id + '/question') is None
    assert workflow.store.pending(rid) == [] and len(commands) == 1
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed'
    if damage == 'counter':
        assert workflow.store.get(rid, changed['slot']) == 47
    elif damage == 'wait':
        assert workflow.store.get(rid, 'environment/prerequisite-wait') == changed['wait']
    else:
        assert not changed['path'].exists()
    def no_put(*args, **kwargs):
        pytest.fail('Failed question publication cannot recreate evidence or refresh its source')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    body = changed['body']
    with pytest.raises(StateConflict):
        bind_question(workflow, rid, body['wait'], body['question_key'], body['prompt'], body['interaction'])
    assert workflow.store.get(rid, PREFIX + ref.id + '/question') is None


async def test_completed_question_evidence_loss_refuses_without_new_question_or_material(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    pointer = workflow.store.get(rid, key + '/question')
    body = workflow.artifacts.json(pointer)
    pending = workflow.store.pending(rid)
    path = workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']
    path.unlink()
    def no_put(*args, **kwargs):
        pytest.fail('Missing completed question evidence must not be rebuilt')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    with pytest.raises(StateConflict):
        bind_question(workflow, rid, body['wait'], body['question_key'], body['prompt'], body['interaction'])
    assert workflow.store.pending(rid) == pending and len(commands) == 1
    assert workflow.store.get(rid, key + '/question') == pointer
    assert not path.exists()


@pytest.mark.parametrize('damage', ['artifact', 'marker'])
async def test_completed_failure_loss_refuses_readonly_without_recreation(tmp_path, monkeypatch, damage):
    workflow, rid, ref, commands, errors, _ = await failed_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    body = require(workflow, ref, key)
    record = workflow.store.get(rid, key)
    candidates = workflow.authoring.candidates
    before_budget = workflow.store.task_origin_state(rid)
    if damage == 'artifact':
        pointer = record['receipt']
        path = workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']
        path.unlink()
    else:
        data = candidates.record(ref)
        data.pop('failed_preparation')
        workflow.store.checkpoint(rid, candidates._key(ref.id), data)
    after = candidates.record(ref)
    def forbidden(*args, **kwargs):
        pytest.fail('Lost completed failure evidence cannot authorize new capture, command or records')
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.environments, 'ensure_candidate', forbidden)
    for consumer in (lambda: require(workflow, ref, key), lambda: finish(workflow, ref, key),
                     lambda: retain(workflow, body['input'], errors[0])):
        with pytest.raises(StateConflict):
            consumer()
    with pytest.raises(StateConflict, match='Failed preparation'):
        candidates.execution_binding(ref, [])
    with pytest.raises(StateConflict, match='Failed preparation'):
        candidates.accept(ref, {'summary': 'No acceptance', 'output_protocol': 'workspace-files-v1'})
    assert candidates.record(ref) == after
    assert workflow.store.get(rid, key) == record
    assert workflow.store.task_origin_state(rid) == before_budget and len(commands) == 1
    if damage == 'artifact':
        assert not path.exists()


async def test_registered_failure_receipt_cut_resumes_original_wait_without_preparation(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, produced = await failed_case(tmp_path, monkeypatch, cut=True)
    key = PREFIX + ref.id
    assert workflow.store.get(rid, key)['phase'] == 'capturing'
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    candidates = workflow.authoring.candidates
    before = candidates.record(ref)
    budget = workflow.store.task_origin_state(rid)
    with pytest.raises(StateConflict, match='Failed preparation'):
        candidates.execution_binding(ref, [])
    put = workflow.artifacts.put
    def no_put(*args, **kwargs):
        pytest.fail('The registered original receipt must be consumed read-only')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    assert finish(workflow, ref, key) == {'key': key, 'receipt': produced[0]}
    body = require(workflow, ref, key)
    assert candidates.record(ref) == before
    assert workflow.store.task_origin_state(rid) == budget
    monkeypatch.setattr(workflow.artifacts, 'put', put)
    async def no_work(*args, **kwargs):
        pytest.fail('Recorded failure resume cannot rerun preparation or a model')
    monkeypatch.setattr(workflow.environments, 'ensure_candidate', no_work)
    monkeypatch.setattr(workflow.agent, 'invoke', no_work)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, 'environment/prerequisite-wait') == body['wait']
    assert len(workflow.store.pending(rid)) == 1
    assert len(commands) == 1 and candidates.record(ref) == before
    assert workflow.store.task_origin_state(rid) == budget


async def test_preawait_budget_input_cannot_be_refreshed_after_real_failure(tmp_path, monkeypatch):
    changed = {}
    def budget_after_command(workflow, binding, error):
        rid = binding.candidate.run
        counter = workflow.store.get(rid, 'rounds/T1')
        counter = {**counter, 'stalled': 47}
        workflow.store.checkpoint(rid, 'rounds/T1', counter)
        changed.update(counter=counter)
    workflow, rid, ref, commands, errors, _ = await failed_case(tmp_path, monkeypatch, after_command=budget_after_command)
    assert errors[0].command_completion['cleanup_confirmed'] is True
    assert workflow.store.get(rid, 'rounds/T1') == changed['counter']
    assert workflow.store.get(rid, PREFIX + ref.id) is None
    assert workflow.store.get(rid, PREFIX + ref.id + '/input') is None
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert not workflow.authoring.candidates.record(ref).get('failed_preparation')
    assert len(commands) == 1


@pytest.mark.parametrize('damage', ['receipt', 'log', 'budget', 'source'])
async def test_failure_receipt_final_cas_preserves_changed_source_budget_or_lost_evidence(tmp_path, monkeypatch, damage):
    changed = {}
    def before_final_begin(workflow, body, pointer):
        ref = CandidateRef.model_validate(body['input']['candidate'])
        if damage in {'receipt', 'log'}:
            item = pointer if damage == 'receipt' else body['failure']['logs'][0]
            path = workflow.artifacts.root / item['hash'][:2] / item['hash']
            path.unlink()
            changed['path'] = path
        elif damage == 'budget':
            counter = {**workflow.store.get(ref.run, 'rounds/T1'), 'stalled': 47}
            workflow.store.checkpoint(ref.run, 'rounds/T1', counter)
            changed['counter'] = counter
        else:
            path = Path(ref.source) / 'calc.py'
            path.write_text('USER_POSTIMAGE = 47\n')
            changed['path'] = path
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch, after_output=before_final_begin)
    key = PREFIX + ref.id
    record = workflow.store.get(rid, key)
    assert record['phase'] == 'capturing' and 'receipt' not in record
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert workflow.authoring.candidates.record(ref)['failed_preparation']['key'] == key
    if damage == 'budget':
        assert workflow.store.get(rid, 'rounds/T1') == changed['counter']
    elif damage == 'source':
        assert changed['path'].read_text() == 'USER_POSTIMAGE = 47\n'
    else:
        assert not changed['path'].exists()
    def no_new_record(*args, **kwargs):
        pytest.fail('Incomplete/changed failure proof cannot be replaced')
    monkeypatch.setattr(workflow.artifacts, 'put', no_new_record)
    with pytest.raises(StateConflict):
        finish(workflow, ref, key)
    assert workflow.store.get(rid, key) == record and len(commands) == 1
