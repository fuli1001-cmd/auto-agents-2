"""Transport preparation only: no provider process or capability qualification."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_candidate_environment_failure import fail, prepared

from auto_agents_2.candidate_environment_failure import diagnosis_access, diagnosis_scope
from auto_agents_2.errors import ProviderError
from auto_agents_2.faults import StateConflict
from auto_agents_2.providers import ProviderRouter
from auto_agents_2.recovery import Diagnosis
from auto_agents_2.review_materials import ReviewMaterialChanged
from auto_agents_2.transports import AntigravityTransport, CodexTransport
from auto_agents_2.util import digest, write_json
from auto_agents_2.workspace import file_digest


@pytest.mark.parametrize('kind', ['codex', 'antigravity'])
@pytest.mark.parametrize('scenario', ['inline', 'cold', 'git_drift', 'skill_block', 'prep_retry'])
async def test_failed_readonly_transport_keeps_real_cwd_without_launch(tmp_path, monkeypatch, kind, scenario):
    case = prepared(tmp_path)
    workflow, rid, plan, base, context = case
    body = workflow.config.load().model_dump(mode='json')
    body['active_provider'] = kind
    body['providers'] = {kind: body['providers'][kind]}
    write_json(workflow.config.path, body)
    boundary, saved, ref = await fail(case)
    await workflow._wait_prerequisite(rid, boundary)
    binding = workflow.store.get(rid, 'recovery/active')['failure']['evidence']['candidate_environment_failure']
    native = workflow.store.root / 'fake-native-private'
    native.mkdir()
    transport = CodexTransport() if kind == 'codex' else AntigravityTransport()
    monkeypatch.setattr(transport, 'native_home', lambda _: native)
    router = ProviderRouter(workflow.config, workflow.store, workflow.sandbox, transports={kind: transport})
    effective = {'kind': kind, 'provider': kind, 'binary': '/usr/bin/false', 'model': 'EXAMPLE_MODEL',
        'effort': 'high', 'native_profile': '', 'level': 'fixture', 'prompt_profile': '', 'args': [],
        'environment': {'CODEX_HOME': str(native)}, 'fingerprint': digest(['no-launch-fixture', kind])}
    monkeypatch.setattr(router, 'effective', lambda stage, provider: effective)
    # This is transport-only input. No material capability is mocked as passed.
    prepare_context = router._prepare_context
    attachment = workflow.artifacts.put('inert fixture attachment', 'document')
    attachment_path = workflow.artifacts.root / attachment['hash'][:2] / attachment['hash']
    def inline_context(stage, *args):
        if stage == 'material_probe':
            return prepare_context(stage, *args)
        return SimpleNamespace(payload={'fixture': 'readonly transport wiring',
            **({'context_files': [str(attachment_path)]} if scenario == 'cold' else {})},
            version='fixture-inline', purpose='recovery_diagnosis', selections=[], reference_map={})
    monkeypatch.setattr(router, '_prepare_context', inline_context)
    async def no_probe(*args, **kwargs):
        pytest.fail('An inlined no-launch fixture must not fabricate or launch a material probe')
    if scenario != 'cold':
        monkeypatch.setattr(router, '_ensure_material_read', no_probe)
    else:
        async def fixture_version(eff, work, image_read=False):
            # A synthetic version input reaches the probe preparation branch;
            # no capability receipt or observed_read result is manufactured.
            assert work != Path(ref.source)
            return {'key': digest(['fixture-version', kind]), 'binary': eff['binary'],
                'binary_hash': file_digest(Path(eff['binary'])), 'version_hash': digest('EXAMPLE_VERSION')}
        monkeypatch.setattr(router, '_material_identity', fixture_version)
    from auto_agents_2.providers import create_view
    def no_source_copy(*args, **kwargs):
        assert args[0] != Path(ref.source), 'Do not copy the authored directory for diagnosis'
        assert scenario == 'cold', 'Only the independent empty material probe may create a view'
        return create_view(*args, **kwargs)
    monkeypatch.setattr('auto_agents_2.providers.create_view', no_source_copy)
    if scenario == 'skill_block':
        def qualified_dispatch_required(stage, run, operation, access):
            assert access.mode == 'read_only' and access.input_seal == binding['source']
            raise StateConflict('normal_native_policy_dispatch_unqualified')
        monkeypatch.setattr(router, '_require_skill_dispatch', qualified_dispatch_required)
    argv_method = transport.argv
    seen = []
    preparation_failed = False
    def argv(eff, work, schema, output, prompt, previous, images, context_files=(), *, access=None):
        nonlocal preparation_failed
        if scenario == 'prep_retry' and not preparation_failed:
            preparation_failed = True
            raise ValueError('Controlled argv preparation fault; no spawn was attempted')
        if scenario == 'cold':
            assert work != Path(ref.source) and access is None
        else:
            assert work == Path(ref.source) and access.mode == 'read_only' and not access.lease
            assert access.input_seal == binding['source']
        seen.append((access, output))
        result = argv_method(eff, work, schema, output, prompt, previous, images, context_files, access=access)
        if kind == 'codex':
            assert result[result.index('-s') + 1] == 'read-only'
            assert result[result.index('-C') + 1] == str(work)
        return result
    monkeypatch.setattr(transport, 'argv', argv)
    launches = []
    async def stop_before_spawn(argv, cwd, env, writes, reads=(), overlays=(), **kwargs):
        assert argv[0] == '/usr/bin/false'
        if scenario != 'cold':
            assert cwd == Path(ref.source)
            assert [cwd.stat().st_dev, cwd.stat().st_ino] == ref.directory_identity
            assert (cwd.parent / 'public-git', cwd / '.git') in kwargs['readonly_overlays']
        else:
            assert cwd != Path(ref.source)
        assert cwd not in writes and all(not cwd.is_relative_to(path) and not path.is_relative_to(cwd) for path in writes)
        assert cwd not in kwargs['hidden']
        command = router.sandbox.command(argv, cwd, writes, reads, overlays, **kwargs)
        mounts = [command[i:i + 3] for i, arg in enumerate(command) if arg in {'--bind', '--ro-bind'}]
        assert ['--ro-bind', str(cwd), str(cwd)] in mounts
        assert ['--bind', str(cwd), str(cwd)] not in mounts
        assert not any(row[0] == '--bind' and Path(row[2]).is_relative_to(cwd) for row in mounts)
        launches.append(command)
        if scenario == 'cold':
            assert ref.source not in command
        if scenario != 'git_drift':
            raise asyncio.CancelledError('Transport preparation observed; provider intentionally NOT launched')
        # Simulate only terminal bytes to test return validation. No OS process,
        # native tool, cleanup proof or provider capability is created.
        response = Diagnosis(action='diagnose', reason='unaccepted fixture result', evidence_refs=['failure']).model_dump()
        seen[-1][1].write_text(json.dumps(response))
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        event = ({'type': 'turn.completed', 'usage': {}} if kind == 'codex' else
                 {'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': response, 'usage': {}}})
        stdout.feed_data((json.dumps(event) + '\n').encode())
        stdout.feed_eof()
        stderr.feed_eof()
        class Input:
            def write(self, data):
                pass
            async def drain(self):
                pass
            def close(self):
                pass
        async def wait():
            (cwd.parent / 'public-git/HEAD').write_text('ref: refs/heads/changed-fixture\n')
            return 0
        return SimpleNamespace(stdin=Input(), stdout=stdout, stderr=stderr, wait=wait,
            returncode=0, pid=0, command_pid=None, cleanup_confirmed=False,
            record=workflow.store.root / 'processes/not-launched-fixture.json')
    monkeypatch.setattr(router.sandbox, 'spawn', stop_before_spawn)
    if scenario == 'git_drift':
        async def no_process_cleanup(process):
            assert process.pid == 0 and not process.cleanup_confirmed
        monkeypatch.setattr(router.sandbox, 'stop', no_process_cleanup)
    request = {'review_kind': 'recovery_diagnosis', 'failure': {'kind': 'environment', 'task_id': 'T1',
        'id': 'fixture-transport-observation'}, 'plan': {'summary': 'No-launch readonly wiring fixture'}}
    with diagnosis_scope(workflow, rid, binding):
        access = diagnosis_access('recovery_diagnosis', Path(ref.source), rid)
        if scenario == 'prep_retry':
            with pytest.raises(ProviderError, match='material is unavailable') as fault:
                await router.invoke('recovery_diagnosis', request, Diagnosis, Path(ref.source), rid,
                                    'fixture-failed-source-read', fresh=True, access=access)
            assert isinstance(fault.value.__cause__, ValueError) and 'preparation fault' in str(fault.value.__cause__)
            with workflow.store.connect() as db:
                assert not workflow.store.checkpoint_rows_db(db, rid, prefix='failed-source-dispatch/')
            assert not launches
        error = (StateConflict if scenario == 'skill_block' else
                 ReviewMaterialChanged if scenario == 'git_drift' else asyncio.CancelledError)
        with pytest.raises(error):
            await router.invoke('recovery_diagnosis', request, Diagnosis, Path(ref.source), rid,
                                'fixture-failed-source-read', fresh=True, access=access)
        with pytest.raises(StateConflict, match='material preparation|already reserved|unqualified'):
            await router.invoke('recovery_diagnosis', request, Diagnosis, Path(ref.source), rid,
                                'fixture-failed-source-read', fresh=True, access=access)
    assert len(launches) == len(seen) == (0 if scenario == 'skill_block' else 1)
    material = workflow.store.get(rid, 'materials/fixture-failed-source-read')
    if scenario in {'inline', 'git_drift', 'prep_retry'}:
        assert material['failed_source_read']['source'] == ref.source
        assert material['failed_source_read']['mode'] == 'read_only'
        assert material['failed_source_read']['public_git']['workspace'] == str(Path(ref.source).parent / 'public-git')
        assert material['capability']['native_read_test'] == 'uncertified'
    else:
        assert material is None
        with workflow.store.connect() as db:
            assert not workflow.store.checkpoint_rows_db(db, rid, prefix='failed-source-dispatch/')
            assert not workflow.store.checkpoint_rows_db(db, rid, prefix='material-capability/')
            pending = workflow.store.checkpoint_rows_db(db, rid, prefix='failed-source-materials/')
        if scenario == 'cold':
            assert len(pending) == 1 and pending[0][1]['phase'] == 'started'
    assert workflow.store.get(rid, 'provider-result/fixture-failed-source-read') is None
    assert workflow.config.load().active_provider == kind
    assert not list((workflow.store.root / 'processes').glob('*.json'))
    assert workflow.authoring.candidates.record(ref)['pending_derivation']
