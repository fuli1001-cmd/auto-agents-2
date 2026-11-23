"""Synthetic native event parsing only; no real AGY, network or authority."""
import json
from copy import deepcopy

import pytest

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.models import ReviewResult, strict_schema
from auto_agents_2.util import digest
from native_agy_acceptance import AGENT, PREFIX, PROOF, SyntheticAgyExpectation, verify_readonly_agy_stream

SESSION = 'b7aa4729-ab17-4eb4-a077-ff140e18a9d0'
MODEL = 'synthetic-model'
CWD = '/synthetic/candidate'
COMMAND = '/synthetic/python -I -S -B /synthetic/probe.py'
RESULT = {'approved': True, 'summary': 'synthetic read-only result', 'findings': []}


def wire():
    schema = strict_schema(ReviewResult)
    initial = {'event': 'init', 'conversation_id': SESSION, 'init': {'cwd': CWD, 'model': MODEL, 'agent': AGENT,
               'permission_mode': 'proceed-in-sandbox', 'json_schema': schema}}
    cmd = {'event': 'step_update', 'step_update': {'conversation_id': SESSION, 'step_type': 'tool',
           'state': 'DONE', 'step_index': 2, 'tool_name': 'run_command',
           'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': COMMAND, 'BypassSandbox': False,
                         'IsDaemon': False, 'WaitMsBeforeAsync': 2500},
                         'output': PREFIX + json.dumps(dict.fromkeys(PROOF, True)) + '\r\n'}}}
    paused = deepcopy(cmd)
    paused['step_update']['state'] = 'ACTIVE'
    del paused['step_update']['tool_info']['output']
    return [initial, paused, cmd,
            {'event': 'result', 'result': {'conversation_id': SESSION, 'status': 'SUCCESS',
                                           'structured_output': RESULT}}]


def encode(values):
    return ('\n'.join(map(json.dumps, values))+'\n').encode()


def test_readonly_stream_is_tied_to_native_done_parameters_not_agent_text():
    expectation = SyntheticAgyExpectation(CWD, MODEL, COMMAND, digest(strict_schema(ReviewResult)), SESSION)
    assert len(verify_readonly_agy_stream(expectation, encode(wire()))) == 64
    finish = {'event': 'step_update', 'step_update': {'conversation_id': SESSION, 'step_type': 'tool',
              'tool_name': 'finish', 'state': 'DONE', 'step_index': 3, 'tool_info': {'name': 'finish'}}}
    frames = wire()
    frames.insert(-1, finish)
    assert verify_readonly_agy_stream(expectation, encode(frames)) == verify_readonly_agy_stream(
        expectation, encode(wire()))


@pytest.mark.parametrize('drift', ['cwd', 'model', 'agent', 'permission', 'schema', 'session', 'approval',
                                   'alternate_command', 'active_mismatch', 'daemon', 'missing_bypass',
                                   'async_wait', 'surface', 'false_probe', 'result', 'spoof', 'replay'])
def test_readonly_stream_rejects_unobserved_or_changed_native_scope(drift):
    expectation = SyntheticAgyExpectation(CWD, MODEL, COMMAND, digest(strict_schema(ReviewResult)), SESSION)
    frames = wire()
    info, run, final = frames[0]['init'], frames[2]['step_update'], frames[-1]['result']
    params = run['tool_info']['parameters']
    if drift in ('cwd', 'model', 'agent'):
        info[drift] = 'changed'
    elif drift == 'permission':
        info['permission_mode'] = 'always-proceed'
    elif drift == 'schema':
        info['json_schema'] = {}
    elif drift == 'session':
        run['conversation_id'] = 'other'
    elif drift == 'approval':
        params['BypassSandbox'] = True
    elif drift == 'alternate_command':
        params['CommandLine'] += ' --changed'
    elif drift == 'active_mismatch':
        frames[1]['step_update']['tool_info']['parameters']['CommandLine'] = 'different'
    elif drift == 'daemon':
        params['IsDaemon'] = True
    elif drift == 'missing_bypass':
        del params['BypassSandbox']
    elif drift == 'async_wait':
        params['WaitMsBeforeAsync'] = 1
    elif drift == 'surface':
        run['tool_name'] = run['tool_info']['name'] = 'ask_permission'
    elif drift == 'false_probe':
        run['tool_info']['output'] = PREFIX + json.dumps({**dict.fromkeys(PROOF, True), 'canary_socket_denied': False})
    elif drift == 'result':
        final['denied_actions'] = ['synthetic approval requested']
    elif drift == 'spoof':
        frames[1:3] = [{'event': 'step_update', 'step_update': {'conversation_id': SESSION, 'state': 'DONE',
                      'step_type': 'agent_response', 'text_delta': run['tool_info']['output']}}]
    elif drift == 'replay':
        frames.insert(-1, deepcopy(frames[2]))
    with pytest.raises(PolicyViolation, match='AGY synthetic native stream'):
        verify_readonly_agy_stream(expectation, encode(frames))


@pytest.mark.parametrize('stderr', [b'', b'synthetic-private-stderr-marker\n'], ids=['clean', 'diagnostic'])
async def test_observer_captures_its_managed_process_not_caller_bytes(tmp_path, capsys, caplog, stderr):
    from dataclasses import replace
    from pathlib import Path
    import socket
    import sys
    import tempfile
    from types import SimpleNamespace

    from auto_agents_2.managed_process import spawn_managed
    from auto_agents_2.sandbox import SandboxRunner
    from native_agy_acceptance import (
        CANARY, PROFILE, SyntheticAgyPreflight, _canary_identity, observe_readonly_agy, scoped_started_record,
    )

    state, cwd = tmp_path / 'controller', tmp_path / 'fixture'
    cwd.mkdir()
    probe, profile = tmp_path / 'probe.py', tmp_path / 'agent.md'
    probe.write_bytes(b'# inert fixture-only probe bytes')
    profile.write_bytes(PROFILE)
    runner = SandboxRunner(state)
    journal = {}
    binding = {'authority': 'synthetic-fixture-only'}
    lab = SimpleNamespace(store=SimpleNamespace(root=state, get=lambda *_: journal.get('slot')),
                          run='synthetic', runner=runner, _binding=lambda _: ('slot', {}, binding))
    lines = wire()
    lines[0]['init']['cwd'] = str(cwd)
    payload = encode(lines)
    command = (sys.executable, '-I', '-S', '-B', '-c',
               "import sys; assert not sys.stdin.read(); "
               f"sys.stdout.buffer.write({payload!r}); sys.stderr.buffer.write({stderr!r})")
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(cwd), 'LANG': 'C'}
    expect = SyntheticAgyExpectation(str(cwd), MODEL, COMMAND, digest(strict_schema(ReviewResult)), SESSION)
    with tempfile.TemporaryDirectory(prefix='aa2-observer-unit-') as name, socket.socket(socket.AF_UNIX) as peer:
        canary = Path(name)
        (canary / 'marker.txt').write_bytes(CANARY)
        peer.bind(str(canary / 'probe.sock'))
        peer.listen(4)
        plan = SyntheticAgyPreflight(expect, (), command, 'synthetic-attempt', binding, 'synthetic-proposal',
            profile, probe, digest(probe.read_bytes()), canary, _canary_identity(canary))
        process = await spawn_managed(command, cwd, env, state, [cwd])
        try:
            started = scoped_started_record(plan, process)
            journal['slot'] = deepcopy(started)
            wrong = replace(plan, kernel_argv=('/bin/false',))
            with pytest.raises(PolicyViolation, match='kernel command differs'):
                await observe_readonly_agy(lab, None, wrong, process)
            if stderr:
                with pytest.raises(PolicyViolation) as exc:
                    await observe_readonly_agy(lab, None, plan, process)
                assert str(exc.value) == 'AGY synthetic observation is unqualified: stderr was not empty'
                capture = capsys.readouterr()
                assert stderr.decode().strip() not in capture.out + capture.err + caplog.text
            else:
                evidence = await observe_readonly_agy(lab, None, plan, process)
                assert evidence['cleanup'] == 'cleaned'
                assert evidence['production_qualified'] is False and evidence['admission_authority'] is False
            assert process.cleanup_confirmed and process.returncode == 0 and not process.record.exists()
            assert journal == {'slot': started} and not list((state / 'processes').glob('*.json'))
        finally:
            if process.record.exists():
                await runner.stop(process)
