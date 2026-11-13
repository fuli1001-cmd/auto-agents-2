"""Content-policy primitives only: these fixtures grant no native capability."""
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_runtime import configured

from auto_agents_2.candidate_workspace import directory_identity
from auto_agents_2.errors import AA2Error
from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.workspace import WorkspaceManager, git


@pytest.fixture
def source(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _, store = configured(project)
    manager = WorkspaceManager(project)
    manager.initialize()
    (project / "README.md").write_text("controlled fixture\n")
    (project / ".gitignore").write_text("*.bin\n")
    base = manager.checkpoint(project, "refs/aa2/fixture/base", "fixture base")
    package = project / ".agents/skills/demo"
    for name in ("scripts", "templates", "assets", "empty/nested"):
        (package / name).mkdir(parents=True, exist_ok=True)
    (package / "SKILL.md").write_text("# Existing fixture skill\n")
    (package / "scripts/run.py").write_text("print('fixture-v1')\n")
    (package / "scripts/run.py").chmod(0o755)
    (package / "templates/base.txt").write_text("fixture template v1\n")
    (package / "assets/icon.bin").write_bytes(b"\x00\xfffixture-resource")
    run = store.admit("fixture skill content admission", {})["id"]
    service = SkillPolicyService(store)
    # The fixture owns and has finished these synchronous source writes. This
    # controlled receipt tests the consumer, not a production startup adapter.
    boundary = {"version": 1, "run": run, "source": str(project),
        "root_identity": [*directory_identity(project), project.stat().st_mode & 0o7777], "status": "quiescent",
        "evidence": service.artifacts.put({"producer": "controlled fixture", "open_writers": 0}, "fixture_source_boundary")}
    store.checkpoints(run, {"fixture/source-boundary": boundary, "fixture/input": {"revision": 1}, "rounds/T1": {"round": 7}})
    origin = service.bind_origin(run, project, base, boundary_key="fixture/source-boundary")
    args = dict(origin_worktree_ref=origin, package_paths=[".agents/skills/demo"],
                guards={"fixture/input": {"revision": 1}})
    bindings = {"codex": {"adapter_version": "fixture-only", "status": "unqualified"}}
    return SimpleNamespace(project=project, package=package, store=store, run=run, service=service,
                           base=base, args=args, bindings=bindings, authority={"source": "fixture-request"})


def freeze(source, **changes):
    return source.service.freeze_once(source.run, source.base, source.bindings, source.authority,
                                      **{**source.args, **changes})


def test_complete_untracked_and_ignored_package_is_frozen_once_without_git_changes(source, monkeypatch):
    index = source.project / ".git/index"
    before = index.read_bytes(), git(source.project, "rev-parse", "HEAD"), git(source.project, "show-ref")
    ref = freeze(source)
    policy = source.service.require_policy(source.run, ref)
    package, = policy.packages
    assert policy.mode == "freeze_existing" and policy.qualification == "content_identity_only"
    assert set(package.entries) == {"SKILL.md", "scripts", "scripts/run.py", "templates", "templates/base.txt",
                                    "assets", "assets/icon.bin", "empty", "empty/nested"}
    assert package.entries["scripts/run.py"]["mode"] == 0o755
    assert package.membership["assets/icon.bin"]["ignored"]
    assert all(row["baseline"] is None and row["index"] is None for row in package.membership.values())
    assert source.service.artifacts.bytes(package.entries["assets/icon.bin"]["object"]) == b"\x00\xfffixture-resource"
    assert before == (index.read_bytes(), git(source.project, "rev-parse", "HEAD"), git(source.project, "show-ref"))
    shutil.rmtree(source.package)
    monkeypatch.setattr(source.service, "_capture", lambda *a, **k: pytest.fail("A frozen run must not rediscover its host"))
    assert freeze(source) == ref
    assert source.service.require_policy(source.run, ref) == policy
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


@pytest.mark.parametrize("damage", ["secret", "symlink", "hardlink", "special_mode", "boundary", "process", "origin"])
def test_incomplete_or_unbound_inputs_never_publish_a_policy(source, damage):
    if damage == "secret":
        (source.package / ".env").write_text("EXAMPLE_SECRET_PLACEHOLDER=not-a-real-secret\n")
    elif damage == "symlink":
        (source.package / "outside").symlink_to("/EXAMPLE_UNAVAILABLE_INPUT")
    elif damage == "hardlink":
        os.link(source.package / "SKILL.md", source.package / "linked.md")
    elif damage == "special_mode":
        (source.package / "scripts/run.py").chmod(0o4755)
    elif damage == "boundary":
        old = source.store.get(source.run, "fixture/source-boundary")
        source.store.checkpoint(source.run, "fixture/source-boundary", {**old, "status": "unknown"})
    elif damage == "process":
        (source.store.root / "processes").mkdir()
        (source.store.root / "processes/unknown.json").write_bytes(b'{"status":"starting","pid":2147483647}\n')
    else:
        source.args["origin_worktree_ref"] = {}
    with pytest.raises(AA2Error):
        freeze(source)
    assert source.store.get(source.run, "skills/policy") is None
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    if damage == "process":
        assert (source.store.root / "processes/unknown.json").read_bytes() == b'{"status":"starting","pid":2147483647}\n'


@pytest.mark.parametrize("damage", ["member", "mode", "replacement"])
def test_member_mode_and_inode_drift_during_fd_capture_is_rejected(source, monkeypatch, damage):
    put = source.service.artifacts.put_stream
    changed = []
    def mutate(stream, kind):
        ref = put(stream, kind)
        if not changed:
            changed.append(True)
            if damage == "member":
                (source.package / "late.txt").write_text("late member")
            elif damage == "mode":
                (source.package / "SKILL.md").chmod(0o600)
            else:
                (source.package / "new.md").write_text("new object")
                (source.package / "new.md").replace(source.package / "SKILL.md")
        return ref
    monkeypatch.setattr(source.service.artifacts, "put_stream", mutate)
    with pytest.raises(AA2Error):
        freeze(source)
    assert changed and source.store.get(source.run, "skills/policy") is None


def test_interrupted_capture_cannot_recapture_changed_host(source, monkeypatch):
    capture = source.service._capture
    calls = []
    def interrupted(*args, **kwargs):
        calls.append(True)
        capture(*args, **kwargs)
        raise RuntimeError("controlled capture interruption")
    monkeypatch.setattr(source.service, "_capture", interrupted)
    with pytest.raises(RuntimeError):
        freeze(source)
    (source.package / "SKILL.md").write_text("host changed after incomplete capture\n")
    with pytest.raises(AA2Error, match="outcome_unknown"):
        freeze(source)
    active = source.store.get(source.run, "skills/admission-active")
    assert source.store.get(source.run, active)["phase"] == "capturing"
    assert len(calls) == 1 and source.store.get(source.run, "skills/policy") is None
    with source.store.connect() as db:
        assert source.store.checkpoint_rows_db(db, source.run, prefix="skills/admission-objects/")


def test_different_concurrent_request_cannot_enter_capture(source, monkeypatch):
    capture, started, release = source.service._capture, threading.Event(), threading.Event()
    calls = []
    def held(*args, **kwargs):
        calls.append(True)
        started.set()
        assert release.wait(10)
        return capture(*args, **kwargs)
    monkeypatch.setattr(source.service, "_capture", held)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(freeze, source)
        try:
            assert started.wait(10)
            with pytest.raises(AA2Error, match="admission_conflict"):
                freeze(source, guards={"fixture/input": {"revision": 1}, "another-preimage": None})
            assert len(calls) == 1
        finally:
            release.set()
        assert first.result()
    with source.store.connect() as db:
        assert len(source.store.checkpoint_rows_db(db, source.run, prefix="skills/admission-conflicts/")) == 1


def test_changed_publication_guard_preserves_captured_object_without_refreezing(source, monkeypatch):
    publish = source.store.publish_skill_policy
    def changed(*args, **kwargs):
        source.store.checkpoint(source.run, "fixture/input", {"revision": 2})
        return publish(*args, **kwargs)
    monkeypatch.setattr(source.store, "publish_skill_policy", changed)
    with pytest.raises(AA2Error):
        freeze(source)
    active = source.store.get(source.run, "skills/admission-active")
    captured = source.store.get(source.run, active)
    assert captured["phase"] == "captured" and captured["policy"]
    monkeypatch.setattr(source.service, "_capture", lambda *a, **k: pytest.fail("No new source capture after publication conflict"))
    with pytest.raises(AA2Error):
        freeze(source)
    assert source.store.get(source.run, "skills/policy") is None
