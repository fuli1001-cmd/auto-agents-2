import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from auto_agents_2.hermes_bridge import handle_reply, question_view, valid_host
from auto_agents_2.store import Store

PLUGIN = Path(__file__).resolve().parents[1] / "integrations/hermes/aa2-weixin"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("test_aa2_hermes_plugin", PLUGIN / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    monkeypatch.setattr(plugin, "owner", lambda: "fixture-owner")
    return plugin


def pending(relay, tmp_path, name="one", options=True):
    store = Store(tmp_path / name)
    rid = store.admit("fixture", {})["id"]
    interaction = {"kind": "choice", "options": [{"key": "1", "label": "CSV", "value": "csv"}]} if options else {}
    q = store.request(rid, "format", "选择导出格式", "version", interaction)
    store.update(rid, status="WAITING_USER")
    q = question_view(q)
    state = dict(version=1, run=rid, session="example", project=name, questions=[q], status="WAITING_USER", stage="clarify")
    ident = hashlib.sha256(name.encode()).hexdigest()[:32]
    sync(ident, state)
    directory = relay.root() / ident
    (directory / ("sent-" + q["binding"])).touch()
    return store, state, directory


def sync(ident, state):
    proc = subprocess.run([PLUGIN / "exchange", "sync", ident], input=json.dumps(state), text=True,
                          capture_output=True, check=True)
    return json.loads(proc.stdout)


def inbound(relay, body, mid, **changes):
    source = {"chat_type": "dm", "chat_id": "fixture-owner", "user_id": "fixture-owner", **changes}
    return relay.incoming("weixin", source, mid, body)


def test_single_choice_round_trip_and_ack_loss(relay, tmp_path):
    store, state, directory = pending(relay, tmp_path)
    assert inbound(relay, "1", "m1") == {"action": "handled", "reply": None}
    assert inbound(relay, "1", "m1") == {"action": "handled", "reply": None}
    req, = sync(directory.name, state)
    assert handle_reply(store, state["run"], req) == "已保存"
    assert handle_reply(store, state["run"], req) == "已保存"
    assert store.question(req["question"])["answer"] == "1"
    assert sum(e["kind"] == "question.answered" for e in store.events(state["run"])) == 1


def test_competing_local_answer_and_stale_version(relay, tmp_path):
    store, state, directory = pending(relay, tmp_path)
    q = state["questions"][0]
    inbound(relay, "CSV", "m1")
    req, = sync(directory.name, state)
    assert "未提交" in handle_reply(store, state["run"], {**req, "artifact": "old"})
    store.answer(q["id"], "1", "version")
    assert "未提交" in handle_reply(store, state["run"], req)
    assert store.get(state["run"], "weixin/answer/" + req["event"]) is None


def test_multiple_projects_and_chat(relay, tmp_path):
    _, state, one = pending(relay, tmp_path)
    _, _, two = pending(relay, tmp_path, "two")
    assert inbound(relay, "为什么天空是蓝色的？", "m0") is None
    assert "哪道题" in inbound(relay, "1", "m1")["reply"]
    assert not list(one.glob("in-*")) and not list(two.glob("in-*"))
    q = state["questions"][0]
    inbound(relay, "Q" + q["code"], "m2")
    req, = sync(one.name, state)
    assert req["question"] == q["id"] and req["answer"] == "1"


def test_expired_quote_and_unauthorized_sources(relay, tmp_path):
    _, state, directory = pending(relay, tmp_path)
    assert inbound(relay, "1", "m1", user_id="someone-else") is None
    assert inbound(relay, "1", "m1", chat_type="group") is None
    assert "失效" in inbound(relay, "[引用: aa2 · one · Q0123456789]\n1", "m1")["reply"]
    old = time.time() - 200
    os.utime(directory / "state", (old, old))
    assert inbound(relay, "1", "m2") is None
    assert not list(directory.glob("in-*"))
    assert valid_host("user@example.test") and not valid_host("-oProxyCommand=untrusted")


def test_free_text_question_confirmation_and_quote(relay, tmp_path, monkeypatch):
    _, state, directory = pending(relay, tmp_path, options=False)
    assert inbound(relay, "这两种有什么区别？", "m1") is None
    assert not list(directory.glob("in-*"))
    inbound(relay, "深蓝色，保留表头", "m2")
    monkeypatch.setattr(relay, "bound_dm", lambda: True)
    event = hashlib.sha256(b"m2").hexdigest()
    code = state["questions"][0]["code"]
    assert "回复确认" in relay.interpret({"intent": "clarify", "event": event, "question": code})
    inbound(relay, "确认", "m3")
    req, = sync(directory.name, state)
    assert req["answer"] == "深蓝色，保留表头"


def test_topic_conflict_uses_other_consumers_escape(relay, tmp_path):
    _, state, directory = pending(relay, tmp_path)
    topics = tmp_path / ".hermes/discussion-router"
    topics.mkdir()
    with sqlite3.connect(topics / "wechat-discussions.sqlite3") as db:
        db.executescript("CREATE TABLE topics(id, closed, expires); CREATE TABLE topic_modes(topic, phase);"
                         "INSERT INTO topics VALUES (1, 0, 9999999999); INSERT INTO topic_modes VALUES (1, 'active');")
    assert inbound(relay, "1", "m1") is None
    assert not list(directory.glob("in-*"))
    code = state["questions"][0]["code"]
    assert inbound(relay, f"普通聊天：Q{code} 1", "m2") == {"action": "handled", "reply": None}


def test_changed_question_requires_confirmation_and_old_quote_fails(relay, tmp_path):
    store, state, directory = pending(relay, tmp_path)
    q = store.request(state["run"], "format", "选择另一种格式", "next-version",
                      {"kind": "choice", "options": [{"key": "1", "label": "CSV", "value": "csv"}]})
    current = question_view(q)
    new_state = dict(state, questions=[current])
    sync(directory.name, new_state)
    (directory / ("sent-" + current["binding"])).touch()
    assert "旧问题" in inbound(relay, "1", "m1")["reply"]
    assert not list(directory.glob("in-*"))
    inbound(relay, "确认", "m2")
    req, = sync(directory.name, new_state)
    assert handle_reply(store, state["run"], req) == "已保存"


def test_delivery_failure_and_retry_use_text_only(relay, tmp_path):
    _, _, directory = pending(relay, tmp_path)
    exe = Path.home() / ".local/bin/hermes"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\ncat > \"$HOME/sent\"\nexit 1\n")
    exe.chmod(0o700)
    args = [PLUGIN / "exchange", "notify", directory.name, "a" * 64]
    def deliver():
        return subprocess.run(args, text=True, input="MEDIA:/example\n", capture_output=True)
    assert deliver().returncode != 0
    assert not (directory / ("sent-" + "a" * 64)).exists()
    exe.write_text("#!/bin/sh\ncat > \"$HOME/sent\"\n")
    assert deliver().returncode == 0
    assert (Path.home() / "sent").read_text() == "MEDIA:/example\n"
    exe.write_text("#!/bin/sh\nexit 1\n")
    assert deliver().returncode == 0


async def test_worker_loss_isolated_and_parent_shutdown(tmp_path, monkeypatch):
    import asyncio
    import signal
    import sys

    from auto_agents_2.hermes_bridge import supervise

    binding = tmp_path / "binding"
    binding.write_text("example.test")
    monkeypatch.setenv("AA2_HERMES_HOST_FILE", str(binding))
    store = Store(tmp_path)
    run = store.admit("fixture", {})["id"]
    children = []
    launch = asyncio.create_subprocess_exec
    async def offline_child(*unused, **kwargs):
        proc = await launch(sys.executable, "-c", "import sys; sys.stdin.read()", **kwargs)
        children.append(proc)
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", offline_child)
    task = asyncio.create_task(supervise(tmp_path, run))
    try:
        async with asyncio.timeout(10):
            while not children:
                await asyncio.sleep(.02)
            children[0].send_signal(signal.SIGKILL)
            while len(children) < 2:
                await asyncio.sleep(.05)
        q = store.request(run, "local", "local question")
        store.answer(q["id"], "local reply")
        assert store.question(q["id"])["answer"] == "local reply"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert children[-1].returncode == 0


def test_hermes_can_only_route_the_bound_original_utterance(relay, tmp_path, monkeypatch):
    store, state, directory = pending(relay, tmp_path, options=False)
    assert inbound(relay, "一家人共用，保留多账号", "m1") is None
    event = hashlib.sha256(b"m1").hexdigest()
    args = {"intent": "answer", "event": event, "question": state["questions"][0]["code"]}
    monkeypatch.setattr(relay, "bound_dm", lambda: False)
    assert "仅限" in relay.interpret(args)
    monkeypatch.setattr(relay, "bound_dm", lambda: True)
    assert "变化" in relay.interpret(dict(args, event="stale"))
    assert "已转交" in relay.interpret(dict(args, answer="模型生成的另一条答案"))
    req, = sync(directory.name, state)
    assert req["answer"] == "一家人共用，保留多账号"
    assert handle_reply(store, state["run"], req) == "已保存"
    assert "没有" in relay.interpret(args)


def test_weixin_context_rejection_waits_for_new_owner_message(relay, tmp_path):
    _, _, directory = pending(relay, tmp_path)
    exe = Path.home() / ".local/bin/hermes"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\ncat >/dev/null\necho 'ret=-2 prepare failed' >&2\nexit 1\n")
    exe.chmod(0o700)
    args = [PLUGIN / "exchange", "notify", directory.name, "b" * 64]
    def send():
        return subprocess.run(args, input="example", text=True, capture_output=True).returncode
    assert send() == 1
    exe.write_text("#!/bin/sh\ncat >/dev/null\n")
    assert send() == 75
    inbound(relay, "在吗", "wake", user_id="other")
    assert send() == 75
    inbound(relay, "在吗", "wake")
    assert send() == 0


def test_weixin_displays_terminal_recovery_wording_with_original_binding():
    from auto_agents_2.interaction import question_binding, question_for_display

    for raw in ("当前操作未通过路径、权限或候选完整性核对；保留未应用提案及现场。",
                "当前故障：\n原恢复请求：Source-bound correction fixture\n允许范围：范围\n先执行：provider_research\n恢复需要人工决定："):
        interaction = {"kind": "choice", "options": [
            {"key": "y", "value": "continue", "label": "已处理，重新核对"},
            {"key": "n", "value": "pause", "label": "暂停，稍后续跑"}]}
        q = dict(run_id="run", id="id", key="recovery", artifact_hash="version", prompt=raw, interaction=interaction)
        binding = question_binding(q)
        prompt, choices = question_for_display(raw, interaction)
        view = question_view(q)
        assert view["prompt"] == prompt != raw
        assert view["options"] == [{"key": o["key"], "label": o["label"]} for o in choices["options"]]
        assert view["binding"] == binding == question_binding(q)


@pytest.mark.parametrize("length", [2000, 2001])
async def test_single_delivery_even_for_multiline_or_oversized_notices(relay, length):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    text = "aa2 · example · Q0123456789\n说明\nMEDIA:/example.png\ny. 重新核对\nn. 暂停\n".ljust(length, "字")
    documents = []
    async def document(peer, filename):
        assert peer == "fixture-owner"
        documents.append(Path(filename).read_text(encoding="utf-8"))
        return SimpleNamespace(success=True)
    adapter = SimpleNamespace(MAX_MESSAGE_LENGTH=2000, _token_store=Mock(), _account_id="account",
                              _send_text_chunk=AsyncMock(), send_document=document)
    await relay.send_notice(adapter, "fixture-owner", text)
    if length == 2000:
        adapter._send_text_chunk.assert_awaited_once()
        assert adapter._send_text_chunk.await_args.kwargs["chunk"] == text
        assert not documents
    else:
        adapter._send_text_chunk.assert_not_awaited()
        assert documents == [text]


async def test_gateway_status_and_ambiguity_each_send_one_reply(relay, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    pending(relay, tmp_path)
    pending(relay, tmp_path, "two")
    send = AsyncMock()
    monkeypatch.setattr(relay, "deliver_notice", send)
    for mid, text in [("m1", "进度"), ("m2", "1")]:
        result = await relay.gateway_incoming(platform="weixin", source={
            "chat_type": "dm", "chat_id": "fixture-owner", "user_id": "fixture-owner"},
            message_id=mid, text=text)
        assert result == {"action": "handled", "reply": None}
        send.assert_awaited_once()
        assert "one" in send.await_args.args[0] and "two" in send.await_args.args[0]
        send.reset_mock()


def test_bridge_posts_whole_terminal_question_and_only_one_final_receipt(tmp_path, monkeypatch):
    from auto_agents_2 import hermes_bridge
    from auto_agents_2.interaction import external_retry_choices
    from auto_agents_2.recovery_notices import interruption

    store = Store(tmp_path)
    rid = store.admit("fixture", {})["id"]
    options = [{"key": key, "value": key, "label": label} for key, label in
               [("y", "已处理，重新核对"), ("n", "暂停，稍后续跑")]]
    legacy = store.request(rid, "recovery", "当前操作未通过路径、权限或候选完整性核对；保留现场。",
                           "old", {"kind": "choice", "options": options})
    prompt = interruption("外部资料服务", "provider_research", "HTTP 503", "重新获取同一份资料")
    q = store.request(rid, "prerequisite/source/0", prompt, "version", external_retry_choices())
    store.update(rid, status="WAITING_USER")
    view = question_view(q)
    body = {"event": "b" * 64, "run": rid, "binding": view["binding"], "question": q["id"],
            "artifact": "version", "answer": "n"}
    inbox = iter([[], [body]])
    sent = []
    def exchange(host, op, project_id, data="", key=None):
        if op == "sync":
            assert json.loads(data)["questions"] == [view]
            return json.dumps(next(inbox))
        if op in {"notify", "result"}:
            sent.append((op, data))
    monkeypatch.setattr(hermes_bridge, "exchange", exchange)
    monkeypatch.setattr(hermes_bridge.select, "select", lambda *args: ([1] if len(sent) == 2 else [], [], []))
    hermes_bridge.bridge(tmp_path, rid, "fixture")
    header = f"aa2 · {tmp_path.name} · Q{view['code']}"
    assert sent == [
        ("notify", header + "\n" + prompt + "\ny. 重试本次请求\nn. 保存进度，暂时退出\n请选择 [y/n]："),
        ("result", header + " · 已保存"),
    ]
    assert store.question(legacy["id"])["answer"] is None
