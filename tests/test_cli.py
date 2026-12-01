import asyncio
from io import StringIO

import pytest
from rich.console import Console

from auto_agents_2 import cli
from auto_agents_2.display import ProgressDisplay
from auto_agents_2.store import Store
from auto_agents_2.transports import CodexTransport


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize("settings, expected", [
    ({"model": "custom-model", "effort": "high"}, "custom-model high"),
    ({"model": "", "effort": ""}, "CLI 默认（未知）"),
    ({"model": "old-model"}, "old-model 推理未知"),
])
async def test_runtime_displays_call_level_and_settings(tmp_path, monkeypatch, tty, settings, expected):
    store = Store(tmp_path)
    store.event(None, "agent.started", {
        "stage": "implement", "provider": "custom-provider", "level": "custom-level", **settings,
    })
    policy_message = "生成及验收阶段的累计实现、诊断和停滞次数仅供决策参考；旧轮数上限不再触发停止。"
    store.event(None, "automation.policy", {"message": policy_message})
    output = StringIO()
    monkeypatch.setattr(cli, "console", Console(file=output, width=200))
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: tty)
    stop = asyncio.Event()

    async def stop_after_render(_):
        stop.set()

    monkeypatch.setattr(cli.asyncio, "sleep", stop_after_render)
    await cli.render(store, stop, asyncio.Event(), 0)
    rendered = output.getvalue()
    assert f"开发实现｜custom-provider｜custom-level｜{expected}" in rendered
    assert policy_message not in rendered


def test_clarification_completion_uses_selected_native_profile_settings(tmp_path):
    profile = tmp_path / "deep.config.toml"
    profile.write_text('model = "gpt-6.2-sol"\nmodel_reasoning_effort = "max"\nsecret = "not_for_the_log"\n')
    effective = {"native_profile": "deep", "model": "", "effort": ""}
    env = {"CODEX_HOME": str(tmp_path)}
    adapter = CodexTransport()
    settings = adapter.display_profile_settings(effective, env)
    assert settings == {"display_model": "gpt-6.2-sol", "display_effort": "max"}
    assert adapter.display_profile_settings({**effective, "effort": "high"}, env) == {
        "display_model": "gpt-6.2-sol"
    }

    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=180), tty=False)
    display.event({"kind": "agent.started", "time": 1000, "data": {
        "stage": "clarify", "provider": "codex", "level": "deep", **effective, **settings,
    }})
    display.event({"kind": "agent.finished", "time": 1132, "data": {"outcome": "success"}})
    assert "需求澄清｜codex｜deep｜gpt-6.2-sol max | 完成｜耗时 132s" in output.getvalue()
    assert "not_for_the_log" not in output.getvalue()


@pytest.mark.parametrize("contents", [None, "bad toml !", 'model = "bad model"\nmodel_reasoning_effort = "bad"'])
def test_profile_display_has_safe_fallback(tmp_path, contents):
    if contents is not None:
        (tmp_path / "deep.config.toml").write_text(contents)
    settings = CodexTransport().display_profile_settings({"native_profile": "deep"}, {"CODEX_HOME": str(tmp_path)})
    assert settings == {}
