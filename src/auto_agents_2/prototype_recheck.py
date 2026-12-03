"""Refresh automatic prototype evidence without regenerating an approved design."""
from __future__ import annotations

import re
from pathlib import Path

from .approvals import prototype_identity
from .faults import StateConflict
from .issues import IssueLedger
from .models import ReviewResult, parse_document
from .prototype_review import PrototypeReview, review_valid
from .recovery import FailureRecord
from .util import digest
from .workspace import tree_hash


def recover_missing_page_scope(engine, rid, replan, integration):
    """Retire an obsolete browser replan so the normal scope check can run."""
    from .candidate_prototype import KEY, CandidatePrototype, missing_page_scope
    from .candidate_workspace import CandidateRef

    store = engine.store
    if (replan.get("stage") != "prototype" or replan.get("reason") != "Prototype has no HTML pages"
            or not replan.get("controller_owned") or replan.get("granted")
            or any(replan.get(key) for key in ("permit", "correction_permit", "correction_request", "supersede_keys"))
            or store.get(rid, "plan") is not None or store.get(rid, "recovery/active")):
        return False
    pending = store.get(rid, KEY, {})
    if (pending.get("output_protocol") != "workspace-files-v1" or pending.get("phase") != "sealed"
            or not pending.get("report") or not pending.get("browser_started")
            or pending.get("review") or pending.get("integrated")):
        return False
    ref = CandidateRef.model_validate(pending["candidate"])
    candidate = CandidatePrototype(engine)
    if not missing_page_scope(pending["spec"]["allowed_paths"], Path(ref.source)):
        return False
    candidate.require_inputs(rid, integration, pending)
    document = parse_document(pending["document"])
    old = engine.artifacts.json(pending["report"])
    if (old.get("error") != replan["reason"] or old.get("results") != [] or pending.get("visuals") != []
            or old.get("version") != pending["browser_version"] or document.browser_actions
            or not candidate.browser_report_matches(old, pending, ref, document)
            or pending["browser_started"] != candidate.candidates.execution_binding(ref, []).model_dump()
            or pending["fingerprint"] != engine._prototype_hash(Path(ref.source))):
        raise StateConflict("Missing prototype page scope lost its exact failed browser observation")
    assessment = store.get(rid, "clarify")
    if pending["spec"]["contracts"]["specification"] != digest(assessment):
        raise StateConflict("Missing prototype page scope lost its accepted specification")
    failure = engine._upstream_replan_failure(replan)
    cycle = engine.recovery_policy.cycle_id(failure, {"attempt": replan["evaluation"]})
    authorization = digest([cycle, "controller-replan"])
    permit_key = "recovery/permits/" + authorization
    question_key = "recovery-cycle/" + authorization
    questions = store.decision_questions(rid, [f"replan-stalled/{replan['evaluation']}", question_key])
    if store.get(rid, permit_key) is not None or any(question["answer"] is not None for question in questions):
        return False
    store.recover_task_replan(rid, replan, KEY, pending, pending,
        "recovery/prototype-page-scope/" + digest(pending["report"]),
        {"replan": replan, "report": pending["report"], "outcome": "scope_correction_required"},
        "prototype.scope_reassessed", guards={"plan": None, "recovery/active": None, "clarify": assessment,
            permit_key: None, "prototype_browser_report": pending["report"]},
        authority_sources=pending["authority_sources"], questions=questions, additional_question_keys=[question_key])
    return True


async def recover_missing_headless_shell(engine, rid, replan, integration):
    """Reobserve the sealed candidate behind an obsolete missing-shell replan."""
    from .candidate_prototype import KEY, CandidatePrototype
    from .candidate_workspace import CandidateRef, execution_scope

    store = engine.store
    if (replan.get("stage") != "prototype" or not replan.get("controller_owned")
            or replan.get("granted") or replan.get("permit") or replan.get("correction_request")
            or replan.get("supersede_keys") or store.get(rid, "plan") is not None):
        return False
    first_line = replan["reason"].split("\n", 1)[0]
    cache = store.root / "cache/browsers"
    if not re.fullmatch(re.escape(f"Prototype browser startup failed: BrowserType.launch: Executable doesn't exist at {cache}/")
                        + r"chromium_headless_shell-[0-9]+/(?:chrome-linux/headless_shell|"
                          r"chrome-headless-shell-linux(?:64|-arm64)/chrome-headless-shell)", first_line):
        return False
    pending = store.get(rid, KEY, {})
    if (not pending.get("report") or not pending.get("browser_started") or pending.get("phase") != "sealed"
            or pending.get("review") or pending.get("integrated")):
        raise StateConflict("Missing headless shell replan lost its original unreviewed candidate")
    candidate = CandidatePrototype(engine)
    ref = CandidateRef.model_validate(pending["candidate"])
    document = parse_document(pending["document"])
    old = engine.artifacts.json(pending["report"])
    if (old.get("error") != replan["reason"] or old.get("results") != []
            or pending.get("visuals") != [] or old.get("version") != pending.get("browser_version")
            or not candidate.browser_report_matches(old, pending, ref, document)):
        raise StateConflict("Missing headless shell replan lost its exact failed browser report")
    candidate.require_inputs(rid, integration, pending)
    binding = candidate.candidates.execution_binding(ref, [])
    work = Path(ref.source)
    if binding.model_dump() != pending["browser_started"] or engine._prototype_hash(work) != pending["fingerprint"]:
        raise StateConflict("Missing headless shell recheck lost its sealed source or execution binding")
    questions = store.decision_questions(rid, [f"replan-stalled/{replan['evaluation']}"])
    report_ref = store.get(rid, "prototype_browser_report")
    report = engine.artifacts.json(report_ref) if report_ref and report_ref != pending["report"] else {}
    if (not candidate.browser_report_matches(report, pending, ref, document)
            or report.get("version") != engine.browser_check_version() or report.get("failure_kind") == "browser_startup"):
        with execution_scope(binding, candidate.candidates):
            report = await engine._prototype_browser_report(rid, work, document)
        report_ref = store.get(rid, "prototype_browser_report")
    candidate.require_inputs(rid, integration, pending)
    version = engine.browser_check_version()
    if not candidate.browser_report_matches(report, pending, ref, document) or report.get("version") != version:
        raise StateConflict("Headless shell recheck did not produce an exact candidate browser report")
    actions = document.model_dump()["browser_actions"]
    if not report["error"] and not engine.approvals.browser_report_current(
            report, prototype_identity(work, actions), actions, version,
            expected_routes=engine.approvals.routes(work, actions)):
        raise StateConflict("Headless shell recheck produced incomplete browser evidence")
    updated = {**pending, "report": report_ref, "visuals": report["results"], "browser_version": report["version"]}
    store.recover_task_replan(rid, replan, KEY, pending, updated,
        "recovery/prototype-browser-startup/" + digest(pending["report"]),
        {"replan": replan, "previous_report": pending["report"], "current_report": report_ref,
         "outcome": "failed" if report["error"] else "verified"},
        "prototype.browser_reobserved", guards={"plan": None, "prototype_browser_report": report_ref},
        authority_sources=pending["authority_sources"], questions=questions)
    return True


async def recheck_prototype(engine, rid, work, permit_key, failure):
    prototype = engine.store.get(rid, "prototype", {})
    if prototype.get("output_protocol") == "workspace-files-v1":
        from pathlib import Path

        from .candidate_prototype import CandidatePrototype
        from .candidate_workspace import execution_scope
        ref = CandidatePrototype(engine).accepted_source(rid, work, prototype)
        with execution_scope(engine.authoring.candidates.execution_binding(ref, []), engine.authoring.candidates):
            return await _recheck_prototype(engine, rid, work, permit_key, failure,
                                            observation_work=Path(ref.source), candidate=ref)
    return await _recheck_prototype(engine, rid, work, permit_key, failure, observation_work=work)


async def _recheck_prototype(engine, rid, work, permit_key, failure, *, observation_work, candidate=None):
    store, approvals = engine.store, engine.approvals
    permit = store.get(rid, permit_key, {})
    binding = permit.get("prototype_binding")
    key = "recovery/prototype-rechecks/" + digest(permit_key)

    def require_binding():
        if (not binding or approvals.recheck_binding(rid, work) != binding
                or tree_hash(work) != permit["source_hash"]
                or digest(store.get(rid, "plan")) != permit["plan_hash"]
                or (store.get(rid, "delivery/journal") or {}).get("publication_started")):
            raise StateConflict("Prototype recheck inputs or human consent changed; preserve the candidate and evidence")
        if candidate is not None:
            from .candidate_prototype import CandidatePrototype
            if CandidatePrototype(engine).accepted_source(rid, work, store.get(rid, "prototype")) != candidate:
                raise StateConflict("Prototype recheck changed its original accepted source")

    require_binding()
    prototype = store.get(rid, "prototype")
    document = parse_document(prototype)
    actions = [a.model_dump() for a in document.browser_actions]
    saved = store.get(rid, key)
    if saved is None:
        saved = {"binding": binding, "source_hash": permit["source_hash"],
                 "previous_approval": store.get(rid, "prototype_approval", {}),
                 "unresolved_issues": IssueLedger(store, engine.artifacts).unresolved(rid)}
        store.checkpoint(rid, key, saved)
    if saved["binding"] != binding or saved["source_hash"] != permit["source_hash"]:
        raise StateConflict("Prototype recheck journal no longer matches its permit")
    if "report" not in saved:
        report = await engine._prototype_browser_report(rid, observation_work, document)
        require_binding()
        saved["report"] = engine.artifacts.put(report, "prototype-browser")
        store.checkpoint(rid, key, saved)
    report = engine.artifacts.json(saved["report"])
    if (report.get("version") != engine.browser_check_version() or report.get("source_hash") != binding["hash"]
            or report.get("actions_hash") != binding["actions_hash"]):
        raise StateConflict("Prototype recheck report no longer matches the approved contract or checker")
    basis, source = approvals.review_inputs(rid, work, actions, report["results"])
    if "review" in saved and not review_valid(saved["review"], basis, source):
        approvals.archive_review(rid, saved)
        saved.pop("review")
        saved.pop("phase", None)
        store.checkpoint(rid, key, saved)
    if saved.get("phase") == "verified":
        current = approvals.current(rid, work, actions, engine.browser_check_version())
        if current and current["review"] == saved["review"] and current["visuals"] == report["results"]:
            return None
        raise StateConflict("Completed prototype evidence changed before task dispatch")
    context = {"review_kind": "prototype", "prototype": prototype,
        "specification": store.get(rid, "clarify", {}), "browser_evidence": report["results"],
        "controller_browser_report": report, "unresolved_issues": saved["unresolved_issues"],
        "feedback": {"failure": failure.model_dump(), "previous_approval": saved["previous_approval"],
            "instruction": "Inspect the fresh images and executed actions against all original prototype findings "
                           "and the task's prototype prerequisite. Human consent is unchanged; production evidence "
                           "cannot resolve prototype findings. Retain every unresolved concern."},
        "project": engine.contexts.build(observation_work)}
    if not report["error"] and "review" not in saved:
        from .candidate_workspace import WorkspaceAccess
        access = (WorkspaceAccess(mode="read_only", purpose="prototype_review", candidate=candidate, input_seal=candidate.seal)
                  if candidate is not None else None)
        review = await engine._invoke("review", context, ReviewResult, observation_work, rid, key + "/review", fresh=True,
                                     interactive_retry=access is None, workspace_access=access)
        require_binding()
        saved["review"] = review.model_dump()
        store.checkpoint(rid, key, saved)
    review = saved.get("review", {})
    if review and not review["approved"]:
        engine._prototype_rejection(review, product_replan=False)
    evidence = {**binding, "review": review, "visuals": report["results"],
                "browser_version": engine.browser_check_version()}
    if report["error"] or not approvals.automation_current(evidence, binding, actions,
            engine.browser_check_version(), expected_routes=approvals.routes(work, actions), review_inputs=(basis, source)):
        return FailureRecord.create(kind="review" if review else "evidence", component="prototype_verification",
            origin_id=failure.origin_id, task_id=failure.task_id, step="prototype_recheck",
            obligations=failure.obligations, evidence_refs=[key], evidence={"prototype_browser_report": saved["report"],
                "review": review, "previous_failure": failure.model_dump()})
    require_binding()
    record = approvals.publish(rid, work, actions, binding["human"], review, report["results"], engine.browser_check_version())
    # Refresh only the prototype's issue scopes. Task acceptance still needs its
    # own independent review; passing production checks cannot close these issues.
    ledger = IssueLedger(store, engine.artifacts)
    for scope in ("prototype-review", "prototype-approval-review/" + binding["identity"]):
        ledger.record(rid, scope, PrototypeReview.model_validate(review), context)
    store.checkpoint(rid, key, {**saved, "approval": approvals.context(record, actions=actions), "phase": "verified"})
    return None


async def refresh_controller_download_gap(engine, rid, work, document, pending):
    """A normal retry of one bound, unapproved legacy controller gap.

    Existing prerequisite answers/counters authorize only reobservation. The
    negative review/report remain immutable history; no finding is waived.
    """
    from .engine import Replan
    from .faults import HumanIntervention
    from .prototype_downloads import download_capture_profile, valid_downloads
    from .prototype_review import PrototypeReview, review_valid

    rows = pending.get("visuals", [])
    if not rows or any("download_capture" in row for row in rows):
        return
    invocation = engine.store.get(rid, "invocation/prototype-review", {})
    old = pending.get("review") or invocation.get("result")
    if not old:
        return
    actions = document.model_dump()["browser_actions"]
    basis, source = engine.approvals.review_inputs(rid, work, actions, rows)
    if not review_valid(old, basis, source):
        return
    review = PrototypeReview.model_validate(old)
    if review.approved or not any(f.owner == "controller" and f.kind == "evidence_gap"
                                  and f.requested_capability == "unavailable" for f in review.findings):
        return
    try:
        engine._prototype_rejection(review)
    except HumanIntervention as boundary:
        error = boundary
    else:
        return
    profile = download_capture_profile()["hash"]
    expected = {"profile_hash": profile, "basis_hash": basis["hash"],
                "candidate_hash": basis["candidate_hash"], "review_hash": digest(old),
                "browser_version": engine.browser_check_version()}
    state = pending.get("download_capture_refresh")

    def require_old_report(ref):
        # The latest shared pointer is not historical provenance by itself.
        # Validate the complete report and its images against this exact old
        # review basis before retaining or exposing it.
        try:
            report = engine.artifacts.json(ref)
            version = pending["browser_version"]
            binding = {"hash": pending["fingerprint"], "actions_hash": digest(actions)}
            valid = (ref["kind"] == "prototype-browser"
                     and len(engine.artifacts.bytes(ref)) == ref["bytes"]
                     and report["results"] == rows
                     and basis["observations_hash"] == digest(report["results"])
                     and basis["candidate_hash"] == digest([binding["hash"], binding["actions_hash"]])
                     and engine.approvals.browser_report_current(report, binding, actions, version,
                         expected_routes=engine.approvals.routes(work, actions)))
        except (OSError, ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            raise StateConflict("Historical prototype report is missing or does not match its rejected review")
        return ref

    if state is None:
        old_report = require_old_report(engine.store.get(rid, "prototype_browser_report"))
        archived = engine.approvals.archive_review(rid, {
            "pending": pending, "invocation": invocation, "review": old, "basis": basis, "source": source,
            # Existing dependency expansion follows report, including its image
            # refs, into the ordinary compiled payload and selective read view.
            "report": {"artifact": old_report, "required_read": True},
            "reason": "Authorized passive-download profile reobservation; previous rejection is not resolved"})
        identity = digest([error.reason_code, error.phase, error.requirement.model_dump()])
        key = "prerequisite/" + identity
        state = {**expected, "previous": archived, "prerequisite": key, "identity": identity,
                 "attempt": engine.store.get(rid, key, 0)}
        pending["download_capture_refresh"] = state
        engine.store.checkpoint(rid, "prototype/pending", pending)
    if any(state.get(key) != value for key, value in expected.items()):
        raise StateConflict("Prototype download refresh inputs changed; preserve its original authorization")
    try:
        previous = engine.artifacts.json(state["previous"])
        original_pending = {key: value for key, value in pending.items() if key != "download_capture_refresh"}
        valid = (previous["pending"] == original_pending and previous["basis"] == basis
                 and previous["review"] == old and previous["source"] == source
                 and previous["report"]["required_read"] is True)
        old_report = previous["report"]["artifact"]
    except (OSError, ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        raise StateConflict("Historical prototype report lost its rejected-review binding")
    require_old_report(old_report)
    key, attempt = state["prerequisite"], state["attempt"]
    count = engine.store.get(rid, key, 0)
    if count == attempt:
        await engine._wait_prerequisite(rid, error)
        count = engine.store.get(rid, key, 0)
    # Crash after consuming the original answer does not require another answer.
    questions = engine.store.decision_questions(rid, [f"{key}/{attempt}"])
    if (count != attempt + 1 or len(questions) != 1 or questions[0]["artifact_hash"] != state["identity"]
            or questions[0]["answer"] != "y"):
        raise StateConflict("Prototype download refresh lost its exact consumed retry answer")
    if engine._prototype_hash(work) != pending["fingerprint"]:
        raise StateConflict("Prototype changed after download reobservation authorization")
    ref = state.get("report") or engine.store.get(rid, "prototype_browser_report")
    report = engine.artifacts.json(ref) if ref else None
    current = (isinstance(report, dict) and report.get("version") == expected["browser_version"]
               and report.get("source_hash") == pending["fingerprint"]
               and report.get("actions_hash") == digest(actions) and bool(report.get("results"))
               and all(row.get("download_capture", {}).get("profile_hash") == profile for row in report["results"]))
    binding = {"hash": pending["fingerprint"], "actions_hash": digest(actions)}
    if current and not valid_downloads(report["results"], engine.artifacts, binding, actions, expected["browser_version"]):
        raise StateConflict("Prototype download refresh report integrity changed")
    if not current:
        report = await engine._prototype_browser_report(rid, work, document)
        state["report"] = engine.store.get(rid, "prototype_browser_report")
        engine.store.checkpoint(rid, "prototype/pending", pending)
    if report["error"]:
        raise Replan("prototype", report["error"])
    if not all(row.get("download_capture", {}).get("profile_hash") == profile for row in report["results"]):
        raise StateConflict("Prototype download reobservation did not produce the authorized profile")
    # The changed observations produce a new normal review basis and invocation.
    # The saved old invocation is not deleted or accepted as the new review.
    pending["visuals"] = report["results"]
    pending["browser_version"] = expected["browser_version"]
    pending.pop("review", None)
    engine.store.checkpoint(rid, "prototype/pending", pending)
