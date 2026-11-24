"""No client, actual account state, or network is used by these compiler tests."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_ordinary_business_mounts import business, projection

from auto_agents_2 import ordinary_native_runtime as native
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.provider_permissions import ProviderMount
from auto_agents_2.sandbox import SandboxRunner


def _row(path, *, purpose="runtime", permission="read", target=None):
    return ProviderMount(source=str(path), target=str(target or path), purpose=purpose, permission=permission)


def _fixture(projection, tmp_path, monkeypatch, *, kind="codex", role="author",
             custom=False, installed_in_app=False):
    home = tmp_path / "normal-linux-home"
    home.mkdir()
    monkeypatch.setattr(native, "_linux_login", lambda: (os.getuid(), home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    app = home / (".gemini" if kind == "antigravity" else ".codex-ordinary" if custom else ".codex")
    app.mkdir(mode=0o700)
    (home / "ordinary-home-marker").write_text("Synthetic unmounted home sibling")
    (app / "ordinary-app-marker").write_text("Synthetic opaque app state")
    if custom:
        monkeypatch.setenv("CODEX_HOME", "~/.codex-ordinary")
    release = app / "packages/standalone/releases/fixture" if installed_in_app else tmp_path / "fixture-runtime"
    release.mkdir(parents=True)
    binary = release / "fixture-program"
    binary.write_text("Synthetic CLI bytes, never executed")
    binary.chmod(0o700)
    observation = ExecutableObservation.read(binary)
    base = business(projection, role=role, kind=kind)
    policy = base.model_copy(update={
        "mounts": [*base.mounts, _row(release)],
        "native_identity": {"executable": observation.path, "executable_sha256": observation.sha256},
    })
    runner = SandboxRunner(projection.state, binary=str(binary))
    env = {"HOME": str(home), "TMPDIR": str(projection.attempt / "tmp"), "PATH": str(release)}
    if custom:
        env.update(CODEX_HOME=str(app))
    argv = [str(binary), "--fixture-never-executed"]
    return SimpleNamespace(**locals())


def _compile(f, *, policy=None, forbidden=()):
    return f.runner.prepare_normal_native_projection(f.argv, f.projection.source, f.env,
                                                      policy or f.policy, forbidden=forbidden)


def _mounts(command):
    return [(arg, Path(command[i + 1]), Path(command[i + 2])) for i, arg in enumerate(command)
            if arg in {"--bind", "--ro-bind"}]


@pytest.mark.parametrize("role", ["author", "read_only"])
@pytest.mark.parametrize("kind", ["codex", "antigravity"])
def test_normal_app_state_is_the_only_external_write(projection, tmp_path, monkeypatch, role, kind):
    f = _fixture(projection, tmp_path, monkeypatch, role=role, kind=kind)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("compiler started a process"))
    mounts = _mounts(command := _compile(f))
    ordinary = f.runner.provider_command(f.argv, f.projection.source, f.policy)
    assert mounts == [("--bind", f.app, f.app), *_mounts(ordinary)]
    assert {target for flag, _, target in mounts if flag == "--bind"} == (
        {f.app, f.projection.attempt / "tmp", f.projection.attempt / "out"}
        | ({f.projection.source} if role == "author" else set())
    )
    assert ("--ro-bind", f.projection.source.parent / "public-git", f.projection.source / ".git") in mounts
    assert f.home not in {path for _, src, target in mounts for path in (src, target)}
    assert "--unshare-net" not in command
    assert "--unshare-ipc" in command
    assert command[-7:] == ["--remount-ro", "/", "--chdir", str(f.projection.source), "--", *f.argv]
    assert (f.app / "ordinary-app-marker").read_text() == "Synthetic opaque app state"


def test_custom_codex_home_and_selected_release_immutable_layer(projection, tmp_path, monkeypatch):
    f = _fixture(projection, tmp_path, monkeypatch, custom=True, installed_in_app=True)
    mounts = _mounts(_compile(f))
    assert mounts.index(("--bind", f.app, f.app)) < mounts.index(("--ro-bind", f.release, f.release))
    bad = f.policy.model_copy(update={"mounts": [*f.policy.mounts[:-1], _row(f.binary)]})
    with pytest.raises(PolicyViolation, match="overlaps another projection"):
        _compile(f, policy=bad)


@pytest.mark.parametrize("problem", [
    "untrusted-home", "untrusted-codex-home", "app-home-alias", "app-symlink",
    "app-group-write", "app-forbidden", "other-app", "whole-home",
    "extra-external-write", "runtime-alias", "socket-env", "wrong-scratch", "executable-drift",
    "unrelated-home-runtime", "unrelated-output",
])
def test_rejects_scope_widening_or_drift(projection, tmp_path, monkeypatch, problem):
    f = _fixture(projection, tmp_path, monkeypatch)
    mounts, forbidden = list(f.policy.mounts), ()
    if problem == "untrusted-home":
        f.env["HOME"] = str(tmp_path)
    elif problem == "untrusted-codex-home":
        f.env["CODEX_HOME"] = str(tmp_path / "controller-did-not-select-this")
    elif problem == "app-home-alias":
        monkeypatch.setenv("CODEX_HOME", str(f.home))
        f.env["CODEX_HOME"] = str(f.home)
    elif problem == "app-symlink":
        f.app.rename(f.home / "app-real")
        f.app.symlink_to(f.home / "app-real", target_is_directory=True)
    elif problem == "app-group-write":
        f.app.chmod(0o770)
    elif problem == "app-forbidden":
        forbidden = (f.app,)
    elif problem in {"other-app", "whole-home"}:
        path = f.home if problem == "whole-home" else f.home / ".gemini"
        path.mkdir(exist_ok=True)
        mounts.append(_row(path))
    elif problem == "extra-external-write":
        extra = tmp_path / "caller-picked-writable"
        extra.mkdir()
        mounts.append(_row(extra, purpose="output", permission="write"))
    elif problem == "runtime-alias":
        mounts[-1] = _row(f.release, target=tmp_path / "runtime-alias")
    elif problem == "unrelated-home-runtime":
        unrelated = f.home / "unrelated-app-inputs"
        unrelated.mkdir()
        mounts.append(_row(unrelated))
    elif problem == "unrelated-output":
        unrelated = f.projection.state / "unrelated-output"
        unrelated.mkdir()
        mounts = [row if row.purpose != "output" else _row(unrelated, purpose="output", permission="write")
                  for row in mounts]
    elif problem == "socket-env":
        f.env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/999/fixture"
    elif problem == "wrong-scratch":
        f.env["TMPDIR"] = str(f.projection.attempt / "out")
    elif problem == "executable-drift":
        f.binary.write_text("Synthetic replacement bytes")
    with pytest.raises(PolicyViolation):
        _compile(f, policy=f.policy.model_copy(update={"mounts": mounts}), forbidden=forbidden)


def test_app_state_is_not_a_generic_external_provider_mount(projection, tmp_path, monkeypatch):
    f = _fixture(projection, tmp_path, monkeypatch)
    policy = f.policy.model_copy(update={
        "mounts": [*f.policy.mounts, _row(f.app, purpose="native_private", permission="write")],
    })
    with pytest.raises(PolicyViolation, match="invocation-owned"):
        f.runner.provider_command(f.argv, projection.source, policy)
    with pytest.raises(PolicyViolation, match="another app state"):
        _compile(f, policy=policy)
