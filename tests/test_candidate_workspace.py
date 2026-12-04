"""Actual filesystem deltas and retained interruption boundaries, without a model."""
import os
from pathlib import Path

import pytest
from test_runtime import configured

from auto_agents_2.candidate_workspace import CandidateSpec, CandidateWorkspace, collect
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import (
    DocumentMetadata,
    ImplementationMetadata,
    IntakeMetadata,
    PlanMetadata,
    strict_schema,
)
from auto_agents_2.resources import ResourceManager
from auto_agents_2.workspace import CandidateGit, git


@pytest.fixture
def candidate(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    config, store = configured(project)
    git(project, "init", "-q")
    (project / "app.py").write_bytes(b"value = 1\n")
    (project / ".gitignore").write_text("*.bin\nignored/\n")
    # Designated secret fixture path: never read/archive these bytes as source.
    (project / ".env").write_text("EXAMPLE_TOKEN=UNMISTAKABLE_PLACEHOLDER\n")
    git(project, "add", "app.py", ".gitignore", ".env")
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "baseline")
    rid = store.admit("candidate fixture", {})["id"]
    resources = ResourceManager(store, config.load().cleanup)
    service = CandidateWorkspace(store, resources)
    spec = CandidateSpec(run=rid, operation="task/1", stage="implement", purpose="implementation",
                         generation=1, allowed_paths=["*"])
    # This fixture exercises the persisted v1 lifecycle, including its exact-mode gate.
    ref = service.create(spec, git(project, "rev-parse", "HEAD"), comparison=1)
    return service, ref, project


def sealed(service, ref, change):
    access = service.begin_write(ref, attempt="fixture-attempt")
    change(Path(ref.source))
    service.quiesce(access, {"version": 1, "status": "cleaned", "attempt": "fixture-attempt",
                            "supervisor": "fixture-supervisor", "lease": access.lease})
    return service.seal_author(ref)


def test_same_source_binary_ignored_and_modes_build_complete_private_tree(candidate):
    service, ref, project = candidate
    source = Path(ref.source)
    before = source.stat().st_ino
    original_index = (project / ".git/index").read_bytes()

    def edit(work):
        (work / "app.py").unlink()
        (work / "renamed.py").write_bytes(b"value = 2\n")
        (work / "renamed.py").chmod(0o755)
        (work / "ignored").mkdir()
        (work / "ignored/payload.bin").write_bytes(bytes(range(256)))

    ref = sealed(service, ref, edit)
    service.precheck(ref)
    seal = service.verify_seal(ref, ref.seal)
    assert source.stat().st_ino == before
    assert {c["path"] for c in seal.delta} == {"app.py", "renamed.py", "ignored", "ignored/payload.bin"}
    data = service.record(ref)
    control = service.store.root / "candidate-control" / ref.run / ref.id
    controller_git = CandidateGit(project, source, control)
    tree = controller_git.build_tree(data["baseline"], seal, service.artifacts)
    entries = controller_git.entries(tree)
    assert set(entries) == {".env", ".gitignore", "renamed.py", "ignored/payload.bin"}
    assert entries["renamed.py"]["mode"] == "100755"
    assert controller_git.blob(entries["ignored/payload.bin"]["oid"]) == bytes(range(256))
    assert entries[".env"] == data["baseline"]["inherited"][".env"]
    assert (project / ".git/index").read_bytes() == original_index
    assert (project / "app.py").read_text() == "value = 1\n"
    assert not (source / ".env").exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "empty", "mode", "nested_git", "git_placeholder"])
def test_unsafe_output_is_retained_and_cannot_precheck(candidate, kind):
    service, ref, _ = candidate

    def edit(source):
        if kind == "symlink":
            (source / "bad").symlink_to("app.py")
        elif kind == "hardlink":
            os.link(source / "app.py", source / "bad")
        elif kind == "fifo":
            os.mkfifo(source / "bad")
        elif kind == "empty":
            (source / "bad").mkdir()
        elif kind == "mode":
            (source / "app.py").chmod(0o666)
        elif kind == "nested_git":
            (source / "bad/.git").mkdir(parents=True)
        else:
            (source / ".git/bad").write_text("unregistered")

    with pytest.raises((PolicyViolation, StateConflict)):
        ref = sealed(service, ref, edit)
        service.precheck(ref)
    assert Path(ref.source).is_dir()
    assert service.record(ref)["status"] in {"QUIESCENT", "AUTHOR_SEALED"}


def test_sensitive_path_rejected_before_artifact_body(candidate, monkeypatch):
    service, ref, _ = candidate
    source = Path(ref.source)
    (source / ".env").write_text("EXAMPLE_TOKEN=UNMISTAKABLE_PLACEHOLDER")
    archived = []
    original = service.artifacts.put_stream

    def capture(stream, *args, **kwargs):
        archived.append(stream.read())
        stream.seek(0)
        return original(stream, *args, **kwargs)

    monkeypatch.setattr(service.artifacts, "put_stream", capture)
    with pytest.raises(PolicyViolation, match="protected material"):
        collect(source, service.artifacts, placeholders=[".git"])
    assert not any(b"EXAMPLE_TOKEN" in raw for raw in archived)


def test_no_cleanup_no_seal_and_no_second_writer(candidate):
    service, ref, _ = candidate
    access = service.begin_write(ref, attempt="fixture-attempt")
    (Path(ref.source) / "app.py").write_text("partial")
    with pytest.raises(StateConflict, match="cleanup is unknown"):
        service.quiesce(access, {"status": "unknown"})
    with pytest.raises(StateConflict, match="cleanup"):
        service.seal_author(ref)
    with pytest.raises(StateConflict, match="already dispatched"):
        service.begin_write(ref, attempt="second")
    service.store.update(ref.run, status="CANCELLED")
    service.resources.collect()
    assert (Path(ref.source) / "app.py").read_text() == "partial"
    assert service.record(ref)["writer"]["lease"] == access.lease


@pytest.mark.parametrize("mutation", ["bytes", "mode", "extra", "replace_root"])
def test_seal_consumption_rejects_third_postimage(candidate, mutation):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda _: None)
    source = Path(ref.source)
    if mutation == "bytes":
        (source / "app.py").write_text("user change")
    elif mutation == "mode":
        (source / "app.py").chmod(0o755)
    elif mutation == "extra":
        (source / "unreported.bin").write_bytes(b"\0")
    else:
        source.rename(source.with_name("retained-user-source"))
        source.mkdir()
    with pytest.raises(StateConflict):
        service.verify_seal(ref, ref.seal)


def test_interruption_after_archive_before_seal_record_reuses_source(candidate, monkeypatch):
    service, ref, _ = candidate
    access = service.begin_write(ref, attempt="fixture-attempt")
    (Path(ref.source) / "app.py").write_text("changed")
    service.quiesce(access, {"version": 1, "status": "cleaned", "attempt": "fixture-attempt",
                            "supervisor": "fixture-supervisor", "lease": access.lease})
    save = service._save
    monkeypatch.setattr(service, "_save", lambda *args: (_ for _ in ()).throw(OSError("injected disk fault")))
    with pytest.raises(OSError):
        service.seal_author(ref)
    assert service.record(ref)["status"] == "QUIESCENT"
    monkeypatch.setattr(service, "_save", save)
    new = service.seal_author(ref)
    assert new.source == ref.source
    assert service.verify_seal(new, new.seal).entries["app.py"]["size"] == 7


def test_collection_detects_member_race_and_never_finishes(candidate, monkeypatch):
    service, ref, _ = candidate
    source = Path(ref.source)
    put = service.artifacts.put_stream

    def raced(stream, *args, **kwargs):
        result = put(stream, *args, **kwargs)
        (source / "late.bin").write_bytes(b"unreported")
        return result

    monkeypatch.setattr(service.artifacts, "put_stream", raced)
    with pytest.raises(StateConflict):
        collect(source, service.artifacts, placeholders=[".git"])


def test_repair_keeps_cumulative_delta_and_original_author_seal(candidate):
    service, ref, project = candidate
    first = sealed(service, ref, lambda p: (p / "first.py").write_text("first"))
    service.precheck(first)
    spec = CandidateSpec.model_validate(service.record(first)["spec"]).model_copy(update={"generation": 2})
    second = service.create(spec, git(project, "rev-parse", "HEAD"), parent=first)
    second = sealed(service, second, lambda p: (p / "second.py").write_text("second"))
    seal = service.verify_seal(second, second.seal)
    assert {c["path"] for c in seal.delta} == {"first.py", "second.py"}
    assert {c["path"] for c in seal.author_delta} == {"second.py"}
    assert first.source != second.source
    service.verify_seal(first, first.seal)


def test_private_commit_is_deterministic_and_third_ref_is_preserved(candidate):
    service, ref, project = candidate
    ref = sealed(service, ref, lambda p: (p / "new.bin").write_bytes(b"\x00\xff"))
    service.precheck(ref)
    data = service.record(ref)
    controller = CandidateGit(project, Path(ref.source), service.store.root / "candidate-control" / ref.run / ref.id)
    tree = controller.build_tree(data["baseline"], service.verify_seal(ref, ref.seal), service.artifacts)
    intent = {"tree": tree, "parents": [data["baseline"]["commit"]], "message": "Candidate fixture\n",
              "date": "2000-01-01T00:00:00+00:00", "ref": f"refs/aa2/{ref.run}/{ref.id}", "before": ""}
    commit = controller.commit(intent)
    assert controller.commit(intent) == commit
    git(project, "update-ref", intent["ref"], intent["parents"][0])
    with pytest.raises(StateConflict, match="third postimage"):
        controller.commit(intent)
    assert git(project, "rev-parse", intent["ref"]) == intent["parents"][0]


@pytest.mark.parametrize("schema", [IntakeMetadata, DocumentMetadata, PlanMetadata, ImplementationMetadata])
def test_author_wire_has_no_file_transport_fields(schema):
    properties = strict_schema(schema)["properties"]
    assert not {"document", "files", "changes", "old_text", "content"} & properties.keys()


def test_scope_applies_to_actual_unreported_ignored_output(candidate):
    service, ref, _ = candidate
    data = service.record(ref)
    data["spec"]["allowed_paths"] = ["app.py"]
    service._save(ref, data)
    ref = sealed(service, ref, lambda p: (p / "unreported.bin").write_bytes(b"\0"))
    with pytest.raises(PolicyViolation, match="outside"):
        service.precheck(ref)


def test_public_git_contains_only_one_public_commit(candidate):
    service, ref, _ = candidate
    public = Path(ref.source).parent / "public-git"
    controller = CandidateGit(service.store.root.parent, Path(ref.source),
                              service.store.root / "candidate-control" / ref.run / ref.id)
    assert controller.run("rev-list", "--count", "HEAD", git_dir=public).strip() == b"1"
    assert b".env" not in controller.run("ls-tree", "-r", "HEAD", git_dir=public)
    assert controller.run("remote", git_dir=public) == b""
    assert not (public / "objects/info/alternates").exists()
    assert not (public / "hooks").exists()
