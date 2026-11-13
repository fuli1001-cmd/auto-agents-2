"""Independent delivery retention; startup membership is not overwrite authority."""
import asyncio

import pytest
from test_skill_policy import source as source_fixture
from test_skill_startup import project_with_skills

from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.workspace import git

source = source_fixture


async def test_normal_delivery_preserves_exact_untracked_skill_inputs_without_staging_them(tmp_path):
    workflow = project_with_skills(tmp_path, "untracked")
    project = workflow.project
    root = project / ".agents/skills/demo"
    before = {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    result = await workflow.start(requirements_text="Add two numbers")
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
    run = result["id"]
    journal = workflow.store.get(run, "delivery/journal")
    proof = workflow.artifacts.json(journal["retained_skill_inputs"])
    assert proof["run"] == run and proof["candidate"] == result["data"]["delivery_commit"]
    assert proof["policy"] == workflow.store.get(run, "skills/policy")
    assert journal["publication_inputs"]["skill_retention"] == journal["retained_skill_inputs"]
    assert set(proof["files"]) == {".agents/skills/demo/" + path for path in before}
    assert before == {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert not any(path.startswith(".agents/") for path in workflow.workspaces.entries(result["data"]["delivery_commit"]))
    assert "?? .agents/skills/demo/SKILL.md" in git(project, "status", "--porcelain", "--untracked-files=all")
    frozen = SkillPolicyService(workflow.store).require_policy(run, proof["policy"])
    assert frozen.qualification == "content_identity_only"
    assert not list((workflow.store.root / "processes").glob("*.json"))


async def test_candidate_skill_path_collision_never_overwrites_original_untracked_input(tmp_path):
    from test_skill_contract_authority import REQUEST, SkillAuthor

    from auto_agents_2.errors import AA2Error
    workflow = project_with_skills(tmp_path, "untracked")
    author = SkillAuthor()
    author.direct_engine = workflow
    workflow.agent = author
    head = git(workflow.project, "rev-parse", "HEAD")
    path = workflow.project / ".agents/skills/demo/SKILL.md"
    original = path.read_bytes()
    with pytest.raises(AA2Error):
        await workflow.start(requirements_text=REQUEST)
    run = workflow.store.current()["id"]
    assert workflow.store.get(run, "develop/task/T1")["commit"]  # The isolated source passed its own gates.
    assert path.read_bytes() == original and git(workflow.project, "rev-parse", "HEAD") == head
    assert not workflow.store.get(run, "delivery/journal").get("publication_started")
    assert any("collide with a retained original skill input" in question["prompt"] for question in workflow.store.pending(run))
    assert workflow.store.current()["status"] != "SUCCEEDED"
    assert [stage for stage, _ in author.calls].count("implement") == 1


@pytest.mark.parametrize("boundary", ["retention", "publishing", "after_git"])
async def test_retained_input_publication_restart_never_reauthors_or_changes_host_skill(tmp_path, monkeypatch, boundary):
    from auto_agents_2 import skill_retention
    workflow = project_with_skills(tmp_path, "untracked")
    path = workflow.project / ".agents/skills/demo/SKILL.md"
    before = path.read_bytes()
    if boundary == "retention":
        original = skill_retention.prepare
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise asyncio.CancelledError("after retention receipt")
        target, name = skill_retention, "prepare"
    elif boundary == "after_git":
        original = workflow.workspaces.publish
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise asyncio.CancelledError("after Git publication")
        target, name = workflow.workspaces, "publish"
    else:
        original = workflow.delivery.save
        def interrupt(run, journal, phase=None):
            original(run, journal, phase)
            if phase == "publishing":
                raise asyncio.CancelledError("after publication intent")
        target, name = workflow.delivery, "save"
    with monkeypatch.context() as patch:
        patch.setattr(target, name, interrupt)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(requirements_text="Add two numbers")
    run = workflow.store.current()["id"]
    rounds = workflow.store.get(run, "rounds/T1")
    authors = [stage for stage, _ in workflow.agent.calls if stage in {"clarify", "provider_research", "design", "plan", "implement", "readme"}]
    result = await workflow.start(run_id=run)
    assert result["status"] == "SUCCEEDED"
    assert workflow.store.get(run, "rounds/T1") == rounds
    assert [stage for stage, _ in workflow.agent.calls if stage in set(authors)] == authors
    assert path.read_bytes() == before
    assert "?? .agents/skills/demo/SKILL.md" in git(workflow.project, "status", "--porcelain", "--untracked-files=all")


async def test_retained_read_consumers_never_execute_fsmonitor_or_filter_helpers(tmp_path, monkeypatch):
    from auto_agents_2.errors import AA2Error
    workflow = project_with_skills(tmp_path, "untracked")
    def stop(*args, **kwargs):
        raise asyncio.CancelledError("retain completion-pending read boundaries")
    with monkeypatch.context() as patch:
        patch.setattr(workflow.store, "complete_delivery", stop)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(requirements_text="Add two numbers")
    run = workflow.store.current()["id"]
    journal = workflow.store.get(run, "delivery/journal")
    assert journal["phase"] == "completion_pending"
    marker = tmp_path / "helper-executed"
    script = tmp_path / "fixture-git-helper"
    script.write_text("#!/bin/sh\nprintf invoked > '" + str(marker) + "'\ncat\n")
    script.chmod(0o755)
    git(workflow.project, "config", "core.fsmonitor", str(script))
    snapshot = workflow.store.get(run, "baseline/source_snapshot")
    binding = workflow.workspaces.bind_published_inputs(journal, workflow.store.get(run, "baseline"), snapshot["source_hash"], snapshot)
    assert not marker.exists(), "retained input binding executed fsmonitor"
    assert workflow.workspaces.published_input_hash(journal, binding) == journal["runtime_source_hash"]
    assert not marker.exists(), "retained input validation executed fsmonitor"
    workflow.delivery.clean_target(run, journal)
    assert not marker.exists(), "retained clean check executed fsmonitor"
    workflow.workspaces.recover_publication(journal)
    assert not marker.exists(), "retained publication recovery executed fsmonitor"
    assert workflow.delivery.published_source(run, journal) == journal["runtime_source_hash"]
    workflow.delivery.runtime_identity(journal)
    assert not marker.exists(), "retained runtime source observation executed fsmonitor"
    git(workflow.project, "config", "filter.fixture.clean", str(script))
    with pytest.raises(AA2Error, match="filter_observation_unsupported"):
        workflow.delivery.clean_target(run, journal)
    with pytest.raises(AA2Error, match="filter_observation_unsupported"):
        workflow.workspaces.recover_publication(journal)
    assert not marker.exists()


@pytest.mark.parametrize("damage", ["body", "mode", "same_bytes_replacement", "ignored_member", "empty_directory", "receipt", "wrong_run", "ordinary_untracked"])
def test_retention_does_not_accept_changed_inputs_or_unowned_receipts(source, damage):
    """Real Git/input objects; this component fixture supplies no final acceptance."""
    from test_skill_origin_observation import capture, observed

    from auto_agents_2.errors import AA2Error
    from auto_agents_2.skill_retention import prepare
    from auto_agents_2.workspace import WorkspaceManager
    bound = observed(source)
    capture(source, bound)
    journal = {"identity_version": 3, "phase": "ready", "target": bound[1], "old": source.base,
        "candidate": source.base, "candidate_binding": {"candidate": {"run": source.run}}}
    receipt = prepare(source.store, source.run, journal)
    journal["retained_skill_inputs"] = receipt
    source.store.checkpoint(source.run, "delivery/journal", journal)
    if damage == "body":
        (source.package / "SKILL.md").write_text("preserve user postimage")
    elif damage == "mode":
        (source.package / "SKILL.md").chmod(0o755)
    elif damage == "same_bytes_replacement":
        path = source.package / "SKILL.md"
        replacement = path.with_name("replacement")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
    elif damage == "ignored_member":
        (source.package / "late.bin").write_bytes(b"preserve new ignored input")
    elif damage == "empty_directory":
        (source.package / "late/nested").mkdir(parents=True)
    elif damage == "ordinary_untracked":
        (source.project / "ordinary.txt").write_text("outside the retained input scope")
    elif damage == "receipt":
        value = source.service.artifacts.json(receipt)
        journal["retained_skill_inputs"] = source.service.artifacts.put({**value, "files": {}}, "retained_skill_inputs")
    else:
        journal["candidate_binding"]["candidate"]["run"] = "unrelated-run"
    before = {p.relative_to(source.package).as_posix(): p.read_bytes() for p in source.package.rglob("*") if p.is_file()}
    with pytest.raises(AA2Error):
        WorkspaceManager(source.project).clean_target(bound[1], publication=(source.run, journal))
    assert before == {p.relative_to(source.package).as_posix(): p.read_bytes() for p in source.package.rglob("*") if p.is_file()}
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    assert not source.store.get(source.run, "delivery/journal").get("publication_started")
