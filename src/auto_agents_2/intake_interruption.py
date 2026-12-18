"""Retire a confirmed, interrupted clarification writer without reusing its lease or output."""
from . import intake_edits
from .candidate_workspace import CandidateRef, CandidateSpec
from .faults import StateConflict
from .ordinary_managed_launch import require_controller_lock
from .review_authority import source_identity
from .util import digest
from .writer_interruption import inspect_writer, retired_records


def _require(condition):
    if not condition:
        raise StateConflict("无法核实中断的需求编写及清理记录，已保留原草稿和调用。")


def inspect(engine, rid, pending, db):
    """Read both cleanup receipts, the original owner and the actual private tree."""
    store, candidates = engine.store, engine.authoring.candidates
    spec = CandidateSpec.model_validate(pending["spec"])
    generation = spec.generation
    document = f"docs/requirements/{rid}.md"

    def get(key):
        if key == "authority/submitted-answers":
            return store._submitted_answers(db, rid)
        return store.checkpoint_get_db(db, rid, key)

    key = "authoring/" + digest(["clarify", generation])
    author = get(key) or {}
    cleanup = get("candidate-cleanup/" + str(author.get("attempt"))) or {}
    if cleanup.get("outcome") != "interrupted":
        return None
    _require((spec.run, spec.stage, spec.purpose, spec.operation) == (rid, "clarify", "specification", "clarify")
             and spec.allowed_paths == spec.generated_paths == [document]
             and "task_skill_policy" in spec.contracts and not pending.get("anchor_successor")
             and pending["phase"] == "authoring" and get("candidate/clarify") == pending
             and get("author-sequence/clarify") == generation and not get("control/cancel")
             and source_identity(get) == pending["authority_sources"] and not get("clarify")
             and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                (rid,)).fetchone())
    request = pending["request"]
    original = {k: v for k, v in request.items() if k != intake_edits.BASE}
    _require(pending["input"] == digest([original, pending["authority_sources"]])
             and spec.contracts.get("authority") == digest(pending["authority_sources"])
             and spec.contracts.get("input") == digest(original.get("raw_requirements"))
             and (intake_edits.BASE in request) == (intake_edits.KEY in spec.contracts))
    evidence = inspect_writer(engine, db, get, spec, pending, author, cleanup,
                              base=pending["base"], parent=pending["parent"])
    ref = CandidateRef.model_validate(author["candidate"])
    return {**evidence, "tree": candidates.unaccepted_document_hash(ref, evidence["candidate"], document)}


def publish(engine, rid, interrupted, successor):
    """Archive and advance atomically. The next writer starts at the sealed parent."""
    store = engine.store
    old, claim = interrupted["owner"], interrupted["claim"]
    generation = old["spec"]["generation"]
    key = f"candidate/clarify-interrupted/{generation}"

    def guard(db, _):
        controller = require_controller_lock(store.root)
        _require(controller["epoch"] != claim["controller"]["epoch"]
                 and db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0] == "RUNNING"
                 and not store.checkpoint_get_db(db, rid, key)
                 and inspect(engine, rid, old, db) == interrupted
                 and successor["spec"]["generation"] == generation + 1 and successor["parent"] == old["parent"]
                 and successor["spec"]["sensitive_paths"] == old["spec"]["sensitive_paths"]
                 and all(successor[k] == old[k] for k in ("base", "baseline_hash", "integration", "authority_sources", "input")))
        return retired_records(key, interrupted)

    store.checkpoints(rid, {"candidate/clarify": successor, "author-sequence/clarify": generation + 1},
                      publication=guard, event=("clarify.interrupted_archived", {
                          "generation": generation, "successor": generation + 1, "attempt": claim["attempt"]}))
