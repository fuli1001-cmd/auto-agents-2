"""Unknown process state is never promoted into a cleanup receipt."""
from types import SimpleNamespace

import pytest
from test_runtime import configured

from auto_agents_2.faults import StateConflict
from auto_agents_2.provider_cleanup import retain


@pytest.mark.parametrize("process", [None, SimpleNamespace(cleanup_confirmed=False)])
def test_no_process_or_unknown_cleanup_never_creates_a_receipt(tmp_path, process):
    _, store = configured(tmp_path)
    run = store.admit("controlled cleanup fixture", {})["id"]
    assert retain(store, run, "fixture", operation="review", stage="review", provider="codex",
        config_hash="fixture", input_identity="fixture", process=process, outcome="unknown") is None
    assert store.get(run, "provider-cleanup/fixture") is None


def test_unowned_process_cannot_claim_cleanup(tmp_path):
    _, store = configured(tmp_path)
    run = store.admit("controlled cleanup fixture", {})["id"]
    process = SimpleNamespace(cleanup_confirmed=True, record=tmp_path / "unowned.json", command_pid=1)
    with pytest.raises(StateConflict, match="owned managed launch"):
        retain(store, run, "fixture", operation="review", stage="review", provider="codex",
               config_hash="fixture", input_identity="fixture", process=process, outcome="success")
    assert store.get(run, "provider-cleanup/fixture") is None
