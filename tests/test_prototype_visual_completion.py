"""A rejected visual attribution needs a fresh judgment on the same evidence."""
from io import StringIO
from types import SimpleNamespace

import pytest
import test_ordinary_dispatch as offline
from browser_fixtures import prototype_rows
from jsonschema import Draft202012Validator
from prototype_review_fixtures import prototype_verdict
from rich.console import Console
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source

from auto_agents_2 import prototype_review_completion as completion
from auto_agents_2 import prototype_review_slots as slots
from auto_agents_2.display import ProgressDisplay
from auto_agents_2.engine import Replan
from auto_agents_2.models import IntakeResult, Requirement, strict_schema
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.prototype_review import InvalidPrototypeReview, review_basis, validate_review
from auto_agents_2.review_completion import ReviewCompletionStopped


def test_visual_defect_scope_preserves_other_judgments_and_reference_checks():
    origin = {"status": "available", "raw_requirements": "Keep the menu clear of the controls."}
    images = [{"viewport": width, "route": "/", "image_artifact": {"kind": "screenshot"}}
              for width in [1440, 390]]
    basis = review_basis(origin, {"document": "Show the menu", "visual_brief": {"layout": "cards"}},
                         {"identity": "sealed"}, images, {"study": {"selection": {"references": [{"id": "r2"}]}}})
    request = {"prototype_review_basis": basis, "prototype_requirement_source": origin}
    original = slots.contract(request)
    view = slots.request_view(original, None)
    assert "exact answer" in view.pop("visual_defect_rule")
    assert slots.request_view(original, None, visual_defect_rule=False) == view
    defect, = prototype_verdict(request, approved=False).findings
    target, extra = "user:original", "specification:visual_brief"
    finding = defect.model_copy(update={"criterion_id": target})
    response = prototype_verdict(request, approved=False, findings=[finding]).model_dump()
    check = {"inherited": "Grid", "adaptation": "Single column on mobile"}
    row = response["visual_assessment"][-1]
    row.update(judgment="requirement_defect", criterion_ids=[target, extra],
               image_refs=list(basis["visual_evidence"]), reference_checks=[{"source": "r2", **check}])
    with pytest.raises(InvalidPrototypeReview, match="visual_defect_requires_grounded_finding"):
        validate_review(response, basis, origin)
    state = completion._initial_state(request, {}, [response], with_visual_feedback=True)
    ctx = completion._request(SimpleNamespace(request=request), state)
    task = ctx["prototype_review_completion"]
    assert task["pending_dimensions"] == ["consistency"] and not task["pending_criterion_ids"]
    assert task["visual_feedback"] == {"consistency": {"code": "visual_defect_requires_grounded_finding",
                                                     "unmatched_criterion_ids": [extra]}}
    positions = slots.contract(ctx)
    inverse = {cid: pos for pos, cid in positions["criteria"].items()}
    view = slots.request_view(positions, task)
    assert view["retained_defect_slots"] == [inverse[target]]
    assert view["visual_feedback"]["consistency"]["unmatched_slots"] == [inverse[extra]]
    schema = slots.provider_schema(strict_schema(completion.PrototypePart), positions)
    slots.verdict_schema(schema, ctx, slots=positions)
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    visual = {"judgment": "requirement_defect", "observation": "Menu hides the controls",
              "criterion_slots": [inverse[target]], "image_refs": row["image_refs"], "reference_checks": {"r2": check}}
    wire = {"answers": {}, "dispositions": {}, "visual_assessment": {"consistency": visual},
            "open_concern": "Retain the defect", "summary": "Checked both viewports"}
    validator.validate(wire)
    visual["criterion_slots"].append(inverse[extra])
    assert not validator.is_valid(wire)
    visual["criterion_slots"] = []
    assert not validator.is_valid(wire)
    visual["criterion_slots"] = [inverse[extra]]
    visual["judgment"] = "advisory"
    validator.validate(wire)
    del visual["reference_checks"]
    assert not validator.is_valid(wire)
    legacy = completion._initial_state(request, {}, [response])
    old = completion._request(SimpleNamespace(request=request), legacy)
    assert "visual_feedback" not in old["prototype_review_completion"]
    assert "retained_defect_slots" not in slots.contract(old)


_VISUAL_REPLY = '''
    positions = context["prototype_review_slots"]
    due, = [cid for cid in positions["criteria"].values() if cid.startswith("clause:")]
    extra = "specification:document"
    if not supplemental:
        finding, = prototype_verdict(context, approved=False).findings
        issues = [finding.model_copy(update={"criterion_id": due, "observation": reason})
                  for reason in ("Menu hides the controls", "Feedback moves the next card")]
        result = prototype_verdict(context, approved=False, findings=issues).model_dump(mode="json")
    else:
        assert supplemental["pending_dimensions"] == ["consistency"] and not positions["answers"]
        assert len(supplemental["retained_items"][due]["findings"]) == 2
    row = result["visual_assessment"][-1]
    row.update(judgment="requirement_defect", criterion_ids=[due, extra])
    if feedback := positions.get("visual_feedback"):
        assert feedback["consistency"]["code"] == "visual_defect_requires_grounded_finding"
        assert [positions["criteria"][s] for s in positions["retained_defect_slots"]] == [due]
        assert [positions["criteria"][s] for s in feedback["consistency"]["unmatched_slots"]] == [extra]
        row["criterion_ids"] = [due]
        if case.endswith("-incomplete"):
            result["visual_assessment"] = []
'''


@pytest.mark.parametrize("mode", ["new", "legacy", "legacy-incomplete", "legacy-occupied", "legacy-drift"])
async def test_visual_only_supplement_preserves_both_blockers_and_prior_receipts(product, monkeypatch, mode):
    engine, run, alias, kind, _ = product
    store, rid = engine.store, run.run
    work = engine.workspaces.allocate(rid, "integration", run.base)
    spec = IntakeResult(summary="UI", document="Show the fixture", frontend=True, requirements=[
        Requirement(id="FR-01", description="Form", acceptance=["Show the fixture"])])
    assessment = {**spec.model_dump(), "acceptance_schedule": [
        dict(key="form", requirement_id="FR-01", acceptance_index=0, behavior="Show the fixture",
             source_ref="specification", quote="Show the fixture", owner="prototype", due="prototype", evidence="source")]}
    store.checkpoints(rid, {"baseline": run.base, "clarify": assessment})
    anchor = '    if positions := context.get("prototype_review_slots"):'
    monkeypatch.setattr(offline, "_PROTOTYPE_RESPONSE", offline._PROTOTYPE_RESPONSE.replace(anchor, _VISUAL_REPLY + anchor))
    offline.fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype-visual-" + mode)
    browser = []

    async def ensure(*_):
        pass

    async def observe(directory, output, actions):
        browser.append(directory)
        return prototype_rows(directory, actions, engine.artifacts)

    async def prepare():
        return await engine._prepare_prototype(rid, work, spec, assessment, {}, "Show the fixture",
                                               frozen_design_candidates=[], defer_human=True)

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", observe)
    with controller_lock(store.root):
        if mode != "new":
            save = completion.completion.save

            def legacy_save(store, rid, key, previous, state, **kwargs):
                if previous is None:
                    state.pop("visual_feedback")
                return save(store, rid, key, previous, state, **kwargs)

            with monkeypatch.context() as legacy:
                legacy.setattr(completion.completion, "save", legacy_save)
                legacy.setattr(completion, "retry_legacy_visuals", lambda *_: None)
                with pytest.raises(ReviewCompletionStopped, match="连续两轮"):
                    await prepare()
            with store.connect() as db:
                key, = store.checkpoint_keys_db(db, rid, prefix="prototype-review-completion/")
            stopped = store.get(rid, key)
            assert stopped["no_progress"] == 2 and stopped["round"] == 3 and len(stopped["visuals"]) == 3
            if mode == "legacy-occupied":
                from auto_agents_2.faults import StateConflict
                store.checkpoint(rid, "infra/" + key + "/round/3/other-provider", {"pending": True})
                with pytest.raises(StateConflict):
                    await prepare()
                assert store.get(rid, key) == stopped
                return
            if mode == "legacy-drift":
                changed = {**stopped, "visuals": dict(stopped["visuals"])}
                changed["visuals"].pop("density")
                store.checkpoint(rid, key, changed)
                with pytest.raises(ReviewCompletionStopped, match="连续两轮"):
                    await prepare()
                assert store.get(rid, key) == changed
                return
        if mode == "legacy-incomplete":
            for _ in range(2):
                with pytest.raises(ReviewCompletionStopped):
                    await prepare()
            assert "review" not in store.get(rid, "prototype/pending")
            assert store.get(rid, key)["no_progress"] == 3
        else:
            with pytest.raises(Replan) as rejection:
                await prepare()
            assert rejection.value.diagnostic == "prototype_review_defect"
            review = store.get(rid, "prototype/pending")["review"]
            assert not review["approved"] and len(review["findings"]) == 2
            assert review["visual_assessment"][-1]["criterion_ids"] == [review["findings"][0]["criterion_id"]]
        if mode != "new":
            final = store.get(rid, key)
            assert final["round"] == 4 and final["visual_retry_round"] == 3
            assert final["items"] == stopped["items"]
            assert stopped["observations"].items() <= final["observations"].items()
            assert stopped["visuals"].items() <= final["visuals"].items()
    assert len(browser) == 1 and not store.get(rid, "prototype_approval")
    event = next(e for e in store.events(rid) if e["kind"] == "review.completion" and e["data"].get("pending_visuals"))
    assert event["data"]["pending_visuals"] == {"consistency": "visual_defect_requires_grounded_finding"}
    assert event["data"]["no_progress"] == (0 if mode == "new" else 2)
    output = StringIO()
    ProgressDisplay(Console(file=output, width=240), False).event(event)
    assert "待核验组件一致性" in output.getvalue() and "缺少对应的缺陷记录" in output.getvalue()
    assert sum(e["kind"] == "agent.started" and e["data"]["operation"].startswith("prototype-review-completion/")
               for e in store.events(rid)) == (1 if mode == "new" else 3)
