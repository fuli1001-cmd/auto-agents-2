import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_agents_2 import codex_local_status as status
from auto_agents_2.native_executable import ExecutableObservation


@pytest.fixture
def scope(tmp_path):
    home = tmp_path / "synthetic-owner"
    state = home / ".local/state/aa2-controller-private"
    private = state / "native-private-backing/codex"
    private.mkdir(parents=True, mode=0o700)
    state.chmod(0o700)
    leaf = private / "auth.json"
    leaf.write_bytes(b"strictly synthetic noncredential marker")
    leaf.chmod(0o600)
    package = home / "install/node_modules/@openai/codex-linux-x64"
    program = package / "vendor/x86_64-unknown-linux-musl/bin/codex"
    program.parent.mkdir(parents=True)
    program.write_text("fake native executable; tests do not launch it")
    program.chmod(0o700)
    project = tmp_path / "synthetic-project/.aa2"
    project.mkdir(parents=True)
    record = state / status.EXECUTABLE_RECORD
    record.write_text(json.dumps({"version": 1, "package_root": str(package)}))
    record.chmod(0o600)
    return SimpleNamespace(state=state, private=private, leaf=leaf, package=package, program=program,
                           project=project, record=record)


def test_owner_install_accepts_observed_safe_update_without_new_approval(scope):
    first = status._approved_executable(scope.state, str(scope.program), scope.project)
    assert first == ExecutableObservation.read(scope.program)
    original = scope.record.read_bytes()
    next_image = scope.program.with_suffix(".next")
    next_image.write_text("synthetic installer update without fresh login")
    next_image.chmod(0o700)
    next_image.replace(scope.program)
    second = status._approved_executable(scope.state, str(scope.program), scope.project)
    assert second == ExecutableObservation.read(scope.program)
    assert first != second and scope.record.read_bytes() == original


@pytest.mark.parametrize("drift", ["configured_binary", "writable_package", "symlink", "record_mode",
                                   "missing_record", "project_install"])
def test_untrusted_or_relocated_install_stays_unvalidated(scope, drift):
    configured, project = str(scope.program), scope.project
    if drift == "configured_binary":
        configured = str(scope.program.with_suffix(".unapproved"))
    elif drift == "writable_package":
        scope.package.chmod(0o775)
    elif drift == "symlink":
        real = scope.program.with_suffix(".other")
        scope.program.rename(real)
        scope.program.symlink_to(real)
    elif drift == "record_mode":
        scope.record.chmod(0o644)
    elif drift == "missing_record":
        scope.record.unlink()
    else:
        project = scope.package.parent / ".aa2"
    assert status._approved_executable(scope.state, configured, project) is None


@pytest.mark.parametrize(("stream_bytes", "exit_code", "expected"), [
    (b"Logged in using ChatGPT\n", 0, True),
    (b"Not logged in\n", 1, False),
    (b"Logged in using ChatGPT and extra private native output\n", 0, False),
    (b"Logged in using ChatGPT\n" + b"x"*4096, 0, False),
    (None, None, False),
])
async def test_local_status_uses_exact_leaf_only_no_network_and_stops(scope, monkeypatch, stream_bytes, exit_code, expected):
    calls = []
    stopped = []
    class Child:
        cleanup_confirmed = False
        stdin = SimpleNamespace(close=lambda: calls.append("stdin-closed"))
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()

        async def wait(self):
            if exit_code is None:
                await asyncio.Future()
            return exit_code

    async def spawn(argv, cwd, env, state, paths):
        assert argv.count("--unshare-net")==1 and "--share-net" not in argv
        assert argv[-5:]==[str(scope.program), "login", "-c", 'cli_auth_credentials_store="file"', "status"]
        location=argv.index(str(scope.leaf))
        assert argv[location-1:location+2]==["--ro-bind", str(scope.leaf), str(scope.leaf)]
        assert "--bind" not in argv and all(p not in argv for p in [str(scope.private), str(scope.record)])
        assert env["CODEX_HOME"]==str(scope.private) and env["HOME"]==str(cwd)
        assert set(env)=={"CODEX_HOME","HOME","TMPDIR","PATH","LANG","LC_ALL","GIT_CONFIG_NOSYSTEM","GIT_CONFIG_GLOBAL"}
        assert set(paths)=={scope.leaf,scope.program,cwd}
        calls.append("spawned")
        child=Child()
        child.stderr.feed_eof()
        if stream_bytes is not None:
            child.stdout.feed_data(stream_bytes)
            child.stdout.feed_eof()
        return child

    async def stop(runner, child):
        stopped.append(True)
        child.cleanup_confirmed=True

    monkeypatch.setattr(status, "spawn_managed", spawn)
    monkeypatch.setattr(status.SandboxRunner, "stop", stop)
    if exit_code is None:
        monkeypatch.setattr(status, "_STATUS_TIMEOUT", 0.01)
    # The test only lets metadata on the fake leaf pass in the controller.
    real_open = Path.open
    def protect(path, *args, **kw):
        if path == scope.leaf:
            pytest.fail("controller opened credential-like data rather than using the protected native client")
        return real_open(path,*args,**kw)
    monkeypatch.setattr(Path, "open", protect)
    assert await status.codex_local_session_recognized(scope.state,scope.private,str(scope.program),scope.project) is expected
    assert calls==["spawned","stdin-closed"] and stopped==[True]


async def test_image_replacement_during_status_disqualifies_observation(scope, monkeypatch):
    async def spawn(*_args):
        child = SimpleNamespace(stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader(),
                               cleanup_confirmed=False, stdin=SimpleNamespace(close=lambda: None))
        child.stdout.feed_data(b"Logged in using ChatGPT\n")
        child.stdout.feed_eof()
        child.stderr.feed_eof()
        async def wait():
            scope.program.write_text("image drift while the approved status was in progress")
            return 0
        child.wait=wait
        return child
    async def stop(_runner, child):
        child.cleanup_confirmed=True
    monkeypatch.setattr(status,"spawn_managed",spawn)
    monkeypatch.setattr(status.SandboxRunner,"stop",stop)
    assert not await status.codex_local_session_recognized(scope.state,scope.private,str(scope.program),scope.project)
