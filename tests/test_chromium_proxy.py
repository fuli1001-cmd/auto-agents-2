import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_node_browser_environment import setup_installer

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.browser_cache import BrowserCache
from auto_agents_2.config import Config, default_config
from auto_agents_2.environment import Environment, EnvironmentManager
from auto_agents_2.errors import EnvironmentCommandError, RetryableInfrastructureError
from auto_agents_2.evidence import invocation_identity
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import digest, write_json

PROXY = "http://selected.example.test:8080"
AMBIENT = {"http_proxy": "http://http.example.test:8080", "https_proxy": "http://https.example.test:8080",
           "ALL_PROXY": "http://fallback.example.test:8080", "NO_PROXY": "*",
           "npm_config_https_proxy": "http://npm.example.test:8080", "npm_config_noproxy": "*",
           "npm_package_config_proxy": "http://package.example.test:8080"}
PROXY_NAMES = sorted({*AMBIENT, "HTTP_PROXY", "HTTPS_PROXY", "no_proxy", "npm_config_no_proxy"})


@pytest.fixture
def ambient_proxy(monkeypatch):
    for name in PROXY_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in AMBIENT.items():
        monkeypatch.setenv(name, value)


def proxy_settings(manager, enabled, url=PROXY):
    config = manager.config.load().model_dump()
    config.update(chromium_download_use_proxy=enabled, download_proxy_url=url)
    write_json(manager.config.path, config)
    return config


def routes(environment):
    return {key: environment[key] for key in PROXY_NAMES if key in environment}


def explicit(url):
    return {"HTTP_PROXY": url, "HTTPS_PROXY": url, "NO_PROXY": "" if url else "*"}


@pytest.mark.parametrize(("old_registry", "shell_path"), [
    (True, "chrome-linux/headless_shell"),
    (False, "chrome-headless-shell-linux64/chrome-headless-shell"),
])
def test_local_cache_requires_the_selected_drivers_complete_headless_install(tmp_path, monkeypatch,
                                                                           old_registry, shell_path):
    from auto_agents_2.browser_cache import local_chromium_ready

    cache, package = tmp_path / "browsers", tmp_path / "driver"
    package.mkdir()
    browsers = [
        {"name": "chromium", "revision": "123"},
        {"name": "ffmpeg", "revision": "125", "revisionOverrides": {"mac12": "122"}},
    ]
    shell_revision = "123" if old_registry else "124"
    if not old_registry:
        browsers.append({"name": "chromium-headless-shell", "revision": shell_revision})
    write_json(package / "browsers.json", {"browsers": browsers})
    monkeypatch.delenv("PLAYWRIGHT_HOST_PLATFORM_OVERRIDE", raising=False)
    monkeypatch.setattr("auto_agents_2.browser_cache.controller_driver", lambda: (None, package, None))

    def component(name, path, *, complete=True):
        directory = cache / name
        binary = directory / path
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o755)
        if complete:
            (directory / "INSTALLATION_COMPLETE").touch()

    component("chromium-123", "chrome-linux/chrome")
    component("ffmpeg-125", "ffmpeg-linux")
    component("chromium_headless_shell-122", shell_path)
    assert not local_chromium_ready(cache)
    shell = f"chromium_headless_shell-{shell_revision}"
    component(shell, shell_path, complete=False)
    assert not local_chromium_ready(cache)
    (cache / shell / "INSTALLATION_COMPLETE").touch()
    assert local_chromium_ready(cache)


def test_chromium_switch_is_strict_independent_and_not_a_model_input(tmp_path):
    config = default_config()
    body = config.model_dump()
    assert "chromium_download_use_proxy" not in body
    assert Config.model_validate(body).chromium_download_use_proxy is False
    with pytest.raises(ValidationError):
        Config.model_validate({**body, "chromium_download_use_proxy": "true"})
    selected = Config.model_validate({**body, "chromium_download_use_proxy": True, "download_proxy_url": PROXY})
    assert selected.model_dump()["chromium_download_use_proxy"] is True
    assert not selected.conda_download_use_proxy
    conda = Config.model_validate({**body, "conda_download_use_proxy": True, "download_proxy_url": PROXY})
    assert not conda.chromium_download_use_proxy
    args = ("review", {}, Config, tmp_path)
    assert invocation_identity(*args, config) == invocation_identity(*args, selected)


def test_chromium_download_timeout_is_strict_and_preserves_default_identity(tmp_path):
    config = default_config()
    body = config.model_dump(mode="json")
    setting = "chromium_download_timeout_seconds"
    assert setting not in body
    assert Config.model_validate(body).chromium_download_timeout_seconds == 900
    explicit_default = Config.model_validate({**body, setting: 900})
    assert explicit_default.model_dump(mode="json") == body
    args = ("review", {}, Config, tmp_path)
    for seconds in (60, 3600):
        configured = Config.model_validate({**body, setting: seconds})
        assert configured.model_dump(mode="json")[setting] == seconds
        assert invocation_identity(*args, config) == invocation_identity(*args, configured)
    for invalid in (59, 3601, "900", 900.0, True, None):
        with pytest.raises(ValidationError):
            Config.model_validate({**body, setting: invalid})


@pytest.mark.parametrize(("enabled", "url"), [(False, ""), (False, PROXY), (True, ""), (True, PROXY)])
async def test_local_controller_browser_uses_only_its_own_switch(tmp_path, monkeypatch, ambient_proxy, enabled, url):
    ambient = os.environ.copy()
    manager, _, work = setup_installer(tmp_path)
    config = proxy_settings(manager, enabled, url)
    config["conda_download_use_proxy"] = True
    if url:
        config["chromium_download_timeout_seconds"] = 1800
    write_json(manager.config.path, config)
    config_bytes = manager.config.path.read_bytes()
    cache, scratch = tmp_path / "browsers", tmp_path / "scratch"
    calls = []
    ready = []
    monkeypatch.setattr("auto_agents_2.browser_cache.local_chromium_ready",
                        lambda root: root == cache and ready == [True])

    async def command(argv, cwd, env, writes, **options):
        calls.append(argv)
        assert argv == [sys.executable, "-m", "playwright", "install", "chromium"]
        assert cwd == work and writes == [cache, scratch]
        assert options["timeout"] == (1800 if url else 900)
        if not enabled:
            assert digest(env) == digest({**ambient, "PLAYWRIGHT_BROWSERS_PATH": str(cache), "TMPDIR": str(scratch)})
        assert routes(env) == (explicit(url) if enabled else AMBIENT)
        assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(cache)
        assert env["TMPDIR"] == str(scratch)
        ready.append(True)

    monkeypatch.setattr(manager, "_command", command)
    await manager.install_browser(work, cache, scratch)
    assert len(calls) == 1 and digest(dict(os.environ)) == digest(ambient)
    assert manager.config.path.read_bytes() == config_bytes


async def test_failed_proxy_is_redacted_and_does_not_fall_back(tmp_path, monkeypatch, ambient_proxy):
    ambient = os.environ.copy()
    manager, _, work = setup_installer(tmp_path)
    proxy_settings(manager, True)
    cache, scratch = tmp_path / "browsers", tmp_path / "scratch"
    cache.mkdir()
    scratch.mkdir()
    spawn, launches = manager.sandbox.spawn, []

    async def substitute(argv, cwd, env, *args, **kwargs):
        launches.append(argv)
        assert routes(env) == explicit(PROXY)
        return await spawn([sys.executable, "-c", "import os, sys; "
                            "print('proxy failed ' + os.environ['HTTPS_PROXY'], file=sys.stderr); sys.exit(7)"],
                           cwd, env, *args, **kwargs)

    monkeypatch.setattr(manager.sandbox, "spawn", substitute)
    with pytest.raises(RetryableInfrastructureError, match="proxy failed <redacted>") as caught:
        await manager.install_browser(work, cache, scratch)
    assert len(launches) == 1 and caught.value.evidence["exit_code"] == 7
    logs = ArtifactStore(manager.root)
    assert all(PROXY not in logs.read(ref) for ref in caught.value.evidence["logs"])
    assert digest(dict(os.environ)) == digest(ambient)


def synthetic_node_browser(work, environment):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to exercise the mixed installer process tree")
    runtime = environment.prefix / "bin/node"
    runtime.unlink()
    runtime.symlink_to(node)
    cli = work / "node_modules/playwright/cli.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("""
const fs = require('node:fs');
const path = require('node:path');
const [install, ...args] = process.argv.slice(2);
if (install !== 'install') process.exit(11);
const local = path.resolve(__dirname, '../playwright-core/.local-browsers');
const root = process.env.PLAYWRIGHT_BROWSERS_PATH === '0' ? local : process.env.PLAYWRIGHT_BROWSERS_PATH;
const families = args.filter(arg => arg !== '--dry-run');
for (const family of families) {
    const directory = path.join(root, family + '-123');
    if (args.includes('--dry-run')) {
        console.log('  Install location: ' + directory);
    } else {
        fs.mkdirSync(directory, { recursive: true });
        fs.writeFileSync(path.join(directory, 'INSTALLATION_COMPLETE'), '');
        fs.writeFileSync(path.join(directory, 'browser'), 'fixture browser', { mode: 0o755 });
    }
}
""" + f"const keys = {json.dumps(PROXY_NAMES)};\n" + """
const proxy = Object.fromEntries(keys.filter(key => key in process.env).map(key => [key, process.env[key]]));
const witness = { args, proxy, browserPath: process.env.PLAYWRIGHT_BROWSERS_PATH };
fs.appendFileSync(path.join(process.env.TMPDIR, 'route-witness'), JSON.stringify(witness) + '\\n');
if (!args.includes('--dry-run') && families.includes('chromium') && process.env.AA2_FIXTURE_FAIL_CHROMIUM)
    process.exit(7);
""")
    package = cli.parent.parent / "playwright-core"
    package.mkdir()
    write_json(package / "package.json", {"version": "1.55.1"})
    write_json(package / "browsers.json", {"browsers": []})
    (package / "index.js").write_text("""
const path = require('node:path');
for (const family of ['chromium', 'firefox', 'webkit'])
    exports[family] = { executablePath: () => path.join(process.env.PLAYWRIGHT_BROWSERS_PATH, family + '-123/browser') };
""")
    return package


@pytest.mark.parametrize(("shared", "enabled", "families", "fail"), [
    (False, True, ["firefox", "chromium", "webkit"], False),
    (True, True, ["firefox", "chromium", "webkit"], False),
    (True, False, ["firefox", "chromium", "webkit"], False),
    (False, True, ["firefox", "webkit"], False),
    (False, True, ["firefox", "chromium", "webkit"], True),
])
async def test_locked_node_installer_keeps_other_families_on_ambient_route(tmp_path, monkeypatch, ambient_proxy,
                                                                         shared, enabled, families, fail):
    if fail:
        monkeypatch.setenv("AA2_FIXTURE_FAIL_CHROMIUM", "1")
    ambient = os.environ.copy()
    project = tmp_path / "project"
    project.mkdir()
    manager, environment, work = setup_installer(project)
    config = proxy_settings(manager, enabled)
    config["environment"]["playwright_browsers"] = families
    config["shared_cache"] = {"enabled": shared, "root": str(tmp_path / "shared") if shared else ""}
    config["chromium_download_timeout_seconds"] = 1800
    write_json(manager.config.path, config)
    manager = EnvironmentManager(manager.config, SandboxRunner(manager.root, _test_unconfined=True))
    package = synthetic_node_browser(work, environment)
    calls, timeouts, observations, bases = [], [], [], []
    command, variables = manager._command, Environment.variables

    def observe_base(self, scratch):
        env = variables(self, scratch)
        bases.append((env, env.copy()))
        return env

    async def observe(argv, cwd, env, *args, **kwargs):
        calls.append((argv, env.copy()))
        timeouts.append(kwargs["timeout"])
        if argv[1] == "ci":
            return "fixture npm ci"
        try:
            return await command(argv, cwd, env, *args, **kwargs)
        finally:
            witness = Path(env["TMPDIR"]) / "route-witness"
            if witness.exists():
                observations.extend(json.loads(line) for line in witness.read_text().splitlines())
                witness.unlink()

    monkeypatch.setattr(Environment, "variables", observe_base)
    monkeypatch.setattr(manager, "_command", observe)
    config_bytes = manager.config.path.read_bytes()
    if fail:
        with pytest.raises(EnvironmentCommandError) as caught:
            await manager.install_node(work, environment, frozen=True)
        assert caught.value.evidence["exit_code"] == 7
        assert len(calls) == 2 and not (manager.root / "node-records").exists()
    else:
        await manager.install_node(work, environment, frozen=True)
    install_timeout = 1800 if "chromium" in families else 900
    assert timeouts == ([900, 60, install_timeout, 60] if shared else [900, install_timeout])
    assert manager.config.path.read_bytes() == config_bytes
    base = dict(AMBIENT, NO_PROXY="*,127.0.0.1,localhost,[::1],::1", no_proxy="*,127.0.0.1,localhost,[::1],::1",
                npm_config_noproxy="*,127.0.0.1,localhost,[::1],::1")
    assert calls[0][0][1:] == ["ci"] and routes(calls[0][1]) == base
    if shared:
        assert observations.pop(0) == {"args": ["--dry-run", *families], "proxy": base,
                                      "browserPath": calls[1][1]["PLAYWRIGHT_BROWSERS_PATH"]}
        assert routes(calls[-1][1]) == base and calls[-1][0][1] == "-e"
    browser_path = observations[0]["browserPath"]
    assert (browser_path == "0") is (not shared)
    if enabled and "chromium" in families:
        expected = [(["chromium"], explicit(PROXY))]
        if not fail:
            expected.append((["firefox", "webkit"], base))
    else:
        expected = [(families, base)]
    assert observations == [{"args": args, "proxy": proxy, "browserPath": browser_path} for args, proxy in expected]
    assert digest(dict(os.environ)) == digest(ambient)
    # npm preparation assigns npm_config_cache before dispatch. The browser
    # preparation environments are separate and are left as built.
    assert all(env == before for env, before in bases[1:])
    if fail:
        return

    # Flip the route after publication. Node readiness and the exact shared
    # object both remain usable, including in the cache-only lookup path.
    count = len(calls)
    proxy_settings(manager, not enabled, "http://new-route.example.test:8080")
    await manager.install_node(work, environment, frozen=True)
    if shared:
        bound = (package / ".local-browsers").resolve()
        await manager.prepare_node_browsers(work, environment)
        cached = BrowserCache(manager).require_cached(package, families, bases[0][0])
        assert Path(cached["path"]) == (package / ".local-browsers").resolve() == bound
    assert len(calls) == count
