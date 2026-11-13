"""Old controller document modes remain exact inputs to a new direct author."""
import asyncio
import shutil
import stat

import pytest
from test_plan_candidate_activation import setup

from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import WorkspaceManager, git


@pytest.mark.parametrize("unchanged", [False, True])
@pytest.mark.parametrize("boundary", [None, "before_handoff", "after_ff", "after_mode"])
async def test_legacy_document_handoff_resumes_without_author_replay(tmp_path, monkeypatch, boundary, unchanged):
    from auto_agents_2 import legacy_plan_document
    engine, rid, work, plan, failure, active, agent = await setup(
        tmp_path, monkeypatch, legacy_document=True, unchanged_document=unchanged)
    path = work / "docs/aa2/plan.md"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    old = plan.model_dump()
    if boundary:
        owner = WorkspaceManager if boundary == "before_handoff" else legacy_plan_document
        name = "handoff_candidate" if boundary == "before_handoff" else "finish_mode"
        original = getattr(owner, name)

        def interrupt(*args, **kwargs):
            if boundary == "after_mode":
                original(*args, **kwargs)
            raise asyncio.CancelledError()

        monkeypatch.setattr(owner, name, interrupt)
        with pytest.raises(asyncio.CancelledError):
            await engine.recovery._patch(rid, active, failure, plan, work)
        journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
        if boundary in {"after_ff", "after_mode"}:
            assert git(work, "rev-parse", "HEAD") == journal["candidate_commit"]
            data = engine.store.get(rid, "workspace-candidate/" + journal["candidate"]["id"])
            assert not data.get("handoff_receipt")
            if unchanged:
                assert stat.S_IMODE(path.stat().st_mode) == (0o600 if boundary == "after_ff" else 0o644)
        assert len(agent.calls) == 2
        monkeypatch.setattr(owner, name, original)
    assert await engine.recovery._patch(rid, active, failure, plan, work)
    journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
    assert journal["handoff_completed"] and len(agent.calls) == 2
    assert engine.store.get(rid, "plan_revision/history/1")["plan"] == old
    pending = engine.store.get(rid, journal["candidate_reservation"])
    assert pending["legacy_plan_document"]["mode"] == 0o600
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    if unchanged:
        data = engine.store.get(rid, "workspace-candidate/" + journal["candidate"]["id"])
        assert data["handoff_intent"]["legacy_plan_mode"] == pending["legacy_plan_document"]
        assert engine.artifacts.json(journal["candidate"]["seal"])["delta"] == []
        assert path.read_text() == old["document"]
    assert engine.store.get(rid, "rounds/T3") == {"round": 7, "stalled": 2}


@pytest.mark.parametrize("damage", ["mode", "content", "replacement", "root", "root_mode", "forged", "missing", "null_contract"])
async def test_legacy_document_drift_cannot_activate_or_overwrite(tmp_path, monkeypatch, damage):
    engine, rid, work, plan, failure, active, agent = await setup(tmp_path, monkeypatch, legacy_document=True)
    path = work / "docs/aa2/plan.md"
    original = engine.store.activate_plan_patch
    before = git(work, "rev-parse", "HEAD")
    revision = engine.store.get(rid, "plan_revision/current")
    postimage = None

    def drift(run, identity):
        nonlocal postimage
        journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
        if damage == "mode":
            path.chmod(0o644)
        elif damage == "content":
            path.write_text("Keep the concurrent user's document\n")
        elif damage == "replacement":
            replacement = path.with_suffix(".new")
            replacement.write_bytes(path.read_bytes())
            replacement.chmod(0o600)
            replacement.replace(path)
        elif damage == "root":
            retained = work.with_name("original-integration")
            work.rename(retained)
            shutil.copytree(retained, work)
        elif damage == "root_mode":
            work.chmod(0o750)
        else:
            key = journal["candidate_reservation"]
            pending = engine.store.get(rid, key)
            if damage == "forged":
                pending["legacy_plan_document"]["mode"] = 0o644
            else:
                del pending["legacy_plan_document"]
                if damage == "null_contract":
                    pending["spec"]["contracts"]["legacy_plan_document"] = None
            engine.store.checkpoint(rid, key, pending)
        postimage = (path.read_bytes(), path.stat().st_ino, stat.S_IMODE(path.stat().st_mode), work.stat().st_ino)
        return original(run, identity)

    monkeypatch.setattr(engine.store, "activate_plan_patch", drift)
    with pytest.raises(StateConflict, match="Historical plan document"):
        await engine.recovery._patch(rid, active, failure, plan, work)
    assert postimage == (path.read_bytes(), path.stat().st_ino, stat.S_IMODE(path.stat().st_mode), work.stat().st_ino)
    assert git(work, "rev-parse", "HEAD") == before
    assert engine.store.get(rid, "plan") == plan.model_dump()
    assert engine.store.get(rid, "plan_revision/current") == revision
    assert engine.store.get(rid, "rounds/T3") == {"round": 7, "stalled": 2}
    assert len(agent.calls) == 2


@pytest.mark.parametrize("damage", ["content", "mode", "replacement"])
async def test_mode_only_handoff_preserves_user_postimage_after_git(tmp_path, monkeypatch, damage):
    from auto_agents_2 import legacy_plan_document
    engine, rid, work, plan, failure, active, agent = await setup(
        tmp_path, monkeypatch, legacy_document=True, unchanged_document=True)
    path = work / "docs/aa2/plan.md"
    original = legacy_plan_document.finish_mode
    changed = False
    postimage = None

    def drift(target, intent):
        nonlocal changed, postimage
        assert git(work, "rev-parse", "HEAD") == intent["commit"]
        if not changed:
            changed = True
            if damage == "content":
                path.write_text("Preserve this user edit after Git\n")
            elif damage == "mode":
                path.chmod(0o640)
            else:
                new = path.with_suffix(".new")
                new.write_bytes(path.read_bytes())
                new.chmod(0o644)
                new.replace(path)
            postimage = (path.read_bytes(), path.stat().st_ino, stat.S_IMODE(path.stat().st_mode))
        return original(target, intent)

    monkeypatch.setattr(legacy_plan_document, "finish_mode", drift)
    for _ in range(2):
        with pytest.raises(StateConflict):
            await engine.recovery._patch(rid, active, failure, plan, work)
        assert postimage == (path.read_bytes(), path.stat().st_ino, stat.S_IMODE(path.stat().st_mode))
        journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
        assert not journal.get("handoff_completed")
        assert engine.store.get(rid, "plan_revision/pending-handoff")
        assert len(agent.calls) == 2
        assert engine.store.get(rid, "rounds/T3") == {"round": 7, "stalled": 2}
