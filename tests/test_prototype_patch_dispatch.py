"""Exercise the actual managed provider wire and recovery with offline test transports."""
import pytest
import test_ordinary_dispatch as offline
from browser_fixtures import prototype_rows
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source

from auto_agents_2.engine import Replan
from auto_agents_2.errors import PrototypeBrowserError
from auto_agents_2.models import IntakeResult
from auto_agents_2.ordinary_managed_launch import controller_lock


async def test_repair_wire_expands_before_rechecking_every_route_and_publication(product, monkeypatch):
    engine, run, alias, kind, _ = product
    store, rid = engine.store, run.run
    work = engine.workspaces.allocate(rid, "integration", run.base)
    spec = IntakeResult(summary="UI", document="Show the fixture", frontend=True)
    store.checkpoints(rid, {"baseline": run.base, "clarify": spec.model_dump()})
    script = offline._PROTOTYPE_RESPONSE.replace('elif "decision_request" in context', '''
    guide = context["prototype_action_guide"]
    schema = json.loads(pathlib.Path(provider[provider.index(schema_arg)+1]).read_text())
    assert "WHOLE" in schema["$defs"]["BrowserAction"]["properties"]["value"]["description"]
    if "patch" in guide:
        assert guide["patch"]["count"] == 1
        assert "anyOf" in schema["properties"]["browser_actions"]
        result["browser_actions"] = dict(mode="patch", edits=[dict(index=0, selector="h1", value="Fixture")],
            append=[dict(route="/index.html?case=additional", action="expect_text", selector="h1", value="Fixture")])
        if "controller_answer_positions" in context:
            result["repair_account"].pop("basis_hash")
    else:
        result["browser_actions"][0]["value"] = "Fix"
elif "decision_request" in context''')
    monkeypatch.setattr(offline, "_PROTOTYPE_RESPONSE", script)
    offline.fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype-edit")
    browser = []

    async def ensure(*_):
        pass

    async def observe(directory, output, actions):
        rows = prototype_rows(directory, actions, engine.artifacts)
        browser.append(rows)
        if len(browser) == 1:
            assert actions[0].value == "Fix"
            rows[0].update(errors=["Incomplete text"], actions=[], failed_action=actions[0].model_dump())
            raise PrototypeBrowserError("Wrong text", rows[:1], failure_kind="prototype_text_mismatch")
        assert all(a.value == "Fixture" for a in actions)
        return rows

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", observe)
    async def prepare():
        return await engine._prepare_prototype(rid, work, spec, spec.model_dump(), {}, "Show the fixture",
                                               frozen_design_candidates=[], defer_human=True)
    with controller_lock(store.root):
        with pytest.raises(Replan) as stopped:
            await prepare()
        engine._controller_replan(rid, stopped.value)
        await engine._resume_replan(rid)
        document, _ = await prepare()
    assert [len(rows) for rows in browser] == [2, 4]
    assert [a.route for a in document.browser_actions] == ["/index.html", "/index.html?case=additional"]
    actions = store.get(rid, "invocation/prototype/workspace/2")["result"]["browser_actions"]
    assert actions == document.model_dump()["browser_actions"]
    assert store.get(rid, "prototype/pending")["review"]["approved"]
    assert not store.get(rid, "prototype_approval")


async def test_wrong_parent_finding_preserves_verified_rows_and_needs_disposition(product, monkeypatch):
    from auto_agents_2.models import Requirement

    engine, run, alias, kind, _ = product
    store, rid = engine.store, run.run
    work = engine.workspaces.allocate(rid, "integration", run.base)
    spec = IntakeResult(summary="UI", document="Show the fixture", frontend=True, requirements=[
        Requirement(id="FR-01", description="Form", acceptance=["Show the fixture"])])
    assessment = {**spec.model_dump(), "acceptance_schedule": [
        dict(key="form", requirement_id="FR-01", acceptance_index=0, behavior="Show the fixture",
             source_ref="specification", quote="Show the fixture", owner="prototype", due="prototype", evidence="source")]}
    store.checkpoints(rid, {"baseline": run.base, "clarify": assessment})
    script = offline._PROTOTYPE_RESPONSE.replace('    if positions := context.get("prototype_review_slots"):', '''
    bad = "requirement:0:FR-01"
    positions = context["prototype_review_slots"]
    assert positions["version"] == 2
    if not supplemental:
        finding, = prototype_verdict(context, approved=False).findings
        item = finding.model_copy(update={"criterion_id":bad})
        result = prototype_verdict(context, approved=False, findings=[item]).model_dump(mode="json")
    else:
        assert bad in supplemental["pending_criterion_ids"]
        assert "stage:prototype" in supplemental["retained_items"]
        identity, = supplemental["prior_findings"]
        result["dispositions"] = [dict(finding_hash=identity, criterion_id="", evidence_refs=["candidate"],
                                     reason="Withdraw after checking the exact behavior in the sealed page.")]
    if positions := context.get("prototype_review_slots"):''')
    monkeypatch.setattr(offline, "_PROTOTYPE_RESPONSE", script)
    offline.fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype-source-finding")
    calls = []

    async def ensure(*_):
        pass

    async def observe(directory, output, actions):
        calls.append(directory)
        return prototype_rows(directory, actions, engine.artifacts)

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", observe)
    with controller_lock(store.root):
        await engine._prepare_prototype(rid, work, spec, assessment, {}, "Show the fixture",
                                        frozen_design_candidates=[], defer_human=True)
    assert len(calls) == 1 and store.get(rid, "prototype/pending")["review"]["approved"]
    assert any(e["kind"] == "prototype.review_invalid" and e["data"]["code"] == "cite_specific_due_acceptance_clause"
               for e in store.events(rid))
    assert any(e["kind"] == "review.completion" and e["data"]["complete"] for e in store.events(rid))
    assert not store.get(rid, "prototype_approval")
