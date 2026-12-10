import asyncio

import pytest
from browser_fixtures import prototype_rows
from test_candidate_prototype import run, setup
from test_ui_comparison import block

from auto_agents_2 import repair_history
from auto_agents_2.display import rollback_reason
from auto_agents_2.engine import Replan
from auto_agents_2.errors import PrototypeBrowserError, RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata, Requirement
from auto_agents_2.recovery import RecoveryDecision
from auto_agents_2.util import digest


@pytest.mark.parametrize("repair", ["declaration", "page_drift", "action_drift", "repeat"])
async def test_scenario_repair_after_a_distinct_browser_failure(tmp_path, monkeypatch, repair):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, spec, author, seen = case
    engine.store.update(rid, ui_comparison_version=1)
    spec.requirements = [Requirement(id="R1", description="Show the fixture", acceptance=["Visible"])]
    engine.store.checkpoint(rid, "clarify", spec.model_dump())
    invoke = author.invoke
    generations = []

    async def authored(stage, context, schema, work, *args, **kwargs):
        if stage != "prototype":
            return await invoke(stage, context, schema, work, *args, **kwargs)
        result = await invoke(stage, context, DocumentMetadata, work, *args, **kwargs)
        generations.append(work)
        number = len(generations)
        scenario = {"id": "initial-form", "route": "/index.html", "requirements": ["R1"],
                    "fixture": "", "fixture_actions": [0] if number == 2 or number == 3 and repair == "repeat" else []}
        (work / "docs/aa2/prototype.md").write_text(block("aa2-ui-scenarios", [scenario]))
        if number == 1:
            (work / "design/prototypes/index.html").write_text("<h1>Wrong text</h1>")
        if number == 3:
            assert "fixture_actions is [0]" in context["controller_feedback"]
            assert "only" in context["controller_feedback"]
            if repair == "page_drift":
                (work / "design/prototypes/index.html").write_text("<h1>Unexpected redraw</h1>")
            elif repair == "action_drift":
                result.browser_actions[0].value = "Unexpected assertion"
        basis = context["workspace_authoring"].get("repair_basis")
        if not basis:
            return result
        return schema.model_validate({**result.model_dump(), "repair_account": {
            "basis_hash": basis, "trigger": "Previous prototype gate failed",
            "cause_and_evidence": "Inspect the recorded declaration or assertion",
            "affected_scope": "The reported prototype case", "change": "Correct the reported case",
            "original_case": "Open the form", "related_case": "Open a data-dependent view",
            "counterexample": "Missing fixture coverage still fails", "expected_observation": "Valid scenario and exact browser actions"}})

    async def render(directory, output, actions):
        seen["browser"].append(directory)
        rows = prototype_rows(directory, actions, engine.artifacts)
        for row in rows:
            row["viewport_height"] = 900 if row["viewport"] == 1440 else 844
            sha = row["image_artifact"]["hash"]
            row["screenshot"] = str(engine.artifacts.root / sha[:2] / sha)
        if len(seen["browser"]) == 1:
            rows[0].update(errors=["Observed a different title"], actions=[], failed_action=actions[0].model_dump())
            raise PrototypeBrowserError("Text assertion failed", rows[:1], failure_kind="prototype_text_mismatch")
        return rows

    monkeypatch.setattr(author, "invoke", authored)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", render)
    for number, kind in ((0, "browser"), (1, "declaration")):
        with pytest.raises(Replan) as error:
            await run(case)
        assert error.value.prototype_failure["kind"] == kind and len(seen["browser"]) == 1
        if kind == "declaration":
            assert not engine.store.get(rid, "replanning/evidence/prototype-browser")["comparable"]
        engine._controller_replan(rid, error.value)
        await engine._resume_replan(rid)
        archived = engine.store.get(rid, f"recovery/gate-history/{number}")
        assert engine.store.get(rid, archived["pending"]["permit"])["actor"] == "rule"
        assert not engine.store.pending(rid)
        if kind == "declaration":
            event = [row for row in engine.store.events(rid) if row["kind"] == "replan.completed"][-1]
            assert "fixture_actions is [0]" in rollback_reason(event["data"])

    if repair == "declaration":
        await run(case)
        pending = engine.store.get(rid, "prototype/pending")
        assert pending["parent"]["source"] == str(generations[1])
        assert pending["ui_reference"]["scenarios"][0]["fixture_actions"] == []
        assert pending["ui_reference"]["scenarios"][0]["actions"][0]["value"] == "Fixture"
        assert len(seen["browser"]) == 2 and len(seen["human"]) == 1
        return
    if repair != "repeat":
        with pytest.raises(StateConflict, match="outside its declaration"):
            await run(case)
        assert len(seen["browser"]) == 1 and not seen["human"]
        return

    with pytest.raises(Replan) as error:
        await run(case)
    engine._controller_replan(rid, error.value)
    pending = engine.store.get(rid, "replanning/pending")
    failure = engine._upstream_replan_failure(pending)
    suggested = RecoveryDecision(failure_id=failure.id, action="prototype", budget_owner="gates", reason=pending["reason"])
    observed = repair_history.observations(engine, rid, failure, suggested)
    guards, prior = repair_history.previous_attempts(engine.store, rid, observed, "new-permit")
    targets = repair_history.method_targets(engine, rid, observed, prior, failure, guards)
    topic, = observed
    current, = observed[topic]
    previous, = prior[topic]["observations"]
    comparison = {"current": observed, "previous": prior}
    request = {**comparison, "comparison_hash": digest(comparison), "allowed_actions": ["prototype"], "method_targets": targets}
    result = repair_history.MethodAssessment(comparison_hash=request["comparison_hash"], action="prototype",
        prerequisite="in_scope", user_question="", comparisons=[repair_history.MethodComparison(
            current_id=current["id"], previous_id=previous["id"], relationship="shared_cause",
            cause="Fixture actions are indexed for an empty fixture", location="initial-form",
            previous_method="Repeat the existing declaration", next_method="Declare ordinary assertions only as browser actions",
            original_case="Data-independent form", sibling_case="Another data-independent view",
            counterexample="A populated fixture still requires its assertions", expected="Validate the corrected document",
            strategy="correct_interpretation", previous_strategy="repeat_existing",
            current_fact="fixture_actions is [0]", previous_fact="fixture_actions is [0]",
            target=current["prototype_failure"]["target"], previous_target=previous["prototype_failure"]["target"],
            change_supported=True)])
    repair_history.validate(result, request)
    result.comparisons[0].previous_target = "unregistered target"
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(result, request)

    async def pause(question):
        assert "initial-form" in question["prompt"]
        return "n"

    engine.question_handler = pause
    with pytest.raises(asyncio.CancelledError):
        await engine._resume_replan(rid)
    assert len(generations) == 3 and len(seen["browser"]) == 1

    archive_key = f"recovery/gate-history/{previous['generation']}"
    archive = engine.store.get(rid, archive_key)
    engine.store.checkpoint(rid, archive_key, {**archive, "version": 0})
    with pytest.raises(StateConflict, match="exact archived observation"):
        repair_history.method_targets(engine, rid, observed, prior, failure, {})
