import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_candidate_workspace import sealed
from test_skill_policy import freeze
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec, CandidateWorkspace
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


def run_controller(mask, program, *args):
    result = subprocess.run([sys.executable, "-c", program, *args], umask=mask,
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def create_with_umask(source, spec, mask):
    return run_controller(mask, """
import sys
from pathlib import Path
from auto_agents_2.candidate_workspace import CandidateSpec, CandidateWorkspace
from auto_agents_2.config import Cleanup
from auto_agents_2.faults import HumanIntervention
from auto_agents_2.resources import ResourceManager
from auto_agents_2.store import Store

store = Store(Path(sys.argv[1]))
service = CandidateWorkspace(store, ResourceManager(store, Cleanup(min_free_bytes=0)))
try:
    ref = service.create(CandidateSpec.model_validate_json(sys.argv[2]), sys.argv[3])
except HumanIntervention as exc:
    print(exc)
else:
    print(ref.model_dump_json())
""", str(source.project), spec.model_dump_json(), source.base)


def reservation_state(source):
    with source.store.connect() as db:
        return (
            dict(source.store.checkpoint_rows_db(db, source.run, iterate_all=True)),
            db.execute("SELECT count(*) FROM resources").fetchone()[0],
            db.execute("SELECT count(*) FROM resource_holds").fetchone()[0],
        )


@pytest.mark.parametrize("layout", ["absent", "tracked", "multiple"])
def test_fresh_candidate_umask_preflight_and_prepared_replay(source, layout):
    roots = [".agents/skills"]
    if layout == "tracked":
        freeze(source)
        git(source.project, "add", "--force", ".agents/skills/demo/SKILL.md")
        git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", "tracked skill source")
        source.base = git(source.project, "rev-parse", "HEAD")
    elif layout == "multiple":
        from test_skill_repo_frozen_roots import inputs

        source.base, observations, args = inputs(source)
        roots = [row["observation"]["root"] for row in observations]
        source.service.freeze_once(source.run, source.base, source.bindings, source.authority, **args)
    else:
        freeze(source)
    spec = CandidateSpec.for_run(source.store, run=source.run, operation="umask-fixture", stage="implement",
                                 purpose="implementation", generation=1, allowed_paths=["*"])
    before = reservation_state(source)
    message = create_with_umask(source, spec, 0o002)
    assert "Controller umask 0002 yields anchor mode 0755 and source parent mode 0775" in message
    assert "restart the AA2 controller with umask 022" in message
    assert reservation_state(source) == before
    assert not (source.store.root / "candidates").exists()
    assert not (source.store.root / "candidate-control").exists()
    assert not list((source.store.root / "processes").glob("*.json"))

    ref = CandidateRef.model_validate_json(create_with_umask(source, spec, 0o077))
    assert Path(ref.source).parent.stat().st_mode & 0o777 == 0o700
    service = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    data = service.record(ref)
    assert data["status"] == "PREPARED" and not data.get("writer")
    seal = service.verify_seal(ref, ref.seal)
    receipts = [service.artifacts.json(receipt) for receipt in data["mount_anchors"]]
    by_path = {row["path"]: row for row in receipts}
    assert set(roots) <= by_path.keys()
    assert by_path[".agents"]["created"] is (layout != "tracked")
    assert all(row["identity"][2] == 0o755 for row in receipts)
    assert all(row["mode"] == 0o755 for row in seal.entries.values() if row["kind"] == "directory")
    prepared = reservation_state(source)
    for prefix in ("skills/candidate-slot/", "skills/candidate-reservation/", "workspace-candidate/"):
        assert sum(key.startswith(prefix) for key in prepared[0]) == 1
    for mask in (0o022, 0o077):
        assert CandidateRef.model_validate_json(create_with_umask(source, spec, mask)) == ref
        assert reservation_state(source) == prepared
    assert source.store.root.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("mask", [0o002, 0o077])
def test_fresh_skill_clarify_checks_umask_before_reserving_author_sequence(source, mask):
    freeze(source)
    before = reservation_state(source)
    refs = git(source.project, "show-ref")
    message = run_controller(mask, """
import asyncio
import errno
import os
import sys
from pathlib import Path
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.faults import HumanIntervention

project = Path(sys.argv[1])
workflow = WorkflowEngine(project)
def unsupported(*args, **kwargs):
    raise OSError(errno.ENOTSUP, "No default ACL")

os.setxattr = unsupported
try:
    asyncio.run(workflow._candidate_intake(sys.argv[2], project, {"raw_requirements": "Fixture request"}))
except HumanIntervention as exc:
    print(exc)
""", str(source.project), source.run)
    assert "umask 022" in message
    assert reservation_state(source) == before
    assert git(source.project, "show-ref") == refs


@pytest.mark.parametrize(("mask", "modes"), [
    (0o022, None),
    (0o000, (0o755, 0o777)),
    (0o002, (0o755, 0o775)),
    (0o027, (0o750, 0o750)),
    (0o122, (0o655, 0o655)),
])
def test_fresh_candidate_umask_checks_both_creation_modes(mask, modes):
    message = run_controller(mask, """
from auto_agents_2.faults import HumanIntervention
from auto_agents_2.skill_candidates import require_fresh_candidate_umask

try:
    require_fresh_candidate_umask()
except HumanIntervention as exc:
    print(exc)
""")
    if modes is None:
        assert not message
    else:
        anchor, parent = modes
        assert f"anchor mode {anchor:04o} and source parent mode {parent:04o}" in message


def test_anchor_mode_changed_after_preflight_keeps_partial_candidate_fenced(source, monkeypatch):
    service, spec, _ = candidate(source)
    mkdir = os.mkdir

    def mismatched_mode(path, mode=0o777, *, dir_fd=None):
        if path == ".agents" and dir_fd is not None:
            mode = 0o700
        return mkdir(path, mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", mismatched_mode)
        with pytest.raises(AA2Error, match="skill_anchor_changed_during_preparation"):
            service.create(spec, source.base)
    before = reservation_state(source)
    records = [row for key, row in before[0].items() if key.startswith("workspace-candidate/")]
    anchors = [row for key, row in before[0].items() if key.startswith("skills/anchor/")]
    record, = records
    intent, = anchors
    assert record["status"] == "RESERVED" and not record.get("writer")
    assert intent["phase"] == "reserved" and "receipt" not in intent
    assert "skill_candidate_initialization_unknown" in create_with_umask(source, spec, 0o077)
    assert reservation_state(source) == before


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
