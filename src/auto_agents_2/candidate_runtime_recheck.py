"""One authorized inspection of an already accepted source; no new writer."""
from pathlib import Path

from .candidate_final import CandidateFinal, verification_source
from .candidate_workspace import WorkspaceAccess, execution_scope
from .errors import PrototypeBrowserError
from .faults import StateConflict
from .models import CheckResult, ReviewResult
from .preview_evidence import PreviewEvidence
from .recovery import FailureRecord
from .review_evidence import ReviewEvidence
from .source_history import SourceHistory
from .verification import passed
from .workspace import tree_hash


def _save(service, rid, key, before, after, journal, *, guards=None, updates=None):
    with service.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (service.store.checkpoint_get_db(db, rid, key) != before
                or service.store.checkpoint_get_db(db, rid, "delivery/journal") != journal
                or any(service.store.checkpoint_get_db(db, rid, name) != value for name, value in (guards or {}).items())):
            raise StateConflict("Runtime inspection journal changed; preserve its observation")
        service.store._put(db, rid, key, after)
        for name, value in (updates or {}).items():
            service.store._put(db, rid, name, value)
    return after


def _terminal(service, rid, journal, owner_key, pending, key, record, ref, reservation, permit, *, review=None):
    engine, store = service.engine, service.store
    approved = review is not None and review.approved
    phase = "completed" if approved else "rejected" if review is not None else "failed"
    outcome = {"status": "verified" if approved else phase, "candidate": ref.model_dump(), "evidence": key}
    if not approved:
        failure = FailureRecord.create(kind="review" if review is not None else "checks", component="delivery",
            origin_id="delivery", step="runtime_recheck_browser" if record.get("browser_error") else "runtime_recheck",
            phase="runtime", evidence_refs=[key],
            obligations=permit["authority_failure"]["obligations"],
            evidence={"checks": record["checks"], "candidate": ref.model_dump(),
                      **({"visuals": record["visuals"], "browser_error": record["browser_error"]} if record.get("browser_error") else {}),
                      **({"review": review.model_dump()} if review is not None else {})})
        outcome["failure"] = failure.model_dump()
    result = {name: journal[name] for name in ("identity_version", "candidate", "candidate_tree", "work",
              "source_hash", "validation", "candidate_binding", "environment")}
    cycle_key = "recovery/cycles/" + permit["cycle_id"]
    guards = {owner_key: pending, key: record, "delivery/journal": journal, record["permit"]: permit,
        record["reservation_key"]: reservation, "recovery/delivery-recheck-active": record["reservation_key"],
        "candidate-environment/" + ref.id: record["environment"], **record["verification"],
        cycle_key: store.get(rid, cycle_key)}
    updates = {key: {**record, "phase": phase, "outcome": outcome, "result": result,
                    **({"review": review.model_dump()} if review is not None else {})},
        record["reservation_key"]: {**reservation, "phase": "completed", "outcome": outcome},
        "recovery/delivery-recheck-active": None,
        **engine.recovery_policy.completion_updates(rid, record["permit"], outcome)}
    if approved:
        updates.update({"verify/checks": record["checks"], "verify/visuals": record["visuals"],
            "delivery/authority-review": {"candidate": journal["candidate"], "candidate_binding": journal["candidate_binding"],
                "source_hash": journal["candidate_binding"]["source_hash"], "review": review.model_dump(), "recheck": key}})
    ReviewEvidence(store).complete(rid, "delivery/review-evidence", record["checks"], guards=guards,
        source_candidate=ref.model_dump(), authority_sources=pending["authority_sources"], origin_state=pending["origin_state"],
        integration_source={"path": journal["work"], "head": journal["candidate"], "source_hash": journal["source_hash"]}, updates=updates)
    if not approved:
        raise StateConflict("Recorded runtime inspection " + phase + "; preserve its failure for scoped recovery",
                            phase="runtime", evidence_refs=[key])
    return result


async def complete(service, rid, journal, owner_key, pending, ref, plan, scopes, feedback):
    engine, store, candidates = service.engine, service.store, service.candidates
    key = owner_key + "/recheck"
    record = store.get(rid, key)
    if record is None:
        reservation_key = store.get(rid, "recovery/delivery-recheck-active")
        reservation = store.get(rid, reservation_key, {}) if reservation_key else {}
        if reservation.get("phase") != "reserved" or not reservation.get("permit"):
            raise StateConflict("Published candidate inspection requires its exact unused recheck reservation")
        permit = engine.recovery_policy.validate_consumption(rid, reservation["permit"], expected={"recheck"})
        service.require_repair_permit(permit, tree_hash(Path(ref.source)), scopes, feedback)
        if (reservation.get("workspace") != ref.source or reservation.get("source_hash") != permit["source_hash"]
                or reservation.get("failure") != permit["action"]["failure_id"]):
            raise StateConflict("Runtime inspection reservation belongs to another source or failure")
        environment_record = store.get(rid, "candidate-environment/" + ref.id, {})
        if (environment_record.get("status") != "completed"
                or {name: environment_record.get("environment", {}).get(name) for name in journal["environment"]} != journal["environment"]):
            raise StateConflict("Runtime inspection cannot adopt an unknown or changed environment")
        record = {"version": 1, "phase": "reserved", "candidate": ref.model_dump(), "journal": journal,
            "reservation_key": reservation_key, "reservation": reservation, "permit": reservation["permit"],
            "permit_record": permit, "environment": environment_record,
            "verification": {name: store.get(rid, name) for name in
                ("verify/candidate", "verify/identity", "verify/checks", "verify/review", "verify/review_identity", "verify/visuals")}}
        record = _save(service, rid, key, None, record, journal)
    if (record["candidate"] != ref.model_dump() or record["journal"] != journal
            or record["environment"] != store.get(rid, "candidate-environment/" + ref.id)):
        raise StateConflict("Runtime inspection candidate or environment changed")
    if not pending.get("recheck"):
        pending = _save(service, rid, owner_key, pending, {**pending, "recheck": key}, journal)
    service.require_inputs(rid, journal, pending)
    if record["phase"] in {"completed", "failed", "rejected"}:
        completed_reservation = store.get(rid, record["reservation_key"], {})
        if (engine.recovery_policy.completed_outcome(rid, record["permit"], action="recheck") != record["outcome"]
                or completed_reservation.get("phase") != "completed"
                or completed_reservation.get("outcome") != record["outcome"]):
            raise StateConflict("Runtime inspection lost its completed action outcome")
        with verification_source(engine, rid, journal) as (work, _environment):
            engine._task_design_context(rid, work)
            engine._task_approval_context(rid, work, record.get("request", {}))
        if record["phase"] != "completed":
            raise StateConflict("Recorded runtime inspection " + record["phase"] + "; no automatic repeat or author",
                                phase="runtime", evidence_refs=[key])
        return record["result"]
    permit = engine.recovery_policy.validate_consumption(rid, record["permit"], expected={"recheck"})
    if permit != record["permit_record"]:
        raise StateConflict("Runtime inspection permit changed")
    reservation = store.get(rid, record["reservation_key"])
    expected_phase = "reserved" if record["phase"] == "reserved" else "started"
    if reservation != {**record["reservation"], "phase": expected_phase}:
        raise StateConflict("Runtime inspection reservation changed")
    with verification_source(engine, rid, journal) as (work, environment):
        engine._task_design_context(rid, work)
        context = dict(store.get(rid, "candidate/readme", {}).get("request", {}))
        context.update(engine._task_approval_context(rid, work, context))
        commands = engine._candidate_checks(plan, work)
        binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
        with execution_scope(binding, candidates):
            if record["phase"] == "reserved":
                started = {**reservation, "phase": "started"}
                record = _save(service, rid, key, record, {**record, "phase": "checking"}, journal,
                    guards={record["reservation_key"]: reservation, record["permit"]: permit,
                        "recovery/delivery-recheck-active": record["reservation_key"]},
                    updates={record["reservation_key"]: started})
                reservation = started
            if "checks" not in record:
                checks = await engine._checks(rid, commands, work, environment, phase="reintegration", operation=key)
                record = _save(service, rid, key, record, {**record, "checks": [row.model_dump() for row in checks]}, journal)
            checks = [CheckResult.model_validate(row) for row in record["checks"]]
            if not passed(checks):
                return _terminal(service, rid, journal, owner_key, pending, key, record, ref, reservation, permit)
            observation = engine._require_candidate_evidence(rid, commands, checks, work, environment,
                phase="reintegration", expected_source=journal["candidate_binding"]["source_hash"])
            try:
                visuals = (await CandidateFinal(engine).browser(rid, ref, plan.preview, environment, operation=key)
                           if plan.preview else [])
            except PrototypeBrowserError as exc:
                record = _save(service, rid, key, record,
                    {**record, "visuals": exc.results, "browser_error": str(exc)}, journal)
                return _terminal(service, rid, journal, owner_key, pending, key, record, ref, reservation, permit)
            if "request" not in record:
                context.update(engine._task_design_context(rid, work))
                context.update(project=engine.contexts.build(work), evidence=record["checks"], implemented_visuals=visuals,
                    verification_contract=engine._verification_contract(commands), verification_observation=observation,
                    source_history=SourceHistory(engine).collect_plan(rid, work, plan),
                    preview_contracts=PreviewEvidence(engine).contracts(rid, plan), runtime_recheck=feedback)
                record = _save(service, rid, key, record, {**record, "request": context, "visuals": visuals}, journal)
            evidence = ReviewEvidence(store)
            if not evidence.retain(rid, "delivery/review-evidence", record["checks"]):
                raise StateConflict("Runtime inspection diagnostics are unavailable; no automatic execution replay")
            review = await engine._invoke("verify", record["request"], ReviewResult, work, rid, key + "/review",
                fresh=True, interactive_retry=False, workspace_access=WorkspaceAccess(mode="read_only",
                    purpose="final_review", candidate=ref, input_seal=ref.seal))
            service.require_inputs(rid, journal, pending)
            engine._task_approval_context(rid, work, record["request"])
            engine._task_design_context(rid, work)
            return _terminal(service, rid, journal, owner_key, pending, key, record, ref, reservation, permit, review=review)
