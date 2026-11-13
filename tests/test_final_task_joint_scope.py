"""Inherited final files never enlarge a repair writer or bless a different baseline."""
import asyncio
import copy
import shutil
from pathlib import Path

import pytest
import test_final_task_repair_route as original
import test_workflow

from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.errors import AA2Error
from auto_agents_2.sandbox import SandboxRunner


@pytest.mark.parametrize("damage", ["readme_write", "readme_delete", "readme_mode", "accepted_entries", "same_bytes_directory"])
async def test_joint_inherited_source_is_not_writer_scope_or_accepted_input(tmp_path, monkeypatch, damage):
    create = test_workflow.engine
    state, checks = {}, []
    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        state["workflow"] = workflow
        workflow.sandbox = SandboxRunner(workflow.store.root)
        workflow.verifier.sandbox = workflow.sandbox
        workflow.authoring.agent.sandbox = workflow.sandbox
        invoke = workflow.agent.invoke
        async def author(stage, context, schema, work, rid, operation, fresh=False, *, access=None):
            result = await invoke(stage, context, schema, work, rid, operation, fresh, access=access)
            if stage == "implement" and access and access.purpose == "final_task_repair":
                ref = access.candidate
                data = workflow.authoring.candidates.record(ref)
                parent = CandidateRef.model_validate(data["parent"])
                state.update(injected=True, ref=ref, original_parent=(Path(parent.source) / "README.md").read_bytes())
                if damage == "readme_write":
                    (work / "README.md").write_text("Unscoped author replacement\n")
                elif damage == "readme_delete":
                    (work / "README.md").unlink()
                elif damage == "readme_mode":
                    (work / "README.md").chmod(0o755)
                elif damage == "accepted_entries":
                    data = copy.deepcopy(data)
                    data["baseline"]["accepted_entries"] = workflow.authoring.candidates.verify_seal(parent, parent.seal).entries
                    workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
                else:
                    retained = work.with_name("retained-original-directory")
                    work.rename(retained)
                    shutil.copytree(retained, work)
                    state["retained"] = retained
                assert (Path(parent.source) / "README.md").read_bytes() == state["original_parent"]
            return result
        monkeypatch.setattr(workflow.agent, "invoke", author)
        run_checks = workflow._checks
        async def observed(*items, **options):
            binding = current_execution()
            if binding and state.get("ref") and binding.candidate.id == state["ref"].id:
                checks.append(binding.model_dump())
            return await run_checks(*items, **options)
        monkeypatch.setattr(workflow, "_checks", observed)
        return workflow
    monkeypatch.setattr(test_workflow, "engine", configured)
    with pytest.raises(AA2Error):
        await original.test_real_final_review_repair_reexecutes_checks_and_waits_for_new_acceptance(tmp_path, monkeypatch, None)
    assert state.get("injected")
    workflow, ref = state["workflow"], state["ref"]
    data = workflow.store.get(ref.run, "workspace-candidate/" + ref.id)
    assert not data.get("acceptance") and not data.get("commit") and checks == []
    assert workflow.store.get(ref.run, "readme") is None and workflow.store.get(ref.run, "verify/candidate") is None
    assert workflow.store.get(ref.run, "rounds/T1")["round"] == 2
    assert workflow.agent.implementations == 2 and workflow.agent.readmes == 1
    if damage == "readme_write":
        assert Path(ref.source, "README.md").read_text() == "Unscoped author replacement\n"
    elif damage == "readme_delete":
        assert not Path(ref.source, "README.md").exists()
    elif damage == "readme_mode":
        assert Path(ref.source, "README.md").stat().st_mode & 0o777 == 0o755
    elif damage == "same_bytes_directory":
        assert state["retained"].is_dir()
        assert Path(ref.source, "README.md").read_bytes() == (state["retained"] / "README.md").read_bytes()


async def test_joint_unknown_check_reservation_never_replays_commands(tmp_path, monkeypatch):
    create = test_workflow.engine
    state, dispatched = {}, []
    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        state["workflow"] = workflow
        workflow.sandbox = SandboxRunner(workflow.store.root)
        workflow.verifier.sandbox = workflow.sandbox
        workflow.authoring.agent.sandbox = workflow.sandbox
        checkpoint = workflow.store.checkpoint
        def reserved(rid, key, value):
            checkpoint(rid, key, value)
            if key.startswith("candidate-verification/") and value.get("status") == "started":
                ref = CandidateRef.model_validate(value["binding"]["candidate"])
                if workflow.authoring.candidates.record(ref)["spec"]["purpose"] == "final_task_repair":
                    state.update(ref=ref, key=key, reservation=value)
                    raise asyncio.CancelledError("No complete candidate or inner check batch")
        monkeypatch.setattr(workflow.store, "checkpoint", reserved)
        check = workflow.verifier._check
        async def actual(*items, **options):
            binding = current_execution()
            if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "final_task_repair":
                dispatched.append(binding.candidate.id)
            return await check(*items, **options)
        monkeypatch.setattr(workflow.verifier, "_check", actual)
        return workflow
    monkeypatch.setattr(test_workflow, "engine", configured)
    with pytest.raises(asyncio.CancelledError):
        await original.test_real_final_review_repair_reexecutes_checks_and_waits_for_new_acceptance(tmp_path, monkeypatch, None)
    workflow, ref = state["workflow"], state["ref"]
    active = workflow.store.get(ref.run, "recovery/active")
    with pytest.raises(AA2Error):
        await workflow.start(run_id=ref.run)
    assert workflow.store.get(ref.run, state["key"]) == state["reservation"] and dispatched == []
    assert workflow.store.get(ref.run, "recovery/active") == active
    assert workflow.agent.implementations == 2 and workflow.store.get(ref.run, "rounds/T1")["round"] == 2
    assert workflow.store.get(ref.run, "readme") is None and workflow.store.get(ref.run, "verify/candidate") is None
