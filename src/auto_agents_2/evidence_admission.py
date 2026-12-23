"""Finite controller evidence capabilities, not a language for business assertions.

The controller checks declared mappings. Independent review still has to detect
omitted mappings, misattributed requirements and prose outside a capability.
"""
from __future__ import annotations

from .errors import AA2Error
from .faults import HumanIntervention, HumanRequirement
from .models import EvidenceContract, EvidencePlanReview, parse_plan
from .util import digest


def capability_catalog(*, shared_browsers=False):
    capabilities = [
        {"id": "installed_dependency_snapshot", "version": 1, "producer": "EnvironmentManager",
         "stage": "environment", "available": True,
         "observes": "Selected runtime and installed package identities, dependencies and actual installation provenance status.",
         "limits": "Not effective solver settings, future installability or guaranteed provenance when not_recorded."},
        {"id": "dependency_locks", "version": 1, "producer": "EnvironmentManager",
         "stage": "environment", "available": True,
         "observes": "Recorded pip/Conda installed locks and their hashes, bound to the prepared environment.",
         "limits": "Does not edit product lockfiles or collect global pins, channel priority or merged solver configuration."},
        {"id": "shared_product_browser_identity", "version": 1, "producer": "EnvironmentManager",
         "stage": "environment", "available": bool(shared_browsers),
         "observes": "Verified shared browser artifact identity and selected product driver binding when installed.",
         "limits": "Requires shared caching and a selected product browser. Prototype browser is not product evidence."},
        {"id": "test_file_attachments", "version": 1, "producer": "VerificationService",
         "stage": "verification", "available": True,
         "observes": "Files actually collected under the configured attachment policy, with source and content identity.",
         "limits": "Memory-only body, paths, counts or capture completion alone do not prove required content."},
    ]
    body = {"version": 1, "capabilities": capabilities,
            "not_collected": ["effective_solver_configuration"],
            "authority": "Controller protocol only. Availability is not successful production or acceptance."}
    return {**body, "hash": digest(body)}


def current_catalog(value):
    return any(value == capability_catalog(shared_browsers=enabled) for enabled in (False, True))


def requirement_source(get):
    capture, specification = get("capture"), get("clarify")
    if not capture or not specification or not capture.get("artifact", {}).get("hash"):
        raise AA2Error("Evidence admission requires the retained original capture and specification")
    body = {"version": 1, "capture_hash": capture["artifact"]["hash"],
            "specification_hash": digest(specification),
            "requirement_ids": sorted(r["id"] for r in specification.get("requirements", []))}
    from .clause_migration import slot
    rows = specification.get("acceptance_schedule")
    if rows is None:
        rows = (get(slot(specification)) or {}).get("clauses")
    external = {r["requirement_id"] for r in rows or [] if r["evidence"] == "external" and r["due"] in {"develop", "verify"}}
    if external:
        body["external_requirements"] = sorted(external)
    return {**body, "hash": digest(body)}


def current_requirement_source(value):
    if not isinstance(value, dict):
        return False
    body = {key: item for key, item in value.items() if key != "hash"}
    external = body.get("external_requirements", [])
    if not isinstance(external, list) or not all(isinstance(x, str) and x in body.get("requirement_ids", []) for x in external):
        return False
    return (set(body) - {"external_requirements"} == {"version", "capture_hash", "specification_hash", "requirement_ids"}
            and body["version"] == 1 and isinstance(body["requirement_ids"], list)
            and digest(body) == value.get("hash"))


def admission_context(get, *, shared_browsers=False):
    from .check_production import PROTOCOL_KEY, accepted_projection, active_receipt, protocol
    from .contract_reentry import admission_previous
    previous = admission_previous(get)
    return {"controller_evidence_capabilities": capability_catalog(shared_browsers=shared_browsers),
            "evidence_requirement_source": requirement_source(get), PROTOCOL_KEY: protocol(),
            "accepted_check_production": accepted_projection(active_receipt(get, previous))}


def empty_contract(context):
    """Explicit no-controller-evidence mapping; never a production default."""
    return EvidenceContract(catalog_hash=context["controller_evidence_capabilities"]["hash"],
                            source_binding=context["evidence_requirement_source"]["hash"], obligations=[])


def _value(plan, row):
    if row.target in {"acceptance", "checks"}:
        tasks = {task.id: task for task in plan.tasks}
        if row.task_id not in tasks:
            raise AA2Error("Evidence obligation names an unknown task")
        values = getattr(tasks[row.task_id], row.target)
    else:
        if row.task_id:
            raise AA2Error("Global evidence obligation cannot name a task")
        values = getattr(plan, row.target)
    if row.index >= len(values):
        raise AA2Error("Evidence obligation target index is out of range")
    value = values[row.index]
    return value.model_dump() if hasattr(value, "model_dump") else value


def validate_obligations(plan, context):
    """Reject stale mappings; return unsupported declarations for source review.

    Unknown capabilities remain proposals and cannot be accepted. Allowing their
    independent source review is necessary to distinguish a real user blocker
    from a model-derived bad technical choice; it is not a waiver.
    """
    contract = plan.evidence_contract
    catalog, source = (context.get(k) for k in
                       ("controller_evidence_capabilities", "evidence_requirement_source"))
    if contract is None:
        raise AA2Error("New plan candidates require an explicit evidence_contract; legacy approval is not new admission")
    if (not current_catalog(catalog) or not current_requirement_source(source)
            or contract.catalog_hash != catalog["hash"] or contract.source_binding != source["hash"]):
        raise AA2Error("Evidence contract has a missing or stale capability/source binding")
    capabilities = {row["id"]: row for row in catalog["capabilities"]}
    stages = {name: i for i, name in enumerate(("plan", "implementation", "environment", "verification", "final_review"))}
    seen, targets, unsupported = set(), set(), []
    for row in contract.obligations:
        value = row.value.model_dump() if hasattr(row.value, "model_dump") else row.value
        target = (row.target, row.task_id, row.index, row.capability)
        if row.id in seen or target in targets or value != _value(plan, row):
            raise AA2Error("Evidence obligation has a duplicate identity or stale target/value")
        seen.add(row.id)
        targets.add(target)
        if not set(row.requirement_ids) <= set(source["requirement_ids"]):
            raise AA2Error("Evidence obligation cites unknown original requirement IDs")
        if row.task_id:
            task = next(task for task in plan.tasks if task.id == row.task_id)
            if not set(row.requirement_ids) <= set(task.requirement_ids):
                raise AA2Error("Evidence obligation source is outside its task's declared requirement coverage")
        cap = capabilities.get(row.capability)
        if (cap is None or not cap["available"] or row.capability_version != cap["version"]
                or row.producer != cap["producer"] or row.production_stage != cap["stage"]
                or stages[row.required_stage] < stages[row.production_stage]):
            unsupported.append(row.id)
    required = set(source.get("external_requirements", []))
    mapped = {req for row in contract.obligations if row.capability == "test_file_attachments"
              and row.target in {"checks", "final_checks"} for req in row.requirement_ids}
    if required - mapped:
        raise AA2Error("External acceptance needs a declared check collecting actual result attachments for "
                       + ", ".join(sorted(required - mapped)))
    return unsupported


def preserve_obligations(previous, candidate, patch, *, source_correction=None):
    """Metadata must not grant a second route for removing accepted obligations."""
    before = previous.evidence_contract
    if before is None:
        return
    after = candidate.evidence_contract
    if after is None:
        raise AA2Error("Evidence contract cannot be downgraded to legacy format")
    new = {r.id: r for r in after.obligations}
    corrections = {(r.target, r.task_id, r.index) for r in patch.contract_corrections}
    corrections |= {("acceptance", r.task_id, r.acceptance_index) for r in patch.timing_corrections}
    for row in before.obligations:
        replacement = new.get(row.id)
        if replacement == row:
            continue
        if (row.target, row.task_id, row.index) not in corrections:
            raise AA2Error("Evidence obligation change requires a formal mapped contract/timing correction")
        if row.origin != "model_derived" and (replacement is None or replacement.origin != row.origin
                or replacement.requirement_ids != row.requirement_ids):
            from .review_authority import source_text
            value = _value(previous, row)
            # A prior origin label is not human authorship. Reattribution is
            # restricted to a controller-bound dispute, an exact formal old/new
            # correction, the same obligation ID and all original goal mappings.
            allowed = (source_correction and source_correction.get("previous") == previous.model_dump()
                and source_correction.get("owner") == "plan"
                and source_text(value) in source_correction.get("clauses", []) and replacement is not None
                and any(all(binding.get(k) == v for k, v in {
                    "target": row.target, "task_id": row.task_id, "index": row.index,
                    "value_hash": digest(value)}.items())
                    for binding in source_correction.get("mapped_clauses", []))
                and replacement.origin == "model_derived" and replacement.requirement_ids == row.requirement_ids
                and any(c.target == row.target and c.task_id == row.task_id and c.index == row.index
                        for c in patch.contract_corrections))
            if not allowed:
                raise AA2Error("Evidence correction cannot remove or reattribute a user/unknown obligation")


def validate_admission_review(plan, review, context, *, allow_user_blocker=True):
    data = review.model_dump() if hasattr(review, "model_dump") else review
    # Composite patch reviews also carry separately validated timing/contract judgments.
    verdict = EvidencePlanReview.model_validate({k: v for k, v in data.items()
                                               if k not in {"timing_reviews", "contract_reviews"}})
    assessment = verdict.evidence_assessment
    from .check_production import validate_review
    validate_review(plan, verdict, context)
    unsupported = validate_obligations(plan, context)
    authority = None
    if verdict.authority is not None or context.get("controller_review_basis"):
        from .review_authority import validate_review
        authority = validate_review(verdict, context.get("controller_review_basis"))
        if set(context["controller_review_basis"]["unsupported"]) != set(unsupported):
            raise AA2Error("Authority review does not cover the actual unsupported obligations")
        if verdict.approved:
            from .contract_reentry import preserve_production
            preserve_production(plan, verdict, context, authority)
    if (assessment.candidate_hash != digest(plan.model_dump())
            or assessment.catalog_hash != context["controller_evidence_capabilities"]["hash"]
            or assessment.source_binding != context["evidence_requirement_source"]["hash"]):
        raise AA2Error("Evidence review is not bound to this exact candidate, source and capability version")
    confirmed = set(assessment.unsupported_user_obligations)
    user_rows = {r.id for r in plan.evidence_contract.obligations if r.origin == "user"}
    if not confirmed <= set(unsupported) & user_rows:
        raise AA2Error("Evidence review claims an unsupported user obligation without its exact source mapping")
    grounded_gaps = ({r.obligation_id for r in authority.obligations if r.disposition == "genuine_gap"}
                     if authority else confirmed)
    if (unsupported and set(unsupported) <= grounded_gaps and assessment.origins_accurate
            and assessment.mapping_complete and allow_user_blocker):
        raise HumanIntervention(HumanRequirement(kind="external_input",
            reason="A source-reviewed user evidence requirement has no supported producer: " + ", ".join(sorted(grounded_gaps)),
            action="Resolve the missing capability or explicitly clarify the original requirement; preserve the candidate and source.",
            resume_condition="Recheck the actual capability and source through plan admission. Confirmation cannot waive this gate.",
            evidence_refs=["capture", "clarify"]), reason_code="evidence_capability_unavailable", phase="plan")
    if (unsupported or not verdict.approved or confirmed or not all((assessment.mapping_complete,
            assessment.origins_accurate, assessment.capabilities_sufficient, assessment.requirements_preserved))):
        raise AA2Error("Evidence admission rejected: unsupported declarations or incomplete independent semantic review; "
                       "preserve user requirements and formally correct model-derived clauses. Unsupported: " + ", ".join(unsupported))


def admission_record(plan, review, context, *, previous=None, patch=None, affected=(), reopen=(), coverage=None):
    body = {"version": 1, "context": {k: context[k] for k in
            ("controller_evidence_capabilities", "evidence_requirement_source")},
            "candidate_hash": digest(plan.model_dump()), "review_hash": digest(review.model_dump()),
            "previous_hash": digest(previous.model_dump()) if previous else None,
            "patch_hash": digest(patch.model_dump()) if patch else None,
            "affected": sorted(affected), "reopen": sorted(reopen), "coverage": coverage}
    from .check_production import PROTOCOL_KEY
    if PROTOCOL_KEY in context:
        body["context"].update({key: context.get(key) for key in (PROTOCOL_KEY, "accepted_check_production")})
        production = review.evidence_assessment.check_production
        body["check_production"] = production.model_dump() if production else None
    if context.get("controller_review_basis"):
        body["authority"] = context["controller_review_basis"]
    return {**body, "binding": digest(body)}


def requires_admission(journal):
    return ("evidence_admission" in journal or "evidence_assessment" in journal.get("review", {})
            or any("evidence_contract" in journal.get(key, {}) for key in ("plan", "previous_plan", "patch")))


def validate_admission_journal(journal, get, *, shared_browsers=False, design_impact=None):
    candidate_data, patch_data = journal["plan"], journal["patch"]
    record = journal.get("evidence_admission")
    if not requires_admission(journal):
        return  # Existing prepared legacy records retain their original strict validators.
    if not record or not candidate_data.get("evidence_contract") or not patch_data.get("evidence_contract"):
        raise AA2Error("Prepared evidence contract is missing its admission record or patch contract")
    from .plan_revision import (
        EvidencePatchReview,
        apply_patch,
        parse_plan_patch,
        valid_coverage_receipt,
    )
    context = admission_context(get, shared_browsers=shared_browsers)
    from .check_production import PROTOCOL_KEY, REQUIRED_KEY, journal_affected
    if PROTOCOL_KEY not in record.get("context", {}):
        if get(REQUIRED_KEY):
            raise AA2Error("Prepared admission cannot downgrade the active check production protocol")
        # Frozen pre-upgrade approval: retain original source/capability validation.
        context.pop(PROTOCOL_KEY)
        context.pop("accepted_check_production")
    if record.get("context") != context:
        raise AA2Error("Prepared evidence admission source/capability context is stale")
    if record.get("authority") or journal.get("review", {}).get("authority"):
        from .review_authority import validate_journal_authority
        validate_journal_authority(journal, get)
        context["controller_review_basis"] = record["authority"]
    previous = parse_plan(journal["previous_plan"])
    patch = parse_plan_patch(patch_data)
    coverage = record.get("coverage") if previous.mode == "verification_only" else None
    coverage_verified = False
    if previous.mode == "verification_only":
        coverage_verified = valid_coverage_receipt(journal, get, coverage or {})
        if not coverage_verified:
            raise AA2Error("Evidence admission coverage proof changed before activation")
    from .recording_recovery import journal_scope
    from .review_authority import plan_source_correction
    candidate, affected, reopen = apply_patch(previous, patch, journal["base_revision"], set(patch.failure_ids),
        {t.id: t.origin_id for t in previous.tasks}, coverage_verified=coverage_verified,
        source_correction=plan_source_correction(get, previous), recording_scope=journal_scope(journal, get),
        generator_gap=journal.get("generator_input_gap"))
    if journal.get("delivery_design_reentry"):
        from .plan_proposals import DesignPlanReview
        if design_impact is None or design_impact.get("unassigned_repair_obligations"):
            raise AA2Error("Design-plan admission requires its verified complete controller impact")
        review = DesignPlanReview.model_validate(journal["review"])
        admission_view = EvidencePatchReview.model_validate(review.model_dump(exclude={
            "design_impact", "proposed_impact_hash"}))
    else:
        if design_impact is not None:
            raise AA2Error("Ordinary plan admission cannot borrow design-transition impact")
        review = EvidencePatchReview.model_validate(journal["review"])
        admission_view = review
    validate_admission_review(candidate, admission_view, {**context, "previous_plan": previous.model_dump(),
        "patch": patch.model_dump()}, allow_user_blocker=False)
    affected |= journal_affected(previous, candidate, journal)
    if design_impact is not None:
        affected |= set(design_impact["affected"])
        reopen |= set(design_impact["repair"])
    expected = admission_record(candidate, review, context, previous=previous, patch=patch,
                                affected=affected, reopen=reopen, coverage=coverage)
    if (record != expected or candidate.model_dump() != candidate_data
            or set(journal["affected"]) != affected or set(journal["reopen"]) != reopen):
        raise AA2Error("Prepared evidence admission does not match its reviewed candidate and invalidation")


def evidence_instructions(purpose, context=None):
    if purpose not in {"design", "plan", "plan_patch", "implement", "implementation", "test_changes", "verify", "recovery_diagnosis", "decision"}:
        return ""
    from .plan_proposals import instructions
    from .prompt_rules import needs_ui_guidance

    context = context or {}
    attachments = (
        "For Playwright file evidence, verify actual PNG/JSON/download bytes in the controller output directory. "
        "Respect controller_attachment_capture budgets. Preserve an adopted testInfo.outputPath and "
        "testInfo.attach(path) method and count physical copies. Metadata alone cannot prove capture. "
        "Never drop evidence or change adopted methods to fit limits. Never attach credentials/private data.")
    if purpose not in {"plan", "plan_patch"}:
        if (purpose in {"implementation", "test_changes", "verify"}
                and not needs_ui_guidance(context, purpose) and not context.get("controller_recording_recovery")):
            attachments = (
                "For required attachments check actual bytes and the capture policy, including physical copies. "
                "Retain required evidence and methods. Never attach credentials/private data.")
        return ("\nUse controller_evidence_capabilities when supplied. Availability does not prove production. "
                "Preserve actual command, file and evidence obligations. Missing required evidence prevents approval. "
                "Keep lock changes under protected review. " + attachments)
    proposal_instructions = instructions(context) if purpose == "plan_patch" else ""
    controlled = "controller_answer_positions" in context
    mapping_rule = ("Select the check indexes which support each named acceptance position. " if controlled else
                    "Use zero-based indexes and complete command snapshots. ")
    contract_binding = (" using the frozen capability catalog, mapping every controller evidence " if controlled else
                        " with the supplied catalog/source hashes, mapping every controller evidence ")
    review_binding = ("Review the exact supplied candidate and " if controlled else
                      "Review must bind candidate_hash to the supplied candidate digest, ")
    declaration = ("New PlanResult/PlanPatch must include a complete evidence_contract" if not proposal_instructions else
                   "The materialized complete candidate must include an evidence_contract")
    return (proposal_instructions + "\nCheck production closure: independent plan/PlanPatch review must include evidence_assessment.check_production "
            "using controller_check_production. Map EVERY existing task acceptance and final_checks entry exactly once. "
            f"{mapping_rule}A task producer must be one of that task's checks; "
            "do not confuse available runtime_prepare with a scheduled task check, or demand every final command at every task. "
            "Classify semantic/source/environment review separately; never use review-only to waive an actual build, tsc, test "
            "or attachment requirement. Mapping identifies existing obligations only, not new requirements. Unknown semantic "
            "coverage remains for independent judgment; controller validates identities and actual production. "
            "Preserve prior command/file obligations unless the existing formal clause correction authorizes their revision. "
            "Attachment formats png/json refer to actual archived bytes, not names or counts.\n"
            f"\nFinite evidence admission: use controller_evidence_capabilities when supplied. {declaration}{contract_binding}"
            "obligation to its exact clause or full command. An explicit empty list requires independent completeness review; "
            "it cannot hide a user requirement. Unknown capability must be declared, never invented or silently dropped. "
            f"Do not mislabel a requirement as model-derived. {review_binding}"
            "check mapping completeness, origins, capability sufficiency and substantive preservation. Capability availability "
            "does not prove installability or successful evidence collection. EnvironmentManager consumes frozen product locks; "
            "the task author proposes lock edits through protected review.\n" + attachments)
