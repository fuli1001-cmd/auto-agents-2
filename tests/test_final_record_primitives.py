"""Deterministic record identities and registered-loss refusal, without execution."""
import pytest

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.delivery_design_reentry import data_registered, require_registered_data
from auto_agents_2.faults import StateConflict
from auto_agents_2.store import Store


@pytest.mark.parametrize("value", ["synthetic 数据", b"synthetic\x00binary", {"b": 2, "a": ["数据", None]}, [1, False]])
def test_data_reference_matches_real_storage_without_publishing(tmp_path, value):
    artifacts = ArtifactStore(tmp_path / ".aa2")
    expected = artifacts.reference(value, "controller_fixture_data")
    path = artifacts.root / expected["hash"][:2] / expected["hash"]
    assert not path.exists()
    assert artifacts.put(value, "controller_fixture_data") == expected


@pytest.mark.parametrize("damage", ["missing", "corrupt", "owner", "kind"])
def test_registered_record_loss_or_wrong_producer_is_not_unfinished_work(tmp_path, monkeypatch, damage):
    store = Store(tmp_path)
    rid = store.admit("synthetic deterministic record", {})["id"]
    artifacts = ArtifactStore(store.root)
    body = {"version": 1, "input": "SYNTHETIC_FROZEN_INPUT"}
    pointer = artifacts.reference(body, "controller_fixture_data")
    with store.connect() as db:
        assert not data_registered(db, rid, pointer)
    assert artifacts.put(body, pointer["kind"]) == pointer
    with store.connect() as db:
        require_registered_data(store, artifacts, db, rid, pointer, body)
    path = artifacts.root / pointer["hash"][:2] / pointer["hash"]
    if damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"Keep corrupt registered data")
    else:
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            table = "artifact_owners" if damage == "owner" else "artifact_kinds"
            db.execute("DELETE FROM " + table + " WHERE hash=?", (pointer["hash"],))
    def no_publish(*args, **kwargs):
        pytest.fail("Readonly consumption must not regenerate registered data")
    monkeypatch.setattr(artifacts, "put", no_publish)
    with store.connect() as db, pytest.raises(StateConflict):
        require_registered_data(store, artifacts, db, rid, pointer, body)
    if damage == "missing":
        assert not path.exists()
    elif damage == "corrupt":
        assert path.read_bytes() == b"Keep corrupt registered data"


def test_diagnostic_identity_requires_its_actual_lease():
    with pytest.raises(ValueError, match="producer lease"):
        ArtifactStore.reference("synthetic diagnostic", "check_log")
