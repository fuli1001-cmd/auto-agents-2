import json
from types import SimpleNamespace

import pytest

from auto_agents_2.errors import AA2Error
from auto_agents_2.models import BrowserAction, Command, PreviewSpec, TaskSpec
from auto_agents_2.review_authority import make_basis
from auto_agents_2.ui_comparison import Mapping, UIComparison, observed_reference, validate_mapping
from auto_agents_2.util import digest

PROTOTYPE = "/meeting-room/index.html?demo=empty"
PRODUCTION = "/booking?demo=empty"
FIXTURE = "已准备 8 间示例会议室"


def block(name, value):
    return f"```{name}\n{json.dumps(value)}\n```"


def sequence(route, selector="#count", value=FIXTURE):
    return [BrowserAction(route=route, action="expect_text", selector=selector, value=value).model_dump()]


def rows(route, actions):
    return [{"route": route, "viewport": width, "viewport_height": height, "status": 200, "errors": [],
             "actions": actions, "image_artifact": {"kind": "screenshot", "hash": str(width), "bytes": 3},
             "screenshot": f"/{width}.png"} for width, height in ((1440, 900), (390, 844))]


def reference():
    actions = sequence(PROTOTYPE)
    return observed_reference(block("aa2-ui-scenarios", [{
        "id": "select", "route": PROTOTYPE, "requirements": ["MR-02"],
        "fixture": "Eight rooms, with the test clock frozen at 09:00", "fixture_actions": [0],
    }]), actions, rows(PROTOTYPE, actions), ["MR-02"], "approved")


def product(value=FIXTURE):
    actions = [BrowserAction.model_validate(action) for action in sequence(PRODUCTION, "#mui-counter", value)]
    task = TaskSpec(id="T1", title="First page", description="Build and compare",
        requirement_ids=["MR-02"], allowed_paths=["app"], acceptance=["Compare"],
        checks=[Command(argv=["check"], inputs=["dist"])])
    build = Command(argv=["build"], outputs=["dist"])
    return SimpleNamespace(mode="implementation", tasks=[task],
        preview=PreviewSpec(command=Command(argv=["preview", "{port}"], inputs=["dist"]),
                            routes=[PRODUCTION], actions=actions),
        runtime_prepare=[build])


def mapping():
    return Mapping.model_validate({"first_task": "T1",
        "scenarios": [{"id": "select", "route": PRODUCTION, "actions": [0], "task": "T1"}]})


def test_mapping_allows_different_component_library_and_selectors():
    ref, chosen, plan = reference(), mapping(), product()
    validate_mapping(chosen, ref, plan)
    review = UIComparison.pair(ref, chosen.scenarios, plan.preview,
                               rows(PRODUCTION, [a.model_dump() for a in plan.preview.actions]))
    assert review["pairs"][0]["prototype_route"] == PROTOTYPE
    assert review["pairs"][0]["production_route"] == PRODUCTION
    basis = make_basis("verify", {"ui_comparison": review}, original="", specification={},
                       source_hash="sealed", source_identity={})
    assert basis["observations"]["ui-comparison:select"] == digest(review["pairs"][0])
    assert any(c["id"] == "stage:ui-comparison:select" for c in basis["criteria"])


@pytest.mark.parametrize("fault", ["fixture", "mapping", "build", "images", "dependents"])
def test_comparison_refuses_incomplete_or_different_observation(fault):
    ref, chosen, plan = reference(), mapping(), product()
    screenshots = rows(PRODUCTION, [a.model_dump() for a in plan.preview.actions])
    if fault == "fixture":
        plan = product("只有 2 间示例会议室")
    elif fault == "mapping":
        chosen.scenarios[0].actions = []
    elif fault == "build":
        plan.tasks[0].checks[0].inputs = []
    elif fault == "images":
        screenshots.pop()
    else:
        plan.tasks.append(plan.tasks[0].model_copy(update={"id": "T2"}))
        another = ref["scenarios"][0] | {"id": "related"}
        ref["scenarios"].append(another)
        other_route = "/booking?demo=detail"
        plan.preview.routes.append(other_route)
        plan.preview.actions.append(plan.preview.actions[0].model_copy(update={"route": other_route}))
        chosen.scenarios.append(chosen.scenarios[0].model_copy(update={
            "id": "related", "route": other_route, "actions": [1], "task": "T2"}))
    with pytest.raises(AA2Error):
        validate_mapping(chosen, ref, plan)
        UIComparison.pair(ref, chosen.scenarios, plan.preview, screenshots)


def test_fixture_requires_executed_prototype_assertion():
    data = [{"id": "select", "route": PROTOTYPE, "requirements": ["MR-02"], "fixture": "same booking records"}]
    actions = sequence(PROTOTYPE)
    with pytest.raises(AA2Error, match="assert its declared fixture"):
        observed_reference(block("aa2-ui-scenarios", data), actions, rows(PROTOTYPE, actions),
                           ["MR-02"], "approved")


async def test_new_prototype_publishes_reference_with_actual_approval(tmp_path, monkeypatch):
    from browser_fixtures import prototype_rows
    from test_candidate_prototype import run, setup

    from auto_agents_2.models import Requirement
    from auto_agents_2.ui_comparison import REFERENCE

    case = setup(tmp_path, monkeypatch)
    engine, rid, _, spec, author, seen = case
    engine.store.update(rid, ui_comparison_version=1)
    spec.requirements = [Requirement(id="R1", description="Show the fixture", acceptance=["Visible"])]
    engine.store.checkpoint(rid, "clarify", spec.model_dump())
    invoke = author.invoke

    async def authored(stage, context, schema, work, *args, **kwargs):
        result = await invoke(stage, context, schema, work, *args, **kwargs)
        if stage == "prototype":
            assert "controller_ui_scenarios" in context
            (work / "docs/aa2/prototype.md").write_text(block("aa2-ui-scenarios", [{
                "id": "first", "route": "/index.html", "requirements": ["R1"],
            }]))
        if stage == "review":
            assert context["ui_reference"]["scenarios"][0]["id"] == "first"
        return result

    async def render(directory, output, actions):
        seen["browser"].append(directory)
        visuals = prototype_rows(directory, actions, engine.artifacts)
        for row in visuals:
            image = row["image_artifact"]["hash"]
            row["viewport_height"] = {1440: 900, 390: 844}[row["viewport"]]
            row["screenshot"] = str(engine.artifacts.root / image[:2] / image)
        return visuals

    monkeypatch.setattr(author, "invoke", authored)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", render)
    await run(case)
    ref = engine.store.get(rid, REFERENCE)
    assert len(seen["human"]) == 1
    assert ref["prototype_identity"] == engine.store.get(rid, "prototype_approval")["identity"]
    assert len(ref["scenarios"][0]["views"]) == 2
