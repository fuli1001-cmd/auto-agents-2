"""Model-facing answer positions for an otherwise unchanged prototype review."""
import json

from . import prototype_research

KEY = "prototype_review_slots"


def present(context, payload):
    """Freeze the wire contract only when preparing a new prototype presentation."""
    from .prototype_reading import KEY as READING_KEY, RESPONSE_IDENTITY

    payload[KEY] = request_view(contract(context), context.get("prototype_review_completion"))
    if reading := payload.get(READING_KEY):
        reading["instruction"] = reading["instruction"].replace(
            RESPONSE_IDENTITY, "the controller binds them to the completed response. ")


def scheduled_deferrals(basis):
    return {row["id"]: row["clause"]["due"] for row in basis["criteria"] if row.get("later") and row.get("clause")}


def deferred_coverage(cid, due):
    return {"criterion_id": cid, "status": "later_stage", "evidence_refs": ["requirements"],
            "rationale": f"The accepted schedule assigns this entire clause to {due}."}


def contract(context):
    """Derive slots from the full, controller-owned basis, before any projection."""
    basis = context["prototype_review_basis"]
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
    return {"version": 1, "criteria": criteria, "answers": answers, "deferred": deferred, "prior_findings": findings,
            **({"reference_ids": basis["reference_ids"]} if basis.get("reference_ids")
               and "consistency" in visual_dimensions(context) else {}),
            **({"accepted_research": fixed} if fixed else {})}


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
    interaction_slots = [s for s in slots["answers"] if slots["criteria"][s].startswith("interaction:")]
    if interaction_slots:
        from copy import deepcopy

        from .interaction_design import Observation
        from .models import strict_schema

        check = deepcopy(coverage)
        check["properties"]["interaction"] = {"anyOf": [strict_schema(Observation), {"type": "null"}]}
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
    return schema


def request_view(slots, supplement):
    """Expose the exact binding without changing the frozen authority basis."""
    return {
        **slots,
        "instruction": (
            "Use answers keyed by the listed answer positions. criteria maps each short position to the exact "
            "criterion in the supplied basis. Each answer contains only the judgment, rationale, observed evidence "
            "and its findings. Use null for an unanswered position. The controller records the deferred criteria "
            "from the accepted schedule. Keep any conflict with a current user requirement visible under the exact "
            "current source criterion. Use short positions in visual_assessment.criterion_slots. "
            "Follow these response fields when reading historical or retained records."
            + (" Inspect ui_design.study.selection, its documents and previews. In consistency cite prototype "
               "image_refs covering every supplied viewport. Compare the primary palette, typography, layout, "
               "spacing and components and each supporting adaptation. Record inherited details and departures "
               "for language, task and screen size in reference_checks for the listed IDs. Use null for a missing "
               "answer. Differences from examples alone are advisory." if slots.get("reference_ids") else "")
            + (" The controller carries accepted_research from the verified upstream review. "
               "Keep any contradictory UI behavior or unmet current requirement visible in its own answer."
               if slots.get("accepted_research") else "")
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


def verdict_schema(schema, context):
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
        from copy import deepcopy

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
