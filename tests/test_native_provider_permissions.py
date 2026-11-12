"""Opt-in installed-native command proofs, without models or real credentials.

These do not qualify exec's direct file tools or a selected account/profile.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_provider_permissions import projection

from auto_agents_2.provider_permissions import ProviderMount, invocation_environment
from auto_agents_2.transports import CodexTransport
from auto_agents_2.util import digest

candidate = candidate_fixture


def toml_value(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, dict):
        return '{' + ', '.join(json.dumps(k) + ' = ' + toml_value(v) for k, v in value.items()) + '}'
    raise TypeError('Synthetic policy fixture contains an unsupported TOML value')


@pytest.mark.parametrize('role', ['author', 'read_only'])
def test_installed_codex_command_boundary_in_exact_outer_projection(candidate, role):
    selected = os.environ.get('AA2_NATIVE_CODEX')
    if not selected:
        pytest.skip('AA2_NATIVE_CODEX not selected; no installed-native evidence')
    wrapper = Path(selected).resolve()
    runtime = next((p for p in wrapper.parents if (p / 'bin/node').is_file()), None)
    assert runtime is not None, 'This fixture requires the selected installed Node CLI wrapper'
    runner, source, scratch, p, _, project = projection(candidate, role)
    private = source.parent / 'native-private'
    private.mkdir(mode=0o700)
    (private / 'auth.json').write_text('UNMISTAKABLE_PRIVATE_FIXTURE')
    sockets = source.parent / 'native-sockets'
    sockets.mkdir(mode=0o700)
    p.mounts += [ProviderMount(source=str(runtime), target=str(runtime), permission='read', purpose='runtime'),
        ProviderMount(source=str(private), target=str(private), permission='write', purpose='native_private'),
        ProviderMount(source=str(sockets), target='/tmp/codex-daemon-' + str(os.getuid()),
                      permission='write', purpose='native_private')]
    cli, tool = invocation_environment({}, path=[runtime / 'bin', Path(sys.prefix) / 'bin'],
        home=scratch, temporary=scratch, native={'CODEX_HOME': str(private)})
    cli['EXAMPLE_CLI_PRIVATE'] = 'UNMISTAKABLE_ENV_FIXTURE'
    native = {'sandbox_mode': 'workspace-write', 'approval_policy': 'on-request'}
    p.native_identity['cli_version'] = '0.167.0'
    p.constraints_hash, p.cli_environment_hash, p.tool_environment_hash = digest(native), digest(cli), digest(tool)
    layer = CodexTransport().policy_layer(native, p, tool)
    config = private / 'config.toml'
    config.write_text('\n'.join(json.dumps(k) + ' = ' + toml_value(v) for k, v in layer.items()) + '\n')
    original_config = config.read_bytes()
    # Version parsing is evidence about the installed binary, not its sandbox.
    version = subprocess.run([str(runtime / 'bin/node'), str(wrapper), '--no-daemon', '--version'],
        cwd=scratch, env=cli, capture_output=True, text=True, timeout=10)
    assert version.returncode == 0 and version.stdout.strip() == 'codex-cli 0.167.0', version.stderr
    script = '''
import json, os, pathlib, socket, subprocess, sys
source, private, parent, role = sys.argv[1:]
def blocked(path, write=False):
    try:
        if write: pathlib.Path(path).write_text('forbidden')
        else: pathlib.Path(path).read_bytes()
    except OSError: return True
    return False
result = {}
if role == 'author':
    pathlib.Path(source,'app.py').write_text('value = 42\\n')
    result['source_write'] = True
else:
    result['source_readonly'] = blocked(pathlib.Path(source,'app.py'), True)
result['git_readonly'] = blocked(pathlib.Path(source,'.git/HEAD'), True)
result['private_denied'] = blocked(pathlib.Path(private,'auth.json'))
result['outside_write_denied'] = blocked(pathlib.Path(parent,'outside-write'), True)
result['root_write_denied'] = blocked('/EXAMPLE_ROOT_WRITE', True)
child = subprocess.run([sys.executable,'-c','import pathlib,sys; pathlib.Path(sys.argv[1]).read_bytes()',
                       str(pathlib.Path(private,'auth.json'))],capture_output=True)
result['descendant_private_denied'] = child.returncode != 0
result['environment_filtered'] = 'EXAMPLE_CLI_PRIVATE' not in os.environ
try:
    s = socket.socket(); s.close(); result['network_socket_denied'] = False
except OSError: result['network_socket_denied'] = True
print(json.dumps(result))
'''
    argv = [str(runtime / 'bin/node'), str(wrapper), '--no-daemon', 'sandbox', '--include-managed-config',
        '--permission-profile', 'aa2-invocation', '-C', str(source), '--', sys.executable, '-c', script,
        str(source), str(private), str(source.parent), role]
    result = subprocess.run(runner.provider_command(argv, source, p, forbidden=[project / '.git']),
                            cwd=scratch, env=cli, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    observations = json.loads(result.stdout)
    assert len(observations) == 8 and all(observations.values()), observations
    assert config.read_bytes() == original_config
    assert (private / 'auth.json').read_text() == 'UNMISTAKABLE_PRIVATE_FIXTURE'
    assert not (source.parent / 'outside-write').exists()
    assert (source / 'app.py').read_text() == ('value = 42\n' if role == 'author' else 'value = 1\n')
