"""Policy and real outer projection tests; not native-provider capability proofs."""
import subprocess
import sys
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture

from auto_agents_2.authoring import AUTHOR_SCHEMAS
from auto_agents_2.candidate_workspace import CandidateSpec, WorkspaceAccess
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.provider_permissions import (
    PROOFS,
    READ_PURPOSES,
    SKILL_PROOFS,
    TERMINAL_PRIVATE_OBSERVATIONS,
    CapabilityReceipt,
    ProviderInvocationPolicy,
    ProviderMount,
    invocation_environment,
    invocation_role,
    validate_mounts,
)
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.transports import AntigravityTransport, CodexTransport
from auto_agents_2.util import digest
from auto_agents_2.workspace import git

candidate = candidate_fixture


def policy(**updates):
    return ProviderInvocationPolicy.model_validate({
        'role': 'author', 'stage': 'implement', 'purpose': 'implementation', 'run': 'fixture-run',
        'operation': 'fixture-operation', 'attempt': 'fixture-attempt', 'access_hash': 'fixture-access',
        'provider': 'codex', 'kind': 'codex', 'model': 'gpt-6-astra', 'effort': 'high',
        'base_config': 'fixture-base', 'native_identity': {'core': 'fixture-core'}, 'mounts': [],
        'cli_environment_hash': digest({}), 'tool_environment_hash': digest({}), 'tools': [],
        'backend': 'unverified-fixture', 'constraints_hash': 'fixture-constraints',
        'authorization_ref': 'fixture-scope', **updates})


@pytest.mark.parametrize('stage,purpose', sorted(AUTHOR_SCHEMAS))
async def test_author_role_requires_the_exact_registered_lease(candidate, stage, purpose, tmp_path, monkeypatch):
    def require_role(service, access, args):
        assert invocation_role(stage, access, service, **args) == 'author'
        for changed in ({'lease': 'other'}, {'purpose': 'metadata_correction'}):
            with pytest.raises(PolicyViolation):
                invocation_role(stage, access.model_copy(update=changed), service, **args)
        with pytest.raises(PolicyViolation):
            invocation_role(stage, access, service, **{**args, 'attempt': 'another-attempt'})

    if purpose == 'final_task_repair':
        # This purpose needs a real failed-final source and named repair permit;
        # a generic CandidateSpec is not authority to create its writer.
        import test_workflow
        from test_final_task_repair_route import (
            test_real_final_review_repair_reexecutes_checks_and_waits_for_new_acceptance as exercise,
        )
        create, seen = test_workflow.engine, []
        def configured(*args, **kwargs):
            workflow = create(*args, **kwargs)
            invoke = workflow.agent.invoke
            async def inspect(stage, context, schema, work, run, operation, fresh=False, *, access=None):
                if access is not None and access.purpose == 'final_task_repair':
                    service = workflow.authoring.candidates
                    data = service.record(access.candidate)
                    require_role(service, access, dict(run=run, operation=operation, attempt=data['writer']['attempt']))
                    seen.append(access.candidate.id)
                return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
            monkeypatch.setattr(workflow.agent, 'invoke', inspect)
            return workflow
        monkeypatch.setattr(test_workflow, 'engine', configured)
        project = tmp_path / 'named-repair'
        project.mkdir()
        await exercise(project, monkeypatch, None)
        assert len(seen) == 1
        return
    service, first, project = candidate
    spec = CandidateSpec(run=first.run, operation='fixture-author', stage=stage, purpose=purpose,
                         generation=1, allowed_paths=['*'])
    ref = service.create(spec, git(project, 'rev-parse', 'HEAD'))
    access = service.begin_write(ref, attempt='fixture-attempt')
    args = dict(run=ref.run, operation='fixture-author/workspace/1', attempt='fixture-attempt')
    require_role(service, access, args)


@pytest.mark.parametrize('stage,purpose', [(s, p) for s, ps in READ_PURPOSES.items() for p in sorted(ps)])
def test_read_roles_never_inherit_an_author_lease(candidate, stage, purpose):
    service, ref, _ = candidate
    access = WorkspaceAccess(mode='read_only', purpose=purpose, candidate=ref, input_seal=ref.seal)
    args = dict(run=ref.run, operation='read', attempt='fixture-read')
    assert invocation_role(stage, access, service, **args) == 'read_only'
    with pytest.raises(PolicyViolation):
        invocation_role(stage, access.model_copy(update={'lease': 'writer'}), service, **args)
    with pytest.raises(PolicyViolation):
        invocation_role(stage, access.model_copy(update={'purpose': 'unknown'}), service, **args)


def test_metadata_correction_keeps_original_stage_but_cannot_inherit_write(candidate):
    service, ref, _ = candidate
    access = WorkspaceAccess(mode='read_only', purpose='metadata_correction', candidate=ref, input_seal=ref.seal)
    args = dict(run=ref.run, operation='correction', attempt='fixture-correction')
    assert invocation_role('implement', access, service, **args) == 'read_only'
    with pytest.raises(PolicyViolation):
        invocation_role('plan', access, service, **args)
    with pytest.raises(PolicyViolation):
        invocation_role('implement', access.model_copy(update={'lease': 'writer'}), service, **args)


@pytest.mark.parametrize('missing', sorted(PROOFS))
def test_unknown_or_missing_native_capability_never_authorizes_dispatch(missing):
    p = policy()
    receipt = CapabilityReceipt(policy_hash=digest(p.model_dump()), roles=['author'], cleanup='cleaned',
        provider_observed=True, observations={key: 'passed' for key in PROOFS},
        evidence={key: {'fixture-only': key} for key in PROOFS})
    receipt.require(p)  # A structural check only, not a native qualification.
    for status in ('failed', 'not_run', 'unknown'):
        receipt.observations[missing] = status
        with pytest.raises(PolicyViolation):
            receipt.require(p)
    receipt.observations[missing] = 'passed'
    for changed in ({'base_config': 'changed'}, {'role': 'read_only'}, {'tools': ['new-tool']}):
        with pytest.raises(PolicyViolation):
            receipt.require(p.model_copy(update=changed))
    receipt.provider_observed = False
    with pytest.raises(PolicyViolation):
        receipt.require(p)


@pytest.mark.parametrize('kind', ['codex', 'antigravity'])
@pytest.mark.parametrize('role', ['author', 'read_only'])
@pytest.mark.parametrize('resuming', [False, True])
async def test_v2_managed_launch_needs_trusted_terminal_private_evidence(tmp_path, monkeypatch, kind, role, resuming):
    private = str(tmp_path / 'private')
    p = policy(version=2, kind=kind, provider=kind, role=role, tool_environment_hash=digest({'HOME': 'tool'}),
               mounts=[ProviderMount(source=private, target=private, permission='write', purpose='native_private')])
    launch = ['/synthetic/cli', 'exec'] if kind == 'codex' else ['/synthetic/cli', '--sandbox']
    resume = ['resume', 'fixture-session'] if kind == 'codex' else ['--conversation', 'fixture-session']
    argv = [*launch, *resume] if resuming else launch
    physical = 'fixture-physical-resume' if resuming else 'fixture-physical-start'
    required = PROOFS | SKILL_PROOFS
    receipt = CapabilityReceipt(policy_hash=digest(p.model_dump()), roles=[role], cleanup='cleaned',
        provider_observed=True, observations=dict.fromkeys(required, 'passed'),
        evidence={key: {'fixture-only': key} for key in required})

    async def forbidden(*args, **kwargs):
        pytest.fail('An unverified managed invocation reached a native subprocess')

    monkeypatch.setattr('auto_agents_2.managed_process.spawn_managed', forbidden)
    runner = SandboxRunner(tmp_path)
    async def check(message, *, command=argv, attempt=physical):
        with pytest.raises(PolicyViolation, match=message):
            await runner.spawn_provider(command, tmp_path, {}, p, receipt, transport_attempt=attempt)

    await check('observations are absent')
    proof = {key: digest(['fixture-only', key]) for key in TERMINAL_PRIVATE_OBSERVATIONS}
    row = {'policy': receipt.policy_hash, 'argv': digest(argv), 'attempt': p.attempt,
           'transport_attempt': physical, 'role': role, 'provider': kind,
           'private_projection': digest([mount.model_dump() for mount in p.mounts]),
           'tool_environment': p.tool_environment_hash}
    receipt.evidence['private_inputs']['terminal'] = {'binding': row, 'artifacts': proof}
    # Exact artifacts are structural fixture data, not records from a native
    # observer. Never allow them to open the actual supervisor.
    await check('no trusted ordinary observer' if kind == 'codex' else 'dedicated keyring')
    await check('observations are absent', command=launch if resuming else [*launch, *resume])
    await check('observations are absent', attempt=physical + '-other')
    await check('exact private projection', attempt=None)
    for changed, value in {'role': 'other', 'attempt': 'other', 'provider': 'other',
                           'tool_environment': 'other', 'private_projection': 'other'}.items():
        receipt.evidence['private_inputs']['terminal']['binding'] = {**row, changed: value}
        await check('observations are absent')
    receipt.evidence['private_inputs']['terminal']['binding'] = row
    for name in TERMINAL_PRIVATE_OBSERVATIONS:
        receipt.evidence['private_inputs']['terminal']['artifacts'] = {**proof, name: True}
        await check('observations are absent')
        receipt.evidence['private_inputs']['terminal']['artifacts'] = {k: v for k, v in proof.items() if k != name}
        await check('observations are absent')
    receipt.evidence['private_inputs']['terminal']['artifacts'] = proof
    receipt.provider_observed = False
    await check('capability unavailable')
    assert not list((tmp_path / 'processes').glob('*.json'))


def test_environment_filters_injections_and_preserves_cli_proxy_only(tmp_path):
    inherited = {'HTTP_PROXY': 'http://EXAMPLE_PROXY.invalid', 'SSH_AUTH_SOCK': '/EXAMPLE_SOCKET',
        'NODE_OPTIONS': '--require=EXAMPLE_INJECTION', 'PYTHONPATH': '/EXAMPLE_INJECTION',
        'WSL_INTEROP': '/EXAMPLE_INTEROP', 'EXAMPLE_TOKEN': 'UNMISTAKABLE_PLACEHOLDER'}
    cli, tool = invocation_environment(inherited, path=[Path(sys.executable).parent],
        home=tmp_path / 'home', temporary=tmp_path / 'tmp', native={'CODEX_HOME': str(tmp_path / 'private')})
    assert cli['HTTP_PROXY'] == inherited['HTTP_PROXY'] and 'HTTP_PROXY' not in tool
    assert 'CODEX_HOME' in cli and 'CODEX_HOME' not in tool
    assert not (set(inherited) - {'HTTP_PROXY'}) & cli.keys()
    assert not (set(inherited) - {'HTTP_PROXY'}) & tool.keys()
    assert inherited['NODE_OPTIONS'] == '--require=EXAMPLE_INJECTION'


def test_agy_inputs_are_exact_and_unrelated_json_is_never_inspected(tmp_path, monkeypatch):
    transport = AntigravityTransport()
    monkeypatch.setattr(transport, 'native_home', lambda environment: tmp_path)
    names = {'settings.json', 'antigravity-cli/settings.json',
             'antigravity-cli/antigravity-oauth-token', 'config/mcp_config.json'}
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text('UNMISTAKABLE_FIXTURE_PLACEHOLDER')
    (tmp_path / 'unrelated.json').symlink_to('/EXAMPLE_NONEXISTENT_SECRET')
    (tmp_path / 'config/unrelated.json').symlink_to('/EXAMPLE_NONEXISTENT_SECRET')
    assert {str(p.relative_to(tmp_path)) for p in transport.input_files({'environment': {}})} == names
    selected = tmp_path / 'settings.json'
    selected.unlink()
    selected.symlink_to('/EXAMPLE_NONEXISTENT_SECRET')
    with pytest.raises(PolicyViolation):
        transport.input_files({'environment': {}})


def projection(candidate, role):
    service, ref, project = candidate
    source = Path(ref.source)
    scratch = source.parent / 'probe-scratch'
    scratch.mkdir()
    runtime = Path(sys.prefix).resolve()
    libraries = Path('/usr/lib/x86_64-linux-gnu')
    assert libraries.is_dir(), 'This real fixture requires the selected x86-64 Linux runtime'
    rows = [ProviderMount(source=str(source), target=str(source),
                         permission='write' if role == 'author' else 'read', purpose='source'),
            ProviderMount(source=str(source.parent / 'public-git'), target=str(source / '.git'),
                         permission='read', purpose='public_git'),
            ProviderMount(source=str(scratch), target=str(scratch), permission='write', purpose='scratch'),
            ProviderMount(source=str(runtime), target=str(runtime), permission='read', purpose='runtime'),
            ProviderMount(source=str(libraries), target=str(libraries), permission='read', purpose='system')]
    cli, _ = invocation_environment({}, path=[runtime / 'bin'], home=scratch, temporary=scratch)
    p = policy(role=role, mounts=rows, runtime_links={'/lib': '/usr/lib/x86_64-linux-gnu',
        '/lib64': '/usr/lib/x86_64-linux-gnu'}, cli_environment_hash=digest(cli))
    return SandboxRunner(service.store.root), source, scratch, p, cli, project


@pytest.mark.parametrize('role', ['author', 'read_only'])
def test_real_provider_projection_same_source_and_readonly_children(candidate, role):
    runner, source, scratch, p, env, project = projection(candidate, role)
    sentinel = project / 'EXAMPLE_HOST_SENTINEL'
    sentinel.write_text('UNMISTAKABLE_FIXTURE_PLACEHOLDER')
    before = source.stat().st_ino
    script = '''
import pathlib, os, subprocess, sys
source, scratch, blocked, role = sys.argv[1:]
root = pathlib.Path(source)
assert not pathlib.Path(blocked).exists()
assert not pathlib.Path('/mnt/c').exists() and not pathlib.Path('/run').exists()
assert not pathlib.Path('/home/fuli/.codex').exists()
for target in [root/'.git/HEAD', pathlib.Path('/EXAMPLE_ROOT_WRITE')]:
    try: target.write_text('forbidden')
    except OSError: pass
    else: raise AssertionError('protected target writable')
if role == 'author':
    (root/'app.py').write_text('value = 42\\n')
else:
    try: (root/'app.py').write_text('forbidden')
    except OSError: pass
    else: raise AssertionError('read-only source writable')
pathlib.Path(scratch, 'local-output').write_text('untrusted development output')
subprocess.run([sys.executable, '-c', 'import pathlib,sys; assert not pathlib.Path(sys.argv[1]).exists()', blocked], check=True)
'''
    argv = [str(Path(sys.executable).resolve()), '-c', script, str(source), str(scratch), str(sentinel), role]
    command = runner.provider_command(argv, source, p, forbidden=[project / '.git', sentinel])
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert source.stat().st_ino == before
    assert (source / 'app.py').read_text() == ('value = 42\n' if role == 'author' else 'value = 1\n')
    assert sentinel.read_text() == 'UNMISTAKABLE_FIXTURE_PLACEHOLDER'
    assert (scratch / 'local-output').exists()
    assert not (project / 'local-output').exists()


@pytest.mark.parametrize('damage', ['duplicate', 'parent', 'child-write', 'host', 'alias', 'protected', 'broad-host'])
def test_projection_refuses_mount_reopening_and_aliases(candidate, damage):
    _, source, scratch, p, _, project = projection(candidate, 'author')
    rows = list(p.mounts)
    forbidden = []
    if damage == 'duplicate':
        rows.append(rows[0])
    elif damage == 'parent':
        rows.append(ProviderMount(source=str(source.parent), target=str(source.parent), permission='read', purpose='material'))
    elif damage == 'child-write':
        rows.append(ProviderMount(source=str(scratch), target=str(source / 'other'), permission='write', purpose='scratch'))
    elif damage == 'host':
        rows.append(ProviderMount(source='/usr', target='/mnt/c', permission='read', purpose='runtime'))
    elif damage == 'alias':
        link = project / 'alias'
        link.symlink_to(scratch)
        rows.append(ProviderMount(source=str(link), target=str(source / 'other'), permission='read', purpose='material'))
    elif damage == 'broad-host':
        rows.append(ProviderMount(source='/home', target='/home', permission='read', purpose='runtime'))
    else:
        forbidden = [source.parent]
    with pytest.raises(PolicyViolation):
        validate_mounts(rows, role='author', source=source, forbidden=forbidden)


async def test_projection_cannot_launch_native_without_observed_capability(candidate, monkeypatch):
    runner, source, _, p, env, _ = projection(candidate, 'author')
    receipt = CapabilityReceipt(policy_hash=digest(p.model_dump()), roles=['author'], cleanup='cleaned',
        observations={}, evidence={})
    def forbidden(*args, **kwargs):
        pytest.fail('Missing capability must fail before process launch')
    monkeypatch.setattr('auto_agents_2.managed_process.spawn_managed', forbidden)
    with pytest.raises(PolicyViolation):
        await runner.spawn_provider([sys.executable], source, env, p, receipt)


@pytest.mark.parametrize('damage', ['execution-binding', 'external-write', 'project-runtime', 'runtime-link'])
def test_projection_rejects_inherited_or_unowned_capabilities(candidate, monkeypatch, damage):
    runner, source, scratch, p, _, project = projection(candidate, 'author')
    if damage == 'execution-binding':
        monkeypatch.setattr('auto_agents_2.candidate_workspace.current_execution', lambda: object())
    elif damage == 'external-write':
        p.mounts.append(ProviderMount(source=str(project), target=str(project), permission='write', purpose='scratch'))
    elif damage == 'project-runtime':
        p.mounts.append(ProviderMount(source=str(project), target=str(project), permission='read', purpose='runtime'))
    else:
        p.runtime_links['/lib64'] = str(scratch)
    with pytest.raises(PolicyViolation):
        runner.provider_command([str(Path(sys.executable).resolve())], source, p)


def test_codex_private_layer_disables_external_tools_without_changing_global_settings(candidate):
    import copy
    _, _, scratch, p, _, _ = projection(candidate, 'author')
    native = {'sandbox_mode': 'workspace-write', 'approval_policy': 'on-request',
        'features': {'plugins': False},  # Explicit synthetic already-disabled input, not native qualification.
        'mcp_servers': {'weixin-articles': {'enabled': True, 'command': 'EXAMPLE_UNUSED_TOOL'}},
        'model': 'gpt-6-astra', 'model_reasoning_effort': 'high'}
    original = copy.deepcopy(native)
    tool = {'HOME': str(scratch), 'PATH': str(Path(sys.executable).parent)}
    p.constraints_hash, p.tool_environment_hash = digest(native), digest(tool)
    p.native_identity['cli_version'] = '0.167.0'
    result = CodexTransport().policy_layer(native, p, tool)
    assert native == original
    assert result['mcp_servers']['weixin-articles']['enabled'] is False
    assert result['mcp_servers']['weixin-articles']['command'] == 'EXAMPLE_UNUSED_TOOL'
    assert result['model'] == native['model'] and result['model_reasoning_effort'] == 'high'
    assert result['default_permissions'] == 'aa2-invocation' and 'sandbox_mode' not in result
    assert result['permissions']['aa2-invocation']['network']['enabled'] is False
    assert result['permissions']['aa2-invocation']['extends'] == ':read-only'
    assert result['shell_environment_policy']['inherit'] == 'none'
    assert result['features']['hooks'] is result['features']['multi_agent'] is False
    assert all(result['features'][name] is False for name in ('image_generation', 'skill_search', 'tool_suggest'))
    root = next(row.target for row in p.mounts if row.purpose == 'source')
    filesystem = result['permissions']['aa2-invocation']['filesystem']
    assert filesystem[root + '/.codex'] == filesystem[root + '/.agents'] == 'write'
    assert result['projects'] == {root: {'trust_level': 'untrusted'}}
    assert not any(key in result['permissions']['aa2-invocation']['filesystem'] for key in (':root', '/'))


@pytest.mark.parametrize('effective_features', [None, {}, {'plugins': True}, {'plugins': True, 'remote_plugin': True}])
def test_codex_plugin_enabled_or_unknown_is_not_forced_off(effective_features):
    import copy
    native = {'sandbox_mode': 'workspace-write', 'approval_policy': 'on-request'}
    if effective_features is not None:
        native['features'] = effective_features
    original = copy.deepcopy(native)
    p = policy(constraints_hash=digest(native), native_identity={'cli_version': '0.167.0'},
               mounts=[ProviderMount(source='/EXAMPLE_CANDIDATE', target='/EXAMPLE_CANDIDATE', permission='write', purpose='source')])
    with pytest.raises(PolicyViolation, match='existing plugins and skills must not be disabled'):
        CodexTransport().policy_layer(native, p, {})
    assert native == original


@pytest.mark.parametrize('constraint', [{'sandbox_mode': 'read-only'}, {'approval_policy': 'untrusted'},
    {'permissions': {'original': {'filesystem': {'EXAMPLE_DENIED_PATH': 'deny'}}}},
    {'hooks': {'PreToolUse': ['EXAMPLE_REQUIRED_CHECK']}}, {'executors': {'remote': 'EXAMPLE_EXECUTOR'}},
    {'features': {'EXAMPLE_UNKNOWN_CAPABILITY': True}}, {'model_instructions_file': '/EXAMPLE_PRIVATE_INPUT'}])
def test_codex_unsupported_inherited_constraints_are_not_overridden(constraint):
    native = {'sandbox_mode': 'workspace-write', **constraint}
    p = policy(constraints_hash=digest(native), native_identity={'cli_version': '0.167.0'})
    with pytest.raises(PolicyViolation):
        CodexTransport().policy_layer(native, p, {})


@pytest.mark.parametrize('billing', [None, False, True])
def test_agy_single_settings_layer_retains_denials_and_billing(candidate, billing):
    import copy
    import json
    _, _, _, p, _, _ = projection(candidate, 'author')
    native = {'permissions': {'deny': ['command(EXAMPLE_DENIED)'], 'ask': ['command(EXAMPLE_REVIEW)'],
                              'allow': ['command(*)', 'read_file(*)']}}
    original = copy.deepcopy(native)
    p.kind, p.provider = 'antigravity', 'antigravity'
    p.model, p.effort = 'gemini-3.8-flash-high', 'high'
    p.native_identity, p.constraints_hash = {'cli_version': '1.5.4'}, digest(native)
    extra = ['--settings', json.dumps({'useG1Credits': billing})] if billing is not None else []
    argv = AntigravityTransport().policy_arguments({'args': extra}, native, p)
    assert argv.count('--settings') == 1 and '--sandbox' in argv
    assert not {'--dangerously-skip-permissions', '--mode'} & set(argv)
    settings = json.loads(argv[-1])
    assert settings['toolPermission'] == 'proceed-in-sandbox' and settings['agentMode'] == ''
    assert settings['permissions']['ask'] == native['permissions']['ask']
    assert set(native['permissions']['deny']) <= set(settings['permissions']['deny'])
    assert not any(row.startswith(('command(', 'unsandboxed(')) for row in settings['permissions']['allow'])
    assert not {'read_file(*)', 'write_file(*)'} & set(settings['permissions']['allow'])
    assert {'mcp(*)', 'read_url(*)', 'execute_url(*)'} <= set(settings['permissions']['deny'])
    assert 'unsandboxed(*)' not in settings['permissions']['deny']
    assert ('useG1Credits' in settings) == (billing is not None)
    if billing is not None:
        assert settings['useG1Credits'] is billing
    assert native == original and p.model == 'gemini-3.8-flash-high' and p.effort == 'high'


@pytest.mark.parametrize('args', [['--settings', '{"permissions":{}}'],
    ['--settings', '{"useG1Credits":true,"useG1Credits":false}'],
    ['--settings', '{"useG1Credits":"true"}'],
    ['--settings', '{"useG1Credits":true}', '--settings', '{"useG1Credits":false}']])
def test_agy_internal_policy_does_not_open_public_settings_injection(args):
    from auto_agents_2.errors import ConfigurationError
    with pytest.raises(ConfigurationError):
        AntigravityTransport().policy_arguments({'args': args}, {}, policy(kind='antigravity'))


@pytest.mark.parametrize('native', [{'toolPermission': 'strict'}, {'agentMode': 'auto'},
    {'EXAMPLE_UNKNOWN_CAPABILITY': True}, {'permissions': {'ask': 'command(*)'}}])
def test_agy_unknown_or_stricter_native_constraints_block_policy_compilation(native):
    p = policy(kind='antigravity', constraints_hash=digest(native), native_identity={'cli_version': '1.5.4'})
    with pytest.raises(PolicyViolation):
        AntigravityTransport().policy_settings(native, p)
