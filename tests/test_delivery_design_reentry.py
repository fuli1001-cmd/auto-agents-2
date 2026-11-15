"""Real delivery merge inputs; the frozen primitive enables no owner dispatch."""
import asyncio
import copy
from pathlib import Path

import pytest
from test_delivery import commit, fixture
from test_reintegration_architecture_binding import ARCHITECTURE, ORIGINAL, ArchitectureAdvancingAgent
from test_workflow import engine

from auto_agents_2.candidate_delivery import CandidateDelivery
from auto_agents_2.delivery_design_reentry import DeliveryDesignReentry
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.util import digest


async def frozen_merge(tmp_path, monkeypatch, *, preflight=None):
    project, request = fixture(tmp_path)
    agent = ArchitectureAdvancingAgent(project, False)
    workflow = engine(project, agent)
    Path(project, ARCHITECTURE).parent.mkdir(parents=True)
    Path(project, ARCHITECTURE).write_text(ORIGINAL)
    commit(project, "Original architecture fixture")
    observed = {}
    def before_strict_gate(delivery, parent, ref):
        rid = ref.run
        journal = workflow.store.get(rid, "delivery/journal")
        pending_key = "candidate/delivery-recheck/" + digest([journal["candidate_binding"], journal["incoming"]])
        pending = workflow.store.get(rid, pending_key)
        owner = DeliveryDesignReentry(workflow)
        if preflight:
            pending = preflight(workflow, rid, journal, pending_key, pending)
            with pytest.raises(StateConflict):
                owner.reserve(rid, journal, pending_key, pending)
            key, record = None, None
        else:
            key, record = owner.reserve(rid, journal, pending_key, pending)
        observed.update(rid=rid, key=key, record=record, journal=journal, pending_key=pending_key, pending=pending)
        raise asyncio.CancelledError("Frozen input only; no design owner is enabled")
    monkeypatch.setattr(CandidateDelivery, "require_contract_source", before_strict_gate)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(request))
    return workflow, agent, observed


@pytest.mark.parametrize("field", ["merge", "parent", "spec", "base"])
async def test_initial_design_input_rejects_pending_unrelated_to_actual_merge(tmp_path, monkeypatch, field):
    changed = {}
    def replace(workflow, rid, journal, key, pending):
        pending = copy.deepcopy(pending)
        if field == "merge":
            pending["merge"]["tree"] = pending["merge"]["incoming_public_tree"]
        elif field == "parent":
            pending["parent"]["id"] = "candidate_other"
        elif field == "spec":
            pending["spec"]["generation"] += 1
        else:
            pending["base"] = journal["candidate"]
        workflow.store.checkpoint(rid, key, pending)
        changed.update(key=key, pending=pending)
        return pending
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch, preflight=replace)
    assert value["record"] is None
    assert workflow.store.get(value["rid"], changed["key"]) == changed["pending"]
    with workflow.store.connect() as db:
        assert not list(workflow.store.checkpoint_rows_db(db, value["rid"], prefix="delivery/design-reentry/"))
    assert workflow.store.get(value["rid"], "delivery/journal") == value["journal"]
    assert not agent.reintegrated_contexts


async def test_design_reentry_freezes_real_merge_once_without_advancing_gates(tmp_path, monkeypatch):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key, record = value["rid"], value["key"], value["record"]
    owner = DeliveryDesignReentry(workflow)
    calls, rounds = list(agent.calls), workflow.store.task_origin_state(rid)
    assert record["phase"] == "frozen"
    assert owner.reserve(rid, value["journal"], value["pending_key"], value["pending"]) == (key, record)
    assert owner.require_current(rid, key) == record
    frozen = workflow.artifacts.json(record["input"])
    old = frozen["old_design_bundle"]["documents"][ARCHITECTURE]
    new = frozen["proposed_design_bundle"]["documents"][ARCHITECTURE]
    assert old["entry"]["hash"] != new["entry"]["hash"]
    assert workflow.artifacts.bytes(old["document"]["object"]) == ORIGINAL.encode()
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert workflow.store.get(rid, "delivery/receipt") is None
    assert workflow.store.task_origin_state(rid) == rounds and agent.calls == calls
    assert not agent.reintegrated_contexts


@pytest.mark.parametrize("change", ["budget", "answer", "source", "review_artifact", "preimage", "input"])
async def test_frozen_design_reentry_rejects_drift_without_refreshing_input(tmp_path, monkeypatch, change):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key, record = value["rid"], value["key"], value["record"]
    before = list(agent.calls)
    owner = DeliveryDesignReentry(workflow)
    frozen = workflow.artifacts.json(record["input"])
    file = None
    if change == "budget":
        changed = {"round": 71, "stalled": 3}
        workflow.store.checkpoint(rid, "rounds/concurrent-origin", changed)
    elif change == "answer":
        q = workflow.store.request(rid, "clarify/reentry/0", "Changed requirement", "current-version")
        workflow.store.answer(q["id"], "Retain this submitted requirement")
        assert workflow.store.submitted_answers(rid)
    elif change == "source":
        file = Path(value["pending"]["candidate"]["source"], ARCHITECTURE)
        file.write_text("Preserve this concurrent document change")
    elif change == "review_artifact":
        ref = frozen["guards"]["candidate/design"]["review_artifact"]
        file = workflow.artifacts.root / ref["hash"][:2] / ref["hash"]
        file.write_text("Preserve this concurrent document change")
    elif change == "preimage":
        pending = {**value["pending"], "summary": "Another caller input"}
        with pytest.raises(StateConflict, match="input preimage"):
            owner.reserve(rid, value["journal"], value["pending_key"], pending)
        assert workflow.store.get(rid, key) == record
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert agent.calls == before
        return
    else:
        frozen["extra"] = "Another archived input"
        replacement = {**record, "input": workflow.artifacts.put(frozen, "delivery_design_reentry_input")}
        workflow.store.checkpoint(rid, key, replacement)
        with pytest.raises(StateConflict, match="immutable"):
            workflow.store.checkpoint(rid, key + "/input", {"version": 1, "input": replacement["input"]})
    with pytest.raises((StateConflict, ValueError)):
        owner.require_current(rid, key)
    assert workflow.store.get(rid, key) == (replacement if change == "input" else record)
    if change == "budget":
        assert workflow.store.get(rid, "rounds/concurrent-origin") == changed
    if file:
        assert file.read_text() == "Preserve this concurrent document change"
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert agent.calls == before and not agent.reintegrated_contexts


@pytest.mark.parametrize("change", ["root", "marker", "mode", "empty", "authority", "acceptance", "replans"])
async def test_design_input_rechecks_complete_integration_and_original_approval(tmp_path, monkeypatch, change):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key, record = value["rid"], value["key"], value["record"]
    frozen = workflow.artifacts.json(record["input"])
    work = Path(value["pending"]["integration"])
    calls = list(agent.calls)
    row = path = None
    if change == "root":
        work.chmod(0o700)
        path = work
    elif change == "marker":
        path = work / ".git"
        path.chmod(0o640)
    elif change == "mode":
        path = work / ARCHITECTURE
        path.chmod(0o640)
    elif change == "empty":
        path = work / "user/nested/empty"
        path.mkdir(parents=True)
    elif change == "authority":
        name = frozen["guards"]["authority/accepted/design"]["review_key"]
        row = {"newer": "preserve replacement"}
        workflow.store.checkpoint(rid, name, row)
    elif change == "acceptance":
        name = "workspace-candidate/" + frozen["guards"]["candidate/design"]["candidate"]["id"]
        row = workflow.store.get(rid, name)
        row["acceptance"] = frozen["guards"]["workspace-candidate/" + value["pending"]["parent"]["id"]]["acceptance"]
        workflow.store.checkpoint(rid, name, row)
    else:
        workflow.store.update(rid, replans=47)
    with pytest.raises(StateConflict):
        DeliveryDesignReentry(workflow).require_current(rid, key)
    assert workflow.store.get(rid, key) == record
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    if path is not None:
        assert path.exists()
    if row is not None:
        assert workflow.store.get(rid, name) == row
    if change == "replans":
        assert workflow.store.run(rid)["data"]["replans"] == 47
    assert agent.calls == calls and not agent.reintegrated_contexts


async def test_guard_reference_inventory_uses_current_transaction_not_prior_gets(tmp_path, monkeypatch):
    """Inventory closure only: these replacements do not grant design approval."""
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    frozen = workflow.artifacts.json(value["record"]["input"])
    old = frozen["guards"]["authority/accepted/design"]
    old_candidate = frozen["guards"]["candidate/design"]["candidate"]["id"]
    row = copy.deepcopy(frozen["guards"][old["review_key"]])
    response = ReviewResult.model_validate(row["review"]).model_copy(update={"summary": "Another same-document observation"})
    proof_key = "authority/reviews/" + digest(response.model_dump())
    row.update(review=response.model_dump(), review_hash=digest(response.model_dump()))
    candidate = copy.deepcopy(frozen["guards"]["candidate/design"])
    candidate["candidate"] = value["pending"]["candidate"]
    current = {"authority/accepted/design": {**old, "review_key": proof_key, "review_hash": row["review_hash"]},
               "candidate/design": candidate, proof_key: row}
    # Commit after the former implementation's independent reference read, but
    # before its guard snapshot. Real Store values must survive enumeration.
    stale_extra = [old["review_key"], "workspace-candidate/" + old_candidate]
    workflow.store.checkpoints(rid, current)
    with workflow.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        guards = DeliveryDesignReentry(workflow)._guards(db, rid, stale_extra)
    new_candidate = "workspace-candidate/" + candidate["candidate"]["id"]
    assert guards[proof_key] == row
    assert guards[new_candidate] == workflow.store.get(rid, new_candidate)
    for name, expected in current.items():
        assert workflow.store.get(rid, name) == expected
    with pytest.raises(StateConflict):
        DeliveryDesignReentry(workflow).require_current(rid, key)
