"""Controller-entry seams only; final adoption itself has production fault tests."""
import copy
from types import SimpleNamespace

import pytest

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.delivery_design_reentry import PREFIX, DeliveryDesignReentry
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.faults import StateConflict
from auto_agents_2.store import Store
from auto_agents_2.util import digest


def entry(tmp_path, monkeypatch, *, adopted=False, owned=True):
    store = Store(tmp_path)
    rid = store.admit("Synthetic entry-routing input", {})["id"]
    artifacts = ArtifactStore(store.root)
    original_baseline = artifacts.put({"commit": "original", "contracts": {}}, "candidate_baseline")
    original_ref = CandidateRef(id="original", run=rid, source=str(tmp_path / "source"),
        directory_identity=[1, 2], directory_mode=0o755, baseline=original_baseline)
    original = {"phase": "reintegrating", "candidate_binding": {"candidate": original_ref.model_dump()},
        "incoming": "incoming", "runtime_budget_used": 2, "plan": None}
    key = PREFIX + digest([original["candidate_binding"], original["incoming"]])
    baseline = artifacts.put({"commit": "new", "contracts": {"delivery_final_reentry": key} if owned else {}},
        "candidate_baseline")
    final_ref = original_ref.model_copy(update={"id": "final", "baseline": baseline})
    after = {**original, "phase": "ready", "candidate_binding": {"candidate": final_ref.model_dump()}, "old": "incoming"}
    current = after if adopted else original
    store.checkpoint(rid, "delivery/journal", current)
    pointer = artifacts.put({"version": 1, "run": rid, "journal": original}, "delivery_design_reentry_input")
    if owned:
        store.checkpoints(rid, {key: {"version": 1, "phase": "design_accepted", "input": pointer},
            key + "/input": {"version": 1, "input": pointer}, key + "/final-verified": {"routing_seam": True}})
    calls = []

    async def adopt(owner, run, actual_key):
        assert run == rid and actual_key == key
        calls.append("adopt")
        # The production validator is tested separately. This seam proves only
        # entry ordering, owner discovery and refusal before generic consumers.
        store.checkpoint(rid, "delivery/journal", after)
        return {"journal": copy.deepcopy(after)}

    async def audit(run, journal):
        assert run == rid and journal == (after if owned else current)
        calls.append("audit")

    async def finish(run):
        assert run == rid
        calls.append("finish")
        return {"routing_complete": True}

    monkeypatch.setattr(DeliveryDesignReentry, "adopt_final", adopt)
    async def continuation(owner, run, actual_key):
        calls.append("continue")
        return await adopt(owner, run, actual_key)
    monkeypatch.setattr(DeliveryDesignReentry, "continue_owner", continuation)
    engine = SimpleNamespace(store=store, artifacts=artifacts, authoring=SimpleNamespace(candidates=object()),
        authority=SimpleNamespace(reaudit_delivery=audit), delivery=SimpleNamespace(finish=finish))
    return engine, rid, key, pointer, calls, original, after


@pytest.mark.parametrize("adopted", [False, True])
async def test_delivery_owner_is_consumed_before_old_delivery_audit(tmp_path, monkeypatch, adopted):
    engine, rid, _, _, calls, _, after = entry(tmp_path, monkeypatch, adopted=adopted)
    assert await WorkflowEngine._execute(engine, rid) == {"routing_complete": True}
    assert calls == ["adopt", "audit", "finish"]
    assert engine.store.get(rid, "delivery/journal") == after


@pytest.mark.parametrize("damage", ["cursor", "input_producer", "input_artifact", "both_markers"])
async def test_known_delivery_owner_loss_cannot_fall_back_to_old_audit(tmp_path, monkeypatch, damage):
    engine, rid, key, pointer, calls, _, _ = entry(tmp_path, monkeypatch, adopted=damage == "both_markers")
    if damage in {"cursor", "both_markers"}:
        from auto_agents_2.state_codec import delete_query_db
        with engine.store.connect() as db:
            delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?", (rid, key))
    if damage in {"input_producer", "both_markers"}:
        engine.store.invalidate(rid, [key + "/input"])
    if damage == "input_artifact":
        (engine.artifacts.root / pointer["hash"][:2] / pointer["hash"]).unlink()
    before = engine.store.get(rid, "delivery/journal")
    with pytest.raises(StateConflict):
        await WorkflowEngine._execute(engine, rid)
    assert calls == []
    assert engine.store.get(rid, "delivery/journal") == before


async def test_unfinished_owner_uses_guarded_continuation_before_ordinary_audit(tmp_path, monkeypatch):
    engine, rid, key, _, calls, _, after = entry(tmp_path, monkeypatch)
    engine.store.invalidate(rid, [key + "/final-verified"])
    assert await WorkflowEngine._execute(engine, rid) == {"routing_complete": True}
    assert calls == ["continue", "adopt", "audit", "finish"]
    assert engine.store.get(rid, "delivery/journal") == after


async def test_ordinary_delivery_does_not_enter_a_design_owner(tmp_path, monkeypatch):
    engine, rid, _, _, calls, _, _ = entry(tmp_path, monkeypatch, owned=False)
    assert await WorkflowEngine._execute(engine, rid) == {"routing_complete": True}
    assert calls == ["audit", "finish"]


async def test_owner_adoption_return_does_not_adopt_a_concurrent_journal(tmp_path, monkeypatch):
    engine, rid, _, _, calls, _, after = entry(tmp_path, monkeypatch)
    concurrent = {**after, "runtime_budget_used": 47}

    async def changed_return(owner, run, key):
        engine.store.checkpoint(run, "delivery/journal", concurrent)
        return {"journal": after}

    monkeypatch.setattr(DeliveryDesignReentry, "adopt_final", changed_return)
    with pytest.raises(StateConflict):
        await WorkflowEngine._execute(engine, rid)
    assert calls == []
    assert engine.store.get(rid, "delivery/journal") == concurrent


@pytest.mark.parametrize("other,owners", [
    (None, {"design"}), ("docs/aa2/plan.md", {"design", "plan"}),
    ("docs/aa2/provider_research.md", {"design", "provider_research"}),
    ("docs/requirements/input.md", {"design", "clarify"}),
    ("docs/aa2/prototype.md", {"design", "prototype"}),
])
def test_contract_owner_classification_does_not_fold_other_authority_into_design(other, owners):
    from auto_agents_2.candidate_delivery import CandidateDelivery, DeliveryContractChanged
    before = {"docs/aa2/design-integration.md": {"hash": "old"}}
    after = {"docs/aa2/design-integration.md": {"hash": "new"}}
    if other:
        after[other] = {"hash": "different owner"}
    refs = [SimpleNamespace(seal="old"), SimpleNamespace(seal="new")]
    candidates = SimpleNamespace(verify_seal=lambda ref, seal: SimpleNamespace(entries=before if ref is refs[0] else after))
    delivery = CandidateDelivery(SimpleNamespace(authoring=SimpleNamespace(candidates=candidates), store=None, artifacts=None))
    with pytest.raises(DeliveryContractChanged) as caught:
        delivery.require_contract_source(*refs)
    assert caught.value.owners == owners


def test_contract_source_evidence_failure_is_not_an_owner_routing_signal():
    from auto_agents_2.candidate_delivery import CandidateDelivery, DeliveryContractChanged
    def missing(ref, seal):
        raise StateConflict("Missing original seal evidence")
    candidates = SimpleNamespace(verify_seal=missing)
    delivery = CandidateDelivery(SimpleNamespace(authoring=SimpleNamespace(candidates=candidates), store=None, artifacts=None))
    with pytest.raises(StateConflict) as caught:
        delivery.require_contract_source(SimpleNamespace(seal="old"), SimpleNamespace(seal="new"))
    assert not isinstance(caught.value, DeliveryContractChanged)


@pytest.mark.parametrize("drift", [None, "journal", "result"])
async def test_coordinator_consumes_already_adopted_journal_without_second_save(tmp_path, monkeypatch, drift):
    from auto_agents_2.delivery import AdoptedDeliveryJournal, DeliveryCoordinator
    store = Store(tmp_path)
    rid = store.admit("Synthetic coordinator adoption seam", {})["id"]
    owner = PREFIX + "owned"
    original = {"identity_version": 2, "phase": "reintegrating", "old": "before", "incoming": "incoming",
        "target": "main", "reintegrations": 1, "runtime_budget_used": 2,
        "environment": {"prefix": str(tmp_path / "environment"), "fingerprint": "synthetic"}}
    after = {**original, "phase": "ready", "old": "incoming", "candidate": "verified"}
    result = {"version": 1, "input": {}, "publication": "synthetic", "journal": after}
    concurrent = {**after, "runtime_budget_used": 47}
    store.checkpoint(rid, "delivery/journal", original)

    async def verify(run, journal):
        assert run == rid and journal == original
        store.checkpoints(rid, {"delivery/journal": after, owner + "/final-adoption/result": result})
        if drift == "journal":
            store.checkpoint(rid, "delivery/journal", concurrent)
        elif drift == "result":
            store.invalidate(rid, [owner + "/final-adoption/result"])
        return AdoptedDeliveryJournal(rid, owner, result)

    workspaces = SimpleNamespace(project=tmp_path, head=lambda target: "incoming")
    coordinator = DeliveryCoordinator(store, workspaces, None, None, verify, None)
    monkeypatch.setattr(coordinator, "clean_target", lambda *args: None)
    def no_second_save(*args, **kwargs):
        pytest.fail("The already-adopted journal must not be saved again by the outer coordinator")
    monkeypatch.setattr(coordinator, "save", no_second_save)
    if drift:
        with pytest.raises(StateConflict):
            await coordinator._advance(rid, original)
    else:
        assert await coordinator._advance(rid, original) is None
    assert store.get(rid, "delivery/journal") == (concurrent if drift == "journal" else after)
    assert store.get(rid, owner + "/final-adoption/result") == (None if drift == "result" else result)
