"""Optional user-level Hermes binding. The controller never waits for a network reply."""
from __future__ import annotations

import asyncio
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .errors import AA2Error
from .interaction import interactive_question, question_binding, question_for_display, user_text
from .store import Store
from .util import digest


def binding_path():
    return Path(os.environ.get("AA2_HERMES_HOST_FILE", Path.home() / ".config/aa2/hermes-host"))


def valid_host(value):
    return bool(re.fullmatch(r"(?:[A-Za-z0-9_][\w.-]*@)?[A-Za-z0-9][\w.-]*", value, re.ASCII))


async def supervise(project, rid):
    """Own the child in the controller process. Closing stdin also covers parent death."""
    while True:
        try:
            host = binding_path().read_text().strip()
        except FileNotFoundError:
            return
        if not host:
            return
        if not valid_host(host):
            Store(project).event(rid, "weixin.unavailable", {"label": "微信 SSH 绑定无效，可从终端回答"})
            return
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", __name__, str(project), rid, host,
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, env=env, cwd=Path(__file__).resolve().parents[1],
        )
        try:
            await child.wait()
        finally:
            child.stdin.close()
            if child.returncode is None:
                try:
                    await asyncio.wait_for(child.wait(), 2)
                except TimeoutError:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await child.wait()
        await asyncio.sleep(5)


def question_view(q):
    prompt, interaction = question_for_display(q["prompt"], q["interaction"])
    options = [{k: o[k] for k in ("key", "label")} for o in interaction.get("options", [])]
    binding = question_binding(q)
    return {"id": q["id"], "code": binding[:10], "binding": binding, "prompt": user_text(prompt),
            "artifact": q["artifact_hash"], "approval": q["key"] == "prototype-approval", "options": options}


def exchange(host, op, project_id, data="", key=None):
    args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=5", "--", host, "~/.hermes/plugins/aa2-weixin/exchange", op, project_id]
    if key is not None:
        if not re.fullmatch("[a-f0-9]{32}|[a-f0-9]{64}", key):
            raise ValueError("Invalid exchange key")
        args.append(key)
    return subprocess.run(args, input=data, capture_output=True, text=True, check=True, timeout=48).stdout


def project_identity(project):
    return digest([socket.gethostname(), str(project.resolve())])[:32]


def notify_abnormal_exit(project, error_type, *, incident=None):
    """Send once at the CLI boundary, even if the bridge or state store never started."""
    try:
        host = binding_path().read_text().strip()
    except FileNotFoundError:
        return
    if not host:
        return
    if not valid_host(host):
        raise ValueError("Invalid Hermes SSH binding")

    message = f"aa2 · {project.resolve().name} · 程序异常退出\n错误类型：{error_type}"
    if incident:
        message += f"\n故障编号：{incident}"
    message += "\n请查看本次运行的终端输出。"
    key = digest(["abnormal-exit", incident or uuid.uuid4().hex])
    exchange(host, "notify", project_identity(project), message, key)


def handle_reply(store, rid, request):
    """Only a matching transaction receipt can acknowledge a replay."""
    event = request["event"]
    if not re.fullmatch("[0-9a-f]{64}", event):
        raise ValueError("Invalid message ID")
    receipt = {"event": event, "run": request["run"], "binding": request["binding"],
               "answer_hash": digest(request["answer"]), "question": request["question"]}
    key = "weixin/answer/" + event
    if store.get(request["run"], key) == receipt:
        return "已保存"
    if request["run"] != rid:
        return "原迭代已结束"
    question = store.question(request["question"])
    if not question or not interactive_question(question):
        return "未提交，请查看当前问题和有效选项"
    try:
        store.answer(request["question"], request["answer"], request["artifact"], weixin_receipt=receipt)
    except AA2Error:
        return "未提交，请查看当前问题和有效选项"
    return "已保存"


def bridge(project, rid, host):
    store = Store(project)
    project_id = project_identity(project)
    session = uuid.uuid4().hex
    sent = set()
    failures = {}
    offline = False
    try:
        while not select.select([sys.stdin], [], [], 0)[0]:
            try:
                run = store.run(rid)
                questions = ([question_view(q) for q in store.pending(rid) if interactive_question(q)]
                             if run["status"] in {"WAITING_USER", "RUNNING"} else [])
                state = dict(version=1, session=session, project=project.name, run=rid, stage=run["stage"],
                             status=run["status"], questions=questions)
                replies = json.loads(exchange(host, "sync", project_id, json.dumps(state, ensure_ascii=False)))
                for req in replies:
                    result = handle_reply(store, rid, req)
                    exchange(host, "result", project_id, f"aa2 · {project.name} · Q{req['binding'][:10]} · {result}", req["event"])
                for q in questions:
                    key = q["binding"]
                    if key in sent or time.monotonic() < failures.get(key, 0):
                        continue
                    options = "\n".join(f"{o['key']}. {o['label']}" for o in q["options"])
                    notice = f"aa2 · {project.name} · Q{q['code']}\n{q['prompt']}"
                    if options:
                        keys = "/".join(option["key"] for option in q["options"])
                        notice += f"\n{options}\n请选择 [{keys}]："
                    if q["approval"]:
                        notice += f"\n审批版本 {q['artifact']}"
                    try:
                        exchange(host, "notify", project_id, notice, key)
                    except (OSError, subprocess.SubprocessError):
                        failures[key] = time.monotonic() + 30
                        raise
                    sent.add(key)
                still_pending = any(q["binding"] not in sent for q in questions)
                if offline and not still_pending:
                    store.event(rid, "weixin.connected", {})
                    offline = False
            except (OSError, ValueError, subprocess.SubprocessError):
                if not offline:
                    store.event(rid, "weixin.unavailable", {"label": "微信通道暂不可用，可从终端回答"})
                offline = True
            if select.select([sys.stdin], [], [], 3)[0]:
                break
    finally:
        exchange(host, "close", project_id, key=session)


if __name__ == "__main__":
    bridge(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
