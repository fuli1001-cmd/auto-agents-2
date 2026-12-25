"""Read a closed, tool-free Codex turn as a proposal. No launch or retry authority."""
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from .codex_review_failure import _open
from .errors import RecoveryStopped
from .ordinary_native_runtime import _configured_codex_home, _linux_login
from .prototype_review_slots import load_json
from .safe_files import read_regular
from .util import digest


def _require(condition):
    if not condition:
        raise ValueError("Codex turn evidence does not agree")


def _rollout(home, path, offset, thread, turn, model, effort, work, times, items, prompt, answer, usage):
    """Require the on-disk final response and end marker as well as the SQLite projection."""
    _require(path.is_relative_to(home / "sessions") and path.resolve(strict=True) == path
             and path.name.endswith(".jsonl") and path.stat().st_uid == os.getuid() and path.stat().st_nlink == 1)
    raw = read_regular(path, 32 * 1024 * 1024)
    _require(len(raw) == offset and raw.endswith(b"\n"))
    entries = [load_json(line) for line in raw.splitlines()]
    seen = []
    completed = []
    for row in entries:
        group, p = row["type"], row["payload"]
        kind = p.get("type")
        _require(not p.get("error") and not p.get("denied_actions")
                 and p.get("thread_id", thread) == thread and p.get("turn_id", turn) == turn
                 and p.get("root_turn_id", turn) == turn)
        if group == "session_meta":
            _require(p["id"] == thread and p["cwd"] == str(work) and p["source"] == "exec")
        elif group == "turn_context":
            _require(p["model"] == model and p["effort"] == effort and p["cwd"] == str(work))
        elif group == "response_item" and kind == "message":
            role = p["role"]
            if "turn_context" not in seen:
                # CLI-supplied environment precedes the actual user input.
                _require(role in ("developer", "user") and seen == ["session_meta", "task_started"])
                continue
            if role == "user":
                _require(p["content"] == [{"type": "input_text", "text": prompt}])
            else:
                part, = p["content"]
                _require(role == "assistant" and p["id"] == items[-1][0] and p["status"] == "completed"
                         and p["phase"] == "final_answer" and part["type"] == "output_text" and part["text"] == answer
                         and set(part) <= {"type", "text", "annotations", "logprobs"} and not part.get("annotations"))
            group = role
        elif group == "event_msg":
            group = kind
            if kind == "task_started":
                _require(p["started_at"] == times[0])
            elif kind == "item_completed":
                item = p["item"]
                _require(p["thread_id"] == thread and p["turn_id"] == turn)
                completed.append((item["id"], item["type"]))
                if item["type"] == "UserMessage":
                    _require(item["content"] == [{"type": "text", "text": prompt, "text_elements": []}])
                elif item["type"] == "AgentMessage":
                    _require(item["phase"] == "final_answer" and item["content"] == [{"type": "Text", "text": answer}])
                else:
                    _require(item["type"] == "Reasoning")
                continue
            elif kind == "token_count":
                _require(p["info"]["total_token_usage"] == usage)
            elif kind == "task_complete":
                _require(p["last_agent_message"] == answer and (p["started_at"], p["completed_at"]) == times)
            else:
                _require(kind == "thread_settings_applied")
        elif group == "token_usage_record":
            _require(p["thread_id"] == thread and p["turn_id"] == turn and p["thread_token_usage"] == usage)
        elif (group == "response_item" and kind == "reasoning") or group == "world_state":
            continue
        else:
            _require(False)
        seen.append(group)
    _require(seen == ["session_meta", "task_started", "turn_context", "thread_settings_applied", "user",
                      "assistant", "token_usage_record", "token_count", "task_complete"] and completed == items)
    return digest(raw)


def read(work, start, end, profile, prompt_hash, usage, binding=None):
    """Locate exactly one exec. Never return raw thread IDs, setup, reasoning or diagnostics."""
    home = _configured_codex_home(_linux_login()[1])
    try:
        with closing(_open(home, "state_5.sqlite")) as state, closing(_open(home, "thread_history_1.sqlite")) as history:
            matches = state.execute(
                "SELECT id,created_at_ms,updated_at_ms,model,reasoning_effort,tokens_used,first_user_message,rollout_path "
                "FROM threads WHERE cwd=? AND source='exec' AND created_at_ms BETWEEN ? AND ? LIMIT 2",
                (str(work), int(start * 1000), int(end * 1000))).fetchall()
            _require(len(matches) == 1)
            thread, created, updated, model, effort, tokens, prompt, path = matches[0]
            _require(thread and created <= updated <= int(end * 1000) and model and effort
                     and model == (profile.get("model") or profile.get("display_model"))
                     and effort == (profile.get("effort") or profile.get("display_effort"))
                     and digest(prompt) == prompt_hash and usage["complete"] is True
                     and tokens == usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"])
            turns = history.execute(
                "SELECT turn_id,root_turn_id,status,error_json,started_at,completed_at,first_user_item_id,"
                "final_agent_item_id,rollout_end_byte_offset FROM thread_turns WHERE thread_id=? LIMIT 2",
                (thread,)).fetchall()
            _require(len(turns) == 1)
            turn, root, status, error, begin, finish, first, last, offset = turns[0]
            _require(turn and turn == root and status == "completed" and error is None and first and last
                     and first != last and created // 1000 <= begin <= finish <= updated // 1000
                     and offset and history.execute(
                         "SELECT next_rollout_byte_offset FROM thread_history_projection_state WHERE thread_id=?",
                         (thread,)).fetchall() == [(offset,)])
            rows = history.execute(
                "SELECT turn_id,item_id,item_type,created_at_ms,CASE WHEN item_type!='reasoning' THEN item_json END "
                "FROM thread_items WHERE thread_id=? ORDER BY created_at_ms,rowid LIMIT 257", (thread,)).fetchall()
            _require(2 <= len(rows) <= 256 and len({r[1] for r in rows}) == len(rows)
                     and all(r[0] == turn and created <= r[3] <= updated for r in rows)
                     and rows[0][1:3] == (first, "userMessage") and rows[-1][1:3] == (last, "agentMessage")
                     and all(row[2] == "reasoning" for row in rows[1:-1]))
            original, final = load_json(rows[0][-1]), load_json(rows[-1][-1])
            _require(original["type"] == "userMessage" and original["id"] == first
                     and original["content"] == [{"type": "text", "text": prompt, "text_elements": []}]
                     and final["type"] == "agentMessage" and final["id"] == last and final["phase"] == "final_answer"
                     and not any(final.get(k) for k in ("moderation", "questions", "error", "denied_actions")))
            answer = final["text"]
            if binding is not None:
                _require(binding == {"session": digest(thread), "reply": digest(answer)})
            expected = {"input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
                        "cached_input_tokens": usage["cached_tokens"], "reasoning_output_tokens": usage["reasoning_tokens"],
                        "total_tokens": tokens, "cache_write_input_tokens": 0}
            items = [(iid, name[0].upper() + name[1:]) for _, iid, name, _, _ in rows]
            witness = _rollout(home, Path(path), offset, thread, turn, model, effort, work,
                               (begin, finish), items, prompt, answer, expected)
            return load_json(answer), digest([witness, thread, turn, created, updated, prompt_hash, digest(answer)])
    except (sqlite3.Error, OSError, RecoveryStopped, KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise ValueError("Cannot corroborate a single completed Codex answer") from None
