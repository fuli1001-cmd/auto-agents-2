"""Known failed initial preparation is durable evidence, never retry authority."""
import asyncio
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_environment_prerequisite import (
    PREFIX,
    ReadinessFrame,
    answer_projection,
    bind_question,
    finish,
    finish_ready,
    lookup_ready,
    require,
    require_question,
    require_revalidation_reservation,
    reserve_revalidation,
    retain,
)
from auto_agents_2.candidate_workspace import CandidateRef, ExecutionBinding, execution_scope
from auto_agents_2.errors import EnvironmentCommandError, RecoveryStopped
from auto_agents_2.faults import StateConflict


async def prepare_owned_ready_cache(workflow, project, monkeypatch, *, ready_cache='checks'):
    from test_delivery import commit
    from test_installation_provenance import fake_installer

    from auto_agents_2.environment import EnvironmentManager
    from auto_agents_2.util import write_json
    original_config = workflow.config.load().model_dump(mode='json')
    cache, _, cache_calls = fake_installer(project, monkeypatch)
    if ready_cache in {'metadata', 'resolution', 'checks'}:
        installer = cache._command
        async def metadata_fixture(argv, *args, **kwargs):
            result = await installer(argv, *args, **kwargs)
            if 'create' in argv:
                prefix = Path(argv[argv.index('-p') + 1])
                # A synthetic owned interpreter, frozen by the normal ready
                # integrity record before admission. No live provider/cache.
                (prefix / 'bin/python').write_text(
                    '#!' + sys.executable + '\nimport json\nfrom pathlib import Path\n'
                    'print(json.dumps({"prefix":str(Path(__file__).parent.parent),'
                    '"runtime":{"python":"3.11.18"},"packages":[{"name":"app","version":"1.0"}]}))\n')
                if ready_cache in {'resolution', 'checks'}:
                    from test_installation_provenance import report
                    markers = report()['environment']
                    payload = {'runtime': {'python': markers['python_full_version'],
                        'platform': markers['sys_platform'], 'machine': markers['platform_machine']},
                        'packages': [{'name': 'app', 'version': '1.0', 'requires_python': '',
                                      'requires_dist': ['leaf>=2'], 'provides_extra': []}]}
                    (prefix / 'bin/python').write_text('#!' + sys.executable
                        + '\nimport json\nfrom pathlib import Path\n'
                        + 'value=' + repr(payload) + '\n'
                        + 'value["prefix"]=str(Path(__file__).parent.parent)\nprint(json.dumps(value))\n')
                    if ready_cache == 'checks':
                        from auto_agents_2.environment_evidence import PYTHON_METADATA
                        program = (prefix / 'bin/python').read_text()
                        # Explicit synthetic interpreter contract: only the
                        # fixed metadata query is answered by this fixture;
                        # approved task checks run in the project Python.
                        program = program.replace('import json\n', 'import json, os, sys\n'
                            + 'if sys.argv[1:] != ' + repr(['-I', '-c', PYTHON_METADATA]) + ':\n'
                            + '    os.execv(' + repr(sys.executable) + ', [' + repr(sys.executable) + ', *sys.argv[1:]])\n', 1)
                        (prefix / 'bin/python').write_text(program)
                    write_json(prefix / 'conda-meta/python.json', {'name': 'python',
                        'version': markers['python_full_version'], 'build': 'fixture-0', 'depends': [], 'constrains': []})
            return result
        monkeypatch.setattr(cache, '_command', metadata_fixture)
    # Keep all provider/model settings intact; only this isolated fixture's
    # declared environment tool is synthetic, before any run is admitted.
    original_config['environment']['conda'] = sys.executable
    write_json(workflow.config.path, original_config)
    (project / 'requirements.txt').write_text('app==1.0\n')
    commit(project, 'Declared dependency input before admission')
    selected = await cache.ensure(project, 'python')
    monkeypatch.setattr(workflow.environments, 'valid', EnvironmentManager.valid)
    workflow.ready_cache_fixture = selected, cache_calls


async def failed_case(tmp_path, monkeypatch, *, cut=False, after_command=None, after_output=None,
                      after_question=None, expected=asyncio.CancelledError, ready_cache=False):
    project = tmp_path / 'project'
    project.mkdir()
    workflow = engine(project, CodingAgent())
    if ready_cache:
        await prepare_owned_ready_cache(workflow, project, monkeypatch, ready_cache=ready_cache)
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
        pytest.fail('An unknown preparation failure must stop without asking for a retry')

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
    if cut or after_command or after_output or after_question:
        with pytest.raises(expected):
            await workflow.start(requirements_text='Add numbers')
    else:
        result = await workflow.start(requirements_text='Add numbers')
        assert result['status'] == 'PAUSED' and result['data']['last_error'] == RecoveryStopped.code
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


async def test_actual_answer_consumption_is_atomic_without_new_round_or_preparation(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    body = require(workflow, ref, key)
    question = workflow.store.pending(rid)[0]
    original_budget = workflow.store.task_origin_state(rid)
    original_candidate = workflow.authoring.candidates.record(ref)
    workflow.store.answer(question['id'], 'y', question['artifact_hash'])
    checkpoints, completed = workflow.store.checkpoints, []
    counter = 'prerequisite/' + body['wait']['identity']
    def after_normal_consumption(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        if counter in updates and updates.get('environment/prerequisite-wait', 'not-cleared') is None:
            completed.append(dict(updates))
            raise asyncio.CancelledError('Actual normal answer transaction committed, before stage revalidation')
        return result
    async def no_work(*args, **kwargs):
        pytest.fail('Answer consumption cannot execute preparation or a model')
    monkeypatch.setattr(workflow.store, 'checkpoints', after_normal_consumption)
    monkeypatch.setattr(workflow.environments, 'ensure_candidate', no_work)
    monkeypatch.setattr(workflow.agent, 'invoke', no_work)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(completed) == 1
    assert workflow.store.get(rid, counter) == 1
    assert workflow.store.get(rid, 'environment/prerequisite-wait') is None
    assert workflow.store.get(rid, 'environment/prerequisite-queue') == {}
    assert workflow.store.get(rid, key + '/answer-input')['question_row']['id'] == question['id']
    assert workflow.store.get(rid, key + '/answer-input')['question_row']['answer'] == 'y'
    assert workflow.store.get(rid, key + '/answer')['updates'] == completed[0]
    assert workflow.store.pending(rid) == []
    assert workflow.store.task_origin_state(rid) == original_budget
    assert workflow.authoring.candidates.record(ref) == original_candidate
    assert workflow.store.get(rid, key + '/revalidation') is None
    assert len(commands) == 1
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        assert require(workflow, ref, key, db=db) == body
        assert answer_projection(workflow, db, ref, key, body)['result'] == workflow.store.get(rid, key + '/answer')
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def answered_case(tmp_path, monkeypatch, *, ready_cache=False):
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch, ready_cache=ready_cache)
    key = PREFIX + ref.id
    body = require(workflow, ref, key)
    question = workflow.store.pending(rid)[0]
    workflow.store.answer(question['id'], 'y', question['artifact_hash'])
    async def no_work(*args, **kwargs):
        pytest.fail('Answer consumption must not dispatch a model or preparation')
    monkeypatch.setattr(workflow.environments, 'ensure_candidate', no_work)
    monkeypatch.setattr(workflow.agent, 'invoke', no_work)
    return workflow, rid, ref, commands, body, question


async def test_failed_candidate_ready_lookup_observes_owned_cache_without_command_or_acceptance(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as module
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch, ready_cache=True)
    key = PREFIX + ref.id
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    lookup, observed = lookup_ready, []
    async def stopped_ready(*args):
        value = await lookup(*args)
        observed.append(deepcopy(value))
        raise asyncio.CancelledError('Actual ready lookup committed before metadata/verification continuation')
    monkeypatch.setattr(module, 'lookup_ready', stopped_ready)
    async def no_command(*args, **kwargs):
        pytest.fail('Failed-source readiness cannot repeat a command or enter an installer')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == 1
    value = observed[0]
    assert workflow.store.get(rid, key + '/ready-input') == value
    pointer = workflow.store.get(rid, key + '/ready')
    assert workflow.artifacts.json(pointer) == value
    assert value['candidate'] == ref.model_dump()
    assert value['observation']['environment']['prefix'] == str(workflow.ready_cache_fixture[0].prefix)
    assert value['observation']['environment']['fingerprint'] == workflow.ready_cache_fixture[0].fingerprint
    assert value['observation']['environment']['resolution'] == {}
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed'
    assert workflow.store.get(rid, key + '/revalidation')['native_status'] == 'not_started'
    assert workflow.store.get(rid, 'prerequisite/' + body['wait']['identity']) == 1
    assert workflow.store.question(question['id'])['answer'] == 'y'
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1
    def no_put(*args, **kwargs):
        pytest.fail('Completed readiness must consume its original observation without re-query/records')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, 'ready_candidate', no_command)
    assert await lookup(workflow, ref) == value
    assert finish_ready(workflow, ref) == value
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def test_consumed_answer_reserves_same_candidate_once_without_launch_or_new_round(tmp_path, monkeypatch):
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    original = workflow.authoring.candidates.record(ref)
    budget = workflow.store.task_origin_state(rid)
    checkpoints, reserved = workflow.store.checkpoints, []
    def after_reservation(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        record = workflow.store.get(run, key + '/revalidation')
        if not updates and kwargs.get('publication') and record:
            reserved.append(deepcopy(record))
            raise asyncio.CancelledError('Actual same-candidate revalidation reserved before any readiness/launch')
        return result
    monkeypatch.setattr(workflow.store, 'checkpoints', after_reservation)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(reserved) == 1
    value = workflow.store.get(rid, key + '/revalidation-input')
    assert value['candidate'] == ref.model_dump() and value['candidate_record'] == original
    assert value['failure'] == workflow.store.get(rid, key)['receipt']
    assert value['question'] == workflow.store.get(rid, key + '/question')
    assert value['profile']['name'] == 'python' and value['profile']['node_roots'] == []
    assert reserved[0]['phase'] == 'reserved' and reserved[0]['native_status'] == 'not_started'
    assert workflow.store.get(rid, 'prerequisite/' + body['wait']['identity']) == 1
    assert workflow.store.question(question['id'])['answer'] == 'y'
    assert workflow.store.get(rid, 'environment/prerequisite-wait') is None
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed'
    assert workflow.authoring.candidates.record(ref) == original
    assert workflow.store.task_origin_state(rid) == budget and len(commands) == 1
    def no_write(*args, **kwargs):
        pytest.fail('Existing reservation must be consumed without refreshing its source or recording another attempt')
    monkeypatch.setattr(workflow.store, 'checkpoints', no_write)
    monkeypatch.setattr(workflow.artifacts, 'put', no_write)
    assert reserve_revalidation(workflow, ref) == reserved[0]
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        assert require_revalidation_reservation(workflow, db, ref, key) == reserved[0]
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def reserved_case(tmp_path, monkeypatch, *, ready_cache=False):
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch, ready_cache=ready_cache)
    key = PREFIX + ref.id
    checkpoints, observed = workflow.store.checkpoints, []
    def stop_reserved(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        if not updates and kwargs.get('publication') and workflow.store.get(run, key + '/revalidation'):
            observed.append(True)
            raise asyncio.CancelledError('Real reservation committed, no readiness command')
        return result
    monkeypatch.setattr(workflow.store, 'checkpoints', stop_reserved)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    monkeypatch.setattr(workflow.store, 'checkpoints', checkpoints)
    assert observed == [True]
    return workflow, rid, ref, commands, body, question


async def ready_case(tmp_path, monkeypatch, *, ready_cache=True):
    from auto_agents_2 import candidate_environment_prerequisite as module
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch, ready_cache=ready_cache)
    observed = []
    async def stopped(*args):
        value = await lookup_ready(*args)
        observed.append(value)
        raise asyncio.CancelledError('Ready lookup completed, metadata not dispatched')
    monkeypatch.setattr(module, 'lookup_ready', stopped)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == 1
    return workflow, rid, ref, commands, body, question, observed[0]


async def test_fixed_metadata_probe_retains_managed_raw_result_without_completing_preparation(tmp_path, monkeypatch):
    import json

    from auto_agents_2.candidate_environment_metadata import probe
    from auto_agents_2.environment_evidence import PYTHON_METADATA

    workflow, rid, ref, commands, _, _, ready = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    environment = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    calls = []
    spawn = workflow.environments.sandbox.spawn
    async def actual_spawn(argv, *args, **kwargs):
        calls.append(list(argv))
        assert kwargs.get('_incident_launch') is not None
        return await spawn(argv, *args, **kwargs)
    monkeypatch.setattr(workflow.environments.sandbox, 'spawn', actual_spawn)
    result = await probe(workflow, ref)
    assert calls == [[ready['observation']['environment']['prefix'] + '/bin/python', '-I', '-c', PYTHON_METADATA]]
    assert result['exit_code'] == 0 and result['cleanup_confirmed'] is True
    assert json.loads(result['stdout']['text'])['packages'] == [{'name': 'app', 'version': '1.0'}]
    assert result['stderr']['text'] == ''
    assert workflow.store.get(rid, key + '/metadata-observation') == result
    assert workflow.artifacts.json(workflow.store.get(rid, key + '/metadata')) == result
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) == environment
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1
    async def forbidden(*args, **kwargs):
        pytest.fail('Completed metadata must not execute again')
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    def no_put(*args, **kwargs):
        pytest.fail('Completed metadata must consume original registered observation')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    assert await probe(workflow, ref) == result
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def test_metadata_last_sandbox_preparation_await_rechecks_budget_before_native_spawn(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import probe

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    sandbox_command = workflow.environments.sandbox.command
    changed = []
    def replace_budget(*args, **kwargs):
        result = sandbox_command(*args, **kwargs)
        if not changed:
            value = workflow.store.get(rid, 'rounds/T1')
            value['stalled'] = 47
            workflow.store.checkpoint(rid, 'rounds/T1', value)
            changed.append(value)
        return result
    monkeypatch.setattr(workflow.environments.sandbox, 'command', replace_budget)
    async def no_native(*args, **kwargs):
        pytest.fail('Last preparation await drift must be rejected before native creation')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', no_native)
    with pytest.raises(StateConflict):
        await probe(workflow, ref)
    assert workflow.store.get(rid, 'rounds/T1') == changed[0]
    assert workflow.store.get(rid, key + '/metadata-input') is None
    assert workflow.store.get(rid, key + '/metadata-launch') is None
    assert workflow.store.get(rid, key + '/metadata-observation') is None
    assert len(commands) == 1


async def test_metadata_prelaunch_preparation_failure_can_retry_without_spending_launch(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import MetadataFrame, probe

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    command = workflow.environments.sandbox.command
    def failed_preparation(*args, **kwargs):
        raise StateConflict('Known preparation failed before managed claim')
    monkeypatch.setattr(workflow.environments.sandbox, 'command', failed_preparation)
    with pytest.raises(StateConflict, match='Known preparation'):
        await probe(workflow, ref)
    assert all(workflow.store.get(rid, key + '/' + part) is None
               for part in ('metadata-input', 'metadata-launch', 'metadata-observation', 'metadata'))
    monkeypatch.setattr(workflow.environments.sandbox, 'command', command)
    result = await probe(workflow, ref)
    assert result['exit_code'] == 0 and len(commands) == 1
    frame = MetadataFrame(workflow, ref)
    frame.value = workflow.store.get(rid, key + '/metadata-input')
    frame.published = True
    with frame.active(), execution_scope(frame.binding, workflow.authoring.candidates):
        with pytest.raises(StateConflict, match='another command'):
            await workflow.environments._command([sys.executable, '-c', 'raise SystemExit(0)'],
                Path(ref.source), {}, [], [], timeout=60, machine=True)


async def test_metadata_launch_without_observation_never_repeats_command(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import MetadataLaunch, probe

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    claim = MetadataLaunch.claim
    def cut_after_claim(self, *args):
        claim(self, *args)
        raise asyncio.CancelledError('Actual durable launch claim, no completed result')
    monkeypatch.setattr(MetadataLaunch, 'claim', cut_after_claim)
    async def no_native(*args, **kwargs):
        pytest.fail('Fixture cuts after durable claim before subprocess creation')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', no_native)
    with pytest.raises(asyncio.CancelledError):
        await probe(workflow, ref)
    assert workflow.store.get(rid, key + '/metadata-input')
    assert workflow.store.get(rid, key + '/metadata-launch')
    assert workflow.store.get(rid, key + '/metadata-observation') is None
    before = workflow.store.task_origin_state(rid), workflow.authoring.candidates.record(ref)
    async def no_command(*args, **kwargs):
        pytest.fail('An unobserved launch cannot spend another command')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    with pytest.raises(StateConflict, match='no complete original result'):
        await probe(workflow, ref)
    assert (workflow.store.task_origin_state(rid), workflow.authoring.candidates.record(ref)) == before
    assert len(commands) == 1


async def test_metadata_record_interruption_reuses_cleaned_result_without_command_or_put(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import probe

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    put, outputs = workflow.artifacts.put, []
    def after_registered(body, kind):
        value = put(body, kind)
        if kind == 'candidate_environment_metadata':
            outputs.append(deepcopy(body))
            raise asyncio.CancelledError('Actual raw artifact registered before metadata pointer')
        return value
    monkeypatch.setattr(workflow.artifacts, 'put', after_registered)
    with pytest.raises(asyncio.CancelledError):
        await probe(workflow, ref)
    assert workflow.store.get(rid, key + '/metadata-observation') == outputs[0]
    assert workflow.store.get(rid, key + '/metadata') is None
    async def no_command(*args, **kwargs):
        pytest.fail('Known cleaned metadata cannot execute again')
    def no_put(*args, **kwargs):
        pytest.fail('Registered metadata must only be consumed')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    assert await probe(workflow, ref) == outputs[0]
    assert await probe(workflow, ref) == outputs[0]
    assert len(commands) == 1


@pytest.mark.parametrize('damage', ['artifact', 'observation'])
async def test_completed_metadata_proof_loss_refuses_without_command_or_rearchive(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_environment_metadata import probe

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    await probe(workflow, ref)
    pointer = workflow.store.get(rid, key + '/metadata')
    if damage == 'artifact':
        (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    else:
        workflow.store.invalidate(rid, [key + '/metadata-observation'])
    async def no_command(*args, **kwargs):
        pytest.fail('Lost completed result cannot justify another command')
    def no_put(*args, **kwargs):
        pytest.fail('Lost completed result cannot be repaired by rearchiving')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    with pytest.raises(StateConflict):
        await probe(workflow, ref)
    assert workflow.store.get(rid, key + '/metadata') == pointer
    assert len(commands) == 1


async def test_metadata_result_survives_return_boundary_source_drift_without_completion(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import probe

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    command = workflow.environments._command
    changed = Path(ref.source) / 'user-postimage.txt'
    async def after_result(*args, **kwargs):
        result = await command(*args, **kwargs)
        changed.write_text('Concurrent user bytes must survive\n')
        return result
    monkeypatch.setattr(workflow.environments, '_command', after_result)
    with pytest.raises(StateConflict):
        await probe(workflow, ref)
    result = workflow.store.get(rid, key + '/metadata-observation')
    assert result['exit_code'] == 0 and result['cleanup_confirmed']
    assert result['stdout']['text']
    assert workflow.store.get(rid, key + '/metadata') is None
    assert changed.read_text() == 'Concurrent user bytes must survive\n'
    assert len(commands) == 1


async def test_failed_preparation_resolution_uses_original_metadata_without_second_query(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import probe, resolve

    workflow, rid, ref, commands, _, _, ready = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    raw = await probe(workflow, ref)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    environment = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    async def no_command(*args, **kwargs):
        pytest.fail('Resolution must only consume the original cleaned metadata')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    pointer = await resolve(workflow, ref)
    facts = workflow.artifacts.json(pointer)
    assert pointer['kind'] == 'environment_resolution'
    assert facts['environment_hash'] == ready['observation']['environment']['fingerprint']
    assert facts['installation']['status'] == 'recorded'
    assert facts['python']['packages'][0]['name'] == 'app'
    assert facts['conda_packages'][0]['build'] == 'fixture-0'
    assert workflow.store.get(rid, key + '/resolution') == pointer
    assert workflow.store.get(rid, key + '/metadata-observation') == raw
    def no_put(*args, **kwargs):
        pytest.fail('Completed resolution must be consumed read-only')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    assert await resolve(workflow, ref) == pointer
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) == environment
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1


async def test_readiness_scope_cannot_borrow_commands_mutations_or_model_dispatch(tmp_path, monkeypatch):
    from auto_agents_2.candidate_workspace import CandidateSpec, provider_scope
    from auto_agents_2.models import Command, ReviewResult
    workflow, rid, ref, commands, _, _ = await reserved_case(tmp_path, monkeypatch, ready_cache=True)
    candidates = workflow.authoring.candidates
    frame = ReadinessFrame(workflow, ref)
    before, budget = candidates.record(ref), workflow.store.task_origin_state(rid)
    with workflow.store.connect() as db:
        count = len(workflow.store.checkpoint_rows_db(db, rid, prefix='workspace-candidate/'))
    with frame.active():
        assert candidates.execution_binding(ref, []) == frame.binding
        with execution_scope(frame.binding, candidates):
            pass
        command = Command(argv=[sys.executable, '-c', 'raise SystemExit(0)'])
        with pytest.raises(StateConflict, match='Readiness cannot borrow'):
            candidates.execution_binding(ref, [command])
        wrong = frame.binding.model_copy(update={'commands': [command.model_dump()]})
        with pytest.raises(StateConflict, match='Readiness cannot borrow'):
            with execution_scope(wrong, candidates):
                pass
        spec = CandidateSpec.model_validate(before['spec']).model_copy(update={'operation': 'forbidden/readiness-author', 'generation': 99})
        mutations = [lambda: candidates.create(spec, before['baseline']['commit']),
            lambda: candidates.begin_write(ref, attempt='forbidden-new-lease'),
            lambda: candidates.begin_derivation(ref, generator='forbidden', version='1', outputs=['calc.py']),
            lambda: candidates.retain_gate(ref, 'formal_checks', [workflow.store.get(rid, PREFIX + ref.id)['receipt']], passed=True),
            lambda: candidates._save(ref, before), lambda: candidates.authorize_execution(ref),
            lambda: candidates.accept(ref, {'output_protocol': 'workspace-files-v1', 'summary': 'No acceptance'})]
        for mutation in mutations:
            with pytest.raises(StateConflict, match='Readiness-only scope'):
                mutation()
        with pytest.raises(StateConflict, match='Readiness-only scope cannot dispatch'):
            await workflow.environments._command([sys.executable, '-c', 'raise SystemExit(0)'], Path(ref.source), {}, [], [])
        with pytest.raises(StateConflict, match='Readiness-only scope cannot dispatch a model'):
            await workflow._invoke('verify', {}, ReviewResult, Path(ref.source), rid, 'forbidden-model')
        with pytest.raises(StateConflict, match='Readiness-only scope cannot dispatch a model'):
            with provider_scope():
                pytest.fail('Provider scope must not be entered')
    assert candidates.record(ref) == before and workflow.store.task_origin_state(rid) == budget
    with workflow.store.connect() as db:
        assert len(workflow.store.checkpoint_rows_db(db, rid, prefix='workspace-candidate/')) == count
    assert len(commands) == 1
    with pytest.raises(StateConflict, match='Failed preparation'):
        candidates.execution_binding(ref, [])


@pytest.mark.parametrize('damage', ['artifact', 'input_and_marker'])
async def test_ready_output_loss_never_reselects_cache_or_unblocks_failure(tmp_path, monkeypatch, damage):
    workflow, rid, ref, commands, _, _, value = await ready_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    pointer = workflow.store.get(rid, key + '/ready')
    if damage == 'artifact':
        path = workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']
        path.unlink()
    else:
        workflow.store.invalidate(rid, [key + '/ready-input', key + '/ready'])
        assert workflow.store.get(rid, key + '/ready-choice')
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    def no_put(*args, **kwargs):
        pytest.fail('Lost readiness cannot re-query or recreate its observation')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, 'ready_candidate', no_put)
    with pytest.raises(StateConflict):
        await lookup_ready(workflow, ref)
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed'
    assert len(commands) == 1 and value['observation']['environment']['resolution'] == {}
    if damage == 'artifact':
        assert not path.exists()


async def test_ready_registered_output_cut_resumes_known_observation_without_lookup(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as module
    workflow, rid, ref, commands, _, _ = await answered_case(tmp_path, monkeypatch, ready_cache=True)
    key, put, produced = PREFIX + ref.id, workflow.artifacts.put, []
    def registered_then_cut(value, kind):
        result = put(value, kind)
        if kind == 'candidate_environment_ready_lookup':
            produced.append(result)
            raise asyncio.CancelledError('Actual ready artifact registered before logical pointer transaction')
        return result
    monkeypatch.setattr(workflow.artifacts, 'put', registered_then_cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(produced) == 1 and workflow.store.get(rid, key + '/ready') is None
    before = workflow.store.get(rid, key + '/ready-input')
    source, budget = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    def no_new_record(*args, **kwargs):
        pytest.fail('Registered readiness output must not be regenerated or reselected')
    monkeypatch.setattr(workflow.artifacts, 'put', no_new_record)
    monkeypatch.setattr(workflow.environments, 'ready_candidate', no_new_record)
    observed = []
    async def stop_finished(*args):
        value = await lookup_ready(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual ready record reconciled without another lookup')
    monkeypatch.setattr(module, 'lookup_ready', stop_finished)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert observed == [before] and workflow.store.get(rid, key + '/ready') == produced[0]
    assert workflow.authoring.candidates.record(ref) == source and workflow.store.task_origin_state(rid) == budget
    assert len(commands) == 1


async def test_ready_publisher_refuses_same_content_cache_root_replacement(tmp_path, monkeypatch):
    import shutil
    workflow, rid, ref, commands, _, _ = await answered_case(tmp_path, monkeypatch, ready_cache=True)
    key, put, swapped = PREFIX + ref.id, workflow.artifacts.put, []
    def after_observed(value, kind):
        result = put(value, kind)
        if kind == 'candidate_environment_ready_lookup':
            prefix = Path(value['observation']['environment']['prefix'])
            retained = prefix.with_name(prefix.name + '-retained-observed')
            prefix.rename(retained)
            shutil.copytree(retained, prefix)
            swapped.append((prefix, retained))
        return result
    monkeypatch.setattr(workflow.artifacts, 'put', after_observed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(swapped) == 1 and workflow.store.get(rid, key + '/ready') is None
    assert workflow.store.get(rid, key + '/ready-input') and workflow.store.get(rid, key + '/ready-choice')
    assert swapped[0][0].stat().st_ino != swapped[0][1].stat().st_ino
    assert (swapped[0][0] / 'aa2-ready.json').read_bytes() == (swapped[0][1] / 'aa2-ready.json').read_bytes()
    def no_put(*args, **kwargs):
        pytest.fail('Changed cache root cannot replace the original ready observation')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    with pytest.raises(StateConflict):
        await lookup_ready(workflow, ref)
    assert len(commands) == 1 and workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed'


@pytest.mark.parametrize('damage', ['source', 'gate'])
async def test_ready_lookup_return_preserves_failed_candidate_drift_before_observation(tmp_path, monkeypatch, damage):
    workflow, rid, ref, commands, _, _ = await answered_case(tmp_path, monkeypatch, ready_cache=True)
    key, ready, changed = PREFIX + ref.id, workflow.environments.ready_candidate, []
    async def at_return(*args, **kwargs):
        value = await ready(*args, **kwargs)
        if damage == 'source':
            path = Path(ref.source) / 'calc.py'
            path.write_text('USER_READY_RETURN_POSTIMAGE = 47\n')
            changed.append(path)
        else:
            data = workflow.authoring.candidates.record(ref)
            data['execution_gate'] = workflow.artifacts.put({'different': 'gate postimage'}, 'counterexample')
            workflow.store.checkpoint(rid, workflow.authoring.candidates._key(ref.id), data)
            changed.append(data)
        return value
    monkeypatch.setattr(workflow.environments, 'ready_candidate', at_return)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(changed) == 1
    assert all(workflow.store.get(rid, key + '/' + name) is None for name in ('ready-input', 'ready-choice', 'ready'))
    if damage == 'source':
        assert changed[0].read_text() == 'USER_READY_RETURN_POSTIMAGE = 47\n'
    else:
        assert workflow.authoring.candidates.record(ref) == changed[0]
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'failed' and len(commands) == 1


async def test_generic_other_yes_cannot_reserve_initial_preparation_revalidation(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, _ = await failed_case(tmp_path, monkeypatch)
    unrelated = workflow.store.request(rid, 'unrelated-readiness', 'Unrelated confirmation', 'unrelated-hash')
    workflow.store.answer(unrelated['id'], 'y', 'unrelated-hash')
    before = workflow.store.task_origin_state(rid)
    with pytest.raises(StateConflict):
        reserve_revalidation(workflow, ref)
    assert workflow.store.get(rid, PREFIX + ref.id + '/revalidation') is None
    assert workflow.store.get(rid, PREFIX + ref.id + '/revalidation-input') is None
    assert workflow.store.get(rid, PREFIX + ref.id + '/revalidation-choice') is None
    assert workflow.store.task_origin_state(rid) == before and len(commands) == 1


@pytest.mark.parametrize('damage', ['input', 'choice', 'input_and_state'])
async def test_reservation_loss_cannot_refresh_from_current_candidate(tmp_path, monkeypatch, damage):
    workflow, rid, ref, commands, _, _ = await reserved_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    slots = ([key + '/revalidation-choice'] if damage == 'choice' else
             [key + '/revalidation-input', *([key + '/revalidation'] if damage == 'input_and_state' else [])])
    workflow.store.invalidate(rid, slots)
    after = {name: workflow.store.get(rid, name) for name in
             (key + '/revalidation-input', key + '/revalidation-choice', key + '/revalidation')}
    def no_write(*args, **kwargs):
        pytest.fail('Missing reservation proof cannot create another source selection')
    monkeypatch.setattr(workflow.store, 'checkpoints', no_write)
    monkeypatch.setattr(workflow.artifacts, 'put', no_write)
    with pytest.raises(StateConflict):
        reserve_revalidation(workflow, ref)
    assert {name: workflow.store.get(rid, name) for name in after} == after
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1


async def test_reserved_resolver_environment_drift_is_not_refrozen(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, _ = await reserved_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    before = {name: workflow.store.get(rid, key + '/' + name) for name in
              ('revalidation-input', 'revalidation-choice', 'revalidation')}
    monkeypatch.setenv('PIP_INDEX_URL', 'https://synthetic.invalid/revalidation-postimage')
    def no_write(*args, **kwargs):
        pytest.fail('A reservation cannot silently adopt new resolver configuration')
    monkeypatch.setattr(workflow.store, 'checkpoints', no_write)
    with pytest.raises(StateConflict):
        reserve_revalidation(workflow, ref)
    assert {name: workflow.store.get(rid, key + '/' + name) for name in before} == before
    assert len(commands) == 1 and before['revalidation']['native_status'] == 'not_started'


async def test_reservation_budget_drift_at_final_begin_preserves_normal_consumed_answer(tmp_path, monkeypatch):
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    checkpoints, changed, refused = workflow.store.checkpoints, [], []
    def before_reservation(run, updates, **kwargs):
        publisher = kwargs.get('publication')
        if not updates and publisher and publisher.__qualname__.startswith('reserve_revalidation.'):
            counter = {**workflow.store.get(run, 'rounds/T1'), 'stalled': 47}
            checkpoints(run, {'rounds/T1': counter})
            changed.append(counter)
        return checkpoints(run, updates, **kwargs)
    async def pause_guard(question):
        fault = workflow.store.get(rid, 'recovery/current-fault')
        assert fault['reason_code'] == 'state_conflict'
        assert fault['human_requirement']['reason'] == 'Failed preparation authority/answers/budgets/consumer changed'
        refused.append(True)
        raise asyncio.CancelledError('Actual reservation final source guard paused')
    monkeypatch.setattr(workflow.store, 'checkpoints', before_reservation)
    monkeypatch.setattr(workflow, 'question_handler', pause_guard)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(changed) == 1 and refused == [True]
    assert workflow.store.get(rid, 'rounds/T1') == changed[0]
    assert workflow.store.get(rid, 'prerequisite/' + body['wait']['identity']) == 1
    assert workflow.store.question(question['id'])['answer'] == 'y'
    assert workflow.store.get(rid, key + '/answer')
    assert all(workflow.store.get(rid, key + '/' + slot) is None for slot in
               ('revalidation-input', 'revalidation-choice', 'revalidation'))
    assert len(commands) == 1


async def test_reservation_transaction_cut_rolls_back_selection_and_resumes_without_another_answer(tmp_path, monkeypatch):
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    checkpoints, put, selected, cuts = workflow.store.checkpoints, workflow.store._put, [], []
    def cut_selection(run, updates, **kwargs):
        publisher = kwargs.get('publication')
        if not updates and publisher and publisher.__qualname__.startswith('reserve_revalidation.'):
            def after_choice(db, run, slot, value):
                result = put(db, run, slot, value)
                if slot == key + '/revalidation-input':
                    selected.append(deepcopy(value))
                if slot == key + '/revalidation-choice':
                    cuts.append(slot)
                    raise asyncio.CancelledError('Actual selection/choice writes before reservation commit')
                return result
            with monkeypatch.context() as patch:
                patch.setattr(workflow.store, '_put', after_choice)
                return checkpoints(run, updates, **kwargs)
        return checkpoints(run, updates, **kwargs)
    monkeypatch.setattr(workflow.store, 'checkpoints', cut_selection)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(selected) == len(cuts) == 1
    assert all(workflow.store.get(rid, key + '/' + slot) is None for slot in
               ('revalidation-input', 'revalidation-choice', 'revalidation'))
    assert workflow.store.get(rid, 'prerequisite/' + body['wait']['identity']) == 1
    assert workflow.store.question(question['id'])['answer'] == 'y'
    committed = []
    def after_commit(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        if not updates and workflow.store.get(run, key + '/revalidation'):
            committed.append(True)
            raise asyncio.CancelledError('Actual reservation after selection recovery')
        return result
    monkeypatch.setattr(workflow.store, 'checkpoints', after_commit)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert committed == [True]
    assert workflow.store.get(rid, key + '/revalidation-input') == selected[0]
    assert workflow.store.get(rid, key + '/revalidation')['native_status'] == 'not_started'
    assert workflow.store.get(rid, 'prerequisite/' + body['wait']['identity']) == 1 and len(commands) == 1


async def test_answer_transaction_rolls_back_each_normal_and_owner_write_then_consumes_once(tmp_path, monkeypatch):
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    counter = 'prerequisite/' + body['wait']['identity']
    checkpoints, put = workflow.store.checkpoints, workflow.store._put
    before_queue = workflow.store.get(rid, 'environment/prerequisite-queue')
    before_budget = workflow.store.task_origin_state(rid)
    before_source = workflow.authoring.candidates.record(ref)
    cuts = []
    slots = [counter, 'environment/prerequisite-wait', 'environment/prerequisite-queue',
             key + '/answer-input', key + '/answer']
    for selected in slots:
        def cut_transaction(run, updates, **kwargs):
            if counter in updates and updates.get('environment/prerequisite-wait', 'not-cleared') is None:
                def after_write(db, run, slot, value):
                    result = put(db, run, slot, value)
                    if slot == selected:
                        cuts.append(slot)
                        raise asyncio.CancelledError('Actual answer write before transaction commit')
                    return result
                with monkeypatch.context() as patch:
                    patch.setattr(workflow.store, '_put', after_write)
                    return checkpoints(run, updates, **kwargs)
            return checkpoints(run, updates, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(workflow.store, 'checkpoints', cut_transaction)
            with pytest.raises(asyncio.CancelledError):
                await workflow.start(run_id=rid)
        assert cuts[-1] == selected
        assert workflow.store.get(rid, counter) is None
        assert workflow.store.get(rid, 'environment/prerequisite-wait') == body['wait']
        assert workflow.store.get(rid, 'environment/prerequisite-queue') == before_queue
        assert workflow.store.get(rid, key + '/answer-input') is None
        assert workflow.store.get(rid, key + '/answer') is None
        assert workflow.store.question(question['id'])['answer'] == 'y'
        assert workflow.store.task_origin_state(rid) == before_budget
    assert cuts == slots
    completed = []
    def after_commit(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        if counter in updates and updates.get('environment/prerequisite-wait', 'not-cleared') is None:
            completed.append(dict(updates))
            raise asyncio.CancelledError('Actual answer committed before revalidation')
        return result
    monkeypatch.setattr(workflow.store, 'checkpoints', after_commit)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(completed) == 1 and workflow.store.get(rid, counter) == 1
    assert workflow.store.get(rid, key + '/answer')['updates'] == completed[0]
    assert workflow.authoring.candidates.record(ref) == before_source
    assert workflow.store.task_origin_state(rid) == before_budget and len(commands) == 1
    assert workflow.store.question(question['id'])['answer'] == 'y'


@pytest.mark.parametrize('point,damage', [('after_ask', 'question'), ('before_begin', 'question'),
                                         ('before_begin', 'budget'), ('before_begin', 'product_answer')])
async def test_answer_consumption_preserves_await_or_final_begin_drift(tmp_path, monkeypatch, point, damage):
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    counter = 'prerequisite/' + body['wait']['identity']
    changed = []
    original_budget = workflow.store.task_origin_state(rid)
    def inject():
        changed.append(damage)
        if damage == 'question':
            with workflow.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('UPDATE questions SET prompt=? WHERE id=?', ('CONCURRENT_QUESTION_POSTIMAGE', question['id']))
        elif damage == 'budget':
            slot = {**workflow.store.get(rid, 'rounds/T1'), 'stalled': 47}
            workflow.store.checkpoint(rid, 'rounds/T1', slot)
        else:
            extra = workflow.store.request(rid, 'clarify/new-source/0', 'New source fact', 'new-source-hash')
            workflow.store.answer(extra['id'], 'New actual requirement', 'new-source-hash')
    if point == 'after_ask':
        ask = workflow._ask
        async def after_ask(*args, **kwargs):
            result = await ask(*args, **kwargs)
            if args[1] == counter + '/0':
                inject()
            return result
        monkeypatch.setattr(workflow, '_ask', after_ask)
    else:
        checkpoints = workflow.store.checkpoints
        def before_begin(run, updates, **kwargs):
            if counter in updates and updates.get('environment/prerequisite-wait', 'not-cleared') is None:
                inject()
            return checkpoints(run, updates, **kwargs)
        monkeypatch.setattr(workflow.store, 'checkpoints', before_begin)
    refused = []
    async def pause_on_actual_guard(question):
        fault = workflow.store.get(rid, 'recovery/current-fault')
        assert fault['reason_code'] == 'state_conflict'
        expected_reason = ('Preparation answer is not the exact active source-bound retry choice' if damage == 'question'
                           else 'Failed preparation authority/answers/budgets/consumer changed')
        assert fault['human_requirement']['reason'] == expected_reason
        assert question['artifact_hash'] != body['wait']['identity']
        refused.append(damage)
        raise asyncio.CancelledError('Normal engine source-guard boundary paused without consumption')
    monkeypatch.setattr(workflow, 'question_handler', pause_on_actual_guard)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert refused == [damage]
    assert changed == [damage]
    assert workflow.store.get(rid, counter) is None
    assert workflow.store.get(rid, 'environment/prerequisite-wait') == body['wait']
    assert workflow.store.get(rid, key + '/answer-input') is None
    assert workflow.store.get(rid, key + '/answer') is None
    assert workflow.store.question(question['id'])['answer'] == 'y'
    assert not any(event['kind'] == 'workflow.internal_error' for event in workflow.store.events(rid))
    assert len(commands) == 1
    if damage == 'question':
        assert workflow.store.question(question['id'])['prompt'] == 'CONCURRENT_QUESTION_POSTIMAGE'
    elif damage == 'budget':
        assert workflow.store.get(rid, 'rounds/T1')['stalled'] == 47
    else:
        assert any(q['answer'] == 'New actual requirement' for q in workflow.store.decision_questions(rid, ['clarify/new-source/0']))
    if damage != 'budget':
        assert workflow.store.task_origin_state(rid) == original_budget


@pytest.mark.parametrize('damage', ['input', 'both', 'question'])
async def test_completed_answer_producer_loss_cannot_reset_counter_or_reopen_source(tmp_path, monkeypatch, damage):
    workflow, rid, ref, commands, body, question = await answered_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    counter = 'prerequisite/' + body['wait']['identity']
    checkpoints = workflow.store.checkpoints
    def after_commit(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        if counter in updates and updates.get('environment/prerequisite-wait', 'not-cleared') is None:
            raise asyncio.CancelledError('Actual completed answer before next stage')
        return result
    monkeypatch.setattr(workflow.store, 'checkpoints', after_commit)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, counter) == 1 and workflow.store.get(rid, key + '/answer')
    budget = workflow.store.task_origin_state(rid)
    if damage == 'question':
        with workflow.store.connect() as db:
            db.execute('UPDATE questions SET prompt=? WHERE id=?', ('CHANGED_COMPLETED_QUESTION', question['id']))
    else:
        workflow.store.invalidate(rid, [key + '/answer-input', *([key + '/answer'] if damage == 'both' else [])])
    def no_new_record(*args, **kwargs):
        pytest.fail('Missing completed answer cannot regenerate consumption or reset budgets')
    monkeypatch.setattr(workflow.artifacts, 'put', no_new_record)
    with pytest.raises(StateConflict):
        require(workflow, ref, key)
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])
    assert workflow.store.get(rid, counter) == 1 and len(commands) == 1
    assert workflow.store.task_origin_state(rid) == budget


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
