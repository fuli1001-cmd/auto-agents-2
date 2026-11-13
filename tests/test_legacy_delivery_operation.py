import asyncio

import pytest
from authority_review_fixtures import seed_original
from test_workflow import CodingAgent, engine

from auto_agents_2.errors import AA2Error
from auto_agents_2.models import Change, ImplementationResult
from auto_agents_2.util import digest
from auto_agents_2.workspace import git, tree_hash


def retained(tmp_path):
    actor = CodingAgent()
    workflow = engine(tmp_path, actor)
    (tmp_path / "app.py").write_text("value = 1\n")
    base = workflow.workspaces.checkpoint(tmp_path, "refs/aa2/fixture/base", "legacy fixture base")
    rid = workflow.store.admit("historical delivery repair", {})["id"]
    seed_original(workflow, rid)
    proposal = ImplementationResult(summary="Retained historical repair", changes=[
        Change(path="app.py", operation="replace", old_text="value = 1\n", content="value = 2\n")])
    feedback, scopes = {"failure": "recorded historical failure"}, ["app.py"]
    feedback_id = digest([feedback, scopes])
    pending = {"identity": digest(["original", feedback_id]), "trigger": "original", "feedback_identity": feedback_id,
        "feedback": feedback, "scopes": scopes, "base_source": tree_hash(tmp_path), "base_head": base,
        "round": 4, "rejection": {}, "recovery_permit": None, "proposal": proposal.model_dump()}
    workflow.store.checkpoints(rid, {"candidate/delivery-repair": pending, "rounds/delivery": {"round": 4}})
    return workflow, rid, pending, feedback, scopes


@pytest.mark.parametrize("damage", ["missing", "no_result", "protocol", "rejected", "scope", "observation", "archive"])
async def test_legacy_delivery_cannot_reserve_or_dispatch_a_new_json_author(tmp_path, monkeypatch, damage):
    workflow, rid, pending, feedback, scopes = retained(tmp_path)
    if damage == "missing":
        pending = None
    elif damage == "no_result":
        pending.pop("proposal")
    elif damage == "protocol":
        pending["output_protocol"] = "workspace-files-v1"
    elif damage == "rejected":
        pending["phase"] = "rejected"
    elif damage == "archive":
        workflow.store.checkpoint(rid, "legacy-delivery-operation/" + pending["identity"], {"version": 1, "wires": {}})
    workflow.store.checkpoint(rid, "candidate/delivery-repair", pending)
    def forbidden(*args, **kwargs):
        raise AssertionError("No new decision, author or patch application is allowed")
    monkeypatch.setattr(workflow.recovery, "delivery_decision", forbidden)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", forbidden)
    before = tree_hash(tmp_path), git(tmp_path, "rev-parse", "HEAD")
    for _ in range(2):
        with pytest.raises(AA2Error):
            await workflow._delivery_repair(rid, tmp_path, feedback,
                ["other.py"] if damage == "scope" else scopes,
                observation="new" if damage == "observation" else "original")
    assert workflow.store.get(rid, "candidate/delivery-repair") == pending
    assert workflow.store.get(rid, "rounds/delivery") == {"round": 4}
    assert not workflow.agent.calls
    assert (tree_hash(tmp_path), git(tmp_path, "rev-parse", "HEAD")) == before


@pytest.mark.parametrize("interrupted", [False, True])
async def test_exact_historical_delivery_proposal_applies_once_and_reconciles_git(tmp_path, monkeypatch, interrupted):
    workflow, rid, pending, feedback, scopes = retained(tmp_path)
    with workflow.store.connect() as db:
        original_wire = workflow.store.checkpoint_wire_bytes_db(db, rid, "candidate/delivery-repair")
    async def old_decision(*args, **kwargs):
        assert workflow.store.get(rid, "candidate/delivery-repair")["identity"] == pending["identity"]
        return "repair"
    monkeypatch.setattr(workflow.recovery, "delivery_decision", old_decision)
    finish = workflow.workspaces.finish_checkpoint
    def completed_then_interrupted(*args, **kwargs):
        finish(*args, **kwargs)
        raise asyncio.CancelledError()
    if interrupted:
        monkeypatch.setattr(workflow.workspaces, "finish_checkpoint", completed_then_interrupted)
        with pytest.raises(asyncio.CancelledError):
            await workflow._delivery_repair(rid, tmp_path, feedback, scopes, observation="original")
        monkeypatch.setattr(workflow.workspaces, "finish_checkpoint", finish)
    await workflow._delivery_repair(rid, tmp_path, feedback, scopes, observation="original")
    current = workflow.store.get(rid, "candidate/delivery-repair")
    assert current["proposal"] == pending["proposal"]
    archive = workflow.store.get(rid, "legacy-delivery-operation/" + pending["identity"])
    assert workflow.artifacts.bytes(archive["wires"]["consumer"]) == original_wire
    assert (tmp_path / "app.py").read_text() == "value = 2\n"
    assert current["commit"] == git(tmp_path, "rev-parse", "HEAD")
    assert workflow.agent.calls == [("review", True)]
    assert workflow.store.get(rid, "rounds/delivery") == {"round": 4}
    await workflow._delivery_repair(rid, tmp_path, feedback, scopes, observation="original")
    assert workflow.agent.calls == [("review", True)]


async def test_old_anchor_mismatch_cannot_open_new_body_correction(tmp_path, monkeypatch):
    workflow, rid, pending, feedback, scopes = retained(tmp_path)
    pending["proposal"]["changes"][0]["old_text"] = "not in retained source"
    workflow.store.checkpoint(rid, "candidate/delivery-repair", pending)
    async def old_decision(*args, **kwargs):
        return "repair"
    monkeypatch.setattr(workflow.recovery, "delivery_decision", old_decision)
    with pytest.raises(AA2Error):
        await workflow._delivery_repair(rid, tmp_path, feedback, scopes, observation="original")
    assert not workflow.agent.calls
    assert (tmp_path / "app.py").read_text() == "value = 1\n"
    assert workflow.store.get(rid, "rounds/delivery") == {"round": 4}
    assert workflow.store.get(rid, "candidate/delivery-repair")["proposal"] == pending["proposal"]
