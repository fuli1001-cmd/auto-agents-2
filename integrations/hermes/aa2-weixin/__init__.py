"""Hermes v0.23 extension for the already paired owner's private Weixin chat."""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

LEASE = 90
CODE = r"Q([a-f0-9]{10})"
NOTICE = r"aa2 · [^\n]+ · " + CODE
STATUS = {"进度", "状态", "aa2 状态", "aa2 进度", "整体运行到什么阶段来了", "运行到什么阶段了", "有哪些待答题"}


def root():
    return Path.home() / ".hermes/aa2-weixin"


def owner():
    from agent.secret_scope import get_secret
    return get_secret("WEIXIN_HOME_CHANNEL", "") or ""


def atomic_json(path, data):
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf8", delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


@contextmanager
def locked(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def states():
    live = []
    for file in sorted(root().glob("*/state")):
        try:
            with file.open() as stream:
                if time.time() - os.fstat(stream.fileno()).st_mtime <= LEASE:
                    live.append((file.parent, json.load(stream)))
        except FileNotFoundError:
            continue
    return live


def offered(live):
    return [(directory, state, q) for directory, state in live for q in state["questions"]
            if (directory / ("sent-" + q["binding"])).exists()]


def describe(live, details=False):
    lines = []
    for _, state in live:
        lines.append(f"{state['project']} · {state['stage']} · {state['status']}")
        for q in state["questions"]:
            lines.append(f"Q{q['code']}  {q['prompt']}")
            if details:
                lines.extend(f"{o['key']}  {o['label']}" for o in q["options"])
    return "\n".join(lines) or "当前没有已连接的 aa2 项目。"


def handled(reply):
    return {"action": "handled", "reply": reply}


def submit(item, event, answer):
    directory, state, q = item
    data = dict(event=event, run=state["run"], binding=q["binding"], question=q["id"],
                artifact=q["artifact"], answer=answer)
    with locked(directory):
        target = directory / ("in-" + event)
        if not (directory / ("sent-" + event)).exists() and not target.exists():
            atomic_json(target, data)
    return handled("已转交 aa2，稍后回报保存结果。")


def route(text, message_id):
    """Serialize inbound message identity, clarification and replay across plugin restarts."""
    event = hashlib.sha256(message_id.encode()).hexdigest()
    with locked(root()):
        marker = root() / ("msg-" + event)
        if marker.exists():
            result = json.loads(marker.read_text())
            # Finish an interrupted enqueue with its original binding.
            if result.get("enqueue"):
                return submit(item=unpack(result["enqueue"]), event=event,
                              answer=result["answer"])
            return result.get("reply")
        live = states()
        items = offered(live)
        if not live:
            return handled(describe(live)) if text.strip().rstrip("？?") in STATUS else None
        result = resolve(text.strip(), live, items, event)
        atomic_json(marker, result)
        if result.get("enqueue"):
            return submit(unpack(result["enqueue"]), event, result["answer"])
        return result.get("reply")


def unpack(record):
    return root() / record["project_id"], {"run": record["run"]}, record["q"]


def resolve(text, live, items, event):
    draft = root() / "clarification"
    previous = (json.loads(draft.read_text()) if draft.exists()
                and time.time() - draft.stat().st_mtime < 1800 else {})
    code = None
    selected = re.fullmatch(CODE + r"[：:\s]+(.+)", text, re.I | re.S)
    quoted = re.fullmatch(r"\[引用: (.+)\]\n(.+)", text, re.S)
    if quoted:
        found = re.search(NOTICE, quoted[1])
        if not found:
            return {}
        code, text = found[1], quoted[2].strip()
    elif selected:
        code, text = selected[1].lower(), selected[2].strip()
    elif previous and (re.fullmatch(CODE, text, re.I) or text in {"确认", "确认提交"}):
        code = text[1:].lower() if text.lower().startswith("q") else previous.get("code")
        if not code or code not in previous["codes"]:
            return {"reply": handled("请用上条消息列出的问题短码选择题目。")}
        text = previous["answer"]
    if draft.exists():
        draft.unlink()
    if text.rstrip("？?") in STATUS:
        return {"reply": handled(describe(live, True))}
    candidates = [item for item in items if not code or item[2]["code"] == code]
    if code and len(candidates) != 1:
        return {"reply": handled("该题已失效或无法唯一定位，请查看 aa2 进度。")}
    if not candidates:
        return {}
    if re.search(r"[？?]|^(?:请问|为什么|怎么|请解释|解释一下|能否|是否|有什么区别)", text):
        return {}
    choice = []
    for item in candidates:
        for option in item[2]["options"]:
            if text in {option["key"], option["label"]}:
                choice.append((item, option["key"]))
    explicit = re.match(r"^(?:我的回答是|我的答案是|回答[：:]|我选择|我选|我决定|就用|那就用|用(?=\s*(?:CSV|Excel|PDF|JSON)\b))(.+)", text, re.S)
    if explicit and not choice:
        value = explicit[1].strip()
        choice = [(item, o["key"]) for item in candidates for o in item[2]["options"]
                  if value in {o["key"], o["label"]}]
    confirmed = bool(previous and text == previous.get("answer") and code in previous.get("codes", []))
    recent_change = any((d / "retired").exists() and time.time() - (d / "retired").stat().st_mtime < LEASE
                        for d, _, _ in candidates)
    if len(choice) == 1 and recent_change and not code:
        item, _ = choice[0]
        q = item[2]
        atomic_json(draft, {"code": q["code"], "codes": [q["code"]], "answer": text})
        return {"reply": handled(f"刚有旧问题结束。你是要回答 Q{q['code']}「{q['prompt']}」吗？回复确认即可。")}
    if len(choice) == 1:
        item, answer = choice[0]
    elif len(candidates) == 1 and not candidates[0][2]["options"] and (explicit or confirmed or selected):
        item, answer = candidates[0], text
    elif len(choice) > 1 or (explicit and len(candidates) > 1):
        codes = [i[2]["code"] for i in candidates]
        atomic_json(draft, {"codes": codes, "answer": text})
        listing = "\n".join(f"{s['project']} · Q{q['code']} · {q['prompt']}" for _, s, q in candidates)
        return {"reply": handled("这条回答对应哪道题？回复该短码即可。\n" + listing)}
    else:
        # Pass questions and ordinary conversation to Hermes. Keep the exact utterance
        # as a possible answer, never let model-generated text become a user's answer.
        codes = [i[2]["code"] for i in candidates if not i[2]["options"]]
        if codes:
            atomic_json(draft, {"code": codes[0] if len(codes) == 1 else None,
                                "codes": codes, "answer": text, "event": event})
        return {}
    directory, state, q = item
    frozen = {key: q[key] for key in ("binding", "id", "artifact")}
    return {"enqueue": {"project_id": directory.name, "run": state["run"], "q": frozen}, "answer": answer}


def other_discussion_active():
    """The existing dot-discussion consumer claims every bare DM while a topic is open."""
    database = Path.home() / ".hermes/discussion-router/wechat-discussions.sqlite3"
    if not database.exists():
        return False
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            return bool(db.execute("""SELECT 1 FROM topic_modes m JOIN topics t ON t.id=m.topic
                WHERE t.closed=0 AND t.expires>? AND m.phase IN ('sending','direct','active','confirm')
                LIMIT 1""", (time.time(),)).fetchone())
    except sqlite3.Error:
        return True


def incoming(platform, source, message_id, text, **kwargs):
    if platform != "weixin":
        return None
    peer = owner()
    if (platform == "weixin" and peer and source.get("chat_type") == "dm" and source.get("chat_id") == peer
            and source.get("user_id") == peer and message_id):
        explicit_lane = re.match(r"普通聊天[：:]\s*(Q[a-f0-9]{10}\b.*)", text, re.S | re.I)
        if explicit_lane:
            text = explicit_lane[1]
        elif other_discussion_active() or text.startswith(("普通聊天：", "普通聊天:", "议题 ")):
            return None
        return route(text, str(message_id))


def context(platform="", sender_id="", user_message="", **kwargs):
    from gateway.session_context import get_session_env
    if (platform != "weixin" or not sender_id or sender_id != owner()
            or get_session_env("HERMES_SESSION_CHAT_TYPE") != "dm"
            or get_session_env("HERMES_SESSION_CHAT_ID") != sender_id):
        return None
    live = states()
    if not live:
        return None
    guide = ("下文是 aa2 只读状态。回答进度和选项追问时使用，闲聊正常回答。"
             "只有 aa2 回执可报告已保存。不要调用终端或写文件代用户答题。")
    draft = root() / "clarification"
    if draft.exists():
        prior = json.loads(draft.read_text())
        if prior.get("answer") == user_message:
            guide += "如果本条确实像答案或意图不清，可请用户回复确认或对应的Q短码，提交上条原话。"
    return {"context": guide + "\n" + describe(live, True)}


def register(ctx):
    from hermes_constants import get_hermes_home
    if get_hermes_home().resolve() != Path.home() / ".hermes":
        return
    ctx.register_hook("post_gateway_admission", incoming)
    ctx.register_hook("pre_llm_call", context)
