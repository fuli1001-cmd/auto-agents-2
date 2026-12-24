"""Durable scheduling shared by read-only review completion protocols."""
from pydantic import Field

from .errors import AA2Error
from .faults import StateConflict
from .models import Record
from .util import digest


class Disposition(Record):
    finding_hash: str
    criterion_id: str
    reason: str = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)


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


def require_sources(store, db, run, expected):
    if expected is None:
        return
    from .review_authority import source_identity
    current = source_identity(lambda name: store._submitted_answers(db, run) if name == "authority/submitted-answers"
                              else store.checkpoint_get_db(db, run, name))
    if current != expected:
        raise StateConflict("补审依据或用户回答在保存前发生变化。")


def save(store, run, key, previous, state, *, stage, total, guards=None, authority=None, unused_operation=None):
    summary = {"stage": stage, "round": previous["round"] if previous else 0, "verified": len(state["items"]), "total": total,
               "added": len(set(state["items"]) - set((previous or {}).get("items", {}))),
               "no_progress": state["no_progress"], "stopped": state.get("message") or state.get("stopped"),
               "complete": bool(state.get("result")), "operation": key}
    if "replayed_round" in state:
        summary["replayed_round"] = state["replayed_round"]
        summary["round"] = state["replayed_round"]
    if "disputed" in state:
        summary["pending_findings"] = len(state["disputed"].keys() - state.get("dispositions", {}).keys())
    if stage == "prototype" and state.get("visual_feedback"):
        summary["pending_visuals"] = {dim: error["code"] for dim, error in state["visual_feedback"].items()}
        if previous and previous.get("stopped") and state.get("visual_retry_round") == state["round"]:
            summary["resuming_visuals"] = True
    if stage == "prototype" and summary["complete"]:
        summary["unresolved_criteria"] = sum(
            item["coverage"]["status"] in {"violated", "unverified"} for item in state["items"].values())
    if "sections" in state:
        summary["section"] = state["sections"][-1]["scope"] if state["sections"] else "start"
        summary["reused_count"] = state["reused_count"]
    if not previous and state.get("reused_original"):
        summary["reused_original"] = True
    if not previous and state.get("local_relink"):
        summary["linked_findings"] = sum(1 for item in state["items"].values()
                                         for proof in item["proofs"] if proof["kind"] != "advisory")
    if not previous and state.get("full_review"):
        summary["full_review"] = True
    if state.get("scheduled_deferrals"):
        summary["scheduled_deferrals"] = len(state["scheduled_deferrals"])
    if previous and previous.get("stopped") and state.get("disposition_retry_round") == state["round"]:
        summary["resuming_dispositions"] = True
    if previous and previous.get("stopped") and state.get("source_retry_round") == state["round"]:
        summary["resuming_sources"] = True
    if previous and previous.get("stopped") and state.get("previous_document_stop", {}).get("round") == state["round"]:
        summary["resuming_research_evidence"] = True

    def guard(db, _):
        require_sources(store, db, run, authority)
        def get(name):
            return store.checkpoint_get_db(db, run, name)
        if unused_operation:
            from .design_rejection import _claims
            if (get("invocation/" + unused_operation) is not None
                    or get("provider-result/" + unused_operation) is not None
                    or any(v is not None for v in _claims(store, db, run, unused_operation).values())):
                raise StateConflict("下一轮补审已有调用记录，不能重新派发。")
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


class Session:
    """Persist and resume progress against one candidate, authority basis and set of receipts."""

    def __init__(self, engine, run, key, access, binding, guards, authority, stage, total):
        self.engine, self.store = engine, engine.store
        self.run, self.key, self.access = run, key, access
        self.binding, self.guards, self.authority = binding, guards, authority
        self.stage, self.total = stage, total

    def prepare(self, state):
        self.engine.authoring.candidates.verify_seal(self.access.candidate, self.access.input_seal)
        with self.store.connect() as db:
            db.execute("BEGIN")
            def get(name):
                return self.store.checkpoint_get_db(db, self.run, name)
            require_sources(self.store, db, self.run, self.authority)
            guards = {**self.guards, **state["observations"]}
            if (get(self.key) != state or get("control/cancel")
                    or any(state.get(k) != v for k, v in self.binding.items())
                    or any(digest(get(name)) != v for name, v in guards.items())):
                raise StateConflict("补审绑定的候选、验收依据或调用记录发生变化。")
        if not state.get("result") and not self.engine.config.load().automation.enabled:
            raise ReviewCompletionStopped("进度已保存，当前已关闭自动补审。")
        return state

    def save(self, previous, updated):
        save(self.store, self.run, self.key, previous, updated, stage=self.stage, total=self.total,
             guards={**self.guards, **updated["observations"]}, authority=self.authority)

    async def run_to_completion(self, state, step, publish):
        return await drive(state, prepare=self.prepare, step=step, checkpoint=self.save, publish=publish,
                           stopped=lambda current: ReviewCompletionStopped(current["stopped"]))
