"""Bind production previews to observed, human-approved prototype scenarios."""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from pydantic import Field, ValidationError

from . import browser_checks
from .errors import AA2Error
from .faults import StateConflict
from .models import PreviewSpec, Record
from .planning import task_dependencies
from .prototype_contract import PROTOTYPE_VIEWPORTS
from .util import digest

VERSION = 1
REFERENCE = "ui-comparison/reference"
MAPPING = "ui-comparison/mapping"
PROTOTYPE_WIRE = """Use static HTML/CSS/JS and the existing prototype scope. Prefer native controls and project
CSS. Reuse only admitted local assets when helpful. Apply a framework or component constraint to the stage
the user specified. A formal React library does not require a React build for this static prototype.
In docs/aa2/prototype.md include one fenced aa2-ui-scenarios block containing a JSON array. Each item has
id, route (the exact prototype browser route), requirements (applicable accepted requirement IDs), fixture
(a short synthetic-data and clock description, or empty for a data-independent view), and fixture_actions
(zero-based indexes into your complete browser_actions array for expect_text assertions proving that data).
For a data-independent view, leave fixture_actions empty and keep its ordinary assertions in browser_actions.
Use a leading slash and a path relative to design/prototypes, e.g. /app/index.html.
Provide distinct routes including query strings for distinct terminal states. Cover the affected primary,
narrow-screen, and important error or empty states. Assertions should use reproducible demo data. Existing
browser checks, independent review, and human approval still apply."""
PLAN_WIRE = """Preserve the approved prototype scenarios on the actual application. Use the chosen production
framework and components, adapting them to the approved experience. In docs/aa2/plan.md add one fenced
aa2-ui-mapping block containing a JSON object with first_task and scenarios. Each scenario has id (from the
reference), route (its exact production preview route including any isolated demo state), actions (zero-based
indexes into preview.actions, one for each original action in order), and task (the UI task implementing it).
Route names and selectors can change. Preserve device scopes, user inputs, operations and assertion values, including
fixture text checks. Equivalent click/check controls may use the appropriate operation. Use the same synthetic data and clock. Additional production setup steps are allowed. At least
one scenario belongs to first_task, the first comparable UI slice. Its authorized checks must build everything
its preview consumes. Other mapped UI tasks depend on it. Independent work can run in parallel. A
verification-only plan uses empty first_task and task strings. Review the mapping and its reproducibility."""
REVIEW_WIRE = """Compare the paired actual screenshots at the same scenario and viewport. Inspect layout,
hierarchy, density, responsive behavior, and action/fixture results against the approved prototype and
DESIGN.md. A material difference must identify the exact accepted requirement or design clause and the
observed route, viewport and state. Treat minor aesthetic differences as advice. Missing or incomparable
observations cannot pass. Changes to accepted experience require the ordinary owning-stage revision."""


class Scenario(Record):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    route: str
    requirements: list[str] = Field(min_length=1)
    fixture: str = ""
    fixture_actions: list[int] = []


class ScenarioDeclarationError(AA2Error):
    def __init__(self, code, message, *, target="aa2-ui-scenarios", document_only=False):
        super().__init__(message)
        self.code, self.target, self.document_only = code, target, document_only


class ScenarioMap(Record):
    id: str
    route: str
    actions: list[int]
    task: str


class Mapping(Record):
    first_task: str
    scenarios: list[ScenarioMap] = Field(min_length=1)


def enabled(store, rid):
    return store.run(rid)["data"].get("ui_comparison_version") == VERSION


def _block(text, name):
    blocks = re.findall(r"^\s*```" + name + r"[ \t]*\n(.*?)^\s*```[ \t]*$", text, re.M | re.S)
    if len(blocks) != 1:
        raise AA2Error(f"Provide exactly one {name} JSON block in the scoped stage document")
    try:
        return json.loads(blocks[0])
    except ValueError as error:
        raise AA2Error(f"Invalid {name} JSON") from error


def document_text(engine, value):
    refs = value.get("document_refs", [])
    if len(refs) != 1:
        raise AA2Error("UI comparison requires the exact sealed stage document")
    return engine.authority.document_text(refs[0])


def _views(rows, route, sequence):
    matching = [row for row in rows if row.get("route") == route]
    if not matching and not sequence:
        matching = [row for row in rows if row.get("route") == route.removeprefix("/")]
    by_viewport = {(row.get("viewport"), row.get("viewport_height")): row for row in matching}
    if set(by_viewport) != set(PROTOTYPE_VIEWPORTS) or len(matching) != len(PROTOTYPE_VIEWPORTS):
        raise AA2Error(f"Missing or duplicate comparison screenshots for {route}")
    result = []
    for size in PROTOTYPE_VIEWPORTS:
        row = by_viewport[size]
        if (row.get("errors") or not 200 <= row.get("status", 0) < 400 or not browser_checks.matches(row, sequence)
                or not row.get("image_artifact") or not row.get("screenshot")):
            raise AA2Error(f"Unverified UI comparison observation for {route}")
        view = {k: row[k] for k in ("viewport", "viewport_height", "image_artifact", "screenshot")}
        if "ui_checks" in row:
            view["ui_checks"] = row["ui_checks"]
        result.append(view)
    return result


def scenario_declarations(text, actions, requirements, *, routes=None):
    try:
        raw = _block(text, "aa2-ui-scenarios")
    except AA2Error as exc:
        raise ScenarioDeclarationError("scenario_block", str(exc)) from exc
    if not isinstance(raw, list) or not raw:
        raise ScenarioDeclarationError("scenario_block", "Declare at least one affected UI comparison scenario")
    try:
        scenarios = [Scenario.model_validate(value) for value in raw]
    except ValidationError:
        raise ScenarioDeclarationError("scenario_fields", "Invalid UI scenario fields") from None
    if len({c.id for c in scenarios}) != len(scenarios) or len({c.route for c in scenarios}) != len(scenarios):
        raise ScenarioDeclarationError("scenario_identity", "UI comparison scenarios need unique IDs and terminal routes")
    result = []
    for case in scenarios:
        indexes = [i for i, action in enumerate(actions) if action["route"] == case.route]
        try:
            parts = urlsplit(case.route)
        except ValueError:
            raise ScenarioDeclarationError("scenario_route", f"Invalid route in UI scenario {case.id}",
                                           target=f"{case.id}/route") from None
        path = unquote(parts.path)
        if (parts.scheme or parts.netloc or not case.route.startswith("/") or case.route.startswith("//")
                or not path.startswith("/") or path.startswith("//") or "\\" in path
                or any(p in {".", ".."} for p in path.split("/"))
                or routes and case.route not in routes):
            raise ScenarioDeclarationError("scenario_route", f"Invalid or unobserved route in UI scenario {case.id}",
                                           target=f"{case.id}/route")
        if not set(case.requirements) <= set(requirements):
            raise ScenarioDeclarationError("scenario_requirement", f"Unknown accepted requirement in UI scenario {case.id}",
                                           target=f"{case.id}/requirements")
        fixture_actions = case.fixture_actions
        invalid_indexes = (len(set(fixture_actions)) != len(fixture_actions)
                           or any(i not in indexes or actions[i]["action"] != "expect_text" or not actions[i]["value"]
                                  for i in fixture_actions))
        if bool(case.fixture.strip()) != bool(fixture_actions) or invalid_indexes:
            fixture = "declared" if case.fixture.strip() else "empty"
            shown = str(fixture_actions[:12]) + (" (first 12)" if len(fixture_actions) > 12 else "")
            raise ScenarioDeclarationError("scenario_fixture_actions",
                f"UI scenario {case.id} must assert its declared fixture with observed text. "
                f"fixture is {fixture} and fixture_actions is {shown}. Use unique expect_text indexes for this route "
                "with a fixture description, or leave fixture_actions empty for a data-independent scenario.",
                target=f"{case.id}/fixture_actions",
                document_only=bool(fixture_actions) and not case.fixture.strip() and not invalid_indexes)
        sequence = [actions[i] for i in indexes]
        if fixture_actions and any(not browser_checks.steps_for([actions[i] for i in fixture_actions], width)
                                   for width, _ in PROTOTYPE_VIEWPORTS):
            raise ScenarioDeclarationError("scenario_fixture_actions",
                f"UI scenario {case.id} needs fixture text evidence on each input device.",
                target=f"{case.id}/fixture_actions")
        result.append({**case.model_dump(), "actions": sequence})
    return result


def bind_scenario_views(declarations, visuals, identity):
    result = [{**case, "views": _views(visuals, case["route"], case["actions"])} for case in declarations]
    return {"version": VERSION, "prototype_identity": identity, "scenarios": result}


def observed_reference(text, actions, visuals, requirements, identity):
    return bind_scenario_views(scenario_declarations(text, actions, requirements), visuals, identity)


def _action_values(action):
    verb = action["action"]
    return ("activate" if verb in {"click", "check"} else verb), action["value"], browser_checks.scope(action)


def validate_mapping(mapping, reference, plan):
    if not plan.preview:
        raise AA2Error("UI comparison requires a runnable production preview")
    by_id = {row["id"]: row for row in reference["scenarios"]}
    by_task = {task.id: task for task in plan.tasks}
    cases = mapping.scenarios
    if len(cases) != len(by_id) or {case.id for case in cases} != by_id.keys():
        raise AA2Error("Map every approved UI scenario exactly once")
    if len({case.route for case in cases}) != len(cases):
        raise AA2Error("Each mapped UI state needs its own exact production preview route")
    if plan.mode == "verification_only":
        if mapping.first_task or any(case.task for case in cases):
            raise AA2Error("Verification-only UI comparison has no authoring tasks")
    elif (mapping.first_task not in by_task or not any(case.task == mapping.first_task for case in cases)
            or any(case.task not in by_task for case in cases)):
        raise AA2Error("Map UI scenarios to existing tasks and designate a first comparable task")
    elif any(mapping.first_task not in task_dependencies(by_task[name], by_task)
             for name in {case.task for case in cases} - {mapping.first_task}):
        raise AA2Error("Mapped UI tasks must depend on the first comparable task")
    if mapping.first_task:
        first_inputs = {path for check in by_task[mapping.first_task].checks for path in check.inputs}
        outputs = {path for command in plan.runtime_prepare for path in command.outputs}
        preview_inputs = set(plan.preview.command.inputs)
        output_directory = PurePosixPath(plan.preview.command.cwd)
        local_outputs = {path for path in outputs if PurePosixPath(path).parent == output_directory}
        required_outputs = local_outputs | (outputs & preview_inputs)
        if not required_outputs <= first_inputs or not required_outputs <= preview_inputs:
            raise AA2Error("Declare the runtime build outputs in preview.command.inputs and in a check of the first UI task")
    actions = [a.model_dump() for a in plan.preview.actions]
    for case in cases:
        old = by_id[case.id]["actions"]
        if (case.route not in plan.preview.routes or len(case.actions) != len(old)
                or case.actions != sorted(set(case.actions))
                or any(i < 0 or i >= len(actions) or actions[i]["route"] != case.route for i in case.actions)
                or [_action_values(actions[i]) for i in case.actions] != [_action_values(action) for action in old]):
            raise AA2Error(f"Production preview must preserve the observed actions and assertions for {case.id}")


class UIComparison:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store

    def reference(self, rid):
        reference = self.store.get(rid, REFERENCE)
        if reference is not None and (
                reference.get("version") != VERSION
                or reference["prototype_identity"] != (self.store.get(rid, "prototype_approval") or {}).get("identity")):
            raise StateConflict("UI reference no longer belongs to the approved prototype")
        return reference

    def prepare_mapping(self, rid, plan):
        reference = self.reference(rid)
        if not reference:
            return None
        try:
            mapping = Mapping.model_validate(_block(document_text(self.engine, plan.model_dump()), "aa2-ui-mapping"))
        except ValidationError:
            raise AA2Error("Invalid UI comparison mapping fields") from None
        validate_mapping(mapping, reference, plan)
        return {"version": VERSION, "reference": digest(reference), "mapping": mapping.model_dump()}

    def current(self, rid, plan):
        reference = self.reference(rid)
        if not reference:
            return None
        stored = self.store.get(rid, MAPPING)
        if not stored or stored.get("reference") != digest(reference) or stored.get("version") != VERSION:
            raise AA2Error("Production plan needs a mapping for this approved prototype")
        mapping = Mapping.model_validate(stored["mapping"])
        validate_mapping(mapping, reference, plan)
        return reference, mapping

    @staticmethod
    def subset(preview, cases):
        routes = [case.route for case in cases]
        return PreviewSpec(command=preview.command, routes=routes,
                           actions=[a for a in preview.actions if a.route in routes])

    @staticmethod
    def pair(reference, cases, preview, visuals):
        original = {row["id"]: row for row in reference["scenarios"]}
        actions = [a.model_dump() for a in preview.actions]
        return {"instruction": REVIEW_WIRE, "approved_prototype": reference["prototype_identity"],
                "pairs": [{"id": case.id, "requirements": original[case.id]["requirements"],
                           "fixture": original[case.id]["fixture"], "prototype_route": original[case.id]["route"],
                           "production_route": case.route, "prototype": original[case.id]["views"],
                           "production": _views(visuals, case.route, [a for a in actions if a["route"] == case.route])}
                          for case in cases]}

    def final(self, rid, plan, visuals):
        current = self.current(rid, plan)
        if not current:
            return {}
        reference, mapping = current
        return {"ui_comparison": self.checked_pair(reference, mapping.scenarios, plan.preview, visuals)}

    def checked_pair(self, reference, cases, preview, visuals):
        comparison = self.pair(reference, cases, preview, visuals)
        for pair in comparison["pairs"]:
            for row in pair["prototype"] + pair["production"]:
                ref = row["image_artifact"]
                sha = ref["hash"]
                if (ref.get("kind") != "screenshot" or row["screenshot"] != str(self.engine.artifacts.root / sha[:2] / sha)
                        or not self.engine.artifacts.bytes(ref).startswith(b"\x89PNG\r\n\x1a\n")):
                    raise StateConflict("UI comparison screenshot does not match its archived browser evidence")
        return comparison

    def _first(self, rid, task, plan, ref, environment):
        from .preview_evidence import PreviewEvidence

        current = self.current(rid, plan)
        if not current or current[1].first_task != task.id:
            return None
        reference, mapping = current
        cases = [case for case in mapping.scenarios if case.task == task.id]
        subset = self.subset(plan.preview, cases)
        identity = digest([reference, mapping.model_dump(), ref.model_dump(), subset.model_dump(),
                           PreviewEvidence.execution_identity(Path(ref.source), subset, environment),
                           self.engine.delivery.application_browser_version()])
        return reference, cases, subset, identity

    def first_context(self, rid, task, plan, ref, environment):
        first = self._first(rid, task, plan, ref, environment)
        if first is None:
            return {}
        saved = self.store.get(rid, "ui-comparison/first/" + ref.id)
        if not saved or saved["identity"] != first[3]:
            raise StateConflict("First UI task needs its same-source production comparison before review")
        reference, cases, subset, _ = first
        return {"ui_comparison": self.checked_pair(reference, cases, subset, saved["visuals"])}

    async def first_page(self, rid, task, plan, ref, environment):
        from .candidate_final import CandidateFinal

        first = self._first(rid, task, plan, ref, environment)
        if first is None:
            return
        key = "ui-comparison/first/" + ref.id
        if self.store.get(rid, key) is not None:
            self.first_context(rid, task, plan, ref, environment)
            return
        await self.engine._ensure_browser(rid, Path(ref.source))
        reference, cases, subset, identity = self._first(rid, task, plan, ref, environment)
        rows = await CandidateFinal(self.engine).browser(
            rid, ref, subset, environment, operation=["ui-comparison", identity])
        if self._first(rid, task, plan, ref, environment)[3] != identity:
            raise StateConflict("First UI preview inputs changed during browser observation")
        self.checked_pair(reference, cases, subset, rows)
        self.store.checkpoint(rid, key, {"identity": identity, "visuals": rows})
