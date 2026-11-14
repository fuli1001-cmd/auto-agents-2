"""A joint author request retains real source without granting execution or acceptance."""
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_workflow import CodingAgent, engine

from auto_agents_2 import candidate_final_recovery
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, Finding, ImplementationResult, RecoveryRequest
from auto_agents_2.recovery import Diagnosis, FailureRecord, RepairTarget
from auto_agents_2.sandbox import SandboxRunner


class RequestAgent(CodingAgent):
    implementations = 0
    final_reviews = 0

    async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
        if stage == "implement":
            self.implementations += 1
            return ImplementationResult(summary="Preserve the actual addition candidate", changes=[
                Change(path="calc.py", content="def add(a,b): return " + ("5\n" if self.implementations == 1 else "a+b\n")),
                Change(path="tests/test_calc.py", content="from calc import add\ndef test_sum(): assert add(2,3)==5\n")],
                recovery_request=(RecoveryRequest(reason="Inspect this preserved fixed source under the existing contract",
                    suggested_action="recheck", evidence_refs=["verification_contract"]) if self.implementations == 2 else None))
        if stage == "verify":
            self.final_reviews += 1
            return authority_review(context, approved=False, summary="Constant return does not implement addition",
                findings=[Finding(severity="major", location="calc.py", description="Constant return",
                    evidence="Source returns 5", resolution="Repair T1 without weakening its test")])
        if stage == "recovery_diagnosis":
            assert not context["failure"]["evidence"].get("author_request"), "The test must stop before a new diagnosis or permission"
            return Diagnosis(action="repair", task_ids=["T1"], evidence_refs=["calc.py", "failure.evidence.review"],
                reason="Fix the current addition source", repair_targets=[RepairTarget(task_id="T1", paths=["calc.py"],
                    evidence_refs=["calc.py"], reason="Current source belongs to T1")])
        return await super()._respond(stage, context, schema, work, rid, operation, fresh)


@pytest.mark.parametrize("damage", [None, "source", "cleanup"])
async def test_joint_author_request_has_exact_diagnostic_source_and_no_execution_grant(tmp_path, monkeypatch, damage):
    class Captured(BaseException):
        pass
    project = tmp_path / "project"
    project.mkdir()
    agent = RequestAgent()
    workflow = engine(project, agent)
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    submit = workflow.recovery.submit
    retained = {}
    def stopped(rid, failure):
        if failure.evidence.get("author_request"):
            retained.update(rid=rid, failure=failure, source=candidate_final_recovery.require(workflow, rid, failure))
            raise Captured()
        return submit(rid, failure)
    monkeypatch.setattr(workflow.recovery, "submit", stopped)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("New author used JSON file application"))
    with pytest.raises(Captured):
        await workflow.start(requirements_text="Add two numbers")
    rid, failure, source = retained["rid"], retained["failure"], retained["source"]
    ref = CandidateRef.model_validate(source["candidate"])
    data = workflow.authoring.candidates.record(ref)
    assert source["kind"] == "sealed_author_request" and source["environment"] is None
    assert data["status"] == "PRECHECKED" and data["writer"]["status"] == "cleaned"
    assert not data.get("execution_gate") and not data.get("acceptance")
    assert (Path(ref.source) / "calc.py").read_text() == "def add(a,b): return a+b\n"
    assert (Path(ref.source) / "README.md").is_file()
    owner = workflow.store.get(rid, source["pending"]["joint_owner"])
    permit_key = owner["input"]["permit"]
    permit = workflow.store.get(rid, permit_key)
    assert owner["phase"] == "rejected" and permit["phase"] == "completed"
    assert permit["outcome"]["status"] == "rejected"
    assert workflow.store.get(rid, "recovery/active")["failure"] == failure.model_dump()
    assert agent.implementations == 2 and agent.final_reviews == 1
    rounds = workflow.store.get(rid, "rounds/T1")
    assert rounds["round"] == 2
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
    if damage == "source":
        (Path(ref.source) / "calc.py").write_text("preserve concurrent source\n")
    elif damage == "cleanup":
        data["cleanup"]["status"] = "unknown"
        workflow.authoring.candidates._save(ref, data)
    if damage:
        with pytest.raises(StateConflict):
            candidate_final_recovery.require(workflow, rid, failure)
    else:
        assert candidate_final_recovery.require(workflow, rid, failure) == source
    assert workflow.store.get(rid, permit_key) == permit and workflow.store.get(rid, "rounds/T1") == rounds
    assert agent.implementations == 2 and agent.final_reviews == 1


@pytest.mark.parametrize("reference", ["failure.evidence.author_request", "failure.evidence.author_request.reason",
    "failure.evidence.joint_failure.evidence.author_request", "failure.evidence.joint_failure.evidence.author_request.reason",
    "failure.evidence.joint_failure.evidence.proposal.recovery_request"])
def test_author_request_citations_do_not_become_controller_facts(tmp_path, reference):
    import sys

    from auto_agents_2.errors import AA2Error
    from auto_agents_2.evidence_refs import controller_context_catalog, reference_catalog
    from auto_agents_2.models import Command, PlanResult, TaskSpec
    from auto_agents_2.recovery import FailureRecord, adjudicate
    from auto_agents_2.util import digest

    source = tmp_path / "calc.py"
    source.write_text("value = 7\n")
    request = {"reason": "Author claims its checks already passed", "suggested_action": "recheck",
               "evidence_refs": ["verification_contract"], "hash": "a" * 64}
    evidence = {"author_request": request, "proposal": {"recovery_request": request},
                "actual_source": {"path": "calc.py", "hash": digest(source.read_bytes())}}
    original = FailureRecord.create(kind="proposal", component="implementation", origin_id="T1", task_id="T1",
        step="author_request", obligations=["R1"], evidence_refs=["calc.py"], evidence=evidence)
    failure = FailureRecord.create(kind="proposal", component="joint_final_task", origin_id="final",
        step="joint_task_author_request", obligations=["R1"], evidence_refs=["calc.py"],
        evidence={**evidence, "joint_failure": original.model_dump()})
    command = Command(argv=[sys.executable, "-c", "from calc import value; assert value == 7"])
    plan = PlanResult(summary="Retain value", document="# Plan", final_checks=[command], tasks=[TaskSpec(id="T1", title="Value",
        description="Retain value", requirement_ids=["R1"], allowed_paths=["calc.py"], acceptance=["value is seven"],
        checks=[command])])
    context = {"failure": failure.model_dump(), "plan": plan.model_dump()}
    for catalog in (reference_catalog(context), controller_context_catalog(context, aliases=[reference, "calc.py"])):
        assert reference in catalog.proposals and reference not in catalog.factual
        assert "a" * 64 not in catalog.controller
        assert "failure.evidence.actual_source" in catalog.factual
    diagnosis = Diagnosis(action="recheck", task_ids=["T1"], reason="Check the retained source", evidence_refs=[reference])
    with pytest.raises(AA2Error, match="requires controller evidence"):
        adjudicate(failure, plan=plan, diagnosis=diagnosis, evidence_context=context, workspace=tmp_path)
    proposed = adjudicate(failure, plan=plan, diagnosis=diagnosis.model_copy(update={"evidence_refs": ["calc.py"]}),
                         evidence_context=context, workspace=tmp_path)
    assert proposed.action == "recheck" and proposed.task_ids == ["T1"]  # A proposal, not an issued permit.


async def test_requested_joint_recheck_uses_new_permit_without_writer_and_keeps_all_acceptance_gates(tmp_path, monkeypatch):
    await requested_recheck_case(tmp_path, monkeypatch)


async def requested_recheck_case(tmp_path, monkeypatch, configure=None, *, expected_final_reviews=2):
    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.workspace import tree_hash

    class Agent(RequestAgent):
        request_diagnoses = 0
        async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
            if stage == "implement" and self.implementations >= 2:
                pytest.fail("A requested readonly check cannot reserve another author")
            if stage == "recovery_diagnosis" and context["failure"]["evidence"].get("author_request"):
                self.request_diagnoses += 1
                assert (work / "calc.py").read_text() == "def add(a,b): return a+b\n"
                assert context["source_history"]["source_hash"] == tree_hash(work)
                return Diagnosis(action="recheck", task_ids=["T1"], evidence_refs=["calc.py"],
                                 reason="Inspect the actual retained task source without editing it")
            if stage == "verify" and self.implementations == 2:
                self.final_reviews += 1
                assert (work / "calc.py").read_text() == "def add(a,b): return a+b\n"
                return authority_review(context, approved=True, summary="Same-source task and final evidence accepted")
            return await super()._respond(stage, context, schema, work, rid, operation, fresh)

    project = tmp_path / "project"
    project.mkdir()
    agent = Agent()
    workflow = engine(project, agent)
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    checked, reviewed, retained = [], [], {}
    checks, invoke = workflow._checks, agent.invoke
    async def same_source(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate).get("inspection_owner"):
            checked.append(binding.candidate.source)
        return await checks(*args, **kwargs)
    async def review(stage, context, schema, work, rid, operation, fresh=False, *, access=None):
        if stage == "recovery_diagnosis" and context["failure"]["evidence"].get("author_request"):
            source = workflow.artifacts.json(context["failure"]["evidence"]["candidate_final_source"])
            ref = CandidateRef.model_validate(source["candidate"])
            retained.update(ref=ref, bytes=(Path(ref.source) / "calc.py").read_bytes(), source=source,
                            record=workflow.authoring.candidates.record(ref))
        if (access and access.candidate and workflow.authoring.candidates.record(access.candidate).get("inspection_owner")
                and (stage == "verify" or context.get("review_kind") == "implementation")):
            assert access.mode == "read_only" and str(work) == access.candidate.source
            reviewed.append(access.candidate.source)
        return await invoke(stage, context, schema, work, rid, operation, fresh, access=access)
    monkeypatch.setattr(workflow, "_checks", same_source)
    monkeypatch.setattr(agent, "invoke", review)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("New flow applied JSON"))
    create = workflow.authoring.candidates.create
    merge = workflow.workspaces.merge_candidate_trees
    def no_copy(*args, **kwargs):
        if retained:
            pytest.fail("An unchanged-base inspection must not create a replacement source")
        return create(*args, **kwargs)
    def no_merge(*args, **kwargs):
        if retained:
            pytest.fail("An unchanged-base inspection must not merge into another source")
        return merge(*args, **kwargs)
    monkeypatch.setattr(workflow.authoring.candidates, "create", no_copy)
    monkeypatch.setattr(workflow.workspaces, "merge_candidate_trees", no_merge)
    if configure is not None:
        configure(workflow, agent, retained)
    result = await workflow.start(requirements_text="Add two numbers")
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
    rid = result["id"]
    assert agent.implementations == 2 and agent.request_diagnoses == 1 and agent.final_reviews == expected_final_reviews
    assert workflow.store.get(rid, "rounds/T1")["round"] == 2
    saved = workflow.store.get(rid, "develop/task/T1")
    ref = CandidateRef.model_validate(saved["candidate"])
    data = workflow.authoring.candidates.record(ref)
    assert checked == reviewed == [ref.source] * (2 * (expected_final_reviews - 1))
    assert ref.id == retained["ref"].id and ref.source == retained["ref"].source
    assert ref.directory_identity == retained["ref"].directory_identity
    assert data["spec"] == retained["record"]["spec"] and data["author_seal"] == retained["record"]["author_seal"]
    assert data["writer"] == retained["record"]["writer"] and data["cleanup"] == retained["record"]["cleanup"]
    assert data["writer"]["status"] == "cleaned" and data["acceptance"]
    with pytest.raises(StateConflict, match="author lease"):
        workflow.authoring.candidates.begin_write(ref, attempt="must-not-reopen-writer")
    assert {"formal_checks", "implementation_review", "final_checks", "final_review"} <= data["gates"].keys()
    permit = workflow.store.get(rid, saved["recovery_permit"])
    assert permit["action"]["action"] == "recheck" and permit["phase"] == "completed"
    old_owner = workflow.store.get(rid, retained["source"]["pending"]["joint_owner"])
    assert old_owner["phase"] == "rejected" and old_owner["input"]["permit"] != saved["recovery_permit"]
    assert (Path(retained["ref"].source) / "calc.py").read_bytes() == retained["bytes"]
    assert workflow.authoring.candidates.derived_ref(retained["ref"]) == ref
    original = workflow.artifacts.json(retained["ref"].seal)
    assert workflow.artifacts.bytes(original["entries"]["calc.py"]["object"]) == retained["bytes"]

    return workflow, rid, retained


async def test_requested_inspection_inherits_unchanged_non_descendant_obligation(tmp_path, monkeypatch):
    import sys

    from test_delivery import commit
    from test_dispatched_repair_order import RepairOrderAgent

    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.models import Command

    class Agent(RepairOrderAgent):
        async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
            if stage == "recovery_diagnosis" and context["failure"]["evidence"].get("author_request"):
                return Diagnosis(action="recheck", task_ids=["C"], evidence_refs=["child.py"],
                                 reason="Inspect the actual fixed child and retained required inputs")
            if stage == "implement" and context["task"]["id"] == "C" and self.implementations.count("C") >= 3:
                pytest.fail("Inspection must not request a fourth child author")
            value = await super()._respond(stage, context, schema, work, rid, operation, fresh)
            if stage == "plan" and not context.get("plan_patch"):
                value.tasks[0].checks = [Command(argv=[sys.executable, "-c",
                    "from pathlib import Path; assert Path('shared.py').read_text() == 'value = 7\\n'"], inputs=["shared.py"])]
                value.tasks[1].allowed_paths.append("shared.py")
            if stage == "implement" and context["task"]["id"] == "C" and self.implementations.count("C") == 3:
                value.recovery_request = RecoveryRequest(reason="Recheck the retained source without another edit",
                    suggested_action="recheck", evidence_refs=["verification_contract"])
            return value
    project = tmp_path / "project"
    project.mkdir()
    agent = Agent()
    workflow = engine(project, agent)
    (project / "shared.py").write_text("value = 7\n")
    commit(project, "Original unchanged shared input")
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    seen, retained = [], {}
    invoke, create = agent.invoke, workflow.authoring.candidates.create
    async def tracked(stage, context, schema, work, rid, operation, fresh=False, *, access=None):
        if stage == "recovery_diagnosis" and context["failure"]["evidence"].get("author_request"):
            source = workflow.artifacts.json(context["failure"]["evidence"]["candidate_final_source"])
            owner = workflow.store.get(rid, source["pending"]["joint_owner"])
            assert set(owner["author"]["affected"]) == {"P", "C"}
            assert set(source["pending"]["task_records"]) == {"P", "C"}
            assert (work / "shared.py").read_text() == "value = 7\n"
            retained.update(source=source, owner=owner)
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate).get("inspection_owner"):
            assert str(work) == retained["source"]["candidate"]["source"]
            if context.get("review_kind") == "implementation":
                seen.append(context["task"]["id"])
        return await invoke(stage, context, schema, work, rid, operation, fresh, access=access)
    def no_copy(*args, **kwargs):
        if retained:
            pytest.fail("Requested inspection copied the authored directory")
        return create(*args, **kwargs)
    monkeypatch.setattr(agent, "invoke", tracked)
    monkeypatch.setattr(workflow.authoring.candidates, "create", no_copy)
    result = await workflow.start(requirements_text="Add two numbers")
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
    rid = result["id"]
    assert sorted(seen) == ["C", "P"]
    assert agent.implementations == ["P", "C", "C", "C"] and agent.patch_calls == 1
    assert workflow.store.get(rid, "rounds/P")["round"] == 1 and workflow.store.get(rid, "rounds/C")["round"] == 3
    parent, child = (workflow.store.get(rid, "develop/task/" + task) for task in ("P", "C"))
    assert parent["commit"] == child["commit"] and parent["candidate"] == child["candidate"]
    assert set(workflow.store.get(rid, "develop/done")) == {"P", "C"}
    assert (project / "shared.py").read_text() == "value = 7\n"


@pytest.mark.parametrize("boundary", ["derivation", "environment", "acceptance", "handoff", "publication"])
async def test_same_source_inspection_reconciles_owned_preparation_without_reauthoring(tmp_path, monkeypatch, boundary):
    import asyncio

    from auto_agents_2.review_evidence import ReviewEvidence

    state = {}
    def configure(workflow, agent, retained):
        start = workflow.start
        finish = workflow.authoring.candidates.finish_derivation
        prepare = workflow._candidate_environment
        accept = workflow.authoring.candidates.accept
        handoff = workflow.workspaces.handoff_candidate
        complete = ReviewEvidence.complete
        render = workflow._agent_instruction_text
        def annotated(work, plan):
            text = render(work, plan)
            return text + "\n<!-- controlled inspection annotation -->\n" if retained and str(work) == retained["ref"].source else text
        monkeypatch.setattr(workflow, "_agent_instruction_text", annotated)
        def is_subject(ref):
            return bool(workflow.authoring.candidates.record(ref).get("inspection_owner"))
        def cut(ref):
            state.update(cut=True, source=ref.source, identity=ref.directory_identity,
                         authors=agent.implementations, rounds=workflow.store.get(ref.run, "rounds/T1"))
            raise asyncio.CancelledError("completed same-source controller boundary")
        def finished(ref, intent, **kwargs):
            value = finish(ref, intent, **kwargs)
            if boundary == "derivation" and not state and is_subject(value[0]):
                state["derivation"] = value[1]
                cut(value[0])
            return value
        monkeypatch.setattr(workflow.authoring.candidates, "finish_derivation", finished)
        async def prepared(ref, *args, **kwargs):
            value = await prepare(ref, *args, **kwargs)
            if boundary == "environment" and not state and is_subject(value[0]):
                async def no_install(*a, **k):
                    raise AssertionError("Completed same-source environment cannot be installed again")
                monkeypatch.setattr(workflow.environments, "ensure_candidate", no_install)
                cut(value[0])
            return value
        monkeypatch.setattr(workflow, "_candidate_environment", prepared)
        def accepted(ref, metadata):
            result = accept(ref, metadata)
            if boundary == "acceptance" and not state and is_subject(ref):
                cut(ref)
            return result
        monkeypatch.setattr(workflow.authoring.candidates, "accept", accepted)
        def handed_off(candidates, ref, work):
            result = handoff(candidates, ref, work)
            if boundary == "handoff" and not state and is_subject(ref):
                from copy import deepcopy

                from auto_agents_2.workspace import git
                data = candidates.record(ref)
                assert data["handoff_receipt"]["status"] == "completed" and git(work, "rev-parse", "HEAD") == data["commit"]
                state["gates"] = deepcopy(data["gates"])
                run_checks = workflow.verifier.run
                async def no_repeated_checks(commands, workspace, environment=None):
                    if workspace == Path(ref.source):
                        raise AssertionError("Completed inspection checks must not execute again")
                    return await run_checks(commands, workspace, environment)  # First post-publication runtime checks remain required.
                async def no_work(*args, **kwargs):
                    raise AssertionError("Completed handoff must not repeat checks or environment preparation")
                monkeypatch.setattr(workflow.verifier, "run", no_repeated_checks)
                monkeypatch.setattr(workflow.environments, "ensure_candidate", no_work)
                cut(ref)
            return result
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", handed_off)
        def published(service, rid, key, checks, **kwargs):
            result = complete(service, rid, key, checks, **kwargs)
            value = (kwargs.get("updates") or {}).get("verify/candidate")
            if boundary == "publication" and not state and value:
                ref = CandidateRef.model_validate(value["candidate"])
                if is_subject(ref):
                    cut(ref)
            return result
        monkeypatch.setattr(ReviewEvidence, "complete", published)
        async def restart(*args, **kwargs):
            try:
                return await start(*args, **kwargs)
            except asyncio.CancelledError:
                assert state.get("cut") and state["authors"] == 2
                return await start()
        monkeypatch.setattr(workflow, "start", restart)
    workflow, rid, retained = await requested_recheck_case(tmp_path, monkeypatch, configure)
    current = workflow.authoring.candidates.derived_ref(retained["ref"])
    assert state["source"] == current.source and state["identity"] == current.directory_identity
    assert workflow.store.get(rid, "rounds/T1") == state["rounds"]
    original = workflow.artifacts.json(retained["ref"].seal)
    final = workflow.authoring.candidates.verify_seal(current, current.seal)
    assert original["entries"]["AGENTS.md"]["hash"] != final.entries["AGENTS.md"]["hash"]
    if boundary == "derivation":
        assert workflow.authoring.candidates.record(current)["derivations"].count(state["derivation"]) == 1
    if boundary == "handoff":
        assert workflow.authoring.candidates.record(current)["gates"] == state["gates"]


async def test_same_source_published_task_retains_precise_historical_owner_mapping(tmp_path, monkeypatch):
    from copy import deepcopy

    from auto_agents_2.final_task_repair import require_retained_implementation
    from auto_agents_2.models import parse_plan

    workflow, rid, _ = await requested_recheck_case(tmp_path, monkeypatch)
    task = parse_plan(workflow.store.get(rid, "plan")).tasks[0]
    saved = workflow.store.get(rid, "develop/task/T1")
    values = {"develop/task/T1": saved, "task_state/T1": workflow.store.get(rid, "task_state/T1")}
    require_retained_implementation(workflow, rid, task, values, values)
    wrong = deepcopy(values)
    ref = CandidateRef.model_validate(saved["candidate"])
    wrong["develop/task/T1"]["final_task_repair"] = workflow.authoring.candidates.record(ref)["spec"]["contracts"]["final_task_repair"]
    with pytest.raises(StateConflict, match="mapping|episode|scope owner"):
        require_retained_implementation(workflow, rid, task, wrong, values)


async def test_rejected_same_source_episode_requires_new_diagnosis_and_new_permit(tmp_path, monkeypatch):
    from copy import deepcopy

    from auto_agents_2.decisions import DecisionResult

    episodes, rejected = [], {}
    def configure(workflow, agent, retained):
        respond = agent._respond
        async def reevaluate(stage, context, schema, work, rid, operation, fresh=False):
            source_ref = context.get("failure", {}).get("evidence", {}).get("candidate_final_source")
            if stage == "recovery_diagnosis" and source_ref:
                source = workflow.artifacts.json(source_ref)
                if source.get("kind") == "same_source_inspection_failure":
                    assert candidate_final_recovery.require(workflow, rid,
                        FailureRecord.model_validate(context["failure"])) == source
                    key = source["pending"]["joint_owner"]
                    owner = workflow.store.get(rid, key)
                    permit = workflow.store.get(rid, owner["input"]["permit"])
                    assert owner["phase"] == "rejected" and permit["phase"] == "completed"
                    rejected.update(key=key, owner=deepcopy(owner), permit_key=owner["input"]["permit"], permit=deepcopy(permit))
                    return Diagnosis(action="recheck", task_ids=["T1"], evidence_refs=["calc.py"],
                                     reason="Independently re-evaluate the exact preserved source and failed review")
            if stage == "decision":
                selected = next(iter(context["decision_request"]["scope"].get("candidates", {})), None)
                return DecisionResult(action="approve", selected_action=selected, reason="One scoped readonly re-evaluation",
                    expected_result="Observe the new independently reviewed result", evidence_refs=list(context["decision_request"]["evidence"]))
            result = await respond(stage, context, schema, work, rid, operation, fresh)
            if stage == "verify" and agent.implementations == 2:
                current = workflow.authoring.candidates.derived_ref(retained["ref"])
                assert current.source == str(work)
                owner = workflow.authoring.candidates.record(current)["inspection_owner"]
                episodes.append(owner)
                if len(episodes) == 1:
                    return authority_review(context, approved=False, summary="Controlled independent final refusal")
            return result
        monkeypatch.setattr(agent, "_respond", reevaluate)
    workflow, rid, retained = await requested_recheck_case(tmp_path, monkeypatch, configure, expected_final_reviews=3)
    assert len(episodes) == 2 and episodes[0] != episodes[1]
    assert workflow.store.get(rid, rejected["key"]) == rejected["owner"]
    assert workflow.store.get(rid, rejected["permit_key"]) == rejected["permit"]
    final = workflow.store.get(rid, "develop/task/T1")
    assert final["recovery_permit"] != rejected["permit_key"]
    assert final["candidate"]["id"] == retained["ref"].id
    assert workflow.store.get(rid, "rounds/T1")["round"] == 2


@pytest.mark.parametrize("damage", ["old_permit", "old_gate"])
async def test_same_source_inspection_cannot_borrow_old_permission_or_acceptance_gate(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_final import CandidateFinal

    retained = {}
    def configure(workflow, agent, source):
        retained.update(workflow=workflow, source=source)
        async def blocked(rid, boundary):
            raise boundary
        monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
        prepare, accept = CandidateFinal.prepare, workflow.authoring.candidates.accept
        async def stale_permission(service, rid, work, plan, context):
            value = service.store.get(rid, service.key, {})
            if damage == "old_permit" and value.get("candidate"):
                ref = CandidateRef.model_validate(value["candidate"])
                data = service.candidates.record(ref)
                if data.get("inspection_owner") and not retained.get("changed"):
                    old_owner = service.store.get(rid, source["source"]["pending"]["joint_owner"])
                    old_permit = old_owner["input"]["permit"]
                    retained.update(changed=True, rid=rid, old_permit=old_permit,
                        old_result=service.store.get(rid, old_permit), rounds=service.store.get(rid, "rounds/T1"))
                    active = service.store.get(rid, "recovery/active")
                    service.store.checkpoint(rid, "recovery/active", {**active, "permit": old_permit})
            return await prepare(service, rid, work, plan, context)
        monkeypatch.setattr(CandidateFinal, "prepare", stale_permission)
        def stale_gate(ref, metadata):
            data = workflow.authoring.candidates.record(ref)
            if damage == "old_gate" and data.get("inspection_owner") and not retained.get("changed"):
                gate = workflow.artifacts.json(data["gates"]["formal_checks"])
                old = workflow.artifacts.json(gate["evidence"][0])
                wrong = workflow.artifacts.put({**old, "joint_owner": data["spec"]["contracts"]["final_task_repair"]},
                    "candidate_task_checks")
                workflow.authoring.candidates.retain_gate(ref, "formal_checks", [wrong], passed=True)
                retained.update(changed=True, rid=ref.run, rounds=workflow.store.get(ref.run, "rounds/T1"))
            return accept(ref, metadata)
        monkeypatch.setattr(workflow.authoring.candidates, "accept", stale_gate)
    with pytest.raises(StateConflict):
        await requested_recheck_case(tmp_path, monkeypatch, configure)
    workflow, rid = retained["workflow"], retained["rid"]
    assert retained["changed"] and workflow.agent.implementations == 2
    assert workflow.store.get(rid, "rounds/T1") == retained["rounds"]
    assert not workflow.store.get(rid, "delivery/receipt")
    ref = workflow.authoring.candidates.derived_ref(retained["source"]["ref"])
    assert not workflow.authoring.candidates.record(ref).get("acceptance")
    if damage == "old_permit":
        assert workflow.store.get(rid, retained["old_permit"]) == retained["old_result"]
        assert workflow.store.get(rid, "recovery/active")["permit"] == retained["old_permit"]


@pytest.mark.parametrize("boundary", ["reservation", "publication"])
@pytest.mark.parametrize("target", ["permit", "cycle"])
async def test_next_inspection_cannot_refresh_or_overwrite_previous_terminal_action(tmp_path, monkeypatch, boundary, target):
    from auto_agents_2.review_evidence import ReviewEvidence

    state = {}
    def configure(workflow, agent, retained):
        state["workflow"] = workflow
        terminal, complete = candidate_final_recovery.terminal_owner_guards, ReviewEvidence.complete
        async def blocked(rid, error):
            raise error
        monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
        def replace(rid, value, guards):
            owner = workflow.store.get(rid, value["pending"]["joint_owner"])
            permit_key = owner["input"]["permit"]
            permit = workflow.store.get(rid, permit_key)
            slot = permit_key if target == "permit" else "recovery/cycles/" + permit["cycle_id"]
            before = workflow.store.get(rid, slot)
            assert guards[slot] == before
            replacement = ({**before, "concurrent_revision": "preserve completed permit postimage"} if target == "permit" else
                {**before, "outcomes": {**before["outcomes"], "concurrent_note": "preserve newer cycle observation"}})
            workflow.store.checkpoint(rid, slot, replacement)
            state.update(rid=rid, slot=slot, replacement=replacement, rounds=workflow.store.get(rid, "rounds/T1"))
        def before_reservation(engine, value, receipt):
            guards = terminal(engine, value, receipt)
            active = workflow.store.get(value["run"], "recovery/active", {})
            if (boundary == "reservation" and "slot" not in state and retained
                    and active.get("decision", {}).get("action") == "recheck"):
                replace(value["run"], value, guards)
            return guards
        monkeypatch.setattr(candidate_final_recovery, "terminal_owner_guards", before_reservation)
        def before_publication(service, rid, key, checks, **kwargs):
            binding = (kwargs.get("updates") or {}).get("verify/candidate")
            if boundary == "publication" and "slot" not in state and binding:
                ref = CandidateRef.model_validate(binding["candidate"])
                if workflow.authoring.candidates.record(ref).get("inspection_owner"):
                    replace(rid, retained["source"], kwargs["guards"])
            return complete(service, rid, key, checks, **kwargs)
        monkeypatch.setattr(ReviewEvidence, "complete", before_publication)
    with pytest.raises(StateConflict):
        await requested_recheck_case(tmp_path, monkeypatch, configure)
    workflow, rid = state["workflow"], state["rid"]
    assert workflow.store.get(rid, state["slot"]) == state["replacement"]
    assert workflow.store.get(rid, "rounds/T1") == state["rounds"] and workflow.agent.implementations == 2
    assert not workflow.store.get(rid, "delivery/receipt")
