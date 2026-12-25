"""Model-facing answer positions for an otherwise unchanged prototype review."""
import json
from copy import deepcopy

from . import acceptance_clauses, prototype_research

KEY = "prototype_review_slots"


def present(context, payload):
    """Freeze the wire contract only when preparing a new prototype presentation."""
    from .prototype_reading import KEY as READING_KEY
    from .prototype_reading import RESPONSE_IDENTITY

    payload[KEY] = request_view(contract(context), context.get("prototype_review_completion"))
    if reading := payload.get(READING_KEY):
        reading["instruction"] = reading["instruction"].replace(
            RESPONSE_IDENTITY, "the controller binds them to the completed response. ")


def scheduled_deferrals(basis):
    return {row["id"]: row["clause"]["due"] for row in basis["criteria"] if row.get("later") and row.get("clause")}


def deferred_coverage(cid, due):
    return {"criterion_id": cid, "status": "later_stage", "evidence_refs": ["requirements"],
            "rationale": f"The accepted schedule assigns this entire clause to {due}."}


def contract(context, *, version=None, image_ids=True):
    """Derive slots from the full, controller-owned basis, before any projection."""
    basis = context["prototype_review_basis"]
    fresh = version is None
    if version is None:
        # Scope-specific restrictions need an accepted schedule. Keep the original protocol
        # for unallocated legacy reviews and saved before-upgrade presentations.
        version = 2 if any(row.get("clause") for row in basis["criteria"]) else 1
    if type(version) is not int or version not in (1, 2):
        from .faults import StateConflict
        raise StateConflict("Unknown prototype review presentation")
    supplement = context.get("prototype_review_completion")
    pending = set(supplement["pending_criterion_ids"]) if supplement is not None else None
    clauses = scheduled_deferrals(basis)
    research = {row["id"]: fixed for row in basis["criteria"]
                if (fixed := prototype_research.coverage(row, context.get("prototype_requirement_source", {})))}
    criteria = {
        f"c{index}": row["id"] for index, row in enumerate(basis["criteria"], 1)
        if row["id"] not in clauses and row["id"] not in research
    }
    answers = [slot for slot, cid in criteria.items() if pending is None or cid in pending]
    deferred = {cid: due for cid, due in clauses.items() if pending is None or cid in pending}
    findings = {f"f{index}": identity for index, identity in enumerate(
        sorted(supplement["prior_findings"]), 1)} if supplement is not None else {}
    fixed = {cid: row for cid, row in research.items() if pending is None or cid in pending}
    result = {"version": version, "criteria": criteria, "answers": answers, "deferred": deferred, "prior_findings": findings,
            **({"reference_ids": basis["reference_ids"]} if basis.get("reference_ids")
               and "consistency" in visual_dimensions(context) else {}),
            **({"accepted_research": fixed} if fixed else {})}
    if supplement is not None and "visual_feedback" in supplement:
        # Project from the complete request even when the retained items are a mounted material.
        defects = {f["criterion_id"] for item in supplement["retained_items"].values()
                   for f in item["findings"] if f["kind"] == "defect"}
        defects.difference_update(row["id"] for row in basis["criteria"] if row["origin"] == "controller_stage")
        result["retained_defect_slots"] = [s for s, cid in criteria.items() if cid in defects]
        result["visual_feedback"] = {
            dim: {"code": error["code"], "unmatched_slots": [
                s for s, cid in criteria.items() if cid in error.get("unmatched_criterion_ids", [])]}
            for dim, error in supplement["visual_feedback"].items()}
    if version == 2:
        rows = {row["id"]: row for row in basis["criteria"]}
        result["rules"] = {s: _rule(criteria[s], rows) for s in answers}
        due = {}
        for slot, cid in criteria.items():
            clause = rows[cid].get("clause")
            if clause:
                due.setdefault(clause["requirement_id"], []).append(slot)
        result["due_by_requirement"] = {
            slot: due.get(cid.split(":", 2)[2], []) for slot, cid in criteria.items()
            if cid.startswith("requirement:") and slot in answers}
        if fresh:
            # Index only the supplied images. These hints never establish coverage.
            groups = {}
            if supplement is None:
                for index, row in enumerate(context.get("browser_evidence", [])):
                    if row.get("tiles"):
                        groups.setdefault(row.get("page") or row.get("route", ""), []).append(index)
            result["observations"] = {
                "version": 1, "browser": basis["browser_available"],
                "browser_on_pass": [s for s in answers
                                    if rows[criteria[s]].get("clause", {}).get("evidence") == "interaction"],
                "scroll_rows_by_page": groups,
            }
            if image_ids and basis.get("visual_evidence"):
                # Tile counts can differ even between two views of the same page.
                result["observations"]["image_ids"] = sorted(basis["visual_evidence"])
        if findings:
            from .prototype_review_completion import disposition_scope
            targets = {}
            for slot, identity in findings.items():
                allowed, _ = disposition_scope(supplement["prior_findings"][identity], basis)
                targets[slot] = [s for s, cid in criteria.items() if cid in allowed]
            result["eligible_targets"] = targets
    return result


def _rule(cid, rows):
    if cid.startswith("interaction:") or cid == "stage:interaction_scope":
        return "interaction"
    if rows[cid].get("origin") == "controller_stage":
        return "stage"
    if not acceptance_clauses.allows_product_finding(cid, rows):
        return "source"
    if rows[cid].get("clause"):
        return "runtime" if rows[cid]["clause"]["evidence"] in {"execution", "external"} else "due"
    return "current"


def _evidence_schema(available, required):
    """A single citation must itself suffice. Mixed citations may include requirements.

    The authority validator still checks uniqueness and the actual observations.
    """
    from itertools import combinations

    variants = []
    for size in range(1, len(available) + 1):
        for group in combinations(available, size):
            if required.intersection(group):
                variants.append({"type": "array", "items": {"type": "string", "enum": list(group)},
                                 "minItems": size, "maxItems": size})
    return {"anyOf": variants}


def _restrict(schema, slots):
    """Use shared definitions per role, keeping answer positions nullable for partial reviews."""
    definitions = schema["$defs"]
    observations = slots.get("observations")
    if observations:
        sources = ["candidate", "browser"] if observations["browser"] else ["candidate"]
        available = [*sources, "requirements"]
        definitions["ObservedEvidence"] = _evidence_schema(available, set(sources))
        definitions["DeferredEvidence"] = _evidence_schema(available, {"requirements"})
        if observations["browser"]:
            definitions["BrowserEvidence"] = _evidence_schema(available, {"browser"})
    kinds = {
        "Advice": ("advisory", "prototype", ["none"]),
        "Defect": ("defect", "prototype", ["none"]),
        "ObservationGap": ("evidence_gap", "prototype", ["supported_browser_actions", "source_inspection"]),
        "SourceGap": ("evidence_gap", "clarify", ["none"]),
        "CapabilityGap": ("evidence_gap", "controller", ["unavailable"]),
    }
    for name, (kind, owner, capability) in kinds.items():
        finding = deepcopy(definitions["PrototypeFinding"])
        fields = finding["properties"]
        fields["kind"]["enum"] = [kind]
        fields["owner"]["enum"] = [owner]
        fields["severity"]["enum"] = ["minor"] if kind == "advisory" else ["major", "blocking"]
        fields["requested_capability"]["enum"] = capability
        if observations:
            fields["evidence_refs"] = {"$ref": "#/$defs/ObservedEvidence"}
        definitions[name] = finding
    for slot, rule in slots["rules"].items():
        branch = schema["properties"]["answers"]["properties"][slot]["anyOf"][0]
        base = branch["$ref"].rsplit("/", 1)[-1]
        needs_browser = observations and slot in observations["browser_on_pass"]
        name = base + "_" + rule + ("_browser" if needs_browser else "")
        branch["$ref"] = "#/$defs/" + name
        if name in definitions:
            continue
        check = definitions[name] = deepcopy(definitions[base])
        statuses, allowed = ["unverified"], ["Advice"]
        if rule != "runtime":
            statuses.append("satisfied")
        if rule != "source":
            allowed.append("ObservationGap")
        if rule not in {"interaction", "source"}:
            statuses.append("violated")
            allowed.append("Defect")
        if rule not in {"interaction", "stage"}:
            allowed.extend(["SourceGap", "CapabilityGap"])
        if rule in {"source", "current"}:
            statuses.append("later_stage")
        check["properties"]["status"]["enum"] = statuses
        check["properties"]["findings"]["items"] = {
            "anyOf": [{"$ref": "#/$defs/" + key} for key in allowed]}
        if observations:
            choices = []
            for status, evidence in (("later_stage", "DeferredEvidence"), ("satisfied", "BrowserEvidence")):
                if status not in statuses or status == "satisfied" and not needs_browser:
                    continue
                statuses.remove(status)
                if evidence in definitions:
                    variant = deepcopy(check)
                    variant["properties"]["status"]["enum"] = [status]
                    variant["properties"]["evidence_refs"] = {"$ref": "#/$defs/" + evidence}
                    choices.append(variant)
            check["properties"]["evidence_refs"] = {"$ref": "#/$defs/ObservedEvidence"}
            if choices:
                definitions[name] = {"anyOf": [check, *choices]}
    for slot, targets in slots.get("eligible_targets", {}).items():
        branch = schema["properties"]["dispositions"]["properties"][slot]["anyOf"]
        row = deepcopy(definitions["Disposition"])
        row["properties"]["criterion_slot"]["enum"] = ["", *targets]
        branch[0] = row


def provider_schema(schema, slots):
    """Use closed property maps with nullable answers to preserve partial reviews."""
    def remove(obj, name):
        obj["properties"].pop(name)
        obj["required"].remove(name)

    def positions(keys, definition):
        return {
            "type": "object", "additionalProperties": False, "required": keys,
            "properties": {key: {"anyOf": [{"$ref": f"#/$defs/{definition}"}, {"type": "null"}]} for key in keys},
        }

    definitions = schema["$defs"]
    for name in ("basis_hash", "candidate_hash", "coverage", "findings"):
        remove(schema, name)
    coverage = definitions["PrototypeCoverage"]
    remove(coverage, "criterion_id")
    remove(definitions["PrototypeFinding"], "criterion_id")
    coverage["properties"]["findings"] = {"type": "array", "items": {"$ref": "#/$defs/PrototypeFinding"}}
    coverage["required"].append("findings")
    schema["properties"]["answers"] = positions(slots["answers"], "PrototypeCoverage")
    schema["required"].append("answers")
    # Restrict new scheduled reviews to this candidate's actual tiles. An older
    # frozen presentation or a partial supplement keeps its original decoder.
    images = slots.get("observations", {}).get("image_ids")
    restrict_images = slots["version"] == 2 and images and "Disposition" not in definitions
    if restrict_images:
        definitions["PrototypeImageID"] = {"type": "string", "enum": images}
        definitions["VisualAssessment"]["properties"]["image_refs"]["items"] = {"$ref": "#/$defs/PrototypeImageID"}
    interaction_slots = [s for s in slots["answers"] if slots["criteria"][s].startswith("interaction:")]
    if interaction_slots:
        from .interaction_design import Observation
        from .models import strict_schema

        check = deepcopy(coverage)
        observation = strict_schema(Observation)
        if restrict_images:
            observation["properties"]["image_refs"]["items"] = {"$ref": "#/$defs/PrototypeImageID"}
        check["properties"]["interaction"] = {"anyOf": [observation, {"type": "null"}]}
        check["required"].append("interaction")
        definitions["InteractionCoverage"] = check
        schema["properties"]["answers"]["properties"].update(
            positions(interaction_slots, "InteractionCoverage")["properties"])

    visual = definitions["VisualAssessment"]
    remove(visual, "criterion_ids")
    visual["properties"]["criterion_slots"] = {
        "type": "array", "items": {"type": "string", "enum": list(slots["criteria"])},
    }
    visual["required"].append("criterion_slots")
    if "Disposition" in definitions:
        disposition = definitions["Disposition"]
        remove(disposition, "finding_hash")
        remove(disposition, "criterion_id")
        disposition["properties"]["criterion_slot"] = {
            "type": "string", "enum": ["", *slots["criteria"]],
        }
        disposition["required"].append("criterion_slot")
        schema["properties"]["dispositions"] = positions(list(slots["prior_findings"]), "Disposition")
    if slots["version"] == 2:
        _restrict(schema, slots)
    return schema


def check_rejected_shape(value, slots, context, *, derived_verdict):
    """Recover a structurally complete but misassigned response for rejection and partial review only."""
    from jsonschema import validate

    from .models import strict_schema
    from .prototype_review import PrototypeReview

    shape = provider_schema(strict_schema(PrototypeReview), {**slots, "version": 1})
    if derived_verdict:
        verdict_schema(shape, context)
    validate(value, shape)


def request_view(slots, supplement, *, visual_defect_rule=True):
    """Expose the exact binding without changing the frozen authority basis."""
    return {
        **slots,
        **({"visual_defect_rule": (
            "For requirement_defect, each entry in criterion_slots must have a defect finding under that "
            "exact answer. Cite each affected position once, even for multiple defects. Describe contextual "
            "comparisons such as a satisfied visual brief in observation or reference_checks."
        )} if supplement is None and visual_defect_rule else {}),
        "instruction": (
            "Use answers keyed by the listed answer positions. criteria maps each short position to the exact "
            "criterion in the supplied basis. Each answer contains only the judgment, rationale, observed evidence "
            "and its findings. Use null for an unanswered position. The controller records the deferred criteria "
            "from the accepted schedule. Keep any conflict with a current user requirement visible under the exact "
            "current source criterion. Use short positions in visual_assessment.criterion_slots. "
            "Follow these response fields when reading historical or retained records."
            + (" Reassess only the pending visual dimensions. For requirement_defect, every entry in criterion_slots "
               "must have its own defect finding. Use retained_defect_slots or a pending answer with a new "
               "defect. The unmatched_slots in visual_feedback lacked such findings. Describe contextual "
               "comparisons in observation and reference_checks. Keep all retained defects and report any "
               "additional unresolved concerns in open_concern." if "visual_feedback" in slots else "")
            + (" Follow rules per answer. source rows preserve goals and timing. Report interpretation conflicts "
               "or unavailable capabilities there, but put prototype defects and missing observations ONLY on "
               "the corresponding due clause, once. due_by_requirement maps broad slots to current clause "
               "slots. Empty means no open clause at this gate. Keep future obligations deferred. A runtime "
               "clause cannot pass on a static observation. stage and interaction "
               "rows cannot grant new requirements; interaction process gaps are unverified. Use advisory for "
               "nonblocking preferences. For each prior finding use its eligible_targets, or the empty slot "
               "with an evidenced reason for withdrawal or deferral. Preserve every unresolved concern."
               if slots["version"] == 2 else "")
            + (" Inspect ui_design.study.selection, its documents and previews. In consistency cite prototype "
               "image_refs covering every supplied viewport. Compare the primary palette, typography, layout, "
               "spacing and components and each supporting adaptation. Record inherited details and departures "
               "for language, task and screen size in reference_checks for the listed IDs. Use null for a missing "
               "answer. Differences from examples alone are advisory." if slots.get("reference_ids") else "")
            + (" The controller carries accepted_research from the verified upstream review. "
               "Keep any contradictory UI behavior or unmet current requirement visible in its own answer."
               if slots.get("accepted_research") else "")
            + (" Cite candidate or browser for every current answer (including source and specification) "
               "and every finding. Use actual observations, never requirements alone. Cite browser for "
               "satisfied browser_on_pass positions. Cite requirements for later_stage. Leave missing "
               "answers null; never invent evidence. Report each distinct cause once, including multiple "
               "findings under one due clause. Keep all pending concerns."
               if "observations" in slots else "")
            + (" In image_refs select distinct IDs only from observations.image_ids for screenshots you "
               "actually inspected. Never infer tile numbers from another row or viewport."
               if "image_ids" in slots.get("observations", {}) else "")
            + (" Before concluding, compare related controls across pages and both input profiles. "
               "Use scroll_rows_by_page as row indices into browser_evidence and image:<row>:<tile>. "
               "Inspect the actual initial and scrolled screenshots for detached menus and messages "
               "covering titles, actions or pagination. Check mixed card states, focus, async transitions "
               "and shared components together. Distinguish witnessed defects from source-only inferences."
               if "observations" in slots and supplement is None else "")
        ),
        **({"disposition_targets": {
            pos: [slot for slot, cid in slots["criteria"].items() if cid in targets]
            for pos, identity in slots["prior_findings"].items()
            if (targets := supplement.get("disposition_targets", {}).get(identity)) is not None
        }, "disposition_instruction": (
            "Use the listed prior_finding positions as dispositions keys. Refer to an eligible criterion_slot with "
            "a grounded blocking finding, or use an empty criterion_slot to justify withdrawal or deferral. "
            "Preserve retained blockers and give the combined verdict."
        )} if supplement is not None else {}),
    }


def load_json(text):
    """Reject duplicate keys before JSON decoding can discard an answer or finding."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate key in prototype review JSON")
            result[key] = value
        return result

    return json.loads(text, object_pairs_hook=unique_object)


def complete_missing(value, slots):
    """Interpret absent known positions as unanswered; schema checks all extra fields."""
    if not isinstance(value, dict):
        return value
    value = dict(value)
    if isinstance(value.get("answers"), dict):
        value["answers"] = dict.fromkeys(slots["answers"]) | value["answers"]
    if isinstance(value.get("dispositions"), dict):
        value["dispositions"] = dict.fromkeys(slots["prior_findings"]) | value["dispositions"]
    visuals = value.get("visual_assessment")
    if slots.get("reference_ids") and isinstance(visuals, dict) and isinstance(visuals.get("consistency"), dict):
        row = visuals["consistency"]
        checks = row.get("reference_checks", {})
        if isinstance(checks, dict):
            value["visual_assessment"] = {**visuals, "consistency": {
                **row, "reference_checks": dict.fromkeys(slots["reference_ids"]) | checks}}
    return value


def canonical_response(value, slots, basis):
    """Convert validated answers back into the existing coverage and finding records."""
    criteria = slots["criteria"]
    coverage = [deferred_coverage(cid, due) for cid, due in slots["deferred"].items()]
    coverage.extend(slots.get("accepted_research", {}).values())
    findings = []
    for slot in slots["answers"]:
        if (answer := value["answers"][slot]) is None:
            continue
        cid = criteria[slot]
        coverage.append({"criterion_id": cid, **{k: v for k, v in answer.items() if k != "findings"}})
        findings.extend({"criterion_id": cid, **row} for row in answer["findings"])

    result = {
        "basis_hash": basis["hash"], "candidate_hash": basis["candidate_hash"],
        "coverage": coverage, "findings": findings, "approved": value["approved"], "summary": value["summary"],
        "visual_assessment": [
            {**{k: v for k, v in row.items() if k != "criterion_slots"},
             "criterion_ids": [criteria[pos] for pos in row["criterion_slots"]]}
            for row in value["visual_assessment"] or []
        ],
    }
    if "dispositions" in value:
        result["dispositions"] = [
            {"finding_hash": identity, "criterion_id": criteria[pos] if (pos := row["criterion_slot"]) else "",
             "reason": row["reason"], "evidence_refs": row["evidence_refs"]}
            for slot, identity in slots["prior_findings"].items()
            if (row := value["dispositions"][slot]) is not None
        ]
    return result


def visual_dimensions(context):
    from .visual_design import DIMENSIONS
    return context.get("prototype_review_completion", {}).get("pending_dimensions", DIMENSIONS)


def verdict_schema(schema, context, *, slots=None):
    del schema["properties"]["approved"]
    schema["required"].remove("approved")
    schema["properties"]["open_concern"] = {"type": "string"}
    schema["required"].append("open_concern")
    visual = schema["$defs"]["VisualAssessment"]
    del visual["properties"]["dimension"]
    visual["required"].remove("dimension")
    dims = list(visual_dimensions(context))
    schema["properties"]["visual_assessment"] = {
        "type": "object", "additionalProperties": False, "required": dims,
        "properties": {d: {"anyOf": [{"$ref": "#/$defs/VisualAssessment"}, {"type": "null"}]} for d in dims},
    }
    ids = context["prototype_review_basis"].get("reference_ids")
    if ids and "consistency" in dims:
        from .models import strict_schema
        from .prototype_review import ReferenceCheck

        check = strict_schema(ReferenceCheck)
        del check["properties"]["source"]
        check["required"].remove("source")
        consistency = deepcopy(visual)
        consistency["properties"]["reference_checks"] = {
            "type": "object", "additionalProperties": False, "required": ids,
            "properties": {key: {"anyOf": [check, {"type": "null"}]} for key in ids},
        }
        consistency["required"].append("reference_checks")
        schema["properties"]["visual_assessment"]["properties"]["consistency"]["anyOf"][0] = consistency
    if slots and slots.get("retained_defect_slots") and not slots["answers"]:
        # Coverage is frozen. Only the defect branch requires a matching formal finding.
        for entry in schema["properties"]["visual_assessment"]["properties"].values():
            variants = entry["anyOf"]
            ordinary = deepcopy(visual) if "$ref" in variants[0] else variants[0]
            defect = deepcopy(ordinary)
            ordinary["properties"]["judgment"]["enum"].remove("requirement_defect")
            defect["properties"]["judgment"]["enum"] = ["requirement_defect"]
            defect["properties"]["criterion_slots"].update(
                minItems=1, items={"type": "string", "enum": slots["retained_defect_slots"]})
            variants[:1] = [ordinary, defect]


def verdict(value, context):
    supplement = context.get("prototype_review_completion", {})
    retained = [item["coverage"] for item in supplement.get("retained_items", {}).values()]
    answers = list(value["answers"].values())
    concern = value["open_concern"].strip()
    blockers = any(f["kind"] != "advisory" or f["severity"] in {"major", "blocking"}
                   for row in answers if row is not None for f in row["findings"])
    approved = not concern and not blockers and all(row is not None and row["status"] in {"satisfied", "later_stage"}
                                                    for row in [*retained, *answers])
    visuals = [{"dimension": dim, **row} for dim, row in value["visual_assessment"].items() if row is not None]
    for row in visuals:
        if "reference_checks" in row:
            row["reference_checks"] = [{"source": key, **check} for key, check in row["reference_checks"].items()
                                       if check is not None]
    return {**value, "approved": approved, "visual_assessment": visuals,
            "summary": value["summary"] + ("\n" + concern if concern else "")}
