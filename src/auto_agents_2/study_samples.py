"""Small, isolated visual fixtures and symmetric interaction experiments."""
from pathlib import Path

from .interaction_design import CAPABILITIES, observed
from .models import BrowserAction
from .prototype_contract import PROTOTYPE_VIEWPORTS

LIGHTWEIGHT = (
    " Produce only the smallest representative fragment needed for this comparison. Share inline CSS "
    "and markup patterns, use a few realistic synthetic items and reuse supplied assets only when useful. "
    "No app shell beyond the immediate context, unrelated flows, persistence, build, network or downloads. "
    "The controller performs browser checks. Do not run a separate test suite or build the full prototype. "
    "Feedback is historical context. Correct only issues observable within this experiment."
)
STATIC = (
    " This is a VISUAL comparison. There are no actions. Use key_page only to identify a representative "
    "state, ignoring any proposed comparison of behavior within it. Render that same state directly "
    "on load in both pages. If key_page describes opening a form, render it already open in the SAME "
    "interaction pattern on both pages. Defer competing interaction patterns to the separate trial."
)
INTERACTIVE = (
    "Write tiny self-contained a.html and b.html using identical content, initial state and page_direction. "
    "Vary only the assigned interaction_options for this scenario. On every fresh load the controller "
    "checks one visible [data-study-anchor], clicks [data-study-trigger], then checks [data-study-result] "
    "visible and captures the opened state. Keep the anchor mounted for context measurements. "
    "Declare up to three additional cases shared by both alternatives. Each starts afresh with the same "
    "opening steps. Do not branch on the URL. For forms include empty dismissal, editing and edited "
    "cancellation/restoration when applicable. For example, after opening, fill field with sample text, "
    "click cancel, expect_visible trigger:focus. Use target suffixes such as field for [data-study-field]. "
    "Use a real control action then finish each case with expect_visible or expect_text on the result. "
    "Press accepts Escape, Enter, Tab or Space. Use [] for no relevant follow-up. "
)
REVIEW = (
    " Compare only observed states in study_views. Recommend a or b when the evidence permits a reasoned "
    "tradeoff and set correction=null. Keep limitations explicit in tradeoff. If neither can be recommended, "
    "use revise. Supply a correction only for a specific visible defect that prevents a fair comparison. "
    "Use correction=null to record an inconclusive comparison without redrawing. Do not request full product flows, "
    "unrelated states or external device checks in a sample. Use the user's language." + CAPABILITIES
)
VISUAL_REVIEW = (
    "Judge visual hierarchy, legibility, density, fit and responsive composition at the same directly visible "
    "state. This static comparison has no actions. Leave interaction patterns, opening, cancellation and "
    "restoration to the separate trial. A mere copy or color change is insufficient." + REVIEW
)
TRIAL_REVIEW = (
    "Compare only the assigned interactions under the retained visual direction. Use the observed outcomes "
    "on both viewports, including movement, focus, effort and recovery where exercised. Distinguish the "
    "intended cases from successful assertions and their actual traces. Do not reopen visual selection." + REVIEW
)


def sample_input(request):
    """Leave stage recovery and its duplicated acceptance ledger with the full prototype."""
    scoped = dict(request)
    scoped.pop("feedback", None)
    if "specification" in scoped:
        scoped["specification"] = {k: v for k, v in scoped["specification"].items()
                                   if k in {"summary", "visual_brief", "requirements", "document"}}
    if "interaction_options" in scoped:
        scoped.pop("key_page", None)
    return scoped


def case_error(cases):
    for index, case in enumerate(cases, 1):
        if (not case.steps[-1].action.startswith("expect_")
                or not any(not s.action.startswith("expect_") for s in case.steps)):
            return f"Case {index} needs a user action and a terminal visible result assertion"
        for step in case.steps:
            if step.action == "press" and step.value not in {"Escape", "Enter", "Space", "Tab"}:
                return f"Case {index} requires a supported key"
            if step.action == "expect_text" and not step.value.strip():
                return f"Case {index} requires visible text"
    return ""


def trial_actions(paths, cases):
    actions = []
    for path in paths:
        for index, case in enumerate([None, *cases]):
            route = "/" + path + (f"?aa2-case={index}" if index else "")
            actions.extend([
                BrowserAction(route=route, action="expect_visible", selector="[data-study-anchor]",
                              value="interaction:trial"),
                BrowserAction(route=route, action="click", selector="[data-study-trigger]"),
                BrowserAction(route=route, action="expect_visible", selector="[data-study-result]"),
            ])
            if case:
                for step in case.steps:
                    name, _, focus = step.target.partition(":")
                    actions.append(BrowserAction(route=route, action=step.action,
                        selector=f"[data-study-{name}]" + (":focus" if focus else ""), value=step.value))
    return actions


def complete(views, actions):
    """One successful observation per planned page, state and viewport. No substitutes."""
    routes = {}
    for step in actions:
        routes.setdefault(step.route, []).append(step.model_dump())
    expected = {(route, width) for route in (routes or ("a.html", "b.html")) for width, _ in PROTOTYPE_VIEWPORTS}
    for view in views:
        route = view.get("route") if actions else view["page"]
        key = (route, view["viewport"])
        if (key not in expected or view["status"] != 200 or view["errors"]
                or (view.get("image_artifact") or {}).get("kind") != "screenshot"
                or view.get("actions", []) != routes.get(route, [])):
            return False
        if actions:
            if Path(route.split("?")[0]).name != view["page"] or not observed(view):
                return False
            # Each user action must have the preceding settled state in the trace.
            before = {i - 1 for i, step in enumerate(routes[route]) if not step["action"].startswith("expect_")}
            if not before.issubset(sample["after"] for sample in view["interaction_trace"]):
                return False
        expected.remove(key)
    return not expected
