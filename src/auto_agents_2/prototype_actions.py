"""Prototype author wire view. Only complete action lists cross the provider boundary."""
from __future__ import annotations

import json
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


def _base(context, artifacts):
    history = context.get("controller_prototype_reentry") or {}
    contracts = context["workspace_authoring"].get("contracts", {})
    if (history.get("status") != "historical_reentry" or "prototype_scenario_repair" in contracts
            or "previous_prototype" in context or "prototype_answer" in context):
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
    actions = proposal.get("browser_actions")
    if not actions:
        return None
    parsed = [BrowserAction.model_validate(action) for action in actions]
    validate_browser_actions(parsed)
    if [action.model_dump() for action in parsed] != actions:
        raise StateConflict("Prototype action base is not a complete canonical list")
    return row, actions


def guide(context, artifacts):
    author = context.get("workspace_authoring") or {}
    if author.get("purpose") != "prototype" or not context.get("controller_prototype_output"):
        return None, None
    result = {"version": 1, "steps": STEPS, "text_match": TEXT, "state_paths": PATHS}
    base = _base(context, artifacts)
    if not base:
        return result, None
    row, actions = base
    starts = {}
    for index, action in enumerate(actions):
        starts.setdefault(action["route"], index)
    reason = row.get("reason") or ""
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
    result["patch"] = {"instruction": EDIT, "proposal": row["proposal"]["artifact"],
                       "candidate_seal": row["candidate"]["seal"], "actions_hash": digest(actions),
                       "count": len(actions), "first_index_by_route": starts,
                       "suggested_indexes_to_inspect": related}
    return result, actions


def present(context, payload, artifacts):
    payload.pop(KEY, None)
    rule, _ = guide(context, artifacts)
    if rule:
        payload[KEY] = rule


def wire_schema(schema, context, frozen, artifacts):
    expected, actions = guide(context, artifacts)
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
        schema["properties"]["browser_actions"] = {"anyOf": [original, patch], "description": EDIT}
    return actions


def expand(value, base):
    patch = value["browser_actions"]
    if isinstance(patch, list):
        return value
    if not base or patch["mode"] != "patch":
        raise ValueError("Missing explicit action patch base")
    result = list(base)
    changed = set()
    for edit in patch["edits"]:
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
