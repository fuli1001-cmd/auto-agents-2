import json

import pytest
from typer.testing import CliRunner

from auto_agents_2.cli import app
from auto_agents_2.config import ConfigStore, default_config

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
