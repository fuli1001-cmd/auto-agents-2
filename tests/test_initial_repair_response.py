"""Return evidence remains separate from source quiescence/sealing authority."""
import sys
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2.candidate_initial_repair import (
    author_response_inputs,
    require_author_response,
    reserve_author,
)
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, ImplementationResult


@contextmanager
def hold_completion(monkeypatch):
    """Pause the real returned-response path before its typed completion stage."""
    from auto_agents_2 import candidate_initial_repair

    def pause(*args, **kwargs):
        raise StateConflict('Test interruption before typed completion handover')

    with monkeypatch.context() as boundary:
        boundary.setattr(candidate_initial_repair, 'complete_author_result', pause)
        yield


async def written(tmp_path, monkeypatch, *, recovery_request=None, protected_fixture=True):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch, protected_fixture=protected_fixture)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    text = Path(ref.source, 'calc.py').read_text()
    respond = workflow.agent._respond

    async def edit(stage, context, schema, work, run, operation, fresh=False):
        if stage == 'implement':
            workflow.agent.calls.append((stage, fresh))
            return ImplementationResult(summary='Actual reserved output, still unaccepted',
                changes=[Change(path='calc.py', content='# response proof fixture\n' + text)],
                recovery_request=recovery_request)
        return await respond(stage, context, schema, work, run, operation, fresh)

    monkeypatch.setattr(workflow.agent, '_respond', edit)
    with hold_completion(monkeypatch), pytest.raises(StateConflict, match='typed completion handover'):
        await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']), base,
            consumer['request'], initialization=consumer['baseline_initialization'])
    assert Path(ref.source, 'calc.py').read_text() == '# response proof fixture\n' + text
    return workflow, rid, consumer, record, ref


@pytest.mark.parametrize('damage', [None, 'identity', 'artifact', 'cleanup', 'start'])
async def test_actual_written_response_requires_original_invocation_and_cleanup_without_progress(tmp_path, monkeypatch, damage):
    workflow, rid, consumer, record, ref = await written(tmp_path, monkeypatch)
    expected = author_response_inputs(workflow, record)
    operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
    key = 'invocation/' + operation
    invocation = workflow.store.get(rid, key)
    if damage == 'identity':
        invocation = {**invocation, 'identity': 'unrelated actual input'}
        workflow.store.checkpoint(rid, key, invocation)
    elif damage == 'artifact':
        sha = invocation['artifact']['hash']
        (workflow.artifacts.root / sha[:2] / sha).unlink()
    elif damage == 'cleanup':
        workflow.store.checkpoint(rid, 'candidate-cleanup/' + record['authoring']['attempt'], None)
    elif damage == 'start':
        from auto_agents_2.state_codec import put_wire_db
        with workflow.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            put_wire_db(db, rid, consumer['initial_resolution_repair'] + '/agent-start', 'null')
    before = deepcopy(workflow.authoring.candidates.record(ref))
    calls = list(workflow.agent.calls)
    origins = workflow.store.task_origin_state(rid)

    def forbidden(*args, **kwargs):
        pytest.fail('Response proof must not archive, dispatch, seal, install or publish state')

    for component, name in ((workflow.artifacts, 'put'), (workflow.store, '_put'),
                            (workflow.agent, 'invoke'), (workflow.authoring.candidates, 'quiesce'),
                            (workflow.authoring.candidates, 'seal_author'), (workflow.environments, '_command')):
        monkeypatch.setattr(component, name, forbidden)
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        snapshot = workflow.store.checkpoint_rows_db(db, rid, iterate_all=True)
        if damage:
            with pytest.raises(StateConflict):
                require_author_response(workflow, rid, record, expected, db=db)
        else:
            proof = require_author_response(workflow, rid, record, expected, db=db)
            assert proof['mode'] == 'synthetic_shared_adapter'
            assert proof['proposal']['invocation'] == invocation
            assert proof['cleanup']['supervisor'] == 'controlled-workflow-author'
        assert workflow.store.checkpoint_rows_db(db, rid, iterate_all=True) == snapshot
    assert workflow.authoring.candidates.record(ref) == before
    assert workflow.store.get(rid, key) == invocation
    assert workflow.agent.calls == calls and workflow.store.task_origin_state(rid) == origins
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) is None
    assert workflow.store.get(rid, 'develop/task/T1') == consumer


async def controlled_cli_response(tmp_path, monkeypatch, damage=None):
    """A local script transport contract, NOT installed/native/model qualification."""
    import test_candidate_initial_resolution as initial_fixture

    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.sandbox import SandboxRunner
    from auto_agents_2.util import write_json

    binary = tmp_path / 'controlled-initial-cli'
    home = tmp_path / 'controlled-native-home'
    home.mkdir()
    binary.write_text(f'#!{sys.executable}\n' + '''
import json,pathlib,sys
args=sys.argv[1:]
if args == ['--version']:
    print('controlled-initial-cli 1'); sys.exit(0)
wire=sys.stdin.read()
schema=json.loads(pathlib.Path(args[args.index('--output-schema')+1]).read_text())
if 'text_token' in schema.get('properties', {}):
    context=json.loads(wire.split('<context>\\n',1)[1].split('\\n</context>',1)[0])
    response={'text_token':pathlib.Path(context['context_files'][0]).read_text(),'image_token':''}
else:
    root=pathlib.Path.cwd()
    target=root/'calc.py'
    target.write_text('# controlled managed response\\n'+target.read_text())
    response={'summary':'Controlled managed output, not native qualification','recovery_request':None}
pathlib.Path(args[args.index('-o')+1]).write_text(json.dumps(response))
print(json.dumps({'type':'thread.started','thread_id':'controlled-initial-cli'}))
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}}))
''')
    binary.chmod(0o755)
    factory = initial_fixture.engine
    profiles = []

    def before_capture(project, agent):
        workflow = factory(project, agent)
        config = workflow.config.load().model_dump(mode='json')
        assert config['active_provider'] == 'codex'
        profiles.append(deepcopy(config['providers']['codex']['profile_map']))
        for profile in profiles[-1].values():
            if isinstance(profile, str):
                assert Path(profile).name == profile
                (home / (profile + '.config.toml')).write_text(
                    'model = "EXAMPLE_CONTROLLED_MODEL"\nmodel_reasoning_effort = "high"\n')
        config['providers']['codex'].update(binary=str(binary), environment={'CODEX_HOME': str(home)})
        write_json(workflow.config.path, config)
        return workflow

    with monkeypatch.context() as setup:
        setup.setattr(initial_fixture, 'engine', before_capture)
        workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    assert len(profiles) == 1
    assert workflow.store.get(rid, 'skills/policy') is None  # Existing explicit legacy fixture admission.
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    workflow.agent = ProviderRouter(workflow.config, workflow.store, workflow.sandbox)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    with hold_completion(monkeypatch), pytest.raises(StateConflict, match='typed completion handover'):
        await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']), base,
            consumer['request'], initialization=consumer['baseline_initialization'])
    assert Path(ref.source, 'calc.py').read_text().startswith('# controlled managed response\n')
    expected = author_response_inputs(workflow, record)
    operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
    invocation_key = 'invocation/' + operation
    invocation = workflow.store.get(rid, invocation_key)
    receipt = invocation['provider_receipt']
    if damage == 'transport_identity':
        invocation['provider_receipt']['identity'] = 'EXAMPLE_UNRELATED_TRANSPORT_IDENTITY'
        workflow.store.checkpoint(rid, invocation_key, invocation)
    elif damage == 'provider_result':
        workflow.store.checkpoint(rid, 'provider-result/' + operation, None)
    elif damage == 'provider_cleanup':
        workflow.store.checkpoint(rid, 'provider-cleanup/' + receipt['attempt'], None)
    calls = len([row for row in workflow.store.events(rid) if row['kind'] == 'agent.started'])
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        before = workflow.store.checkpoint_rows_db(db, rid, iterate_all=True)
        if damage:
            with pytest.raises(StateConflict):
                require_author_response(workflow, rid, record, expected, db=db)
        else:
            proof = require_author_response(workflow, rid, record, expected, db=db)
            assert proof['mode'] == 'native_transport'
            assert proof['provider_cleanup']['status'] == proof['cleanup']['status'] == 'cleaned'
            assert proof['cleanup']['transport_attempt'] == proof['provider_cleanup']['attempt']
            assert proof['provider_cleanup']['command_pid'] > 0 and proof['provider_cleanup']['process_start']
        assert workflow.store.checkpoint_rows_db(db, rid, iterate_all=True) == before
    if not damage:
        assert not Path(proof['cleanup']['supervisor']).exists()  # Normal stop removed it; independent proof persists.
    assert len([row for row in workflow.store.events(rid) if row['kind'] == 'agent.started']) == calls
    assert workflow.config.load().providers['codex'].profile_map == profiles[0]
    data = workflow.authoring.candidates.record(ref)
    assert data['status'] == 'WRITING' and not data.get('author_seal') and not data.get('acceptance')
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    return workflow, rid, consumer, record, ref


async def test_controlled_cli_response_reads_real_managed_cleanup_after_record_removal(tmp_path, monkeypatch):
    await controlled_cli_response(tmp_path, monkeypatch)


@pytest.mark.parametrize('damage', ['transport_identity', 'provider_result', 'provider_cleanup'])
async def test_controlled_cli_response_missing_independent_transport_facts_cannot_progress(tmp_path, monkeypatch, damage):
    await controlled_cli_response(tmp_path, monkeypatch, damage)
