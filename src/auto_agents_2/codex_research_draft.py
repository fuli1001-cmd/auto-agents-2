"""Corroborate a single completed file addition, never a missing Codex answer."""
import json
import sqlite3
from contextlib import closing
from urllib.parse import urldefrag

from .codex_review_failure import _open
from .errors import RecoveryStopped
from .faults import StateConflict
from .ordinary_native_runtime import _configured_codex_home, _linux_login
from .util import digest

UNVERIFIED = "无法核实中断调研的唯一会话和草稿写入记录。请保留本机 Codex 会话和候选目录，原调用不会重发。"


def _require(condition):
    if not condition:
        raise StateConflict(UNVERIFIED, phase="provider_research")


def corroborate(work, path, report, links, started, times, output, prompt_hash, session):
    """The old turn stays unresolved. Only its exact, already written bytes can be read."""
    try:
        home = _configured_codex_home(_linux_login()[1])
        with closing(_open(home, "state_5.sqlite")) as state, closing(_open(home, "thread_history_1.sqlite")) as history:
            return _match(state, history, work, path, report, links, started, times, output, prompt_hash, session)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, AttributeError, RecoveryStopped):
        raise StateConflict(UNVERIFIED, phase="provider_research") from None


def _match(state, history, work, path, report, links, started, times, output, prompt_hash, session):
    begin, end = (int(times[k] * 1000) for k in ("agent.spawned", "agent.finished"))
    matches = state.execute(
        "SELECT id,created_at_ms,updated_at_ms,model,reasoning_effort,first_user_message FROM threads "
        "WHERE cwd=? AND source='exec' AND created_at_ms BETWEEN ? AND ? LIMIT 2",
        (str(work), begin, end)).fetchall()
    _require(len(matches) == 1)
    thread, created, updated, model, effort, prompt = matches[0]
    if "draft_evidence" in started:
        _require(started["draft_evidence"] == 1 and session == digest(thread))
    _require(created <= updated <= end and model and effort and digest(prompt) == prompt_hash
             and model == (started.get("model") or started.get("display_model"))
             and effort == (started.get("effort") or started.get("display_effort")))
    turns = history.execute(
        "SELECT turn_id,root_turn_id,status,error_json,started_at,completed_at,first_user_item_id,"
        "final_agent_item_id,rollout_end_byte_offset FROM thread_turns WHERE thread_id=? LIMIT 2",
        (thread,)).fetchall()
    _require(len(turns) == 1)
    turn, root, status, error, start, finish, first, last, offset = turns[0]
    _require(turn == root and first and status == "inProgress" and error is finish is last is offset is None
             and created // 1000 <= start <= updated // 1000)
    seen, returned = set(), set()
    messages = searches = changes = 0
    for owner, iid, kind, stamp, raw in history.execute(
            "SELECT turn_id,item_id,item_type,created_at_ms,CASE WHEN item_type!='reasoning' THEN item_json END "
            "FROM thread_items WHERE thread_id=? ORDER BY created_at_ms,item_id", (thread,)):
        _require(owner == turn and iid and iid not in seen and created <= stamp <= updated
                 and (kind == "userMessage") == (not seen))
        seen.add(iid)
        if kind == "reasoning":
            continue
        item = json.loads(raw)
        _require(item["type"] == kind and item["id"] == iid and not item.get("error")
                 and not item.get("denied_actions") and item.get("status") in (None, "completed"))
        if kind == "userMessage":
            _require(iid == first and item["content"] == [{"type": "text", "text": prompt, "text_elements": []}])
        elif kind == "agentMessage":
            _require(item["phase"] == "commentary" and not item.get("moderation") and not item.get("questions"))
            messages += 1
        elif kind == "webSearch":
            action = item["action"]
            _require(set(item) == {"type", "id", "action", "query", "results"}
                     and action["type"] in {"other", "search", "openPage", "findInPage"}
                     and set(action) <= {"type", "query", "queries", "url", "pattern"}
                     and (item["results"] is None or isinstance(item["results"], list)))
            for result in item["results"] or []:
                _require(result["type"] == "text_result" and set(result) <= {
                    "type", "url", "domain", "ref_id", "snippet", "thumbnail_url", "title"})
                if result.get("url"):
                    returned.add(urldefrag(result["url"])[0])
            searches += 1
        elif kind == "fileChange":
            _require(item == {"type": kind, "id": iid, "status": "completed", "changes": [
                {"kind": {"type": "add"}, "path": str(work / path), "diff": report}]})
            changes += 1
        else:
            _require(False)
    # A search hit only binds a citation to previously returned material. It
    # cannot prove successful retrieval or the truth of the proposed claim.
    _require(links and all(urldefrag(url)[0] in returned for url in links)
             and changes == 1 and messages == output.count(("stdout", "响应内容已返回"))
             and searches == output.count(("stdout", "搜索已返回")))
    # Keep no conversation, tool output, native identifiers or settings in AA2.
    return digest([thread, turn, created, updated, first, sorted(seen), prompt_hash, digest(report)])
