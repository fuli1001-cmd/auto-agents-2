"""Delivery completion cannot impersonate candidate lifecycle retirement."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture

from auto_agents_2.util import digest
from auto_agents_2.workspace import git

candidate = candidate_fixture


@pytest.mark.parametrize("writer", [False, True])
def test_delivery_gc_preserves_candidate_anchors_original_journals_and_unknown_writer(candidate, writer):
    candidates, ref, project = candidate
    if writer:
        candidates.begin_write(ref, attempt="retained-unknown-writer")
    store = candidates.store
    private = f"refs/aa2/{ref.run}/candidates/{ref.id}"
    recovery = f"refs/aa2/{ref.run}/recovery-candidates/{ref.id}/original"
    baseline = f"refs/aa2/{ref.run}/integration"
    commit = git(project, "rev-parse", "HEAD")
    for name in (private, recovery, baseline):
        git(project, "update-ref", name, commit)
    journals = {"candidate/retained": {"candidate": ref.model_dump(), "status": "pending"},
                "invocation/retained": {"result": {"summary": "original retained response"}},
                "develop/task/T1": {"phase": "implementing", "workspace": ref.source},
                "rounds/T1": {"round": 7}}
    store.checkpoints(ref.run, journals)
    with store.connect() as db:
        original = {key: store.checkpoint_wire_bytes_db(db, ref.run, key) for key in journals}
    # Fault injection: even a valid terminal delivery marker cannot close an
    # unrelated PREPARED or unknown-WRITING lifecycle merely by implication.
    receipt = {"version": 1, "run_id": ref.run, "candidate": commit,
               "runtime": {"resources": []}, "evidence": {"develop/task/T1": {"commit": commit}},
               "owned_refs": {name: commit for name in (private, recovery, baseline)}}
    receipt["digest"] = digest(receipt)
    store.checkpoint(ref.run, "delivery/receipt", receipt)
    store.update(ref.run, status="SUCCEEDED")
    before = candidates.record(ref)
    for _ in range(2):
        candidates.resources.finish_delivery(ref.run)
    assert candidates.record(ref) == before
    assert Path(ref.source).is_dir()
    for name in (private, recovery, baseline):
        assert git(project, "rev-parse", name) == commit
    with store.connect() as db:
        assert {key: store.checkpoint_wire_bytes_db(db, ref.run, key) for key in journals} == original
    retained = store.get(ref.run, "candidate-lifecycle-retention")
    assert retained["owned_refs"] == receipt["owned_refs"]
    assert retained["delivery_receipt"] == receipt["digest"]
    assert store.get(ref.run, "rounds/T1") == {"round": 7}


def test_candidate_hold_does_not_admit_foreign_delivery_ref(candidate):
    candidates, ref, project = candidate
    store = candidates.store
    head = git(project, "rev-parse", "HEAD")
    foreign = "refs/aa2/another-run/private"
    git(project, "update-ref", foreign, head)
    receipt = {"version": 1, "run_id": ref.run, "candidate": head,
               "runtime": {"resources": []}, "evidence": {}, "owned_refs": {foreign: head}}
    receipt["digest"] = digest(receipt)
    store.checkpoint(ref.run, "delivery/receipt", receipt)
    store.update(ref.run, status="SUCCEEDED")
    candidates.resources.finish_delivery(ref.run)
    assert git(project, "rev-parse", foreign) == head
    assert store.run(ref.run)["data"]["cleanup_pending"]
    assert store.run(ref.run)["data"]["cleanup_errors"] == ["Invalid owned delivery ref"]
