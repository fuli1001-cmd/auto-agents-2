"""Changes to author/reviewer presentation preserve the original decision gates."""
from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator, ValidationError, validate
from test_candidate_prototype import run, setup
from test_context_plan import planner as planner
from test_prototype_efficiency import author_context, scheduled_context

from auto_agents_2 import prototype_actions as author
from auto_agents_2 import prototype_review_slots as slots
from auto_agents_2.engine import Replan
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import BrowserAction, DocumentMetadata, strict_schema
from auto_agents_2.prototype_recovery import terminal_failure
from auto_agents_2.prototype_review import PrototypeReview
from auto_agents_2.util import digest


def test_current_and_deferred_citations_in_scheduled_reviews():
    context = scheduled_context()
    basis = context["prototype_review_basis"]
    basis["browser_available"] = True
    context["browser_evidence"] = [{"route": "/trash?clean", "page": "trash", "tiles": [{}]}]
    due = next(row for row in basis["criteria"] if row.get("clause") and not row["later"])
    due["clause"]["evidence"] = "interaction"
    contract = slots.contract(context)
    view = slots.request_view(contract, None)
    assert view["observations"]["scroll_rows_by_page"] == {"trash": [0]}
    assert "multiple findings" in view["instruction"] and "pagination" in view["instruction"]
    schema = slots.provider_schema(strict_schema(PrototypeReview), contract)
    Draft202012Validator.check_schema(schema)
    keys = {cid: key for key, cid in contract["criteria"].items()}

    def accepts(cid, answer, source=schema):
        rule = source["properties"]["answers"]["properties"][keys[cid]]
        return Draft202012Validator({**rule, "$defs": source["$defs"]}).is_valid(answer)

    parent = "specification:document"
    old = slots.contract(context, version=2)
    old_schema = slots.provider_schema(strict_schema(PrototypeReview), old)
    assert "observations" not in slots.request_view(old, None)
    answer = dict(status="satisfied", evidence_refs=["requirements"], rationale="checked", findings=[])
    assert accepts(parent, answer, old_schema)
    assert not accepts(parent, answer)
    assert accepts(parent, None)
    assert accepts(parent, dict(answer, status="later_stage"))
    assert not accepts(parent, dict(answer, status="later_stage", evidence_refs=["candidate"]))
    assert accepts(parent, dict(answer, evidence_refs=["requirements", "candidate"]))
    assert not accepts(due["id"], dict(answer, evidence_refs=["candidate"]))
    assert accepts(due["id"], dict(answer, evidence_refs=["browser"]))
    assert not accepts(parent, dict(answer, evidence_refs=["unavailable"]))
    issue = dict(kind="defect", evidence_refs=["browser"], observation="Menu", severity="major",
                 location="page", description="Detached", evidence="Scroll", resolution="Fix menu",
                 owner="prototype", requested_capability="none", source_quote="")
    bad = dict(answer, status="violated", evidence_refs=["browser"],
               findings=[issue, dict(issue, observation="Overlapping toast")])
    assert accepts(due["id"], bad)
    bad["findings"][1]["evidence_refs"] = ["requirements"]
    assert not accepts(due["id"], bad)


def test_route_edits_bind_the_parent_and_cannot_edit_other_routes(planner):
    context = author_context(planner)
    guide, _ = author.guide(context, planner.artifacts)
    schema = strict_schema(DocumentMetadata)
    base = author.wire_schema(schema, context, guide, planner.artifacts)
    assert "DOCUMENT" in guide["state_paths"]
    prior = deepcopy(base)
    form = schema["properties"]["browser_actions"]
    validator = Draft202012Validator({**form, "$defs": schema["$defs"]})
    new = [base[0], dict(base[1], value="New result"), dict(base[1], selector="button", value="Next")]
    patch = dict(mode="routes", replacements=[dict(route="/open", steps=new)], append=[])
    for change, expected in [(dict(mode="reuse"), base), (patch, [*new, base[2]])]:
        validator.validate(change)
        expanded = author.expand({"browser_actions": change}, base)
        assert expanded["browser_actions"] == expected
        validate(expanded["browser_actions"], strict_schema(DocumentMetadata)["properties"]["browser_actions"]
                 | {"$defs": schema["$defs"]})
    assert prior == base
    old, _ = author.guide(context, planner.artifacts, version=1)
    legacy = strict_schema(DocumentMetadata)
    assert author.wire_schema(legacy, context, old, planner.artifacts) == base
    with pytest.raises(ValidationError):
        validate(patch, legacy["properties"]["browser_actions"] | {"$defs": legacy["$defs"]})
    for steps in [[], base[:2], [base[2]]]:
        with pytest.raises(ValueError):
            author.expand({"browser_actions": dict(patch, replacements=[dict(route="/open", steps=steps)])}, base)
    with pytest.raises(ValueError):
        author.expand({"browser_actions": dict(patch, replacements=patch["replacements"] * 2)}, base)
    with pytest.raises(ValueError):
        author.expand({"browser_actions": patch}, [base[0], base[2], base[1]])
    with pytest.raises(ValueError):
        author.expand({"browser_actions": {"mode": "reuse"}}, None)


def test_precheck_respects_route_device_and_transitions():
    def step(action, **extra):
        return dict(route="/one", selector="#message", action=action, value="", **extra)

    hidden = step("expect_hidden", device="touch")
    shown = step("expect_shown")
    phase = {"candidate": {}, "spec": {"contracts": {"specification": "test"}}}
    for sequence in ([hidden, dict(shown, device="mouse")], [hidden, dict(shown, route="/two")],
                     [hidden, step("click"), shown], [hidden, step("expect_visible")],
                     [hidden, dict(shown, selector="#other")]):
        assert terminal_failure({**phase, "document": {"browser_actions": sequence}}) is None
    for sequence in ([hidden, step("hover"), shown],
                     [dict(shown, action="expect_motion", value=value) for value in ("still", "running")]):
        issue = terminal_failure({**phase, "document": {"browser_actions": sequence}})
        assert issue["kind"] == "terminal" and "steps 0 and 1" in issue["detail"]


async def test_precheck_recovery_needs_the_exact_sealed_proposal(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, agent, seen = case
    original = agent.invoke

    async def conflict(*args, **kwargs):
        result = await original(*args, **kwargs)
        result.browser_actions = [BrowserAction(action=kind, selector="h1")
                                  for kind in ("expect_shown", "expect_hidden")]
        return result

    monkeypatch.setattr(agent, "invoke", conflict)
    with pytest.raises(Replan) as stopped:
        await run(case)
    assert stopped.value.diagnostic == "prototype_terminal_conflict"
    assert not seen["browser"] and not seen["human"]
    engine._controller_replan(rid, stopped.value)
    pending = engine.store.get(rid, "replanning/pending")
    assert not engine.store.get(rid, "replanning/evidence/prototype-browser")["comparable"]
    tampered = deepcopy(pending)
    tampered["prototype_failure"]["detail"] = "other"
    with pytest.raises(StateConflict, match="observation changed"):
        await engine._grant_replan(rid, tampered)
    await engine._resume_replan(rid)
    assert engine.store.get(rid, "replan_feedback")["stage"] == "prototype"


def test_repair_focus_links_cited_tiles_and_both_viewports(planner):
    artifacts = planner.artifacts
    image = artifacts.put(b"test", "screenshot")
    visuals = [dict(page="trash.html", route="/trash.html" + suffix, viewport=width,
                    image_artifact=image, tiles=[dict(image_artifact=image)])
               for suffix in ("", "?clean") for width in (1440, 390)]
    previous = {"document": {"browser_actions": []}, "fingerprint": "source", "browser_version": 14,
                "browser_started": {}, "candidate": {"id": "candidate"}, "visuals": visuals}
    previous["report"] = artifacts.put({"candidate": previous["candidate"], "source_hash": "source",
        "execution_binding": digest({}), "actions_hash": digest([]), "version": 14, "results": visuals},
        "prototype-browser")
    focus = author.repair_focus(previous, "/trash.html?clean image:3:1", artifacts)
    assert [r["row"] for r in focus["focus"]] == [2, 3]
    assert list(focus["focus"][1]["images"]) == ["image:3:0", "image:3:1"]
    previous["visuals"][3]["viewport"] = 1440
    with pytest.raises(StateConflict):
        author.repair_focus(previous, "image:3:1", artifacts)
