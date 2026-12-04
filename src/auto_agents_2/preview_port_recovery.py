"""Read-only proof of the legacy final browser refusal before sandbox launch."""
import json
import os

from .faults import StateConflict
from .util import digest


# These were the exact pre-spawn frames in the legacy final-browser caller.
# Do not accept a generic AA2Error, an absent process, or a later stack site.
LEGACY_FRAMES = [
    {"file": "engine.py", "line": 3098, "function": "_verify_final"},
    {"file": "candidate_final.py", "line": 232, "function": "browser"},
    {"file": "design.py", "line": 574, "function": "inspect_application"},
    {"file": "design.py", "line": 593, "function": "_inspect_application"},
]
LEGACY_LABEL = "实现界面浏览器验收"


def legacy_refusal(db, run, key):
    reservation = db.execute(
        "SELECT max(seq) FROM events WHERE run_id=? AND kind='checkpoint.saved' AND json_extract(data,'$.key')=?",
        (run, key)).fetchone()[0]
    if reservation is None:
        return None
    start = db.execute("SELECT seq,data FROM events WHERE run_id=? AND kind='activity.started' AND seq<? "
                       "ORDER BY seq DESC LIMIT 1", (run, reservation)).fetchone()
    if start is None:
        return None
    activity = json.loads(start[1])
    if activity.get("label") != LEGACY_LABEL or not activity.get("activity"):
        return None
    finish = db.execute("SELECT seq,data FROM events WHERE run_id=? AND kind='activity.finished' AND seq>? "
                        "AND json_extract(data,'$.activity')=? ORDER BY seq LIMIT 1",
                        (run, reservation, activity["activity"])).fetchone()
    if finish is None:
        return None
    completed = json.loads(finish[1])
    if completed.get("outcome") != "error" or completed.get("last_output") is not None:
        return None
    fault = db.execute("SELECT seq,data FROM events WHERE run_id=? AND seq>? AND kind IN "
                       "('workflow.internal_error','activity.started','question.waiting','run.updated') "
                       "ORDER BY seq LIMIT 1", (run, finish[0])).fetchone()
    if fault is None:
        return None
    data = json.loads(fault[1])
    if (data.get("route"), data.get("reason_code"), data.get("exception_type"), data.get("phase")) != (
            "internal_error", "unclassified_exception", "AA2Error", "review"):
        return None
    if (data.get("frames", [])[-len(LEGACY_FRAMES):] != LEGACY_FRAMES
            or not isinstance(data.get("incident_id"), str)):
        return None
    return {"incident": data["incident_id"], "reservation_event": reservation, "failure_event": fault[0]}


def reserve_after_legacy_refusal(store, run, key, output, original, replacement):
    archive = key + "/preflight-history/" + digest(original)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        get = lambda name: store.checkpoint_get_db(db, run, name)
        # A recorded start without the exact preflight incident remains occupied.
        proof = legacy_refusal(db, run, key)
        if (proof is None or os.path.lexists(output) or get(key) != original or get(archive) is not None):
            raise StateConflict("Final browser observation is unfinished or changed; preserve it without repeating browser work")
        store._put(db, run, archive, {"record": original, "refusal": proof})
        store._put(db, run, key, {**replacement, "preflight_history": archive})
        store._event(db, run, "browser.preview_preflight_recovered", {"key": key, "history": archive})
    return archive
    return archive
