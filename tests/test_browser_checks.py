"""Device-specific UI evidence must survive through review and comparison."""
from copy import deepcopy

import pytest
from jsonschema import validate
from pydantic import ValidationError
from test_browser import browser_cache as browser_cache
from test_mouse_down_capture import run_entry
from test_ui_comparison import PRODUCTION, PROTOTYPE, mapping, product, reference

from auto_agents_2 import browser_checks, design
from auto_agents_2.approvals import exact_actions
from auto_agents_2.errors import AA2Error, PrototypeBrowserError
from auto_agents_2.models import BrowserAction, DocumentMetadata, strict_schema
from auto_agents_2.prototype_contract import prototype_contract
from auto_agents_2.prototype_review import review_basis, valid_basis
from auto_agents_2.replanning import browser_criteria
from auto_agents_2.ui_comparison import validate_mapping

PAGE = """<!doctype html><meta charset=utf-8><style>
body{margin:24px;font:16px sans-serif}
section{display:flex;gap:8px}
article{width:144px;position:relative;background:#eee}
.photo{height:100px;background:#cbc}
.title{display:block;width:88px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
button{position:absolute;top:5px;right:5px}
@media(hover:hover){button{opacity:0}article:hover button,article:focus-within button{opacity:1}}
@keyframes pulse{from{opacity:.3}to{opacity:1}}
.title::before{content:'•';animation:pulse 1s infinite alternate}
@media(prefers-reduced-motion:reduce){.title::before{animation:none}}
</style>
<a id=first href="#next">Start</a>
<section>
<article id=one><div class=photo></div><span class=title>Long example heading</span>
<button onclick="document.querySelector('p').textContent='Activated'">Open</button></article>
<article id=two><div class=photo></div><span>Short</span></article>
</section><p>Waiting</p>
"""


def step(action, selector, value="", device="both"):
    return BrowserAction(route="/index.html", action=action, selector=selector, value=value, device=device)


def actions():
    return [
        step("expect_visible", "section", "interaction:i1"),
        step("expect_same_size", "article"),
        step("expect_area_ratio", ".photo", "0.70..0.95"),
        step("expect_ellipsis", ".title"),
        step("expect_motion", ".title", "running"),
        step("reduced_motion", "html", "reduce"),
        step("expect_motion", ".title", "still"),
        step("measure_layout", "article"),
        step("expect_hidden", "button", device="mouse"),
        step("hover", "#one"),
        step("expect_shown", "button", device="mouse"),
        step("expect_stable", "article", device="mouse"),
        step("mouse_leave", "#one"),
        step("expect_hidden", "button", device="mouse"),
        step("press", "#first", "Tab", "mouse"),
        step("expect_focused", "button:focus-visible", device="mouse"),
        step("expect_shown", "button"),
        step("press", "button", "Enter", "mouse"),
        step("tap", "button"),
        step("expect_stable", "article"),
        step("expect_text", "p", "Activated"),
    ]


@pytest.mark.parametrize("entry", ["prototype", "application"])
async def test_real_pointer_touch_keyboard_motion_and_layout(browser_cache, tmp_path, entry):
    work = tmp_path / "ui"
    work.mkdir()
    (work / "index.html").write_text(PAGE)
    steps = actions()
    wire = [a.model_dump() for a in steps]
    rows = await run_entry(entry, work, tmp_path / "screens", steps, tmp_path)
    assert exact_actions(wire, rows, expected_routes=["/index.html"])
    assert all(browser_criteria(steps, rows).values())
    for row in rows:
        touch = row["viewport"] == 390
        assert row["ui_checks"]["input"] == {"hover": not touch, "coarse": touch, "touch": touch}
        verbs = [step["action"] for step in row["actions"]]
        assert ("tap" in verbs) == touch
        assert ("hover" in verbs) != touch
        metrics = row["ui_checks"]["measurements"]
        assert metrics[0]["count"] == 2 and metrics[0]["rects"][0][2] == 144
        assert len(metrics[1]["ratios"]) == 2
        assert metrics[2]["ellipsis"] and metrics[3]["advancing"] and metrics[4]["running"] == 0
        assert not metrics[3]["reduced"] and metrics[4]["reduced"]
        assert all(x["device"] == row["ui_checks"]["device"] for x in row["actions"] if "device" in x)
        if entry == "prototype":
            assert row["interaction_trace"][-1]["after"] == len(verbs) - 1
    for damage in ("profile", "measure", "action", "missing", "shift"):
        altered = deepcopy(rows)
        checks = altered[0]["ui_checks"]
        if damage == "profile":
            checks["input"]["touch"] = True
        if damage == "measure":
            checks["measurements"][0]["rects"][1][3] += 2
        if damage == "action":
            altered[0]["actions"] = rows[1]["actions"]
        if damage == "missing":
            checks["measurements"].pop()
        if damage == "shift":
            checks["measurements"][-1]["rects"][0][0] += 5
        assert not exact_actions(wire, altered, expected_routes=["/index.html"])


@pytest.mark.parametrize("change,kind", [
    ("section{align-items:flex-start}#two{height:150px}", "expect_same_size"),
    ("#one:hover{margin-left:8px}", "expect_stable"),
    (".title{text-overflow:clip}", "expect_ellipsis"),
    ("button{opacity:1}", "expect_hidden"),
])
async def test_browser_identifies_ui_mismatch(browser_cache, tmp_path, change, kind):
    directory = tmp_path / "ui"
    directory.mkdir()
    (directory / "index.html").write_text(PAGE + f"<style>{change}</style>")
    with pytest.raises(PrototypeBrowserError) as error:
        await design.inspect_prototype(directory, tmp_path / "screens", actions())
    failure = error.value
    assert failure.failure_kind == "prototype_ui_mismatch"
    row = failure.results[-1]
    assert row["failed_action"]["action"] == kind
    assert kind in row["errors"][0]
    assert False in browser_criteria(actions(), failure.results, failure_kind=failure.failure_kind).values()


def test_conditional_actions_roundtrip_and_legacy_protocol():
    original = step("expect_visible", "h1").model_dump()
    assert original == {"route": "/index.html", "action": "expect_visible", "selector": "h1", "value": ""}
    body = DocumentMetadata(summary="Example", browser_actions=[*actions(), step("expect_visible", "#one")])
    validate(body.model_dump(), strict_schema(DocumentMetadata))
    assert DocumentMetadata.model_validate(body.model_dump()) == body
    for invalid in (step("tap", "button", device="mouse"), step("hover", "div", device="touch"),
                    step("expect_same_size", "div", "large"), step("expect_area_ratio", "img", "nan")):
        with pytest.raises(ValidationError):
            DocumentMetadata(summary="Invalid", browser_actions=[invalid])
    assert "hover" in prototype_contract()["actions"]
    old = review_basis({"status": "unavailable"}, {}, {"identity": "fixture"}, [])
    assert valid_basis(old) and old["protocol_hash"] == "8a7508844cb66bb1b51f74c3da7cc6b52195e3e7da8b397e38e2107e2ecb5630"
    measured = review_basis({"status": "unavailable"}, {}, {"identity": "fixture"}, [{"ui_checks": {}}])
    assert valid_basis(measured) and measured["protocol_hash"] == prototype_contract()["hash"]
    assert not browser_checks.satisfied("expect_same_size", "", {"shown": True, "count": 1, "rects": [[0,0,1,1]]}, None)


def test_measuring_another_list_compares_to_original_boxes():
    sample = {"shown": True, "count": 1, "rects": [[0, 0, 120, 98]]}
    assert browser_checks.satisfied("expect_same_size", "height", sample, [[35, 10, 112, 98]])
    assert not browser_checks.satisfied("expect_same_size", "", sample, [[35, 10, 112, 98]])
    assert not browser_checks.satisfied("expect_same_size", "", sample, [[35, 10, 120, 100]])
    with pytest.raises(ValidationError, match="earlier measure_layout"):
        DocumentMetadata(summary="Wrong device", browser_actions=[
            step("measure_layout", "section", device="mouse"), step("expect_stable", "section", device="touch")])


def test_legacy_interaction_review_keeps_its_original_criteria():
    study = {"sample_protocol": True, "interactions": {"i1": {"scenario": "Example"}}}
    old = review_basis({"status": "unavailable"}, {}, {"identity": "fixture"}, [], {"study": study})
    assert old["hash"] == "6615ce4397af0ce6136d0caecad5b865df6ecfd2531ae82aad0b3bc5bed0ba41"


def test_preview_mapping_keeps_the_approved_input_scope():
    ref, chosen, plan = reference(), mapping(), product()
    ref["scenarios"][0]["actions"].append(
        BrowserAction(route=PROTOTYPE, action="expect_hidden", selector=".tools", device="mouse").model_dump())
    chosen.scenarios[0].actions.append(1)
    plan.preview.actions.append(BrowserAction(route=PRODUCTION, action="expect_hidden", selector=".more", device="mouse"))
    validate_mapping(chosen, ref, plan)
    plan.preview.actions[1].device = "touch"
    with pytest.raises(AA2Error, match="preserve the observed actions"):
        validate_mapping(chosen, ref, plan)
