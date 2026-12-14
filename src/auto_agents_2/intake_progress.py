"""Source-bound clarification progress. Statistics never authorize acceptance."""

from .faults import StateConflict
from .intake_evidence import _sources
from .review_completion import ReviewCompletionStopped, require_sources
from .util import digest

PREFIX = "coverage-progress/"
# One full sweep may follow a run of late discoveries. Give the author a
# chance to apply the sweep before pausing for another non-converging cycle.
CHURN_LIMIT = 2


def issues(proof):
    """Several criteria can describe the same submitted failure at the same gate."""
    policy = proof["basis"]["intake_evidence"]
    active = {}
    for finding in proof["review"]["authority"]["findings"]:
        if finding["kind"] == "advisory":
            continue
        for link in finding["obligations"]:
            target = policy["targets"][link["target"]]
            units = [policy["units"][link[k]] for k in ("trigger", "expected")]
            key = digest(
                [
                    target["requirement_id"],
                    target["acceptance_index"],
                    target.get("due"),
                    [(u["source"], u["text"]) for u in units],
                ]
            )
            active.setdefault(key, []).append(finding["finding_index"])
    return active


def measure(proof, parent=None):
    review = proof["review_hash"]
    current = issues(proof)
    last = parent or {}
    previous = last.get("open", {})
    seen = set(last.get("seen", []))
    decisions = {r["criterion_id"]: r["status"] for r in proof["review"]["authority"]["coverage"]}
    resolved = {
        key
        for key, indices in previous.items()
        if key not in current
        and all(
            decisions.get("stage:intake-recheck:" + digest([last["review"], i])) == "satisfied"
            for i in indices
        )
    }
    new = current.keys() - seen
    repeated = current.keys() & previous.keys()
    reopened = (current.keys() & seen) - previous.keys()
    # Never count a lost comparison as a successful repair.
    unknown = previous.keys() - current.keys() - resolved
    sweep = (proof["basis"].get("intake_plan") or {}).get("sweep", False)
    churn = bool(current and previous and (not resolved or new or reopened or unknown))
    if sweep and len(current) < len(previous):
        churn = False
    streak = last.get("streak", 0) + 1 if churn else 0
    failed = last.get("failed_sweeps", 0)
    if not current or len(current) < len(previous):
        failed = 0
    elif sweep:
        failed += 1
    mode = (
        "complete"
        if not current
        else "pause"
        if failed >= 2 and sweep
        else "sweep"
        if streak >= CHURN_LIMIT
        else "incremental"
    )
    return {
        "version": 1,
        "review": review,
        "previous": last.get("review"),
        "inputs": digest(_sources(proof["basis"])),
        "open": current,
        "seen": sorted(seen | current.keys()),
        "new": len(new),
        "resolved": len(resolved),
        "repeated": len(repeated),
        "reopened": len(reopened),
        "unknown": len(unknown),
        "streak": streak,
        "failed_sweeps": 0 if mode == "pause" else failed,
        "mode": mode,
    }


def record(engine, rid, review):
    """Bootstrap through exact historical review links. Do not rewrite earlier receipts."""
    store = engine.store
    key = PREFIX + digest(review)
    saved = store.get(rid, key)
    if saved:
        if saved.get("review") != digest(review):
            raise StateConflict("需求进度与当前审查记录不符。")
        return saved
    item = engine.authority.receipt(rid, review)
    if "intake_evidence" not in item["basis"]:
        return None
    chain, guards, parent = [], {}, None
    sources = _sources(item["basis"])
    while item and "intake_evidence" in item["basis"] and _sources(item["basis"]) == sources:
        name = "authority/reviews/" + item["review_hash"]
        if name in guards:
            raise StateConflict("需求审查历史出现循环。")
        guards[name] = digest(item)
        chain.append(item)
        pointer = item["basis"]["intake_evidence"]["parent_review"]
        if not pointer:
            break
        parent = store.get(rid, PREFIX + pointer)
        if parent:
            if parent.get("review") != pointer:
                raise StateConflict("需求进度与审查回执不一致。")
            guards[PREFIX + pointer] = digest(parent)
            if parent.get("inputs") != digest(sources):
                parent = None
            break
        prior = store.get(rid, "authority/reviews/" + pointer)
        if not prior or digest(prior.get("review")) != pointer:
            raise StateConflict("无法核对历次需求审查回执。")
        item = engine.authority.receipt(rid, prior["review"])
    for item in reversed(chain):
        parent = measure(item, parent)

    def guard(db, _):
        require_sources(store, db, rid, chain[0]["basis"]["source_identity"])
        if store.checkpoint_get_db(db, rid, key) is not None or any(
            digest(store.checkpoint_get_db(db, rid, k)) != v for k, v in guards.items()
        ):
            raise StateConflict("保存跨版进度前审查依据发生变化。")
        return {}

    summary = {k: v for k, v in parent.items() if k not in ("seen", "open")}
    summary["remaining"] = len(parent["open"])
    store.checkpoints(rid, {key: parent}, publication=guard, event=("clarify.coverage_progress", summary))
    return parent


def after_handoff(progress):
    if progress and progress["mode"] == "pause":
        raise ReviewCompletionStopped(
            f"两轮集中排查后未减少待解决的验收义务，仍有 {len(progress['open'])} 项。"
            "已保存上轮意见和下一次修订依据。请核对反复出现的条件及预期结果后再续跑。"
        )
