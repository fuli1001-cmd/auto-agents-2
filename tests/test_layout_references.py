from pathlib import Path

import pytest
from test_candidate_prototype import run, setup

from auto_agents_2 import layout_references
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.faults import StateConflict
from auto_agents_2.materials import render_attachments
from auto_agents_2.models import IntakeResult


async def test_prototype_author_and_reviewer_use_the_same_layout_images(tmp_path, monkeypatch):
    workflow, rid, work, spec, author, _ = setup(tmp_path, monkeypatch)
    spec.summary = "会议室预约与管理列表，在日历中同时查看多个房间"
    workflow.store.checkpoint(rid, "clarify", spec.model_dump())
    invoke = author.invoke
    seen = {}

    async def observe(stage, context, *args, **kwargs):
        candidate = args[1]
        images = context["ui_design"]["layout_references"]
        seen[stage] = images
        plan = ContextPlanner(workflow.artifacts).prepare(stage, context, candidate)
        delivered, _ = render_attachments(plan.payload, workflow.artifacts, {}, candidate, candidate)
        for row in images["references"]:
            assert row["screenshot"] in delivered["context_files"]
        return await invoke(stage, context, *args, **kwargs)

    monkeypatch.setattr(author, "invoke", observe)
    await run((workflow, rid, work, spec, author, None), defer_human=True)

    assert seen["prototype"] == seen["review"]
    assert [row["id"] for row in seen["review"]["references"]] == ["cal-workspace", "resource-grid", "cal-list"]
    pending = workflow.store.get(rid, "prototype/pending")
    assert pending["review"]["approved"] and not workflow.store.get(rid, "prototype_approval")
    assert pending["layout_references"]["hash"] == seen["review"]["hash"]
    Path(seen["review"]["references"][0]["screenshot"]).write_bytes(b"changed")
    with pytest.raises(StateConflict, match="image changed"):
        layout_references.layout_context(workflow.artifacts, pending["layout_references"])


def test_optional_layout_catalog_falls_back_and_freezes_unavailable_images(tmp_path, monkeypatch):
    workflow, rid, _, _, _, _ = setup(tmp_path, monkeypatch)
    spec = IntakeResult(summary="Booking calendar and list", document="", frontend=True)
    groups = list(layout_references.select_layouts(spec, "Use Tabler for the project's visual language"))
    assert [row.id for row in groups[0]] == ["tabler-workspace", "cal-workspace"]
    assert [row.id for row in groups[1]] == ["cal-grid", "resource-grid"]
    original = layout_references._reference_bytes
    monkeypatch.setattr(layout_references, "_reference_bytes",
                        lambda row: original(row) if row.id == "cal-workspace" else None)
    saved = layout_references.prepare_layouts(workflow.store, workflow.artifacts, rid, spec, "Tabler")
    assert [(row["purpose"], row.get("id")) for row in saved["references"]] == [
        ("shared_navigation", "cal-workspace"), ("schedule", None), ("record_list", None)]
    monkeypatch.setattr(layout_references, "_reference_bytes", original)
    assert layout_references.prepare_layouts(workflow.store, workflow.artifacts, rid, spec, "Tabler") == saved
    spec.summary = "Photos of a portfolio"
    assert not layout_references.prepare_layouts(workflow.store, workflow.artifacts, rid, spec, "")["references"]
