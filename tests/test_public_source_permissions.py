"""Public source equality, destination access, and recovery of an existing sealed plan."""
import os
import stat
from pathlib import Path

import pytest
from test_candidate_plan import setup
from test_candidate_workspace import candidate, sealed  # noqa: F401
from test_delivery import commit
from test_ordinary_provider_ticket import product, source  # noqa: F401

from auto_agents_2.candidate_workspace import CandidateSpec, CandidateWorkspace, collect
from auto_agents_2.config import ConfigStore
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change
from auto_agents_2.review_materials import ReviewMaterialChanged, ReviewMaterials
from auto_agents_2.workspace import WorkspaceManager, apply_prepared, git, prepare_changes


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_candidate_identity_and_review_use_git_executable_bit(candidate):  # noqa: F811
    service, original, project = candidate
    spec = CandidateSpec.for_run(service.store, run=original.run, operation="plan", stage="plan",
                                 purpose="initial_plan", generation=1, allowed_paths=["docs/aa2/plan.md"])
    ref = service.create(spec, git(project, "rev-parse", "HEAD"))
    root = Path(ref.source)
    def edit(work):
        (work / "docs/aa2").mkdir(parents=True)
        (work / "docs/aa2/plan.md").write_text("Plan")
        (work / "docs/aa2/plan.md").chmod(0o600)
        (work / "app.py").chmod(0o640)
    ref = sealed(service, ref, edit)
    service.precheck(ref)
    path = root / "docs/aa2/plan.md"
    materials = ReviewMaterials.for_candidate(service.store, ref, root)
    for bits in (0o640, 0o644, 0o666, 0o600):
        path.chmod(bits)
        (root / "docs").chmod(0o700)
        seal = service.verify_seal(ref, ref.seal)
        assert seal.version == 2 and seal.entries["docs/aa2/plan.md"]["git_mode"] == "100644"
        assert "app.py" not in {change["path"] for change in seal.delta}
        materials.verify()
    path.chmod(0o700)
    with pytest.raises(StateConflict):
        service.verify_seal(ref, ref.seal)
    with pytest.raises(ReviewMaterialChanged):
        materials.verify()


def test_shared_writable_file_and_replaceable_directory_block(tmp_path):
    share = tmp_path / "shared"
    share.mkdir()
    file = share / "plan.md"
    file.write_text("shared")
    file.chmod(0o666)
    with pytest.raises(PolicyViolation, match="externally writable"):
        collect(share, comparison=2)
    file.chmod(0o644)
    share.chmod(0o777)
    with pytest.raises(PolicyViolation, match="externally writable"):
        collect(share, comparison=2)
    share.chmod(0o755)
    file.chmod(0o4644)
    with pytest.raises(PolicyViolation, match="special permission"):
        collect(share, comparison=2)


@pytest.mark.parametrize("boundary", ["before", "after"])
async def test_old_private_plan_resumes_at_review(tmp_path, monkeypatch, boundary):
    engine, rid, work, assessment, context, agent = setup(tmp_path)
    invoke = agent.invoke
    create = CandidateWorkspace.create
    async def private_document(stage, *args, **kwargs):
        result = await invoke(stage, *args, **kwargs)
        if stage == "plan":
            (args[2] / "docs/aa2/plan.md").chmod(0o600)
        return result
    monkeypatch.setattr(agent, "invoke", private_document)
    with monkeypatch.context() as old:
        old.setattr(CandidateWorkspace, "create", lambda *args, **kw: create(*args, **{**kw, "comparison": 1}))
        old.setattr(CandidateWorkspace, "adopt_plan_precheck", lambda self, ref, pending: ref)
        with pytest.raises(PolicyViolation, match="faithfully delivered"):
            await engine._candidate_plan(rid, work, context, assessment)
    before = engine.store.get(rid, "candidate/plan")
    assert before["candidate"]["version"] == 1
    document_path = Path(before["candidate"]["source"]) / "docs/aa2/plan.md"
    assert mode(document_path) == 0o600
    save = engine.store.checkpoints
    def interrupt_adoption(run, updates, **kwargs):
        if "candidate/plan" in updates and any(row.get("mode_adoption") for row in updates.values()
                                               if isinstance(row, dict)):
            if boundary == "after":
                save(run, updates, **kwargs)
            raise OSError("mode adoption interrupted")
        return save(run, updates, **kwargs)
    with monkeypatch.context() as crash:
        crash.setattr(engine.store, "checkpoints", interrupt_adoption)
        with pytest.raises(OSError, match="mode adoption interrupted"):
            await engine._candidate_plan(rid, work, context, assessment)
    assert engine.store.get(rid, "candidate/plan")["candidate"]["version"] == (2 if boundary == "after" else 1)
    raw = await engine._candidate_plan(rid, work, context, assessment)
    assert await engine._candidate_plan(rid, work, context, assessment) == raw
    after = engine.store.get(rid, "candidate/plan")
    assert after["candidate"]["seal"] == before["candidate"]["seal"]
    assert after["candidate"]["version"] == 2 and after["integrated"]
    assert mode(document_path) == 0o600
    assert (work / "docs/aa2/plan.md").read_bytes() == document_path.read_bytes()
    assert [stage for stage, *_ in agent.calls] == ["plan", "review"]


def test_patch_writeback_uses_current_target_mode(tmp_path):
    path = tmp_path / "readme.md"
    path.write_text("old")
    rows = prepare_changes(tmp_path, [Change(path="readme.md", content="new")], ["readme.md"])
    path.chmod(0o600)
    apply_prepared(tmp_path, rows)
    assert mode(path) == 0o600 and path.read_text() == "new"
    apply_prepared(tmp_path, rows)
    assert mode(path) == 0o600


def test_journaled_publication_retains_permissions_across_interruption(tmp_path, monkeypatch):
    from auto_agents_2 import workspace

    project = tmp_path / "project"
    project.mkdir()
    ConfigStore(project).initialize()
    manager = WorkspaceManager(project)
    manager.initialize()
    first = project / "a.md"
    first.write_text("before")
    old = commit(project)
    first.chmod(0o600)
    work = manager.allocate("run_test", "integration", old)
    (work / "a.md").write_text("after")
    (work / "b.md").write_text("new file")
    new = manager.checkpoint(work, "refs/aa2/run_test/candidate", "candidate")
    journal = {"target": "main", "old": old, "candidate": new, "source_comparison": 2,
               "manifest": manager.publication_manifest(old, new)}
    write = workspace.write_public_file
    def interrupted(path, *args):
        write(path, *args)
        raise OSError("after first write")
    with monkeypatch.context() as crash:
        crash.setattr(workspace, "write_public_file", interrupted)
        with pytest.raises(OSError, match="after first"):
            manager.publish("main", old, new, journal)
    assert mode(first) == 0o600 and first.read_text() == "after"
    mask = os.umask(0o077)
    try:
        manager.recover_publication(journal)
    finally:
        os.umask(mask)
    assert mode(first) == 0o600 and mode(project / "b.md") == 0o600
    assert git(project, "rev-parse", "HEAD") == new


async def test_managed_reviewer_receives_v2_source(product, monkeypatch):  # noqa: F811
    from test_ordinary_dispatch import launch, plan_review_case

    _, store, run, ref, _, scope, review = plan_review_case(product, monkeypatch, "plan-response-resume")
    path = Path(ref.source) / "docs/aa2/plan.md"
    path.chmod(0o600)
    with launch.controller_lock(store.root), scope:
        assert (await review()).approved
        path.chmod(0o640)
        assert (await review()).approved
    assert len([e for e in store.events(run) if e["kind"] == "agent.started"]) == 1
