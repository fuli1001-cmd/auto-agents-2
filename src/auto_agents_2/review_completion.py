"""Durable scheduling shared by read-only review completion protocols."""
from .errors import AA2Error
from .faults import StateConflict
from .util import digest


class ReviewCompletionStopped(AA2Error):
    code = "REVIEW_COMPLETION_STOPPED"


def consecutive_without_progress(previous, advanced):
    return 0 if advanced else previous + 1


def advance_progress(previous, verified, *, closed=()):
    """Credit a fixed obligation once, even if a later response reopens it."""
    before = set(previous["items"])
    best = set(previous.get("credited", before))
    verified = set(verified)
    closed = set(closed)
    resolved = set(previous.get("resolved_conflicts", []))
    progress = not (before - verified) and bool((verified - best) or (closed - resolved))
    return {"credited": sorted(best | verified), "resolved_conflicts": sorted(resolved | closed),
            "no_progress": consecutive_without_progress(previous.get("no_progress", 0), progress)}


def stalled(state):
    return state["no_progress"] >= 2


def save(store, run, key, previous, state, *, stage, total, guards=None):
    summary = {"stage": stage, "round": state["round"], "verified": len(state["items"]), "total": total,
               "added": len(set(state["items"]) - set((previous or {}).get("items", {}))),
               "no_progress": state["no_progress"], "stopped": state.get("message") or state.get("stopped"),
               "complete": bool(state.get("result")), "operation": key}

    def guard(db, _):
        def get(name):
            return store.checkpoint_get_db(db, run, name)
        if (get(key) != previous or get("control/cancel")
                or any(digest(get(name)) != sha for name, sha in (guards or {}).items())):
            raise StateConflict("Review completion evidence changed before publication")
        return {}

    store.checkpoints(run, {key: state, "review-completion/status/" + key: summary}, publication=guard,
                      event=("review.completion", summary))


async def drive(state, *, prepare, step, publish, checkpoint, stopped):
    """Each adapter reconciles the same round's physical receipt before advancing."""
    while True:
        state = prepare(state)
        if state.get("result"):
            return publish(state)
        if state.get("stopped"):
            raise stopped(state)
        updated = await step(state)
        checkpoint(state, updated)
        state = updated
