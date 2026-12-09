"""Durable task progress. Model claims and authorization never count as progress."""
from __future__ import annotations

from .faults import StateConflict
from .replanning import assess
from .util import digest


class Convergence:
    def __init__(self, store, config):
        self.store, self.config = store, config

    def state(self, rid, owner):
        saved = self.store.get(rid, "automation/progress/" + owner)
        if saved is not None:
            return saved
        legacy = self.store.get(rid, "rounds/" + owner, {})
        return {"stalled": legacy["stalled"]} if legacy.get("stalled") else {}

    @staticmethod
    def comparable_state(prior, observation, approved, *, canonical=False, legacy_missing=False):
        """The ordinary comparable measurement, also usable for receipt validation."""
        actual = {"criteria": {**observation.get("progress_criteria", observation["criteria"]), "review/approved": approved}}
        measured, decision = assess(prior, {"obligations": actual}, legacy_missing=legacy_missing)
        if canonical:
            decision = {**decision, "gains": sorted(decision["gains"]), "regressions": sorted(decision["regressions"])}
        state = {**prior, **measured}
        if decision["baseline"]:
            state["stalled"] = max(state["stalled"], prior.get("stalled", 0))
        state["missing"] = 0
        return state, decision

    def observe(self, rid, owner, token, observation=None, *, approved=False, phase="checks", budget=None, receipt_context=None, publication=None, replay=None):
        key = "automation/progress/" + owner
        receipt = f"automation/observations/{owner}/{digest(token)}"
        existing = self.store.get(rid, receipt)
        if existing is not None:
            if publication is not None and budget is None and replay is None:
                raise StateConflict("Owned final progress requires its completed producer replay guard")
            if replay is not None:
                with self.store.connect() as db:
                    db.execute("BEGIN")
                    if self.store.checkpoint_get_db(db, rid, receipt) != existing:
                        raise StateConflict("Completed progress observation changed during consumption")
                    if publication is not None and budget is None and any(existing.get(name) != value for name, value in {
                            "version": 1, "token": token, "observation": observation, "approved": approved,
                            "phase": phase, "context": receipt_context}.items()):
                        raise StateConflict("Completed final progress belongs to another observation")
                    replay(db, existing)
                if publication is not None and budget is None:
                    return existing["state"]
            if budget is not None and (existing.get("budget_after") != budget
                    or existing.get("state") != self.store.get(rid, key)):
                raise StateConflict("Inspection progress no longer matches its exact completed budget observation")
            return self.state(rid, owner)
        prior_checkpoint = self.store.get(rid, key)
        legacy_before = self.store.get(rid, "rounds/" + owner) if budget is None and publication is not None else None
        if budget is None and publication is not None:
            prior = prior_checkpoint if prior_checkpoint is not None else (
                {"stalled": legacy_before["stalled"]} if legacy_before and legacy_before.get("stalled") else {})
        else:
            prior = (prior_checkpoint if prior_checkpoint is not None else
                     ({"stalled": budget["stalled"]} if budget.get("stalled") else {})) if budget is not None else self.state(rid, owner)
        valid = bool(observation and observation.get("criteria") and observation.get("comparable", True))
        if valid:
            state, decision = self.comparable_state(prior, observation, approved,
                canonical=budget is None and publication is not None,
                legacy_missing=bool(receipt_context and any(k in receipt_context for k in
                    ("candidate_preparation_success", "delivery_design_reentry", "initial_resolution_repair"))))
        elif phase == "checks":
            # Unavailable check evidence is distinct from a failure before checks.
            state = {**prior, "missing": prior.get("missing", 0) + 1}
            if prior.get("evaluations"):
                state["stalled"] = prior.get("stalled", 0) + 1
            decision = {"improved": False, "deferred": True}
        else:
            failures = dict(prior.get("stage_failures", {}))
            failures[phase] = failures.get(phase, 0) + 1
            state = {**prior, "stage_failures": failures, "missing": prior.get("missing", 0)}
            decision = {"improved": False, "deferred": True, "phase": phase}
        state["observations"] = prior.get("observations", 0) + 1
        state["last"] = decision
        result = {"token": token, "valid": valid, "decision": decision}
        event = {"owner": owner, "stalled": state.get("stalled", 0),
                 "missing": state["missing"], "improved": decision.get("improved", False)}
        if budget is None and publication is not None:
            # Final observations have no implementation budget to charge. Keep
            # their ordinary accounting and the owning terminal update atomic.
            progress_receipt = {**result, "version": 1, "state": state, "prior": prior_checkpoint,
                "legacy_budget": legacy_before, "observation": observation, "approved": approved,
                "phase": phase, "context": receipt_context}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (self.store.checkpoint_get_db(db, rid, key) != prior_checkpoint
                        or self.store.checkpoint_get_db(db, rid, receipt) is not None
                        or self.store.checkpoint_get_db(db, rid, "rounds/" + owner) != legacy_before):
                    raise StateConflict("Final progress inputs changed before terminal publication")
                updates = publication(db, progress_receipt)
                if any(name.startswith(("automation/progress/", "automation/observations/", "rounds/")) for name in updates):
                    raise StateConflict("Final progress publisher cannot replace accounting records")
                self.store._put(db, rid, key, state)
                self.store._put(db, rid, receipt, progress_receipt)
                for name, value in updates.items():
                    self.store._put(db, rid, name, value)
                self.store._event(db, rid, "automation.progress", event)
        elif budget is None:
            self.store.checkpoints(rid, {key: state, receipt: result})
            self.store.event(rid, "automation.progress", event)
        else:
            recognized_resolution = bool(receipt_context and receipt_context.get('recognized_resolution'))
            after = budget if recognized_resolution else {**budget, "stalled": state.get("stalled", 0)}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                from .legacy_report_author import validate_progress as validate_report_progress
                validate_report_progress(self.store, db, rid, receipt_context, approved)
                from .candidate_environment_repair import validate_progress
                validate_progress(self.store, db, rid, receipt_context, approved)
                if recognized_resolution:
                    from .candidate_resolution_failure import (
                        validate_progress as validate_resolution_progress,
                    )
                    validate_resolution_progress(self.store, db, rid, receipt_context, budget, token, approved, phase)
                if receipt_context and receipt_context.get('legacy_successor_inspection'):
                    from .legacy_successor_inspection import validate_progress as validate_successor_progress
                    validate_successor_progress(self.store, db, rid, receipt_context, budget, token, approved, phase)
                if (self.store.checkpoint_get_db(db, rid, key) != prior_checkpoint
                        or self.store.checkpoint_get_db(db, rid, receipt) is not None
                        or self.store.checkpoint_get_db(db, rid, "rounds/" + owner) != budget):
                    raise StateConflict("Inspection progress inputs changed before observation publication")
                progress_receipt = {**result, 'state': state, 'budget_before': budget, 'budget_after': after,
                    'approved': approved, 'phase': phase, **({'context': receipt_context} if receipt_context is not None else {}),
                    **({'observation': observation} if publication is not None else {})}
                terminal_updates = {}
                if receipt_context and receipt_context.get('pending_baseline_failure'):
                    from .task_pending_baseline import failure_updates
                    terminal_updates = failure_updates(self.store, db, rid, receipt_context, progress_receipt)
                if receipt_context and receipt_context.get('legacy_report_failure'):
                    from .legacy_report_failure import publication_updates as report_failure_updates
                    terminal_updates = report_failure_updates(self.store, db, rid, receipt_context, progress_receipt)
                if receipt_context and receipt_context.get('generator_inspection'):
                    from .candidate_generator_failure import publication_updates
                    terminal_updates = publication_updates(self.store, db, rid, receipt_context, progress_receipt)
                if receipt_context and receipt_context.get('generator_inspection_success'):
                    from .candidate_generator_success import publication_updates
                    terminal_updates = publication_updates(self.store, db, rid, receipt_context, progress_receipt)
                if publication is not None:
                    owned = publication(db, progress_receipt)
                    if set(owned) & set(terminal_updates):
                        raise StateConflict("Progress owner cannot replace another terminal producer")
                    terminal_updates.update(owned)
                self.store._put(db, rid, key, state)
                self.store._put(db, rid, receipt, progress_receipt)
                self.store._put(db, rid, "rounds/" + owner, after)
                for name, value in terminal_updates.items():
                    self.store._put(db, rid, name, value)
                self.store._event(db, rid, "automation.progress", event)
        return state

    def blocked(self, rid, owner):
        """Historical diagnostic indicator only; callers must not use it to authorize work."""
        state = self.state(rid, owner)
        return (state.get("stalled", 0) >= self.config.load().execution.max_stalled_rounds
                or state.get("missing", 0) >= 2)

    def milestone(self, rid, owner, name, proof):
        if name not in {"candidate_applied", "environment_ready", "build_ready", "checks_valid"}:
            raise ValueError("Unknown engineering milestone")
        key = "automation/engineering/" + owner
        state = self.store.get(rid, key, {})
        if name in state.get("achieved", {}):
            return False
        baseline = bool(state.get("legacy_baseline", False))
        state = {**state, "achieved": {**state.get("achieved", {}), name: {
            "proof": proof, "baseline": baseline}}}
        self.store.checkpoint(rid, key, state)
        self.store.event(rid, "automation.engineering", {"owner": owner, "milestone": name,
            "improved": not baseline})
        return not baseline
