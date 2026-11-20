"""Original grant validation must not borrow or publish today's acceptance."""
import copy

import pytest

from auto_agents_2.task_authority import _historical_consumption
from auto_agents_2.util import digest
from test_task_authority_reassessment import stale_dispatch


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [None, "missing_review", "other_review"])
async def test_original_grant_uses_readonly_historical_plan_and_real_review(tmp_path, monkeypatch, damage):
    workflow, rid, _, _, _, _, key, permit = await stale_dispatch(tmp_path)
    history = workflow.store.get(rid, "plan_revision/history/2")
    previous, revision = history["plan"], {"version": 1, "revision": 2}
    current = workflow.store.get(rid, "authority/accepted/plan")
    assert current["artifact_hash"] != digest(previous)
    old_review_key = "authority/reviews/" + permit["authority_transition"]["review_hash"]
    assert old_review_key != current["review_key"]
    if damage == "missing_review":
        workflow.store.checkpoint(rid, old_review_key, None)
    elif damage == "other_review":
        other = copy.deepcopy(workflow.store.get(rid, current["review_key"]))
        assert other["review"]["approved"]
        workflow.store.checkpoint(rid, old_review_key, other)

    with workflow.store.connect() as db:
        db.execute("BEGIN")
        before = workflow.store.checkpoint_rows_db(db, rid, iterate_all=True)
    origins = workflow.store.task_origin_state(rid)

    def no_publication(*args, **kwargs):
        pytest.fail("Historical grant validation must not publish, archive or create authority")

    monkeypatch.setattr(workflow.store, "_put", no_publication)
    monkeypatch.setattr(workflow.artifacts, "put", no_publication)
    assert _historical_consumption(workflow, rid, key, permit, previous, revision) is (damage is None)
    with workflow.store.connect() as db:
        db.execute("BEGIN")
        assert workflow.store.checkpoint_rows_db(db, rid, iterate_all=True) == before
    assert workflow.store.task_origin_state(rid) == origins
    assert workflow.store.get(rid, "authority/accepted/plan") == current
    assert workflow.store.get(rid, key) == permit
