"""Source-bound observations for corrections to an unaccepted prototype."""
from pathlib import Path

from .browser_checks import steps_for, terminal_start
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .prototype_contract import PROTOTYPE_VIEWPORTS
from .ui_comparison import ScenarioDeclarationError, document_text, scenario_declarations
from .util import digest, scrub_text

PENDING = "prototype/pending"
REPORT = "docs/aa2/prototype.md"
BROWSER_FAILURES = {"prototype_route", "prototype_ambiguous_action", "prototype_text_mismatch", "prototype_page_error",
                    "prototype_terminal_mismatch", "prototype_ui_mismatch"}


def declarations(engine, phase, requirements):
    document = phase["document"]
    actions = document["browser_actions"]
    routes = engine.approvals.routes(Path(phase["candidate"]["source"]), actions)
    return scenario_declarations(document_text(engine, document), actions, requirements, routes=routes)


def _observation(phase, kind, code, target, detail):
    return {"version": 1, "kind": kind, "code": code, "target": target, "detail": detail,
            "candidate": digest(phase["candidate"]), "document": digest(phase["document"]),
            "specification": phase["spec"]["contracts"]["specification"]}


def declaration_failure(phase, error):
    return {**_observation(phase, "declaration", error.code, f"{REPORT}/{error.target}", str(error)),
            "document_only": error.document_only}


def terminal_failure(phase):
    """Check only mutually exclusive measurements of the same selector in the capture suffix."""
    routes = {}
    for step in phase["document"]["browser_actions"]:
        routes.setdefault(step["route"], []).append(step)
    for route, steps in routes.items():
        for width, _ in PROTOTYPE_VIEWPORTS:
            sequence = steps_for(steps, width)
            seen = {}
            start = terminal_start(sequence)
            for index, step in enumerate(sequence[start:], start):
                action = step["action"]
                if action in ("expect_shown", "expect_hidden"):
                    kind, state = "visibility", action
                elif action == "expect_motion":
                    kind, state = "motion", step["value"]
                else:
                    continue
                key = step["selector"], kind
                prior, position = seen.setdefault(key, (state, index))
                if prior != state:
                    detail = (f"Conflicting terminal {kind} assertions on {route} at {width}px, "
                              f"device steps {position} and {index} (zero-based): {prior} and {state}. "
                              "Keep the transition check before the final interaction or use separate scenarios.")
                    return _observation(phase, "terminal", "prototype_terminal_conflict",
                                        "prototype-terminal/" + digest([route, width, key]), detail)
    return None


def browser_failure(phase, report):
    code = report.get("failure_kind")
    if code not in BROWSER_FAILURES or not report.get("error"):
        return None
    document = phase["document"]
    binding = phase.get("browser_started") or {}
    if (not phase.get("report") or binding.get("candidate") != phase["candidate"]
            or binding.get("seal") != phase["candidate"]["seal"] or report.get("candidate") != phase["candidate"]
            or report.get("execution_binding") != digest(binding)
            or report.get("source_hash") != phase.get("fingerprint") or report.get("version") != phase.get("browser_version")
            or report.get("actions_hash") != digest(document["browser_actions"])):
        raise StateConflict("Prototype browser failure lost its candidate and execution binding")
    row = next((row for row in reversed(report["results"]) if row.get("errors")), {})
    failed = row.get("failed_action") or {}
    if code != "prototype_route" and not row:
        return None
    if code in {"prototype_text_mismatch", "prototype_ambiguous_action", "prototype_ui_mismatch"} and not failed:
        return None
    sequence = steps_for([a for a in document["browser_actions"] if a["route"] == row.get("route")],
                         row.get("viewport"))
    if code == "prototype_terminal_mismatch":
        recheck = row.get("failed_recheck") or {}
        index = recheck.get("index")
        if (failed or not row.get("screenshot") or row.get("actions") != sequence
                or type(index) is not int or not 0 <= index < len(sequence)
                or recheck.get("mismatch") is not True or recheck.get("action") != sequence[index]
                or any(not a["action"].startswith("expect_") for a in sequence[index:])
                or any(r["index"] == index for r in row.get("intermediate_assertions", []))):
            raise StateConflict("Prototype terminal check lost its original completed action")
        failed = recheck
    elif failed:
        completed = row.get("actions", [])
        if sequence[:len(completed) + 1] != [*completed, failed]:
            raise StateConflict("Prototype browser failure lost its original action")
    target = "prototype-browser/" + digest([row.get("route"), failed])
    detail = code
    if row:
        detail += f" at viewport {row['viewport']}: " + scrub_text(row["errors"][0])[:500]
    return {**_observation(phase, "browser", code, target, detail), "report": phase["report"]}


def require_observation(engine, rid, pending, phase, specification):
    """Reconstruct a journaled observation from its exact sealed input or report."""
    fact = pending["prototype_failure"]
    if (pending.get("stage") != "prototype" or phase.get("candidate", {}).get("run") != rid
            or phase.get("phase") != "sealed" or digest(phase.get("candidate")) != fact.get("candidate")
            or digest(phase.get("document")) != fact.get("document")
            or digest(specification) != fact.get("specification")):
        raise StateConflict("Prototype recovery lost its original candidate and document")
    ref = CandidateRef.model_validate(phase["candidate"])
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    actual = None
    if fact.get("kind") == "terminal" and not phase.get("browser_started") and not phase.get("report"):
        actual = terminal_failure(phase)
    elif fact.get("kind") == "declaration":
        try:
            declarations(engine, phase, [row["id"] for row in specification["requirements"]])
        except ScenarioDeclarationError as error:
            actual = declaration_failure(phase, error)
    elif fact.get("kind") == "browser" and phase.get("report") == fact.get("report") and fact.get("report"):
        try:
            report = engine.artifacts.json(fact["report"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict("Prototype recovery lost its original browser report") from exc
        actual = browser_failure(phase, report)
    if actual != fact:
        raise StateConflict("Prototype recovery observation changed after it was recorded")
    return fact
