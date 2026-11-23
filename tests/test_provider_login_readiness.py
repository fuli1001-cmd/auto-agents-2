import os

import pytest
from typer.testing import CliRunner

from auto_agents_2 import cli
from auto_agents_2.config import ConfigStore
from auto_agents_2.store import Store
from auto_agents_2.provider_login_readiness import LoginState, StartupLoginStatus, observe_dedicated_file


def no_work(*args, **kwargs):
    raise AssertionError("Credential readiness must not enter workflow or native provider code")


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    folder = tmp_path / "project"
    ConfigStore(folder).initialize()
    ConfigStore(folder).activate("antigravity")
    Store(folder)
    return folder


@pytest.mark.parametrize(("command", "extra", "label"), [
    ("run", [], "AGY"),
    ("resume", [], "AGY"),
    ("run", ["--provider", "codex"], "Codex"),
    ("resume", ["--provider", "codex"], "Codex"),
])
def test_check_uses_only_selected_provider_without_launch_or_state(command, extra, label, project, monkeypatch):
    monkeypatch.setattr(cli, "Store", no_work)
    monkeypatch.setattr(cli, "WorkflowEngine", no_work)
    monkeypatch.setattr(ConfigStore, "resolve", no_work)
    monkeypatch.setattr(ConfigStore, "activate", no_work)
    monkeypatch.setattr("auto_agents_2.provider_login_readiness.observe_dedicated_file", no_work)
    before = {file.name: file.read_bytes() for file in (project / ".aa2").iterdir()}
    result = CliRunner().invoke(cli.app, [command, "--project", str(project), "--check-login", *extra])
    assert result.exit_code == 0, result.output
    assert f"{label}｜AA2 专用登录：尚未绑定" in result.output
    assert "无法验证" in result.output
    assert ("Codex" if label == "AGY" else "AGY") not in result.output
    assert {file.name: file.read_bytes() for file in (project / ".aa2").iterdir()} == before


def test_bad_provider_is_redacted_and_does_not_run(project, monkeypatch):
    monkeypatch.setattr(cli, "Store", no_work)
    name = "not-a-real-provider-redaction-canary"
    result = CliRunner().invoke(cli.app, ["resume", "--project", str(project), "--check-login", "--provider", name])
    assert result.exit_code == 2
    assert "未在项目配置中定义" in result.output
    assert name not in result.output


@pytest.mark.parametrize(("command", "extra"), [
    ("run", ["--requirements", "unused"]),
    ("resume", ["--run", "unused"]),
    ("resume", ["--stop-after", "provider_research"]),
])
def test_check_login_cannot_be_confused_with_start_or_resume(command, extra, project, monkeypatch):
    monkeypatch.setattr(cli, "Store", no_work)
    result = CliRunner().invoke(cli.app, [command, "--project", str(project), "--check-login", *extra])
    assert result.exit_code == 2
    assert "--check-login" in result.output


def test_ordinary_resume_without_isolation_is_unchanged(project, monkeypatch):
    monkeypatch.setattr(cli, "show_startup_login", no_work)
    calls = []

    async def execute(path, **kwargs):
        calls.append((path, kwargs))

    monkeypatch.setattr(cli, "execute", execute)
    result = CliRunner().invoke(cli.app, ["resume", "--project", str(project), "--run", "existing",
                                        "--provider", "codex"])
    assert result.exit_code == 0, result.output
    assert calls == [(project, {"provider":"codex", "run_id":"existing", "stop_after":None})]


def test_file_observation_never_opens_token_and_preserves_unknown(tmp_path, monkeypatch):
    root = tmp_path / "synthetic"
    root.mkdir(mode=0o700)
    file = root / "synthetic-private-marker"
    fd_open = os.open

    def needs_directory_only(path, flags, *args, **kwargs):
        assert flags & os.O_DIRECTORY
        return fd_open(path, flags, *args, **kwargs)

    def observe(directory, filename):
        with monkeypatch.context() as scoped:
            scoped.setattr(os, "open", needs_directory_only)
            scoped.setattr("builtins.open", no_work)
            scoped.setattr(type(root), "open", no_work)
            return observe_dedicated_file(directory, filename)

    assert observe(root, file.name) is LoginState.ABSENT
    assert observe(root / "missing", file.name) is LoginState.UNKNOWN
    file.write_text("synthetic-placeholder-not-a-credential")
    file.chmod(0o600)
    assert observe(root, file.name) is LoginState.PRESENT_UNVALIDATED
    file.chmod(0o644)
    assert observe(root, file.name) is LoginState.UNKNOWN
    alias = root / "alias"
    alias.symlink_to(file)
    assert observe(root, alias.name) is LoginState.UNKNOWN
    assert observe(root, "../synthetic-private-marker") is LoginState.UNKNOWN


def test_status_words_do_not_equate_existence_with_authentication():
    assert "未发现" in StartupLoginStatus("codex", LoginState.ABSENT).message()
    assert "未验证登录或网络" in StartupLoginStatus("codex", LoginState.PRESENT_UNVALIDATED).message()
    assert "不意味着需要重新登录" in StartupLoginStatus("codex", LoginState.UNKNOWN).message()
    assert "private-marker" not in StartupLoginStatus("private-marker", LoginState.UNKNOWN).message()
