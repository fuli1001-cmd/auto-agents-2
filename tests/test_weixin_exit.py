import asyncio
import subprocess

import pytest
from typer.testing import CliRunner

from auto_agents_2 import cli, hermes_bridge
from auto_agents_2.errors import ConfigurationError
from auto_agents_2.faults import InternalWorkflowError


def invoke(monkeypatch, project, command, error):
    async def workflow(*args, **kwargs):
        if error is not None:
            raise error
    monkeypatch.setattr(cli, "run_session" if command == "run" else "execute", workflow)
    return CliRunner().invoke(cli.app, [command, "--project", str(project)])


@pytest.fixture
def calls(tmp_path, monkeypatch):
    binding = tmp_path / "binding"
    binding.write_text("operator@example.test")
    monkeypatch.setenv("AA2_HERMES_HOST_FILE", str(binding))
    sent = []
    monkeypatch.setattr(hermes_bridge, "exchange", lambda *args: sent.append(args))
    return sent


@pytest.mark.parametrize("command", ["run", "resume"])
@pytest.mark.parametrize("error", [
    InternalWorkflowError("incident_0123456789abcdef", "<EXAMPLE_PRIVATE_DETAIL>", saved=False),
    RuntimeError("<EXAMPLE_PRIVATE_DETAIL>"),
    cli.ProgressDisplayError("<EXAMPLE_PRIVATE_DETAIL>"),
])
def test_abnormal_exit_sends_one_notice_and_preserves_exit(tmp_path, monkeypatch, calls, command, error):
    project = tmp_path / "example-project"
    result = invoke(monkeypatch, project, command, error)
    if isinstance(error, RuntimeError):
        assert result.exit_code == 1 and result.exception is error
    else:
        assert result.exit_code == 2
    (host, op, project_id, text, key), = calls
    assert (host, op, project_id) == ("operator@example.test", "notify", hermes_bridge.project_identity(project))
    assert "example-project · 程序异常退出" in text and "<EXAMPLE_PRIVATE_DETAIL>" not in text
    assert (error.incident in text and error.code in text if isinstance(error, InternalWorkflowError)
            else type(error).__name__ in text)
    assert len(key) == 64 and not project.exists()


@pytest.mark.parametrize("error", [None, KeyboardInterrupt(), asyncio.CancelledError(), ConfigurationError("fixture")])
def test_expected_outcomes_do_not_send(tmp_path, monkeypatch, calls, error):
    result = invoke(monkeypatch, tmp_path, "run", error)
    assert result.exit_code == (2 if isinstance(error, ConfigurationError) else 0)
    assert not calls


def test_delivery_timeout_and_missing_binding_preserve_original_crash(tmp_path, monkeypatch, calls):
    def timeout(*args):
        raise subprocess.TimeoutExpired("ssh", 48)
    monkeypatch.setattr(hermes_bridge, "exchange", timeout)
    error = RuntimeError("fixture")
    failed = invoke(monkeypatch, tmp_path, "resume", error)
    assert failed.exception is error and "微信通知发送失败" in failed.output
    monkeypatch.setenv("AA2_HERMES_HOST_FILE", str(tmp_path / "absent"))
    unbound = invoke(monkeypatch, tmp_path, "resume", error)
    assert unbound.exception is error and "微信" not in unbound.output
