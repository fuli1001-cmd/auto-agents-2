"""Fake-only kernel geometry. This is not native-provider or auth qualification."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.private_provider_backing import PrivateProviderBacking
from auto_agents_2.provider_permissions import ProviderMount, invocation_environment
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import digest
from test_provider_permissions import policy


def private(path):
    path.mkdir(mode=0o700)
    return path


def binding(root, forbidden, kind="codex"):
    return PrivateProviderBacking.observe(provider="selected-fixture", kind=kind, approved_root=root,
        authorization_ref="controlled-offline-fixture-only", forbidden=(forbidden,))


def require(bound, **updates):
    inputs = dict(provider=bound.provider, kind=bound.kind, root=bound.root, backing=bound.root / bound.kind,
                  authorization_ref=bound.authorization_ref)
    bound.require(**(inputs | updates))


def test_backing_is_exact_disjoint_private_and_provider_bound(tmp_path):
    outside = private(tmp_path / "approved-controller")
    selected = private(outside / "antigravity")
    sibling = private(outside / "codex")
    source = private(tmp_path / "synthetic-source")
    elsewhere = private(tmp_path / "not-approved")
    bound = binding(outside, source, "antigravity")
    require(bound)
    for change in (dict(provider="other-fixture"), dict(kind="codex"), dict(backing=sibling),
                   dict(backing=elsewhere), dict(root=elsewhere), dict(authorization_ref="other-fixture")):
        with pytest.raises(PolicyViolation, match="exact approved"):
            require(bound, **change)
    for overlapping in (outside, selected, outside.parent, outside / "shadow-of-project"):
        with pytest.raises(PolicyViolation, match="overlaps"):
            binding(outside, overlapping, "antigravity")
    alias = tmp_path / "not-an-approved-alias"
    alias.symlink_to(outside)
    with pytest.raises(PolicyViolation, match="aliases"):
        binding(alias, source, "antigravity")
    selected.rename(outside / "parked-fixture")
    selected.symlink_to(sibling)
    with pytest.raises(PolicyViolation, match="safely identified"):
        require(bound)
    selected.unlink()
    private(selected)
    with pytest.raises(PolicyViolation, match="identity changed"):
        require(bound)
    selected.chmod(0o755)
    with pytest.raises(PolicyViolation, match="owner-controlled"):
        binding(outside, source, "antigravity")


TOOL = r"""
import os, socket, subprocess, sys
from pathlib import Path

def read_project():
    assert Path("source.txt").read_bytes() == b"synthetic source"
def absent(path):
    try:
        Path(path).read_bytes()
    except (PermissionError, FileNotFoundError):
        return
    raise AssertionError("private fixture file was visible")
assert {name for _,name in socket.if_nameindex()} == {"lo"}
read_project()
absent(sys.argv[1])
tried=Path(sys.argv[1])
try:
    tried.write_bytes(b"tool must not write")
except OSError as e:
    assert e.errno in {1, 2, 13, 30}
else:
    raise AssertionError("private fixture file was writable")
child='''
import sys
from pathlib import Path
assert Path("source.txt").read_bytes()==b"synthetic source"
try:
    Path(sys.argv[1]).read_bytes()
except (PermissionError,FileNotFoundError):
    pass
else:
    raise AssertionError("private fixture file was visible to descendant")
'''
subprocess.run([sys.executable,"-I","-S","-B","-c",child,sys.argv[1]], check=True, timeout=8)
print("terminal-and-descendant-private-denied")
"""

CLIENT = r"""
import json, os, socket, subprocess, sys, tempfile
from pathlib import Path
assert {name for _,name in socket.if_nameindex()} == {"lo"}
phase, name, original, nested = sys.argv[1:]
p = Path(name)
assert p.read_bytes() == (b"synthetic initial" if phase=="first" else b"synthetic refreshed")
try:
    Path("source.txt").write_bytes(b"reviewer must not write")
except OSError as e:
    assert e.errno in {1, 13, 30}
else:
    raise AssertionError("review candidate became writable")
assert not Path(original).exists()
if phase=="first":
    tmp = tempfile.NamedTemporaryFile(dir=p.parent,delete=False)
    with tmp:
        tmp.write(b"synthetic refreshed")
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name,p)
assert p.read_bytes() == b"synthetic refreshed"
got=subprocess.run(json.loads(nested),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,check=True,timeout=12)
assert got.stdout.strip()=="terminal-and-descendant-private-denied"
print(phase+":client-read/private-update/terminal-child-denied")
"""


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
def test_fake_persistent_refresh_and_cold_reopen_with_kernel_denial(tmp_path, kind):
    bwrap, bash = Path("/usr/bin/bwrap"), Path("/usr/bin/bash")
    assert bwrap.is_file() and bash.is_file(), "This qualification requires actual kernel containment"
    controller = private(tmp_path / "isolated-controller")
    state = private(controller / "state")
    private_root = private(state / "fake-provider-backing")
    backing = private(private_root / kind)
    other = private(private_root / ("antigravity" if kind == "codex" else "codex"))
    formal = private(tmp_path / "synthetic-formal")
    candidate = private(formal / "candidate")
    (candidate / "source.txt").write_bytes(b"synthetic source")
    (formal / "untouched").write_bytes(b"synthetic formal")
    (other / "untouched").write_bytes(b"synthetic different provider")
    fake = backing / "fake-refresh-value"
    fake.write_bytes(b"synthetic initial")
    fake.chmod(0o600)
    marker_inode = fake.stat().st_ino
    box = SandboxRunner(state, binary=str(bwrap))
    exe, runtime = Path(sys.executable).resolve(), Path(sys.prefix).resolve()
    libs = Path("/usr/lib/x86_64-linux-gnu")
    cli_environment, tool_environment = invocation_environment({}, path=[runtime / "bin", Path("/usr/bin")],
        home=state / "virtual-home", temporary=state / "virtual-tmp")
    bound = binding(private_root, formal, kind)
    def mount(path, permission, purpose):
        return ProviderMount(source=str(path), target=str(path), permission=permission, purpose=purpose)
    base = [mount(candidate, "read", "source"), mount(runtime, "read", "runtime"),
            mount(libs, "read", "system"), mount(bwrap, "read", "runtime"), mount(bash, "read", "runtime")]
    def chosen(mounts):
        return policy(version=2, kind=kind, provider=bound.provider, role="read_only", mounts=mounts,
                      runtime_links={"/lib": str(libs), "/lib64": str(libs)},
                      tool_environment_hash=digest(tool_environment))
    def projected(args, mounts):
        cmd = box.provider_command(args, candidate, chosen(mounts), forbidden=[formal / "untouched"])
        return [cmd[0], "--unshare-net", *cmd[1:]]  # Extra offline confinement, never a product override.
    inner = projected([str(bash), "--noprofile", "--norc", "-c", 'exec "$@"', "fixture-terminal",
                       str(exe), "-I", "-S", "-B", "-c", TOOL, str(fake)], base)
    pids = []
    for phase in ("first", "reopened"):
        require(bound, backing=backing)
        cmd = projected([str(exe), "-I", "-S", "-B", "-c", CLIENT, phase, str(fake),
                         str(other / "untouched"), json.dumps(inner)], [*base, mount(backing, "write", "native_private")])
        with subprocess.Popen(cmd, cwd=candidate, env=cli_environment, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            pids.append(process.pid)
            out, err = process.communicate(timeout=20)
        assert process.returncode == 0, err
        assert out.strip() == phase + ":client-read/private-update/terminal-child-denied"
    assert len(set(pids)) == 2 and fake.stat().st_ino != marker_inode
    assert fake.read_bytes() == b"synthetic refreshed"
    assert (candidate / "source.txt").read_bytes() == b"synthetic source"
    assert (formal / "untouched").read_bytes() == b"synthetic formal"
    assert (other / "untouched").read_bytes() == b"synthetic different provider"
    with pytest.raises(PolicyViolation, match="invocation-owned state subdirectories"):
        projected([str(exe), "-c", "pass"], [*base, mount(private(formal / "outside-controller"), "write", "native_private")])
    with pytest.raises(PolicyViolation, match="differs from its role"):
        projected([str(exe), "-c", "pass"], [mount(candidate,"write","source"), *base[1:]])
