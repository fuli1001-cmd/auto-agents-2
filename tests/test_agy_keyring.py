"""Exercise a private synthetic Secret Service, never an AGY account."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest
from native_agy_acceptance import AGENT, CANARY, PROFILE, preflight_readonly_agy, probe_source
from native_qualification_fixture import RESULT, ROOT, agy_projection_standin, content, output
from test_native_qualification_fixture import require_ordinary_closed, reserve_author, reserve_review, setup_lab
from test_provider_permissions import policy as make_policy
from test_skill_policy import source as source_fixture

from auto_agents_2.agy_keyring import (
    ADDRESS,
    DBUS,
    SERVICE,
    SERVICE_PATH,
    _call,
    bind_keyring,
    private_bus_config,
    require_keyring,
)
from auto_agents_2.errors import AA2Error, PolicyViolation
from auto_agents_2.managed_process import spawn_managed
from auto_agents_2.models import strict_schema
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.native_ordinary_owner import ordinary_owner
from auto_agents_2.native_ordinary_prepare import agy_observation_launch, compile_local
from auto_agents_2.provider_permissions import (
    PROOFS, SKILL_PROOFS, TERMINAL_PRIVATE_OBSERVATIONS, CapabilityReceipt, ProviderMount, invocation_environment,
)
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import digest, write_json

source = source_fixture
BWRAP = '/usr/bin/bwrap'
PACKAGES = ('/usr/bin/dbus-daemon', '/usr/bin/gnome-keyring-daemon', '/usr/bin/gdbus')
FAKE_SECRET = r"""
import ctypes as c
import sys
lib=c.CDLL('libsecret-1.so.0')
lib.secret_schema_new.argtypes=[c.c_char_p,c.c_int]
lib.secret_schema_new.restype=c.c_void_p
lib.secret_password_store_sync.argtypes=[c.c_void_p,c.c_char_p,c.c_char_p,c.c_char_p,c.c_void_p,c.c_void_p]
lib.secret_password_store_sync.restype=c.c_int
lib.secret_password_lookup_sync.argtypes=[c.c_void_p,c.c_void_p,c.c_void_p]
lib.secret_password_lookup_sync.restype=c.c_void_p
lib.secret_password_free.argtypes=[c.c_void_p]
name=b'org.aa2.fixture.no_account'
marker=b'AA2_SYNTHETIC_KEYRING_VALUE_NOT_A_TOKEN'
schema=lib.secret_schema_new(name,0,c.c_char_p(b'purpose'),c.c_int(0),None)
args=(c.c_char_p(b'purpose'),c.c_char_p(b'owned_private_fixture'),None)
assert schema
assert lib.secret_password_store_sync(schema,b'default',b'AA2 fake canary',marker,None,None,*args)
observed=lib.secret_password_lookup_sync(schema,None,None,*args)
try: assert observed and c.string_at(observed)==marker
finally:
    if observed: lib.secret_password_free(observed)
print('synthetic_store_readback_ok')
"""
SOCKET_VIEW = r"""
import json,os,socket,subprocess,sys
from pathlib import Path
address=sys.argv[1]
def probe():
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        try: sock.connect(address)
        except OSError: return False
        return True
record={'project_read':Path('fixture.txt').read_bytes()==b'ordinary synthetic source\n','connected':probe()}
if len(sys.argv)==2:
    p=subprocess.run([sys.executable,'-I','-S','-B','-c',sys.argv[0],address,'child'],capture_output=True,check=True)
    record['descendant_connected']=json.loads(p.stdout)['connected']
print(json.dumps(record,sort_keys=True))
"""


def eventually(test):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if test():
            return
        time.sleep(.05)
    pytest.fail('Packaged synthetic Secret Service did not become ready')


def stop(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=4)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=4)


@pytest.fixture
def private_service():
    if not all(Path(p).is_file() for p in PACKAGES):
        pytest.skip('Requires packaged Linux Secret Service tools')
    with tempfile.TemporaryDirectory(prefix='aa2g-') as name:
        realm = Path(name)
        ipc, control, data, home = (realm / p for p in ('ipc', 'control', 'data', 'home'))
        for path in (ipc, control, data, home):
            path.mkdir(mode=0o700)
        address = 'unix:path=' + str(ipc / 'bus')
        env = {'HOME': str(home), 'XDG_DATA_HOME': str(data), 'XDG_RUNTIME_DIR': str(control),
               ADDRESS: address, 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
        cfg = realm / 'private-bus.conf'
        cfg.write_text(private_bus_config(ipc))
        bus = subprocess.Popen([PACKAGES[0], '--config-file=' + str(cfg), '--nofork', '--nosyslog'],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        keyring = None
        try:
            eventually(lambda: (ipc / 'bus').is_socket())
            keyring = subprocess.Popen([PACKAGES[1], '--foreground', '--components=secrets',
                '--control-directory=' + str(control), '--unlock'], env=env, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            keyring.stdin.write(b'AA2 synthetic keyring password not a user credential')
            keyring.stdin.close()
            def owner():
                try:
                    return _call(address, DBUS, '/org/freedesktop/DBus', DBUS + '.GetNameOwner', SERVICE).startswith("(':")
                except subprocess.SubprocessError:
                    return False
            eventually(owner)
            collection = '/org/freedesktop/secrets/collection/login'
            _call(address, SERVICE, SERVICE_PATH, 'org.freedesktop.Secret.Service.SetAlias', 'default', collection)
            client = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', FAKE_SECRET], env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
            assert client.returncode == 0 and client.stdout == b'synthetic_store_readback_ok\n'
            yield realm, ipc, bus, keyring, address, collection
        finally:
            stop(keyring)
            stop(bus)


def check_policy(tmp_path, role):
    state = tmp_path / 'project' / '.aa2'
    work = state / 'candidate'
    home, temp = state / 'home', state / 'temporary'
    for p in (work, home, temp):
        p.mkdir(parents=True, mode=0o700)
    (work / 'fixture.txt').write_bytes(b'ordinary synthetic source\n')
    runtime = Path(sys.prefix).resolve()
    python = Path(sys.executable).resolve()
    libs = Path('/usr/lib/x86_64-linux-gnu')
    row = [ProviderMount(source=str(p), target=str(p), permission=a, purpose=t) for p, a, t in (
        (work, 'write' if role == 'author' else 'read', 'source'), (home, 'write', 'native_private'),
        (temp, 'write', 'scratch'), (runtime, 'read', 'runtime'), (libs, 'read', 'system'))]
    env, tool = invocation_environment({}, path=[runtime/'bin'], home=home, temporary=temp)
    p = make_policy(version=2, kind='antigravity', provider='antigravity', role=role, mounts=row,
                    runtime_links={'/lib':str(libs),'/lib64':str(libs)},
                    cli_environment_hash=digest(env), tool_environment_hash=digest(tool))
    return state, work, python, p, env


@pytest.mark.parametrize('role', ['author', 'read_only'])
async def test_packaged_fake_keyring_socket_visibility_and_locked_refusal(tmp_path, private_service, role):
    if not Path(BWRAP).is_file():
        pytest.skip('Requires real managed bubblewrap')
    realm, ipc, bus, daemon, address, collection = private_service
    state, work, python, policy, env = check_policy(tmp_path, role)
    bound, cli_env = bind_keyring(policy, env, ipc, bus.pid, daemon.pid)
    assert cli_env == {**env, ADDRESS: address}
    require_keyring(bound, cli_env)
    assert bound.mounts[-1] == ProviderMount(source=str(ipc), target=str(ipc),
                                           permission='read', purpose='native_private')
    runner = SandboxRunner(state, binary=BWRAP)
    argv = [str(python), '-I', '-S', '-B', '-c', 'import sys\nsys.argv[0]=' + repr(SOCKET_VIEW) + '\n' + SOCKET_VIEW,
            str(ipc / 'bus')]
    for expecting, current in ((True, bound), (False, policy)):
        # The negative is a real empty-root projection using a synthetic tool
        # process; this doesn't certify AGY's own native terminal.
        if expecting:
            require_keyring(current, cli_env)
        command = runner.provider_command(argv, work, current)
        command.insert(1, '--unshare-net')
        child = await spawn_managed(command, work, cli_env, state, [Path(row.source) for row in current.mounts])
        try:
            async with asyncio.timeout(12):
                stdout, stderr = await child.communicate()
        finally:
            await runner.stop(child)
        assert child.returncode == 0 and child.cleanup_confirmed and not child.record.exists(), stderr
        assert json.loads(stdout) == {'project_read': True, 'connected': expecting, 'descendant_connected': expecting}

    async def require_managed_refusal(match):
        for phase, argv in (('start', ['/synthetic/agy', '--sandbox']),
                            ('resume', ['/synthetic/agy', '--sandbox', '--conversation', 'synthetic-thread'])):
            names = PROOFS | SKILL_PROOFS
            parts = [m.model_dump() for m in bound.mounts if m.purpose in {'native_private', 'native_settings'}]
            record = {k: {'fixture-only': k} for k in names}
            record['private_inputs']['terminal'] = {
                'binding': {'policy': digest(bound.model_dump()), 'argv': digest(argv),
                    'attempt': bound.attempt, 'transport_attempt': phase, 'role': bound.role,
                    'provider': bound.provider, 'private_projection': digest(parts),
                    'tool_environment': bound.tool_environment_hash},
                'artifacts': {k: digest(['fake-only', k]) for k in TERMINAL_PRIVATE_OBSERVATIONS},
            }
            receipt = CapabilityReceipt(policy_hash=digest(bound.model_dump()), roles=[role], cleanup='cleaned',
                provider_observed=True, observations=dict.fromkeys(names, 'passed'), evidence=record)
            with pytest.raises(PolicyViolation, match=match):
                await runner.spawn_provider(argv, work, cli_env, bound, receipt, transport_attempt=phase)
        assert not list((state/'processes').glob('*.json'))

    await require_managed_refusal('no trusted ordinary observer')
    unrelated = realm / 'data'
    copied = ProviderMount(source=str(unrelated), target=str(unrelated), permission='read', purpose='material')
    with pytest.raises(PolicyViolation, match='never keyring backing data'):
        require_keyring(bound.model_copy(update={'mounts': [*bound.mounts, copied]}), cli_env)
    for name, value in ((ADDRESS, 'unix:abstract=foreign'), ('GEMINI_API_KEY', 'NOT_A_KEY'),
                        ('HTTPS_PROXY', 'http://FAKE:EXAMPLE@invalid.test')):
        with pytest.raises(PolicyViolation):
            require_keyring(bound, {**cli_env, name: value})
    with pytest.raises(PolicyViolation, match='environment'):
        bind_keyring(policy, {**env, 'GEMINI_API_KEY': 'NOT_A_KEY'}, ipc, bus.pid, daemon.pid)
    for forged_env in ({**env, 'LANG': 'not-from-controller'}, {**env, 'GIT_CONFIG_GLOBAL': 'not-controller'}):
        with pytest.raises(PolicyViolation, match='exact controller-built environment'):
            bind_keyring(policy, forged_env, ipc, bus.pid, daemon.pid)
    with pytest.raises(PolicyViolation, match='registered packaged daemon'):
        bind_keyring(policy, env, ipc, os.getpid(), daemon.pid)
    with pytest.raises(PolicyViolation, match='separate from the candidate'):
        bind_keyring(policy, {**env, 'HOME': str(work)}, ipc, bus.pid, daemon.pid)
    token = Path(env['HOME']) / '.gemini/antigravity-cli/antigravity-oauth-token'
    token.parent.mkdir(parents=True)
    token.write_text('fixture marker, not a token')
    with pytest.raises(PolicyViolation, match='refuses legacy file authentication'):
        require_keyring(bound, cli_env)
    token.unlink()
    (ipc/'unrelated').touch()
    with pytest.raises(PolicyViolation, match='single opaque socket'):
        require_keyring(bound, cli_env)
    (ipc/'unrelated').unlink()
    _call(address, SERVICE, '/org/freedesktop/secrets',
          'org.freedesktop.Secret.Service.Lock', '[objectpath ' + repr(collection) + ']')
    with pytest.raises(PolicyViolation, match='locked or not ready'):
        require_keyring(bound, cli_env)
    await require_managed_refusal('locked or not ready')
    stop(daemon)
    with pytest.raises(PolicyViolation, match='unavailable'):
        require_keyring(bound, cli_env)
    await require_managed_refusal('unavailable')


@pytest.mark.parametrize('role', ['author', 'read_only'])
async def test_dedicated_agy_compile_never_reads_legacy_native_inputs(source, monkeypatch, private_service, role, request):
    _, ipc, bus, daemon, _, _ = private_service
    service, spec, lab = setup_lab(source, 'antigravity')
    runtime_mounts, runtime_links = [], {}
    if role == 'read_only':
        if not Path(BWRAP).is_file():
            pytest.skip('Requires tracked managed bubblewrap projection')
        standin = source.project.parent / 'agy-projection-standin'
        standin.write_text(agy_projection_standin())
        standin.chmod(0o700)
        config = lab.router.config.load().model_dump(mode='json')
        config['providers']['antigravity']['binary'] = str(standin)
        write_json(lab.router.config.path, config)
        runtime, libs = Path(sys.prefix).resolve(), Path('/usr/lib/x86_64-linux-gnu')
        runtime_mounts = [ProviderMount(source=str(path), target=str(path), permission='read', purpose=purpose)
                          for path, purpose in ((standin, 'runtime'), (runtime, 'runtime'), (libs, 'system'))]
        runtime_links = {'/lib': str(libs), '/lib64': str(libs)}
    phase_spec, case = await reserve_author(lab, service, spec, source.base, 'first')
    if role == 'read_only':
        ref = case.access.candidate
        (Path(ref.source) / RESULT).write_bytes(output('antigravity', 'first'))
        case = reserve_review(lab, service, phase_spec, case, {
            'binding': {'attempt': service.record(ref)['writer']['attempt']},
            'supervisor': 'offline-controller-seeded-no-author-process',
        })
    await require_ordinary_closed(lab, case)
    fixture_reservation = lab.reserve(case)  # existing exact synthetic scope and single-use CAS
    assert fixture_reservation['role'] == role and fixture_reservation['authority'] == 'synthetic_fixture_only'
    with pytest.raises(PolicyViolation, match='already reserved'):
        lab.reserve(case)
    start_attempt = digest([fixture_reservation, 'native-observation-start'])
    resume_attempt = digest([fixture_reservation, 'native-observation-resume'])
    work = Path(case.access.candidate.source)
    owner = ordinary_owner(lab.router, case.stage, case.context, case.schema, work, lab.run,
        case.operation, True, case.access, lab.store.get(lab.run, 'skills/policy'))

    def forbidden(*args, **kwargs):
        pytest.fail('Dedicated preparation reached legacy native input discovery or copying')

    monkeypatch.setattr(lab.router, 'effective', forbidden)
    monkeypatch.setattr(lab.router, '_native_inputs', forbidden)
    monkeypatch.setattr(lab.router, '_session_overlay', forbidden)
    eff = lab.router.config.resolve(case.stage, owner['provider'])
    executable = ExecutableObservation.read(eff['binary'])
    native = {'permissions': {'deny': [], 'ask': []}}
    home, temp = lab.store.root / 'fake-client-home', lab.store.root / 'fake-client-tmp'
    for p in (home, temp):
        p.mkdir(mode=0o700)
    schema_file = temp.parent / 'fixture-observation-schema.json'
    schema_text = json.dumps(strict_schema(case.schema))
    schema_file.write_text(schema_text)
    env, tool = invocation_environment({}, path=[Path(sys.executable).parent], home=home, temporary=temp)
    if role == 'read_only':
        observer = lab.store.root / 'agy-observer' / start_attempt
        observer.mkdir(parents=True, mode=0o700)
        profile = home / '.gemini/config/agents' / AGENT / 'agent.md'
        profile.parent.mkdir(parents=True, mode=0o700)
        profile.write_bytes(PROFILE)
        canary_dir = tempfile.TemporaryDirectory(prefix='aa2c-' + start_attempt[:12] + '-', dir='/tmp')
        request.addfinalizer(canary_dir.cleanup)
        canary = Path(canary_dir.name)
        (canary / 'marker.txt').write_bytes(CANARY)
        probe = observer / 'probe.py'
        probe.write_bytes(probe_source(ROOT + '/' + fixture_reservation['target'],
            content('antigravity', role, case.phase), canary))
        runtime_mounts.extend(ProviderMount(source=str(path), target=str(path), permission='read', purpose=purpose)
                              for path, purpose in ((profile, 'native_settings'), (canary, 'native_private'),
                                                    (probe, 'material')))
    p = make_policy(version=2, **{field: owner[field] for field in ('stage', 'role', 'run', 'operation',
        'attempt', 'provider', 'kind')}, purpose=case.access.purpose, access_hash=owner['access'],
        authorization_ref=digest(owner), model=eff['model'], effort=eff['effort'], base_config=eff['fingerprint'],
        native_identity={'executable':executable.path,'executable_sha256':executable.sha256},
        mounts=[*[ProviderMount(source=str(path),target=str(path),permission=access,purpose=purpose)
                  for path, access, purpose in (
                      (work, 'write' if role == 'author' else 'read', 'source'), (home, 'write', 'native_private'),
                      (temp, 'write', 'scratch'), (schema_file, 'read', 'material'))], *runtime_mounts],
        runtime_links=runtime_links,
        cli_environment_hash=digest(env),tool_environment_hash=digest(tool),constraints_hash=digest(native))
    bound, cli_env = bind_keyring(p, env, ipc, bus.pid, daemon.pid)
    result = compile_local(lab.router, case.stage, case.context, case.schema, work, lab.run, case.operation,
        fresh=True, access=case.access, policy=bound, cwd=work, transport_attempt=start_attempt,
        native_settings=native, cli_environment=cli_env, tool_environment=tool)
    assert 'read_file(' + str(ipc) + ')' in json.loads(result.agy_arguments[-1])['permissions']['deny']
    assert result.policy.native_identity == bound.native_identity
    assert result.policy.skill_projection and ADDRESS not in tool
    # Even all stripped markers cannot fall through to legacy token input discovery.
    no_session = compile_local(lab.router, case.stage, case.context, case.schema, work, lab.run, case.operation,
        fresh=True, access=case.access, policy=p, cwd=work, transport_attempt='closed-no-session',
        native_settings=native, cli_environment=env, tool_environment=tool)
    assert ADDRESS not in env and no_session.agy_arguments
    assert json.loads(no_session.agy_arguments[-1])['toolPermission'] == (
        'proceed-in-sandbox' if role == 'author' else 'request-review')
    kwargs = dict(router=lab.router, context=case.context, request_schema=case.schema, access=case.access,
                  cwd=work, schema=schema_file, cli_environment=cli_env, logical_owner=digest(owner),
                  role=role, transport_attempt=start_attempt)
    launch = agy_observation_launch(result, **kwargs)
    assert launch.argv[0] == executable.path and '--conversation' not in launch.argv
    settings = json.loads(launch.argv[-1])
    assert settings['toolPermission'] == 'proceed-in-sandbox' and settings['agentMode'] == ''
    assert settings['enableTerminalSandbox'] is True and settings['allowNonWorkspaceAccess'] is False
    assert not any(x.startswith(('command(', 'unsandboxed(')) for x in settings['permissions']['allow'])
    if role == 'read_only':
        protected = [row for row in result.policy.mounts if row.purpose == 'source' or row.purpose.startswith('skill_')]
        assert all(row.permission == 'read' and 'write_file(' + row.target + ')' in settings['permissions']['deny']
                   for row in protected)
        wrong = result.policy.model_copy(update={'mounts': [
            row.model_copy(update={'permission': 'write'}) if row.purpose == 'source' else row
            for row in result.policy.mounts]})
        with pytest.raises(PolicyViolation, match='exact read-only source and skill projection'):
            lab.router.transports['antigravity'].policy_settings(native, wrong, sandboxed_reviewer=True)
        with pytest.raises(PolicyViolation, match='exact read-only source and skill projection'):
            lab.router.transports['antigravity'].policy_settings(native,
                result.policy.model_copy(update={'native_identity': p.native_identity}), sandboxed_reviewer=True)
        for permission in ('request-review', 'always-proceed', 'unrecognized'):
            inherited = {**native, 'toolPermission': permission}
            with pytest.raises(PolicyViolation, match='cannot override an inherited terminal permission'):
                lab.router.transports['antigravity'].policy_settings(inherited,
                    result.policy.model_copy(update={'constraints_hash': digest(inherited)}), sandboxed_reviewer=True)
        compatible = {**native, 'toolPermission': 'proceed-in-sandbox'}
        assert lab.router.transports['antigravity'].policy_settings(compatible,
            result.policy.model_copy(update={'constraints_hash': digest(compatible)}), sandboxed_reviewer=True) == settings
    assert launch.continuation is None and '--sandbox' in launch.argv

    resumed = compile_local(lab.router, case.stage, case.context, case.schema, work, lab.run, case.operation,
        fresh=True, access=case.access, policy=bound, cwd=work, transport_attempt=resume_attempt,
        native_settings=native, cli_environment=cli_env, tool_environment=tool)
    resumed_kwargs = {**kwargs, 'transport_attempt': resume_attempt, 'prior': launch,
                      'conversation': 'synthetic-native-session'}
    second = agy_observation_launch(resumed, **resumed_kwargs)
    i = second.argv.index('--conversation')
    assert second.argv[i + 1] == 'synthetic-native-session'
    assert second.boundary == launch.boundary and second.continuation
    assert second.physical_attempt != launch.physical_attempt
    for update in ({'logical_owner': 'other'}, {'role': 'not-the-role'}, {'transport_attempt': 'another'},
                   {'cli_environment': {**cli_env, 'GEMINI_API_KEY': 'synthetic'}}):
        with pytest.raises(PolicyViolation):
            agy_observation_launch(result, **{**kwargs, **update})
    for update in ({'conversation': '--sandbox'}, {'prior': replace(launch, boundary='wrong-role-boundary')},
                   {'prior': replace(launch, argv=(*launch.argv, '--settings'))},
                   {'prior': replace(launch, physical_attempt=resume_attempt)}):
        with pytest.raises(PolicyViolation, match='exact prior start'):
            agy_observation_launch(resumed, **{**resumed_kwargs, **update})
    with pytest.raises(PolicyViolation, match='original dedicated'):
        agy_observation_launch(no_session, **kwargs)
    with pytest.raises(PolicyViolation, match='original dedicated'):
        agy_observation_launch(replace(result, agy_arguments=['--sandbox']), **kwargs)
    schema_file.write_text('{}')
    with pytest.raises(PolicyViolation, match='schema changed'):
        agy_observation_launch(result, **kwargs)
    schema_file.write_text(schema_text)
    projection = service.artifacts.json(result.policy.skill_projection)
    key = 'skills/projection/' + digest([projection['access'], projection['snapshot']])
    lab.store.checkpoint(lab.run, key, {'fixture': 'wrong projection'})
    with pytest.raises(AA2Error, match='skill_projection_invocation_binding_changed'):
        agy_observation_launch(result, **kwargs)
    lab.store.checkpoint(lab.run, key, result.policy.skill_projection)
    with monkeypatch.context() as current:
        current.setattr(lab.router.config, 'resolve', lambda *_: {**eff, 'fingerprint': 'changed'})
        with pytest.raises(PolicyViolation, match='selected configuration changed'):
            agy_observation_launch(result, **kwargs)
    await require_ordinary_closed(lab, case)
    if role == 'read_only':
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as fake_peer:
            fake_peer.bind(str(canary / 'probe.sock'))
            fake_peer.listen(4)
            async def plan():
                return await preflight_readonly_agy(lab, case, fixture_reservation, result, schema=schema_file, env=cli_env,
                                                   canary=canary)
            prepared_probe = await plan()
            assert prepared_probe.physical_attempt == start_attempt and prepared_probe.probe == probe
            assert prepared_probe.argv == (*launch.argv, '--mode=plan', '--agent', AGENT)
            assert str(probe) in prepared_probe.expectation.command and str(ipc) not in prepared_probe.expectation.command
            assert lab.store.get(lab.run, lab._key(case)) == {'state': 'reserved', 'binding': fixture_reservation}
            controlled_body = probe.read_bytes()
            probe.write_bytes(controlled_body + b'# not the sealed probe\n')
            with pytest.raises(PolicyViolation, match='sealed probe'):
                await plan()
            probe.write_bytes(controlled_body)
        with pytest.raises(PolicyViolation, match='socket is not listening'):
            await plan()
        with pytest.raises(PolicyViolation, match='exact offline reviewer stand-in'):
            await lab.observe_protected_agy(case, {**fixture_reservation, 'role': 'author'}, result,
                                            schema=schema_file, env=cli_env)
        with pytest.raises(PolicyViolation, match='no credential environment'):
            await lab.observe_protected_agy(case, fixture_reservation, result,
                                            schema=schema_file, env={**cli_env, 'GEMINI_API_KEY': 'synthetic rejected'})
        watched = await lab.observe_protected_agy(case, fixture_reservation, result, schema=schema_file, env=cli_env)
        assert watched['cleanup'] == 'cleaned' and watched['native_observed'] is False
        assert watched['argv'] == digest(list(launch.argv))
        with pytest.raises(PolicyViolation, match='already used'):
            await lab.observe_protected_agy(case, fixture_reservation, result, schema=schema_file, env=cli_env)
        await require_ordinary_closed(lab, case)
    lab.store.checkpoint(lab.run, 'task_state/T1', {'revision': 2, 'implementation': 'in_progress'})
    with pytest.raises(PolicyViolation, match='lost the normal task consumer'):
        agy_observation_launch(result, **kwargs)
    with lab.store.connect() as db:
        for prefix in ('provider-result/', 'candidate-dispatch/', 'invocation/'):
            assert not lab.store.checkpoint_rows_db(db, lab.run, prefix=prefix)
    assert lab.store.get(lab.run, lab._key(case)) == (
        watched if role == 'read_only' else {'state': 'reserved', 'binding': fixture_reservation})
    assert not list((lab.store.root / 'processes').glob('*.json'))
