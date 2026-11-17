"""Actual preparation-to-task handover; no extra author or acceptance."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan


async def test_normal_task_environment_handoff_is_atomic_source_bound_and_readonly_on_reentry(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_task as task_owner

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key, operation = PREFIX + ref.id, 'develop/task/T1'
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    original, calls = task_owner.publish_ready, []
    def after_handoff(*args):
        result = original(*args)
        if result:
            calls.append(True)
            raise asyncio.CancelledError('Actual normal task consumer and producer committed before checks')
        return result
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(task_owner, 'publish_ready', after_handoff)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert calls == [True]
    saved = workflow.store.get(rid, operation)
    pointer = workflow.store.get(rid, key + '/task-handoff')
    producer = workflow.artifacts.json(pointer)
    assert saved == producer['after']
    assert saved['phase'] == 'execution_ready' and saved['candidate'] == ref.model_dump()
    assert saved == {**producer['before'], 'candidate': ref.model_dump(), 'phase': 'execution_ready'}
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1
    receipt = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    raw = receipt['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    task = parse_plan(workflow.store.get(rid, 'plan')).tasks[0]
    def no_write(*args, **kwargs):
        pytest.fail('Completed handover must not checkpoint, publish or execute again')
    monkeypatch.setattr(workflow.artifacts, 'put', no_write)
    monkeypatch.setattr(workflow.store, 'checkpoints', no_write)
    monkeypatch.setattr(workflow.environments, '_command', no_write)
    assert original(workflow, rid, task, saved, environment, receipt) is True
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def test_normal_task_handoff_final_budget_drift_does_not_publish_consumer_or_reset_budget(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    before = workflow.store.get(rid, 'develop/task/T1')
    put, changes = workflow.artifacts.put, []
    def before_final(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_preparation_task_handoff':
            changed = workflow.store.get(rid, 'rounds/T1')
            changed['stalled'] = 47
            workflow.store.checkpoint(rid, 'rounds/T1', changed)
            changes.append(changed)
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.artifacts, 'put', before_final)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert changes and workflow.store.get(rid, 'rounds/T1') == changes[0]
    assert workflow.store.get(rid, key + '/task-handoff') is None
    assert workflow.store.get(rid, 'develop/task/T1') == before
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'completed'
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    assert len(commands) == 1


async def test_task_handoff_record_and_consumer_interruptions_resume_once_then_evidence_loss_refuses(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_task as task_owner

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key, operation = PREFIX + ref.id, 'develop/task/T1'
    before = workflow.store.get(rid, operation)
    budgets = workflow.store.task_origin_state(rid)
    put, produced = workflow.artifacts.put, []
    def after_registered(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_preparation_task_handoff':
            produced.append(pointer)
            raise asyncio.CancelledError('Actual handover artifact registered, consumer not published')
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.artifacts, 'put', after_registered)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(produced) == 1
    assert workflow.store.get(rid, operation) == before
    assert workflow.store.get(rid, key + '/task-handoff') is None
    launch = workflow.store.get(rid, key + '/metadata-launch')
    def no_put(*args, **kwargs):
        pytest.fail('All completed preparation artifacts must be reused')
    async def no_command(*args, **kwargs):
        pytest.fail('Task handover recovery cannot repeat metadata or installation')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    original_put, cuts = workflow.store._put, []
    def after_both(db, run, slot, body):
        result = original_put(db, run, slot, body)
        if slot == key + '/task-handoff':
            assert body == produced[0]
            assert workflow.store.checkpoint_get_db(db, run, operation)['phase'] == 'execution_ready'
            cuts.append(True)
            raise asyncio.CancelledError('Both actual handover/consumer writes before transaction commit')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_both)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert cuts == [True]
    assert workflow.store.get(rid, operation) == before
    assert workflow.store.get(rid, key + '/task-handoff') is None
    monkeypatch.setattr(workflow.store, '_put', original_put)
    original_publish = task_owner.publish_ready
    def after_committed(*args):
        result = original_publish(*args)
        if result:
            raise asyncio.CancelledError('Same original producer finally published before formal checks')
        return result
    monkeypatch.setattr(task_owner, 'publish_ready', after_committed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, key + '/task-handoff') == produced[0]
    assert workflow.store.get(rid, operation)['phase'] == 'execution_ready'
    assert workflow.store.get(rid, key + '/metadata-launch') == launch
    assert workflow.store.task_origin_state(rid) == budgets
    assert len(commands) == 1
    pointer = produced[0]
    (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    receipt = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    raw = receipt['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    task = parse_plan(workflow.store.get(rid, 'plan')).tasks[0]
    saved = workflow.store.get(rid, operation)
    with pytest.raises(StateConflict):
        original_publish(workflow, rid, task, saved, environment, receipt)
    assert workflow.store.get(rid, operation) == saved
    assert workflow.store.get(rid, key + '/task-handoff') == pointer


async def test_actual_tested_task_publication_and_normal_restart_consume_same_checks_without_writer(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_task as task_owner

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    original, calls = task_owner.publish_tested, []
    def after_publication(*args):
        value = original(*args)
        calls.append(value)
        raise asyncio.CancelledError('Actual normal tested consumer published before independent review')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(task_owner, 'publish_tested', after_publication)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(calls) == 1
    tested = workflow.store.get(rid, 'develop/task/T1')
    assert tested == calls[0] and tested['phase'] == 'tested'
    assert tested['checks'] == workflow.store.get(rid, key + '/task-checks')['checks']
    assert tested['checks'][0]['process_exit_code'] == tested['checks'][0]['exit_code'] == 0
    assert tested['checks'][0]['tests'] == 1
    pointer = workflow.store.get(rid, key + '/task-tested')
    assert workflow.artifacts.json(pointer)['after'] == tested
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    async def no_checks(*args, **kwargs):
        pytest.fail('Normal tested restart must consume the existing verifier and task producer')
    def no_put(*args, **kwargs):
        pytest.fail('Normal tested restart must not rebuild any completed evidence')
    def no_ready(*args, **kwargs):
        pytest.fail('Normal tested restart must not downgrade to execution_ready')
    monkeypatch.setattr(workflow, '_checks', no_checks)
    monkeypatch.setattr(workflow.environments, '_command', no_checks)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(task_owner, 'publish_ready', no_ready)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert calls == [tested, tested]
    assert workflow.store.get(rid, 'develop/task/T1') == tested
    assert workflow.store.get(rid, key + '/task-tested') == pointer
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1


@pytest.mark.parametrize('boundary', ['record', 'report', 'budget'])
async def test_tested_consumer_record_transaction_recovery_and_final_proof_cas(tmp_path, monkeypatch, boundary):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_task as task_owner

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key, operation = PREFIX + ref.id, 'develop/task/T1'
    put, produced, changes = workflow.artifacts.put, [], []
    def before_transaction(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_preparation_task_tested':
            produced.append((body, pointer))
            if boundary == 'record':
                raise asyncio.CancelledError('Actual tested artifact registered before consumer transaction')
            if boundary == 'report':
                report = body['observation']['checks'][0]['report']
                path = workflow.artifacts.root / report['hash'][:2] / report['hash']
                path.unlink()
                changes.append(path)
            else:
                value = workflow.store.get(rid, 'rounds/T1')
                value['stalled'] = 47
                workflow.store.checkpoint(rid, 'rounds/T1', value)
                changes.append(value)
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.artifacts, 'put', before_transaction)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(produced) == 1
    body, pointer = produced[0]
    assert workflow.store.get(rid, operation) == body['before']
    assert workflow.store.get(rid, key + '/task-tested') is None
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(commands) == 1
    if boundary != 'record':
        assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
        if boundary == 'report':
            assert not changes[0].exists()
            assert workflow.store.get(rid, key + '/task-checks') == body['observation']
        else:
            assert workflow.store.get(rid, 'rounds/T1') == changes[0]
        return
    budgets = workflow.store.task_origin_state(rid)
    def no_put(*args, **kwargs):
        pytest.fail('Registered tested producer must not be produced again')
    async def no_checks(*args, **kwargs):
        pytest.fail('Tested consumer recovery must not repeat checks or metadata')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow, '_checks', no_checks)
    monkeypatch.setattr(workflow.environments, '_command', no_checks)
    original_put, cuts = workflow.store._put, []
    def after_both(db, run, slot, value):
        result = original_put(db, run, slot, value)
        if slot == key + '/task-tested':
            assert value == pointer
            assert workflow.store.checkpoint_get_db(db, run, operation) == body['after']
            cuts.append(True)
            raise asyncio.CancelledError('Both tested consumer/producer writes before commit')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_both)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert cuts == [True]
    assert workflow.store.get(rid, operation) == body['before']
    assert workflow.store.get(rid, key + '/task-tested') is None
    monkeypatch.setattr(workflow.store, '_put', original_put)
    publish = task_owner.publish_tested
    def after_published(*args):
        publish(*args)
        raise asyncio.CancelledError('Same actual tested producer finally committed')
    monkeypatch.setattr(task_owner, 'publish_tested', after_published)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, operation) == body['after']
    assert workflow.store.get(rid, key + '/task-tested') == pointer
    assert workflow.store.task_origin_state(rid) == budgets
    assert len(commands) == 1
    (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    with pytest.raises(StateConflict):
        task_owner.retained_tested(workflow, rid, ref)
    assert workflow.store.get(rid, operation) == body['after']
    assert workflow.store.get(rid, key + '/task-tested') == pointer


async def test_normal_reviewed_task_consumer_restarts_without_reviewer_or_check_replay(tmp_path, monkeypatch):
    from test_candidate_preparation_review import enable_shared_reviewer

    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_task as task_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key, operation = PREFIX + ref.id, 'develop/task/T1'
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    publish, observed = task_owner.publish_reviewed, []
    def after_published(*args):
        value = publish(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual normal reviewed consumer published before candidate gates')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(task_owner, 'publish_reviewed', after_published)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    saved = workflow.store.get(rid, operation)
    result = workflow.store.get(rid, key + '/task-review')
    pointer = workflow.store.get(rid, key + '/task-reviewed')
    assert saved == observed[0] and saved['phase'] == 'tested'
    assert saved['review'] == result['review'] and saved['review']['approved'] is True
    assert saved['checks'] == workflow.store.get(rid, key + '/task-checks')['checks']
    assert workflow.artifacts.json(pointer)['after'] == saved
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert workflow.authoring.candidates.record(ref)['gates'] == before[0]['gates']
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    async def no_call(*args, **kwargs):
        pytest.fail('Reviewed task restart must reuse its original actual checks and independent review')
    def no_put(*args, **kwargs):
        pytest.fail('Reviewed task restart must not regenerate completed producer artifacts')
    monkeypatch.setattr(workflow, '_invoke', no_call)
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    monkeypatch.setattr(workflow, '_checks', no_call)
    monkeypatch.setattr(workflow.environments, '_command', no_call)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert observed == [saved, saved]
    assert workflow.store.get(rid, operation) == saved
    assert workflow.store.get(rid, key + '/task-reviewed') == pointer
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(calls) == len(commands) == 1
