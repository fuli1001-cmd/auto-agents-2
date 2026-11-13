from pathlib import Path

import pytest
from test_skill_candidate_anchors import candidate
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import WorkspaceAccess
from auto_agents_2.errors import AA2Error, PolicyViolation
from auto_agents_2.skill_development import (
    invocation_entries,
    request_explicit_authority,
    retain_answered_authority,
)
from auto_agents_2.workspace import git

source = source_fixture


def authorized(source, *, kind="directory", path=".agents/skills/demo", answer="y"):
    service, spec, policy = candidate(source)
    targets = [{"path": path, "kind": kind}]
    question = request_explicit_authority(service, spec, policy, targets)
    if answer is not None:
        source.store.answer(question["id"], answer, question["artifact_hash"])
    authority = retain_answered_authority(service, spec, policy, targets, question["id"])
    return service, spec, policy, authority, question


def stopped(service, access):
    data = service.record(access.candidate)
    service.quiesce(access, {"version": 1, "status": "cleaned", "attempt": data["writer"]["attempt"],
        "supervisor": "controlled-fixture", "lease": access.lease})
    return service.seal_author(access.candidate)


def test_exact_authority_lease_and_same_candidate_source_are_required(source):
    service, spec, policy, authority, _ = authorized(source)
    ref = service.create(spec, source.base, edit_authority=authority)
    root = Path(ref.source) / ".agents/skills/demo"
    assert root.is_dir() and not list(root.iterdir())  # No hidden import of frozen v1.
    access = service.begin_write(ref, attempt="controlled-skill-author")
    entry, = invocation_entries(service, access)
    assert entry["path"] == ".agents/skills/demo" and entry["permission"] == "write" and entry["lease"] == access.lease
    (root / "SKILL.md").write_text("candidate v2\n")
    (root / "template.txt").write_text("new template\n")
    updated = stopped(service, access)
    receipt = service.artifacts.json(service.precheck(updated))
    assert {".agents/skills/demo/SKILL.md", ".agents/skills/demo/template.txt"} <= set(receipt["protected_paths"])
    with pytest.raises(AA2Error):
        service.authorize_execution(updated)
    readonly = WorkspaceAccess(mode="read_only", purpose="protection_review", candidate=updated, input_seal=updated.seal)
    assert all(row["permission"] == "read" and not row["lease"] for row in invocation_entries(service, readonly))
    with pytest.raises(AA2Error):
        invocation_entries(service, access)
    frozen = source.service.require_policy(source.run, policy).packages[0]
    assert source.service.artifacts.bytes(frozen.entries["SKILL.md"]["object"]) == b"# Existing fixture skill\n"


@pytest.mark.parametrize("damage", ["lease", "seal", "purpose", "candidate", "revoked"])
def test_wrong_or_revoked_entry_binding_never_yields_write_capability(source, damage):
    service, spec, _, authority, question = authorized(source)
    ref = service.create(spec, source.base, edit_authority=authority)
    access = service.begin_write(ref, attempt="controlled-skill-author")
    if damage == "lease":
        access = access.model_copy(update={"lease": "unrelated-lease"})
    elif damage == "seal":
        access = access.model_copy(update={"input_seal": {"hash": "unrelated"}})
    elif damage == "purpose":
        access = access.model_copy(update={"purpose": "metadata_correction"})
    elif damage == "candidate":
        access = access.model_copy(update={"candidate": ref.model_copy(update={"id": "candidate_unrelated"})})
    else:
        source.store.supersede_questions(source.run, question["key"], include_answered=True)
    with pytest.raises(AA2Error):
        invocation_entries(service, access)
    assert service.record(ref)["status"] == "WRITING"
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


@pytest.mark.parametrize("answer", [None, "n"])
def test_unanswered_or_denied_authority_is_not_a_grant(source, answer):
    with pytest.raises(AA2Error, match="explicit_authority_missing"):
        authorized(source, answer=answer)


def test_revocation_before_dispatch_keeps_candidate_unissued(source):
    service, spec, _, authority, question = authorized(source)
    ref = service.create(spec, source.base, edit_authority=authority)
    source.store.supersede_questions(source.run, question["key"], include_answered=True)
    with pytest.raises(AA2Error):
        service.begin_write(ref, attempt="must-not-start")
    assert service.record(ref)["status"] == "PREPARED" and not service.record(ref).get("writer")


@pytest.mark.parametrize("target", [".agents/skills", ".agents/skills/*", ".agents/skills/demo/.env", "other/source"])
def test_broad_or_private_targets_cannot_be_authorized(source, target):
    with pytest.raises(AA2Error):
        authorized(source, path=target)


@pytest.mark.parametrize("drift", [None, "replace", "mode"])
def test_file_in_place_entry_preserves_inode_contract_and_partial_bytes(source, drift):
    service, spec, _, authority, _ = authorized(source, kind="file_in_place", path=".agents/skills/demo/SKILL.md")
    git(source.project, "add", ".agents/skills/demo/SKILL.md")
    git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "accepted source")
    ref = service.create(spec, git(source.project, "rev-parse", "HEAD"), edit_authority=authority)
    path = Path(ref.source) / ".agents/skills/demo/SKILL.md"
    access = service.begin_write(ref, attempt="controlled-file-author")
    assert invocation_entries(service, access)[0]["kind"] == "file_in_place"
    path.write_text("partial new bytes")
    if drift == "replace":
        other = path.with_name("replacement")
        other.write_text("preserve replacement")
        other.replace(path)
    elif drift == "mode":
        path.chmod(0o755)
    updated = stopped(service, access)
    if drift:
        with pytest.raises(AA2Error):
            service.precheck(updated)
    else:
        service.precheck(updated)
    assert path.read_text() == ("preserve replacement" if drift == "replace" else "partial new bytes")


def test_missing_file_entry_does_not_create_a_placeholder_or_open_parent(source):
    service, spec, _, authority, _ = authorized(source, kind="file_in_place", path=".agents/skills/demo/SKILL.md")
    with pytest.raises(AA2Error, match="entry_missing"):
        service.create(spec, source.base, edit_authority=authority)
    assert not list((source.store.root / "candidates" / source.run).glob("*/source/.agents/skills/demo/SKILL.md"))


def test_exact_grant_cannot_modify_a_sibling_package(source):
    service, spec, _, authority, _ = authorized(source)
    ref = service.create(spec, source.base, edit_authority=authority)
    access = service.begin_write(ref, attempt="controlled-skill-author")
    sibling = Path(ref.source) / ".agents/skills/other"
    sibling.mkdir()
    (sibling / "SKILL.md").write_text("outside the exact named package")
    updated = stopped(service, access)
    with pytest.raises(PolicyViolation, match="exceeds its exact"):
        service.precheck(updated)
