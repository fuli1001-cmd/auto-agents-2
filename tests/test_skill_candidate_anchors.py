import asyncio
from pathlib import Path

import pytest
from test_candidate_workspace import sealed
from test_skill_policy import freeze
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import CandidateSpec, CandidateWorkspace
from auto_agents_2.config import Cleanup
from auto_agents_2.errors import AA2Error, PolicyViolation
from auto_agents_2.resources import ResourceManager
from auto_agents_2.workspace import CandidateGit, git

source = source_fixture


def candidate(source):
    policy = freeze(source)
    service = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    spec = CandidateSpec(run=source.run, operation="skill-fixture", stage="implement", purpose="implementation",
        generation=1, task="T1", origin="T1", allowed_paths=["*"], contracts={"task_skill_policy": policy["hash"]})
    return service, spec, policy


def test_policy_bound_empty_anchors_are_not_frozen_package_source(source):
    service, spec, policy = candidate(source)
    ref = service.create(spec, source.base)
    data = service.record(ref)
    assert service.create(spec, source.base) == ref
    assert data["skill_policy_ref"] == policy
    binding = service.artifacts.json(data["skill_binding"])
    assert all(row["presence"] == "absent" for row in binding["source_members"].values())
    assert not (Path(ref.source) / ".agents/skills/demo").exists()
    assert ".agents/skills" in service.artifacts.json(ref.seal)["entries"]
    assert ".agents/skills" not in data["baseline"]["accepted_entries"]
    def edit(work):
        (work / "app.py").write_text("value = 2\n")
        (work / ".agents/notes.txt").write_text("ordinary sibling source\n")
    ref = sealed(service, ref, edit)
    service.precheck(ref)
    seal = service.verify_seal(ref, ref.seal)
    control = source.store.root / "candidate-control" / ref.run / ref.id
    private = CandidateGit(source.project, Path(ref.source), control)
    tree = private.build_tree(service.record(ref)["baseline"], seal, service.artifacts)
    assert "app.py" in private.entries(tree) and ".agents/notes.txt" in private.entries(tree)
    assert not any(path.startswith(".agents/skills/") for path in private.entries(tree))


def test_anchor_children_are_collected_and_wide_scope_cannot_authorize_skill_edits(source):
    service, spec, _ = candidate(source)
    ref = service.create(spec, source.base)
    def edit(work):
        path = work / ".agents/skills/new"
        path.mkdir()
        (path / "SKILL.md").write_text("unreviewed new skill\n")
        (path / "resource.bin").write_bytes(b"\x00\xffnew")
    ref = sealed(service, ref, edit)
    actual = service.artifacts.json(ref.seal)
    assert actual["entries"][".agents/skills/new/resource.bin"]["size"] == 5
    assert {row["path"] for row in actual["author_delta"]} >= {".agents/skills/new/SKILL.md", ".agents/skills/new/resource.bin"}
    with pytest.raises(PolicyViolation, match="exact development authority"):
        service.precheck(ref)
    assert (Path(ref.source) / ".agents/skills/new/resource.bin").read_bytes() == b"\x00\xffnew"


@pytest.mark.parametrize("damage", ["ordinary_empty", "anchor_replace", "lost_binding", "fake_placeholder"])
def test_anchor_exception_does_not_weaken_existing_collection(source, damage):
    service, spec, _ = candidate(source)
    ref = service.create(spec, source.base)
    def edit(work):
        if damage == "ordinary_empty":
            (work / "empty-user-output").mkdir()
        elif damage == "anchor_replace":
            (work / ".agents/skills").rename(work / "preserved-anchor")
            (work / ".agents/skills").mkdir()
        else:
            (work / "app.py").write_text("actual source\n")
    ref = sealed(service, ref, edit)
    if damage in {"lost_binding", "fake_placeholder"}:
        data = service.record(ref)
        if damage == "lost_binding":
            data.pop("skill_policy_ref")
        else:
            data["placeholders"][".agents/skills"] = {"kind": "directory"}
        service._save(ref, data)
    with pytest.raises(AA2Error):
        service.precheck(ref)


def test_partial_anchor_creation_never_allocates_a_replacement_candidate(source, monkeypatch):
    service, spec, _ = candidate(source)
    checkpoint = source.store.checkpoint
    def interrupt(run, key, value):
        if key.startswith("skills/anchor/") and value.get("phase") == "completed":
            raise asyncio.CancelledError()
        return checkpoint(run, key, value)
    monkeypatch.setattr(source.store, "checkpoint", interrupt)
    with pytest.raises(asyncio.CancelledError):
        service.create(spec, source.base)
    monkeypatch.setattr(source.store, "checkpoint", checkpoint)
    with source.store.connect() as db:
        before = source.store.checkpoint_rows_db(db, source.run, prefix="workspace-candidate/")
    assert len(before) == 1 and before[0][1]["status"] == "RESERVED"
    path = source.store.root / "candidates" / source.run / before[0][0].split("/")[-1] / "source/.agents"
    (path / "user.txt").write_text("preserve concurrent postimage")
    with pytest.raises(AA2Error, match="initialization_unknown"):
        service.create(spec, source.base)
    with source.store.connect() as db:
        assert source.store.checkpoint_rows_db(db, source.run, prefix="workspace-candidate/") == before
    assert (path / "user.txt").read_text() == "preserve concurrent postimage"


def test_new_accepted_baseline_keeps_new_source_and_old_frozen_skill(source):
    service, spec, policy_ref = candidate(source)
    (source.package / "SKILL.md").write_text("accepted skill v2\n")
    git(source.project, "add", "--force", ".agents/skills/demo")
    git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "accepted skill v2")
    base = git(source.project, "rev-parse", "HEAD")
    ref = service.create(spec, base)
    assert (Path(ref.source) / ".agents/skills/demo/SKILL.md").read_text() == "accepted skill v2\n"
    frozen = source.service.require_policy(source.run, policy_ref).packages[0]
    assert source.service.artifacts.bytes(frozen.entries["SKILL.md"]["object"]) == b"# Existing fixture skill\n"
    ref = sealed(service, ref, lambda work: None)
    service.precheck(ref)
