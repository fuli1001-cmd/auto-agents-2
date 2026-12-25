"""Exercise real candidate ownership and dispatch with an offline provider."""
import asyncio
from copy import deepcopy

import pytest
import test_ordinary_dispatch as offline
from browser_fixtures import prototype_rows
from test_ordinary_dispatch import fixture_runtime
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from test_visual_parameters import plan
from visual_design_fixtures import visual_brief

from auto_agents_2 import visual_parameters
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.models import IntakeResult
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.prototype_contract import source_context
from auto_agents_2.prototype_versions import CATALOG, PENDING
from auto_agents_2.util import digest
from auto_agents_2.visual_design import UIDesign


@pytest.mark.parametrize("revision", ["modify", "design"])
async def test_user_revision_resumes_reserved_writer_and_reaches_independent_review(product, monkeypatch, revision):
    engine, original, alias, kind, _ = product
    store, rid = engine.store, original.run
    work = engine.workspaces.allocate(rid, "integration", original.base)
    spec = IntakeResult(summary="UI", document="Show the fixture.", frontend=True)
    if revision == "design":
        spec.visual_brief = visual_brief()

        async def study(*args, **kwargs):
            return {"version": 3, "primary": "project", "reason": "Fixture theme", "instruction": "",
                    "decision_protocol": 1, "parameters": visual_parameters.conclusions(plan(), [], []),
                    "materials": {"source_ids": ["project"], "sources": [], "images": [], "gaps": []}}

        monkeypatch.setattr("auto_agents_2.candidate_prototype.prepare_study", study)
    store.checkpoints(rid, {"baseline": original.base, "clarify": spec.model_dump()})
    if spec.visual_brief:
        UIDesign(store, engine.artifacts).bind_brief(
            rid, spec.model_dump(), source_context(store, engine.artifacts, rid)["prototype_requirement_source"])
    script = offline._PROTOTYPE_RESPONSE.replace('elif "decision_request" in context', '''
    if "previous_prototype" in context:
        patch = context["prototype_action_guide"]["patch"]
        assert patch["count"] == 1 and patch["proposal_field"] == "previous_prototype"
        assert patch["candidate_seal"] == context["previous_prototype"]["document_refs"][0]["seal"]
        if "design_choice" not in context["prototype_version"]:
            result["browser_actions"] = dict(mode="patch", edits=[], append=[
                dict(route="/index.html?toolbar", action="expect_text", selector="h1", value="Fixture")])
    else:
        assert "patch" not in context["prototype_action_guide"]
elif "decision_request" in context''')
    monkeypatch.setattr(offline, "_PROTOTYPE_RESPONSE", script)
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype")
    observed, prompts, renders, reserved = [], [], [], []
    invoke = engine.agent.invoke

    async def browser(directory, output, actions):
        if revision == "modify" and renders:
            assert [a.route for a in actions] == ["/index.html", "/index.html?toolbar"]
        renders.append(directory)
        return prototype_rows(directory, actions, engine.artifacts)

    async def ensure(*args):
        pass

    async def answer(question):
        prompts.append(question["id"])
        if question["key"] == "prototype-approval":
            assert store.get(rid, "prototype_approval") is None
            label = question["interaction"]["prototype_version"]
            assert store.get(rid, PENDING)["review"]["approved"]
            if label == "A1":
                if revision == "modify":
                    # A different, older automatic correction must not own this manual fork.
                    store.update(rid, replans=4)
                    store.checkpoint(rid, "recovery/gate-history/3", {"checkpoints": {
                        PENDING: {"candidate": {"id": "candidate_previous_failure"}}}})
                    return "2"
                return next(o["key"] for o in question["interaction"]["options"] if o["value"] == "design")
            assert label == "A2" and len(renders) == 2
            return "1"
        if revision == "design":
            assert question["key"] == f"prototype-version/{prompts[0]}/design"
            return next(o["key"] for o in question["interaction"]["options"] if o["value"] == "theme/1")
        assert question["key"] == f"prototype-version/{prompts[0]}/feedback"
        return "Simplify the toolbar"

    async def dispatch(stage, context, schema, workspace, run, key, fresh, *, access):
        args = (stage, context, schema, workspace, run, key, fresh, access)
        if key == "prototype/workspace/2" and not reserved:
            reserved.append(access)
            raise asyncio.CancelledError
        ticket = engine.agent.ordinary_ticket(*args)
        if reserved:
            assert CATALOG in dict(ticket.guards)
            assert not any(k.startswith("recovery/gate-history/") for k, _ in ticket.guards)
            if revision == "design":
                assert context["prototype_version"]["design_choice"]["selection"] == "theme/1"
            else:
                assert context["prototype_version"]["feedback"] == "Simplify the toolbar"
            if stage == "prototype":
                assert access == reserved[0]
                assert (workspace / "design/prototypes/index.html").read_text() == "<h1>Fixture</h1>"
                check_drift(engine, ticket, args)
            else:
                assert key == "prototype-review/candidate/" + access.candidate.seal["hash"]
                assert any(c["id"] == "version:" + prompts[1] for c in context["prototype_review_basis"]["criteria"])
        observed.append(ticket.role)
        return await invoke(*args[:-1], access=access)

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", browser)
    monkeypatch.setattr(engine, "question_handler", answer)
    monkeypatch.setattr(engine.agent, "invoke", dispatch)

    async def prepare():
        with controller_lock(store.root):
            return await engine._prepare_prototype(rid, work, spec, spec.model_dump(), {}, spec.document,
                                                   frozen_design_candidates=[])

    with pytest.raises(asyncio.CancelledError):
        await prepare()
    assert observed == ["author", "read_only"] and len(prompts) == 2
    assert store.get(rid, "infra/prototype/workspace/2/" + alias) is None
    assert store.get(rid, "authoring/" + digest(["prototype", 2]))["status"] == "dispatched"
    await prepare()
    assert observed == ["author", "read_only", "author", "read_only"]
    assert len(prompts) == 3 and store.get(rid, "prototype_approval")["human"]["question_id"] == prompts[2]
    assert store.get(rid, CATALOG)["selected"] == "A2"
    assert store.get(rid, PENDING)["candidate"]["id"] == reserved[0].candidate.id
    original_actions = store.get(rid, "invocation/prototype/workspace/1")["result"]["browser_actions"]
    expanded = store.get(rid, "invocation/prototype/workspace/2")["result"]["browser_actions"]
    assert len(original_actions) == 1 and expanded[:1] == original_actions
    assert expanded == store.get(rid, PENDING)["document"]["browser_actions"]


def check_drift(engine, ticket, args):
    store, run = engine.store, ticket.run
    catalog = store.get(run, CATALOG)
    with store.connect() as db:
        assert ticket.owns_db(store, db)
    for field in ("active", "intent", "snapshot"):
        changed = deepcopy(catalog)
        if field == "active":
            changed["active"] = "A1"
        elif field == "intent":
            changed["intent"]["feedback"] = "Different change"
        else:
            row = changed["versions"]["A1"]
            snapshot = engine.artifacts.json(row["snapshot"])
            snapshot["pending"]["candidate"]["id"] = "candidate_other"
            row["snapshot"] = engine.artifacts.put(snapshot, "prototype-version")
        store.checkpoint(run, CATALOG, changed)
        with store.connect() as db:
            assert not ticket.owns_db(store, db)
        with pytest.raises(PolicyViolation):
            engine.agent.ordinary_ticket(*args)
        store.checkpoint(run, CATALOG, catalog)
    for key in ("question", "feedback_question"):
        qid = catalog["intent"][key]
        with store.connect() as db:
            db.execute("UPDATE questions SET superseded=1 WHERE id=?", (qid,))
            assert not ticket.owns_db(store, db)
        with pytest.raises(PolicyViolation):
            engine.agent.ordinary_ticket(*args)
        with store.connect() as db:
            db.execute("UPDATE questions SET superseded=0 WHERE id=?", (qid,))
    assert engine.agent.ordinary_ticket(*args) == ticket
