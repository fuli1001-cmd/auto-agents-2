import json
import os
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_installation_provenance import fake_installer

from auto_agents_2.config import Config, default_config
from auto_agents_2.environment import EnvironmentManager
from auto_agents_2.errors import ToolchainUnavailable
from auto_agents_2.resolution import save_resolution
from auto_agents_2.util import write_json

CHOSEN = "http://chosen.example.test:8080"
INHERITED = {"http": "http://inherited.example.test:8080", "https://repo.example.test": "http://old.example.test:8080"}
PROXY_ENV = {"Http_Proxy": "http://env.example.test:8080", "https_proxy": "http://env.example.test:8080",
             "ALL_PROXY": "http://env.example.test:8080", "No_Proxy": "repo.example.test"}


def test_conda_proxy_config_gate():
    body = default_config().model_dump()
    assert not {"conda_download_use_proxy", "download_proxy_url"} & body.keys()
    assert Config.model_validate(body).conda_download_use_proxy is False
    for invalid in [
        {"conda_download_use_proxy": "true"},
        {"download_proxy_url": "http://USER_PLACEHOLDER:SECRET_PLACEHOLDER@proxy.example.test"},
        {"download_proxy_url": "https://proxy.example.test/path"},
        {"download_proxy_url": "file:///tmp/proxy"},
    ]:
        with pytest.raises(ValidationError):
            Config.model_validate({**body, **invalid})


@pytest.mark.parametrize("enabled, url, replay", [
    (False, "", False), (False, CHOSEN, False), (True, "", False), (True, CHOSEN, True),
])
async def test_conda_download_routing_with_unchanged_lock_and_followup_env(tmp_path, monkeypatch, enabled, url, replay):
    manager, _, calls = fake_installer(tmp_path, monkeypatch)
    monkeypatch.delenv("CONDARC", raising=False)
    for key, value in PROXY_ENV.items():
        monkeypatch.setenv(key, value)
    manifest = tmp_path / "environment.yml"
    manifest.write_text("dependencies:\n  - python\n  - pip\n")
    (tmp_path / "requirements.txt").write_text("app==1.0\n")
    fingerprint = manager._preparation_input(tmp_path, "python")[0]
    expected = url if enabled else ""
    write_json(manager.config.path, {**manager.config.load().model_dump(),
                                     "conda_download_use_proxy": enabled, "download_proxy_url": url})
    assert manager._preparation_input(tmp_path, "python")[0] == fingerprint
    explicit_lock = "@EXPLICIT\nfixture-conda-artifact\n"
    if replay:
        save_resolution(manager.root / "environment-records" / fingerprint, "app==1.0\n", explicit_lock)
    command = manager._command
    probes, overlays = [], []

    async def inspect(argv, workspace, env, writes, reads=(), **options):
        if options.get("conda_config_probe"):
            assert argv[1:] == ["config", "--show", "proxy_servers", "--json"] and not writes
            probes.append(argv)
            config = json.loads(Path(env["CONDARC"]).read_text()) if "CONDARC" in env else {"proxy_servers": INHERITED}
            return json.dumps(config).encode()
        if "create" in argv:
            assert not any(key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"} for key in env)
            overlay = Path(env["CONDARC"])
            overlays.append(overlay)
            assert overlay in reads and all(not overlay.is_relative_to(path) for path in writes)
            assert overlay.stat().st_mode & 0o777 == 0o600 and overlay.parent.stat().st_mode & 0o777 == 0o700
            assert json.loads(overlay.read_text()) == {"proxy_servers": dict.fromkeys({"http", "https", *INHERITED}, expected)}
            assert set(INHERITED.values()).issubset(options["log_secrets"])
        else:
            assert {key: env[key] for key in PROXY_ENV} == PROXY_ENV
            assert env.get("CONDARC") == os.environ.get("CONDARC")
            assert all(not overlay.exists() for overlay in overlays)
        if "create" in argv and replay:
            assert argv[1:5] == ["create", "-y", "--copy", "-p"] and argv[6] == "--file" and len(argv) == 8
            assert Path(argv[7]).read_text() == explicit_lock
        elif "create" in argv:
            assert argv[1:4] == ["env", "create", "-p"] and argv[5] == "-f" and len(argv) == 7
        return await command(argv, workspace, env, writes, reads, **options)

    monkeypatch.setattr(manager, "_command", inspect)
    await manager.ensure(tmp_path, "python")
    assert len(probes) == 2
    assert len(overlays) == 1
    assert any("--explicit" in argv for argv in calls)
    assert all(not overlay.exists() for overlay in overlays)


@pytest.mark.parametrize("blocked", ["explicit_condarc", "conflict", "unverified"])
async def test_proxy_preflight_blocks_download_without_publishing_configuration(tmp_path, monkeypatch, blocked):
    manager, _, calls = fake_installer(tmp_path, monkeypatch)
    monkeypatch.delenv("CONDARC", raising=False)
    explicit = tmp_path / "private.condarc"
    contents = "channels: #!final\n  - https://CHANNEL_SECRET_PLACEHOLDER@example.test\n"
    if blocked == "explicit_condarc":
        explicit.write_text(contents)
        monkeypatch.setenv("CONDARC", str(explicit))
    overlays = []

    async def probe(argv, workspace, env, writes, reads=(), **options):
        assert blocked != "explicit_condarc" and options.get("conda_config_probe")
        if "CONDARC" in env:
            overlays.append(Path(env["CONDARC"]))
        if blocked == "unverified":
            return b"PRIVATE_CONFIGURATION_PLACEHOLDER"
        return json.dumps({"proxy_servers": INHERITED}).encode()

    monkeypatch.setattr(manager, "_command", probe)
    with pytest.raises(ToolchainUnavailable) as rejected:
        await manager.ensure(tmp_path, "python")
    assert rejected.value.status == blocked
    assert "PLACEHOLDER" not in str(rejected.value) and all(url not in str(rejected.value) for url in INHERITED.values())
    assert not calls and all(not overlay.exists() for overlay in overlays)
    if blocked == "explicit_condarc":
        assert explicit.read_text() == contents


async def test_failed_native_config_probe_publishes_no_streams(tmp_path, monkeypatch, capsys):
    manager, _, _ = fake_installer(tmp_path, monkeypatch)
    probe = tmp_path / "fixture_conda.py"
    probe.write_text("import sys\nprint('PRIVATE_CONFIG_PLACEHOLDER')\n"
                     "print('PRIVATE_PROXY_PLACEHOLDER', file=sys.stderr)\nraise SystemExit(2)\n")
    output = await EnvironmentManager._command(manager, [sys.executable, str(probe)], tmp_path,
                                               os.environ.copy(), [], conda_config_probe=True)
    assert output == b"" and capsys.readouterr() == ("", "")
    with manager.store.connect() as db:
        assert not db.execute("SELECT 1 FROM artifact_kinds WHERE kind='dependency_log'").fetchone()
