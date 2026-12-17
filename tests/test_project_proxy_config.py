import json

import pytest
from typer.testing import CliRunner

from auto_agents_2.cli import app
from auto_agents_2.config import ConfigStore, default_config
from auto_agents_2.design_references import selected_proxy

SWITCHES = ("design_reference_use_proxy", "conda_download_use_proxy", "chromium_download_use_proxy")


@pytest.mark.parametrize("import_providers", [False, True])
def test_init_writes_editable_proxy_settings(tmp_path, import_providers):
    project = tmp_path / "project"
    args = ["init", "--project", str(project)]
    if import_providers:
        source = tmp_path / "source.json"
        source.write_text(default_config().model_dump_json())
        args.extend(["--from-config", str(source)])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    store = ConfigStore(project)
    body = json.loads(store.path.read_text())
    assert body["download_proxy_url"] == "http://proxy.example.test:8080"
    assert all(body[name] is False for name in SWITCHES)

    body.update(download_proxy_url="http://chosen.example.test:8080", design_reference_use_proxy=True)
    store.path.write_text(json.dumps(body))
    store.select_target("main")
    store.activate("antigravity")
    assert CliRunner().invoke(app, args).exit_code == 0
    saved = json.loads(store.path.read_text())
    assert [saved[key] for key in (*SWITCHES, "download_proxy_url")] == [
        True, False, False, "http://chosen.example.test:8080"]


def test_from_config_imports_proxy_settings_and_merges_only_explicit_fields(tmp_path):
    project = tmp_path / "project"
    source = tmp_path / "source.json"
    args = ["init", "--project", str(project), "--from-config", str(source)]
    url = "http://chosen.example.test:8080"
    settings = default_config().model_dump()
    settings.update(download_proxy_url=url, design_reference_use_proxy=True, conda_download_use_proxy=True,
                    chromium_download_use_proxy=True, chromium_download_timeout_seconds=120)
    source.write_text(json.dumps(settings))
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    store = ConfigStore(project)
    cfg = store.load()
    assert selected_proxy(cfg) == url
    assert cfg.conda_download_use_proxy and cfg.chromium_download_use_proxy
    assert cfg.chromium_download_timeout_seconds == default_config().chromium_download_timeout_seconds
    assert json.loads(source.read_text()) == settings

    settings.update(download_proxy_url="", design_reference_use_proxy=False)
    del settings["conda_download_use_proxy"]
    source.write_text(json.dumps(settings))
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    saved = json.loads(store.path.read_text())
    assert saved["download_proxy_url"] == ""
    assert saved["design_reference_use_proxy"] is False
    assert saved["conda_download_use_proxy"] is True


def test_from_config_legacy_proxy_switch_does_not_activate_example_address(tmp_path):
    source = tmp_path / "source.json"
    source.write_text(json.dumps({**default_config().model_dump(), "design_reference_use_proxy": True}))
    project = tmp_path / "project"
    result = CliRunner().invoke(app, ["init", "--project", str(project), "--from-config", str(source)])
    assert result.exit_code == 0, result.output
    cfg = ConfigStore(project).load()
    assert cfg.design_reference_use_proxy and cfg.download_proxy_url == ""


@pytest.mark.parametrize("invalid", [
    {"download_proxy_url": "http://USER_PLACEHOLDER:SECRET_PLACEHOLDER@proxy.example.test"},
    {"design_reference_use_proxy": "false"},
])
def test_invalid_proxy_import_leaves_target_unchanged(tmp_path, invalid):
    store = ConfigStore(tmp_path / "project")
    store.initialize()
    before = store.path.read_bytes()
    source = tmp_path / "source.json"
    source.write_text(json.dumps({**default_config().model_dump(), **invalid}))
    result = CliRunner().invoke(app, ["init", "--project", str(store.project), "--from-config", str(source)])
    assert result.exit_code == 2
    assert "SECRET_PLACEHOLDER" not in result.output
    assert store.path.read_bytes() == before


def test_legacy_config_rewrite_preserves_empty_proxy(tmp_path):
    store = ConfigStore(tmp_path)
    store.initialize()
    body = json.loads(store.path.read_text())
    for key in (*SWITCHES, "download_proxy_url"):
        del body[key]
    body["design_reference_use_proxy"] = True
    store.path.write_text(json.dumps(body))
    assert store.load().download_proxy_url == ""
    store.select_target("main")
    saved = json.loads(store.path.read_text())
    assert saved["download_proxy_url"] == ""
    assert [saved[key] for key in SWITCHES] == [True, False, False]
