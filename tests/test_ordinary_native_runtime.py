"""No client, actual account state, or network is used by these compiler tests."""

import os
import shutil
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


def test_built_in_uses_only_selected_node_release_and_public_system_mounts(projection, tmp_path, monkeypatch):
    f = _fixture(projection, tmp_path, monkeypatch)
    root = f.home / ".nvm" / "versions" / "node"
    version = root / "v24-test"
    version.mkdir(parents=True)
    node_dir = version / "bin"
    node_dir.mkdir()
    interpreter = node_dir / "node"
    shutil.copyfile("/usr/bin/true", interpreter)
    interpreter.chmod(0o700)
    script = node_dir / "codex"
    script.write_text("#!/usr/bin/env node\n")
    script.chmod(0o700)
    other_interpreter = root / "v99-not-selected" / "bin" / "node"
    other_interpreter.parent.mkdir(parents=True)
    shutil.copyfile(interpreter, other_interpreter)
    other_interpreter.chmod(0o700)
    conda_bin = tmp_path / "conda-env" / "bin"
    conda_bin.mkdir(parents=True)
    conda_node = conda_bin / "node"
    conda_node.symlink_to(interpreter)
    alias = f.home / "selected-native-command"
    alias.symlink_to(script)
    base = business(projection)
    ticket = SimpleNamespace(kind="codex", role="read_only", workspace=projection.source)
    effective = {"kind": "codex", "binary": str(alias), "command_path": str(conda_bin),
                 "native_profile": "", "args": []}
    selected_argv = (str(alias), "exec")
    argv, env, policy = native.prepare_adapter_inputs(ticket, effective, base, selected_argv)
    assert argv == (str(script), "exec")
    assert [row for row in policy.mounts if row.purpose == "runtime"] == [_row(version)]
    assert env["PATH"].split(os.pathsep) == [str(node_dir), "/usr/bin"]
    command = f.runner.prepare_normal_native_projection(argv, projection.source, env, policy)
    assert ("--ro-bind", version, version) in _mounts(command)
    assert ("--ro-bind", native._resolver(), Path("/etc/resolv.conf")) in _mounts(command)
    assert ("--bind", f.app, f.app) in _mounts(command)
    tmpfs = [command[i + 1] for i, arg in enumerate(command) if arg == "--tmpfs"]
    assert tmpfs == ["/", "/tmp"]
    assert not any(Path(arg).is_relative_to(Path("/mnt/wsl")) and arg != str(native._resolver()) for arg in command)

    conda_node.unlink()
    conda_node.symlink_to(other_interpreter)
    with pytest.raises(PolicyViolation, match="does not use its selected Linux Node version"):
        native.prepare_adapter_inputs(ticket, effective, base, selected_argv)


@pytest.mark.parametrize("change", ["dependency", "alias", "app-directory", "resolver"])
def test_bound_compiler_refuses_launch_drift_without_inspecting_app_contents(projection, tmp_path, monkeypatch, change):
    f = _fixture(projection, tmp_path, monkeypatch)
    dependency = tmp_path / "explicit-runtime-file"
    dependency.write_text("immutable dependency")
    policy = f.policy.model_copy(update={"mounts": [*f.policy.mounts, _row(dependency)]})
    alias = f.release / "provider-alias"
    alias.symlink_to(f.binary)
    quote = native.bind_projection(f.runner, f.argv, projection.source, f.env, policy, selected_binary=str(alias))
    # Native state is opaque and writable; a marker edit inside the same app
    # directory must neither be read nor invalidate the selected mount identity.
    (f.app / "ordinary-app-marker").write_text("synthetic concurrent settings change")
    quote.require(f.runner, quote.command, quote.paths)
    if change == "dependency":
        dependency.write_text("changed explicit projected dependency")
    elif change == "alias":
        replacement = f.release / "replacement"
        replacement.write_text("changed selected executable")
        replacement.chmod(0o700)
        alias.unlink()
        alias.symlink_to(replacement)
    elif change == "app-directory":
        f.app.rename(f.home / "retained-original-app")
        f.app.mkdir(mode=0o700)
    else:
        monkeypatch.setattr(native, "_resolver", lambda: tmp_path / "changed-resolver")
    with pytest.raises(PolicyViolation, match="changed before subprocess"):
        quote.require(f.runner, quote.command, quote.paths)


@pytest.mark.parametrize("role", ["author", "read_only"])
def test_actual_linux_projection_with_only_synthetic_app_state(projection, tmp_path, monkeypatch, role):
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        pytest.skip("bubblewrap is unavailable")
    f = _fixture(projection, tmp_path, monkeypatch, role=role)
    # Real CandidateWorkspace installs the mountpoint before sealing an input.
    (projection.source / ".agents/skills").mkdir(parents=True)
    shell = f.release / "synthetic-shell"
    shutil.copyfile("/usr/bin/bash", shell)
    shell.chmod(0o700)
    base = business(projection, role=role)
    runner = SandboxRunner(projection.state, binary=bwrap)
    code = r"""
        set -eu
        printf app-ok > "$HOME/.codex/ordinary-app-marker"
        printf scratch-ok > "$TMPDIR/ordinary-attempt-marker"
        printf native-tmp-ok > "/tmp/aa2-native-private-fixture"
        test ! -e "$HOME/ordinary-home-marker"
        if (printf forbidden > .git/HEAD) 2>/dev/null; then exit 40; fi
        if (printf forbidden > .agents/skills/SKILL.md) 2>/dev/null; then exit 41; fi
        if (printf candidate-ok > scoped-fixture) 2>/dev/null; then
            test "$1" = author
        else
            test "$1" = read_only
        fi
    """
    eff = {"kind": "codex", "binary": str(shell), "command_path": str(f.release)}
    argv = (str(shell), "-c", code, "fixture", role)
    argv, env, policy = native.prepare_adapter_inputs(SimpleNamespace(kind="codex", role=role, workspace=projection.source),
                                                     {**eff, "native_profile": "", "args": []}, base, argv)
    command = runner.prepare_normal_native_projection(argv, projection.source, env, policy)
    result = subprocess.run(command, cwd=projection.source, env=env, capture_output=True, timeout=15)
    if result.returncode and b"Creating new namespace failed: Operation not permitted" in result.stderr:
        pytest.skip("host cannot create bubblewrap namespaces")
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert (f.app / "ordinary-app-marker").read_text() == "app-ok"
    assert (projection.attempt / "tmp/ordinary-attempt-marker").read_text() == "scratch-ok"
    assert (projection.git / "HEAD").read_text() == "synthetic public Git data"
    assert (projection.frozen / "SKILL.md").read_text() == "synthetic frozen skill"
    assert (projection.source / "scoped-fixture").is_file() is (role == "author")


def test_bound_codex_reader_refuses_new_custom_profile_before_spawn(projection, tmp_path, monkeypatch):
    fixture = _fixture(projection, tmp_path, monkeypatch, role="read_only")
    (fixture.app / "config.toml").write_text('sandbox_mode = "workspace-write"')
    profile = fixture.app / "review.config.toml"
    profile.write_text('model = "EXAMPLE_MODEL"')
    argv = (str(fixture.binary), "exec", "-p", "review", "-C", str(projection.source), "-")
    ticket = SimpleNamespace(kind="codex", role="read_only", workspace=projection.source)
    effective = {"native_profile": "review", "args": []}
    narrowed = native._codex_review_argv(ticket, effective, fixture.app, argv)
    quote = native.bind_projection(fixture.runner, narrowed, projection.source, fixture.env,
                                   fixture.policy, selected_binary=str(fixture.binary))
    quote.require(fixture.runner, quote.command, quote.paths)
    profile.write_text('default_permissions = "EXAMPLE_PERMISSION_PROFILE"')
    with pytest.raises(PolicyViolation, match="review settings changed"):
        quote.require(fixture.runner, quote.command, quote.paths)
