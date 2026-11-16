"""Durable, bounded ownership between check publication and independent review."""
from __future__ import annotations

from contextvars import ContextVar

from .artifacts import ArtifactStore
from .diagnostics import references
from .faults import StateConflict
from .state_codec import checkpoint_query_db
from .util import digest

review_consumer = ContextVar("review_consumer", default=None)


def consumer_key(task=None, phase="final"):
    if task is not None:
        return "develop/review-evidence/" + task.id
    if phase in {"final", "reuse"}:
        return "verify/review-evidence"
    if phase == "reintegration":
        return "delivery/review-evidence"
    return None


def is_review_consumer(key):
    return (key in {"verify/review-evidence", "delivery/review-evidence"} or key.startswith("develop/review-evidence/")
            or key.startswith("delivery/design-reentry/") and key.endswith("/final-checks/review-evidence"))


class ReviewEvidence:
    def __init__(self, store):
        self.store, self.artifacts = store, ArtifactStore(store.root)

    def retain(self, rid, key, checks, *, updates=None):
        """Publish the next consumer atomically with the producer's completed batch.

        Reader holds bridge reacquisition of existing observations against concurrent
        collection. Deliberately retired attachments require a real new observation;
        missing or corrupt evidence still raises, never masquerades as retirement.
        """
        with self.artifacts.reading(checks, rid):
            if any(self.artifacts.released(ref) for ref in references(checks)
                   if ref.get("kind") == "test_diagnostic"):
                return False
            self.store.checkpoints(rid, {**(updates or {}), key: {
                "phase": "pending", "observation": digest(checks), "checks": checks}})
        return True

    def complete(self, rid, key, checks, *, updates=None, guards=None, authority_sources=None, source_candidate=None,
                 origin_state=None, integration_source=None, question_guards=None, publication=None):
        """Consume only this observation after its review/issue handoff is durable.

        Result updates and release share a transaction. A stale completion cannot
        release a replacement observation. Consumed records retain no artifact roots.
        """
        import json
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            from .candidate_environment_repair import validate_terminal_publication
            validate_terminal_publication(self.store, db, rid, updates or {})
            from .task_pending_baseline import validate_publication
            validate_publication(self.store, db, rid, updates or {})
            from .candidate_delivery_successor import (
                validate_publication as validate_scope_successor_publication,
            )
            validate_scope_successor_publication(self.store, db, rid, updates or {})
            from .legacy_report_author import validate_publication as validate_report_publication
            validate_report_publication(self.store, db, rid, updates or {})
            from .legacy_successor_inspection import validate_publication
            validate_publication(self.store, db, rid, updates or {})
            def get(name):
                if name == "authority/submitted-answers":
                    return self.store._submitted_answers(db, rid)
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?',
                                          (rid, name), wire_index=0).fetchone()
                return json.loads(row[0]) if row else None
            if any(get(name) != value for name, value in (guards or {}).items()):
                raise StateConflict("Review publication inputs changed; preserve the retained observation")
            for expected in question_guards or []:
                row = db.execute("SELECT * FROM questions WHERE run_id=? AND id=?", (rid, expected["id"])).fetchone()
                if row is None or self.store._question(row) != expected:
                    raise StateConflict("Review publication answer changed; preserve the answered candidate")
            if integration_source is not None:
                from pathlib import Path

                from .workspace import git, tree_hash
                work = Path(integration_source["path"])
                if (work != work.resolve() or not work.is_relative_to(self.store.root / "worktrees" / rid)
                        or git(work, "rev-parse", "HEAD") != integration_source["head"]
                        or tree_hash(work) != integration_source["source_hash"]
                        or git(work, "status", "--porcelain", "--untracked-files=all")):
                    raise StateConflict("Review integration source changed before publication")
            if authority_sources is not None:
                from .review_authority import source_identity
                if source_identity(get) != authority_sources:
                    raise StateConflict("Review authority or submitted answers changed before publication")
            if origin_state is not None:
                rows = {row["key"]: json.loads(row["data"]) for row in checkpoint_query_db(db,
                    "SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=? AND (key='task_origins' OR key LIKE 'rounds/%')",
                    (rid,), wire_index=1)}
                current_origins = {"origins": rows.get("task_origins", {}), "budgets": {
                    name.removeprefix("rounds/"): value for name, value in rows.items()
                    if name.startswith("rounds/") and name != "rounds/delivery"}}
                if current_origins != origin_state:
                    raise StateConflict("Task origins or cumulative budgets changed before final publication")
            if source_candidate is not None:
                from .candidate_workspace import CandidateRef, CandidateWorkspace
                ref = CandidateRef.model_validate(source_candidate)
                if ref.run != rid:
                    raise StateConflict("Review publication candidate belongs to another run")
                candidates = CandidateWorkspace(self.store, None)
                seal = candidates.verify_seal(ref, ref.seal)
                data = candidates.record(ref)
                if data.get("status") == "INTEGRATED":
                    from pathlib import Path

                    from .workspace import WorkspaceManager
                    handoff = data["handoff_receipt"]
                    WorkspaceManager.verify_stage_checkout(Path(handoff["target"]), handoff, seal)
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
            current = json.loads(row[0]) if row else {}
            if current and current.get("observation") != digest(checks):
                raise StateConflict("Review consumer observation changed; preserve the replacement evidence")
            if publication is not None:
                extra = publication(db, updates or {})
                if set(extra) & set(updates or {}):
                    raise StateConflict("Review owner cannot replace normal terminal consumer updates")
                updates = {**(updates or {}), **extra}
            for name, value in (updates or {}).items():
                self.store._put(db, rid, name, value)
            if current.get("phase") == "pending":
                self.store._put(db, rid, key, {"phase": "consumed", "observation": current["observation"]})
                self.store._event(db, rid, "review.evidence_consumed", {"consumer": key, "observation": current["observation"]})
