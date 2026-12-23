import asyncio
import json
import sys
from io import StringIO

import pytest
from rich.console import Console
from test_runtime import configured

from auto_agents_2 import cli
from auto_agents_2.display import ProgressDisplay, agent_label
from auto_agents_2.models import ReviewResult
from auto_agents_2.providers import ProviderRouter, diagnostic_summary
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.transports import CodexTransport
from auto_agents_2.util import write_json


def event(kind, when, **data):
    return {"kind": kind, "time": when, "data": data}


def test_design_proposal_is_distinct_from_prototype_authoring():
    stage = {"stage": "prototype"}
    for suffix in ("workspace/1", "correction/workspace/1"):
        op = "ui_design/study/run/draft/direction/" + suffix
        assert agent_label({**stage, "operation": op}).startswith("拟定界面设计方案｜")
    assert agent_label({**stage, "operation": "prototype/workspace/1"}).startswith("生成界面原型｜")


def test_live_steps_keep_history_and_isolate_parallel_output(monkeypatch):
    frames = []

    class Live:
        def __init__(self, value, **kwargs):
            self.value = value

        def start(self, **kwargs):
            self.update(self.value)

        def stop(self):
            pass

        def update(self, value, **kwargs):
            frames.append([v.plain for v in value.renderables])

    monkeypatch.setattr("auto_agents_2.display.Live", Live)
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), True)
    display.event(event("activity.started", 100, activity="a", label="原型检查", total=3))
    display.event(event("activity.started", 101, activity="b", label="独立审查"))
    display.event(event("activity.output", 105, activity="a", last_output=105))
    display.event(event("activity.progress", 106, activity="a", done=1, total=3))
    for now in range(110, 120):
        display.refresh(now)
    assert output.getvalue() == ""  # No appended heartbeat lines.
    assert "最近输出 14 秒前" in frames[-1][0] and "进度 1/3" in frames[-1][0]
    assert "尚未收到输出" in frames[-1][1]
    display.event(event("activity.finished", 120, activity="a", outcome="success"))
    display.refresh(121)
    assert "原型检查｜完成｜耗时 20 秒" in output.getvalue()
    assert len(frames[-1]) == 1 and "独立审查" in frames[-1][0]
    display.event(event("activity.output", 122, activity="a", last_output=122))  # Late event ignored.
    display.refresh(450)
    assert "长时间无输出，状态待确认" in frames[-1][0]
    display.event(event("activity.finished", 451, activity="b", outcome="error"))
    display.close()
    assert output.getvalue().count("原型检查") == 1
    assert output.getvalue().count("独立审查") == 1
    assert "最近输出" not in output.getvalue()


def test_product_review_shows_resolution_and_remaining_work_separately():
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), False)
    display.event(event("clarify.contract_resumed", 101, previously_blocked_passed=5, count=3,
                        mode="retarget", stopped=False))
    display.event(event("clarify.contract_rejected", 102, count=3, mode="stalled", stopped=True))
    display.close()
    text = output.getvalue()
    assert "解决了上轮 5 条意见" in text and "本轮有 3 条阻断意见" in text
    assert "继续修订新发现的遗漏" in text and "已保存审查记录" in text
    assert "需核对具体预期" not in text


def test_global_review_distinguishes_local_changes_from_remaining_required_checks():
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), False)
    display.event(event("clarify.review_scope", 101, inherited=36, total=18, changed=4, affected=7,
                        global_recheck=7, eligible=0))
    display.close()
    assert "4 项改动和 7 项关联要求" in output.getvalue()
    assert "其余 7 项也须重新审查" in output.getvalue()


def test_plain_output_only_records_step_transitions():
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), False)
    display.event(event("activity.started", 100, activity="a", label="执行测试", total=2))
    before = output.getvalue()
    for now in range(101, 110):
        display.event(event("activity.output", now, activity="a", last_output=now))
        display.refresh(now)
    assert output.getvalue() == before
    display.event(event("activity.finished", 110, activity="a", outcome="success"))
    assert "执行测试｜完成｜耗时 10 秒" in output.getvalue()
    assert "最近输出" not in output.getvalue()


async def test_renderer_flushes_history_before_prompt_and_stops_writing_while_editing(tmp_path, monkeypatch):
    from auto_agents_2.store import Store
    store = Store(tmp_path)
    output = StringIO()
    monkeypatch.setattr(cli, "console", Console(file=output, width=200))
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: False)
    store.event(None, "activity.started", {"activity": "a", "label": "原型检查"})
    store.event(None, "activity.finished", {"activity": "a", "outcome": "success"})
    stop, paused, ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
    paused.set()
    display = asyncio.create_task(cli.render(store, stop, paused, 0, ready))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        assert "完成" in output.getvalue()
        before = output.getvalue()
        store.event(None, "activity.started", {"activity": "b", "label": "并行任务"})
        await asyncio.sleep(1.1)
        assert output.getvalue() == before
    finally:
        stop.set()
        await display


@pytest.mark.parametrize("interrupt", [False, True])
async def test_provider_stream_observation_and_interrupt_cleanup(tmp_path, interrupt):
    config, store = configured(tmp_path)
    native = tmp_path / "native"
    native.mkdir()
    binary = tmp_path / "fixture"
    binary.write_text(f"#!{sys.executable}\n" + '''import sys,json,time
sys.stdin.read()
sys.stdout.write('{"type":"thread.started",')
sys.stdout.flush()
time.sleep(1.3)
print('"thread_id":"fixture"}',flush=True)
sys.stderr.write('API_KEY=never-log-this\\n')
sys.stderr.write('internal worker timed out; timeout=5\\n')
sys.stderr.flush()
time.sleep(0.1)
result={"approved":True,"summary":"done","findings":[]}
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":json.dumps(result)}}),flush=True)
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}),flush=True)
''')
    binary.chmod(0o755)
    body = config.load().model_dump(mode="json")
    body["providers"] = {"codex": body["providers"]["codex"]}
    body["active_provider"] = "codex"
    body["providers"]["codex"]["binary"] = str(binary)
    write_json(config.path, body)
    adapter = CodexTransport()
    adapter.native_home = lambda _: native
    rid = store.admit("test", {})["id"]
    router = ProviderRouter(config, store, SandboxRunner(store.root, _test_unconfined=True), transports={"codex": adapter})
    task = asyncio.create_task(router.invoke("review", {}, ReviewResult, tmp_path, rid, "review"))
    try:
        async with asyncio.timeout(3):
            while not any(e["kind"] == "agent.output" for e in store.events(rid)):
                await asyncio.sleep(0.01)
        assert not task.done()  # Partial output is observed before its newline.
        if interrupt:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await asyncio.wait_for(task, 5)).approved
        events = store.events(rid)
        assert "never-log-this" not in json.dumps(events)
        assert "provider 报告等待超时" not in json.dumps(events, ensure_ascii=False)
        finished = next(e["data"] for e in events if e["kind"] == "agent.finished")
        assert finished["outcome"] == ("interrupted" if interrupt else "success")
        assert finished["last_output"]
        assert not finished["diagnostic"]
        assert not list((store.root / "processes").glob("*.json"))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_timeout_keyword_is_not_a_provider_timeout_verdict():
    assert diagnostic_summary("internal worker timed out; timeout=5") == "provider 诊断输出"


@pytest.mark.parametrize("diagnostic, reason", [
    ("provider 连接异常", "与模型服务的连接出现问题"),
    ("workspace routing discovery timed out", "Codex 工作区路由发现超时"),
    ("workspace routing discovery failed", "Codex 工作区路由发现失败"),
    ("EXAMPLE_PRIVATE_DETAIL", "具体原因尚未确认"),
])
def test_provider_switch_and_failure_message(diagnostic, reason):
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), False)
    display.event(event("provider.changed", 99, to="alternate"))
    display.event(event("agent.started", 100, stage="review"))
    display.event(event("agent.finished", 101, outcome="error", diagnostic=diagnostic))
    rendered = output.getvalue()
    assert "当前 provider：alternate" in rendered
    assert any("失败" in line and reason in line for line in rendered.splitlines())
    assert diagnostic not in rendered



@pytest.mark.parametrize("tty", [False, True])
def test_workflow_explains_returns_and_failed_observations_without_printing_payloads(tty):
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), tty)
    display.event(event("replan.completed", 100, stage="provider_research", diagnostic="research_source"))
    display.event(event("replan.completed", 101, stage="plan", reason="diagnostic-secret"))
    display.event(event("replan.completed", 102, stage="prototype", diagnostic="prototype_review_defect"))
    for activity, outcome, diagnostic in (
        ("one", "unpassed", "prototype_ambiguous_action"),
        ("two", "error", "browser_capture"),
    ):
        display.event(event("activity.started", 103, activity=activity, label="原型浏览器检查"))
        display.event(event("activity.finished", 104, activity=activity, outcome=outcome, diagnostic=diagnostic))
    display.event(event("agent.retrying", 105, diagnostic="invalid_structured_response", delay=2))
    rendered = output.getvalue()
    assert "返回「外部服务研究」继续修订｜部分资料无法核实" in rendered
    assert "返回「任务规划」继续修订｜当前任务安排需要补充或调整" in rendered
    assert "返回「生成界面原型」继续修订｜独立审查发现有页面或交互不符合要求" in rendered
    assert "检查未通过｜耗时 1 秒｜一个检查动作同时找到了多个页面元素" in rendered
    assert "失败｜耗时 1 秒｜未能保存完整的页面截图" in rendered
    assert "收到的模型回复无法使用，2 秒后自动重试" in rendered
    assert "diagnostic-secret" not in rendered
