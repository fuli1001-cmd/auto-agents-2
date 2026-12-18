"""Prototype-review-only reading disclosure; original evidence and gates stay unchanged."""
from __future__ import annotations

import json
import re

from .prototype_review import valid_basis

KEY = "controller_prototype_review_reading"
VERSION = 1
INLINE = 64000
RESPONSE_IDENTITY = "copy these exact identities into the response, never recompute them from the presentation. "


def reading_contract(context):
    basis = context.get("prototype_review_basis")
    original = {key: value for key, value in context.items() if key != KEY}
    if (context.get("review_kind") != "prototype" or not valid_basis(basis)
            or len(json.dumps(original, ensure_ascii=False)) <= INLINE):
        return None
    return {
        "version": VERSION, "basis_hash": basis["hash"], "candidate_hash": basis["candidate_hash"],
        "instruction": (
            "This prototype-review-only view preserves the complete frozen controller inputs. "
            "The visible basis hash and candidate_hash identify the ORIGINAL basis, not this reading view; "
            + RESPONSE_IDENTITY +
            "Read every criterion and every required_read material, including their nested required sources "
            "and historical proposals/reviews, before deciding. Equal browser report results are supplied "
            "once with an exact source pointer; inspect the complete executed actions and observations. "
            "The visual_evidence material is a complete image-ID lookup catalogue, not another obligation "
            "to reread duplicate observation bodies; locate the IDs for images actually inspected. "
            "Mounted source, original requirements, submitted answers, accepted specification and visual "
            "design retain their original roles. Missing or unread necessary evidence cannot establish "
            "success. Counts, hashes, pointers and historical consent never approve the current review "
            "or replace applicable human prototype approval."
        ),
    }


def _related_rows(context, pending, task):
    """Use explicit links as reading hints only. Never infer satisfied coverage or remove evidence."""
    basis = context["prototype_review_basis"]
    wanted = pending | {f["criterion_id"] for f in task["prior_findings"].values()}
    requirements = set()
    for row in basis["criteria"]:
        if row["id"] not in wanted:
            continue
        if row["id"].startswith("requirement:"):
            requirements.add(row["id"].split(":", 2)[2])
        elif row.get("clause"):
            requirements.add(row["clause"]["requirement_id"])
    related = [r for r in basis["criteria"] if r["id"] in wanted
               or r.get("clause", {}).get("requirement_id") in requirements
               or r["id"].startswith("requirement:") and r["id"].split(":", 2)[2] in requirements]
    notes = json.dumps(task["prior_findings"], ensure_ascii=False)
    routes = {v["route"] for v in context.get("ui_reference", {}).get("scenarios", [])
              if requirements.intersection(v.get("requirements", []))}
    images = basis["visual_evidence"]
    for ref in re.findall(r"\bimage:\d+:\d+\b", notes):
        if ref in images:
            routes.add(images[ref]["route"])
    selected = {}
    for i, row in enumerate(context["browser_evidence"]):
        route = row.get("route", row.get("page"))
        marker = (row.get("actions") or [{}])[0].get("value")
        if route in routes or marker in wanted or (route and re.search(re.escape(route) + r'(?![\w/?&=%.-])', notes)):
            selected[str(i)] = row
    return related, selected


def focus_supplement(context, payload, view, material):
    """Make the pending portion mandatory and preserve the complete frozen request for lookup."""
    task = context.get("prototype_review_completion")
    if not task or task.get("pending_dimensions") != [] or not task.get("retained_items"):
        return False
    pending = set(task["pending_criterion_ids"])
    if pending.intersection({"stage:prototype", "stage:interaction_scope", "user:original", "specification:document"}):
        return False
    rows = context.get("browser_evidence")
    report = context.get("controller_browser_report")
    if not rows or (report is not None and report.get("results") != rows):
        return False
    related, selected = _related_rows(context, pending, task)
    if not selected or len(selected) == len(rows):
        return False

    def required(value, path):
        if len(json.dumps(value, ensure_ascii=False)) < 12000:
            return value
        return material(value, path, "Complete focused supplement evidence", required=True)

    view["criteria"] = material(view["criteria"], "prototype_review_basis.criteria",
                                "All original criteria with their unchanged IDs and due stages")
    payload["prototype_review_basis"] = view
    focus = {k: v for k, v in task.items() if k not in {"retained_items", "retained_visuals"}}
    for field in ("retained_items", "retained_visuals"):
        if task.get(field):
            focus[field] = material(task[field], "prototype_review_completion." + field,
                                    "Full retained judgments and bindings. Consult relevant entries.")
    focus["retained_findings"] = required(
        [finding for row in task["retained_items"].values() for finding in row.get("findings", [])],
        "prototype_review_completion.retained_findings")
    focus["related_criteria"] = required(related, "prototype_review_basis.related_criteria")
    focus["related_browser_rows"] = required(selected, "browser_evidence.related_rows")
    focus["route_index"] = {str(i): row.get("route", row.get("page")) for i, row in enumerate(rows)}
    payload["prototype_review_completion"] = focus
    payload[KEY] = {**payload[KEY], "instruction": (
        "This is a read-only supplement. The original basis and candidate hashes are unchanged, "
        + RESPONSE_IDENTITY +
        "Read the pending rows, related_criteria, prior findings, retained concerns, related_browser_rows "
        "and their images first. Keys are ORIGINAL browser row numbers (image:<row>:<tile>, 0 is the "
        "terminal image). Route links are navigation hints only. Follow route_index and the full records "
        "for any additional relevant constraints, history, interactions and images before deciding. "
        "Read all required materials in this view. Retained answers remain binding; do not reissue them. "
        "Report missing evidence, conflicts and unresolved concerns. No hint or old approval proves success."
    )}
    for key in ("browser_evidence", "controller_acceptance_schedule", "prototype", "specification",
                "controller_prototype_reentry", "prototype_requirement_source", "ui_reference",
                "design_evidence", "ui_design"):
        if key in payload:
            payload[key] = material(payload[key], key, "Full original material for related checks and conflicts")
    return True
