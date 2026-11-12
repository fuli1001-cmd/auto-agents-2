"""Managed launcher descriptor contract with fake inputs; no native auth proof."""
import json
import os
import sys
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_provider_permissions import projection

from auto_agents_2.managed_process import spawn_managed

candidate = candidate_fixture


@pytest.mark.parametrize("role", ["author", "read_only"])
async def test_managed_provider_projection_drops_inheritable_parent_descriptors(candidate, role):
    runner, source, scratch, policy, environment, project = projection(candidate, role)
    sentinel = project / "EXAMPLE_PRIVATE_FD_FIXTURE"
    sentinel.write_text("UNMISTAKABLE_FAKE_AUTH_DESCRIPTOR_FIXTURE\n")
    fd = os.open(sentinel, os.O_RDONLY)
    process = None
    try:
        os.set_inheritable(fd, True)
        identity = os.fstat(fd)
        inspect = '''
import json, os, pathlib, stat, sys
expected = tuple(map(int, sys.argv[1:3]))
sentinel_absent = True
control_absent = True
for item in pathlib.Path('/proc/self/fd').iterdir():
    if int(item.name) < 3:
        continue
    try:
        info = os.fstat(int(item.name))
    except OSError:
        continue
    sentinel_absent &= (info.st_dev, info.st_ino) != expected
    control_absent &= not stat.S_ISSOCK(info.st_mode)
print(json.dumps({'sentinel_absent': sentinel_absent, 'control_socket_absent': control_absent}))
'''
        # The descendant deliberately requests FD inheritance too. Neither the
        # original fake file nor the supervisor's lifecycle socket may reach it.
        script = '''
import json, pathlib, subprocess, sys
script, device, inode, sentinel = sys.argv[1:]
assert not pathlib.Path(sentinel).exists()
sys.argv = [sys.argv[0], device, inode]
exec(compile(script, '<fixture-fd-inspection>', 'exec'), {'__name__': '__main__'})
child = subprocess.run([sys.executable, '-c', script, device, inode], close_fds=False,
                       capture_output=True, text=True, check=True)
print(child.stdout, end='')
'''
        # The current-process inspection receives its numeric identity through
        # argv, without reading any host process or any real credential.
        argv = [str(Path(sys.executable).resolve()), "-c", script, inspect,
                str(identity.st_dev), str(identity.st_ino), str(sentinel)]
        command = runner.provider_command(argv, source, policy, forbidden=[sentinel, project / ".git"])
        process = await spawn_managed(command, source, environment, runner.root, [source, scratch])
        stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        observations = [json.loads(line) for line in stdout.decode().splitlines()]
        assert observations == [{"sentinel_absent": True, "control_socket_absent": True}] * 2
    finally:
        os.close(fd)
        if process is not None:
            await runner.stop(process)
    assert process.cleanup_confirmed and not process.record.exists()
    assert not list((runner.root / "processes").glob("*.json"))
    assert sentinel.read_text() == "UNMISTAKABLE_FAKE_AUTH_DESCRIPTOR_FIXTURE\n"
