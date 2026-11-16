"""Controller receipt consumption and private Git interruption reconciliation.

The positive receipts here are synthetic controller fixtures, not provider or
full-workflow acceptance evidence.
"""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata, DocumentResult, stage_result, strict_schema
from auto_agents_2.workspace import WorkspaceManager, git

candidate = candidate_fixture


def accepted_fixture(service, ref):
    ref = sealed(service, ref, lambda source: (source / "retained.bin").write_bytes(b"\x00\xff"))
    service.precheck(ref)
    service.authorize_execution(ref)
    for gate in ("formal_checks", "implementation_review"):
        evidence = service.artifacts.put({"fixture": gate}, "controlled_gate_fixture")
        service.retain_gate(ref, gate, [evidence], passed=True)
    metadata = {"summary": "fixture", "recovery_request": None, "output_protocol": "workspace-files-v1"}
    return ref, metadata, service.accept(ref, metadata)


def test_ordinary_stage_ff_does_not_execute_local_extensions_or_change_config(candidate, tmp_path):
    from test_controlled_task_merge import extensions
    service, ref, project = candidate
    ref, _, acceptance = accepted_fixture(service, ref)
    manager = WorkspaceManager(project)
    commit = manager.accept_candidate(service, ref, acceptance, "synthetic constrained FF input")
    target = manager.allocate(ref.run, "integration", service.record(ref)["baseline"]["commit"])
    marker, executable = extensions(project, tmp_path)
    hooks = tmp_path / "hooks"
    for name in ("reference-transaction", "post-checkout", "post-index-change"):
        (hooks / name).write_bytes(executable.read_bytes())
        (hooks / name).chmod(0o755)
    config = project / ".git/config"
    original_config, shared_index = config.read_bytes(), (project / ".git/index").read_bytes()
    public_head = git(project, "rev-parse", "HEAD")
    assert not marker.exists()
    assert manager.handoff_candidate(service, ref, target) == commit
    assert git(target, "rev-parse", "HEAD") == commit and not marker.exists()
    assert (target / "retained.bin").read_bytes() == b"\x00\xff"
    assert config.read_bytes() == original_config and (project / ".git/index").read_bytes() == shared_index
    assert git(project, "rev-parse", "HEAD") == public_head


def test_provider_success_alone_cannot_accept_candidate(candidate):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda _: None)
    service.precheck(ref)
    service.authorize_execution(ref)
    with pytest.raises(StateConflict, match="lacks a current gate"):
        service.accept(ref, {"summary": "all passed", "output_protocol": "workspace-files-v1"})
    with pytest.raises(PolicyViolation, match="not file bodies"):
        service.accept(ref, {"output_protocol": "workspace-files-v1", "changes": []})


def test_commit_success_before_recording_replays_fixed_intent(candidate, monkeypatch):
    service, ref, project = candidate
    ref, metadata, acceptance = accepted_fixture(service, ref)
    manager = WorkspaceManager(project)
    save = service._save
    def interrupt(ref, data):
        if data["status"] == "COMMITTED":
            raise OSError("injected completion-record failure")
        save(ref, data)
    monkeypatch.setattr(service, "_save", interrupt)
    with pytest.raises(OSError):
        manager.accept_candidate(service, ref, acceptance, "fixed fixture commit")
    retained = service.record(ref)
    intent = retained["commit_intent"]
    head = git(project, "rev-parse", intent["ref"])
    assert retained["status"] == "ACCEPTED"
    monkeypatch.setattr(service, "_save", save)
    assert manager.accept_candidate(service, ref, acceptance, "fixed fixture commit") == head
    assert service.accept(ref, metadata) == acceptance
    assert service.record(ref)["status"] == "COMMITTED"
    assert git(project, "rev-list", "--count", head) == "2"
    assert git(project, "show", head + ":retained.bin").encode(errors="surrogateescape") == b"\x00\xff"


def test_source_drift_after_acceptance_blocks_commit_without_overwrite(candidate):
    service, ref, project = candidate
    ref, _, acceptance = accepted_fixture(service, ref)
    (Path(ref.source) / "app.py").write_text("third user postimage")
    with pytest.raises(StateConflict):
        WorkspaceManager(project).accept_candidate(service, ref, acceptance, "must not commit")
    assert (Path(ref.source) / "app.py").read_text() == "third user postimage"


def test_new_document_refs_and_legacy_wire_remain_distinct():
    old = {"summary": "legacy", "document": "original bytes", "files": [], "questions": []}
    assert stage_result(old, DocumentResult).document == "original bytes"
    new = {"summary": "new", "output_protocol": "workspace-files-v1", "document_refs": []}
    result = stage_result(new, DocumentResult)
    assert isinstance(result, DocumentMetadata) and "document" not in result.model_dump()
    assert not {"output_protocol", "document_refs", "verified_sources"} & strict_schema(DocumentMetadata)["properties"].keys()
    with pytest.raises(ValueError):
        stage_result({**new, "document": "forbidden transport body"}, DocumentResult)
    with pytest.raises(ValueError):
        stage_result({**new, "output_protocol": "unknown"}, DocumentResult)
