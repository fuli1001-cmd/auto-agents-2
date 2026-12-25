"""Prototype author wire view. Expand authorized edits before publishing complete action lists."""
from __future__ import annotations

import json
import re
from copy import deepcopy

from .faults import StateConflict
from .models import BrowserAction, validate_browser_actions
from .response_fields import object_schema
from .util import digest

KEY = "prototype_action_guide"
STEPS = (
    "Actions sharing a local route run in order in a fresh context per route and viewport. Use unique "
    "targets except for multi-element layout checks. Follow controller_prototype_contract.ui_checks "
    "for new checks and device scopes. click activates, check checks a checkbox or radio, fill replaces input text "
    "with value and press sends the key or shortcut in value. expect_visible waits for visibility. "
    "Keep value empty for actions without a value except the assigned interaction marker on a leading "
    "expect_visible. mouse_down holds the left button and can only be followed by assertions."
)
TEXT = (
    "expect_text requires exactly one visible element. Match its WHOLE rendered innerText, including "
    "descendant text (button/submit/reset input: value; SVG: rendered text nodes). Both sides discard "
    "U+200B and U+00AD, trim and collapse whitespace. Case and punctuation count. No substring or regex. "
    "For <p>Ready. Continue.</p> use 'Ready. Continue.', never 'Ready.'. Target a narrower element for "
    "a partial label. Do not change product copy or weaken an assertion just to pass."
)
PATHS = (
    "For each applicable flow plan initial state, real trigger, observable transition, final assertion "
    "and preserved data. Exercise distinct entry points and negative paths. For async races prove the "
    "older response was actually handled after the newer one before checking the latest state. Use a "
    "deterministic fixture and an observable guard, not a sleep. For cancel after edit, change a field, "
    "cancel from that form, reopen and check original values. Check stale actions after invalidation. "
    "Use separate routes for distinct terminal states. End each with stable visible assertions; terminal "
    "assertions are rechecked through capture. Keep fixture indexes in the complete expanded list. "
    "Keep large synthetic media separate from code when scope permits. Do not add out-of-scope files. "
    "When required, check repeated components together with contrasting lengths, states, missing media "
    "and real transitions. Assert explicit size, truncation and area constraints. Compare positions before "
    "and after revealing controls. Exercise mouse enter/leave, keyboard focus, real touch and reduced "
    "motion where relevant. Keep these checks tied to user requirements. Avoid invented numeric thresholds."
)
EDIT = (
    "For a local repair you may explicitly encode browser_actions as {mode:'patch', edits, append} "
    "against the exact previous proposal below. Each edit gives the zero-based global index of an "
    "expect_text or expect_visible step and its complete replacement selector and value. The controller "
    "keeps its route, verb, order and every untouched step. Append complete actions for NEW routes only. "
    "At least one change required. For other changes send the full array. Empty arrays never inherit. "
    "Supply all other metadata in full. All browser checks, independent review and human approval still apply."
)
CAPTURE = (
    " On each device the final uninterrupted run of expect_* assertions is repeated at the initial "
    "viewport and through scroll tiles. Test a transient control before the next real interaction, "
    "or give it a separate deterministic fixture with a stable terminal state. Never require a "
    "temporary control to survive completion. Check the completed state too. expect_stable compares "
    "DOCUMENT coordinates (client rect plus scroll), not viewport position. Measure in-flow anchors "
    "for layout stability. Check sticky/fixed children and their effect on titles, pagination and "
    "controls at actual scroll positions. Keep progress, error and focus behavior verifiable."
)
LOCAL_EDIT = (
    "Use the authorized parent below. For unchanged checks use {mode:'reuse'}. For assertion edits or "
    "new routes use {mode:'patch', edits, append} as before: edits replace selector and value at unique "
    "zero-based expect_text/expect_visible indexes. For a changed scenario use {mode:'routes', "
    "replacements:[{route,steps}], append}. Supply all steps for each replaced route with its original "
    "route name; replace contiguous route blocks only. Preserve required coverage, interaction markers "
    "and unaffected routes. Append only NEW routes, only for uncovered states. Prefer existing checks "
    "when sufficient. Update fixture_actions for the expanded order. For other changes return the full "
    "action list. Return all other metadata in full. Read controller_prototype_repair when present "
    "alongside the sealed history and relevant source. Inspect related controls across pages. "
    "Historical evidence never replaces current checks, independent review or approval."
)


def _base(context, artifacts):
    history = context.get("controller_prototype_reentry") or {}
    contracts = context["workspace_authoring"].get("contracts", {})
    if "prototype_scenario_repair" in contracts or "prototype_answer" in context:
        return None
    if "prototype_action_parent" in contracts:
        version = context.get("prototype_version") or {}
        proposal = context.get("previous_prototype") or {}
        refs = proposal.get("document_refs", [])
        if (history or not version.get("parent") or not version.get("question")
                or not version.get("feedback_question") or contracts.get("prototype_version") != digest(version)
                or contracts["prototype_action_parent"] != digest(proposal)
                or len(refs) != 1 or not refs[0].get("seal")):
            raise StateConflict("Prototype action edits lost the selected parent version")
        return {"proposal_field": "previous_prototype", "candidate_seal": refs[0]["seal"]}, proposal, ""
    if history.get("status") != "historical_reentry" or "previous_prototype" in context:
        return None
    prior = [row for row in history.get("candidates", []) if "previous" in row.get("roles", [])]
    if len(prior) != 1:
        return None
    row = prior[0]
    transition = history.get("transition", {})
    if (not (row.get("candidate") or {}).get("seal") or not transition.get("permit") or row.get("consent")
            or not transition.get("checkpoint") or not transition.get("hash")
            or row.get("checkpoint") != transition.get("checkpoint")
            or row.get("history_hash") != transition.get("hash")):
        return None
    ref = row["proposal"]["artifact"]
    proposal = artifacts.json(ref)
    if ref["kind"] != "prototype-reentry-proposal" or digest(proposal) != row["proposal_hash"]:
        raise StateConflict("Prototype action base lost its original proposal")
    return {"proposal": ref, "candidate_seal": row["candidate"]["seal"]}, proposal, row.get("reason") or ""


def repair_focus(previous, reason, artifacts):
    """Point to affected source, steps and actual parent images, never infer a pass or an edit grant."""
    rows = previous.get("visuals") or []
    if not rows or not previous.get("report"):
        return None
    citations = set(re.findall(r"\bimage:\d+:\d+\b", reason))
    affected = {row["route"] for index, row in enumerate(rows) if row.get("route") and (
        row.get("errors") or row["route"] != "/" and re.search(re.escape(row["route"]) + r'(?![\w/?&=%.-])', reason)
        or any(key.startswith(f"image:{index}:") for key in citations))}
    if not affected:
        return None
    report = artifacts.json(previous["report"])
    actions = previous["document"]["browser_actions"]
    if (report.get("candidate") != previous["candidate"] or report.get("results") != rows
            or report.get("execution_binding") != digest(previous["browser_started"])
            or report.get("actions_hash") != digest(actions) or report.get("source_hash") != previous["fingerprint"]
            or report.get("version") != previous["browser_version"]):
        raise StateConflict("Historical prototype observations no longer match the parent")
    focus = []
    for index, row in enumerate(rows):
        if row.get("route") not in affected:
            continue
        images = {}
        for tile, sample in enumerate([row, *row.get("tiles", [])]):
            key = f"image:{index}:{tile}"
            ref = sample.get("image_artifact")
            if ref and ref.get("kind") == "screenshot" and (not tile or key in citations):
                if len(artifacts.bytes(ref)) != ref["bytes"]:
                    raise StateConflict("Historical prototype screenshot size changed")
                images[key] = {"image_artifact": ref,
                               "screenshot": str(artifacts.root / ref["hash"][:2] / ref["hash"])}
        focus.append({"row": index, "route": row["route"], "page": row.get("page"), "viewport": row["viewport"],
                      "images": images})
    return {"parent": previous["candidate"]["id"], "report": previous["report"], "focus": focus,
            "instruction": "Inspect these previous observation rows and corresponding prototype pages first. "
                           "Full report and prior obligations remain available. Do not infer current success."}


def guide(context, artifacts, *, version=2):
    author = context.get("workspace_authoring") or {}
    if author.get("purpose") != "prototype" or not context.get("controller_prototype_output"):
        return None, None
    if type(version) is not int or version not in (1, 2):
        raise StateConflict("Unsupported prototype action guide")
    result = {"version": version, "steps": STEPS, "text_match": TEXT,
              "state_paths": PATHS + (CAPTURE if version == 2 else "")}
    base = _base(context, artifacts)
    if not base:
        return result, None
    binding, proposal, reason = base
    actions = proposal.get("browser_actions")
    if not actions:
        return result, None
    parsed = [BrowserAction.model_validate(action) for action in actions]
    validate_browser_actions(parsed)
    if [action.model_dump() for action in parsed] != actions:
        raise StateConflict("Prototype action base is not a complete canonical list")
    starts = {}
    for index, action in enumerate(actions):
        starts.setdefault(action["route"], index)
    failed = {}
    if reason.startswith("Prototype browser checks failed: "):
        try:
            observation = json.loads(reason.split(": ", 1)[1])
        except ValueError:
            observation = None
        if isinstance(observation, dict):
            recheck = observation.get("failed_recheck")
            failed = observation.get("failed_action")
            if not failed and isinstance(recheck, dict):
                failed = recheck.get("action")
            if not isinstance(failed, dict):
                failed = {}
    # Navigation hints only. Browser failures and prior model prose never grant edits or establish facts.
    related = [i for i, action in enumerate(actions) if action == failed
               or (failed and action["selector"] == failed.get("selector"))
               or (not failed and action["route"] != "/" and action["route"] in reason)]
    instruction = LOCAL_EDIT if version == 2 else EDIT
    if "proposal_field" in binding:
        revisions = context.get("ui_design", {}).get("study", {}).get("presentation_revisions", [])
        if revisions and revisions[-1]["feedback_question"] == context["prototype_version"]["feedback_question"]:
            markers = {"interaction:" + key for key in revisions[-1]["affected"]}
            related = [i for i, step in enumerate(actions) if step["action"] == "expect_visible"
                       and step["value"] in markers]
        instruction = ("Revise previous_prototype.browser_actions for the selected version. Prefer reuse, "
                       "patch or routes over repeating unchanged steps. Inspect suggested_indexes_to_inspect "
                       "first and check shared entry points. Preserve unrelated pages, behavior and interaction "
                       "markers. " + instruction)
    result["patch"] = {"instruction": instruction, **binding, "actions_hash": digest(actions),
                       "count": len(actions), "first_index_by_route": starts,
                       "suggested_indexes_to_inspect": related}
    return result, actions


def present(context, payload, artifacts):
    payload.pop(KEY, None)
    rule, _ = guide(context, artifacts)
    if rule:
        payload[KEY] = rule


def wire_schema(schema, context, frozen, artifacts):
    expected, actions = guide(context, artifacts, version=frozen.get("version"))
    if not expected or expected != frozen:
        raise StateConflict("Prototype action guide differs from its frozen inputs")
    props = schema["$defs"]["BrowserAction"]["properties"]
    props["value"]["description"] = TEXT + " For layout and motion values follow the ui_checks guide."
    if actions is not None:
        original = schema["properties"]["browser_actions"]
        edit = object_schema({"index": {"type": "integer", "minimum": 0, "maximum": len(actions) - 1},
                              "selector": deepcopy(props["selector"]), "value": {"type": "string"}})
        patch = object_schema({"mode": {"type": "string", "enum": ["patch"]},
                               "edits": {"type": "array", "items": edit}, "append": deepcopy(original)})
        forms = [original, patch]
        if frozen["version"] == 2:
            replacement = object_schema({"route": {"type": "string"}, "steps": deepcopy(original)})
            forms.extend([object_schema({"mode": {"type": "string", "enum": ["reuse"]}}),
                          object_schema({"mode": {"type": "string", "enum": ["routes"]},
                                         "replacements": {"type": "array", "minItems": 1, "items": replacement},
                                         "append": deepcopy(original)})])
        schema["properties"]["browser_actions"] = {"anyOf": forms, "description": expected["patch"]["instruction"]}
    return actions


def _replace_routes(base, replacements):
    blocks = {}
    for index, step in enumerate(base):
        blocks.setdefault(step["route"], []).append(index)
    changes = {}
    for replacement in replacements:
        route, steps = replacement["route"], replacement["steps"]
        indexes = blocks.get(route)
        if (not indexes or route in changes or not steps or indexes[-1] - indexes[0] + 1 != len(indexes)
                or any(step["route"] != route for step in steps)):
            raise ValueError("Replace one entire contiguous existing route at most once")
        if steps == base[indexes[0]:indexes[-1] + 1]:
            raise ValueError("Unchanged route replacement")
        changes[route] = steps
    if not changes:
        raise ValueError("Missing route replacement")
    result = []
    for index, step in enumerate(base):
        route = step["route"]
        if route not in changes:
            result.append(step)
        elif index == blocks[route][0]:
            result.extend(changes[route])
    return result


def expand(value, base):
    patch = value["browser_actions"]
    if isinstance(patch, list):
        return value
    if not base or patch["mode"] not in ("patch", "reuse", "routes"):
        raise ValueError("Missing explicit action patch base")
    if patch["mode"] == "reuse":
        if set(patch) != {"mode"}:
            raise ValueError("Reuse cannot include changes")
        return {**value, "browser_actions": list(base)}
    key = "edits" if patch["mode"] == "patch" else "replacements"
    if set(patch) != {"mode", key, "append"}:
        raise ValueError("Malformed action patch")
    result = _replace_routes(base, patch[key]) if key == "replacements" else list(base)
    changed = set()
    for edit in patch.get("edits", []):
        index = edit["index"]
        if type(index) is not int or not 0 <= index < len(base) or index in changed:
            raise ValueError("Invalid or repeated action index")
        step = base[index]
        if step["action"] not in {"expect_text", "expect_visible"}:
            raise ValueError("Only assertions may be replaced by index")
        changed.add(index)
        result[index] = {**step, "selector": edit["selector"], "value": edit["value"]}
    routes = {a["route"] for a in base}
    if any(a["route"] in routes for a in patch["append"]):
        raise ValueError("Appended scenarios need new routes")
    result.extend(patch["append"])
    if result == base:
        raise ValueError("Empty action patch")
    return {**value, "browser_actions": result}
