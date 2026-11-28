import asyncio
import os
import shutil
import sys
from pathlib import Path

import pytest
from test_runtime import configured

from auto_agents_2.environment import Environment, EnvironmentManager
from auto_agents_2.errors import AA2Error, EnvironmentCommandError, PolicyViolation, ToolchainUnavailable
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import digest, write_json


def setup_installer(tmp_path):
    config, store = configured(tmp_path)
    store.admit("node browser runtime", {})
    work = tmp_path / "frontend"
    work.mkdir()
    write_json(work / "package.json", {"devDependencies": {"@playwright/test": "1.58.2"}})
    write_json(work / "package-lock.json", {"lockfileVersion": 3})
    prefix = tmp_path / "runtime"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/npm").touch()
    (prefix / "bin/node").touch()
    manager = EnvironmentManager(config, SandboxRunner(store.root, _test_unconfined=True))
    return manager, Environment(prefix, "runtime"), work


@pytest.mark.asyncio
async def test_browser_installation_is_part_of_node_readiness_and_integrity(tmp_path, monkeypatch):
    manager, environment, work = setup_installer(tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "unrelated-browser-cache"))
    calls = []
    browser = work / "node_modules/playwright-core/.local-browsers/chromium-test/chrome"

    async def command(argv, workspace, env, writes, reads=(), **kwargs):
        calls.append(argv)
        assert env["PLAYWRIGHT_BROWSERS_PATH"] == "0"
        assert work / "node_modules" in writes
        if argv[1] == "ci":
            cli = work / "node_modules/playwright/cli.js"
            cli.parent.mkdir(parents=True, exist_ok=True)
            cli.write_text("locked project CLI")
        else:
            assert argv[:3] == [str(environment.prefix / "bin/node"), str(work / "node_modules/playwright/cli.js"), "install"]
            browser.parent.mkdir(parents=True, exist_ok=True)
            browser.write_text("verified browser binary")

    manager._command = command
    await manager.install_node(work, environment)
    assert len(calls) == 2 and calls[-1][3:] == ["chromium"]
    await manager.install_node(work, environment)
    assert len(calls) == 2
    browser.write_text("corrupt browser binary")
    await manager.install_node(work, environment)
    assert len(calls) == 4 and browser.read_text() == "verified browser binary"
    settings = manager.config.load().model_dump(mode="json")
    settings["environment"]["playwright_browsers"] = ["chromium", "firefox"]
    write_json(manager.config.path, settings)
    await manager.install_node(work, environment)
    assert calls[-1][3:] == ["chromium", "firefox"]
    assert not (tmp_path / "unrelated-browser-cache").exists()


@pytest.mark.asyncio
async def test_failed_browser_install_never_publishes_a_ready_node_record(tmp_path):
    manager, environment, work = setup_installer(tmp_path)
    (work / "user.ts").write_text("preserve source")
    marker = manager.root / "node-records" / (digest(str(work)) + ".json")

    async def command(argv, *args, **kwargs):
        if argv[1] == "ci":
            cli = work / "node_modules/playwright/cli.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("CLI")
        else:
            raise AA2Error("browser download failed")

    manager._command = command
    with pytest.raises(AA2Error, match="browser download failed"):
        await manager.install_node(work, environment)
    assert not marker.exists() and (work / "user.ts").read_text() == "preserve source"


async def test_projects_without_playwright_do_not_install_browsers(tmp_path):
    manager, environment, work = setup_installer(tmp_path)

    async def unexpected(*args, **kwargs):
        pytest.fail("No browser installer should run")

    manager._command = unexpected
    await manager.prepare_node_browsers(work, environment)
    assert environment.variables(Path("/scratch"))["PLAYWRIGHT_BROWSERS_PATH"] == "0"


def test_headless_runtime_does_not_inherit_or_modify_host_desktop_session(tmp_path, monkeypatch):
    values = {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": "/mnt/wslg/runtime-dir"}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    variables = Environment(tmp_path / "runtime", "fixture").variables(tmp_path / "scratch")
    assert not values.keys() & variables.keys()
    assert all(os.environ[name] == value for name, value in values.items())
    assert variables["PLAYWRIGHT_BROWSERS_PATH"] == "0"


def offline_npm(environment):
    npm = environment.prefix / "bin/npm"
    npm.write_text(f"""#!{sys.executable}
import os, subprocess, sys
from pathlib import Path

cache = Path(os.environ["npm_config_cache"])
assert sys.argv[1:] == ["ci", "--offline", "--cache", str(cache)]
assert os.environ["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] == "1"
local = Path("node_modules/staged-file")
local.touch()
local.unlink()
try:
    (cache / "unexpected-write").touch()
except OSError:
    pass
else:
    raise AssertionError("the package cache must be read-only")
if not (cache / "fixture-package").is_file():
    sys.exit("npm error code ENOTCACHED")
child = subprocess.check_output(
    [sys.executable, "-c", "import os; print(os.readlink('/proc/self/ns/net'))"], text=True)
Path("node_modules/lifecycle-namespace").write_text(child.strip())
""")
    npm.chmod(0o755)
    (environment.prefix / "bin/node").chmod(0o755)


@pytest.mark.parametrize(("shared", "outcome"), [(False, "hit"), (True, "hit"), (False, "miss"), (False, "disconnect")])
async def test_cache_only_npm_stages_with_offline_lifecycle_children(tmp_path, monkeypatch, shared, outcome):
    project = tmp_path / "project"
    project.mkdir()
    manager, environment, work = setup_installer(project)
    if shared:
        settings = manager.config.load().model_dump(mode="json")
        settings["shared_cache"] = {"enabled": True, "root": str(tmp_path / "shared")}
        write_json(manager.config.path, settings)
    manager = EnvironmentManager(manager.config, SandboxRunner(manager.root))
    ok, reason = manager.sandbox.probe()
    if not ok:
        pytest.skip(reason)
    if shared:
        cache = manager.shared.download_path("npm")
    else:
        cache = manager.root / "cache/npm"
        cache.mkdir(parents=True)
    if outcome != "miss":
        (cache / "fixture-package").touch()
    configuration = manager.config.path.read_bytes()
    sentinel = work / "node_modules/previous-install"
    sentinel.parent.mkdir()
    sentinel.write_text("keep the old installed tree")
    offline_npm(environment)
    ready = environment.prefix / "aa2-ready.json"
    write_json(ready, {"fingerprint": environment.fingerprint})
    ready_before = ready.read_bytes()
    real_spawn = manager.sandbox.spawn
    calls = []
    starts = []

    async def spawn(argv, cwd, env, writable, readable, **options):
        calls.append(argv)
        assert options == {"network": False, "discover_git": False}
        assert cwd.parent.parent == manager.root / "tmp"
        assert cache in readable and cache not in writable
        assert work not in writable and work / "node_modules" not in writable
        process = await real_spawn(argv, cwd, env, writable, readable, **options)
        starts.append((cwd, process))
        return process

    def populate(stage):
        for name in ("package.json", "package-lock.json"):
            shutil.copy2(work / name, stage / name)

    monkeypatch.setattr(manager.sandbox, "spawn", spawn)
    if outcome == "disconnect":
        from auto_agents_2 import environment as module

        async def disconnect(process, *args):
            stage, started = starts[0]
            assert process is started
            async with asyncio.timeout(5):
                while not (stage / "node_modules/lifecycle-namespace").is_file():
                    await asyncio.sleep(0.01)
            raise asyncio.CancelledError("Controller disconnected after npm started")

        monkeypatch.setattr(module, "capture_diagnostics", disconnect)
        with pytest.raises(asyncio.CancelledError):
            async with manager.stage_node_cache_only(environment, populate=populate):
                pytest.fail("An interrupted command must not yield a workspace")
    elif outcome == "hit":
        async with manager.stage_node_cache_only(environment, populate=populate) as stage:
            child_net = (stage / "node_modules/lifecycle-namespace").read_text()
            assert child_net != os.readlink("/proc/self/ns/net")
    else:
        with pytest.raises(EnvironmentCommandError, match="ENOTCACHED"):
            async with manager.stage_node_cache_only(environment, populate=populate):
                pytest.fail("A cache miss must not yield an installed stage")
    assert calls == [[str(environment.prefix / "bin/npm"), "ci", "--offline", "--cache", str(cache)]]
    assert len(starts) == 1 and not starts[0][0].exists() and starts[0][1].cleanup_confirmed
    assert sentinel.read_text() == "keep the old installed tree"
    assert ready.read_bytes() == ready_before
    assert manager.config.path.read_bytes() == configuration
    assert sorted(p.name for p in cache.iterdir()) == ([] if outcome == "miss" else ["fixture-package"])
    assert not (manager.root / "node-records").exists()
    assert not (manager.root / "browser-bindings").exists()


@pytest.mark.parametrize("invalid", ["missing_cache", "missing_lock", "existing_modules", "unconfined"])
async def test_cache_only_npm_rejects_unsafe_staging_inputs(tmp_path, monkeypatch, invalid):
    manager, environment, work = setup_installer(tmp_path)
    offline_npm(environment)
    if invalid != "unconfined":
        manager.sandbox = SandboxRunner(manager.root)
    if invalid != "missing_cache":
        (manager.root / "cache/npm").mkdir(parents=True)
    sentinel = work / "node_modules/previous-install"
    sentinel.parent.mkdir()
    sentinel.write_text("keep")

    async def unexpected(*args, **kwargs):
        pytest.fail("Unsafe installation must fail before spawning npm")

    def populate(stage):
        shutil.copy2(work / "package.json", stage / "package.json")
        if invalid != "missing_lock":
            shutil.copy2(work / "package-lock.json", stage / "package-lock.json")
        if invalid == "existing_modules":
            (stage / "node_modules").symlink_to(sentinel.parent, target_is_directory=True)

    monkeypatch.setattr(manager.sandbox, "spawn", unexpected)
    match = {"missing_cache": "cache_miss", "missing_lock": "package-lock.json",
             "existing_modules": "fresh staging tree", "unconfined": "network isolation"}[invalid]
    with pytest.raises((PolicyViolation, ToolchainUnavailable), match=match):
        async with manager.stage_node_cache_only(environment, populate=populate):
            pytest.fail("Unsafe staging must not yield a workspace")
    assert sentinel.read_text() == "keep"
    assert not (manager.root / "node-records").exists()
