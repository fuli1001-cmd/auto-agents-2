"""Real launcher/projection FD contract; no installed CLI or provider qualification."""
import json
import os
import sys
from pathlib import Path

from test_skill_policy import source as source_fixture
from test_skill_projection import projected

from auto_agents_2.managed_process import spawn_managed

source = source_fixture


async def test_parent_inheritable_fake_auth_fd_is_not_handed_to_projected_cli(source):
    _, ref, _, runner, policy, env, _ = projected(source, 'review')
    private = source.project.parent / 'fake-launcher-private'
    private.mkdir(mode=0o700)
    secret = private / 'fake-auth.json'
    secret.write_bytes(b'UNMISTAKABLE_FAKE_PARENT_AUTH\n')
    descriptor = os.open(secret, os.O_RDONLY)
    os.set_inheritable(descriptor, True)
    identity = os.fstat(descriptor)
    descendant = '''
import os, sys
fd, dev, ino = map(int, sys.argv[1:])
try:
    info = os.fstat(fd)
except OSError:
    sys.exit(0)
else:
    sys.exit(int((info.st_dev, info.st_ino) == (dev, ino)))
'''
    script = '''
import json, os, pathlib, subprocess, sys
fd, dev, ino = map(int, sys.argv[1:4])
def absent_original():
    try: info = os.fstat(fd)
    except OSError: return True
    return (info.st_dev, info.st_ino) != (dev, ino)
assert absent_original(), 'Parent-opened fake auth descriptor crossed production launcher'
try: pathlib.Path(sys.argv[4]).read_bytes()
except OSError: path_hidden = True
else: path_hidden = False
assert path_hidden, 'Unprojected fake private path was visible'
child = subprocess.run([sys.executable, '-c', __AA2_DESCENDANT_PROGRAM__,
    str(fd), str(dev), str(ino)], capture_output=True)
assert child.returncode == 0, child.stderr.decode(errors='replace') or 'Descendant original-FD probe failed'
print(json.dumps({'original_fd_absent':True,'unprojected_path_hidden':True,'descendant_fd_absent':True}))
'''
    script = script.replace('__AA2_DESCENDANT_PROGRAM__', repr(descendant))
    compile(descendant, 'descendant_fixture', 'exec')
    compile(script, 'projected_cli_fixture', 'exec')
    process = None
    try:
        assert os.get_inheritable(descriptor)
        argv = [str(Path(sys.executable).resolve()), '-c', script, str(descriptor), str(identity.st_dev),
                str(identity.st_ino), str(secret)]
        command = runner.provider_command(argv, Path(ref.source), policy, forbidden=[source.project / '.git'])
        # The descriptor is opened BEFORE the unmodified production managed
        # supervisor/outer projection. No post-isolation wrapper opens/passes it.
        process = await spawn_managed(command, Path(ref.source), env, runner.root,
                                      [Path(row.source) for row in policy.mounts])
        stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode(errors='replace')
        assert json.loads(stdout) == {'original_fd_absent': True, 'unprojected_path_hidden': True,
                                     'descendant_fd_absent': True}
    finally:
        if process is not None:
            await runner.stop(process)
        os.close(descriptor)
    assert process.cleanup_confirmed and not process.record.exists()
    assert not list((runner.root / 'processes').glob('*.json'))
    assert secret.read_bytes() == b'UNMISTAKABLE_FAKE_PARENT_AUTH\n'
