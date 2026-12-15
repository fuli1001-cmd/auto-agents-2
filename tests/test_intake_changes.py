"""Sparse revisions and interruption recovery through managed, offline dispatch."""
import asyncio
import os
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_intake import publish
from test_ordinary_dispatch import fixture_runtime
from test_ordinary_provider_ticket import product, source  # noqa: F401

from auto_agents_2 import intake_edits, intake_interruption, repair_history
from auto_agents_2.acceptance_clauses import validate_schedule
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import strict_schema
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.provider_failure import ProviderFailureFacts
from auto_agents_2.util import digest


def revision():
    base = dict(
        review="receipt",
        findings={"f1": "Also stop queued work on cancel."},
        requirements=[dict(id="R", description="Work", acceptance=["Resume and cancel"])],
        coverage=[dict(requirement_id="R", status="changed", rationale="New work")],
        verification=[], frontend=False, ui_changes=False, prototype_paths=[],
        rows={f"r{i}": dict(key=f"AC-{i}", requirement_id="R", acceptance_index=0,
                           behavior=f"Only resume required branches {i}.", source_ref="input",
                           quote="Resume", owner="checks", due="verify", evidence="execution")
              for i in range(1, 57)},
    )
    proposal = dict(summary="Clarify cancellation", questions=[], requirements=[], coverage=[], additions=[],
                    edits=[dict(row="r41", finding="f1", old_text="", text="Stop queued work.")])
    return base, proposal


def test_only_affected_clause_changes_and_survives_another_revision():
    base, raw = revision()
    original = deepcopy(base)
    first = intake_edits.materialize(base, intake_edits.IntakeEdits(**raw))
    assert base == original
    assert "acceptance_schedule" not in strict_schema(intake_edits.IntakeEdits)["properties"]
    rows = [row.model_dump() for row in first.acceptance_schedule]
    assert [i for i, (a, b) in enumerate(zip(base["rows"].values(), rows, strict=True), 1) if a != b] == [41]
    assert rows[40]["behavior"] == "Only resume required branches 41. Stop queued work."
    base["rows"]["r41"] = rows[40]
    raw["edits"][0].update(old_text="queued work", text="queued downstream work")
    raw["additions"] = [{**rows[40], "key": "cancel", "quote": "Cancel"}]
    second = intake_edits.materialize(base, intake_edits.IntakeEdits(**raw))
    assert second.acceptance_schedule[40].behavior.endswith("41. Stop queued downstream work.")
    validate_schedule(second.acceptance_schedule, base["requirements"], {"input": "Resume and Cancel"})


@pytest.mark.parametrize("fault", ["row", "finding", "duplicate", "missing", "ambiguous", "quote", "rewrite"])
def test_bad_edit_does_not_drop_or_substitute_previous_terms(fault):
    base, raw = revision()
    original = deepcopy(base)
    edit = raw["edits"][0]
    if fault in {"row", "finding"}:
        edit[fault] = "unknown"
    if fault == "duplicate":
        raw["edits"].append(edit)
    if fault == "missing":
        edit.update(old_text="not a source fragment")
    if fault == "ambiguous":
        edit.update(old_text="e")
    if fault == "quote":
        edit.update(source=dict(source_ref="input", quote="invented"))
    if fault == "rewrite":
        raw["acceptance_schedule"] = []
    with pytest.raises(ValueError):
        result = intake_edits.materialize(base, intake_edits.IntakeEdits(**raw))
        validate_schedule(result.acceptance_schedule, base["requirements"], {"input": "Resume"})
    assert base == original


def test_pause_does_not_erase_a_terminal_error_or_denial():
    for event in ({"type": "error", "message": "unverified"},
                  {"type": "item.completed", "item": {"status": "failed", "exit_code": 1}},
                  {"type": "turn.completed"}):
        facts = ProviderFailureFacts("codex")
        assert facts.clean_interruption()
        facts.event(event)
        assert not facts.clean_interruption()
    facts = ProviderFailureFacts("codex")
    facts.stream("stderr", b"unknown")
    assert not facts.clean_interruption()
    notice = ProviderFailureFacts("codex")
    notice.stream("stderr", b"Reading prompt from stdin...\n")
    assert notice.clean_interruption()
    notice.stream("stderr", b"unknown")
    assert not notice.clean_interruption()


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("first", [True, False], ids=["initial", "revision"])
async def test_interrupted_writer_uses_separate_source_and_review(product, first, monkeypatch):  # noqa: F811
    engine, fixture, alias, kind, _ = product
    store, run = engine.store, fixture.run
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="workflow" if first else "product-revision")
    work = engine.workspaces.allocate(run, "integration", fixture.base)
    context = dict(raw_requirements=engine.artifacts.read(store.get(run, "capture")["artifact"]),
                   submitted_answers=[], project=engine.contexts.build(work))
    launcher = engine.project.parent / "inert-bwrap"
    marker = launcher.with_name("paused-writer")
    text = launcher.read_text()
    point = '    doc.write_text("# Disposable local fixture requirement\\n")'
    assert text.count(point) == 1
    with controller_lock(store.root):
        if not first:
            initial = await engine._candidate_intake(run, work, context)
            verdict = await engine._candidate_intake_review(run, initial, context, 0)
            assert not verdict.approved
            await repair_history.intake_feedback(
                engine, run, store.get(run, "candidate/clarify"), verdict.model_dump(), context)
        launcher.write_text(text.replace(point, f"""
    import time
    doc.write_text("Partial unreviewed draft")
    pathlib.Path({str(marker)!r}).touch()
    time.sleep(120)
"""))
        issuing = asyncio.create_task(engine._candidate_intake(run, work, context))
        try:
            async with asyncio.timeout(30):
                while not marker.exists():
                    if issuing.done():
                        await issuing
                        pytest.fail("The simulated writer did not stop")
                    await asyncio.sleep(0.05)
        finally:
            issuing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await issuing
        store.update(run, status="PAUSED")
        pending = store.get(run, "candidate/clarify")
        with store.connect() as db:
            evidence = intake_interruption.inspect(engine, run, pending, db)
        source_path = Path(evidence["candidate"]["ref"]["source"])
        old_path = source_path / pending["spec"]["allowed_paths"][0]
        assert evidence["cleanup"]["clean_interruption"] is True
        assert old_path.read_text() == "Partial unreviewed draft"
        launcher.write_text(text)

    with controller_lock(store.root):
        store.update(run, status="RUNNING")
        key = "candidate-cleanup/" + evidence["author"]["attempt"]
        original = store.get(run, key)
        for change in (dict(clean_interruption=False), dict(lease="wrong"), dict(status="unknown")):
            store.checkpoint(run, key, {**original, **change})
            with pytest.raises(StateConflict):
                await engine._candidate_intake(run, work, context)
            assert store.get(run, "candidate/clarify") == pending
        store.checkpoint(run, key, original)
        with monkeypatch.context() as patch:
            read = store.checkpoint_get_db

            def missing_receipt(db, rid, key, *args, **kwargs):
                if key == "provider-cleanup/" + original["transport_attempt"]:
                    return None
                return read(db, rid, key, *args, **kwargs)

            patch.setattr(store, "checkpoint_get_db", missing_receipt)
            with pytest.raises(StateConflict):
                await engine._candidate_intake(run, work, context)
        assert store.get(run, "candidate/clarify") == pending
        (source_path / "unexpected").touch()
        with pytest.raises(StateConflict):
            await engine._candidate_intake(run, work, context)
        (source_path / "unexpected").unlink()
        number = pending["spec"]["generation"]
        # A concurrent source change between the read and the transaction
        # must not spend a generation or silently retire the old claim.
        with monkeypatch.context() as patch:
            retire = intake_interruption.publish

            def race(*args):
                old_path.write_text("Another edit")
                retire(*args)

            patch.setattr(intake_interruption, "publish", race)
            with pytest.raises(StateConflict):
                await engine._candidate_intake(run, work, context)
        assert store.get(run, "author-sequence/clarify") == number
        assert store.get(run, evidence["claim_key"]) == evidence["claim"]
        assert not store.get(run, f"candidate/clarify-interrupted/{number}")
        old_path.write_text("Partial unreviewed draft")
        previous = os.umask(0o077)
        try:
            draft = await engine._candidate_intake(run, work, context)
        finally:
            assert os.umask(previous) == 0o077
        assert store.get(run, "candidate/clarify-interrupted/" + str(number)) == evidence
        assert old_path.read_text() == "Partial unreviewed draft"
        assert store.get(run, evidence["claim_key"])["status"] == "interrupted"
        assert store.get(run, "candidate/clarify")["spec"]["generation"] == number + 1
        assert not store.get(run, "clarify")
        result = await engine._candidate_intake_review(run, draft, context, 0)
        assert result.approved
        publish(engine, run, draft, result)
        assert engine.authority.accepted(run, "clarify", draft.model_dump())
        assert store.get(run, "authoring/" + digest(["clarify", number])) == evidence["author"]
        assert [e["data"]["operation"] for e in store.events(run) if e["kind"] == "agent.started"][-3:] == [
            f"clarify/workspace/{number}", f"clarify/workspace/{number+1}", f"coverage-review/{number}"]
