"""Real managed launch: pinned harmless ELF and synthetic leaf, no Codex/network."""
import asyncio
from pathlib import Path
import shutil

import pytest

from auto_agents_2.codex_local_status import _leaf_stamp
from auto_agents_2.codex_pinned_inputs import pin_codex_inputs
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.managed_process import spawn_managed
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.sandbox import SandboxRunner


@pytest.mark.skipif(not Path('/usr/bin/bwrap').is_file(), reason='requires real local bubblewrap')
async def test_pinned_image_and_exact_leaf_survive_path_replacement(tmp_path):
    exe = tmp_path / 'image'
    shutil.copyfile('/usr/bin/bash', exe)
    exe.chmod(0o500)
    private = tmp_path / 'private'
    private.mkdir(mode=0o700)
    leaf = private / 'dummy'
    leaf.write_bytes(b'original dummy leaf only\n')
    leaf.chmod(0o600)
    state = tmp_path / 'state'
    state.mkdir()
    runner = SandboxRunner(state)
    image = ExecutableObservation.read(exe)
    stamp = _leaf_stamp(leaf)
    target = Path('/dummy')
    cmd = ['/usr/bin/bwrap','--die-with-parent','--unshare-net','--unshare-pid','--tmpfs','/',
           '--ro-bind','/usr','/usr','--symlink','/usr/lib','/lib','--symlink','/usr/lib64','/lib64',
           '--proc','/proc','--dev','/dev','--ro-bind','/usr/bin/bash','/usr/bin/bash',
           '--ro-bind',str(exe),str(exe),
           '--ro-bind',str(leaf),str(target),'--remount-ro','/','--',str(exe),'-c',
           'for fd in "$@"; do [ ! -e "/proc/self/fd/$fd" ] || exit 31; done; '
           'IFS= read -r row < /dummy && printf "%s\\n" "$row"','fixture-bootstrap']
    child = None
    try:
        with pin_codex_inputs(cmd,(image,),leaf=leaf,leaf_target=target,stamp=stamp) as (pinned, fds):
            exe.rename(exe.with_suffix('.retired'))
            exe.write_bytes(b'not an executable')
            leaf.rename(leaf.with_suffix('.retired'))
            leaf.write_bytes(b'not selected\n')
            child = await spawn_managed([*pinned,*map(str,fds)],tmp_path,{},state,[exe,leaf],pinned_fds=fds)
        child.stdin.close()
        out, err, status = await asyncio.gather(child.stdout.read(),child.stderr.read(),child.wait())
        assert status == 0 and out == b'original dummy leaf only\n' and not err
    finally:
        if child is not None:
            await runner.stop(child)
    assert child.cleanup_confirmed and not child.record.exists()
    with pytest.raises(PolicyViolation, match='changed before'):
        with pin_codex_inputs(cmd,(image,),leaf=leaf,leaf_target=target,stamp=stamp):
            pytest.fail('observed image drift was not rejected')
