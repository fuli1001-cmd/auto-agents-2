"""Resume an unfinished study pair only after a provable pause with an unchanged source."""
from pathlib import Path

from .authoring import registered_author_schema
from .candidate_workspace import CandidateRef, CandidateSpec, source_identity_scope
from .faults import StateConflict
from .model_selection import rejected_input
from .ordinary_managed_launch import require_controller_lock
from .review_authority import source_identity
from .util import digest
from .writer_interruption import inspect_writer, retired_records


def _require(condition):
    if not condition:
        raise StateConflict("无法核实中断样稿的输入、候选目录或清理记录。已保留原调用。")


def inspect(engine, rid, base, owner, db):
    store = engine.store
    spec = CandidateSpec.model_validate(owner["spec"])
    op = spec.operation

    def get(key):
        if key == "authority/submitted-answers":
            return store._submitted_answers(db, rid)
        return store.checkpoint_get_db(db, rid, key)

    author = get("authoring/" + digest([op, spec.generation])) or {}
    cleanup = get("candidate-cleanup/" + str(author.get("attempt"))) or {}
    if cleanup.get("outcome") != "interrupted":
        return None
    _require(spec.run == rid and spec.stage == "prototype"
             and spec.purpose in {"visual_alternatives", "visual_compositions"}
             and op.startswith("ui_design/study/") and op.endswith(("/draw/0", "/draw/1"))
             and get(op + "/owner") == owner and get(op) is None and not get("control/cancel")
             and source_identity(get) == owner["authority_sources"]
             and spec.contracts["authority"] == digest(owner["authority_sources"])
             and spec.contracts["visual_study"] == digest(owner["request"])
             and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                                (rid,)).fetchone())
    evidence = inspect_writer(engine, db, get, spec, owner, author, cleanup, base=base, parent=None)
    ref = CandidateRef.model_validate(author["candidate"])
    schema = registered_author_schema(spec.stage, spec.purpose, spec)
    _, _, identity = rejected_input(engine, db, get, spec.stage, evidence["claim"]["operation"],
                                    author["context"], schema, Path(ref.source), digest(ref.seal))
    _require(identity == evidence["provider_cleanup"]["input_identity"])
    with source_identity_scope(ref, spec.sensitive_paths, evidence["candidate"]["placeholders"]):
        engine.authoring.candidates.verify_seal(ref, ref.seal)
    return evidence


def publish(engine, rid, base, evidence, successor):
    store = engine.store
    spec = evidence["owner"]["spec"]
    op, generation = spec["operation"], spec["generation"]
    key = f"{op}/interrupted/{generation}"
    updated = successor["spec"]
    contracts = {**spec["contracts"], "visual_study": digest(successor["request"])}
    if "interaction_options" in successor["request"]:
        contracts["study_steps"] = "1"
    _require(updated == {**spec, "generation": generation + 1, "contracts": contracts}
             and evidence["owner"]["authority_sources"] == successor["authority_sources"])

    def guard(db, _):
        _require(require_controller_lock(store.root)["epoch"] != evidence["claim"]["controller"]["epoch"]
                 and db.execute("SELECT 1 FROM runs WHERE id=? AND status='RUNNING' AND stage='prototype'",
                                (rid,)).fetchone()
                 and store.checkpoint_get_db(db, rid, key) is None
                 and store.checkpoint_get_db(db, rid, "authoring/" + digest([op, generation + 1])) is None
                 and inspect(engine, rid, base, evidence["owner"], db) == evidence)
        return retired_records(key, evidence)

    store.checkpoints(rid, {op + "/owner": successor}, publication=guard,
                      event=("study.interrupted_archived", {"operation": op, "generation": generation,
                                                            "successor": generation + 1}))
