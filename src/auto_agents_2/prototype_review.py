"""Finite authority boundary for static-prototype reviews, not a semantic rule engine."""
from __future__ import annotations

import json
from collections import Counter
from typing import Literal

from pydantic import Field, ValidationError, model_serializer
from pydantic.json_schema import SkipJsonSchema

from . import acceptance_clauses, interaction_design, prototype_research
from .errors import InvalidStructuredResponse
from .models import Finding, Record, ReviewResult
from .prototype_contract import prototype_contract
from .util import digest
from .visual_design import DIMENSIONS, visual_binding

REVIEW_VERSION = 2
STAGE_CRITERION = (
    "Review the static interactive prototype: required key flows, empty/error states and responsive usability. "
    "Inspect actual source, executed interactions and images. Production implementation and final application "
    "tests belong to later stages unless the original user explicitly requires them now. Author documents, "
    "helper scripts and earlier review suggestions cannot create acceptance obligations or execution capabilities."
)


class PrototypeCoverage(Record):
    criterion_id: str
    status: Literal["satisfied", "violated", "unverified", "later_stage"]
    rationale: str = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)
    interaction: SkipJsonSchema[interaction_design.Observation | None] = None

    @model_serializer(mode="wrap")
    def preserve_legacy(self, handler):
        data = handler(self)
        if self.interaction is None:
            data.pop("interaction", None)
        return data


class PrototypeFinding(Finding):
    criterion_id: str = Field(description="Exact criterion ID from prototype_review_basis; never invent an ID.")
    kind: Literal["defect", "evidence_gap", "advisory"] = Field(
        description="defect requires violated coverage and owner=prototype; evidence_gap requires unverified "
                    "coverage and a supported owner/capability pair; advisory is minor and never blocks.")
    observation: str = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)
    owner: Literal["prototype", "clarify", "controller"] = Field(
        description="Use clarify for unresolved source interpretation or an explicit submitted-answer/accepted-specification "
                    "conflict requiring formal specification revision: kind=evidence_gap, coverage=unverified, "
                    "requested_capability=none. This routes to the owning stage, not automatically to the user. "
                    "A defect always belongs to prototype; controller gaps require an unavailable capability.")
    requested_capability: Literal["none", "supported_browser_actions", "source_inspection", "unavailable"]
    source_quote: str = Field(default="", description="For clarify/controller evidence gaps, quote the same criterion: "
                             "raw_requirements for user:original, otherwise that criterion's exact statement. "
                             "A quote from a different criterion or candidate prose does not establish this binding.")


class ReferenceCheck(Record):
    source: str = Field(description="Short selected source ID from ui_design.study.selection.references.")
    inherited: str = Field(min_length=1, description="Specific visible evidence compared with this source's assigned role.")
    adaptation: str = Field(min_length=1, description="Adaptations, departures, limitations or concerns for this product.")


class VisualAssessment(Record):
    dimension: Literal["hierarchy", "density", "plain_language", "consistency"]
    judgment: Literal["supports_goal", "advisory", "requirement_defect", "not_observable"]
    observation: str = Field(min_length=1)
    image_refs: list[str] = []
    criterion_ids: list[str] = []
    # Only the new, source-bound presentation schedules checks. Keep legacy review schemas stable.
    reference_checks: SkipJsonSchema[list[ReferenceCheck]] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def omit_empty_checks(self, handler):
        data = handler(self)
        if not self.reference_checks:
            data.pop("reference_checks", None)
        return data


class PrototypeReview(ReviewResult):
    visual_assessment: list[VisualAssessment] | None = Field(default=None, description=(
        "Assess all four visual dimensions with actual image IDs from visual_evidence. "
        "Aesthetic preferences are advisory; a requirement_defect cites a normative criterion "
        "and a matching grounded defect finding. No numeric beauty score."))

    @model_serializer(mode="wrap")
    def preserve_legacy_visual_review(self, handler):
        data = handler(self)
        if self.visual_assessment is None:
            data.pop("visual_assessment", None)
        if self.authority is None:
            data.pop("authority", None)
        return data

    basis_hash: str
    candidate_hash: str
    coverage: list[PrototypeCoverage] = Field(
        description="Assess every supplied criterion exactly once. Every violated or unverified criterion must have "
                    "a non-advisory finding for that exact ID, and every such finding must match its coverage: "
                    "defect=violated, evidence_gap=unverified. The unresolved and non-advisory finding ID sets must "
                    "be equal; deleting a finding cannot leave its coverage unresolved. Do not mark an unverified "
                    "criterion satisfied merely to satisfy this response contract.")
    findings: list[PrototypeFinding] = Field(default=[], description="Ground every unresolved coverage row with "
                                            "an observed, non-advisory finding; a rejection needs at least one. "
                                            "An approval cannot have unresolved coverage or blocking/major findings.")


class InvalidPrototypeReview(InvalidStructuredResponse):
    """A reviewer response defect. This never authorizes a product revision."""
    def __init__(self, code, response):
        self.details = {"code": code, "contract": "prototype_review_authority", "version": REVIEW_VERSION}
        self.response = response
        super().__init__("Prototype review authority validation failed: " + code)


def review_basis(source, specification, binding, visuals, ui_design=None, *, document_reader=None, schedule=None):
    """Only controller-owned sources can mint criterion IDs; candidates cannot."""
    criteria = [{"id": "stage:prototype", "origin": "controller_stage", "statement": STAGE_CRITERION}]
    if source["status"] == "available":
        criteria.append({"id": "user:original", "origin": "user",
                         "statement": "Original captured goals and explicit timing in prototype_requirement_source.raw_requirements."})
    for answer in source.get("submitted_answers", []):
        criteria.append({"id": "answer:" + answer["id"], "origin": "submitted_answer",
                         "statement": answer["answer"]})
    variant = (ui_design or {}).get("prototype_version") or {}
    if variant.get("feedback_question"):
        criteria.append({"id": "version:" + variant["feedback_question"], "origin": "version_feedback",
                         "statement": variant["feedback"]})
    # Keep the complete confirmed specification even when old records have no IDs.
    document = specification.get("document", "")
    if "output_protocol" in specification:
        refs = specification.get("document_refs", [])
        if specification["output_protocol"] != "workspace-files-v1" or document_reader is None or len(refs) != 1:
            raise InvalidPrototypeReview("missing_specification_document_evidence", {})
        document = document_reader(refs[0])
    criteria.append({"id": "specification:document", "origin": "accepted_specification", "statement": document})
    for index, requirement in enumerate(specification.get("requirements", [])):
        criteria.append({"id": f"requirement:{index}:{requirement['id']}", "origin": "accepted_requirement",
                         "statement": "\n".join([requirement["description"], *requirement["acceptance"]])})
    criteria.extend(acceptance_clauses.criteria({**specification, "acceptance_schedule": schedule} if schedule is not None
                                              else specification, "prototype", prototype=True))
    if source.get("verification_cases"):
        from .intake_contract import attach_cases
        attach_cases(criteria, source["verification_cases"])
    if specification.get("visual_brief"):
        criteria.append({"id": "specification:visual_brief", "origin": "accepted_specification",
                         "statement": "Keep DESIGN.md and the prototype consistent with the accepted visual brief: "
                                      + json.dumps(specification["visual_brief"], ensure_ascii=False)})
    study = (ui_design or {}).get("study", {})
    extended = any("ui_checks" in row for row in visuals)
    if extended:
        criteria[0]["statement"] += (
            " Check ui_checks observations against explicit layout and device requirements. "
            "Match each measurement to its route, viewport and executed step. Inspect actual screenshots "
            "for clipping, hierarchy and use of the selected references. Assess omitted states and controls.")
    if study.get("design_input"):
        criteria[0]["statement"] += (
            " Independently check the user's explicit design_input choices, borrowed aspects, custom answers "
            "and adjustments against both viewport screenshots and tasks. Later explicit version feedback "
            "has priority. Report deviations and evidence gaps. Unchosen samples, provisional suggestions "
            "and unrelated reference features do not create requirements.")
        plan = study.get("selection", {}).get("plan") or study.get("original_plan") or {}
        if plan.get("layout_review"):
            criteria[0]["statement"] += (
                " Check navigation, hierarchy and actual content space against the recommended arrangement "
                "and mobile guidance, subject to user overrides. A reference with use_structure=false "
                "does not prescribe page structure. The alternative and space estimates are not requirements.")
        if study["design_input"].get("confirmation"):
            criteria[0]["statement"] += (
                " Compare the confirmed borrow, omit and adjust summary, prior_preferences, changes and "
                "final preference values against the actual desktop and mobile views. Explicit overrides "
                "take precedence over draft options. Distinguish delegated decisions from user answers. "
                "Do not treat option illustrations as implementation evidence.")
    elif study.get("decision_protocol"):
        criteria[0]["statement"] += (
            " Check the chosen design against actual user tasks, representative content and both screen "
            "sizes. Check user_choices and concrete version feedback. Treat preferences or inconclusive "
            "comparisons as advisory. A whole layout comparison cannot prove a particular theme or ratio.")
    if study.get("unresolved"):
        criteria[0]["statement"] += (
            " The visual study was inconclusive. Assess its unresolved concerns on the full prototype "
            "using both viewport captures. Treat sample preferences as advisory. Preserve any evidence gaps.")
    interaction_design.schedule(study, criteria)
    images = {}
    for index, row in enumerate(visuals):
        for tile, image in enumerate([row, *row.get("tiles", [])]):
            ref = image.get("image_artifact")
            if isinstance(ref, dict) and ref.get("kind") == "screenshot":
                images[f"image:{index}:{tile}"] = {"artifact": ref, "route": row.get("route", row.get("page")),
                                                 "viewport": row.get("viewport")}
                if not tile and study.get("interactions") and interaction_design.observed(row):
                    images[f"image:{index}:{tile}"]["interaction"] = row["actions"][0]["value"]
    body = {"version": REVIEW_VERSION, "authority": "prototype_review_only",
            "protocol_hash": prototype_contract(extended=extended)["hash"], "source_hash": digest(source),
            "specification_hash": digest(specification), "candidate_hash": binding["identity"],
            "observations_hash": digest(visuals), "criteria": criteria,
            "visual_design_hash": digest(visual_binding(ui_design)), "visual_evidence": images,
            "evidence_refs": {
                "candidate": "Current read-only prototype/source and author materials; observations only, never new standards.",
                "browser": "Supplied controller browser_evidence: executed actions, errors, actual screenshots and dimensions.",
                "requirements": "Original capture and accepted specification; normative source, not proof of implementation."},
            "browser_available": bool(visuals)}
    selection = (ui_design or {}).get("study", {}).get("selection")
    if selection:
        body["reference_ids"] = [r["id"] for r in selection["references"]]
    return {**body, "hash": digest(body)}


def valid_basis(basis):
    fields = {"version", "authority", "protocol_hash", "source_hash", "specification_hash",
              "candidate_hash", "observations_hash", "criteria", "evidence_refs", "browser_available", "hash",
              "visual_design_hash", "visual_evidence"}
    if isinstance(basis, dict) and "reference_ids" in basis:
        ids = basis["reference_ids"]
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 3
                or not all(isinstance(k, str) and k for k in ids) or len(set(ids)) != len(ids)):
            return False
        fields.add("reference_ids")
    return (isinstance(basis, dict) and set(basis) == fields
            and basis.get("version") == REVIEW_VERSION
            and basis.get("authority") == "prototype_review_only"
            and isinstance(basis.get("visual_evidence"), dict)
            and basis.get("protocol_hash") in (prototype_contract()["hash"], prototype_contract(extended=False)["hash"])
            and basis.get("hash") == digest({k: v for k, v in basis.items() if k != "hash"}))


def context_basis_current(value, context):
    if not valid_basis(value) or "prototype_requirement_source" not in context:
        return False
    specification = context.get("specification", {})
    if ("acceptance_schedule" in specification and "controller_acceptance_schedule" in context
            and specification["acceptance_schedule"] != context["controller_acceptance_schedule"]):
        return False
    reader = None
    if "output_protocol" in specification:
        refs = specification.get("document_refs", [])
        rows = [row for row in value["criteria"] if row["id"] == "specification:document"]
        if (specification["output_protocol"] != "workspace-files-v1" or len(refs) != 1 or len(rows) != 1
                or not isinstance(rows[0].get("statement"), str)):
            return False
        raw = rows[0]["statement"].encode("utf-8")
        if digest(raw) != refs[0].get("object", {}).get("hash") or len(raw) != refs[0].get("object", {}).get("bytes"):
            return False
        def reader(_):
            return rows[0]["statement"]
    expected = review_basis(context["prototype_requirement_source"], specification,
                            {"identity": value["candidate_hash"]}, context.get("browser_evidence", []), context.get("ui_design"),
                            document_reader=reader, schedule=context.get("controller_acceptance_schedule"))
    return value == expected


def validate_review(value, basis, source, *, criterion_id=None):
    raw = value.model_dump() if hasattr(value, "model_dump") else value

    def fail(code):
        raise InvalidPrototypeReview(code, raw)

    if not valid_basis(basis) or basis["source_hash"] != digest(source):
        fail("invalid_controller_basis")
    try:
        review = PrototypeReview.model_validate(raw)
    except (ValidationError, TypeError):
        fail("required_authority_fields")
    if review.basis_hash != basis["hash"] or review.candidate_hash != basis["candidate_hash"]:
        fail("stale_review_binding")
    criteria = {row["id"]: row for row in basis["criteria"]}
    coverage = {row.criterion_id: row for row in review.coverage}
    expected = set(criteria) if criterion_id is None else {criterion_id}
    if not expected <= criteria.keys() or len(coverage) != len(review.coverage) or set(coverage) != expected:
        fail("incomplete_or_duplicate_coverage")

    def references(refs, *, observation=False):
        if not refs or len(set(refs)) != len(refs) or not set(refs) <= set(basis["evidence_refs"]):
            fail("unknown_observation_reference")
        if "browser" in refs and not basis["browser_available"]:
            fail("absent_browser_observation")
        if observation and not set(refs) & {"browser", "candidate"}:
            fail("no_candidate_observation")

    acceptance_clauses.check_timing(coverage, criteria, fail)
    for row in review.coverage:
        interaction_design.validate_observation(row, basis["visual_evidence"], fail)
        fixed = prototype_research.coverage(criteria[row.criterion_id], source)
        if fixed:
            if row.model_dump() != fixed:
                fail("changed_accepted_research")
            continue
        clause = criteria[row.criterion_id].get("clause")
        if clause and row.status == "satisfied":
            if clause["evidence"] in {"execution", "external"}:
                fail("static_observation_cannot_prove_runtime")
            if clause["evidence"] == "interaction" and "browser" not in row.evidence_refs:
                fail("interaction_requires_browser_observation")
        references(row.evidence_refs, observation=row.status != "later_stage")
        if row.status == "later_stage":
            if row.criterion_id == "stage:prototype" or "requirements" not in row.evidence_refs:
                fail("invalid_stage_deferral")
        if review.approved and row.status in {"violated", "unverified"}:
            fail("unresolved_criterion_cannot_pass")
    blocking = set()
    for finding in review.findings:
        references(finding.evidence_refs, observation=True)
        if finding.criterion_id not in expected:
            fail("unknown_normative_criterion")
        if finding.kind == "advisory":
            if finding.severity != "minor" or finding.owner != "prototype":
                fail("advice_cannot_block_or_grant_authority")
            continue
        if finding.severity not in {"blocking", "major"}:
            fail("unresolved_finding_must_block")
        row = coverage[finding.criterion_id]
        expected_status = "violated" if finding.kind == "defect" else "unverified"
        if row.status != expected_status:
            fail("finding_coverage_disagreement")
        blocking.add(finding.criterion_id)
        if finding.owner == "prototype":
            acceptance_clauses.check_finding(finding.criterion_id, criteria, fail)
        if finding.kind == "defect":
            if finding.owner != "prototype" or finding.requested_capability != "none":
                fail("defect_does_not_grant_new_capability")
        elif finding.owner == "prototype":
            if finding.requested_capability not in {"supported_browser_actions", "source_inspection"}:
                fail("prototype_cannot_supply_controller_capability")
        else:
            if ((finding.owner == "controller" and finding.requested_capability != "unavailable")
                    or (finding.owner == "clarify" and finding.requested_capability != "none")):
                fail("wrong_evidence_gap_owner")
            criterion = criteria[finding.criterion_id]
            text = source.get("raw_requirements", "") if criterion["origin"] == "user" else criterion["statement"]
            if (criterion["origin"] == "controller_stage" or not finding.source_quote.strip()
                    or finding.source_quote not in text):
                fail("source_gap_requires_original_clause")
    unresolved = {row.criterion_id for row in review.coverage if row.status in {"violated", "unverified"}}
    if unresolved != blocking or review.approved == bool(blocking):
        fail("verdict_requires_grounded_findings")
    if criterion_id is not None:
        return review
    assessments = review.visual_assessment
    if assessments is None or len(assessments) != len(DIMENSIONS) or {r.dimension for r in assessments} != set(DIMENSIONS):
        fail("incomplete_visual_assessment")
    for row in assessments:
        validate_visual_row(row, basis, criteria, review.approved, review.findings, fail)
    return review


def validate_visual_row(row, basis, criteria, approved, findings, fail):
    if len(row.image_refs) != len(set(row.image_refs)) or not set(row.image_refs) <= set(basis["visual_evidence"]):
        fail("unknown_visual_observation")
    if len(row.criterion_ids) != len(set(row.criterion_ids)) or not set(row.criterion_ids) <= set(criteria):
        fail("unknown_visual_criterion")
    expected = basis.get("reference_ids", []) if row.dimension == "consistency" else []
    observed = [item.source for item in row.reference_checks]
    if row.judgment != "not_observable" and expected:
        if (len(observed) != len(expected) or set(observed) != set(expected)
                or any(not r.inherited.strip() or not r.adaptation.strip() for r in row.reference_checks)):
            fail("incomplete_design_reference_checks")
        images = basis["visual_evidence"]
        if {item["viewport"] for item in images.values()} != {images[k]["viewport"] for k in row.image_refs}:
            fail("design_reference_checks_missing_viewport")
    elif observed:
        fail("unexpected_design_reference_checks")
    if row.judgment == "not_observable":
        if row.image_refs:
            fail("unobserved_visual_claim_has_images")
        if (basis["visual_evidence"] or expected) and approved:
            fail("available_images_require_visual_assessment")
    elif not row.image_refs:
        fail("visual_judgment_requires_images")
    if row.judgment == "requirement_defect":
        if not row.criterion_ids or any(criteria[c]["origin"] == "controller_stage" for c in row.criterion_ids):
            fail("aesthetic_preference_is_not_requirement")
        defect_ids = {f.criterion_id for f in findings if f.kind == "defect"}
        if not set(row.criterion_ids) <= defect_ids:
            fail("visual_defect_requires_grounded_finding")


def validate_provider_review(value, context, *, store, artifacts, run):
    """Keep rejected prototype evidence without publishing it as an invocation result."""
    basis = context.get("prototype_review_basis")
    try:
        return validate_review(value, basis, context.get("prototype_requirement_source", {}))
    except InvalidPrototypeReview as exc:
        ref = artifacts.put({"response": exc.response, "validation": exc.details, "basis": basis},
                            "invalid-prototype-review")
        exc.details = {**exc.details, "response_ref": ref}
        store.event(run, "prototype.review_invalid", {"code": exc.details["code"], "artifact": ref})
        raise


def correction_feedback(context, validation, artifacts):
    """Report the exact coverage gaps from the original, unaccepted review."""
    from .faults import StateConflict

    if validation.get("code") != "incomplete_or_duplicate_coverage":
        return {}
    basis = context["prototype_review_basis"]
    try:
        saved = artifacts.json(validation["response_ref"])
        response = saved["response"]
        if saved["basis"] != basis or saved["validation"] != {
            key: value for key, value in validation.items() if key != "response_ref"
        }:
            raise ValueError("Rejected review does not match the correction")
        try:
            validate_review(response, basis, context["prototype_requirement_source"])
        except InvalidPrototypeReview as exc:
            if exc.details != saved["validation"]:
                raise ValueError("Review no longer has the published coverage gap") from exc
        else:
            raise ValueError("Review no longer has a coverage gap")
        expected = {row["id"] for row in basis["criteria"]}
        reported = [row["criterion_id"] for row in response["coverage"]]
        counts = Counter(reported)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise StateConflict("Prototype correction lost its exact rejected coverage response") from exc
    return {
        "missing_criterion_ids": sorted(expected - counts.keys()),
        "duplicate_criterion_ids": sorted(cid for cid in expected if counts[cid] > 1),
        "unknown_criterion_rows": [i for i, cid in enumerate(reported, 1) if cid not in expected],
        "instruction": "Copy exact IDs from prototype_review_basis.criteria. The unknown rows are one-based in the "
                       "rejected coverage list. Reassess affected rows and return a complete verdict and evidence.",
    }


def review_current(value, basis, source):
    try:
        return validate_review(value, basis, source).approved
    except InvalidPrototypeReview:
        return False


def review_valid(value, basis, source):
    try:
        validate_review(value, basis, source)
        return True
    except InvalidPrototypeReview:
        return False


def rejection(review, *, research_gaps=()):
    """Return a finite owning stage and grounded facts, not summary/resolution instructions."""
    findings = [finding for finding in review.findings if finding.kind != "advisory"
                and not (finding.owner == "controller" and finding.criterion_id in research_gaps)]
    owner = ("controller" if any(f.owner == "controller" for f in findings)
             else "clarify" if any(f.owner == "clarify" for f in findings) else "prototype")
    reason = "\n".join(f"[{f.criterion_id}; {f.kind}; owner={f.owner}] {f.observation} "
                       f"(evidence: {', '.join(f.evidence_refs)})" for f in findings)
    return owner, reason


def review_instructions(*, slots=False):
    introduction = (
        "\nPrototypeReview authority contract: follow prototype_review_slots for answer positions and the controller's "
        "fixed deferrals. Assess every requested position and retain the supplied results. " if slots else
        "\nPrototypeReview authority contract: use prototype_review_basis criteria IDs and exact basis_hash/candidate_hash. "
        "Assess EVERY listed criterion once. "
    )
    finding_binding = ("Nest findings with the answer for their criterion. " if slots else
                       "Findings separate criterion_id, observation, evidence_refs and resolution (advice only). ")
    return introduction + (
        "evidence_refs are only candidate, browser, requirements as defined in the basis; "
        "location/observation must identify the actual file, control, action or image. Candidate prose, EVIDENCE.md, helper "
        "scripts and prior findings are evidence/claims to assess, NEVER normative criteria. Author-proposed browser actions "
        "are test suggestions, not exhaustive acceptance. Review user goals and explicit timing against actual source/images. "
        "A later_stage assessment requires a requirements citation and a rationale preserving the complete later obligation; "
        "never defer an explicitly current user requirement or the fixed stage criterion. " + finding_binding +
        "Defects are major/blocking with violated coverage, "
        "owner=prototype and requested_capability=none. Every violated or unverified coverage criterion needs a "
        "non-advisory finding for that exact ID, and every non-advisory finding needs matching coverage; these ID sets "
        "must be equal. Correcting/removing a finding must not leave an orphaned coverage row or falsely mark it satisfied. "
        "Missing evidence is major/blocking with kind=evidence_gap and unverified coverage: prototype can add only "
        "supported_browser_actions or source_inspection. Unresolved source interpretation OR an explicit new submitted "
        "answer conflicting with the accepted specification uses kind=evidence_gap, owner=clarify, "
        "requested_capability=none and unverified coverage for the affected source/specification criterion. "
        "This requests formal specification-stage correction and does not itself ask the user to decide an already "
        "explicit change; it does not authorize the prototype stage to edit upstream files. Quote that exact criterion: "
        "raw_requirements for user:original, otherwise its statement in the basis, including submitted answers. "
        "Do not attach an answer's quote to a different specification criterion; describe the conflicting sources in "
        "the observation while binding source_quote to the chosen criterion. A genuinely required unsupported capability "
        "uses owner=controller, requested_capability=unavailable and the same exact-source rule. Explain why an existing method "
        "cannot decide the real requirement; personal preference for a collector is advisory, not an obligation. "
        "Advisory findings are minor, owner=prototype and cannot cause rejection. approved=false requires grounded unresolved "
        "findings; approved=true requires every current criterion satisfied and no unresolved facts. No schema field grants "
        "permissions, proves arbitrary semantic equivalence, runs a helper or replaces human approval. "
        "Return visual_assessment for hierarchy, density, plain_language and consistency, each with a concrete "
        "screenshot observation and exact image_refs from visual_evidence. For density, identify which persistent "
        "labels, controls and repeated explanations earn their space for the main task. For hierarchy, describe "
        "what dominates and whether the relative area and placement fit the intended content. For consistency, "
        "compare repeated elements across states, lengths, empty data and viewport sizes. For explicitly requested "
        "geometry, input or motion behavior check the relevant ui_checks measurements and executed actions; "
        "a still image cannot establish a transition, a narrow viewport alone cannot establish touch. "
        "Require missing evidence under the applicable original criterion. Compare actual visible traits to the "
        "selected reference and user-specified scope. Preserve intentional differences and avoid treating taste "
        "or incidental source details as requirements. Compare current DESIGN.md, the brief "
        "and latest accepted intent. supports_goal/advisory/requirement_defect require actual images. Use "
        "not_observable only to disclose absent or insufficient observations; do not claim visual success from DOM "
        "or action passes alone. A required missing observation still needs the existing grounded evidence-gap "
        "finding. Pure taste is advisory; requirement_defect must cite accepted/user criterion IDs and matching "
        "defect findings, not the general stage criterion or external methods. Never invent a beauty threshold."
    )
