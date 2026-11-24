"""Normal engine startup freezes original inputs without a test-injected policy."""
import asyncio

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.skill_origin import ref_oid
from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.workspace import git


def project_with_skills(tmp_path, kind):
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, CodingAgent())
    if kind != "empty_unborn":
        (project / "README.md").write_text("baseline source\n")
        (project / ".gitignore").write_text(".agents/skills/demo/\n" if kind == "ignored" else "*.bin\n")
        git(project, "add", "README.md", ".gitignore")
        git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "baseline")
        package = project / ".agents/skills/demo"
        (package / "scripts").mkdir(parents=True)
        (package / "empty/nested").mkdir(parents=True)
        (package / "SKILL.md").write_text("# Existing original skill\n")
        (package / "scripts/helper.py").write_text("print('frozen helper')\n")
        (package / "asset.bin").write_bytes(b"\x00original-skill\xff")
        if kind == "mixed":
            git(project, "add", ".agents/skills/demo/SKILL.md")
            git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "tracked manifest")
    return workflow


def scene(project):
    index = project / ".git/index"
    return {"head": ref_oid(project, "HEAD"), "branch": git(project, "symbolic-ref", "HEAD"),
        "index": index.read_bytes() if index.exists() else None,
        "files": {p.relative_to(project).as_posix(): p.read_bytes() for p in project.rglob("*")
                  if p.is_file() and not {".git", ".aa2"} & set(p.relative_to(project).parts)}}


@pytest.mark.parametrize("kind", ["untracked", "ignored", "mixed", "empty_unborn"])
async def test_normal_engine_admission_freezes_original_packages_before_baseline_and_author(tmp_path, monkeypatch, kind):
    workflow = project_with_skills(tmp_path, kind)
    before = scene(workflow.project)
    reached = []
    async def stop(spec, *args, **kwargs):
        reached.append(spec)
        assert workflow.store.get(spec.run, "skills/startup")["phase"] == "completed"
        assert spec.contracts["task_skill_policy"] == workflow.store.get(spec.run, "skills/policy")["hash"]
        raise asyncio.CancelledError("bounded test stops before any author")
    monkeypatch.setattr(workflow.authoring, "generate", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(requirements_text="Add two numbers")
    assert len(reached) == 1 and workflow.agent.calls == []
    run = workflow.store.current()["id"]
    policy = SkillPolicyService(workflow.store).require_policy(run, workflow.store.get(run, "skills/policy"))
    origin = workflow.artifacts.json(policy.origin_worktree_ref)
    assert origin["version"] == 2 and origin["entry"]["managed"]["state"] == "no_author_issued"
    assert policy.qualification == "content_identity_only"
    assert scene(workflow.project) == before
    assert git(workflow.project, "rev-parse", "refs/aa2/" + run + "/baseline") == policy.baseline
    if kind == "empty_unborn":
        assert not policy.packages and not origin["entry"]["discovery"]["present"]
        assert ref_oid(workflow.project, "HEAD") is None
    else:
        package, = policy.packages
        assert "empty/nested" in package.entries and "asset.bin" in package.entries
        assert bool(package.membership["SKILL.md"]["baseline"]) == (kind == "mixed")
        assert workflow.artifacts.bytes(package.entries["SKILL.md"]["object"]) == b"# Existing original skill\n"
        if kind != "mixed":
            assert not any(name.startswith(".agents/") for name in workflow.workspaces.entries(policy.baseline))
    assert not list((workflow.store.root / "processes").glob("*.json"))


@pytest.mark.parametrize("boundary", ["after_frozen", "after_ref", "after_publication"])
async def test_startup_restart_reconciles_private_ref_and_reuses_frozen_input(tmp_path, monkeypatch, boundary):
    from auto_agents_2 import skill_startup
    workflow = project_with_skills(tmp_path, "untracked")
    before = scene(workflow.project)
    capture = SkillPolicyService._capture
    captures = []
    def count(self, *args, **kwargs):
        captures.append(True)
        return capture(self, *args, **kwargs)
    monkeypatch.setattr(SkillPolicyService, "_capture", count)
    baseline = workflow.workspaces.committed_baseline
    initialize = skill_startup.initialize
    if boundary == "after_publication":
        def interrupt(*args, **kwargs):
            initialize(*args, **kwargs)
            raise asyncio.CancelledError("after completed startup publication")
        target, name = skill_startup, "initialize"
    else:
        def interrupt(*args, **kwargs):
            if boundary == "after_ref":
                baseline(*args, **kwargs)
            raise asyncio.CancelledError("after frozen input before consumer publication")
        target, name = workflow.workspaces, "committed_baseline"
    with monkeypatch.context() as patch:
        patch.setattr(target, name, interrupt)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(requirements_text="Add two numbers")
    run = workflow.store.current()["id"]
    policy = workflow.store.get(run, "skills/policy")
    pending = workflow.store.get(run, "skills/startup")
    assert policy and pending["phase"] == ("completed" if boundary == "after_publication" else "baseline_prepared")
    if boundary != "after_frozen":
        assert ref_oid(workflow.project, pending["ref_intent"]["ref"]) == pending["baseline"]
    async def stop(*args, **kwargs):
        raise asyncio.CancelledError("stop before native author")
    monkeypatch.setattr(workflow.authoring, "generate", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=run)
    assert captures == [True] and workflow.agent.calls == []
    assert workflow.store.get(run, "skills/policy") == policy
    assert workflow.store.get(run, "skills/startup")["phase"] == "completed"
    assert scene(workflow.project) == before


async def test_unknown_capture_restart_never_recaptures_changed_host(tmp_path, monkeypatch):
    from auto_agents_2.errors import AA2Error
    workflow = project_with_skills(tmp_path, "untracked")
    capture = SkillPolicyService._capture
    captures = []
    def interrupted(self, *args, **kwargs):
        captures.append(True)
        capture(self, *args, **kwargs)
        raise asyncio.CancelledError("unknown capture after archive writes")
    monkeypatch.setattr(SkillPolicyService, "_capture", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(requirements_text="Add two numbers")
    run = workflow.store.current()["id"]
    path = workflow.project / ".agents/skills/demo/SKILL.md"
    path.write_text("preserve newer host data")
    with pytest.raises(AA2Error):
        await workflow.start(run_id=run)
    assert captures == [True] and path.read_text() == "preserve newer host data"
    assert workflow.store.get(run, "skills/policy") is None
    assert workflow.store.get(run, "baseline") is None
    assert workflow.agent.calls == []


def test_run_and_explicit_original_project_are_admitted_in_one_transaction(tmp_path, monkeypatch):
    from auto_agents_2.skill_startup import PROJECT
    workflow = project_with_skills(tmp_path, "empty_unborn")
    put = workflow.store._put
    def interrupted(db, run, key, value):
        put(db, run, key, value)
        if key == PROJECT:
            raise OSError("controlled admission interruption")
    monkeypatch.setattr(workflow.store, "_put", interrupted)
    with pytest.raises(OSError):
        workflow.store.admit("fixture", {}, original_project=workflow.project)
    assert workflow.store.current() is None


@pytest.mark.parametrize("drift", ["source", "index", "head", "third_ref"])
async def test_frozen_startup_ref_handoff_preserves_concurrent_postimages(tmp_path, monkeypatch, drift):
    from auto_agents_2.errors import AA2Error
    workflow = project_with_skills(tmp_path, "untracked")
    baseline = workflow.workspaces.committed_baseline
    def interrupt(*args, **kwargs):
        baseline(*args, **kwargs)
        raise asyncio.CancelledError("after ref before initialization publication")
    with monkeypatch.context() as patch:
        patch.setattr(workflow.workspaces, "committed_baseline", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(requirements_text="Add two numbers")
    run = workflow.store.current()["id"]
    pending = workflow.store.get(run, "skills/startup")
    policy = workflow.store.get(run, "skills/policy")
    if drift == "source":
        (workflow.project / ".agents/skills/demo/SKILL.md").write_text("preserve changed host input")
    elif drift == "index":
        git(workflow.project, "add", ".agents/skills/demo/SKILL.md")
    elif drift == "head":
        git(workflow.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-m", "concurrent user head")
    else:
        tree = git(workflow.project, "rev-parse", pending["baseline"] + "^{tree}")
        third = git(workflow.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "commit-tree", tree, "-p", pending["baseline"], input="preserve third private-ref postimage\n")
        git(workflow.project, "update-ref", pending["ref_intent"]["ref"], third, pending["baseline"])
    before = scene(workflow.project)
    monkeypatch.setattr(SkillPolicyService, "_capture", lambda *a, **k: pytest.fail("frozen input recaptured"))
    with pytest.raises(AA2Error):
        await workflow.start(run_id=run)
    assert scene(workflow.project) == before and workflow.agent.calls == []
    assert workflow.store.get(run, "skills/policy") == policy
    assert workflow.store.get(run, "baseline") is None
    assert workflow.store.get(run, "skills/startup") == pending
    if drift == "third_ref":
        assert ref_oid(workflow.project, pending["ref_intent"]["ref"]) == third


async def test_completed_skill_startup_is_not_an_ordinary_dispatch_ticket(tmp_path, monkeypatch):
    from auto_agents_2.provider_admission import SharedProviderUnqualified
    from auto_agents_2.providers import ProviderRouter
    workflow = project_with_skills(tmp_path, "untracked")

    async def stop(*args, **kwargs):
        raise asyncio.CancelledError("stop before first author")

    monkeypatch.setattr(workflow.authoring, "generate", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(requirements_text="Add two numbers")
    run = workflow.store.current()["id"]
    router = ProviderRouter(workflow.config, workflow.store, workflow.sandbox)

    async def forbidden(*args, **kwargs):
        pytest.fail("startup content admission reached native material preparation")

    monkeypatch.setattr(router, "_call_with_materials", forbidden)
    with pytest.raises(SharedProviderUnqualified, match="exact shared ticket"):
        await router._call({}, "clarify", {}, None, workflow.project, run, "fixture/no-ticket", True)
    assert workflow.store.get(run, "skills/startup")["phase"] == "completed"
    with workflow.store.connect() as db:
        for prefix in ("candidate-dispatch/", "infra/", "materials/"):
            assert not workflow.store.checkpoint_rows_db(db, run, prefix=prefix)
    assert not list((workflow.store.root / "processes").glob("*.json"))
