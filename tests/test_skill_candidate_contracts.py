"""Policy propagation and reservation continuity; no native qualification."""
import pytest
from test_skill_candidate_anchors import candidate
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.errors import AA2Error
from auto_agents_2.skill_candidates import reserve_candidate
from auto_agents_2.util import digest

source = source_fixture


@pytest.mark.parametrize("stage", ["clarify", "provider_research", "prototype", "design", "plan", "implement", "readme"])
def test_new_stage_contract_binds_the_one_run_policy(source, stage):
    service, spec, policy = candidate(source)
    values = {**spec.model_dump(), "stage": stage, "contracts": {"upstream": "bound"}}
    selected = CandidateSpec.for_run(source.store, **values)
    assert selected.contracts == {"upstream": "bound", "task_skill_policy": policy["hash"]}
    assert spec.contracts == {"task_skill_policy": policy["hash"]}
    with pytest.raises(AA2Error):
        CandidateSpec.for_run(source.store, **{**values, "contracts": {"task_skill_policy": "stale"}})
    source.store.checkpoint(source.run, "skills/policy", None)
    assert CandidateSpec.for_run(source.store, **values).model_dump() == CandidateSpec(**values).model_dump()


@pytest.mark.parametrize("legacy", [False, True])
def test_authority_changes_cannot_reserve_a_second_source_for_one_generation(source, legacy):
    service, spec, _ = candidate(source)
    authority = {"hash": "owned-primitive-authority"}
    if legacy:
        key = "skills/candidate-slot/" + digest([spec.model_dump(), source.base, None, None, authority])
        old = {"version": 1, "candidate": "retained-source", "spec": spec.model_dump(), "commit": source.base}
        source.store.checkpoint(source.run, key, old)
        with source.store.connect() as db:
            wire = source.store.checkpoint_wire_bytes_db(db, source.run, key)
    else:
        assert reserve_candidate(service, spec, source.base, None, None, "retained-source", authority) == ("retained-source", True)
    assert reserve_candidate(service, spec, source.base, None, None, "replacement", authority) == ("retained-source", False)
    for changed in (None, {"hash": "different-authority"}):
        with pytest.raises(AA2Error, match="reservation_changed"):
            reserve_candidate(service, spec, source.base, None, None, "replacement", changed)
    if legacy:
        with source.store.connect() as db:
            assert source.store.checkpoint_wire_bytes_db(db, source.run, key) == wire
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


@pytest.mark.parametrize("boundary", ["after_git", "target_directory", "inherited_anchor"])
def test_empty_anchor_handoff_preserves_source_and_rejects_third_postimage(source, monkeypatch, boundary):
    from pathlib import Path

    from test_candidate_acceptance import accepted_fixture
    from test_candidate_workspace import sealed

    from auto_agents_2.workspace import WorkspaceManager
    service, spec, _ = candidate(source)
    ref = service.create(spec, source.base)
    if boundary == "inherited_anchor":
        ref = sealed(service, ref, lambda work: None)
        ref = service.create(spec.model_copy(update={"generation": 2}), source.base, parent=ref)
    ref, _, acceptance = accepted_fixture(service, ref)
    manager = WorkspaceManager(source.project)
    target = manager.allocate(source.run, "skill-handoff-fixture", source.base)
    manager.accept_candidate(service, ref, acceptance, "controlled anchor handoff")
    seal = service.verify_seal(ref, ref.seal)
    if boundary == "target_directory":
        (target / ".agents/skills").mkdir(parents=True)
        with pytest.raises(AA2Error, match="unowned path"):
            manager.handoff_candidate(service, ref, target)
        assert (target / ".agents/skills").is_dir()
        assert not service.record(ref).get("handoff_receipt")
        return
    save = service._save
    def interrupted(ref, data):
        if data["status"] == "INTEGRATED":
            raise OSError("fixture interruption after Git before receipt")
        return save(ref, data)
    if boundary == "after_git":
        monkeypatch.setattr(service, "_save", interrupted)
        with pytest.raises(OSError, match="after Git"):
            manager.handoff_candidate(service, ref, target)
        monkeypatch.setattr(service, "_save", save)
    manager.handoff_candidate(service, ref, target)
    receipt = service.record(ref)["handoff_receipt"]
    assert receipt["git_omitted_anchors"] == [".agents", ".agents/skills"]
    assert not (target / ".agents").exists()
    assert (Path(ref.source) / ".agents/skills").is_dir()
    manager.verify_stage_checkout(target, receipt, seal)
    (target / ".agents").mkdir()
    with pytest.raises(AA2Error, match="unexpected checkout postimage"):
        manager.verify_stage_checkout(target, receipt, seal)
    assert (target / ".agents").is_dir()


def test_seal_checks_each_generation_once_and_rechecks_after_drift(source, monkeypatch):
    from pathlib import Path

    from test_candidate_workspace import sealed

    service, spec, _ = candidate(source)
    chain = []
    for generation in range(1, 6):
        ref = service.create(spec.model_copy(update={"generation": generation}), source.base,
                             parent=chain[-1] if chain else None)
        chain.append(sealed(service, ref, lambda work: None))

    seen = []
    verify = service.verify_seal

    def counted(ref, seal):
        seen.append(ref.id)
        return verify(ref, seal)

    monkeypatch.setattr(service, "verify_seal", counted)
    tip = chain[-1]
    service.verify_seal(tip, tip.seal)
    assert seen == [ref.id for ref in reversed(chain)]

    (Path(chain[0].source) / "README.md").write_text("changed after verification")
    with pytest.raises(AA2Error, match="drifted"):
        service.verify_seal(tip, tip.seal)


def test_second_inherited_anchor_still_requires_its_own_parent_receipt(source):
    from test_candidate_workspace import sealed

    from auto_agents_2.skill_candidates import verify_anchors

    service, spec, _ = candidate(source)
    parent = sealed(service, service.create(spec, source.base), lambda work: None)
    child = service.create(spec.model_copy(update={"generation": 2}), source.base, parent=parent)
    data = service.record(child)
    first, second = map(service.artifacts.json, data["mount_anchors"])
    second["inherited"]["anchor"] = first["inherited"]["anchor"]
    receipt = service.artifacts.put(second, "skill_mount_anchor")
    data["mount_anchors"][1] = receipt
    key = "skills/anchor/" + child.id + "/" + digest(second["path"])
    source.store.checkpoint(source.run, key, {**source.store.get(source.run, key), "receipt": receipt})
    with pytest.raises(AA2Error, match="skill_anchor_inheritance_unowned"):
        verify_anchors(service, child, data)


@pytest.mark.parametrize("drift", ["mode", "identity"])
def test_inherited_anchor_cannot_outlive_its_exact_parent_source(source, drift):
    from pathlib import Path

    from test_candidate_workspace import sealed
    service, spec, _ = candidate(source)
    parent = service.create(spec, source.base)
    parent = sealed(service, parent, lambda work: None)
    child = service.create(spec.model_copy(update={"generation": 2}), source.base, parent=parent)
    root = Path(parent.source) / ".agents/skills"
    if drift == "mode":
        root.chmod(0o700)
    else:
        root.rename(root.with_name("retained-original-skills"))
        root.mkdir()
    with pytest.raises(AA2Error):
        service.begin_write(child, attempt="must-not-dispatch")
    assert service.record(child)["status"] == "PREPARED"
    assert not service.record(child).get("writer")
    assert root.exists() and source.store.get(source.run, "rounds/T1") == {"round": 7}


@pytest.mark.asyncio
async def test_normal_stages_and_formal_checks_retain_frozen_policy(tmp_path, monkeypatch):
    from test_workflow import CodingAgent, engine

    from auto_agents_2.workspace import git
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, CodingAgent())
    (project / "README.md").write_text("controlled fixture baseline\n")
    git(project, "add", "README.md")
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("new author used legacy apply"))
    result = await workflow.start(requirements_text="Add two numbers")
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
    policy = workflow.store.get(result["id"], "skills/policy")
    assert workflow.store.get(result["id"], "skills/startup")["phase"] == "completed"
    with workflow.store.connect() as db:
        records = workflow.store.checkpoint_rows_db(db, result["id"], prefix="workspace-candidate/")
    assert {data["spec"]["stage"] for _, data in records} >= {"clarify", "provider_research", "design", "plan", "implement", "readme"}
    for _, data in records:
        assert data["spec"]["contracts"]["task_skill_policy"] == policy["hash"]
        assert data["skill_policy_ref"] == policy
        from auto_agents_2.candidate_workspace import CandidateRef
        ref = CandidateRef.model_validate(data["ref"])
        inputs = workflow.authoring.candidates.execution_inputs(ref, data["runtime_mounts"])
        assert inputs["task_skill_policy"] == policy["hash"]
        assert inputs["candidate_skill_binding"] == data["skill_binding"]["hash"]
