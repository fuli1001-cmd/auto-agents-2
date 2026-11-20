"""Real delivery merge inputs; the frozen primitive enables no owner dispatch."""
import asyncio
import copy
import json
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_delivery import commit, fixture
from test_reintegration_architecture_binding import ARCHITECTURE, ORIGINAL, ArchitectureAdvancingAgent
from test_workflow import engine

from auto_agents_2.candidate_delivery import CandidateDelivery
from auto_agents_2.delivery_design_reentry import (
    DeliveryDesignReentry,
    DesignReassessmentReview,
    DesignSubmission,
)
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.util import digest


async def frozen_merge(tmp_path, monkeypatch, *, preflight=None, legacy_admission=False, retained_task=False, two_tasks=False, final_command_failure=False):
    project, request = fixture(tmp_path)
    agent = ArchitectureAdvancingAgent(project, False)
    if two_tasks:
        import sys

        from auto_agents_2.models import Change, Command, ImplementationResult, TaskSpec
        respond = agent._respond
        async def independent_tasks(stage, context, schema, *args, **kwargs):
            if final_command_failure and context.get("review_kind") == "recovery_diagnosis" and not observed.get("key"):
                pytest.fail("Unexpected bootstrap recovery diagnosis before the frozen delivery owner")
            if stage == "implement" and context["task"]["id"] == "T2":
                agent.calls.append((stage, kwargs.get("fresh", False)))
                proposal = ImplementationResult(summary="Independent addition usage example", changes=[
                    Change(path="usage.txt", content="2 + 3 = 5\n"),
                    Change(path="tests/test_usage.py", content="from pathlib import Path\n\ndef test_usage():\n    assert Path('usage.txt').read_text() == '2 + 3 = 5\\n'\n")])
                agent.returned_implementation_proposal = proposal.model_dump()
                return proposal
            result = await respond(stage, context, schema, *args, **kwargs)
            if stage == "plan" and not context.get("plan_patch"):
                first = result.tasks[0].model_copy(update={"allowed_paths": ["calc.py", "tests/test_calc.py"]})
                second = TaskSpec(id="T2", title="Usage example", description="Document the addition acceptance example",
                    requirement_ids=["R1"], allowed_paths=["usage.txt", "tests/test_usage.py"], acceptance=["Documented 2 + 3 = 5"],
                    checks=[Command(argv=[sys.executable, "-m", "pytest", "-q", "tests/test_usage.py"], expected_tests=1,
                                    inputs=["usage.txt", "tests/test_usage.py"])])
                final_checks = result.final_checks
                if final_command_failure:
                    # A real pure command is proposed and reviewed in the initial
                    # plan. Existing pytest assertions remain in the contract.
                    final_checks = [*final_checks, Command(argv=[sys.executable, "-c",
                        "from pathlib import Path; import sys; p=Path('AGENTS.md'); "
                        "body=p.read_text() if p.exists() else ''; "
                        "print('synthetic approved instruction sentinel check'); "
                        "sys.exit(7 if '<!-- AA2_FINAL_FAILURE_FIXTURE -->' in body.splitlines() else 0)"], inputs=["AGENTS.md"])]
                return result.model_copy(update={"tasks": [first, second], "final_checks": final_checks})
            return result
        monkeypatch.setattr(agent, "_respond", independent_tasks)
    workflow = engine(project, agent)
    Path(project, ARCHITECTURE).parent.mkdir(parents=True)
    Path(project, ARCHITECTURE).write_text(ORIGINAL)
    commit(project, "Original architecture fixture")
    observed = {}
    def before_strict_gate(delivery, parent, ref):
        rid = ref.run
        journal = workflow.store.get(rid, "delivery/journal")
        pending_key = "candidate/delivery-recheck/" + digest([journal["candidate_binding"], journal["incoming"]])
        pending = workflow.store.get(rid, pending_key)
        owner = DeliveryDesignReentry(workflow)
        if retained_task:
            # Conservative invalidation before the owner freezes its input.
            # Keep the genuine accepted implementation/review/commit and source;
            # only its current evidence obligation is pending again.
            task_id = workflow.store.get(rid, "plan")["tasks"][0]["id"]
            saved = workflow.store.get(rid, "develop/task/" + task_id)
            state = workflow.store.get(rid, "task_state/" + task_id)
            done = workflow.store.get(rid, "develop/done")
            assert saved["phase"] == "accepted" and saved["commit"] and task_id in done
            assert saved["output_protocol"] == "workspace-files-v1" and state["implementation"] == "accepted"
            from auto_agents_2.candidate_workspace import CandidateRef
            source = CandidateRef.model_validate(saved["candidate"])
            workflow.authoring.candidates.verify_seal(source, source.seal)
            workflow.store.checkpoints(rid, {"develop/done": [name for name in done if name != task_id],
                                           "task_state/" + task_id: {**state, "evidence": "stale"}})
            observed["retained_task"] = {"id": task_id, "saved": saved, "candidate": source,
                                         "rounds": workflow.store.task_origin_state(rid)}
        if preflight:
            pending = preflight(workflow, rid, journal, pending_key, pending)
            with pytest.raises(StateConflict):
                owner.reserve(rid, journal, pending_key, pending)
            key, record = None, None
        else:
            key, record = owner.reserve(rid, journal, pending_key, pending)
        observed.update(rid=rid, key=key, record=record, journal=journal, pending_key=pending_key, pending=pending)
        raise asyncio.CancelledError("Frozen input only; no design owner is enabled")
    monkeypatch.setattr(CandidateDelivery, "require_contract_source", before_strict_gate)
    with pytest.raises(asyncio.CancelledError):
        if legacy_admission:
            rid = workflow.store.admit(str(request), workflow.config.load().model_dump(mode="json"),
                                      original_project=project)["id"]
            base = workflow.workspaces.committed_baseline(rid, "main")
            workflow.store.checkpoint(rid, "baseline", base)
            workflow.store.update(rid, target_branch="main")
            await workflow.start(run_id=rid)
        else:
            await workflow.start(str(request))
    return workflow, agent, observed


@pytest.mark.parametrize("field", ["merge", "parent", "spec", "base"])
async def test_initial_design_input_rejects_pending_unrelated_to_actual_merge(tmp_path, monkeypatch, field):
    changed = {}
    def replace(workflow, rid, journal, key, pending):
        pending = copy.deepcopy(pending)
        if field == "merge":
            pending["merge"]["tree"] = pending["merge"]["incoming_public_tree"]
        elif field == "parent":
            pending["parent"]["id"] = "candidate_other"
        elif field == "spec":
            pending["spec"]["generation"] += 1
        else:
            pending["base"] = journal["candidate"]
        workflow.store.checkpoint(rid, key, pending)
        changed.update(key=key, pending=pending)
        return pending
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch, preflight=replace)
    assert value["record"] is None
    assert workflow.store.get(value["rid"], changed["key"]) == changed["pending"]
    with workflow.store.connect() as db:
        assert not list(workflow.store.checkpoint_rows_db(db, value["rid"], prefix="delivery/design-reentry/"))
    assert workflow.store.get(value["rid"], "delivery/journal") == value["journal"]
    assert not agent.reintegrated_contexts


async def test_design_reentry_freezes_real_merge_once_without_advancing_gates(tmp_path, monkeypatch):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key, record = value["rid"], value["key"], value["record"]
    owner = DeliveryDesignReentry(workflow)
    calls, rounds = list(agent.calls), workflow.store.task_origin_state(rid)
    assert record["phase"] == "frozen"
    assert owner.reserve(rid, value["journal"], value["pending_key"], value["pending"]) == (key, record)
    assert owner.require_current(rid, key) == record
    frozen = workflow.artifacts.json(record["input"])
    old = frozen["old_design_bundle"]["documents"][ARCHITECTURE]
    new = frozen["proposed_design_bundle"]["documents"][ARCHITECTURE]
    assert old["entry"]["hash"] != new["entry"]["hash"]
    assert workflow.artifacts.bytes(old["document"]["object"]) == ORIGINAL.encode()
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert workflow.store.get(rid, "delivery/receipt") is None
    assert workflow.store.task_origin_state(rid) == rounds and agent.calls == calls
    assert not agent.reintegrated_contexts


async def test_reassessment_source_is_closed_exact_merge_without_writer_or_approval(tmp_path, monkeypatch):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    calls, rounds = list(agent.calls), workflow.store.task_origin_state(rid)
    ref = owner.prepare_design_source(rid, key)
    candidates = workflow.authoring.candidates
    data = candidates.record(ref)
    assert data["status"] == "INITIALIZED" and not data.get("writer")
    assert ref.source != value["pending"]["candidate"]["source"]
    assert candidates.verify_seal(ref, ref.seal).author_delta == []
    with pytest.raises(StateConflict, match="author lease"):
        candidates.begin_write(ref, attempt="forbidden")
    candidates.precheck(ref)
    assert owner.prepare_design_source(rid, key) == ref
    assert not candidates.record(ref).get("acceptance")
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert workflow.store.task_origin_state(rid) == rounds and agent.calls == calls


async def test_prepared_readonly_source_cannot_lose_its_type_and_gain_writer(tmp_path, monkeypatch):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch, legacy_admission=True)
    assert workflow.store.get(value["rid"], "skills/policy") is None
    candidates = workflow.authoring.candidates
    create, captured = candidates.create, {}
    def stop_after_create(*args, **kwargs):
        ref = create(*args, **kwargs)
        captured["ref"] = ref
        raise asyncio.CancelledError("Prepared source before initialization receipt")
    monkeypatch.setattr(candidates, "create", stop_after_create)
    with pytest.raises(asyncio.CancelledError):
        DeliveryDesignReentry(workflow).prepare_design_source(value["rid"], value["key"])
    ref = captured["ref"]
    data = candidates.record(ref)
    assert data["status"] == "PREPARED" and not data.get("skill_policy_ref")
    data["spec"].pop("purpose")
    data["spec"]["contracts"] = {}
    workflow.store.checkpoint(ref.run, "workspace-candidate/" + ref.id, data)
    with pytest.raises(StateConflict, match="Read-only design initialization"):
        candidates.begin_write(ref, attempt="forbidden")
    assert candidates.record(ref) == data and not data.get("writer")


@pytest.mark.parametrize("change", ["cursor", "producer", "candidate", "observation", "source"])
async def test_design_source_completion_checks_proposed_owner_before_publication(tmp_path, monkeypatch, change):
    from contextlib import contextmanager

    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    owner = DeliveryDesignReentry(workflow)
    rid, key = value["rid"], value["key"]
    candidates = workflow.authoring.candidates
    record, connect = candidates.record, workflow.store.connect
    state = {}
    def read(ref):
        data = record(ref)
        if data["spec"]["purpose"] == "architecture_reassessment" and data["status"] == "INITIALIZED":
            state.setdefault("ref", ref)
            state["armed"] = True
        return data
    @contextmanager
    def before_begin():
        if state.get("armed") and not state.get("changed"):
            state["changed"] = True
            ref = state["ref"]
            if change == "cursor":
                row = {**workflow.store.get(rid, key), "concurrent": True}
                workflow.store.checkpoint(rid, key, row)
                state.update(name=key, row=row)
            elif change == "producer":
                workflow.store.invalidate(rid, [key + "/input"])
            elif change == "candidate":
                name = "workspace-candidate/" + ref.id
                row = workflow.store.get(rid, name)
                row["concurrent"] = True
                workflow.store.checkpoint(rid, name, row)
                state.update(name=name, row=row)
            elif change == "observation":
                reference = workflow.store.get(rid, "workspace-candidate/" + ref.id)["initialization_observation"]
                file = workflow.artifacts.root / reference["hash"][:2] / reference["hash"]
                file.write_text("Retain corrupt concurrent observation")
                state["file"] = file
            else:
                file = Path(ref.source, ARCHITECTURE)
                file.write_text("Retain corrupt concurrent observation")
                state["file"] = file
        with connect() as db:
            yield db
    monkeypatch.setattr(candidates, "record", read)
    monkeypatch.setattr(workflow.store, "connect", before_begin)
    with pytest.raises((StateConflict, ValueError)):
        owner.prepare_design_source(rid, key)
    assert state.get("changed")
    assert workflow.store.get(rid, key + "/design-source")["phase"] == "creating"
    if "row" in state:
        assert workflow.store.get(rid, state["name"]) == state["row"]
    if "file" in state:
        assert state["file"].read_text() == "Retain corrupt concurrent observation"
    if change == "producer":
        assert workflow.store.get(rid, key + "/input") is None


async def test_design_entry_uses_normal_scoped_rule_permission_once(tmp_path, monkeypatch):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    calls, rounds = list(agent.calls), workflow.store.task_origin_state(rid)
    results = []
    async def run_owner(run, **kwargs):
        assert run == rid
        results.append(await owner.authorize_design(rid, key))
        raise asyncio.CancelledError("Normal design permission reserved; no owner call yet")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results[0] == results[1]
    permission = workflow.store.get(rid, results[0]["design_permission"])
    assert permission["action"]["action"] == "design" and permission["actor"] == "rule"
    assert permission["phase"] == "reserved" and not permission["outcome"]
    assert workflow.store.task_origin_state(rid) == rounds and agent.calls == calls
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("damage", [None, "inline", "missing_artifact", "corrupt_artifact", "access", "identity", "provider"])
async def test_normal_design_role_submits_exact_documents_readonly_and_reuses_response(tmp_path, monkeypatch, damage):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    before_design = workflow.store.get(rid, "design")
    rounds = workflow.store.task_origin_state(rid)
    responses, sources = [], []
    invoke, respond = agent.invoke, agent._respond
    async def checked(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if schema is DesignSubmission:
            assert stage == "design" and access.mode == "read_only" and not access.lease
            assert access.purpose == "architecture_reassessment" and access.candidate.source == str(work)
            sources.append(access.candidate.source)
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
    async def scenario(stage, context, schema, *args, **kwargs):
        if schema is DesignSubmission:
            assert context["current_design"]["candidate"]["source"] == sources[-1]
            assert ARCHITECTURE in context["old_design"]["documents"]
            responses.append(context["input_hash"])
            return DesignSubmission(input_hash=context["input_hash"], disposition="submit_existing",
                                    summary="Submit the exact unchanged interface with its incoming note")
        return await respond(stage, context, schema, *args, **kwargs)
    monkeypatch.setattr(agent, "invoke", checked)
    monkeypatch.setattr(agent, "_respond", scenario)
    results = []
    async def run_owner(run, **kwargs):
        results.append(await owner.submit_design(run, key))
        raise asyncio.CancelledError("Readonly design response saved; independent review is next")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    if damage:
        name = "invocation/" + key + "/design-submission"
        row = workflow.store.get(rid, name)
        if damage == "inline":
            row["result"]["summary"] = "Concurrent replacement summary"
            row["result"]["disposition"] = "requires_revision"
            row["result"]["revision_paths"] = [ARCHITECTURE]
            row["result"]["revision_reason"] = "Another response"
        elif damage in {"missing_artifact", "corrupt_artifact"}:
            artifact = row["artifact"]
            file = workflow.artifacts.root / artifact["hash"][:2] / artifact["hash"]
            if damage == "missing_artifact":
                file.unlink()
            else:
                file.write_text("Preserve corrupted saved response")
        else:
            row[{"access": "workspace_access", "identity": "identity", "provider": "execution_provider"}[damage]] = "another"
        workflow.store.checkpoint(rid, name, row)
        async def refuse(run, error):
            raise error
        monkeypatch.setattr(workflow, "_wait_prerequisite", refuse)
        with pytest.raises(StateConflict):
            await workflow.start(run_id=rid)
        assert workflow.store.get(rid, name) == row
    else:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
        assert results[0] == results[1]
    assert len(responses) == len(sources) == 1
    cursor = owner.require_current(rid, key)
    assert workflow.store.get(rid, cursor["design_permission"])["phase"] == "started"
    assert workflow.store.get(rid, "design") == before_design
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert workflow.store.task_origin_state(rid) == rounds
    assert not workflow.authoring.candidates.record(results[0][0]).get("acceptance")


async def test_design_storage_await_drift_blocks_before_agent_dispatch(tmp_path, monkeypatch):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    boundary, invoke = workflow._storage_boundary, agent.invoke
    state = {}
    async def after_await(run, stage, **kwargs):
        result = await boundary(run, stage, **kwargs)
        if stage == "provider" and not state:
            workflow.store.update(rid, replans=47)
            state["changed"] = True
        return result
    async def no_dispatch(*args, **kwargs):
        if args[2] is DesignSubmission:
            pytest.fail("Drift after storage await must stop before the actual agent")
        return await invoke(*args, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.submit_design(run, key)
    async def refuse(run, error):
        raise error
    monkeypatch.setattr(workflow, "_storage_boundary", after_await)
    monkeypatch.setattr(agent, "invoke", no_dispatch)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    monkeypatch.setattr(workflow, "_wait_prerequisite", refuse)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert state and workflow.store.run(rid)["data"]["replans"] == 47
    assert workflow.store.get(rid, "invocation/" + key + "/design-submission") is None


def transition_review(workflow, context, schema):
    transition = context["delivery_design_transition"]
    changes = []
    for row in transition["changes"]:
        def quote(side):
            doc = row[side]
            return workflow.artifacts.bytes(doc["document"]["object"]).decode() if doc else ""
        changes.append({"change_id": row["id"], "status": "preserved", "previous_quote": quote("before"),
            "current_quote": quote("after"), "reason": "The add(a,b) interface commitment remains; the added delivery note imposes no new product method."})
    base = authority_review(context, summary="The interface commitment and complete architecture remain compatible")
    return schema.model_validate({**base.model_dump(), "transition": {"input_hash": transition["input_hash"],
        "changes": changes, "previous_choices": [], "all_commitments_reviewed": True, "plan_obligations": []}})


@pytest.mark.parametrize("accept", [False, True])
async def test_transition_is_reviewed_by_normal_independent_design_role_before_acceptance(tmp_path, monkeypatch, accept):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    original_design = workflow.store.get(rid, "design")
    original_acceptance = workflow.store.get(rid, "authority/accepted/design")
    respond = agent._respond
    reviewed = []
    async def scenario(stage, context, schema, *args, **kwargs):
        if schema is DesignSubmission:
            return DesignSubmission(input_hash=context["input_hash"], disposition="submit_existing", summary="Retain interface and note")
        if isinstance(schema, type) and issubclass(schema, DesignReassessmentReview):
            assert stage == "review" and context["review_kind"] == "design"
            reviewed.append(context["delivery_design_transition"]["input_hash"])
            return transition_review(workflow, context, schema)
        return await respond(stage, context, schema, *args, **kwargs)
    monkeypatch.setattr(agent, "_respond", scenario)
    results = []
    async def run_owner(run, **kwargs):
        results.append(await owner.accept_design_candidate(run, key) if accept else await owner.review_design(run, key))
        raise asyncio.CancelledError("Independent review saved; controller acceptance is next")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert len(reviewed) == 1 and results[0] == results[1]
    assert results[0][2].approved
    assert workflow.store.get(rid, "design") == original_design
    assert workflow.store.get(rid, "authority/accepted/design") == original_acceptance
    candidate = workflow.authoring.candidates.record(results[0][0])
    if accept:
        assert candidate["acceptance"] == results[0][3]
        receipt = workflow.artifacts.json(candidate["acceptance"])
        assert workflow.artifacts.json(receipt["metadata"]) == results[0][1].model_dump()
        assert receipt["gates"]["design_review"] == candidate["gates"]["design_review"]
    else:
        assert not candidate.get("acceptance")


@pytest.mark.parametrize("authorized", [False, True])
async def test_cursor_cannot_wash_budget_drift_with_coherent_postimages(tmp_path, monkeypatch, authorized):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    if authorized:
        async def reserve(run, **kwargs):
            await owner.authorize_design(run, key)
            raise asyncio.CancelledError("Normal design permission saved")
        monkeypatch.setattr(workflow, "_execute", reserve)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    cursor = workflow.store.get(rid, key)
    forged = copy.deepcopy(cursor)
    original = workflow.artifacts.json(cursor["input"])
    forged.setdefault("postimages", copy.deepcopy(original["guards"]))["run/replans"] = 47
    forged.setdefault("guard_extra", original["guard_extra"])
    workflow.store.update(rid, replans=47)
    workflow.store.checkpoint(rid, key, forged)
    calls = list(agent.calls)
    with pytest.raises(StateConflict):
        owner.require_current(rid, key)
    assert workflow.store.get(rid, key) == forged
    assert workflow.store.run(rid)["data"]["replans"] == 47
    assert agent.calls == calls


async def test_design_permission_input_producer_is_required_inside_issuance_transaction(tmp_path, monkeypatch):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    apply = workflow.store.apply_decision
    calls = list(agent.calls)
    before_rounds = workflow.store.task_origin_state(rid)
    with workflow.store.connect() as db:
        before_permits = dict(workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/permits/"))
        before_cycles = dict(workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/cycles/"))
    def delete_before_begin(*args, **kwargs):
        workflow.store.invalidate(rid, [key + "/input"])
        return apply(*args, **kwargs)
    async def issue(run, **kwargs):
        await owner.authorize_design(run, key)
    async def refuse(run, boundary):
        raise boundary
    monkeypatch.setattr(workflow.store, "apply_decision", delete_before_begin)
    monkeypatch.setattr(workflow, "_execute", issue)
    monkeypatch.setattr(workflow, "_wait_prerequisite", refuse)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    with workflow.store.connect() as db:
        assert dict(workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/permits/")) == before_permits
        assert dict(workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/cycles/")) == before_cycles
    assert workflow.store.get(rid, key + "/input") is None
    assert workflow.store.get(rid, key) == value["record"]
    assert workflow.store.task_origin_state(rid) == before_rounds and agent.calls == calls


@pytest.mark.parametrize("change", ["budget", "answer", "source", "review_artifact", "preimage", "input"])
async def test_frozen_design_reentry_rejects_drift_without_refreshing_input(tmp_path, monkeypatch, change):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key, record = value["rid"], value["key"], value["record"]
    before = list(agent.calls)
    owner = DeliveryDesignReentry(workflow)
    frozen = workflow.artifacts.json(record["input"])
    file = None
    if change == "budget":
        changed = {"round": 71, "stalled": 3}
        workflow.store.checkpoint(rid, "rounds/concurrent-origin", changed)
    elif change == "answer":
        q = workflow.store.request(rid, "clarify/reentry/0", "Changed requirement", "current-version")
        workflow.store.answer(q["id"], "Retain this submitted requirement")
        assert workflow.store.submitted_answers(rid)
    elif change == "source":
        file = Path(value["pending"]["candidate"]["source"], ARCHITECTURE)
        file.write_text("Preserve this concurrent document change")
    elif change == "review_artifact":
        ref = frozen["guards"]["candidate/design"]["review_artifact"]
        file = workflow.artifacts.root / ref["hash"][:2] / ref["hash"]
        file.write_text("Preserve this concurrent document change")
    elif change == "preimage":
        pending = {**value["pending"], "summary": "Another caller input"}
        with pytest.raises(StateConflict, match="input preimage"):
            owner.reserve(rid, value["journal"], value["pending_key"], pending)
        assert workflow.store.get(rid, key) == record
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert agent.calls == before
        return
    else:
        frozen["extra"] = "Another archived input"
        replacement = {**record, "input": workflow.artifacts.put(frozen, "delivery_design_reentry_input")}
        workflow.store.checkpoint(rid, key, replacement)
        with pytest.raises(StateConflict, match="immutable"):
            workflow.store.checkpoint(rid, key + "/input", {"version": 1, "input": replacement["input"]})
    with pytest.raises((StateConflict, ValueError)):
        owner.require_current(rid, key)
    assert workflow.store.get(rid, key) == (replacement if change == "input" else record)
    if change == "budget":
        assert workflow.store.get(rid, "rounds/concurrent-origin") == changed
    if file:
        assert file.read_text() == "Preserve this concurrent document change"
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert agent.calls == before and not agent.reintegrated_contexts


@pytest.mark.parametrize("change", ["root", "marker", "mode", "empty", "authority", "acceptance", "replans"])
async def test_design_input_rechecks_complete_integration_and_original_approval(tmp_path, monkeypatch, change):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key, record = value["rid"], value["key"], value["record"]
    frozen = workflow.artifacts.json(record["input"])
    work = Path(value["pending"]["integration"])
    calls = list(agent.calls)
    row = path = None
    if change == "root":
        work.chmod(0o700)
        path = work
    elif change == "marker":
        path = work / ".git"
        path.chmod(0o640)
    elif change == "mode":
        path = work / ARCHITECTURE
        path.chmod(0o640)
    elif change == "empty":
        path = work / "user/nested/empty"
        path.mkdir(parents=True)
    elif change == "authority":
        name = frozen["guards"]["authority/accepted/design"]["review_key"]
        row = {"newer": "preserve replacement"}
        workflow.store.checkpoint(rid, name, row)
    elif change == "acceptance":
        name = "workspace-candidate/" + frozen["guards"]["candidate/design"]["candidate"]["id"]
        row = workflow.store.get(rid, name)
        row["acceptance"] = frozen["guards"]["workspace-candidate/" + value["pending"]["parent"]["id"]]["acceptance"]
        workflow.store.checkpoint(rid, name, row)
    else:
        workflow.store.update(rid, replans=47)
    with pytest.raises(StateConflict):
        DeliveryDesignReentry(workflow).require_current(rid, key)
    assert workflow.store.get(rid, key) == record
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    if path is not None:
        assert path.exists()
    if row is not None:
        assert workflow.store.get(rid, name) == row
    if change == "replans":
        assert workflow.store.run(rid)["data"]["replans"] == 47
    assert agent.calls == calls and not agent.reintegrated_contexts


async def test_guard_reference_inventory_uses_current_transaction_not_prior_gets(tmp_path, monkeypatch):
    """Inventory closure only: these replacements do not grant design approval."""
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    frozen = workflow.artifacts.json(value["record"]["input"])
    old = frozen["guards"]["authority/accepted/design"]
    old_candidate = frozen["guards"]["candidate/design"]["candidate"]["id"]
    row = copy.deepcopy(frozen["guards"][old["review_key"]])
    response = ReviewResult.model_validate(row["review"]).model_copy(update={"summary": "Another same-document observation"})
    proof_key = "authority/reviews/" + digest(response.model_dump())
    row.update(review=response.model_dump(), review_hash=digest(response.model_dump()))
    candidate = copy.deepcopy(frozen["guards"]["candidate/design"])
    candidate["candidate"] = value["pending"]["candidate"]
    current = {"authority/accepted/design": {**old, "review_key": proof_key, "review_hash": row["review_hash"]},
               "candidate/design": candidate, proof_key: row}
    # Commit after the former implementation's independent reference read, but
    # before its guard snapshot. Real Store values must survive enumeration.
    stale_extra = [old["review_key"], "workspace-candidate/" + old_candidate]
    workflow.store.checkpoints(rid, current)
    with workflow.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        guards = DeliveryDesignReentry(workflow)._guards(db, rid, stale_extra)
    new_candidate = "workspace-candidate/" + candidate["candidate"]["id"]
    assert guards[proof_key] == row
    assert guards[new_candidate] == workflow.store.get(rid, new_candidate)
    for name, expected in current.items():
        assert workflow.store.get(rid, name) == expected
    with pytest.raises(StateConflict):
        DeliveryDesignReentry(workflow).require_current(rid, key)


@pytest.mark.parametrize("boundary", ["gate", "completed"])
async def test_design_acceptance_rejects_review_cas_and_completed_metadata_drift(tmp_path, monkeypatch, boundary):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    respond = agent._respond
    calls, changed = [], {}
    async def scenario(stage, context, schema, *args, **kwargs):
        if schema is DesignSubmission:
            calls.append(stage)
            return DesignSubmission(input_hash=context["input_hash"], disposition="submit_existing", summary="Retain note")
        if isinstance(schema, type) and issubclass(schema, DesignReassessmentReview):
            calls.append(stage)
            return transition_review(workflow, context, schema)
        return await respond(stage, context, schema, *args, **kwargs)
    monkeypatch.setattr(agent, "_respond", scenario)
    retain = workflow.authoring.candidates.retain_gate
    def before_gate(ref, name, evidence, **kwargs):
        if name == "design_review" and boundary == "gate":
            invocation_key = "invocation/" + key + "/design-review"
            row = workflow.store.get(rid, invocation_key)
            row["identity"] = "concurrent review identity"
            workflow.store.checkpoint(rid, invocation_key, row)
            changed.update(candidate=workflow.authoring.candidates.record(ref), invocation=row, key=invocation_key, ref=ref)
        return retain(ref, name, evidence, **kwargs)
    monkeypatch.setattr(workflow.authoring.candidates, "retain_gate", before_gate)
    async def run_owner(run, **kwargs):
        if boundary == "completed":
            ref, metadata, review, acceptance = await owner.accept_design_candidate(run, key)
            data = workflow.authoring.candidates.record(ref)
            receipt = workflow.artifacts.json(acceptance)
            receipt["metadata"] = workflow.artifacts.put({**metadata.model_dump(), "summary": "Different accepted metadata"}, "counterexample")
            data["acceptance"] = workflow.artifacts.put(receipt, "counterexample")
            workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
            changed.update(candidate=data, ref=ref)
        await owner.accept_design_candidate(run, key)
    async def refuse(run, error):
        raise error
    monkeypatch.setattr(workflow, "_execute", run_owner)
    monkeypatch.setattr(workflow, "_wait_prerequisite", refuse)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert changed and calls == ["design", "review"]
    assert workflow.authoring.candidates.record(changed["ref"]) == changed["candidate"]
    if boundary == "gate":
        assert workflow.store.get(rid, changed["key"]) == changed["invocation"]
        assert not changed["candidate"].get("acceptance")
        assert not changed["candidate"].get("gates", {}).get("design_review")
    assert workflow.store.get(rid, "design") == workflow.artifacts.json(value["record"]["input"])["guards"]["design"]
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


async def design_owner_fixture(tmp_path, monkeypatch, *, retained_task=False, two_tasks=False, final_command_failure=False):
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch, retained_task=retained_task, two_tasks=two_tasks, final_command_failure=final_command_failure)
    respond, calls = agent._respond, []
    async def scenario(stage, context, schema, *args, **kwargs):
        calls.append((stage, context.get("review_kind")))
        if schema is DesignSubmission:
            return DesignSubmission(input_hash=context["input_hash"], disposition="submit_existing", summary="Retain note")
        if isinstance(schema, type) and issubclass(schema, DesignReassessmentReview):
            return transition_review(workflow, context, schema)
        return await respond(stage, context, schema, *args, **kwargs)
    async def refuse(run, error):
        raise error
    monkeypatch.setattr(agent, "_respond", scenario)
    monkeypatch.setattr(workflow, "_wait_prerequisite", refuse)
    return workflow, value, DeliveryDesignReentry(workflow), calls


@pytest.mark.parametrize("field", ["identity", "execution_provider", "workspace_access", "candidate_seal"])
async def test_design_review_corrupt_cached_envelope_refuses_without_redispatch(tmp_path, monkeypatch, field):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    retained = {}
    async def run_owner(run, **kwargs):
        ref, _, _ = await owner.review_design(run, key)
        name = "invocation/" + key + "/design-review"
        row = workflow.store.get(rid, name)
        row[field] = "Preserve a different invocation envelope"
        workflow.store.checkpoint(rid, name, row)
        retained.update(ref=ref, row=row, name=name, calls=list(calls))
        await owner.accept_design_candidate(run, key)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert calls == retained["calls"]
    assert workflow.store.get(rid, retained["name"]) == retained["row"]
    assert not workflow.authoring.candidates.record(retained["ref"]).get("acceptance")


@pytest.mark.parametrize("completed", [False, True])
async def test_design_acceptance_revalidates_actual_protection_invocation(tmp_path, monkeypatch, completed):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    retained = {}
    accept = workflow.authoring.candidates.accept
    def replace(ref):
        name = "invocation/candidate-protection/" + ref.id + "/" + ref.seal["hash"]
        row = workflow.store.get(rid, name)
        assert row and row["result"]["approved"]
        row["identity"] = "Preserve replacement protection identity"
        workflow.store.checkpoint(rid, name, row)
        retained.update(ref=ref, row=row, name=name, calls=list(calls))
    def before_accept(ref, metadata, **kwargs):
        if not completed:
            replace(ref)
        return accept(ref, metadata, **kwargs)
    monkeypatch.setattr(workflow.authoring.candidates, "accept", before_accept)
    async def run_owner(run, **kwargs):
        if completed:
            ref, _, _, _ = await owner.accept_design_candidate(run, key)
            replace(ref)
        await owner.accept_design_candidate(run, key)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert calls == retained["calls"]
    assert workflow.store.get(rid, retained["name"]) == retained["row"]
    assert bool(workflow.authoring.candidates.record(retained["ref"]).get("acceptance")) == completed
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("purpose", ["protection_review", "design_review"])
async def test_design_reviews_last_storage_await_owner_drift_prevents_dispatch(tmp_path, monkeypatch, purpose):
    from auto_agents_2.delivery_design_reentry import _design_dispatch
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    boundary = workflow._storage_boundary
    retained = {}
    async def after_await(run, stage, **kwargs):
        result = await boundary(run, stage, **kwargs)
        binding = _design_dispatch.get()
        if stage == "provider" and binding is not None and binding[4].purpose == purpose:
            retained.update(calls=list(calls), operation=binding[5])
            workflow.store.update(rid, replans=47)
        return result
    async def run_owner(run, **kwargs):
        await owner.accept_design_candidate(run, key)
    monkeypatch.setattr(workflow, "_storage_boundary", after_await)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained and calls == retained["calls"]
    assert workflow.store.run(rid)["data"]["replans"] == 47
    assert workflow.store.get(rid, "invocation/" + retained["operation"]) is None
    assert workflow.store.get(rid, "design") == workflow.artifacts.json(value["record"]["input"])["guards"]["design"]


async def test_completed_design_review_access_replacement_cannot_trigger_another_review(tmp_path, monkeypatch):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    retained = {}
    async def run_owner(run, **kwargs):
        ref, _, _, _ = await owner.accept_design_candidate(run, key)
        name = "invocation/" + key + "/design-review"
        row = workflow.store.get(rid, name)
        row["workspace_access"] = "Preserve newer readonly access identity"
        workflow.store.checkpoint(rid, name, row)
        retained.update(row=row, name=name, calls=list(calls), candidate=workflow.authoring.candidates.record(ref), ref=ref)
        await owner.accept_design_candidate(run, key)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert calls == retained["calls"]
    assert workflow.store.get(rid, retained["name"]) == retained["row"]
    assert workflow.authoring.candidates.record(retained["ref"]) == retained["candidate"]


@pytest.mark.parametrize("purpose", ["protection_review", "design_review"])
async def test_design_owner_native_transport_last_preparation_drift_has_no_spawn(tmp_path, monkeypatch, purpose):
    """No native process or qualification; exercise the actual Router final hook."""
    from types import SimpleNamespace

    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.transports import CodexTransport
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch, legacy_admission=True)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    assert workflow.store.get(rid, "skills/policy") is None  # Genuine historical admission, never stripped.
    native = workflow.store.root / "no-launch-native"
    native.mkdir()
    transport = CodexTransport()
    monkeypatch.setattr(transport, "native_home", lambda _: native)
    router = ProviderRouter(workflow.config, workflow.store, workflow.sandbox, transports={"codex": transport})
    effective = {"kind": "codex", "provider": "codex", "binary": "/usr/bin/false", "model": "EXAMPLE_MODEL",
        "effort": "high", "native_profile": "", "level": "fixture", "prompt_profile": "", "args": [],
        "environment": {"CODEX_HOME": str(native)}, "fingerprint": digest("no-launch-design-boundary")}
    monkeypatch.setattr(router, "effective", lambda *args: effective)
    monkeypatch.setattr(router, "_prepare_context", lambda *args: SimpleNamespace(
        payload={"fixture": "inlined readonly transport boundary"}, version="fixture-inline", purpose="review",
        selections=[], reference_map={}))
    argv, invoke, respond = transport.argv, agent.invoke, agent._respond
    reached = []
    def drift(*args, **kwargs):
        result = argv(*args, **kwargs)
        workflow.store.update(rid, replans=47)
        reached.append(True)
        return result
    monkeypatch.setattr(transport, "argv", drift)
    async def no_spawn(*args, **kwargs):
        pytest.fail("Changed design owner must refuse before any native spawn")
    monkeypatch.setattr(router.sandbox, "spawn", no_spawn)
    async def selected(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if access and access.purpose == purpose:
            return await router.invoke(stage, context, schema, work, run, operation, fresh, access=access)
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
    async def proposal(stage, context, schema, *args, **kwargs):
        if schema is DesignSubmission:
            return DesignSubmission(input_hash=context["input_hash"], disposition="submit_existing", summary="Retain note")
        return await respond(stage, context, schema, *args, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.accept_design_candidate(run, key)
    async def refuse(run, error):
        raise error
    monkeypatch.setattr(agent, "invoke", selected)
    monkeypatch.setattr(agent, "_respond", proposal)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    monkeypatch.setattr(workflow, "_wait_prerequisite", refuse)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert reached == [True] and workflow.store.run(rid)["data"]["replans"] == 47
    assert not list((workflow.store.root / "processes").glob("*.json"))


@pytest.mark.parametrize("field", ["gate", "identity", "execution_provider", "workspace_access", "candidate_seal"])
async def test_design_review_return_boundary_cannot_publish_unverified_afterimage(tmp_path, monkeypatch, field):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    review = owner.review_design
    retained = {}
    async def after_review(*args):
        result = await review(*args)
        ref = result[0]
        if field == "gate":
            workflow.authoring.candidates.retain_gate(ref, "design_review", [workflow.artifacts.put(
                {"approved": True, "summary": "Another observation"}, "counterexample")], passed=True)
        else:
            name = "invocation/" + key + "/design-review"
            row = workflow.store.get(rid, name)
            row[field] = "Preserve a post-review invocation replacement"
            workflow.store.checkpoint(rid, name, row)
            retained.update(name=name, row=row)
        retained.update(candidate=workflow.authoring.candidates.record(ref), ref=ref, calls=list(calls))
        return result
    async def run_owner(run, **kwargs):
        await owner.accept_design_candidate(run, key)
    monkeypatch.setattr(owner, "review_design", after_review)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert calls == retained["calls"]
    assert workflow.authoring.candidates.record(retained["ref"]) == retained["candidate"]
    assert not retained["candidate"].get("acceptance")
    if "name" in retained:
        assert workflow.store.get(rid, retained["name"]) == retained["row"]


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
async def test_prechecked_protection_response_requires_its_artifact_before_reuse(tmp_path, monkeypatch, damage):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    observation = workflow.authoring.protection_observation
    retained = {}
    async def interrupt(ref, request, **kwargs):
        await observation(ref, request, **kwargs)
        name = "invocation/candidate-protection/" + ref.id + "/" + ref.seal["hash"]
        row = workflow.store.get(rid, name)
        artifact = row["artifact"]
        path = workflow.artifacts.root / artifact["hash"][:2] / artifact["hash"]
        if damage == "missing":
            path.unlink()
        else:
            path.write_text("Preserve corrupted protection bytes")
        retained.update(ref=ref, name=name, row=row, calls=list(calls), artifact=path)
        raise asyncio.CancelledError("Protection response durable; gate not published")
    async def run_owner(run, **kwargs):
        await owner.submit_design(run, key)
    monkeypatch.setattr(workflow.authoring, "protection_observation", interrupt)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    candidate = workflow.authoring.candidates.record(retained["ref"])
    assert candidate["status"] == "PRECHECKED" and not candidate.get("gates", {}).get("protection")
    monkeypatch.setattr(workflow.authoring, "protection_observation", observation)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert calls == retained["calls"] and ("design", None) not in calls
    assert workflow.authoring.candidates.record(retained["ref"]) == candidate
    assert workflow.store.get(rid, retained["name"]) == retained["row"]
    assert not retained["artifact"].exists() if damage == "missing" else retained["artifact"].read_text() == "Preserve corrupted protection bytes"


@pytest.mark.parametrize("cut", [None, "intent", "after_git"])
async def test_design_private_commit_retains_real_parents_and_reconciles_without_reexecution(tmp_path, monkeypatch, cut):
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    original_head = git(workflow.project, "rev-parse", "HEAD")
    original_index = (workflow.project / ".git/index").read_bytes()
    original_rounds = workflow.store.task_origin_state(rid)
    commit_method, accept_method = CandidateGit.commit, workflow.workspaces.accept_candidate
    completed_git, results = [], []
    if cut == "intent":
        def after_intent(*args, **kwargs):
            before = kwargs["before_commit"]
            def interrupt(*args):
                before(*args)
                raise asyncio.CancelledError("Fixed intent saved; Git not yet called")
            return accept_method(*args, **{**kwargs, "before_commit": interrupt})
        monkeypatch.setattr(workflow.workspaces, "accept_candidate", after_intent)
    elif cut == "after_git":
        def after_git(controller, intent):
            commit = commit_method(controller, intent)
            completed_git.append(commit)
            raise asyncio.CancelledError("Real private ref updated; Store not yet completed")
        monkeypatch.setattr(CandidateGit, "commit", after_git)
    async def run_owner(run, **kwargs):
        results.append(await owner.commit_design_candidate(run, key))
        raise asyncio.CancelledError("Private commit complete; no global design publication")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    before_resume = list(calls)
    if cut:
        record = workflow.store.get(rid, key + "/design-git")
        assert record["phase"] == "intent"
        monkeypatch.setattr(workflow.workspaces, "accept_candidate", accept_method)
        monkeypatch.setattr(CandidateGit, "commit", commit_method)
        if cut == "after_git":
            def forbidden(*args, **kwargs):
                pytest.fail("Known completed Git must reconcile without another write")
            monkeypatch.setattr(CandidateGit, "commit", forbidden)
            monkeypatch.setattr(CandidateGit, "build_tree", forbidden)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert len(results) == 1 and calls == before_resume
    ref, metadata, review, acceptance, commit = results[0]
    frozen = workflow.artifacts.json(value["record"]["input"])
    parent = workflow.authoring.candidates.record(CandidateRef.model_validate(frozen["pending"]["parent"]))
    assert git(workflow.project, "rev-list", "--parents", "-n", "1", commit).split()[1:] == [frozen["journal"]["incoming"], parent["commit"]]
    record = workflow.store.get(rid, key + "/design-git")
    assert record["phase"] == "committed" and record["commit"] == commit
    if completed_git:
        assert completed_git == [commit]
    def no_git_write(*args, **kwargs):
        pytest.fail("Completed replay must only verify Git objects and receipt")
    monkeypatch.setattr(CandidateGit, "commit", no_git_write)
    monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert results[1] == results[0] and calls == before_resume
    assert workflow.store.task_origin_state(rid) == original_rounds
    assert git(workflow.project, "rev-parse", "HEAD") == original_head
    assert (workflow.project / ".git/index").read_bytes() == original_index
    assert workflow.store.get(rid, "design") == frozen["guards"]["design"]
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert workflow.authoring.candidates.record(ref)["acceptance"] == acceptance


@pytest.mark.parametrize("field", ["tree", "message", "date"])
async def test_design_commit_rejects_coherent_replacement_of_mutable_git_records(tmp_path, monkeypatch, field):
    from auto_agents_2.workspace import CandidateGit
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    retained = {}
    async def run_owner(run, **kwargs):
        ref, _, _, _, commit = await owner.commit_design_candidate(run, key)
        data = workflow.authoring.candidates.record(ref)
        record = workflow.store.get(rid, key + "/design-git")
        intent = copy.deepcopy(record["intent"])
        controller = CandidateGit(workflow.project, Path(ref.source), workflow.store.root / "candidate-control" / rid / ref.id)
        if field == "tree":
            intent["tree"] = controller.tree(intent["parents"][0])
        elif field == "message":
            intent["message"] = "Preserve a different coherent commit message\n"
        else:
            intent["date"] = "2001-01-01T00:00:00+00:00"
        substitute = controller.commit({**intent, "ref": f"refs/aa2/{rid}/coherent-counterexample", "before": ""})
        controller.run("update-ref", intent["ref"], substitute, commit)
        data.update(commit_intent=intent, commit=substitute)
        record.update(intent=intent, commit=substitute)
        workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
        workflow.store.checkpoint(rid, key + "/design-git", record)
        retained.update(ref=ref, data=data, record=record, calls=list(calls), commit=substitute, controller=controller)
        def forbidden(*args, **kwargs):
            pytest.fail("Coherent evidence replacement must refuse without Git writes")
        monkeypatch.setattr(CandidateGit, "commit", forbidden)
        monkeypatch.setattr(CandidateGit, "build_tree", forbidden)
        await owner.commit_design_candidate(run, key)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert calls == retained["calls"]
    assert workflow.store.get(rid, key + "/design-git") == retained["record"]
    assert workflow.authoring.candidates.record(retained["ref"]) == retained["data"]
    assert retained["controller"].run("for-each-ref", "--format=%(objectname)", retained["record"]["intent"]["ref"]).decode().strip() == retained["commit"]


async def test_design_git_before_tree_budget_drift_blocks_private_write(tmp_path, monkeypatch):
    from auto_agents_2.workspace import CandidateGit
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    accept = workflow.workspaces.accept_candidate
    def before_tree(*args, **kwargs):
        workflow.store.update(rid, replans=47)
        return accept(*args, **kwargs)
    def no_tree(*args, **kwargs):
        pytest.fail("Drift before private-index build must stop before the first write")
    async def run_owner(run, **kwargs):
        await owner.commit_design_candidate(run, key)
    monkeypatch.setattr(workflow.workspaces, "accept_candidate", before_tree)
    monkeypatch.setattr(CandidateGit, "build_tree", no_tree)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert workflow.store.run(rid)["data"]["replans"] == 47
    assert workflow.store.get(rid, key + "/design-git")["phase"] == "reserved"
    assert workflow.store.get(rid, key + "/design-git-intent") is None


async def test_design_normal_handoff_preserves_frozen_owner_and_global_approval(tmp_path, monkeypatch):
    from auto_agents_2.design_documents import DesignDocuments
    from auto_agents_2.workspace import git
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    before_rounds = workflow.store.task_origin_state(rid)
    public = git(workflow.project, "rev-parse", "HEAD")
    index = (workflow.project / ".git/index").read_bytes()
    results = []
    async def run_owner(run, **kwargs):
        results.append(await owner.handoff_design_candidate(run, key))
        raise asyncio.CancelledError("Private design FF completed; global publication not performed")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    before_calls = list(calls)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert results[0] == results[1] and calls == before_calls
    ref, metadata, review, commit = results[0]
    data = workflow.authoring.candidates.record(ref)
    integration = Path(value["pending"]["integration"])
    assert data["status"] == "INTEGRATED" and data["handoff_receipt"]["status"] == "completed"
    assert git(integration, "rev-parse", "HEAD") == commit
    assert [Path(ref.source).stat().st_dev, Path(ref.source).stat().st_ino] == ref.directory_identity
    assert owner.require_current(rid, key)["phase"] == "design_pending"
    assert DesignDocuments(workflow).context(rid, integration)["status"] == "unverified"
    assert workflow.store.get(rid, "design") == workflow.artifacts.json(value["record"]["input"])["guards"]["design"]
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert workflow.store.task_origin_state(rid) == before_rounds
    assert git(workflow.project, "rev-parse", "HEAD") == public
    assert (workflow.project / ".git/index").read_bytes() == index


@pytest.mark.parametrize("damage", [None, "user_edit", "missing_review", "budget"])
async def test_design_handoff_after_real_ff_reconciles_only_exact_owned_postimage(tmp_path, monkeypatch, damage):
    import auto_agents_2.workspace as workspace_module
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.state_codec import delete_query_db
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    integration = Path(value["pending"]["integration"])
    actual_git = workspace_module.git
    merges, results = [], []
    def interrupt(work, *args):
        result = actual_git(work, *args)
        if Path(work) == integration and "merge" in args and "--ff-only" in args:
            merges.append(args[-1])
            raise asyncio.CancelledError("Actual FF succeeded, completed receipt not saved")
        return result
    async def run_owner(run, **kwargs):
        results.append(await owner.handoff_design_candidate(run, key))
        raise asyncio.CancelledError("Private handoff completed")
    monkeypatch.setattr(workspace_module, "git", interrupt)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(merges) == 1 and not results
    saved = workflow.artifacts.json(workflow.store.get(rid, key + "/design-handoff-input"))
    ref = CandidateRef.model_validate(saved["before"]["ref"])
    data = workflow.authoring.candidates.record(ref)
    assert data["status"] == "COMMITTED" and data.get("handoff_intent") and not data.get("handoff_receipt")
    assert actual_git(integration, "rev-parse", "HEAD") == merges[0]
    before_calls, before_rounds = list(calls), workflow.store.task_origin_state(rid)
    if damage == "user_edit":
        (integration / "calc.py").write_text("Preserve concurrent user edit after real FF\n")
    elif damage == "budget":
        workflow.store.update(rid, replans=47)
    elif damage == "missing_review":
        with workflow.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?",
                            (rid, "invocation/" + key + "/design-review"))
    if damage:
        with pytest.raises(StateConflict):
            await workflow.start(run_id=rid)
        assert not results
        assert workflow.authoring.candidates.record(ref) == data
        if damage == "user_edit":
            assert (integration / "calc.py").read_text() == "Preserve concurrent user edit after real FF\n"
        elif damage == "budget":
            assert workflow.store.run(rid)["data"]["replans"] == 47
        else:
            assert workflow.store.get(rid, "invocation/" + key + "/design-review") is None
    else:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
        assert len(results) == 1 and results[0][0] == ref and results[0][3] == merges[0]
        assert workflow.authoring.candidates.record(ref)["handoff_receipt"]["status"] == "completed"
    assert len(merges) == 1 and calls == before_calls
    assert workflow.store.task_origin_state(rid) == before_rounds
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


async def test_design_handoff_ref_drift_after_reservation_refuses_before_ff(tmp_path, monkeypatch):
    import auto_agents_2.workspace as workspace_module
    from auto_agents_2.workspace import CandidateGit
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    handoff = workflow.workspaces.handoff_candidate
    before_head = workspace_module.git(Path(value["pending"]["integration"]), "rev-parse", "HEAD")
    changed = {}
    def before_ff(candidates, ref, target, **kwargs):
        data = candidates.record(ref)
        controller = CandidateGit(workflow.project, Path(ref.source), workflow.store.root / "candidate-control" / rid / ref.id)
        replacement = data["commit_intent"]["parents"][0]
        controller.run("update-ref", data["commit_intent"]["ref"], replacement, data["commit"])
        changed.update(controller=controller, ref=data["commit_intent"]["ref"], replacement=replacement)
        return handoff(candidates, ref, target, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.handoff_design_candidate(run, key)
    monkeypatch.setattr(workflow.workspaces, "handoff_candidate", before_ff)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert changed and changed["controller"].run("for-each-ref", "--format=%(objectname)", changed["ref"]).decode().strip() == changed["replacement"]
    assert workspace_module.git(Path(value["pending"]["integration"]), "rev-parse", "HEAD") == before_head
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("damage", ["rollback", "missing_git_input", "corrupt_git_input", "provider_receipt"])
async def test_completed_design_handoff_has_no_new_ff_authority_and_keeps_full_commit_producers(tmp_path, monkeypatch, damage):
    from auto_agents_2.workspace import git
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    retained = {}
    async def run_owner(run, **kwargs):
        ref, _, _, commit = await owner.handoff_design_candidate(run, key)
        integration = Path(value["pending"]["integration"])
        before = workflow.authoring.candidates.record(ref)
        retained.update(ref=ref, candidate=before, calls=list(calls), commit=commit, integration=integration)
        if damage == "rollback":
            # The user acts only in this isolated fixture, restoring the clean
            # original incoming postimage. The controller must preserve it.
            git(integration, "-c", "core.hooksPath=/dev/null", "checkout", "--detach", value["journal"]["incoming"])
            assert not git(integration, "status", "--porcelain", "--untracked-files=all")
        elif damage in {"missing_git_input", "corrupt_git_input"}:
            producer = workflow.store.get(rid, key + "/design-git-input")
            artifact = workflow.artifacts.root / producer["hash"][:2] / producer["hash"]
            if damage == "missing_git_input":
                artifact.unlink()
            else:
                artifact.write_text("Preserve corrupted original Git input")
            retained["artifact"] = artifact
        else:
            name = "invocation/" + key + "/design-review"
            row = workflow.store.get(rid, name)
            row["provider_receipt"] = {"concurrent": "different non-identity provider receipt"}
            workflow.store.checkpoint(rid, name, row)
            retained.update(invocation_key=name, invocation=row)
        def no_handoff(*args, **kwargs):
            pytest.fail("A completed handoff cannot authorize another FF")
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_handoff)
        await owner.handoff_design_candidate(run, key)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert calls == retained["calls"]
    assert workflow.authoring.candidates.record(retained["ref"]) == retained["candidate"]
    assert git(retained["integration"], "rev-parse", "HEAD") == (value["journal"]["incoming"] if damage == "rollback" else retained["commit"])
    if damage == "provider_receipt":
        assert workflow.store.get(rid, retained["invocation_key"]) == retained["invocation"]
    elif damage == "missing_git_input":
        assert not retained["artifact"].exists()
    elif damage == "corrupt_git_input":
        assert retained["artifact"].read_text() == "Preserve corrupted original Git input"
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("damage", [None, "wire_only", "readme", "missing_archive", "new_verification"])
async def test_design_entry_freezes_original_stage_wires_before_publication(tmp_path, monkeypatch, damage):
    import json

    from auto_agents_2.state_codec import put_wire_db
    workflow, agent, value = await frozen_merge(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    owner = DeliveryDesignReentry(workflow)
    frozen = workflow.artifacts.json(value["record"]["input"])
    wires = frozen["original_wires"]
    assert {"readme", "candidate/readme", "candidate/design", "verify/candidate"} <= wires.keys()
    assert any(name.startswith("invocation/") for name in wires)
    with workflow.store.connect() as db:
        for name, pointer in wires.items():
            assert workflow.artifacts.bytes(pointer) == workflow.store.checkpoint_wire_bytes_db(db, rid, name)
    calls = list(agent.calls)
    if damage == "wire_only":
        raw = workflow.artifacts.bytes(wires["readme"])
        changed = json.dumps(json.loads(raw), indent=2)
        assert changed.encode() != raw
        with workflow.store.connect() as db:
            put_wire_db(db, rid, "readme", changed)
    elif damage == "readme":
        changed = {**workflow.store.get(rid, "readme"), "summary": "Preserve concurrent documentation consumer"}
        workflow.store.checkpoint(rid, "readme", changed)
    elif damage == "missing_archive":
        pointer = wires["readme"]
        (workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]).unlink()
    elif damage == "new_verification":
        changed = {"concurrent": "new final verifier record"}
        workflow.store.checkpoint(rid, "verify/concurrent-user-record", changed)
    if damage:
        with pytest.raises(StateConflict):
            owner.require_current(rid, key)
        if damage == "wire_only":
            with workflow.store.connect() as db:
                assert workflow.store.checkpoint_wire_bytes_db(db, rid, "readme") == changed.encode()
        elif damage == "readme":
            assert workflow.store.get(rid, "readme") == changed
        elif damage == "new_verification":
            assert workflow.store.get(rid, "verify/concurrent-user-record") == changed
    else:
        assert owner.require_current(rid, key) == value["record"]
    assert agent.calls == calls and workflow.store.get(rid, "delivery/journal") == value["journal"]


async def test_design_stage_publication_accepts_new_design_archives_old_wires_and_counts_once(tmp_path, monkeypatch):
    from auto_agents_2.design_documents import DesignDocuments
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    before_rounds = workflow.store.task_origin_state(rid)
    before_replans = workflow.store.run(rid)["data"].get("replans", 0)
    before_plan = workflow.store.get(rid, "plan")
    before_implement = [stage for stage, _ in workflow.agent.calls].count("implement")
    results = []
    async def run_owner(run, **kwargs):
        results.append(await owner.publish_design(run, key))
        raise asyncio.CancelledError("New design published; mandatory plan impact is next")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results[0] == results[1] == workflow.store.get(rid, "design")
    cursor = owner.require_current(rid, key)
    assert cursor["phase"] == "design_accepted"
    with workflow.store.connect() as db:
        result = owner.require_published_design_db(db, rid, key, cursor)
    pending = workflow.store.get(rid, "candidate/design")
    context = DesignDocuments(workflow).context(rid, Path(value["pending"]["integration"]))
    assert context["status"] == "approved" and context["operation"] == key + "/design-review"
    assert context["independent_review"] == result["review"]
    assert workflow.authority.accepted(rid, "design", results[0])
    assert pending["integrated"] and pending["delivery_design_reentry"] == key
    frozen = workflow.artifacts.json(value["record"]["input"])
    history = workflow.store.get(rid, result["history"])
    assert history["raw_wires"] == frozen["original_wires"]
    for name, pointer in history["raw_wires"].items():
        import json
        assert json.loads(workflow.artifacts.bytes(pointer)) == history["checkpoints"][name]
    permit = workflow.store.get(rid, cursor["design_permission"])
    cycle = workflow.store.get(rid, "recovery/cycles/" + permit["cycle_id"])
    assert permit["phase"] == cycle["phase"] == "completed"
    assert permit["outcome"]["status"] == "verified" and cycle["outcomes"] == permit["outcome"]
    assert workflow.store.run(rid)["data"]["replans"] == before_replans + 1
    assert workflow.store.task_origin_state(rid) == before_rounds
    assert [stage for stage, _ in workflow.agent.calls].count("implement") == before_implement == 1
    assert workflow.store.get(rid, "plan") == before_plan
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    assert calls.count(("design", None)) == calls.count(("review", "design")) == 1


@pytest.mark.parametrize("cut", ["before", "middle", "after"])
async def test_design_stage_publication_interruption_preserves_atomic_history_permit_and_counter(tmp_path, monkeypatch, cut):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    publish, put = workflow.store.publish_candidate_stage, workflow.store._put
    before_replans = workflow.store.run(rid)["data"].get("replans", 0)
    results, interrupted = [], []
    def boundary(*args, **kwargs):
        if cut == "before" and not interrupted:
            interrupted.append(True)
            raise asyncio.CancelledError("Before actual stage transaction")
        result = publish(*args, **kwargs)
        if cut == "after" and not interrupted:
            interrupted.append(True)
            raise asyncio.CancelledError("Normal stage transaction committed; consumer not returned")
        return result
    def middle(db, run, name, row):
        put(db, run, name, row)
        if (cut == "middle" and not interrupted and name == "candidate/design"
                and row.get("delivery_design_reentry") == key):
            interrupted.append(True)
            raise asyncio.CancelledError("Between real normal stage puts")
    async def run_owner(run, **kwargs):
        results.append(await owner.publish_design(run, key))
        raise asyncio.CancelledError("Design stage completed; plan impact remains")
    monkeypatch.setattr(workflow.store, "publish_candidate_stage", boundary)
    monkeypatch.setattr(workflow.store, "_put", middle)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert interrupted and not results
    before_calls = list(calls)
    cursor = workflow.store.get(rid, key)
    permit = workflow.store.get(rid, cursor["design_permission"])
    if cut == "after":
        assert cursor["phase"] == "design_accepted" and permit["phase"] == "completed"
        assert workflow.store.run(rid)["data"]["replans"] == before_replans + 1
    else:
        assert cursor["phase"] == "design_pending" and permit["phase"] == "started"
        frozen = workflow.artifacts.json(value["record"]["input"])
        assert workflow.store.get(rid, "design") == frozen["guards"]["design"]
        assert workflow.store.get(rid, "candidate/design") == frozen["guards"]["candidate/design"]
        assert workflow.store.get(rid, key + "/design-publication") is None
        assert workflow.store.get(rid, "recovery/gate-history/delivery-design-" + cursor["input"]["hash"]) is None
        assert workflow.store.run(rid)["data"].get("replans", 0) == before_replans
    monkeypatch.setattr(workflow.store, "publish_candidate_stage", publish)
    monkeypatch.setattr(workflow.store, "_put", put)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert results == [workflow.store.get(rid, "design")] and calls == before_calls
    assert workflow.store.run(rid)["data"]["replans"] == before_replans + 1
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("field", ["answer", "cycle", "budget", "source"])
async def test_design_stage_final_cas_refuses_prepared_publication_input_drift(tmp_path, monkeypatch, field):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    publish = workflow.store.publish_candidate_stage
    retained = {}
    def before_transaction(*args, **kwargs):
        cursor = workflow.store.get(rid, key)
        if field == "answer":
            question = workflow.store.request(rid, "design/0", "Concurrent fixture requirement", "fixture-source")
            workflow.store.answer(question["id"], "Preserve new externally submitted requirement")
            assert any(item["id"] == question["id"] for item in workflow.store.submitted_answers(rid))
            retained.update(question=question["id"])
        elif field == "cycle":
            permit = workflow.store.get(rid, cursor["design_permission"])
            name = "recovery/cycles/" + permit["cycle_id"]
            row = workflow.store.get(rid, name)
            row["concurrent"] = "Preserve changed cycle"
            workflow.store.checkpoint(rid, name, row)
            retained.update(name=name, row=row)
        elif field == "budget":
            workflow.store.update(rid, replans=47)
        else:
            path = Path(value["pending"]["integration"]) / "calc.py"
            path.write_text("Preserve post-handoff source modification\n")
            retained["path"] = path
        retained.update(cursor=cursor, calls=list(calls))
        return publish(*args, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
    monkeypatch.setattr(workflow.store, "publish_candidate_stage", before_transaction)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    frozen = workflow.artifacts.json(value["record"]["input"])
    assert workflow.store.get(rid, "design") == frozen["guards"]["design"]
    assert workflow.store.get(rid, "candidate/design") == frozen["guards"]["candidate/design"]
    assert workflow.store.get(rid, "design/review-receipt") == frozen["guards"]["design/review-receipt"]
    assert workflow.store.get(rid, key + "/design-publication") is None
    assert workflow.store.get(rid, "recovery/gate-history/delivery-design-" + value["record"]["input"]["hash"]) is None
    assert workflow.store.get(rid, retained["cursor"]["design_permission"])["phase"] == "started"
    assert workflow.store.get(rid, "delivery/journal") == value["journal"] and calls == retained["calls"]
    if field == "answer":
        assert workflow.store.question(retained["question"])["answer"] == "Preserve new externally submitted requirement"
    elif field == "cycle":
        assert workflow.store.get(rid, retained["name"]) == retained["row"]
    elif field == "budget":
        assert workflow.store.run(rid)["data"]["replans"] == 47
    else:
        assert retained["path"].read_text() == "Preserve post-handoff source modification\n"


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
async def test_design_publication_artifact_must_exist_before_any_consumer_or_counter_write(tmp_path, monkeypatch, damage):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    put = workflow.artifacts.put
    retained = {}
    def corrupt(value, kind="document"):
        pointer = put(value, kind)
        if kind == "delivery_design_publication":
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            if damage == "missing":
                path.unlink()
            else:
                path.write_text("Preserve corrupted prepared publication")
            retained.update(path=path, calls=list(calls))
        return pointer
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
    monkeypatch.setattr(workflow.artifacts, "put", corrupt)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    frozen = workflow.artifacts.json(value["record"]["input"])
    for name in ("design", "candidate/design", "design/review-receipt", "authority/accepted/design"):
        assert workflow.store.get(rid, name) == frozen["guards"][name]
    cursor = workflow.store.get(rid, key)
    assert cursor["phase"] == "design_pending" and workflow.store.get(rid, key + "/design-publication") is None
    permit = workflow.store.get(rid, cursor["design_permission"])
    assert permit["phase"] == "started" and workflow.store.get(rid, "recovery/cycles/" + permit["cycle_id"])["phase"] != "completed"
    assert workflow.store.get(rid, "recovery/gate-history/delivery-design-" + cursor["input"]["hash"]) is None
    assert workflow.store.run(rid)["data"].get("replans", 0) == frozen["guards"]["run/replans"]
    assert calls == retained["calls"] and workflow.store.get(rid, "delivery/journal") == value["journal"]
    if damage == "missing":
        assert not retained["path"].exists()
    else:
        assert retained["path"].read_text() == "Preserve corrupted prepared publication"


@pytest.mark.parametrize("damage", ["design_gate_missing", "protection_gate_corrupt", "protection_invocation", "protection_authority"])
async def test_published_design_consumers_require_actual_original_gate_chains(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.design_documents import DesignDocuments
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    retained = {}
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        ref = CandidateRef.model_validate(workflow.store.get(rid, "candidate/design")["candidate"])
        data = workflow.authoring.candidates.record(ref)
        proof = workflow.artifacts.json(data["gates"]["protection"])
        if damage in {"design_gate_missing", "protection_gate_corrupt"}:
            pointer = data["gates"]["design_review" if damage == "design_gate_missing" else "protection"]
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            if damage == "design_gate_missing":
                path.unlink()
            else:
                path.write_text("Preserve damaged published protection gate")
            retained["path"] = path
        else:
            name = ("invocation/" + proof["operation"] if damage == "protection_invocation" else
                    "authority/reviews/" + digest(proof["invocation"]["result"]))
            row = workflow.store.get(rid, name)
            if damage == "protection_invocation":
                row["provider_receipt"] = {"concurrent": "different actual protection producer"}
            else:
                row["concurrent"] = "different protection authority receipt"
            workflow.store.checkpoint(rid, name, row)
            retained.update(name=name, row=row)
        before_calls = list(calls)
        budget = workflow.store.task_origin_state(rid)
        replans = workflow.store.run(rid)["data"]["replans"]
        def no_handoff(*args, **kwargs):
            pytest.fail("Completed design evidence damage cannot rerun Git")
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_handoff)
        with pytest.raises(StateConflict):
            await owner.publish_design(run, key)
        with pytest.raises(StateConflict):
            DesignDocuments(workflow).context(rid, Path(value["pending"]["integration"]))
        assert calls == before_calls and workflow.store.task_origin_state(rid) == budget
        assert workflow.store.run(rid)["data"]["replans"] == replans
        assert workflow.authoring.candidates.record(ref) == data
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        if "name" in retained:
            assert workflow.store.get(rid, retained["name"]) == retained["row"]
        elif damage == "design_gate_missing":
            assert not retained["path"].exists()
        else:
            assert retained["path"].read_text() == "Preserve damaged published protection gate"
        raise asyncio.CancelledError("Completed evidence damage preserved and refused read-only")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_published_design_cursor_revocation_between_read_and_begin_is_not_consumed(tmp_path, monkeypatch):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    get = workflow.store.get
    changed = {}
    def revoke(run, name, *args, **kwargs):
        current = get(run, name, *args, **kwargs)
        if name == key and current and current.get("phase") == "design_accepted" and not changed:
            replacement = {**current, "phase": "revoked", "reason": "Preserve external owner revocation"}
            changed.update(cursor=replacement)
            workflow.store.checkpoint(rid, key, replacement)
        return current
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_calls = list(calls)
        replans = workflow.store.run(rid)["data"]["replans"]
        monkeypatch.setattr(workflow.store, "get", revoke)
        with pytest.raises(StateConflict):
            await owner.publish_design(run, key)
        assert get(rid, key) == changed["cursor"] and calls == before_calls
        assert workflow.store.run(rid)["data"]["replans"] == replans
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Revoked owner was not consumed")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("drift", [False, True])
async def test_published_design_reserves_only_normal_plan_patch_authority(tmp_path, monkeypatch, drift):
    from auto_agents_2.design_documents import DesignDocuments
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    results = []
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_calls = list(calls)
        before_plan = workflow.store.get(rid, "plan")
        before_rounds = workflow.store.task_origin_state(rid)
        if drift:
            apply = workflow.store.apply_decision
            def before_grant(*args, **kwargs):
                workflow.store.update(rid, replans=47)
                return apply(*args, **kwargs)
            monkeypatch.setattr(workflow.store, "apply_decision", before_grant)
            with pytest.raises(StateConflict):
                await owner.authorize_plan(run, key)
            assert workflow.store.run(rid)["data"]["replans"] == 47
            assert workflow.store.get(rid, key + "/plan-permission") is None
        else:
            first = await owner.authorize_plan(run, key)
            second = await owner.authorize_plan(run, key)
            assert first == second
            permit = workflow.store.get(rid, first["permit"])
            assert permit["phase"] == "reserved" and permit["action"]["action"] == "plan_patch"
            assert permit["plan_hash"] == digest(before_plan)
            cursor = owner.require_current(rid, key)
            assert cursor["phase"] == "design_accepted"
            assert workflow.store.get(rid, cursor["design_permission"])["phase"] == "completed"
            assert DesignDocuments(workflow).context(rid, Path(value["pending"]["integration"]))["status"] == "approved"
            results.append(first)
        assert calls == before_calls
        assert workflow.store.get(rid, "plan") == before_plan
        assert workflow.store.task_origin_state(rid) == before_rounds
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        with workflow.store.connect() as db:
            assert not workflow.store.checkpoint_keys_db(db, rid, prefix="candidate/plan-amendment/")
        raise asyncio.CancelledError("Only normal plan permission observed, no plan author yet")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert bool(results) != drift


@pytest.mark.parametrize("drift", [False, True])
async def test_normal_plan_start_is_atomic_and_reuses_only_its_permission(tmp_path, monkeypatch, drift):
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        permission = await owner.authorize_plan(run, key)
        before_calls = list(calls)
        checkpoints = workflow.store.checkpoints
        def before_start(run, updates, **kwargs):
            if permission["permit"] in updates and updates[permission["permit"]].get("phase") == "started":
                workflow.store.update(rid, replans=47)
            return checkpoints(run, updates, **kwargs)
        if drift:
            monkeypatch.setattr(workflow.store, "checkpoints", before_start)
            with pytest.raises(StateConflict):
                await owner.start_plan(run, key)
            assert workflow.store.get(rid, permission["permit"])["phase"] == "reserved"
            assert workflow.store.get(rid, key + "/plan-start") is None
            assert workflow.store.run(rid)["data"]["replans"] == 47
        else:
            first = await owner.start_plan(run, key)
            assert await owner.start_plan(run, key) == first and first["phase"] == "started"
            assert first["action"]["action"] == "plan_patch"
            assert owner.require_current(rid, key)["phase"] == "design_accepted"
        assert calls == before_calls and workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Only exact normal plan start; no writer yet")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def design_plan_author_fixture(tmp_path, monkeypatch, *, protected=False, retained_task=False, two_tasks=False, final_command_failure=False):
    from auto_agents_2.plan_proposals import DesignPlanMetadata
    workflow, value, owner, calls = await design_owner_fixture(tmp_path, monkeypatch, retained_task=retained_task, two_tasks=two_tasks, final_command_failure=final_command_failure)
    if protected:
        from auto_agents_2 import workspace
        original = workspace.protected_change_path
        monkeypatch.setattr(workspace, "protected_change_path",
            lambda path: path == "docs/aa2/plan.md" or original(path))
    rid = value["rid"]
    invoke = workflow.agent.invoke
    writes = []
    async def actual_plan(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if schema is DesignPlanMetadata:
            assert stage == "plan" and access.mode == "candidate_write" and access.lease
            assert access.candidate.source == str(work)
            transition = context["delivery_design_transition"]
            document = work / "docs/aa2/plan.md"
            before = document.read_bytes()
            document.write_bytes(before + (b"\n<!-- reviewed plan note -->\n" if protected else b""))
            writer = workflow.authoring.candidates.record(access.candidate)["writer"]
            workflow.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-design-plan-author", "lease": access.lease})
            writes.append((access, work, before))
            return DesignPlanMetadata(proposal_version=1, base_plan_hash=transition["plan_hash"],
                base_revision=transition["base_revision"], failure_ids=[context["failure"]["id"]],
                reason="Preserve unchanged task methods after the independently approved architecture note",
                evidence_update={"mode": "amend", "base_contract_hash": context["plan_proposal_base"]["evidence_hash"], "changes": []},
                design_impact={"input_hash": transition["binding"], **{name: [
                    {**row, "disposition": "retain", "reason": "No implementation method or obligation removed"}
                    for row in transition[name]] for name in ("tasks", "globals")}})
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
    monkeypatch.setattr(workflow.agent, "invoke", actual_plan)
    return workflow, value, owner, calls, writes


@pytest.mark.parametrize("damage", [None, "author_impact", "proposal_artifact", "transition_context"])
async def test_design_plan_author_edits_real_candidate_and_materializes_complete_impact(tmp_path, monkeypatch, damage):
    from auto_agents_2.errors import AA2Error
    from auto_agents_2.models import parse_plan
    from auto_agents_2.plan_proposals import validate_materialization
    from auto_agents_2.plan_revision import apply_patch
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes = await design_plan_author_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    results = []
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_plan = workflow.store.get(rid, "plan")
        before_rounds = workflow.store.task_origin_state(rid)
        source = Path(value["pending"]["integration"])
        head = git(source, "rev-parse", "HEAD")
        result = await owner.prepare_plan_proposal(run, key)
        results.append(result)
        proposal, ref, pending, patch, receipt = result
        data = workflow.authoring.candidates.record(ref)
        assert len(writes) == 1 and writes[0][0].candidate.id == ref.id and writes[0][1] == Path(ref.source)
        assert (Path(ref.source) / "docs/aa2/plan.md").read_bytes() == writes[0][2]
        assert data["writer"]["status"] == "cleaned" and not workflow.authoring.candidates.verify_seal(ref, ref.seal).author_delta
        assert receipt["version"] == 3 and receipt["design_impact_hash"] == digest(proposal.design_impact.model_dump())
        assert workflow.artifacts.json(receipt["proposal"])["design_impact"] == proposal.design_impact.model_dump()
        assert "design_impact" not in patch.model_dump() and "document" not in proposal.model_dump()
        assert workflow.store.get(rid, "plan") == before_plan and workflow.store.task_origin_state(rid) == before_rounds
        assert git(source, "rev-parse", "HEAD") == head and not data.get("acceptance")
        previous = parse_plan(before_plan)
        candidate, _, _ = apply_patch(previous, patch, proposal.base_revision, set(proposal.failure_ids),
                                      workflow.store.get(rid, "task_origins", {}), coverage_verified=True)
        identity = pending["spec"]["operation"].removeprefix("recovery/patch/")
        journal = {"proposal_materialization": receipt, "source_hash": pending["source_hash"],
            "base_revision": proposal.base_revision, "previous_plan": before_plan,
            "patch": patch.model_dump(), "plan": candidate.model_dump(),
            "materialized_candidate": workflow.artifacts.put(candidate.model_dump(), "unaccepted_plan_review_input"),
            "output_protocol": "workspace-files-v1", "candidate": ref.model_dump()}
        validate_materialization(journal, lambda name: workflow.store.get(rid, name), workflow.store.root, identity)
        if damage:
            if damage == "author_impact":
                name = "invocation/" + receipt["author_operation"]
                row = workflow.store.get(rid, name)
                row["result"]["design_impact"]["tasks"][0]["reason"] = "Preserve substituted whole author metadata"
                workflow.store.checkpoint(rid, name, row)
            elif damage == "proposal_artifact":
                pointer = receipt["proposal"]
                (workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]).write_text("{}")
            else:
                name = "recovery/patch-context/" + identity
                row = workflow.store.get(rid, name)
                row["delivery_design_transition"]["globals"][0]["before_hash"] = "different-old-obligation"
                workflow.store.checkpoint(rid, name, row)
            with pytest.raises(AA2Error):
                validate_materialization(journal, lambda name: workflow.store.get(rid, name), workflow.store.root, identity)
        assert not data.get("acceptance") and workflow.store.get(rid, "plan") == before_plan
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Actual plan proposal/materialization retained; independent impact review next")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(results) == len(writes) == 1


@pytest.mark.parametrize("field", ["identity", "provider"])
async def test_cached_design_plan_native_receipt_cannot_change_request_or_provider(tmp_path, monkeypatch, field):
    workflow, value, owner, calls, writes = await design_plan_author_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    changed = {}
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        _, ref, pending, _, receipt = await owner.prepare_plan_proposal(run, key)
        name = "invocation/" + receipt["author_operation"]
        row = workflow.store.get(rid, name)
        row["identity" if field == "identity" else "execution_provider"] = "Preserve unrelated native receipt"
        workflow.store.checkpoint(rid, name, row)
        changed.update(row=row, name=name)
        before_calls = list(calls)
        with pytest.raises(StateConflict):
            await owner.prepare_plan_proposal(run, key)
        assert len(writes) == 1 and calls == before_calls
        assert workflow.store.get(rid, name) == row
        assert not workflow.authoring.candidates.record(ref).get("acceptance")
        assert workflow.store.get(rid, "candidate/plan-amendment/" + pending["spec"]["operation"].removeprefix("recovery/patch/")) == pending
        raise asyncio.CancelledError("Changed cached author refused without replay")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert changed


@pytest.mark.parametrize("field", ["replans", "protection"])
async def test_design_plan_return_drift_preserves_raw_result_without_proposal_publication(tmp_path, monkeypatch, field):
    from auto_agents_2.plan_candidates import PlanCandidates
    workflow, value, owner, calls, writes = await design_plan_author_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    generate = workflow.authoring.generate
    changed = {}
    async def after_author(spec, *args, **kwargs):
        result = await generate(spec, *args, **kwargs)
        if spec.contracts.get("delivery_plan_reentry"):
            if field == "replans":
                workflow.store.update(rid, replans=47)
            else:
                ref = workflow.store.get(rid, "candidate/design")["candidate"]
                data = workflow.store.get(rid, "workspace-candidate/" + ref["id"])
                pointer = data["gates"]["protection"]
                path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
                path.unlink()
                changed["path"] = path
            changed.update(spec=spec, candidate=result.candidate_ref)
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        monkeypatch.setattr(workflow.authoring, "generate", after_author)
        with pytest.raises(StateConflict):
            await owner.prepare_plan_proposal(run, key)
        spec = changed["spec"]
        identity = spec.operation.removeprefix("recovery/patch/")
        pending = workflow.store.get(rid, PlanCandidates.key(identity))
        assert pending["phase"] == "reserved" and not pending.get("proposal")
        assert workflow.store.get(rid, key + "/plan-author-result") is None
        assert workflow.store.get(rid, "recovery/patch-materialization/" + identity) is None
        author = workflow.store.get(rid, "authoring/" + digest([spec.operation, spec.generation]))
        invocation = workflow.store.get(rid, "invocation/" + spec.operation + "/workspace/" + str(spec.generation))
        assert author["status"] == "sealed" and invocation["result"] == author["metadata"] and len(writes) == 1
        assert workflow.authoring.candidates.record(changed["candidate"])["writer"]["status"] == "cleaned"
        if field == "replans":
            assert workflow.store.run(rid)["data"]["replans"] == 47
        else:
            assert not changed["path"].exists()
        raise asyncio.CancelledError("Returned native evidence retained; stale publication refused")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("field", ["request", "context"])
async def test_design_plan_dispatched_producer_replacement_has_zero_author_calls(tmp_path, monkeypatch, field):
    workflow, value, owner, calls, writes = await design_plan_author_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    checkpoint = workflow.store.checkpoint
    changed = {}
    def replace(run, name, row):
        result = checkpoint(run, name, row)
        if (name.startswith("authoring/") and row.get("status") == "dispatched"
                and row.get("context", {}).get("delivery_design_transition") and not changed):
            replacement = copy.deepcopy(row)
            if field == "request":
                replacement["request"] = "another-author-request"
            else:
                replacement["context"]["instruction"] = "Preserve replaced author context"
            checkpoint(run, name, replacement)
            changed.update(name=name, row=replacement)
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        monkeypatch.setattr(workflow.store, "checkpoint", replace)
        with pytest.raises(StateConflict):
            await owner.prepare_plan_proposal(run, key)
        assert not writes and changed and workflow.store.get(rid, changed["name"]) == changed["row"]
        assert workflow.store.get(rid, key + "/plan-author-result") is None
        raise asyncio.CancelledError("Replaced dispatched producer refused before author invocation")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_cached_design_plan_replacement_after_proposal_before_materialization_is_preserved(tmp_path, monkeypatch):
    from auto_agents_2.plan_candidates import PlanCandidates
    workflow, value, owner, calls, writes = await design_plan_author_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    materialize = PlanCandidates.materialization
    observed = {}
    def interrupt(service, run, identity, pending, *args, **kwargs):
        observed.update(identity=identity, pending=pending)
        raise asyncio.CancelledError("Real sealed proposal published; materialization not started")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.prepare_plan_proposal(run, key)
    monkeypatch.setattr(PlanCandidates, "materialization", interrupt)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    name = PlanCandidates.key(observed["identity"])
    before = workflow.store.get(rid, name)
    assert before["phase"] == "sealed" and before.get("proposal")
    changed = {**before, "candidate": workflow.store.get(rid, "candidate/design")["candidate"]}
    assert changed["candidate"] != before["candidate"]
    workflow.store.checkpoint(rid, name, changed)
    before_calls, before_rounds = list(calls), workflow.store.task_origin_state(rid)
    monkeypatch.setattr(PlanCandidates, "materialization", materialize)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, name) == changed
    assert workflow.store.get(rid, "recovery/patch-materialization/" + observed["identity"]) is None
    assert len(writes) == 1 and calls == before_calls and workflow.store.task_origin_state(rid) == before_rounds
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


async def design_plan_review_fixture(tmp_path, monkeypatch, *, approved=True, protected=False, retained_task=False, two_tasks=False, final_command_failure=False):
    from evidence_test_fixtures import evidence_review

    from auto_agents_2.plan_proposals import DesignPlanReview
    workflow, value, owner, calls, writes = await design_plan_author_fixture(tmp_path, monkeypatch, protected=protected, retained_task=retained_task, two_tasks=two_tasks, final_command_failure=final_command_failure)
    invoke = workflow.agent.invoke
    reviews = []
    async def independent(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if isinstance(schema, type) and issubclass(schema, DesignPlanReview):
            assert stage == "review" and access.mode == "read_only" and access.purpose == "plan_review"
            assert len(writes) == 1 and Path(work) == writes[0][1]
            assert context["design_review"]["status"] == "approved"
            assert context["plan"]["tasks"] == context["previous_plan"]["tasks"]
            assert context["plan_patch_proposal"]["design_impact"]["input_hash"] == context["delivery_design_transition"]["binding"]
            assert context["plan_patch_materialization"]["version"] == 3
            assert context["plan_materialized_candidate"]
            table = {"input_hash": context["delivery_design_transition"]["binding"], **{
                name: [{**row, "disposition": "recheck" if retained_task and name == "tasks" else "retain",
                        "reason": "Independently inspect the retained implementation's pending evidence" if retained_task and name == "tasks" else
                            "Independently inspected unchanged structured task/obligation and approved interface note"}
                       for row in context["delivery_design_transition"][name]] for name in ("tasks", "globals")}}
            verdict = None if approved else authority_review(context, approved=False,
                summary="Controlled independent rejection: retained goal requires correction")
            base = evidence_review(context, review=verdict)
            reviews.append(operation)
            return schema.model_validate({**base.model_dump(), "design_impact": table,
                                          "proposed_impact_hash": context["proposed_design_impact_hash"]})
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
    monkeypatch.setattr(workflow.agent, "invoke", independent)
    return workflow, value, owner, calls, writes, reviews


async def test_design_plan_impact_uses_normal_independent_review_without_activation(tmp_path, monkeypatch):
    from auto_agents_2.candidate_workspace import CandidateRef
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    results = []
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_plan = workflow.store.get(rid, "plan")
        before_rounds = workflow.store.task_origin_state(rid)
        record = await owner.review_plan_proposal(run, key)
        results.append(record)
        assert record["phase"] == "reviewed" and record["review"]["approved"]
        assert workflow.store.get(rid, "plan") == before_plan
        assert workflow.store.task_origin_state(rid) == before_rounds
        assert not workflow.authoring.candidates.record(CandidateRef.model_validate(record["candidate"])).get("acceptance")
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Independent complete impact review retained; controller union and activation next")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(reviews) == len(results) == len(writes) == 1


@pytest.mark.parametrize("field", ["identity", "provider", "artifact"])
async def test_independent_design_plan_review_cache_is_exact_and_never_reissued(tmp_path, monkeypatch, field):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        result = await owner.review_plan_proposal(run, key)
        op = result["authority"]["operation"]
        name = "invocation/" + op
        row = workflow.store.get(rid, name)
        if field == "artifact":
            pointer = row["artifact"]
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            path.unlink()
        else:
            row["identity" if field == "identity" else "execution_provider"] = "different-independent-review"
            workflow.store.checkpoint(rid, name, row)
        before_calls, before_reviews = list(calls), list(reviews)
        with pytest.raises(StateConflict):
            await owner.review_plan_proposal(run, key)
        assert calls == before_calls and reviews == before_reviews and len(writes) == 1
        assert workflow.store.get(rid, name) == row
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert workflow.store.get(rid, "plan") == workflow.artifacts.json(value["record"]["input"])["guards"]["plan"]
        raise asyncio.CancelledError("Corrupt independent review cache refused without reissue")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_independent_design_plan_review_last_await_budget_drift_has_zero_review_calls(tmp_path, monkeypatch):
    from auto_agents_2.delivery_design_reentry import _plan_review_dispatch
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    boundary = workflow._storage_boundary
    reached = []
    async def after_await(run, stage, **kwargs):
        result = await boundary(run, stage, **kwargs)
        if stage == "provider" and _plan_review_dispatch.get() is not None:
            reached.append(True)
            workflow.store.update(rid, replans=47)
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        monkeypatch.setattr(workflow, "_storage_boundary", after_await)
        with pytest.raises(StateConflict):
            await owner.review_plan_proposal(run, key)
        assert reached == [True] and not reviews and len(writes) == 1
        assert workflow.store.get(rid, key + "/plan-review") is None
        assert workflow.store.run(rid)["data"]["replans"] == 47
        raise asyncio.CancelledError("Stale independent review blocked before model")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("damage", ["identity", "missing_artifact", "corrupt_artifact"])
async def test_plan_impact_review_return_preserves_original_verified_invocation(tmp_path, monkeypatch, damage):
    from auto_agents_2.plan_candidates import PlanCandidates
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    invoke = PlanCandidates.review
    changed = {}
    async def after_review(service, *args, **kwargs):
        result = await invoke(service, *args, **kwargs)
        name = "invocation/" + result[2]["operation"]
        row = workflow.store.get(rid, name)
        if damage == "identity":
            row["identity"] = "Preserve return-boundary replacement"
            workflow.store.checkpoint(rid, name, row)
        else:
            pointer = row["artifact"]
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            if damage == "missing_artifact":
                path.unlink()
            else:
                path.write_text("Preserve damaged returned independent review")
            changed["path"] = path
        changed.update(name=name, row=row)
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        with pytest.raises(StateConflict):
            await owner.review_plan_proposal(run, key)
        assert workflow.store.get(rid, key + "/plan-review") is None
        assert workflow.store.get(rid, changed["name"]) == changed["row"]
        assert len(reviews) == len(writes) == 1
        if damage == "missing_artifact":
            assert not changed["path"].exists()
        elif damage == "corrupt_artifact":
            assert changed["path"].read_text() == "Preserve damaged returned independent review"
        raise asyncio.CancelledError("Original verified invocation retained; replacement refused")
    monkeypatch.setattr(PlanCandidates, "review", after_review)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_completed_plan_impact_review_missing_invocation_never_reissues(tmp_path, monkeypatch):
    from auto_agents_2.state_codec import delete_query_db
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        result = await owner.review_plan_proposal(run, key)
        name = "invocation/" + result["authority"]["operation"]
        with workflow.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?", (rid, name))
        before_calls = list(calls)
        with pytest.raises(StateConflict):
            await owner.review_plan_proposal(run, key)
        assert workflow.store.get(rid, name) is None and calls == before_calls
        assert len(reviews) == len(writes) == 1
        raise asyncio.CancelledError("Missing completed review refused without model replay")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("damage", ["row", "artifact"])
async def test_plan_impact_review_last_await_checks_actual_materialization_evidence(tmp_path, monkeypatch, damage):
    from auto_agents_2.delivery_design_reentry import _plan_review_dispatch
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    boundary = workflow._storage_boundary
    changed = {}
    async def after_await(run, stage, **kwargs):
        result = await boundary(run, stage, **kwargs)
        selected = _plan_review_dispatch.get()
        if stage == "provider" and selected is not None and not changed:
            pending, request = selected[2], selected[3]
            identity = pending["spec"]["operation"].removeprefix("recovery/patch/")
            if damage == "row":
                name = "recovery/patch-materialization/" + identity
                row = workflow.store.get(rid, name)
                row["binding"] = "Preserve changed materialization"
                workflow.store.checkpoint(rid, name, row)
                changed.update(name=name, row=row)
            else:
                pointer = request["plan_materialized_candidate"]
                path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
                path.write_text("Preserve corrupt actual materialized candidate")
                changed["path"] = path
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        monkeypatch.setattr(workflow, "_storage_boundary", after_await)
        with pytest.raises(StateConflict):
            await owner.review_plan_proposal(run, key)
        assert changed and not reviews and len(writes) == 1
        assert workflow.store.get(rid, key + "/plan-review") is None
        if damage == "row":
            assert workflow.store.get(rid, changed["name"]) == changed["row"]
        else:
            assert changed["path"].read_text() == "Preserve corrupt actual materialized candidate"
        raise asyncio.CancelledError("Changed actual review materials blocked before model")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_rejected_design_plan_impact_is_durable_and_does_not_select_accepted_obligations(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, approved=False)
    rid, key = value["rid"], value["key"]
    results = []
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_plan = workflow.store.get(rid, "plan")
        before_rounds = workflow.store.task_origin_state(rid)
        result = await owner.review_plan_proposal(run, key)
        results.append(result)
        assert result["phase"] == "rejected" and not result["review"]["approved"]
        assert result["controller_impact"] is None
        assert workflow.store.get(rid, "plan") == before_plan and workflow.store.task_origin_state(rid) == before_rounds
        before_calls = list(calls)
        again = await owner.review_plan_proposal(run, key)
        assert again == result and calls == before_calls and len(reviews) == len(writes) == 1
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Independent rejection retained with no activation or task writer")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(results) == 1


async def test_design_plan_accepts_actual_reviewed_candidate_before_activation(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    results = []
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_plan = workflow.store.get(rid, "plan")
        before_rounds = workflow.store.task_origin_state(rid)
        first = await owner.accept_plan_metadata(run, key)
        results.append(first)
        assert await owner.accept_plan_metadata(run, key) == first
        ref, candidate, acceptance, record = first
        data = workflow.authoring.candidates.record(ref)
        assert data["status"] == "ACCEPTED" and data["acceptance"] == acceptance
        assert Path(ref.source) == writes[0][1] and record["candidate"] == ref.model_dump()
        receipt = workflow.artifacts.json(acceptance)
        assert workflow.artifacts.json(receipt["metadata"]) == candidate.model_dump() == record["plan"]
        assert workflow.store.get(rid, "plan") == before_plan
        assert workflow.store.task_origin_state(rid) == before_rounds
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert len(reviews) == len(writes) == 1
        raise asyncio.CancelledError("Actual same-source plan accepted; Git and activation remain")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(results) == 1


async def test_design_impact_plan_commits_privately_without_global_activation_or_reexecution(tmp_path, monkeypatch):
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_plan = workflow.store.get(rid, "plan")
        before_rounds = workflow.store.task_origin_state(rid)
        integration = Path(value["pending"]["integration"])
        head = git(integration, "rev-parse", "HEAD")
        first = await owner.commit_plan_candidate(run, key)
        ref, candidate, acceptance, commit, review = first
        assert git(workflow.project, "rev-list", "--parents", "-n", "1", commit).split()[1:] == [head]
        assert workflow.authoring.candidates.record(ref)["commit"] == commit
        assert workflow.store.get(rid, key + "/plan-git")["phase"] == "committed"
        before_calls = list(calls)
        def no_git_write(*args, **kwargs):
            pytest.fail("Completed plan private commit must only reconcile read-only")
        monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
        monkeypatch.setattr(CandidateGit, "commit", no_git_write)
        assert await owner.commit_plan_candidate(run, key) == first
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.get(rid, "plan") == before_plan and workflow.store.task_origin_state(rid) == before_rounds
        assert git(integration, "rev-parse", "HEAD") == head
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Actual private plan commit retained; activation CAS next")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("damage", ["invocation", "authority", "artifact", "precheck_downgrade"])
async def test_accepted_plan_revalidates_real_protection_chain_before_git(tmp_path, monkeypatch, damage):
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, protected=True)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        ref, _, _, _ = await owner.accept_plan_metadata(run, key)
        data = workflow.authoring.candidates.record(ref)
        proof = workflow.artifacts.json(data["gates"]["protection"])
        name = "invocation/" + proof["operation"]
        invocation = workflow.store.get(rid, name)
        if damage == "authority":
            name = "authority/reviews/" + digest(invocation["result"])
        row = workflow.store.get(rid, name)
        if damage == "precheck_downgrade":
            precheck = workflow.artifacts.json(data["precheck"])
            assert precheck["protected_paths"]
            precheck["protected_paths"] = []
            data["precheck"] = workflow.artifacts.put(precheck, "candidate_precheck")
            workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
            workflow.store.checkpoint(rid, name, None)
        elif damage == "artifact":
            artifact = invocation["artifact"]
            path = workflow.artifacts.root / artifact["hash"][:2] / artifact["hash"]
            path.write_text("Preserve corrupt original protection response")
        else:
            workflow.store.checkpoint(rid, name, {**row, "replacement": "Preserve newer protection producer"})
            if damage == "invocation":
                workflow.store.checkpoint(rid, name, {**row, "identity": "different actual protection invocation"})
        before_calls = list(calls)
        head = git(workflow.project, "rev-parse", "HEAD")
        index = Path(git(workflow.project, "rev-parse", "--git-path", "index"))
        if not index.is_absolute():
            index = workflow.project / index
        before_index = index.read_bytes()
        def no_tree(*args, **kwargs):
            pytest.fail("Invalid original protection producer must refuse before Git tree construction")
        monkeypatch.setattr(CandidateGit, "build_tree", no_tree)
        with pytest.raises(StateConflict):
            await owner.commit_plan_candidate(run, key)
        assert workflow.store.get(rid, key + "/plan-git") is None
        assert workflow.store.get(rid, key + "/plan-git-input") is None
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.authoring.candidates.record(ref) == data
        assert git(workflow.project, "rev-parse", "HEAD") == head and index.read_bytes() == before_index
        if damage == "artifact":
            assert path.read_text() == "Preserve corrupt original protection response"
        else:
            assert workflow.store.get(rid, name) != row
        raise asyncio.CancelledError("Accepted protection corruption refused read-only before any private Git")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_completed_plan_acceptance_rejects_coherent_review_gate_replacement(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        ref, _, _, _ = await owner.accept_plan_metadata(run, key)
        data = workflow.authoring.candidates.record(ref)
        gate = workflow.artifacts.json(data["gates"]["plan_review"])
        gate["evidence"] = [workflow.artifacts.put({"approved": True, "other": "not this review"}, "other_review")]
        data["gates"]["plan_review"] = workflow.artifacts.put(gate, "candidate_gate")
        receipt = workflow.artifacts.json(data["acceptance"])
        receipt["gates"] = data["gates"]
        data["acceptance"] = workflow.artifacts.put(receipt, "candidate_acceptance")
        workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
        before_calls = list(calls)
        with pytest.raises(StateConflict):
            await owner.accept_plan_metadata(run, key)
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.authoring.candidates.record(ref) == data
        raise asyncio.CancelledError("Coherent replacement cannot substitute the actual independent review")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_plan_git_rejects_changed_inherited_baseline_before_first_input(tmp_path, monkeypatch):
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        ref, _, _, _ = await owner.accept_plan_metadata(run, key)
        data = workflow.authoring.candidates.record(ref)
        data["baseline"]["inherited"]["hidden-extra.bin"] = {"kind": "file", "hash": "different hidden baseline"}
        workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
        before_calls = list(calls)
        head = git(workflow.project, "rev-parse", "HEAD")
        index = Path(git(workflow.project, "rev-parse", "--git-path", "index"))
        if not index.is_absolute():
            index = workflow.project / index
        before_index = index.read_bytes()
        def no_tree(*args, **kwargs):
            pytest.fail("Changed baseline must refuse before building a tree")
        monkeypatch.setattr(CandidateGit, "build_tree", no_tree)
        with pytest.raises(StateConflict):
            await owner.commit_plan_candidate(run, key)
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.authoring.candidates.record(ref) == data
        for suffix in ("/plan-git", "/plan-git-input", "/plan-git-intent"):
            assert workflow.store.get(rid, key + suffix) is None
        assert git(workflow.project, "rev-parse", "HEAD") == head and index.read_bytes() == before_index
        assert not git(workflow.project, "for-each-ref", "--format=%(objectname)", f"refs/aa2/{rid}/candidates/{ref.id}")
        raise asyncio.CancelledError("Mutable inherited baseline cannot be adopted as immutable Git input")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_plan_private_git_completed_before_database_reconciles_without_reexecution(tmp_path, monkeypatch):
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    original_commit, committed, results = CandidateGit.commit, [], []
    head = git(workflow.project, "rev-parse", "HEAD")
    index = (workflow.project / ".git/index").read_bytes()
    rounds = workflow.store.task_origin_state(rid)
    def after_git(controller, intent):
        commit = original_commit(controller, intent)
        committed.append(commit)
        raise asyncio.CancelledError("Actual plan commit/ref completed before Store publication")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        if not committed:
            monkeypatch.setattr(CandidateGit, "commit", after_git)
        results.append(await owner.commit_plan_candidate(run, key))
        raise asyncio.CancelledError("Reconciled private plan commit; global activation still pending")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(committed) == 1 and not results
    assert workflow.store.get(rid, key + "/plan-git")["phase"] == "intent"
    before_calls = list(calls)
    def no_git_write(*args, **kwargs):
        pytest.fail("Known completed plan Git must not rebuild or recommit")
    monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
    monkeypatch.setattr(CandidateGit, "commit", no_git_write)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results[0] == results[1] and results[0][3] == committed[0]
    assert workflow.store.get(rid, key + "/plan-git")["phase"] == "committed"
    assert calls == before_calls and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == rounds
    assert git(workflow.project, "rev-parse", "HEAD") == head
    assert (workflow.project / ".git/index").read_bytes() == index
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("field", ["tree", "message", "date"])
async def test_plan_private_commit_rejects_coherent_mutable_record_replacement(tmp_path, monkeypatch, field):
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    retained = {}
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        ref, _, _, commit, _ = await owner.commit_plan_candidate(run, key)
        data = workflow.authoring.candidates.record(ref)
        journal = workflow.store.get(rid, key + "/plan-git")
        intent = copy.deepcopy(journal["intent"])
        controller = CandidateGit(workflow.project, Path(ref.source), workflow.store.root / "candidate-control" / rid / ref.id)
        head = git(workflow.project, "rev-parse", "HEAD")
        index = (workflow.project / ".git/index").read_bytes()
        if field == "tree":
            intent["tree"] = controller.tree(value["journal"]["candidate"])
            assert intent["tree"] != journal["intent"]["tree"]
        elif field == "message":
            intent["message"] = "Preserve different actual plan commit message\n"
        else:
            intent["date"] = "2001-01-01T00:00:00+00:00"
        substitute = controller.commit({**intent, "ref": f"refs/aa2/{rid}/plan-coherent-counterexample", "before": ""})
        controller.run("update-ref", intent["ref"], substitute, commit)
        data.update(commit_intent=intent, commit=substitute)
        journal.update(intent=intent, commit=substitute)
        workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
        workflow.store.checkpoint(rid, key + "/plan-git", journal)
        retained.update(ref=ref, data=data, journal=journal, calls=list(calls), controller=controller, commit=substitute)
        def no_git_write(*args, **kwargs):
            pytest.fail("Coherent plan evidence replacement must refuse without Git writes")
        monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
        monkeypatch.setattr(CandidateGit, "commit", no_git_write)
        with pytest.raises(StateConflict):
            await owner.commit_plan_candidate(run, key)
        assert workflow.authoring.candidates.record(ref) == data
        assert workflow.store.get(rid, key + "/plan-git") == journal
        assert controller.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip() == substitute
        assert git(workflow.project, "rev-parse", "HEAD") == head
        assert (workflow.project / ".git/index").read_bytes() == index
        assert calls == retained["calls"] and len(writes) == len(reviews) == 1
        raise asyncio.CancelledError("Coherent wrong plan object remains retained but unconsumable")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert retained


async def test_prechecked_plan_downgrade_refuses_before_protection_or_authorization(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, protected=True)
    rid, key = value["rid"], value["key"]
    candidates = workflow.authoring.candidates
    precheck, retained = candidates.precheck, {}
    def after_precheck(ref, **kwargs):
        result = precheck(ref, **kwargs)
        if candidates.record(ref)["spec"]["contracts"].get("delivery_plan_reentry"):
            retained.update(ref=ref)
            raise asyncio.CancelledError("Real original precheck published before protection selection")
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.review_plan_proposal(run, key)
    monkeypatch.setattr(candidates, "precheck", after_precheck)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    ref = retained["ref"]
    data = candidates.record(ref)
    assert data["status"] == "PRECHECKED" and not data.get("execution_gate")
    preimage = workflow.artifacts.json(data["precheck"])
    assert preimage["protected_paths"]
    preimage["protected_paths"] = []
    data["precheck"] = workflow.artifacts.put(preimage, "candidate_precheck")
    workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
    before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
    def no_authorization(actual, *args, **kwargs):
        if actual.id == ref.id:
            pytest.fail("Downgraded original precheck must fail before execution authorization")
        return authorize(actual, *args, **kwargs)
    authorize = candidates.authorize_execution
    monkeypatch.setattr(candidates, "authorize_execution", no_authorization)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert candidates.record(ref) == data
    assert calls == before_calls and len(writes) == 1 and not reviews
    assert workflow.store.task_origin_state(rid) == rounds
    assert workflow.store.get(rid, key + "/plan-review") is None
    assert workflow.store.get(rid, key + "/plan-protection-input") is None


async def test_plan_execution_authorization_cas_rejects_changed_original_precheck(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    candidates = workflow.authoring.candidates
    authorize, retained = candidates.authorize_execution, {}
    def replace_before_publication(ref, **kwargs):
        if candidates.record(ref)["spec"]["contracts"].get("delivery_plan_reentry"):
            publication = kwargs["publication"]
            assert publication is not None
            def drift(actual, after, receipt):
                data = candidates.record(ref)
                changed = workflow.artifacts.json(data["precheck"])
                assert changed["protected_paths"] == []
                changed["protected_paths"] = ["docs/aa2/plan.md"]
                data["precheck"] = workflow.artifacts.put(changed, "candidate_precheck")
                workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, data)
                retained.update(ref=ref, data=data, calls=list(calls), rounds=workflow.store.task_origin_state(rid))
                return publication(actual, after, receipt)
            kwargs["publication"] = drift
        return authorize(ref, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.review_plan_proposal(run, key)
    monkeypatch.setattr(candidates, "authorize_execution", replace_before_publication)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert candidates.record(retained["ref"]) == retained["data"]
    assert retained["data"]["status"] == "PRECHECKED" and not retained["data"].get("execution_gate")
    assert calls == retained["calls"] and len(writes) == 1 and not reviews
    assert workflow.store.task_origin_state(rid) == retained["rounds"]
    assert workflow.store.get(rid, key + "/plan-review") is None


@pytest.mark.parametrize("boundary", ["storage_await", "native_prespawn"])
async def test_plan_protection_dispatch_rechecks_owner_after_last_await(tmp_path, monkeypatch, boundary):
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.delivery_design_reentry import require_plan_dispatch
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, protected=True)
    rid, key = value["rid"], value["key"]
    storage, invoke, retained = workflow._storage_boundary, workflow.agent.invoke, {}
    def typed_protection():
        producer = workflow.store.get(rid, key + "/plan-writer-input")
        if producer:
            data = workflow.store.get(rid, "workspace-candidate/" + producer["candidate"]["id"])
            if data.get("protection_request") and data["status"] == "PRECHECKED":
                ref = CandidateRef.model_validate(data["ref"])
                workflow.authoring.candidates.verify_seal(ref, ref.seal)
                return ref
        return None
    def drift(ref):
        retained.update(ref=ref, calls=list(calls), rounds=workflow.store.task_origin_state(rid))
        workflow.store.update(rid, replans=47)
    async def last_storage(run, purpose, **kwargs):
        await storage(run, purpose, **kwargs)
        if boundary == "storage_await" and purpose == "provider":
            ref = typed_protection()
            if ref is not None:
                drift(ref)
    async def native_hook(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        ref = typed_protection()
        if boundary == "native_prespawn" and ref is not None and operation.startswith("candidate-protection/"):
            assert access.mode == "read_only" and access.purpose == "protection_review" and access.candidate == ref
            drift(ref)
            require_plan_dispatch(stage, work, run, operation, access, context=context, schema=schema)
            pytest.fail("Late owner drift must refuse before the native spawn boundary")
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.review_plan_proposal(run, key)
    monkeypatch.setattr(workflow, "_storage_boundary", last_storage)
    monkeypatch.setattr(workflow.agent, "invoke", native_hook)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict) as caught:
        await workflow.start(run_id=rid)
    assert retained, str(caught.value)
    assert calls == retained["calls"] and len(writes) == 1 and not reviews
    ref = retained["ref"]
    assert workflow.authoring.candidates.record(ref)["status"] == "PRECHECKED"
    assert not workflow.authoring.candidates.record(ref).get("execution_gate")
    assert workflow.store.get(rid, "invocation/candidate-protection/" + ref.id + "/" + ref.seal["hash"]) is None
    assert workflow.store.run(rid)["data"]["replans"] == 47
    assert workflow.store.task_origin_state(rid) == retained["rounds"]
    assert workflow.store.get(rid, key + "/plan-review") is None


@pytest.mark.parametrize("damage", ["invocation_missing", "artifact_missing"])
async def test_plan_protection_gate_before_authorization_never_reissues_lost_response(tmp_path, monkeypatch, damage):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, protected=True)
    rid, key = value["rid"], value["key"]
    candidates = workflow.authoring.candidates
    authorize, retained = candidates.authorize_execution, {}
    def after_gate(ref, **kwargs):
        data = candidates.record(ref)
        if data["spec"]["contracts"].get("delivery_plan_reentry"):
            assert workflow.store.get(rid, key + "/plan-protection-input")
            assert data["gates"]["protection"] == data["protection_observation"]
            retained.update(ref=ref, data=data)
            raise asyncio.CancelledError("Actual protection gate persisted before execution authorization")
        return authorize(ref, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.review_plan_proposal(run, key)
    monkeypatch.setattr(candidates, "authorize_execution", after_gate)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    ref, data = retained["ref"], retained["data"]
    assert data["status"] == "PRECHECKED" and not data.get("execution_gate")
    proof = workflow.artifacts.json(data["gates"]["protection"])
    name = "invocation/" + proof["operation"]
    saved = workflow.store.get(rid, name)
    if damage == "invocation_missing":
        workflow.store.checkpoint(rid, name, None)
    else:
        artifact = saved["artifact"]
        path = workflow.artifacts.root / artifact["hash"][:2] / artifact["hash"]
        path.unlink()
    before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
    invoke = workflow.agent.invoke
    async def no_repeat(stage, context, schema, work, run, operation, *args, **kwargs):
        if operation == proof["operation"]:
            pytest.fail("Completed actual protection producer must never be reissued")
        return await invoke(stage, context, schema, work, run, operation, *args, **kwargs)
    monkeypatch.setattr(workflow.agent, "invoke", no_repeat)
    monkeypatch.setattr(candidates, "authorize_execution", authorize)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert candidates.record(ref) == data
    assert calls == before_calls and len(writes) == 1 and not reviews
    assert workflow.store.task_origin_state(rid) == rounds
    assert workflow.store.get(rid, key + "/plan-review") is None
    assert workflow.store.get(rid, key + "/plan-git") is None
    if damage == "invocation_missing":
        assert workflow.store.get(rid, name) is None
    else:
        assert not path.exists()


async def test_design_impact_prepares_actual_standard_activation_journal(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        plan, rounds = workflow.store.get(rid, "plan"), workflow.store.task_origin_state(rid)
        prepared = await owner.prepare_plan_activation(run, key)
        journal = prepared["journal"]
        assert journal["phase"] == "prepared" and journal["previous_plan"] == plan
        assert journal["output_protocol"] == "workspace-files-v1"
        assert journal["review"] == workflow.artifacts.json(workflow.store.get(rid, key + "/plan-review"))["review"]
        assert workflow.artifacts.json(workflow.store.get(rid, key + "/plan-activation-input")) == prepared
        assert journal["affected"] == prepared["controller_impact"]["affected"]
        assert journal["reopen"] == prepared["controller_impact"]["repair"]
        before_calls = list(calls)
        assert await owner.prepare_plan_activation(run, key) == prepared
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.get(rid, "plan") == plan and workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, "plan_revision/journal/" + prepared["journal_id"]) is None
        assert workflow.store.get(rid, "plan_revision/pending-handoff") is None
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Actual standard journal validators passed; no partial global activation")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_impact_activates_through_normal_store_cas_and_replays_readonly(tmp_path, monkeypatch):
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        before_plan = workflow.store.get(rid, "plan")
        rounds = workflow.store.task_origin_state(rid)
        replans = workflow.store.run(rid)["data"]["replans"]
        integration = Path(value["pending"]["integration"])
        head = git(integration, "rev-parse", "HEAD")
        activated = await owner.activate_plan(run, key)
        assert activated["phase"] == "activated" and activated["previous_plan"] == before_plan
        assert workflow.store.get(rid, "plan") == activated["plan"]
        assert workflow.store.get(rid, "plan_revision/current")["revision"] == activated["base_revision"] + 1
        assert workflow.store.get(rid, "plan_revision/pending-handoff")["candidate"] == activated["candidate"]
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.run(rid)["data"]["replans"] == replans
        assert git(integration, "rev-parse", "HEAD") == head
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert len(writes) == len(reviews) == 1
        before_calls = list(calls)
        def no_reactivation(*args, **kwargs):
            pytest.fail("Completed normal activation must consume its exact producer read-only")
        monkeypatch.setattr(workflow.store, "activate_plan_patch", no_reactivation)
        assert await owner.activate_plan(run, key) == activated
        assert calls == before_calls
        owner.require_current(rid, key)
        raise asyncio.CancelledError("Actual normal plan activated; controlled Git handoff and task continuity next")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("drift", ["budget", "answer", "review_artifact"])
async def test_design_plan_activation_refuses_drift_before_normal_store_begin(tmp_path, monkeypatch, drift):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    activate, retained = workflow.store.activate_plan_patch, {}
    def before_begin(run, identity):
        retained.update(plan=workflow.store.get(rid, "plan"), rounds=workflow.store.task_origin_state(rid),
                        calls=list(calls), identity=identity)
        if drift == "budget":
            workflow.store.update(rid, replans=47)
        elif drift == "answer":
            question = workflow.store.request(rid, "design/0", "Concurrent requirement", "fixture-source")
            workflow.store.answer(question["id"], "Preserve this submitted requirement")
            retained["question"] = question["id"]
        else:
            review = workflow.artifacts.json(workflow.store.get(rid, key + "/plan-review"))
            pointer = review["invocation"]["artifact"]
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            path.unlink()
            retained["path"] = path
        return activate(run, identity)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.activate_plan(run, key)
    monkeypatch.setattr(workflow.store, "activate_plan_patch", before_begin)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained
    assert workflow.store.get(rid, "plan") == retained["plan"]
    assert workflow.store.task_origin_state(rid) == retained["rounds"]
    assert calls == retained["calls"] and len(writes) == len(reviews) == 1
    assert workflow.store.get(rid, key + "/plan-activation") is None
    assert workflow.store.get(rid, "plan_revision/journal/" + retained["identity"])["phase"] == "prepared"
    assert workflow.store.get(rid, "plan_revision/pending-handoff") is None
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    if drift == "budget":
        assert workflow.store.run(rid)["data"]["replans"] == 47
    elif drift == "answer":
        assert workflow.store.question(retained["question"])["answer"] == "Preserve this submitted requirement"
    else:
        assert not retained["path"].exists()


async def test_design_plan_activation_after_transaction_restart_reuses_exact_outcome(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    activate, completed, results = workflow.store.activate_plan_patch, [], []
    def after_transaction(run, identity):
        activate(run, identity)
        completed.append(workflow.store.get(rid, "plan_revision/journal/" + identity))
        raise asyncio.CancelledError("Actual activation and own receipt committed before coordinator return")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        results.append(await owner.activate_plan(run, key))
        raise asyncio.CancelledError("Activated producer consumed without repeating normal activation")
    monkeypatch.setattr(workflow.store, "activate_plan_patch", after_transaction)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(completed) == 1 and not results
    before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
    replans = workflow.store.run(rid)["data"]["replans"]
    def no_reactivation(*args, **kwargs):
        pytest.fail("A completed normal Store transaction cannot be replayed")
    monkeypatch.setattr(workflow.store, "activate_plan_patch", no_reactivation)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results == [completed[0], completed[0]] and completed[0]["phase"] == "activated"
    assert calls == before_calls and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == rounds and workflow.store.run(rid)["data"]["replans"] == replans
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


async def test_design_plan_activation_retains_actual_pending_task_snapshot_and_budget(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, retained_task=True)
    rid, key = value["rid"], value["key"]
    original = value["retained_task"]
    task_id, source = original["id"], original["candidate"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        assert task_id not in workflow.store.get(rid, "develop/done")
        assert workflow.store.get(rid, "develop/task/" + task_id) == original["saved"]
        activated = await owner.activate_plan(run, key)
        snapshot = activated["snapshots"][task_id]
        assert isinstance(snapshot, dict) and snapshot["candidate"] == source.model_dump()
        assert snapshot["state_hash"] == digest(original["saved"])
        assert snapshot["source_hash"] == original["saved"]["source_hash"]
        assert snapshot["workspace"] == source.source
        assert task_id in activated["affected"] and task_id not in activated["reopen"]
        saved = workflow.store.get(rid, "develop/task/" + task_id)
        assert saved["phase"] == "reverify" and saved["previous_evidence"] == original["saved"]
        assert saved["candidate"] == source.model_dump()
        assert workflow.store.get(rid, "task_state/" + task_id)["implementation"] == "accepted"
        assert workflow.store.task_origin_state(rid) == original["rounds"]
        workflow.authoring.candidates.verify_seal(source, source.seal)
        assert len(writes) == len(reviews) == 1
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Actual pending retained source snapshotted without a new task writer or round")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_plan_normal_handoff_uses_actual_commit_without_task_or_delivery_publication(tmp_path, monkeypatch):
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    original_head = git(workflow.project, "rev-parse", "HEAD")
    original_index = (workflow.project / ".git/index").read_bytes()
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        ref, commit = await owner.handoff_plan_candidate(run, key)
        data = workflow.authoring.candidates.record(ref)
        integration = Path(value["pending"]["integration"])
        assert data["status"] == "INTEGRATED" and data["handoff_receipt"]["status"] == "completed"
        assert git(integration, "rev-parse", "HEAD") == commit
        before_calls = list(calls)
        handoff = workflow.workspaces.handoff_candidate
        def no_ff(*args, **kwargs):
            pytest.fail("Completed handoff is read-only and must never FF again")
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_ff)
        assert await owner.handoff_plan_candidate(run, key) == (ref, commit)
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", handoff)
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, "plan_revision/pending-handoff") is not None
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert git(workflow.project, "rev-parse", "HEAD") == original_head
        assert (workflow.project / ".git/index").read_bytes() == original_index
        owner.require_current(rid, key)
        raise asyncio.CancelledError("Actual normal plan FF; consumer publication and task continuity remain")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_plan_handoff_real_ff_before_candidate_save_reconciles_without_second_merge(tmp_path, monkeypatch):
    import auto_agents_2.workspace as workspace_module
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    put, cuts, results = workflow.store._put, [], []
    def after_ff(db, run, name, data):
        if name.startswith("workspace-candidate/") and isinstance(data, dict) and data.get("spec", {}).get("contracts", {}).get("delivery_plan_reentry"):
            if data.get("status") == "INTEGRATED":
                assert git(Path(data["handoff_intent"]["target"]), "rev-parse", "HEAD") == data["commit"]
                cuts.append(data)
                raise asyncio.CancelledError("Actual plan FF completed before candidate receipt save")
        return put(db, run, name, data)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        results.append(await owner.handoff_plan_candidate(run, key))
        raise asyncio.CancelledError("Exact FF afterimage reconciled; consumers still pending")
    monkeypatch.setattr(workflow.store, "_put", after_ff)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(cuts) == 1 and not results
    ref = cuts[0]["ref"]
    data = workflow.store.get(rid, "workspace-candidate/" + ref["id"])
    assert data["status"] == "COMMITTED" and data.get("handoff_intent") and not data.get("handoff_receipt")
    before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
    monkeypatch.setattr(workflow.store, "_put", put)
    original_git = workspace_module.git
    def no_repeat_merge(root, *args, **kwargs):
        if "merge" in args:
            pytest.fail("Known FF afterimage cannot run another merge")
        return original_git(root, *args, **kwargs)
    monkeypatch.setattr(workspace_module, "git", no_repeat_merge)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results[0] == results[1] and results[0][0].model_dump() == ref
    assert calls == before_calls and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == rounds
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("damage", ["rollback", "handoff_artifact", "git_input", "review_invocation"])
async def test_completed_plan_handoff_rejects_rollback_and_lost_producers_readonly(tmp_path, monkeypatch, damage):
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        ref, commit = await owner.handoff_plan_candidate(run, key)
        data = workflow.authoring.candidates.record(ref)
        intent = data["handoff_intent"]
        integration = Path(intent["target"])
        if damage == "rollback":
            assert git(integration, "rev-parse", intent["before"] + "^{tree}") == intent["tree"]
            # This fixture's no-op plan preserves files/index. Change only the
            # owned test branch HEAD, without reset/checkout or overwriting files.
            git(integration, "update-ref", "HEAD", intent["before"], commit)
        elif damage == "review_invocation":
            record = workflow.artifacts.json(workflow.store.get(rid, key + "/plan-review"))
            name = "invocation/" + record["authority"]["operation"]
            row = workflow.store.get(rid, name)
            workflow.store.checkpoint(rid, name, {**row, "provider_receipt": {"replacement": "Preserve newer review producer"}})
        else:
            suffix = "/plan-handoff-input" if damage == "handoff_artifact" else "/plan-git-input"
            pointer = workflow.store.get(rid, key + suffix)
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            path.unlink()
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        head = git(integration, "rev-parse", "HEAD")
        def no_ff(*args, **kwargs):
            pytest.fail("Completed handoff damage must refuse read-only, never repeat Git")
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_ff)
        with pytest.raises(StateConflict):
            await owner.handoff_plan_candidate(run, key)
        assert git(integration, "rev-parse", "HEAD") == head
        assert workflow.authoring.candidates.record(ref) == data
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        if damage == "review_invocation":
            assert workflow.store.get(rid, name)["provider_receipt"] == {"replacement": "Preserve newer review producer"}
        elif damage != "rollback":
            assert not path.exists()
        raise asyncio.CancelledError("Completed plan handoff refuses changed/lost original evidence without replay")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("damage", ["design_git_input_missing", "design_git_input_corrupt", "design_private_ref"])
async def test_completed_plan_handoff_still_requires_original_design_git_chain(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        ref, commit = await owner.handoff_plan_candidate(run, key)
        data = workflow.authoring.candidates.record(ref)
        integration = Path(data["handoff_intent"]["target"])
        assert data["status"] == "INTEGRATED" and git(integration, "rev-parse", "HEAD") == commit
        if damage == "design_private_ref":
            original = workflow.store.get(rid, key + "/design-git")
            source = CandidateRef.model_validate(workflow.artifacts.json(
                workflow.store.get(rid, key + "/design-handoff-input"))["before"]["ref"])
            controller = CandidateGit(workflow.project, Path(source.source), workflow.store.root / "candidate-control" / rid / source.id)
            controller.run("update-ref", original["intent"]["ref"], commit, original["commit"])
        else:
            pointer = workflow.store.get(rid, key + "/design-git-input")
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            if damage.endswith("missing"):
                path.unlink()
            else:
                path.write_text("Preserve corrupted original design Git input")
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        def no_ff(*args, **kwargs):
            pytest.fail("Broken inherited design producer must refuse without any stage FF")
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_ff)
        with pytest.raises(StateConflict):
            await owner.handoff_plan_candidate(run, key)
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.authoring.candidates.record(ref) == data
        assert workflow.store.task_origin_state(rid) == rounds
        assert git(integration, "rev-parse", "HEAD") == commit
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        if damage == "design_private_ref":
            assert controller.run("for-each-ref", "--format=%(objectname)", original["intent"]["ref"]).decode().strip() == commit
        elif damage.endswith("missing"):
            assert not path.exists()
        else:
            assert path.read_text() == "Preserve corrupted original design Git input"
        raise asyncio.CancelledError("Original design proof remains required after completed plan FF")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_plan_publishes_through_normal_handoff_store_and_consumes_as_current_plan(tmp_path, monkeypatch):
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        published = await owner.publish_plan(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        journal = workflow.store.get(rid, activation["journal_key"])
        pending = workflow.store.get(rid, "candidate/plan")
        assert journal["handoff_completed"] and journal["plan"] == published
        assert workflow.store.get(rid, "plan_revision/pending-handoff") is None
        assert pending["metadata"] == published and pending["integrated"]
        assert pending["delivery_design_reentry"] == key
        assert git(Path(journal["integration"]), "rev-parse", "HEAD") == pending["commit"]
        assert workflow.store.get(rid, key + "/plan-publication-history")["candidate_plan_wire"] is not None
        before_calls = list(calls)
        finish = workflow.store.finish_plan_candidate_handoff
        def no_republication(*args, **kwargs):
            pytest.fail("Completed normal plan publication is consumed read-only")
        monkeypatch.setattr(workflow.store, "finish_plan_candidate_handoff", no_republication)
        assert await owner.publish_plan(run, key) == published
        assert await workflow._candidate_plan(rid, Path(journal["integration"]), {}, None) == published
        monkeypatch.setattr(workflow.store, "finish_plan_candidate_handoff", finish)
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert workflow.store.get(rid, workflow.store.get(rid, key + "/plan-permission")["permit"])["phase"] == "started"
        raise asyncio.CancelledError("Normal plan consumers published; exact task followup authority still required")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_integrated_design_plan_cannot_replace_source_and_remove_owner_marker(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.publish_plan(run, key)
        pending = workflow.store.get(rid, "candidate/plan")
        design = workflow.store.get(rid, "candidate/design")
        # This is another real sealed/accepted source, not a fabricated receipt.
        pending["candidate"] = design["candidate"]
        pending.pop("delivery_design_reentry")
        workflow.store.checkpoint(rid, "candidate/plan", pending)
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        with pytest.raises(StateConflict):
            await workflow._candidate_plan(rid, Path(value["pending"]["integration"]), {}, None)
        assert workflow.store.get(rid, "candidate/plan") == pending
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        raise asyncio.CancelledError("Actual acceptance metadata binds integrated planning to its own source")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("drift", ["consumer", "budget", "answer"])
async def test_design_plan_publication_refuses_before_store_transaction_drift(tmp_path, monkeypatch, drift):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    finish, retained = workflow.store.finish_plan_candidate_handoff, {}
    def before_transaction(run, pointer, journal, candidate, **kwargs):
        retained.update(pointer=pointer, journal=journal, candidate_plan=workflow.store.get(rid, "candidate/plan"),
                        calls=list(calls), rounds=workflow.store.task_origin_state(rid))
        if drift == "consumer":
            replacement = {**retained["candidate_plan"], "concurrent": "Preserve new plan consumer"}
            workflow.store.checkpoint(rid, "candidate/plan", replacement)
            retained["replacement"] = replacement
        elif drift == "budget":
            workflow.store.update(rid, replans=47)
        else:
            question = workflow.store.request(rid, "design/0", "Concurrent publication answer", "fixture-source")
            workflow.store.answer(question["id"], "Preserve submitted publication requirement")
            retained["question"] = question["id"]
        return finish(run, pointer, journal, candidate, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.publish_plan(run, key)
    monkeypatch.setattr(workflow.store, "finish_plan_candidate_handoff", before_transaction)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained
    assert workflow.store.get(rid, key + "/plan-publication") is None
    assert workflow.store.get(rid, key + "/plan-publication-history") is None
    assert workflow.store.get(rid, "plan_revision/pending-handoff") == retained["pointer"]
    assert workflow.store.get(rid, retained["pointer"]["journal"]) == retained["journal"]
    assert workflow.store.get(rid, "candidate/plan") == retained.get("replacement", retained["candidate_plan"])
    assert calls == retained["calls"] and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == retained["rounds"]
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    if drift == "budget":
        assert workflow.store.run(rid)["data"]["replans"] == 47
    elif drift == "answer":
        assert workflow.store.question(retained["question"])["answer"] == "Preserve submitted publication requirement"


@pytest.mark.parametrize("replacement", [None, {}])
async def test_published_plan_missing_consumer_never_falls_back_to_initial_author(tmp_path, monkeypatch, replacement):
    from auto_agents_2.workspace import CandidateGit
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.publish_plan(run, key)
        producer = workflow.store.get(rid, key + "/plan-publication")
        workflow.store.checkpoint(rid, "candidate/plan", replacement)
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        def forbidden(*args, **kwargs):
            pytest.fail("Lost published consumer must fail before checkpoint/Git/author")
        monkeypatch.setattr(workflow.workspaces, "checkpoint", forbidden)
        monkeypatch.setattr(workflow.authoring, "generate", forbidden)
        monkeypatch.setattr(CandidateGit, "run", forbidden)
        with pytest.raises(StateConflict):
            await workflow._candidate_plan(rid, Path(value["pending"]["integration"]), {}, None)
        assert workflow.store.get(rid, "candidate/plan") == replacement
        assert workflow.store.get(rid, key + "/plan-publication") == producer
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        raise asyncio.CancelledError("Retained accepted-plan association prevents fallback author")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_published_plan_rejects_completed_candidate_downgrade_without_reconciliation(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.publish_plan(run, key)
        saved = workflow.artifacts.json(workflow.store.get(rid, key + "/plan-handoff-input"))
        before = saved["before"]
        modified = {**before, "handoff_intent": saved["intent"]}
        assert modified["status"] == "COMMITTED" and "handoff_receipt" not in modified
        workflow.store.checkpoint(rid, "workspace-candidate/" + before["ref"]["id"], modified)
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        def no_ff(*args, **kwargs):
            pytest.fail("Published candidate cannot return to pending reconciliation")
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_ff)
        with pytest.raises(StateConflict):
            await owner.publish_plan(run, key)
        with pytest.raises(StateConflict):
            await workflow._candidate_plan(rid, Path(value["pending"]["integration"]), {}, None)
        assert workflow.store.get(rid, "workspace-candidate/" + before["ref"]["id"]) == modified
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        raise asyncio.CancelledError("Completed publication requires the exact completed candidate postimage")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("selector", ["review", "protocol"])
async def test_published_plan_review_field_removal_cannot_hide_immutable_source_owner(tmp_path, monkeypatch, selector):
    from auto_agents_2.workspace import CandidateGit
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.publish_plan(run, key)
        marker = workflow.store.get(rid, "authority/accepted/plan")
        authority = workflow.store.get(rid, marker["review_key"])
        if selector == "review":
            authority["review"].pop("design_impact")
            workflow.store.checkpoint(rid, marker["review_key"], authority)
        else:
            plan = workflow.store.get(rid, "plan")
            plan.pop("output_protocol")
            workflow.store.checkpoint(rid, "plan", plan)
        workflow.store.checkpoint(rid, "candidate/plan", None)
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        def forbidden(*args, **kwargs):
            pytest.fail("Mutable review shape cannot enable a fallback checkpoint/Git/author")
        monkeypatch.setattr(workflow.workspaces, "checkpoint", forbidden)
        monkeypatch.setattr(workflow.authoring, "generate", forbidden)
        monkeypatch.setattr(CandidateGit, "run", forbidden)
        with pytest.raises(StateConflict):
            await workflow._candidate_plan(rid, Path(value["pending"]["integration"]), {}, None)
        assert workflow.store.get(rid, marker["review_key"]) == authority
        assert workflow.store.get(rid, "candidate/plan") is None
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        raise asyncio.CancelledError("Document/baseline owner remains protected despite removed review fields")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_plan_publication_transaction_restart_never_republishes_or_ff(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    finish, completed, results = workflow.store.finish_plan_candidate_handoff, [], []
    def after_transaction(*args, **kwargs):
        finish(*args, **kwargs)
        completed.append(workflow.store.get(rid, "plan"))
        raise asyncio.CancelledError("Normal plan publication transaction completed before coordinator return")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        results.append(await owner.publish_plan(run, key))
        raise asyncio.CancelledError("Normal integrated plan completion consumed read-only")
    monkeypatch.setattr(workflow.store, "finish_plan_candidate_handoff", after_transaction)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(completed) == 1 and not results
    assert workflow.store.get(rid, "plan_revision/pending-handoff") is None
    before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
    def forbidden(*args, **kwargs):
        pytest.fail("Completed normal publication cannot invoke another publication/FF/author")
    monkeypatch.setattr(workflow.store, "finish_plan_candidate_handoff", forbidden)
    monkeypatch.setattr(workflow.workspaces, "handoff_candidate", forbidden)
    monkeypatch.setattr(workflow.authoring, "generate", forbidden)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results == [completed[0], completed[0]]
    assert calls == before_calls and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == rounds
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


@pytest.mark.parametrize("damage", ["review_artifact", "original_wire"])
async def test_completed_plan_publication_rejects_missing_original_objects_without_replay(tmp_path, monkeypatch, damage):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.publish_plan(run, key)
        publication = workflow.store.get(rid, key + "/plan-publication")
        if damage == "original_wire":
            pointer = publication["history"]["candidate_plan_wire"]
        else:
            pointer = workflow.artifacts.json(workflow.store.get(rid, key + "/plan-review"))["invocation"]["artifact"]
        path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
        path.unlink()
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        def forbidden(*args, **kwargs):
            pytest.fail("Missing known completed production evidence cannot rerun publication/FF/author")
        monkeypatch.setattr(workflow.store, "finish_plan_candidate_handoff", forbidden)
        monkeypatch.setattr(workflow.workspaces, "handoff_candidate", forbidden)
        monkeypatch.setattr(workflow.authoring, "generate", forbidden)
        with pytest.raises(StateConflict):
            await owner.publish_plan(run, key)
        with pytest.raises(StateConflict):
            await workflow._candidate_plan(rid, Path(value["pending"]["integration"]), {}, None)
        assert not path.exists()
        assert workflow.store.get(rid, key + "/plan-publication") == publication
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        raise asyncio.CancelledError("Completed publication preserves missing original evidence and blocks reuse")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_plan_completes_original_normal_patch_permit_without_task_authority(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        outcome = await owner.complete_plan(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        permission = activation["after"][key + "/plan-permission"]["permit"]
        permit = workflow.store.get(rid, permission)
        assert permit["phase"] == "completed" and permit["outcome"] == outcome
        assert outcome == {"status": "applied", "plan_revision": 2}
        assert isinstance(outcome["plan_revision"], int)
        assert permit["outcome_hash"] == digest(outcome)
        cycle = workflow.store.get(rid, "recovery/cycles/" + permit["cycle_id"])
        assert cycle["phase"] == "completed" and cycle["outcomes"] == outcome
        assert workflow.recovery_policy.completed_outcome(rid, permission) == outcome
        before_calls = list(calls)
        before_completion = workflow.store.get(rid, key + "/plan-completion")
        assert await owner.complete_plan(run, key) == outcome
        assert workflow.store.get(rid, key + "/plan-completion") == before_completion
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        assert workflow.store.get(rid, key + "/task-followup") is None
        raise asyncio.CancelledError("Normal PlanPatch terminal result only; no task grant or new implementation")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("field", ["permit", "cycle", "budget"])
async def test_design_plan_completion_cas_preserves_newer_control_preimages(tmp_path, monkeypatch, field):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    checkpoints, retained = workflow.store.checkpoints, {}
    def before_complete(run, updates, **kwargs):
        permission = workflow.store.get(rid, key + "/plan-permission")
        permit_key = permission["permit"] if permission else ""
        if permit_key in updates and updates[permit_key].get("phase") == "completed":
            permit = workflow.store.get(rid, permit_key)
            cycle_key = "recovery/cycles/" + permit["cycle_id"]
            retained.update(permit_key=permit_key, permit=permit, cycle_key=cycle_key,
                cycle=workflow.store.get(rid, cycle_key), calls=list(calls), rounds=workflow.store.task_origin_state(rid))
            if field == "budget":
                workflow.store.update(rid, replans=47)
            else:
                name = permit_key if field == "permit" else cycle_key
                replacement = {**workflow.store.get(rid, name), "concurrent": "Preserve newer completion control"}
                workflow.store.checkpoint(rid, name, replacement)
                retained.update(name=name, replacement=replacement)
        return checkpoints(run, updates, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.complete_plan(run, key)
    monkeypatch.setattr(workflow.store, "checkpoints", before_complete)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained
    assert workflow.store.get(rid, key + "/plan-completion") is None
    assert workflow.store.get(rid, key + "/plan-publication") is not None
    assert workflow.store.get(rid, retained["permit_key"])["phase"] == "started"
    assert workflow.store.get(rid, retained["cycle_key"]) == (
        retained["replacement"] if field == "cycle" else retained["cycle"])
    assert calls == retained["calls"] and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == retained["rounds"]
    if field == "budget":
        assert workflow.store.run(rid)["data"]["replans"] == 47
    else:
        assert workflow.store.get(rid, retained["name"]) == retained["replacement"]
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


async def test_design_plan_completion_after_transaction_restart_preserves_terminal_once(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    checkpoints, completed, results = workflow.store.checkpoints, [], []
    def after_complete(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        permission = workflow.store.get(rid, key + "/plan-permission")
        if permission and permission["permit"] in updates and updates[permission["permit"]].get("phase") == "completed":
            completed.append(workflow.store.get(rid, key + "/plan-completion"))
            raise asyncio.CancelledError("Actual permit/cycle/producer committed before coordinator return")
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        results.append(await owner.complete_plan(run, key))
        raise asyncio.CancelledError("Known normal PlanPatch completion consumed read-only")
    monkeypatch.setattr(workflow.store, "checkpoints", after_complete)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(completed) == 1 and not results
    before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
    def no_recompletion(run, updates, **kwargs):
        permission = workflow.store.get(rid, key + "/plan-permission")
        if permission and permission["permit"] in updates:
            pytest.fail("Completed normal action cannot be charged or completed again")
        return checkpoints(run, updates, **kwargs)
    monkeypatch.setattr(workflow.store, "checkpoints", no_recompletion)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results == [completed[0]["outcome"], completed[0]["outcome"]]
    assert workflow.store.get(rid, key + "/plan-completion") == completed[0]
    assert calls == before_calls and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == rounds
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]


async def test_design_task_transition_binds_original_design_and_actual_plan_without_task_acceptance(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        transition = await owner.task_transition(run, key)
        sources = transition["sources"]
        assert sources["before"]["design"] != sources["design"]["design"] == sources["after"]["design"]
        assert sources["before"]["plan"] == sources["design"]["plan"] != sources["after"]["plan"]
        assert sources["after"] == workflow.authority.identity(rid)
        activation = workflow.store.get(rid, key + "/plan-activation")
        task = activation["journal"]["plan"]["tasks"][0]
        task_id = task["id"]
        previous = activation["before"]["develop/task/" + task_id]
        snapshot = activation["journal"]["snapshots"][task_id]
        assert snapshot["state_hash"] == digest(previous)
        assert snapshot["candidate"] == previous["candidate"] and snapshot["source_hash"] == previous["source_hash"]
        row = transition["tasks"][task_id]
        assert previous["authority_sources"] == sources["before"]
        assert row["before"] == row["after"] == task and row["method_contract_unchanged"]
        assert row["previous_record_hash"] == digest(previous)
        assert row["disposition"] in {"retain", "recheck"} and not transition["controller_impact"]["repair"]
        assert workflow.artifacts.json(workflow.store.get(rid, key + "/task-transition")) == transition
        before_calls = list(calls)
        assert await owner.task_transition(run, key) == transition
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, key + "/task-followup") is None
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Exact mapping recorded, original task evidence and fresh task permission still required")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("field", ["budget", "history"])
async def test_design_task_transition_final_cas_preserves_changed_mapping_inputs(tmp_path, monkeypatch, field):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    put, retained = workflow.artifacts.put, {}
    def after_object(body, kind="document"):
        result = put(body, kind)
        if kind == "delivery_design_task_transition":
            retained.update(pointer=result, calls=list(calls), rounds=workflow.store.task_origin_state(rid))
            if field == "budget":
                workflow.store.update(rid, replans=47)
            else:
                activation = workflow.store.get(rid, key + "/plan-activation")
                name = "plan_revision/history/" + str(activation["journal"]["base_revision"])
                history = workflow.store.get(rid, name)
                history["concurrent"] = "Preserve replaced task history"
                workflow.store.checkpoint(rid, name, history)
                retained.update(name=name, history=history)
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.task_transition(run, key)
    monkeypatch.setattr(workflow.artifacts, "put", after_object)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained
    assert workflow.store.get(rid, key + "/task-transition") is None
    assert workflow.artifacts.json(retained["pointer"])
    assert calls == retained["calls"] and len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid) == retained["rounds"]
    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
    if field == "budget":
        assert workflow.store.run(rid)["data"]["replans"] == 47
    else:
        assert workflow.store.get(rid, retained["name"]) == retained["history"]


@pytest.mark.parametrize("damage", [None, "mapping_object", "transition_pointer", "journal_marker"])
async def test_normal_patch_transition_consumes_exact_separate_design_bridge(tmp_path, monkeypatch, damage):
    from auto_agents_2.recovery import FailureRecord
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        mapping = await owner.task_transition(run, key)
        permission = workflow.store.get(rid, key + "/plan-permission")
        failure = FailureRecord.model_validate(permission["failure"])
        before_calls, rounds = list(calls), workflow.store.task_origin_state(rid)
        transition = workflow.authority.patch_transition(rid, {"attempt": 1}, failure)
        assert transition["before"] == mapping["sources"]["design"]
        assert transition["after"] == mapping["sources"]["after"]
        assert transition["before"] != mapping["sources"]["before"]
        assert transition["design_transition"] == workflow.store.get(rid, key + "/task-transition")
        assert workflow.authority.valid_transition(rid, failure, transition)
        if damage == "mapping_object":
            pointer = transition["design_transition"]
            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
            path.unlink()
            with pytest.raises(StateConflict):
                workflow.authority.patch_transition(rid, {"attempt": 1}, failure)
            with pytest.raises(StateConflict):
                workflow.authority.valid_transition(rid, failure, transition)
            assert not path.exists()
        elif damage == "transition_pointer":
            changed = {**transition, "design_transition": workflow.store.get(rid, key + "/plan-review")}
            assert not workflow.authority.valid_transition(rid, failure, changed)
        elif damage == "journal_marker":
            journal = workflow.store.get(rid, transition["journal"])
            journal.pop("delivery_design_reentry")
            workflow.store.checkpoint(rid, transition["journal"], journal)
            with pytest.raises(StateConflict):
                workflow.authority.patch_transition(rid, {"attempt": 1}, failure)
            with pytest.raises(StateConflict):
                workflow.authority.valid_transition(rid, failure, transition)
            assert workflow.store.get(rid, transition["journal"]) == journal
        else:
            assert workflow.authority.patch_transition(rid, {"attempt": 1}, failure) == transition
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, key + "/task-followup") is None
        raise asyncio.CancelledError("Normal plan transition plus exact separate design proof, no task grant")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_task_followup_uses_normal_scoped_patch_authorization_without_dispatch(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        first = await owner.authorize_task_followup(run, key)
        assert first is not None
        mapping = workflow.artifacts.json(first["input"])
        permit = workflow.store.get(rid, first["permit"])
        assert permit["phase"] == "reserved" and permit["action"]["action"] == "repair"
        assert permit["action"]["task_ids"] == mapping["controller_impact"]["affected"]
        assert permit["task_scopes"] == {task["id"]: task["allowed_paths"] for task in workflow.store.get(rid, "plan")["tasks"]
                                          if task["id"] in permit["action"]["task_ids"]}
        assert not mapping["controller_impact"]["repair"]
        assert permit["authority_transition"]["design_transition"] == first["input"]
        assert permit["authority_transition"]["before"] == mapping["sources"]["design"]
        assert permit["authority_transition"]["after"] == mapping["sources"]["after"]
        before_calls = list(calls)
        assert await owner.authorize_task_followup(run, key) == first
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        for task_id in permit["action"]["task_ids"]:
            assert workflow.store.get(rid, "task_state/" + task_id)["implementation"] == "accepted"
            assert workflow.store.get(rid, "develop/task/" + task_id).get("recovery_permit") != first["permit"]
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Normal bounded followup reserved; no task dispatch, writer or round")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_task_followup_dispatches_exact_readonly_obligations_without_round_or_writer(tmp_path, monkeypatch):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        permit_key = await owner.dispatch_task_followup(run, key)
        followup = workflow.store.get(rid, key + "/task-followup")
        mapping = workflow.artifacts.json(followup["input"])
        permit = workflow.store.get(rid, permit_key)
        assert permit["phase"] == "started" and permit["outcome"] == {
            "expected_tasks": mapping["controller_impact"]["affected"], "tasks": {}}
        assert workflow.store.get(rid, "recovery/cycles/" + permit["cycle_id"])["phase"] == "verifying"
        assert not mapping["controller_impact"]["repair"]
        for task_id in permit["outcome"]["expected_tasks"]:
            saved = workflow.store.get(rid, "develop/task/" + task_id)
            assert saved["phase"] == "reverify" and saved["recovery_permit"] == permit_key
            assert saved["previous_evidence"]["commit"]
            state = workflow.store.get(rid, "task_state/" + task_id)
            assert state["implementation"] == "accepted" and state["evidence"] == "stale"
        before_calls = list(calls)
        assert await owner.dispatch_task_followup(run, key) == permit_key
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.task_origin_state(rid) == rounds
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Exact ordinary permit/cycle/tasks dispatched; no task execution or writer yet")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_actual_plan_recheck_inputs_consume_design_bridge_without_relabeling_original_task(tmp_path, monkeypatch):
    from auto_agents_2.models import parse_plan
    from auto_agents_2.plan_task_recheck import inputs
    from auto_agents_2.task_reaudits import _contracts
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        permit_key = await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        journal = workflow.store.get(rid, activation["journal_key"])
        plan = parse_plan(workflow.store.get(rid, "plan"))
        task = plan.tasks[0]
        saved = workflow.store.get(rid, "develop/task/" + task.id)
        old = saved["previous_evidence"]
        before_calls = list(calls)
        result = inputs(workflow, rid, task, journal["candidate_commit"], plan, saved, _contracts(workflow, rid, task, plan))
        assert result
        permit = workflow.store.get(rid, permit_key)
        mapping = workflow.artifacts.json(permit["authority_transition"]["design_transition"])
        assert old["authority_sources"] == mapping["sources"]["before"]
        assert old["authority_sources"] != permit["authority_transition"]["before"] == mapping["sources"]["design"]
        assert workflow.store.get(rid, "develop/task/" + task.id) == saved
        assert saved["previous_evidence"] == activation["before"]["develop/task/" + task.id]
        assert workflow.store.task_origin_state(rid) == rounds
        assert calls == before_calls and len(writes) == len(reviews) == 1
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Actual normal plan inspection admission passed; no task writer or execution yet")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("tamper", [False, True])
async def test_plan_followup_subset_preserves_full_plan_identity_and_rejects_broad_scope_before_publish(tmp_path, monkeypatch, tamper):
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, two_tasks=True)
    rid, key = value["rid"], value["key"]
    apply_decision, retained = workflow.store.apply_decision, {}
    def before_apply(run, receipt, request, result, actor, guards, updates, *args, **kwargs):
        permits = [(name, data) for name, data in updates.items() if name.startswith("recovery/permits/")
                   and data.get("action", {}).get("action") == "repair" and data.get("authority_transition", {}).get("design_transition")]
        if permits:
            permit_key, data = permits[0]
            assert data["action"]["task_ids"] == ["T1"] and set(data["task_scopes"]) == {"T1"}
            assert len(workflow.store.get(rid, "plan")["tasks"]) == 2
            assert data["plan_hash"] == digest(workflow.store.get(rid, "plan"))
            retained.update(permit_key=permit_key, receipt=receipt, scopes=copy.deepcopy(data["task_scopes"]),
                            rounds=workflow.store.task_origin_state(rid), calls=list(calls))
            if tamper:
                updates = copy.deepcopy(updates)
                second = next(task for task in workflow.store.get(rid, "plan")["tasks"] if task["id"] == "T2")
                updates[permit_key]["task_scopes"]["T2"] = second["allowed_paths"]
        return apply_decision(run, receipt, request, result, actor, guards, updates, *args, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        mapping = await owner.task_transition(run, key)
        assert mapping["controller_impact"]["affected"] == ["T1"]
        assert mapping["controller_impact"]["retain"] == ["T2"]
        assert all(not task["depends_on"] for task in workflow.store.get(rid, "plan")["tasks"])
        second_before = workflow.store.get(rid, "develop/task/T2")
        if tamper:
            with pytest.raises(StateConflict):
                await owner.authorize_task_followup(run, key)
            assert workflow.store.get(rid, key + "/task-followup") is None
            assert workflow.store.get(rid, retained["permit_key"]) is None
            assert workflow.store.get(rid, retained["receipt"]) is None
        else:
            grant = await owner.authorize_task_followup(run, key)
            permit = workflow.store.get(rid, grant["permit"])
            assert not permit["authority_failure"].get("task_id")
            assert permit["task_scopes"] == retained["scopes"]
            assert len(workflow.store.get(rid, "plan")["tasks"]) == 2
            assert permit["plan_hash"] == digest(workflow.store.get(rid, "plan"))
        assert workflow.store.get(rid, "develop/task/T2") == second_before
        assert workflow.store.task_origin_state(rid) == retained["rounds"]
        assert calls == retained["calls"] and len(writes) == len(reviews) == 1
        raise asyncio.CancelledError("Explicit proper subset grant only, full plan identity retained and no dependency expansion")
    monkeypatch.setattr(workflow.store, "apply_decision", before_apply)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_plan_recheck_runs_actual_task_checks_and_review_without_new_implementation(tmp_path, monkeypatch):
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        rounds = workflow.store.task_origin_state(rid)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        task = plan.tasks[0]
        old = copy.deepcopy(workflow.store.get(rid, "develop/task/" + task.id)["previous_evidence"])
        before_implementation = sum(stage == "implement" for stage, _ in calls)
        outcome = await workflow._task(rid, task, activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        saved = workflow.store.get(rid, "develop/task/" + task.id)
        assert saved["phase"] == "accepted" and saved["commit"] == outcome
        assert saved["plan_recheck"] and saved["review"]["approved"]
        assert saved["checks"] and all(row["exit_code"] == 0 and not row["failure_reasons"] for row in saved["checks"])
        assert workflow.store.get(rid, "task_state/" + task.id)["implementation"] == "accepted"
        assert workflow.store.get(rid, "rounds/" + task.origin_id)["round"] == rounds["budgets"][task.origin_id]["round"]
        assert sum(stage == "implement" for stage, _ in calls) == before_implementation
        assert len(writes) == len(reviews) == 1
        assert old["authority_sources"] != saved["authority_sources"]
        assert workflow.store.get(rid, key + "/task-terminal/" + task.id)
        assert workflow.store.get(rid, key + "/task-progress/" + task.id)
        owner.require_current(rid, key)
        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
        raise asyncio.CancelledError("Actual source-bound task inspection accepted without another implementation")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("phase", ["environment", "checks", "review"])
async def test_design_task_committed_phase_restart_consumes_exact_producer_without_completed_work(tmp_path, monkeypatch, phase):
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    checkpoints, fired, results = workflow.store.checkpoints, [], []
    def after_phase(run, updates, **kwargs):
        result = checkpoints(run, updates, **kwargs)
        producer = workflow.store.get(rid, key + "/task-phase/T1/" + phase)
        if not fired and "develop/task/T1" in updates and producer:
            fired.append(producer)
            raise asyncio.CancelledError("Actual task phase transaction completed before coordinator continuation")
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        results.append(await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")}))
        raise asyncio.CancelledError("Actual task accepted after exact completed-phase reuse")
    monkeypatch.setattr(workflow.store, "checkpoints", after_phase)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(fired) == 1 and not results
    monkeypatch.setattr(workflow.store, "checkpoints", checkpoints)
    rounds = workflow.store.task_origin_state(rid)
    before_writes = len(writes)
    environment, checks, invoke = workflow._candidate_environment, workflow._checks, workflow.agent.invoke
    async def no_environment(*args, **kwargs):
        pytest.fail("Completed environment cannot run again after phase publication")
    async def no_checks(*args, **kwargs):
        pytest.fail("Completed checks cannot run again after phase publication")
    async def no_review(stage, context, schema, work, run, operation, *args, **kwargs):
        if context.get("review_kind") == "implementation":
            pytest.fail("Completed independent task review cannot be reissued")
        return await invoke(stage, context, schema, work, run, operation, *args, **kwargs)
    monkeypatch.setattr(workflow, "_candidate_environment", no_environment)
    if phase in {"checks", "review"}:
        monkeypatch.setattr(workflow, "_checks", no_checks)
    if phase == "review":
        monkeypatch.setattr(workflow.agent, "invoke", no_review)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    saved = workflow.store.get(rid, "develop/task/T1")
    assert len(results) == 1 and saved["phase"] == "accepted" and saved["commit"] == results[0]
    assert len(writes) == before_writes
    assert workflow.store.get(rid, "rounds/T1")["round"] == rounds["budgets"]["T1"]["round"]
    assert workflow.store.get(rid, key + "/task-phase/T1/" + phase) == fired[0]
    owner.require_current(rid, key)
    monkeypatch.setattr(workflow, "_candidate_environment", environment)
    monkeypatch.setattr(workflow, "_checks", checks)


async def test_design_task_environment_return_cannot_freeze_changed_completion_contract(tmp_path, monkeypatch):
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    prepare, retained = workflow._candidate_environment, {}
    async def changed_receipt(ref, run, plan, context, **kwargs):
        result = await prepare(ref, run, plan, context, **kwargs)
        if workflow.authoring.candidates.record(result[0])["spec"]["purpose"] == "task_plan_recheck":
            name = "candidate-environment/" + result[0].id
            changed = workflow.store.get(rid, name)
            changed["plan_hash"] = "Preserve a replacement environment plan contract"
            workflow.store.checkpoint(rid, name, changed)
            retained.update(name=name, changed=changed, calls=list(calls))
        return result
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
    monkeypatch.setattr(workflow, "_candidate_environment", changed_receipt)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained and workflow.store.get(rid, retained["name"]) == retained["changed"]
    assert workflow.store.get(rid, key + "/task-phase/T1/environment") is None
    assert calls == retained["calls"] and len(writes) == 1


@pytest.mark.parametrize("boundary", ["checks_await", "checks_spawn", "review_await"])
async def test_design_task_inspection_last_boundary_drift_refuses_execution(tmp_path, monkeypatch, boundary):
    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.models import parse_plan
    from auto_agents_2.verification import AsyncLog
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    storage, opened, invoke, spawn = workflow._storage_boundary, AsyncLog.open, workflow.agent.invoke, workflow.sandbox.spawn
    retained, launched = {}, []
    def change():
        changed = workflow.store.get(rid, "rounds/T1")
        changed["stalled"] = changed.get("stalled", 0) + 7
        workflow.store.checkpoint(rid, "rounds/T1", changed)
        retained.update(budget=changed, calls=list(calls), launched=list(launched))
    def selected():
        binding = current_execution()
        return binding is not None and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "task_plan_recheck"
    async def await_boundary(run, phase, **kwargs):
        result = await storage(run, phase, **kwargs)
        saved = workflow.store.get(rid, "develop/task/T1", {})
        if not retained and selected() and ((boundary == "checks_await" and phase == "verification") or
                (boundary == "review_await" and phase == "provider" and saved.get("phase") == "tested")):
            change()
        return result
    async def open_log(log):
        result = await opened(log)
        if boundary == "checks_spawn" and not retained and selected():
            change()
        return result
    async def count_spawn(*args, **kwargs):
        if selected():
            launched.append(args[0])
        return await spawn(*args, **kwargs)
    async def no_late_review(*args, **kwargs):
        if retained:
            pytest.fail("Changed task owner cannot reach independent review dispatch")
        return await invoke(*args, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
    monkeypatch.setattr(workflow, "_storage_boundary", await_boundary)
    monkeypatch.setattr(AsyncLog, "open", open_log)
    monkeypatch.setattr(workflow.sandbox, "spawn", count_spawn)
    monkeypatch.setattr(workflow.agent, "invoke", no_late_review)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained and workflow.store.get(rid, "rounds/T1") == retained["budget"]
    assert calls == retained["calls"] and launched == retained["launched"]
    assert workflow.store.get(rid, key + "/task-terminal/T1") is None
    assert len(writes) == len(reviews) == 1


async def test_design_task_environment_lock_drift_refuses_actual_command_spawn(tmp_path, monkeypatch):
    import sys
    from contextlib import asynccontextmanager

    from auto_agents_2 import environment as environment_module
    from auto_agents_2.environment import EnvironmentManager
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    locks, retained = environment_module.async_file_lock, {}
    manager = workflow.environments
    @asynccontextmanager
    async def acquired(path):
        async with locks(path):
            changed = workflow.store.get(rid, "rounds/T1")
            changed["stalled"] = changed.get("stalled", 0) + 7
            workflow.store.checkpoint(rid, "rounds/T1", changed)
            retained.update(budget=changed, calls=list(calls), lock=str(path))
            yield
    async def prepare(prefix, ready, fingerprint, profile, conda_file, pip_file, workspace, *args):
        assert retained and "/environment-locks/" in retained["lock"]
        await manager._command([sys.executable, "-c", "print('synthetic environment command')"], workspace,
            {}, [prefix])
        pytest.fail("Changed owner cannot finish environment preparation")
    async def no_spawn(*args, **kwargs):
        pytest.fail("Owner changed during real environment lock acquisition; no command may spawn")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        monkeypatch.setattr(environment_module, "async_file_lock", acquired)
        monkeypatch.setattr(manager, "ensure_candidate", EnvironmentManager.ensure_candidate.__get__(manager))
        monkeypatch.setattr(manager, "_prepare", prepare)
        monkeypatch.setattr(manager.sandbox, "spawn", no_spawn)
        await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict):
        await workflow.start(run_id=rid)
    assert retained and workflow.store.get(rid, "rounds/T1") == retained["budget"]
    assert calls == retained["calls"] and len(writes) == len(reviews) == 1
    assert workflow.store.get(rid, key + "/task-phase/T1/environment") is None
    assert workflow.store.get(rid, key + "/task-terminal/T1") is None


@pytest.mark.parametrize("damage", ["criteria", "foreign_observation", "acceptance"])
async def test_design_task_terminal_progress_consumes_actual_independent_producers(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    observe, retained = workflow.convergence.observe, {}
    def before_progress(run, origin, token, observation=None, **kwargs):
        if kwargs.get("publication") is not None and damage != "acceptance":
            retained.update(budget=workflow.store.task_origin_state(rid), calls=list(calls),
                terminal=workflow.store.get(rid, key + "/task-terminal/T1"))
            assert retained["terminal"] and workflow.store.get(rid, key + "/task-progress/T1") is None
            if damage == "criteria":
                name = "replanning/evidence/task/T1"
                changed = copy.deepcopy(observation)
                changed["criteria"] = {"foreign/criterion": True}
                changed["progress_criteria"] = {"foreign/criterion": True}
            else:
                name = "automation/observations/T1/" + digest(token)
                changed = {"token": token, "approved": True, "phase": "checks", "valid": True,
                    "observation": observation, "budget_before": kwargs["budget"], "budget_after": kwargs["budget"],
                    "state": workflow.store.get(rid, "automation/progress/T1"), "decision": {"foreign": True}}
            workflow.store.checkpoint(rid, name, changed)
            retained.update(name=name, changed=changed)
        return observe(run, origin, token, observation, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        assert damage == "acceptance"
        saved = workflow.store.get(rid, "develop/task/T1")
        owner.require_current(rid, key)
        data = workflow.authoring.candidates.record(CandidateRef.model_validate(saved["candidate"]))
        artifact = data["acceptance"]
        path = workflow.artifacts.root / artifact["hash"][:2] / artifact["hash"]
        path.unlink()
        before_calls = list(calls)
        with pytest.raises(StateConflict):
            owner.require_current(rid, key)
        assert not path.exists() and calls == before_calls
        retained.update(acceptance=data["acceptance"])
        raise asyncio.CancelledError("Completed parent rejects missing actual child acceptance without replay")
    monkeypatch.setattr(workflow.convergence, "observe", before_progress)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError if damage == "acceptance" else StateConflict):
        await workflow.start(run_id=rid)
    assert retained and len(writes) == len(reviews) == 1
    if damage != "acceptance":
        assert workflow.store.task_origin_state(rid) == retained["budget"]
        assert workflow.store.get(rid, retained["name"]) == retained["changed"]
        assert workflow.store.get(rid, key + "/task-terminal/T1") == retained["terminal"]
        assert workflow.store.get(rid, key + "/task-progress/T1") is None
        assert calls == retained["calls"]


async def test_design_two_task_inspections_complete_in_reverse_order_without_shared_outcome_rollback(tmp_path, monkeypatch):
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(
        tmp_path, monkeypatch, two_tasks=True, retained_task=True)
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        permit_key = await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        assert workflow.store.get(rid, permit_key)["outcome"]["expected_tasks"] == ["T1", "T2"]
        rounds = workflow.store.task_origin_state(rid)
        before_implementation = sum(stage == "implement" for stage, _ in calls)
        for task in reversed(plan.tasks):
            outcome = await workflow._task(rid, task, activation["journal"]["candidate_commit"], plan,
                {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
            assert workflow.store.get(rid, "develop/task/" + task.id)["commit"] == outcome
            owner.require_current(rid, key)
        permit = workflow.store.get(rid, permit_key)
        cycle = workflow.store.get(rid, "recovery/cycles/" + permit["cycle_id"])
        assert permit["phase"] == cycle["phase"] == "completed"
        assert set(permit["outcome"]["tasks"]) == {"T1", "T2"}
        assert cycle["outcomes"] == permit["outcome"]
        assert all(row["status"] == "verified" for row in permit["outcome"]["tasks"].values())
        assert sum(stage == "implement" for stage, _ in calls) == before_implementation
        assert all(workflow.store.get(rid, "rounds/" + task.origin_id)["round"] ==
                   rounds["budgets"][task.origin_id]["round"] == 1 for task in plan.tasks)
        first = plan.tasks[-1]
        sibling = plan.tasks[0]
        sibling_budget = workflow.store.get(rid, "rounds/" + sibling.origin_id)
        assert sibling_budget["stalled"] == rounds["budgets"][sibling.origin_id]["stalled"] + 1
        before_calls = list(calls)
        after_rounds = workflow.store.task_origin_state(rid)
        first_saved = workflow.store.get(rid, "develop/task/" + first.id)
        async def no_completed_work(*args, **kwargs):
            pytest.fail("Reconsuming a completed task cannot rerun environment, checks or independent review")
        monkeypatch.setattr(workflow, "_candidate_environment", no_completed_work)
        monkeypatch.setattr(workflow, "_checks", no_completed_work)
        monkeypatch.setattr(workflow.agent, "invoke", no_completed_work)
        context = {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")}
        for _ in range(2):
            assert await workflow._task(rid, first, activation["journal"]["candidate_commit"], plan, context) == first_saved["commit"]
        assert workflow.store.task_origin_state(rid) == after_rounds and calls == before_calls
        name = key + "/task-progress/" + sibling.id
        changed = workflow.store.get(rid, name)
        changed["receipt"]["budget_after"]["stalled"] += 17
        with pytest.raises(StateConflict, match="immutable"):
            workflow.store.checkpoint(rid, name, changed)
        # Explicit persistent-record corruption, bypassing the production API's
        # immutable-producer rejection, exercises the independent reader guard.
        from auto_agents_2.state_codec import put_wire_db
        with workflow.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            put_wire_db(db, rid, name, json.dumps(changed), replace=True)
        with pytest.raises(StateConflict):
            await workflow._task(rid, first, activation["journal"]["candidate_commit"], plan, context)
        assert workflow.store.get(rid, name) == changed
        assert workflow.store.task_origin_state(rid) == after_rounds and calls == before_calls
        raise asyncio.CancelledError("Both genuine task terminals/progress consumed, shared permit/cycle completed once")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("drift", [False, True])
async def test_completed_design_task_reserves_normal_handoff_intent_before_git(tmp_path, monkeypatch, drift):
    from auto_agents_2.models import parse_plan
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    put, retained = workflow.artifacts.put, {}
    def before_reservation(body, kind):
        ref = put(body, kind)
        if kind == "candidate_task_handoff_intent":
            assert body["consumer"]["phase"] == "accepted" and body["commit"] == body["consumer"]["commit"]
            retained.update(pointer=ref, body=copy.deepcopy(body), calls=list(calls),
                budget=workflow.store.task_origin_state(rid))
            if drift:
                changed = workflow.store.get(rid, "rounds/T1")
                changed["stalled"] += 7
                workflow.store.checkpoint(rid, "rounds/T1", changed)
                retained["changed"] = changed
        return ref
    def no_git(*args, **kwargs):
        pytest.fail("Handoff input reservation must not integrate or publish a task")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        task = plan.tasks[0]
        commit = await workflow._task(rid, task, activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        work = Path(activation["journal"]["integration"])
        before = git(work, "rev-parse", "HEAD")
        done = workflow.store.get(rid, "develop/done")
        if drift:
            with pytest.raises(StateConflict):
                owner.prepare_task_handoff(rid, key, task)
            assert workflow.store.get(rid, key + "/task-handoff/T1/intent") is None
            assert workflow.store.get(rid, "rounds/T1") == retained["changed"]
        else:
            pointer = owner.prepare_task_handoff(rid, key, task)
            assert owner.prepare_task_handoff(rid, key, task) == pointer == retained["pointer"]
            assert retained["body"]["commit"] == commit and retained["body"]["before"]["head"] == before
            assert workflow.store.task_origin_state(rid) == retained["budget"]
        assert git(work, "rev-parse", "HEAD") == before
        assert workflow.store.get(rid, "develop/done") == done
        assert workflow.store.get(rid, key + "/task-handoff/T1") is None
        assert calls == retained["calls"] and len(writes) == len(reviews) == 1
        raise asyncio.CancelledError("Exact ordinary handoff intent only; no Git integration or done publication yet")
    monkeypatch.setattr(workflow.artifacts, "put", before_reservation)
    monkeypatch.setattr(workflow.workspaces, "integrate", no_git)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_design_task_ordinary_git_handoff_publishes_done_without_completed_work(tmp_path, monkeypatch):
    from auto_agents_2.models import parse_plan
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    integrate, merges = workflow.workspaces.integrate, []
    def actual_merge(work, commit):
        result = integrate(work, commit)
        merges.append((str(work), commit, git(work, "rev-parse", "HEAD")))
        return result
    async def forbidden(*args, **kwargs):
        pytest.fail("A completed task handoff must not run another environment/check/review/author")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        task = plan.tasks[0]
        commit = await workflow._task(rid, task, activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        before_calls, budget = list(calls), workflow.store.task_origin_state(rid)
        source = workflow.store.get(rid, "develop/task/T1")
        user_head = git(workflow.project, "rev-parse", "HEAD")
        monkeypatch.setattr(workflow.workspaces, "integrate", actual_merge)
        monkeypatch.setattr(workflow, "_candidate_environment", forbidden)
        monkeypatch.setattr(workflow, "_checks", forbidden)
        monkeypatch.setattr(workflow.agent, "invoke", forbidden)
        result = owner.integrate_task(rid, key, task)
        work = Path(activation["journal"]["integration"])
        assert len(merges) == 1 and merges[0][1] == commit and result["head"] == merges[0][2]
        git(work, "merge-base", "--is-ancestor", commit, "HEAD")
        record = workflow.store.get(rid, key + "/task-handoff/T1")
        assert record["phase"] == "completed" and record["after"] == result
        assert workflow.store.get(rid, "develop/done") == ["T1"]
        owner.require_current(rid, key)
        assert owner.integrate_task(rid, key, task) == result and len(merges) == 1
        assert git(workflow.project, "rev-parse", "HEAD") == user_head
        assert workflow.store.get(rid, "develop/task/T1") == source
        assert workflow.store.task_origin_state(rid) == budget and calls == before_calls
        assert len(writes) == len(reviews) == 1
        raise asyncio.CancelledError("Ordinary task merge and done publication completed once; original delivery still pending")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("cut", ["git_before_store", "committed_return", "user_drift", "unknown_merge"])
async def test_design_task_handoff_actual_git_database_boundaries(tmp_path, monkeypatch, cut):
    from auto_agents_2 import candidate_task_handoff
    from auto_agents_2.models import parse_plan
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    merge, handoff = workflow.workspaces.integrate, candidate_task_handoff.integrate
    fired, merges, results, frozen = [], [], [], {}
    def actual_merge(work, commit):
        result = merge(work, commit)
        merges.append(git(work, "rev-parse", "HEAD"))
        if cut in {"git_before_store", "user_drift"} and not fired:
            fired.append(True)
            raise asyncio.CancelledError("Real ordinary Git merge succeeded before its Store publication")
        return result
    def committed(*args, **kwargs):
        result = handoff(*args, **kwargs)
        if cut == "committed_return" and not fired:
            fired.append(True)
            raise asyncio.CancelledError("Handoff and done transaction committed before consumer return")
        return result
    async def forbidden(*args, **kwargs):
        pytest.fail("Handoff recovery must consume the accepted task without repeating completed work")
    async def run_owner(run, **kwargs):
        if not frozen:
            await owner.publish_design(run, key)
            await owner.dispatch_task_followup(run, key)
            activation = workflow.store.get(rid, key + "/plan-activation")
            plan = parse_plan(workflow.store.get(rid, "plan"))
            task = plan.tasks[0]
            await workflow._task(rid, task, activation["journal"]["candidate_commit"], plan,
                {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
            owner.prepare_task_handoff(rid, key, task)
            work = Path(activation["journal"]["integration"])
            user_index = Path(git(workflow.project, "rev-parse", "--absolute-git-dir")) / "index"
            frozen.update(task=task, work=work, calls=list(calls), budget=workflow.store.task_origin_state(rid),
                consumer=workflow.store.get(rid, "develop/task/T1"), index=user_index, index_bytes=user_index.read_bytes(),
                intent=workflow.store.get(rid, key + "/task-handoff/T1/intent"))
            monkeypatch.setattr(workflow.workspaces, "integrate", actual_merge)
            monkeypatch.setattr(candidate_task_handoff, "integrate", committed)
            monkeypatch.setattr(workflow, "_candidate_environment", forbidden)
            monkeypatch.setattr(workflow, "_checks", forbidden)
            monkeypatch.setattr(workflow.agent, "invoke", forbidden)
            if cut == "unknown_merge":
                control = Path(git(work, "rev-parse", "--path-format=absolute", "--git-dir"))
                frozen["marker"] = control / "MERGE_HEAD"
                frozen["marker"].write_text(frozen["consumer"]["commit"] + "\n")
        results.append(owner.integrate_task(rid, key, frozen["task"]))
        raise asyncio.CancelledError("Exact original handoff consumed; original delivery remains pending")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    if cut == "unknown_merge":
        with pytest.raises(StateConflict, match="unresolved Git operation"):
            await workflow.start(run_id=rid)
        assert frozen["marker"].read_text() == frozen["consumer"]["commit"] + "\n"
        assert not merges and not results
    else:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
        assert len(merges) == 1 and not results
        record = workflow.store.get(rid, key + "/task-handoff/T1")
        assert record["phase"] == ("completed" if cut == "committed_return" else "prepared")
        assert workflow.store.get(rid, "develop/done") == (["T1"] if cut == "committed_return" else [])
        if cut == "user_drift":
            path = frozen["work"] / "calc.py"
            changed = b"Preserve user bytes after actual task merge\n"
            path.write_bytes(changed)
            with pytest.raises(StateConflict):
                await workflow.start(run_id=rid)
            assert path.read_bytes() == changed and not results
            assert workflow.store.get(rid, key + "/task-handoff/T1") == record
        else:
            with pytest.raises(asyncio.CancelledError):
                await workflow.start(run_id=rid)
            assert len(results) == 1 and results[0]["head"] == merges[0]
            assert workflow.store.get(rid, "develop/done") == ["T1"]
            owner.require_current(rid, key)
        assert len(merges) == 1
    assert workflow.store.get(rid, key + "/task-handoff/T1/intent") == frozen["intent"]
    assert frozen["index"].read_bytes() == frozen["index_bytes"]
    assert workflow.store.get(rid, "develop/task/T1") == frozen["consumer"]
    assert workflow.store.task_origin_state(rid) == frozen["budget"]
    assert calls == frozen["calls"] and len(writes) == len(reviews) == 1


@pytest.mark.parametrize("damage", ["missing", "moved", "after_git", "completed", "coherent_input"])
async def test_design_task_handoff_consumes_original_private_git_proof_without_reconstruction(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.models import parse_plan
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    merge, merges = workflow.workspaces.integrate, []
    frozen = {}
    def actual_merge(work, commit):
        result = merge(work, commit)
        merges.append(git(work, "rev-parse", "HEAD"))
        if damage == "after_git":
            git(workflow.project, "update-ref", "-d", frozen["intent"]["ref"])
        return result
    def no_reconstruction(*args, **kwargs):
        pytest.fail("Private proof loss must not build/commit/accept another Git candidate")
    async def no_work(*args, **kwargs):
        pytest.fail("Private Git consumption cannot repeat completed formal/provider work")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        task = plan.tasks[0]
        await workflow._task(rid, task, activation["journal"]["candidate_commit"], plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        consumer = workflow.store.get(rid, "develop/task/T1")
        ref = CandidateRef.model_validate(consumer["candidate"])
        data = workflow.authoring.candidates.record(ref)
        frozen.update(intent=copy.deepcopy(data["commit_intent"]), terminal=workflow.store.get(rid, key + "/task-terminal/T1"))
        before_calls, budget = list(calls), workflow.store.task_origin_state(rid)
        index = Path(git(workflow.project, "rev-parse", "--absolute-git-dir")) / "index"
        index_bytes = index.read_bytes()
        monkeypatch.setattr(workflow.workspaces, "integrate", actual_merge)
        monkeypatch.setattr(workflow, "_candidate_environment", no_work)
        monkeypatch.setattr(workflow, "_checks", no_work)
        monkeypatch.setattr(workflow.agent, "invoke", no_work)
        if damage == "completed":
            owner.integrate_task(rid, key, task)
            git(workflow.project, "update-ref", "-d", frozen["intent"]["ref"])
        elif damage == "coherent_input":
            # Deliberately construct attacker-coherent mutable Git/journal input
            # in a separate private index; production validation never does this.
            control = workflow.store.root / "candidate-control/fault-input"
            control.mkdir()
            fault = CandidateGit(workflow.project, Path(ref.source), control)
            blob = fault.run("hash-object", "-w", "--stdin", raw=b"unaccepted controller-only entry\n").decode().strip()
            fault.run("read-tree", data["commit"])
            fault.run("update-index", "--add", "--cacheinfo", "100644", blob, "unexpected.txt")
            tree = fault.run("write-tree").decode().strip()
            changed = copy.deepcopy(data)
            changed["baseline"]["inherited"]["unexpected.txt"] = {"mode": "100644", "kind": "blob", "oid": blob}
            changed["commit_intent"]["tree"] = tree
            intent = changed["commit_intent"]
            commit = git(workflow.project, "-c", "user.name=aa2", "-c", "user.email=aa2@localhost", "commit-tree", tree,
                "-p", intent["parents"][0], input=intent["message"],
                env={"GIT_AUTHOR_DATE": intent["date"], "GIT_COMMITTER_DATE": intent["date"]})
            changed["commit"] = commit
            git(workflow.project, "update-ref", intent["ref"], commit, data["commit"])
            consumer = {**consumer, "commit": commit}
            workflow.store.checkpoints(rid, {"workspace-candidate/" + ref.id: changed, "develop/task/T1": consumer})
            frozen["changed"] = changed
        elif damage in {"missing", "moved"}:
            if damage == "missing":
                git(workflow.project, "update-ref", "-d", frozen["intent"]["ref"])
            else:
                git(workflow.project, "update-ref", frozen["intent"]["ref"], frozen["intent"]["parents"][0], data["commit"])
        done = workflow.store.get(rid, "develop/done")
        prior = workflow.store.get(rid, key + "/task-handoff/T1")
        monkeypatch.setattr(workflow.workspaces, "accept_candidate", no_reconstruction)
        monkeypatch.setattr(CandidateGit, "build_tree", no_reconstruction)
        monkeypatch.setattr(CandidateGit, "commit", no_reconstruction)
        with pytest.raises(StateConflict):
            owner.integrate_task(rid, key, task)
        record = workflow.store.get(rid, key + "/task-handoff/T1")
        if damage == "after_git":
            assert len(merges) == 1 and record["phase"] == "prepared" and workflow.store.get(rid, "develop/done") == []
        else:
            assert len(merges) == (1 if damage == "completed" else 0) and record == prior
            assert workflow.store.get(rid, "develop/done") == done
        if damage == "coherent_input":
            assert workflow.authoring.candidates.record(ref) == frozen["changed"]
            assert workflow.store.get(rid, "develop/task/T1") == consumer
        assert workflow.store.get(rid, key + "/task-terminal/T1") == frozen["terminal"]
        assert workflow.store.task_origin_state(rid) == budget and calls == before_calls
        assert index.read_bytes() == index_bytes and len(writes) == len(reviews) == 1
        raise asyncio.CancelledError("Original private proof required; no Git/consumer reconstruction or new acceptance")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("boundary", ["normal", "git_before_store", "substitute_checkout"])
async def test_normal_develop_consumes_design_task_handoff_and_reconciles_before_base_split(tmp_path, monkeypatch, boundary):
    from auto_agents_2.models import parse_plan
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    merge, merges, frozen, results = workflow.workspaces.integrate, [], {}, []
    def actual_merge(work, commit):
        result = merge(work, commit)
        merges.append(git(work, "rev-parse", "HEAD"))
        if boundary == "git_before_store" and len(merges) == 1:
            raise asyncio.CancelledError("Normal develop's real Git merge completed before Store/done")
        return result
    async def no_work(*args, **kwargs):
        pytest.fail("Normal develop must consume completed inspection evidence without formal/provider replay")
    async def run_owner(run, **kwargs):
        if not frozen:
            await owner.publish_design(run, key)
            await owner.dispatch_task_followup(run, key)
            activation = workflow.store.get(rid, key + "/plan-activation")
            plan = parse_plan(workflow.store.get(rid, "plan"))
            context = {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")}
            await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan, context)
            work = Path(activation["journal"]["integration"])
            frozen.update(work=work, plan=plan, context=context, base=activation["journal"]["candidate_commit"],
                consumer=workflow.store.get(rid, "develop/task/T1"), calls=list(calls), budget=workflow.store.task_origin_state(rid))
            monkeypatch.setattr(workflow, "_candidate_environment", no_work)
            monkeypatch.setattr(workflow, "_checks", no_work)
            monkeypatch.setattr(workflow.agent, "invoke", no_work)
            monkeypatch.setattr(workflow.workspaces, "integrate", actual_merge)
        work = frozen["work"]
        if boundary == "substitute_checkout":
            other = workflow.workspaces.allocate(rid, "same-tree-other-integration", frozen["base"])
            assert git(other, "rev-parse", "HEAD") == git(work, "rev-parse", "HEAD")
            with pytest.raises(StateConflict, match="exact plan/integration"):
                await workflow._develop(rid, other, frozen["plan"], frozen["context"])
            assert not merges and workflow.store.get(rid, "develop/done") == []
            assert workflow.store.get(rid, key + "/task-handoff/T1") is None
        else:
            await workflow._develop(rid, work, frozen["plan"], frozen["context"])
            assert workflow.store.get(rid, "develop/done") == ["T1"]
            assert workflow.store.get(rid, key + "/task-handoff/T1")["phase"] == "completed"
            owner.require_current(rid, key)
        results.append(True)
        raise asyncio.CancelledError("Normal develop handoff boundary reached; final delivery still pending")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    if boundary == "git_before_store":
        assert len(merges) == 1 and not results
        assert workflow.store.get(rid, "develop/done") == []
        assert workflow.store.get(rid, key + "/task-handoff/T1")["phase"] == "prepared"
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert results == [True] and len(merges) == (0 if boundary == "substitute_checkout" else 1)
    assert workflow.store.get(rid, "develop/task/T1") == frozen["consumer"]
    assert workflow.store.task_origin_state(rid) == frozen["budget"] and calls == frozen["calls"]
    assert len(writes) == len(reviews) == 1


@pytest.mark.parametrize("drift", ["user_bytes", "done", "local_extensions"])
async def test_normal_develop_tail_consumes_published_done_without_staging_user_state(tmp_path, monkeypatch, drift):
    import sys

    from auto_agents_2.models import parse_plan
    from auto_agents_2.workspace import git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    integrate_task, frozen = DeliveryDesignReentry.integrate_task, {}
    def after_integrator(service, run, operation, task):
        result = integrate_task(service, run, operation, task)
        if service.store is workflow.store and not frozen.get("fired"):
            frozen.update(fired=True, scene=result, head=git(frozen["work"], "rev-parse", "HEAD"),
                done=workflow.store.get(rid, "develop/done"), calls=list(calls))
            if drift == "user_bytes":
                frozen["user_path"] = frozen["work"] / "calc.py"
                frozen["user_path"].write_bytes(b"Preserve bytes changed after accepted integrator return\n")
            elif drift == "done":
                frozen["changed_done"] = ["T1", "KEEP-NEWER-DONE"]
                workflow.store.checkpoint(rid, "develop/done", frozen["changed_done"])
            else:
                marker = tmp_path / "UNEXPECTED-DEVELOP-TAIL-EXECUTION"
                hooks = tmp_path / "tail-hooks"
                hooks.mkdir()
                script = f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('unexpected execution')\nraise SystemExit(77)\n"
                for name in ("reference-transaction", "pre-commit", "post-commit", "post-index-change"):
                    (hooks / name).write_text(script)
                    (hooks / name).chmod(0o755)
                monitor = tmp_path / "tail-fsmonitor"
                monitor.write_text(script)
                monitor.chmod(0o755)
                git(workflow.project, "config", "--local", "core.fsmonitor", str(monitor))
                git(workflow.project, "config", "--local", "core.hooksPath", str(hooks))
                frozen.update(marker=marker, git_config=(workflow.project / ".git/config").read_bytes())
        return result
    def no_checkpoint(*args, **kwargs):
        pytest.fail("This accepted task tail must never add/diff/commit the current working files")
    async def no_work(*args, **kwargs):
        pytest.fail("Completed task tail cannot dispatch formal/provider work")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        context = {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")}
        await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan, context)
        work = Path(activation["journal"]["integration"])
        frozen.update(work=work, budget=workflow.store.task_origin_state(rid), consumer=workflow.store.get(rid, "develop/task/T1"))
        monkeypatch.setattr(DeliveryDesignReentry, "integrate_task", after_integrator)
        monkeypatch.setattr(workflow.workspaces, "checkpoint", no_checkpoint)
        monkeypatch.setattr(workflow, "_candidate_environment", no_work)
        monkeypatch.setattr(workflow, "_checks", no_work)
        monkeypatch.setattr(workflow.agent, "invoke", no_work)
        if drift == "local_extensions":
            await workflow._develop(rid, work, plan, context)
            anchor = workflow.store.get(rid, key + "/task-integration-anchor")
            assert anchor["commit"] == frozen["head"]
            assert git(workflow.project, "for-each-ref", "--format=%(objectname)", anchor["ref"]) == frozen["head"]
            assert not frozen["marker"].exists()
            assert (workflow.project / ".git/config").read_bytes() == frozen["git_config"]
            owner.require_current(rid, key)
            assert workflow.store.get(rid, "develop/done") == ["T1"]
        else:
            with pytest.raises(StateConflict):
                await workflow._develop(rid, work, plan, context)
            assert workflow.store.get(rid, key + "/task-integration-anchor/input") is None
            assert workflow.store.get(rid, key + "/task-integration-anchor") is None
            if drift == "user_bytes":
                assert frozen["user_path"].read_bytes() == b"Preserve bytes changed after accepted integrator return\n"
                assert workflow.store.get(rid, "develop/done") == frozen["done"]
            else:
                assert workflow.store.get(rid, "develop/done") == frozen["changed_done"]
        assert git(work, "rev-parse", "HEAD") == frozen["head"]
        assert workflow.store.get(rid, "develop/task/T1") == frozen["consumer"]
        assert workflow.store.task_origin_state(rid) == frozen["budget"] and calls == frozen["calls"]
        assert len(writes) == len(reviews) == 1
        raise asyncio.CancelledError("Normal develop tail preserves drift and only anchors verified existing HEAD")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("cut", ["delete_ref", "git_before_store"])
async def test_normal_develop_anchor_requires_exact_ref_at_publication_and_reconciles_without_write(tmp_path, monkeypatch, cut):
    from auto_agents_2.models import parse_plan
    from auto_agents_2.workspace import CandidateGit, git
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    native, updates, frozen, results = CandidateGit.run, [], {}, []
    anchor_prefix = f"refs/aa2/{rid}/design-reentry/"
    def after_update(controller, *args, **kwargs):
        selected = args and args[0] == "update-ref" and len(args) > 1 and args[1].startswith(anchor_prefix)
        if selected and updates:
            pytest.fail("Known successful anchor update must reconcile without repeating Git")
        result = native(controller, *args, **kwargs)
        if selected:
            updates.append((args[1], args[2]))
            if cut == "delete_ref":
                git(workflow.project, "-c", "core.hooksPath=/dev/null", "update-ref", "-d", args[1])
            else:
                raise asyncio.CancelledError("Actual constrained anchor update succeeded before completion transaction")
        return result
    async def no_work(*args, **kwargs):
        pytest.fail("Anchor reconciliation cannot replay formal/provider work")
    async def run_owner(run, **kwargs):
        if not frozen:
            await owner.publish_design(run, key)
            await owner.dispatch_task_followup(run, key)
            activation = workflow.store.get(rid, key + "/plan-activation")
            plan = parse_plan(workflow.store.get(rid, "plan"))
            context = {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")}
            await workflow._task(rid, plan.tasks[0], activation["journal"]["candidate_commit"], plan, context)
            scene = owner.integrate_task(rid, key, plan.tasks[0])
            frozen.update(plan=plan, context=context, scene=scene, calls=list(calls), budget=workflow.store.task_origin_state(rid),
                consumer=workflow.store.get(rid, "develop/task/T1"))
            monkeypatch.setattr(CandidateGit, "run", after_update)
            monkeypatch.setattr(workflow, "_candidate_environment", no_work)
            monkeypatch.setattr(workflow, "_checks", no_work)
            monkeypatch.setattr(workflow.agent, "invoke", no_work)
        await workflow._develop(rid, Path(frozen["scene"]["path"]), frozen["plan"], frozen["context"])
        results.append(True)
        raise asyncio.CancelledError("Normal develop reconciled the exact accepted anchor")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(StateConflict if cut == "delete_ref" else asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(updates) == 1 and not results
    name = key + "/task-integration-anchor"
    pointer = workflow.store.get(rid, name + "/input")
    assert pointer and workflow.store.get(rid, name) is None
    actual = git(workflow.project, "for-each-ref", "--format=%(objectname)", updates[0][0])
    if cut == "delete_ref":
        assert actual == ""
    else:
        assert actual == frozen["scene"]["head"]
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
        assert results == [True] and len(updates) == 1
        assert workflow.store.get(rid, name) == {"version": 1, "input": pointer, "ref": updates[0][0], "commit": updates[0][1]}
        owner.require_current(rid, key)
    assert workflow.store.get(rid, name + "/input") == pointer
    assert workflow.store.get(rid, "develop/done") == ["T1"]
    assert workflow.store.get(rid, "develop/task/T1") == frozen["consumer"]
    assert workflow.store.task_origin_state(rid) == frozen["budget"] and calls == frozen["calls"]
    assert len(writes) == len(reviews) == 1


async def test_dispatched_design_plan_recheck_runs_entire_normal_develop_without_another_implementation(tmp_path, monkeypatch):
    from auto_agents_2.candidate_workspace import CandidateRef, current_execution
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    checks, observed = workflow._checks, []
    async def actual_checks(*args, **kwargs):
        binding = current_execution()
        if binding is not None and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "task_plan_recheck":
            observed.append(binding.candidate.model_dump())
        return await checks(*args, **kwargs)
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        task = plan.tasks[0]
        before = workflow.store.get(rid, "develop/task/T1")
        assert before["phase"] == "reverify" and not before.get("plan_recheck") and not before.get("commit")
        budget = workflow.store.task_origin_state(rid)
        implementations = sum(stage == "implement" for stage, _ in calls)
        await workflow._develop(rid, Path(activation["journal"]["integration"]), plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        saved = workflow.store.get(rid, "develop/task/T1")
        ref = CandidateRef.model_validate(saved["candidate"])
        assert observed == [ref.model_dump()]
        assert saved["phase"] == "accepted" and saved["review"]["approved"]
        assert all(row["exit_code"] == row["process_exit_code"] == 0 for row in saved["checks"])
        assert not workflow.authoring.candidates.record(ref).get("writer")
        assert workflow.store.get(rid, "develop/done") == ["T1"]
        assert workflow.store.get(rid, key + "/task-handoff/T1")["phase"] == "completed"
        assert workflow.store.get(rid, key + "/task-integration-anchor")["commit"]
        assert workflow.store.get(rid, "rounds/" + task.origin_id)["round"] == budget["budgets"][task.origin_id]["round"] == 1
        assert sum(stage == "implement" for stage, _ in calls) == implementations
        assert len(writes) == len(reviews) == 1
        owner.require_current(rid, key)
        raise asyncio.CancelledError("Actual dispatched task recheck/develop/gates/handoff complete; final delivery still pending")
    monkeypatch.setattr(workflow, "_checks", actual_checks)
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


@pytest.mark.parametrize("final_input_drift", [False, True, "continuity_scope", "continuity_source", "report_loss"])
async def test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(tmp_path, monkeypatch, final_input_drift):
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, two_tasks=True,
        final_command_failure="_checks_failure" in str(final_input_drift))
    rid, key = value["rid"], value["key"]
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        retained = workflow.store.get(rid, "develop/task/T2")
        assert retained["phase"] == "accepted" and retained["commit"]
        mapping = workflow.artifacts.json(workflow.store.get(rid, key + "/task-transition"))
        assert mapping["controller_impact"]["recheck"] == ["T1"]
        assert mapping["controller_impact"]["retain"] == ["T2"]
        budget = workflow.store.task_origin_state(rid)
        implementations = sum(stage == "implement" for stage, _ in calls)
        await workflow._develop(rid, Path(activation["journal"]["integration"]), plan,
            {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        after = workflow.store.get(rid, "develop/task/T2")
        assert all(after[name] == retained[name] for name in ("commit", "checks", "review", "authority_sources", "source_hash"))
        assert workflow.store.get(rid, "develop/done") == ["T1", "T2"]
        assert workflow.store.get(rid, key + "/task-prepared/T2") is None
        assert workflow.store.get(rid, key + "/task-phase/T2/checks") is None
        assert workflow.store.get(rid, "rounds/T2") == budget["budgets"]["T2"]
        assert workflow.store.get(rid, "rounds/T1")["round"] == budget["budgets"]["T1"]["round"] == 1
        assert sum(stage == "implement" for stage, _ in calls) == implementations
        assert len(writes) == len(reviews) == 1
        owner.require_current(rid, key)
        put = workflow.artifacts.put
        reached = []
        def before_final_reservation(value, kind, *args, **kwargs):
            pointer = put(value, kind, *args, **kwargs)
            if kind == "delivery_final_input" and not reached:
                reached.append(True)
                workflow.store.update(rid, replans=47)
            return pointer
        before_calls, before_budget = list(calls), workflow.store.task_origin_state(rid)
        if isinstance(final_input_drift, str) and not final_input_drift.startswith("source_restart"):
            if final_input_drift.startswith("continuity_"):
                name = "authority/task-continuity/T2"
                changed = workflow.store.get(rid, name)
                if final_input_drift == "continuity_scope":
                    changed["scopes"] = []
                else:
                    changed["accepted_source_hash"] = "Preserve substituted original source identity"
                workflow.store.checkpoint(rid, name, changed)
            else:
                checked = workflow.store.get(rid, "develop/task/T1")["checks"]
                report = next(row["report"] for row in checked if row.get("report"))
                path = workflow.artifacts.root / report["hash"][:2] / report["hash"]
                path.unlink()
            before_consumer = workflow.store.get(rid, key + "/final")
            with workflow.store.connect() as db:
                before_candidates = workflow.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
            with pytest.raises(StateConflict):
                owner.reserve_final_input(rid, key)
            assert workflow.store.get(rid, key + "/final-input") is None
            assert workflow.store.get(rid, key + "/final") == before_consumer
            with workflow.store.connect() as db:
                assert workflow.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/") == before_candidates
            if final_input_drift.startswith("continuity_"):
                assert workflow.store.get(rid, name) == changed
            else:
                assert not path.exists()
        elif final_input_drift is True:
            monkeypatch.setattr(workflow.artifacts, "put", before_final_reservation)
            with pytest.raises(StateConflict):
                owner.reserve_final_input(rid, key)
            assert reached == [True] and workflow.store.get(rid, key + "/final-input") is None
            assert workflow.store.run(rid)["data"]["replans"] == 47
        else:
            pointer, frozen = owner.reserve_final_input(rid, key)
            assert owner.reserve_final_input(rid, key) == (pointer, frozen)
            assert frozen["scene"]["head"] == workflow.store.get(rid, key + "/task-integration-anchor")["commit"]
            assert frozen["tasks"]["T2"]["consumer"] == retained
            assert frozen["tasks"]["T1"]["proof"]["candidate"]["acceptance"]
            assert workflow.store.get(rid, "delivery/journal") == value["journal"]
            if isinstance(final_input_drift, str) and final_input_drift.startswith("source_restart"):
                candidates = workflow.authoring.candidates
                create = candidates.create
                created = []
                def after_create(spec, *args, **kwargs):
                    candidate = create(spec, *args, **kwargs)
                    assert spec.purpose == "delivery_continuation"
                    created.append(candidate)
                    raise asyncio.CancelledError("Final source created before initialization/consumer publication")
                monkeypatch.setattr(candidates, "create", after_create)
                with pytest.raises(asyncio.CancelledError):
                    owner.prepare_final_source(rid, key)
                assert len(created) == 1
                original = created[0]
                assert candidates.record(original)["status"] == "PREPARED"
                assert workflow.store.get(rid, key + "/final")["phase"] == "creating"
                assert workflow.store.get(rid, key + "/final/initialization") is None
                def no_recreation(*args, **kwargs):
                    pytest.fail("A retained complete final source must not be recreated")
                monkeypatch.setattr(candidates, "create", no_recreation)
                if "registered_" in final_input_drift:
                    write = workflow.store._put
                    def before_final_publication(db, run, slot, value):
                        if slot == "workspace-candidate/" + original.id and value.get("status") == "INITIALIZED":
                            raise asyncio.CancelledError("Prepared producer committed before final initialization TX")
                        return write(db, run, slot, value)
                    monkeypatch.setattr(workflow.store, "_put", before_final_publication)
                    with pytest.raises(asyncio.CancelledError):
                        owner.prepare_final_source(rid, key)
                    monkeypatch.setattr(workflow.store, "_put", write)
                    started = workflow.store.get(rid, key + "/final/initialization-start")
                    prepared = workflow.store.get(rid, key + "/final/initialization-prepared")
                    assert prepared == started["outputs"]["initialization"]
                    target = "observation" if final_input_drift.endswith("observation") else "initialization"
                    lost = started["outputs"][target]
                    with workflow.store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("DELETE FROM artifact_kinds WHERE hash=?", (lost["hash"],))
                        db.execute("DELETE FROM artifact_owners WHERE hash=?", (lost["hash"],))
                    path = workflow.artifacts.root / lost["hash"][:2] / lost["hash"]
                    if target == "observation":
                        path.unlink()
                    def no_output_reproduction(value, kind, *args, **kwargs):
                        if kind in {"candidate_initialization_observation", "delivery_final_source_initialization"}:
                            pytest.fail("Prepared proves completed production even if both registration rows are lost")
                        return put(value, kind, *args, **kwargs)
                    monkeypatch.setattr(workflow.artifacts, "put", no_output_reproduction)
                    before_candidate = candidates.record(original)
                    before_consumer = workflow.store.get(rid, key + "/final")
                    with pytest.raises(StateConflict):
                        owner.prepare_final_source(rid, key)
                    assert candidates.record(original) == before_candidate and before_candidate["status"] == "PREPARED"
                    assert workflow.store.get(rid, key + "/final") == before_consumer
                    assert workflow.store.get(rid, key + "/final/initialization") is None
                    assert workflow.store.get(rid, key + "/final/initialization-prepared") == prepared
                    assert path.exists() == (target != "observation")
                    with workflow.store.connect() as db:
                        assert not db.execute("SELECT 1 FROM artifact_kinds WHERE hash=?", (lost["hash"],)).fetchone()
                        assert not db.execute("SELECT 1 FROM artifact_owners WHERE hash=?", (lost["hash"],)).fetchone()
                    assert calls == before_calls and workflow.store.task_origin_state(rid) == before_budget
                    raise asyncio.CancelledError("Registered-loss corruption refused without candidate or artifact reproduction")
                if final_input_drift.endswith("after_start"):
                    cuts = []
                    def before_first_output(value, kind, *args, **kwargs):
                        if kind == "candidate_initialization_observation":
                            cuts.append(True)
                            raise asyncio.CancelledError("Start committed before the first deterministic artifact")
                        return put(value, kind, *args, **kwargs)
                    monkeypatch.setattr(workflow.artifacts, "put", before_first_output)
                    with pytest.raises(asyncio.CancelledError):
                        owner.prepare_final_source(rid, key)
                    assert cuts == [True] and workflow.store.get(rid, key + "/final/initialization-start")
                    assert workflow.store.get(rid, key + "/final/initialization-prepared") is None
                    monkeypatch.setattr(workflow.artifacts, "put", put)
                elif final_input_drift.endswith("after_outputs"):
                    write = workflow.store._put
                    cuts = []
                    def before_prepared(db, run, slot, value):
                        if slot == key + "/final/initialization-prepared":
                            cuts.append(True)
                            raise asyncio.CancelledError("Both deterministic artifacts committed before the prepared pointer")
                        return write(db, run, slot, value)
                    monkeypatch.setattr(workflow.store, "_put", before_prepared)
                    with pytest.raises(asyncio.CancelledError):
                        owner.prepare_final_source(rid, key)
                    assert cuts == [True] and workflow.store.get(rid, key + "/final/initialization-start")
                    assert workflow.store.get(rid, key + "/final/initialization-prepared") is None
                    monkeypatch.setattr(workflow.store, "_put", write)
                    def no_record_republication(value, kind, *args, **kwargs):
                        if kind in {"candidate_initialization_observation", "delivery_final_source_initialization"}:
                            pytest.fail("Completed deterministic artifacts must be consumed read-only")
                        return put(value, kind, *args, **kwargs)
                    monkeypatch.setattr(workflow.artifacts, "put", no_record_republication)
                if "observation_" in final_input_drift:
                    candidate_before = candidates.record(original)
                    consumer_before = workflow.store.get(rid, key + "/final")
                    damaged = []
                    def damage_observation(value, kind, *args, **kwargs):
                        pointer = put(value, kind, *args, **kwargs)
                        if kind == "delivery_final_source_initialization" and not damaged:
                            observation = value["candidate"]["initialization_observation"]
                            path = workflow.artifacts.root / observation["hash"][:2] / observation["hash"]
                            if final_input_drift.endswith("missing"):
                                path.unlink()
                            else:
                                path.write_bytes(b"Retain corrupt initialization observation")
                            damaged.append(path)
                        return pointer
                    monkeypatch.setattr(workflow.artifacts, "put", damage_observation)
                    with pytest.raises(StateConflict):
                        owner.prepare_final_source(rid, key)
                    assert len(damaged) == 1
                    assert candidates.record(original) == candidate_before
                    assert workflow.store.get(rid, key + "/final") == consumer_before
                    assert workflow.store.get(rid, key + "/final/initialization") is None
                    started = workflow.store.get(rid, key + "/final/initialization-start")
                    assert started and workflow.store.get(rid, key + "/final/initialization-prepared") is None
                    def no_regeneration(value, kind, *args, **kwargs):
                        if kind in {"candidate_initialization_observation", "delivery_final_source_initialization"}:
                            pytest.fail("Lost initialization evidence cannot be regenerated")
                        return put(value, kind, *args, **kwargs)
                    monkeypatch.setattr(workflow.artifacts, "put", no_regeneration)
                    with pytest.raises(StateConflict):
                        owner.prepare_final_source(rid, key)
                    assert workflow.store.get(rid, key + "/final/initialization-start") == started
                    assert workflow.store.get(rid, key + "/final/initialization-prepared") is None
                    assert calls == before_calls and workflow.store.task_origin_state(rid) == before_budget
                    raise asyncio.CancelledError("Lost original observation blocked initialization without repair/recreation")
                ref = owner.prepare_final_source(rid, key)
                assert ref == original and owner.prepare_final_source(rid, key) == ref
                data = candidates.record(ref)
                assert data["status"] == "INITIALIZED" and not data.get("writer")
                assert not data.get("acceptance") and not data.get("execution_gate") and not data.get("gates")
                assert ref.source != value["pending"]["candidate"]["source"]
                assert data["baseline"]["commit"] == frozen["scene"]["head"]
                assert not candidates.verify_seal(ref, ref.seal).author_delta
                candidates.require_initialization_observation(ref, data)
                if "_environment" in final_input_drift:
                    prepare_environment = workflow._candidate_environment
                    original_checks = workflow._checks
                    environments = []
                    original_completed = []
                    if final_input_drift.endswith("_static_reserved"):
                        write = workflow.store._put
                        static_cut = []
                        def before_native_journal(db, run, slot, value):
                            if slot.startswith("candidate-static/") and value.get("generator") == "agent_instructions" and value.get("status") == "completed":
                                static_cut.append((slot, copy.deepcopy(value)))
                                raise asyncio.CancelledError("Real derivation finished before native completed journal and own consumer")
                            return write(db, run, slot, value)
                        monkeypatch.setattr(workflow.store, "_put", before_native_journal)
                    if "_checks_failure" in final_input_drift:
                        render_failure = workflow._agent_instruction_text
                        monkeypatch.setattr(workflow, "_agent_instruction_text",
                            lambda work, plan: render_failure(work, plan) + "\n<!-- AA2_FINAL_FAILURE_FIXTURE -->\n")
                    protected = "_protection" in final_input_drift
                    protection_results = []
                    if protected:
                        renderer = workflow._agent_instruction_text
                        monkeypatch.setattr(workflow, "_agent_instruction_text",
                            lambda work, plan: renderer(work, plan) + "\n<!-- bounded final protection fixture -->\n")
                        observe = workflow.authoring.protection_observation
                        async def actual_protection(candidate, request, **kwargs):
                            result = await observe(candidate, request, **kwargs)
                            protection_results.append((candidate, result))
                            if final_input_drift.endswith("_protection_drift"):
                                workflow.store.update(rid, replans=47)
                            elif final_input_drift.endswith("_protection_candidate"):
                                changed = candidates.record(candidate)
                                changed["execution_gate"] = workflow.artifacts.put({"fixture": "Preserve concurrent candidate control"},
                                    "candidate_control_fixture")
                                workflow.store.checkpoint(rid, "workspace-candidate/" + candidate.id, changed)
                            return result
                        monkeypatch.setattr(workflow.authoring, "protection_observation", actual_protection)
                    if final_input_drift.endswith("_protection_missing_invocation"):
                        authorize = candidates.authorize_execution
                        cuts = []
                        def gate_before_authorization(candidate, *, publication=None):
                            current = candidates.record(candidate)
                            assert current.get("gates", {}).get("protection") and not current.get("execution_gate")
                            cuts.append(candidate)
                            raise asyncio.CancelledError("Protection gate committed before execution authorization")
                        monkeypatch.setattr(candidates, "authorize_execution", gate_before_authorization)
                    if final_input_drift.endswith("_pending_drift"):
                        from auto_agents_2.delivery_design_reentry import FinalPreparation
                        save = FinalPreparation.save_pending
                        raced = []
                        def before_pending_cas(preparer, run, proposed, **kwargs):
                            if not raced:
                                changed = workflow.store.get(rid, preparer.key)
                                changed["static"] = {"concurrent": {"marker": "Preserve concurrent consumer"}}
                                workflow.store.checkpoint(rid, preparer.key, changed)
                                raced.append((preparer.key, changed))
                            return save(preparer, run, proposed, **kwargs)
                        monkeypatch.setattr(FinalPreparation, "save_pending", before_pending_cas)
                    async def actual_environment(candidate, *args, **kwargs):
                        assert candidate.id == ref.id and candidate.source == ref.source
                        assert kwargs.get("require_current") and kwargs.get("completion_out") == {}
                        environments.append(candidate)
                        result = await prepare_environment(candidate, *args, **kwargs)
                        if "_environment_published_" in final_input_drift:
                            assert workflow.store.get(rid, key + "/final-preparation/environment")
                            assert workflow.store.get(rid, "candidate-environment/" + candidate.id)["status"] == "completed"
                            raise asyncio.CancelledError("Engine completed+owner producer committed; adapter has not consumed result")
                        if final_input_drift.endswith("_environment_return"):
                            name = "candidate-environment/" + candidate.id
                            changed = workflow.store.get(rid, name)
                            producer = workflow.store.get(rid, key + "/final-preparation/environment")
                            assert producer
                            original_completed.append((producer, workflow.artifacts.json(producer), copy.deepcopy(changed)))
                            changed["plan_hash"] = "Preserve return-boundary replacement"
                            workflow.store.checkpoint(rid, name, changed)
                        return result
                    async def no_final_checks(*args, **kwargs):
                        pytest.fail("This slice must not run final checks or acceptance")
                    monkeypatch.setattr(workflow, "_candidate_environment", actual_environment)
                    monkeypatch.setattr(workflow, "_checks", no_final_checks)
                    if final_input_drift.endswith("_static_reserved"):
                        with pytest.raises(asyncio.CancelledError):
                            await owner.prepare_final_environment(rid, key)
                        monkeypatch.setattr(workflow.store, "_put", write)
                        assert len(static_cut) == 1 and not environments
                        native_key, finished = static_cut[0]
                        reserved_journal = workflow.store.get(rid, native_key)
                        assert reserved_journal["status"] == "reserved"
                        assert workflow.store.get(rid, key + "/final-preparation/static/agent_instructions/completed") is None
                        derive = candidates.derive_text
                        def no_repeat_finished(source, **kwargs):
                            if kwargs["generator"] == "agent_instructions":
                                pytest.fail("Unique completed original AGENTS derivation must be consumed read-only")
                            return derive(source, **kwargs)
                        monkeypatch.setattr(candidates, "derive_text", no_repeat_finished)
                        monkeypatch.setattr(workflow, "_agent_instruction_text", lambda *args: pytest.fail("Frozen original static text must not render again"))
                    if final_input_drift.endswith("_protection_missing_invocation"):
                        with pytest.raises(asyncio.CancelledError):
                            await owner.prepare_final_environment(rid, key)
                        assert len(cuts) == 1 and protection_results and not environments
                        stopped = cuts[0]
                        before_candidate = candidates.record(stopped)
                        before_consumer = workflow.store.get(rid, key + "/final-preparation")
                        protection = workflow.artifacts.json(before_candidate["gates"]["protection"])
                        operation = protection["operation"]
                        workflow.store.checkpoint(rid, "invocation/" + operation, None)
                        async def no_reviewer(*args, **kwargs):
                            pytest.fail("A committed protection producer must not reissue missing invocation")
                        monkeypatch.setattr(workflow.agent, "invoke", no_reviewer)
                        monkeypatch.setattr(candidates, "authorize_execution", authorize)
                        with pytest.raises(StateConflict):
                            await owner.prepare_final_environment(rid, key)
                        assert candidates.record(stopped) == before_candidate
                        assert workflow.store.get(rid, key + "/final-preparation") == before_consumer
                        assert workflow.store.get(rid, "invocation/" + operation) is None
                        assert not environments and workflow.store.task_origin_state(rid) == before_budget
                        raise asyncio.CancelledError("Missing committed protection invocation refused without reviewer replay")
                    if final_input_drift.endswith(("_protection_drift", "_pending_drift", "_protection_candidate")):
                        with pytest.raises(StateConflict):
                            await owner.prepare_final_environment(rid, key)
                        assert not environments
                        if protected:
                            assert protection_results and protection_results[0][1][1]["approved"] is True
                            rejected_ref = protection_results[0][0]
                            actual = candidates.record(rejected_ref)
                            assert not actual.get("gates", {}).get("protection")
                            assert workflow.store.get(rid, key + "/final-preparation/protection/" + rejected_ref.seal["hash"]) is None
                            if final_input_drift.endswith("_protection_candidate"):
                                assert workflow.artifacts.json(actual["execution_gate"]) == {"fixture": "Preserve concurrent candidate control"}
                            else:
                                assert not actual.get("execution_gate") and workflow.store.run(rid)["data"]["replans"] == 47
                        else:
                            assert len(raced) == 1 and workflow.store.get(rid, raced[0][0]) == raced[0][1]
                            # Static preparation may already have completed an
                            # owned derivation before the consumer CAS refuses.
                            # Consume its exact chain; the original directory
                            # identity and initialization input remain unchanged.
                            advanced = candidates.derived_ref(ref)
                            assert advanced.model_copy(update={"seal": ref.seal}) == ref
                            assert candidates.record(advanced)["ref"] == advanced.model_dump()
                        assert workflow.store.task_origin_state(rid) == before_budget
                        raise asyncio.CancelledError("Final protection/pending CAS refused actual drift before environment")
                    if "_environment_published_" in final_input_drift:
                        with pytest.raises(asyncio.CancelledError):
                            await owner.prepare_final_environment(rid, key)
                        assert len(environments) == 1
                        before_pending = workflow.store.get(rid, key + "/final-preparation")
                        assert before_pending.get("environment_completion") is None
                        before_environment = workflow.store.get(rid, "candidate-environment/" + ref.id)
                        async def no_environment_reexecution(*args, **kwargs):
                            pytest.fail("The original completed environment must be reconciled read-only")
                        monkeypatch.setattr(workflow, "_candidate_environment", no_environment_reexecution)
                        if final_input_drift.endswith("_tamper"):
                            changed = copy.deepcopy(before_environment)
                            changed["environment"]["resolution"] = workflow.artifacts.put({
                                "version": 1, "environment_hash": before_environment["environment"]["fingerprint"],
                                "fixture": "SYNTHETIC_REPLACEMENT_RESOLUTION"}, "environment_resolution")
                            assert {**changed["environment"], "resolution": before_environment["environment"]["resolution"]} == before_environment["environment"]
                            workflow.store.checkpoint(rid, "candidate-environment/" + ref.id, changed)
                            frozen_calls = list(calls)
                            with pytest.raises(StateConflict):
                                await owner.prepare_final_environment(rid, key)
                            assert workflow.store.get(rid, "candidate-environment/" + ref.id) == changed
                            assert workflow.store.get(rid, key + "/final-preparation") == before_pending
                            assert calls == frozen_calls and workflow.store.task_origin_state(rid) == before_budget
                            raise asyncio.CancelledError("Resolution-only replacement refused against original atomic publication")
                    if final_input_drift.endswith("_environment_return"):
                        with pytest.raises(StateConflict):
                            await owner.prepare_final_environment(rid, key)
                        assert len(environments) == 1
                        assert workflow.store.get(rid, "candidate-environment/" + ref.id)["plan_hash"] == "Preserve return-boundary replacement"
                        assert len(original_completed) == 1
                        producer, proof, completed = original_completed[0]
                        assert workflow.store.get(rid, key + "/final-preparation/environment") == producer
                        assert workflow.artifacts.json(producer) == proof and proof["completion"] == completed
                        assert completed["plan_hash"] == digest(plan.model_dump())
                        assert workflow.store.get(rid, key + "/final-preparation").get("environment_completion") is None
                        assert workflow.store.task_origin_state(rid) == before_budget
                        raise asyncio.CancelledError("Actual environment receipt replacement refused before consumer publication")
                    pending, current, environment = await owner.prepare_final_environment(rid, key)
                    assert len(environments) == 1 and current.id == ref.id and current.source == ref.source
                    assert current.directory_identity == ref.directory_identity
                    assert pending["environment_completion"] == workflow.store.get(rid, "candidate-environment/" + ref.id)
                    assert pending["environment_completion"]["status"] == "completed"
                    assert pending["environment_completion"]["plan_hash"] == digest(plan.model_dump())
                    # The standard offline workflow fixture explicitly leaves
                    # native package inventory unrecorded (with_resolution is a
                    # no-op). Assert the complete actual envelope, not invented
                    # package evidence or live environment qualification.
                    assert pending["environment_completion"]["environment"]["resolution"] == environment.resolution
                    assert pending["request"]["design_review"]["status"] == "approved"
                    assert set(pending["static"]) >= {"agent_instructions", "runtime_instructions"}
                    ready = candidates.record(current)
                    assert not ready.get("writer") and not ready.get("acceptance") and not ready.get("commit")
                    assert not ({"formal_checks", "final_review"} & ready.get("gates", {}).keys())
                    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                    assert calls.count(("implement", False)) == before_calls.count(("implement", False))
                    assert workflow.store.task_origin_state(rid) == before_budget
                    if "_environment_checks" in final_input_drift:
                        from auto_agents_2.candidate_workspace import current_execution
                        check_sources = []
                        check_race = []
                        with workflow.store.connect() as db:
                            original_verify = workflow.store.checkpoint_rows_db(db, rid, prefix="verify/")
                        if final_input_drift.endswith(("_checks_action", "_checks_input")):
                            boundary = workflow._storage_boundary
                            async def after_checks_storage(run, stage, **kwargs):
                                result = await boundary(run, stage, **kwargs)
                                from auto_agents_2.delivery_design_reentry import _final_checks_guard
                                if stage == "verification" and _final_checks_guard.get() is not None and not check_race:
                                    if final_input_drift.endswith("_checks_action"):
                                        name, changed = "recovery/final-action", {"fixture": "Preserve concurrent final action"}
                                        workflow.store.checkpoint(rid, name, changed)
                                    else:
                                        from auto_agents_2.state_codec import put_wire_db
                                        name, changed = key + "/final-checks/input", None
                                        with pytest.raises(StateConflict, match="immutable"):
                                            workflow.store.checkpoint(rid, name, changed)
                                        with workflow.store.connect() as db:
                                            db.execute("BEGIN IMMEDIATE")
                                            put_wire_db(db, rid, name, json.dumps(changed), replace=True)
                                    check_race.append((name, changed))
                                return result
                            monkeypatch.setattr(workflow, "_storage_boundary", after_checks_storage)
                            async def no_verifier_spawn(*args, **kwargs):
                                pytest.fail("Changed final input/action at last storage await must prevent verifier entry/spawn")
                            monkeypatch.setattr(workflow.verifier, "run_candidate", no_verifier_spawn)
                        if final_input_drift.endswith("_checks_report"):
                            assess = workflow._verification_problem
                            def remove_final_report(run, commands, checks, work, selected_environment, **kwargs):
                                problem = assess(run, commands, checks, work, selected_environment, **kwargs)
                                if str(work) == current.source and kwargs.get("publish") is False and not check_race:
                                    assert problem is None
                                    report = next(check.report for check in checks if check.report)
                                    path = workflow.artifacts.root / report["hash"][:2] / report["hash"]
                                    path.unlink()
                                    check_race.append(path)
                                return problem
                            monkeypatch.setattr(workflow, "_verification_problem", remove_final_report)
                        async def actual_final_checks(run, commands, work, selected_environment, *args, **kwargs):
                            execution = current_execution()
                            assert run == rid and str(work) == current.source
                            assert execution.candidate.id == current.id and execution.candidate.source == str(work)
                            assert kwargs["phase"] == "final" and kwargs["operation"] == key + "/final-checks"
                            check_sources.append(execution.candidate)
                            result = await original_checks(run, commands, work, selected_environment, *args, **kwargs)
                            if final_input_drift.endswith("_checks_failure_wrapper"):
                                assert any(row.process_exit_code == 7 and row.report == {} for row in result)
                                raise asyncio.CancelledError("Actual no-JUnit pure command failed before owner outcome publication")
                            if final_input_drift.endswith("_checks_wrapper"):
                                raise asyncio.CancelledError("Real immutable verifier batch+wrapper completed before owner publication")
                            return result
                        monkeypatch.setattr(workflow, "_checks", actual_final_checks)
                        if "_checks_failure" in final_input_drift:
                            assert any("AA2_FINAL_FAILURE_FIXTURE" in " ".join(command.argv) for command in plan.final_checks)
                            if final_input_drift.endswith("_checks_failure_wrapper"):
                                with pytest.raises(asyncio.CancelledError):
                                    await owner.check_final_candidate(rid, key)
                                input_value = workflow.artifacts.json(workflow.store.get(rid, key + "/final-checks/input"))
                                wrapper_key = input_value["producer"]
                                batch = workflow.store.get(rid, "verification/batches/" + wrapper_key)
                                assert any(row["process_exit_code"] == 7 and row["report"] == {} for row in batch["checks"])
                                changed = workflow.store.get(rid, wrapper_key)
                                for row in changed["checks"]:
                                    row.update(exit_code=0, process_exit_code=0, failure_reasons=[], output="Preserve falsely green pure-command wrapper")
                                workflow.store.checkpoint(rid, wrapper_key, changed)
                                monkeypatch.setattr(workflow, "_checks", no_final_checks)
                                with pytest.raises(StateConflict, match="immutable original verification batch"):
                                    await owner.check_final_candidate(rid, key)
                                assert workflow.store.get(rid, wrapper_key) == changed
                                assert workflow.store.get(rid, "verification/batches/" + wrapper_key) == batch
                                assert workflow.store.get(rid, key + "/final-checks") is None
                            else:
                                result = await owner.check_final_candidate(rid, key)
                                assert result["passed"] is False and result["failure"]["kind"] == "checks"
                                assert any(row["process_exit_code"] == row["exit_code"] == 7 and row["report"] == {} for row in result["checks"])
                                monkeypatch.setattr(workflow, "_checks", no_final_checks)
                                assert await owner.check_final_candidate(rid, key) == result
                            with workflow.store.connect() as db:
                                assert workflow.store.checkpoint_rows_db(db, rid, prefix="verify/") == original_verify
                            assert len(check_sources) == 1 and workflow.store.task_origin_state(rid) == before_budget
                            assert not candidates.record(current).get("acceptance")
                            raise asyncio.CancelledError("Real pure-command failure retained without global evidence pollution or replay")
                        if final_input_drift.endswith(("_checks_action", "_checks_input", "_checks_report")):
                            with pytest.raises(StateConflict):
                                await owner.check_final_candidate(rid, key)
                            assert len(check_sources) == len(check_race) == 1
                            assert workflow.store.get(rid, key + "/final-checks") is None
                            if final_input_drift.endswith("_checks_report"):
                                assert not check_race[0].exists()
                            else:
                                assert workflow.store.get(rid, check_race[0][0]) == check_race[0][1]
                            with workflow.store.connect() as db:
                                assert workflow.store.checkpoint_rows_db(db, rid, prefix="verify/") == original_verify
                            assert workflow.store.task_origin_state(rid) == before_budget
                            raise asyncio.CancelledError("Final checks input/evidence drift preserved and refused without publication")
                        if final_input_drift.endswith("_checks_wrapper"):
                            with pytest.raises(asyncio.CancelledError):
                                await owner.check_final_candidate(rid, key)
                            input_value = workflow.artifacts.json(workflow.store.get(rid, key + "/final-checks/input"))
                            producer_key = input_value["producer"]
                            original_batch = workflow.store.get(rid, "verification/batches/" + producer_key)
                            changed = workflow.store.get(rid, producer_key)
                            assert original_batch["phase"] == changed["status"] == "completed"
                            changed["checks"][0].update(output="Preserve tampered success-shaped wrapper", exit_code=0,
                                process_exit_code=0, failure_reasons=[])
                            workflow.store.checkpoint(rid, producer_key, changed)
                            monkeypatch.setattr(workflow, "_checks", no_final_checks)
                            with pytest.raises(StateConflict, match="immutable original verification batch"):
                                await owner.check_final_candidate(rid, key)
                            assert workflow.store.get(rid, producer_key) == changed
                            assert workflow.store.get(rid, "verification/batches/" + producer_key) == original_batch
                            assert workflow.store.get(rid, key + "/final-checks") is None and len(check_sources) == 1
                            assert workflow.store.task_origin_state(rid) == before_budget
                            raise asyncio.CancelledError("Mutable completed wrapper refused against original immutable batch, no reexecution")
                        result = await owner.check_final_candidate(rid, key)
                        assert len(check_sources) == 1 and result["passed"] is True and result["failure"] is None
                        assert result["candidate"] == check_sources[0].model_dump()
                        assert all(row["exit_code"] == row["process_exit_code"] == 0 for row in result["checks"])
                        assert any(row["report"] and row["test_ids"] for row in result["checks"])
                        producer = workflow.store.get(rid, result["producer"])
                        assert producer["checks"] == result["checks"] and producer["binding"] == result["execution"]
                        monkeypatch.setattr(workflow, "_checks", no_final_checks)
                        assert await owner.check_final_candidate(rid, key) == result
                        assert workflow.store.task_origin_state(rid) == before_budget and len(environments) == 1
                        checked = candidates.record(current)
                        assert not checked.get("acceptance") and not checked.get("commit")
                        assert not checked.get("gates", {}).get("final_review")
                        if "_checks_review" in final_input_drift:
                            # Record the actual previously returned synthetic
                            # response as proposal history, never as acceptance.
                            proposal = workflow.agent.returned_implementation_proposal
                            response = workflow.artifacts.put(proposal, "implement")
                            workflow.store.event(rid, "artifact.created", {"stage": "implement",
                                "operation": "develop/task/T2", "artifact": response})
                            invoke = workflow.agent.invoke
                            final_reviews = []
                            async def actual_final_review(stage, context, schema, work, run, operation, fresh=False, *, access=None):
                                assert stage == "verify" and fresh and operation == key + "/final-review"
                                assert str(work) == current.source and access == workflow._final_review_access(current)
                                assert context["design_review"]["status"] == "approved"
                                assert context["source_history"] and "preview_contracts" in context
                                history = workflow.artifacts.json(context["source_history"]["artifact"])
                                assert any(row["status"] == "proposal_only" and row["proposal_hash"] == digest(proposal)
                                           for row in history["proposals"])
                                assert context["evidence"] == result["checks"]
                                assert context["verification_observation"]["checks_hash"] == digest(result["checks"])
                                assert context["controller_review_basis"]["source_hash"] == result["checks"][0]["source_hash"]
                                final_reviews.append((str(work), access.model_dump()))
                                return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
                            monkeypatch.setattr(workflow.agent, "invoke", actual_final_review)
                            review_race = []
                            if final_input_drift.endswith("_review_last_await"):
                                boundary = workflow._storage_boundary
                                async def drift_final_review_owner(run, stage, **kwargs):
                                    result = await boundary(run, stage, **kwargs)
                                    from auto_agents_2.delivery_design_reentry import _final_review_dispatch
                                    if stage == "provider" and _final_review_dispatch.get() is not None and not review_race:
                                        workflow.store.update(rid, replans=47)
                                        review_race.append(True)
                                    return result
                                monkeypatch.setattr(workflow, "_storage_boundary", drift_final_review_owner)
                            elif final_input_drift.endswith("_review_return_identity"):
                                call = workflow._invoke
                                async def replace_completed_review_identity(*args, **kwargs):
                                    returned = await call(*args, **kwargs)
                                    if args[5] == key + "/final-review" and not review_race:
                                        name = "invocation/" + args[5]
                                        changed = workflow.store.get(rid, name)
                                        changed["identity"] = "Preserve return-boundary identity-only replacement"
                                        workflow.store.checkpoint(rid, name, changed)
                                        review_race.append((name, changed))
                                    return returned
                                monkeypatch.setattr(workflow, "_invoke", replace_completed_review_identity)
                            if final_input_drift.endswith(("_review_last_await", "_review_return_identity")):
                                with pytest.raises(StateConflict):
                                    await owner.review_final_candidate(rid, key)
                                assert len(review_race) == 1
                                assert workflow.store.get(rid, key + "/final-review") is None
                                if final_input_drift.endswith("_review_last_await"):
                                    assert final_reviews == [] and workflow.store.run(rid)["data"]["replans"] == 47
                                    assert workflow.store.get(rid, "invocation/" + key + "/final-review") is None
                                else:
                                    assert len(final_reviews) == 1
                                    name, changed = review_race[0]
                                    assert workflow.store.get(rid, name) == changed
                                    async def no_replacement_review(*args, **kwargs):
                                        pytest.fail("Changed completed review cannot be replayed")
                                    monkeypatch.setattr(workflow.agent, "invoke", no_replacement_review)
                                    with pytest.raises(StateConflict):
                                        await owner.review_final_candidate(rid, key)
                                    assert workflow.store.get(rid, name) == changed
                                assert candidates.record(current) == checked and workflow.store.task_origin_state(rid) == before_budget
                                assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                with workflow.store.connect() as db:
                                    assert workflow.store.checkpoint_rows_db(db, rid, prefix="verify/") == original_verify
                                raise asyncio.CancelledError("Actual final review drift refused without publication, replay or acceptance")
                            reviewed = await owner.review_final_candidate(rid, key)
                            assert reviewed["candidate"] == current.model_dump() and reviewed["checks"] == result
                            assert reviewed["review"]["approved"] and len(final_reviews) == 1
                            assert reviewed["authority"]["operation"] == key + "/final-review"
                            assert workflow.artifacts.json(reviewed["invocation"]["artifact"]) == reviewed["review"]
                            async def no_review_reexecution(*args, **kwargs):
                                pytest.fail("Completed final review must consume its original invocation without replay")
                            monkeypatch.setattr(workflow.agent, "invoke", no_review_reexecution)
                            assert await owner.review_final_candidate(rid, key) == reviewed
                            assert len(final_reviews) == len(check_sources) == len(environments) == 1
                            assert candidates.record(current) == checked and workflow.store.task_origin_state(rid) == before_budget
                            assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                            with workflow.store.connect() as db:
                                assert workflow.store.checkpoint_rows_db(db, rid, prefix="verify/") == original_verify
                            if "_review_acceptance" in final_input_drift:
                                for gate in ("formal_checks", "final_review"):
                                    with pytest.raises(StateConflict, match="original owner publication guard"):
                                        candidates.retain_gate(current, gate, [reviewed["invocation"]["artifact"]], passed=True)
                                with pytest.raises(StateConflict, match="original owner publication guard"):
                                    candidates.accept(current, pending["metadata"])
                                retain, accept, gate_calls, acceptance_calls, acceptance_race = candidates.retain_gate, candidates.accept, [], [], []
                                def actual_gate(candidate, gate, evidence, **kwargs):
                                    receipt = retain(candidate, gate, evidence, **kwargs)
                                    gate_calls.append(gate)
                                    if final_input_drift.endswith("_acceptance_gate_cut") and gate == "formal_checks" and not acceptance_race:
                                        acceptance_race.append(True)
                                        raise asyncio.CancelledError("Actual first gate+producer committed before next gate")
                                    return receipt
                                def actual_accept(candidate, metadata, *, publication=None):
                                    acceptance_calls.append(candidate.id)
                                    if final_input_drift.endswith("_acceptance_budget"):
                                        publish = publication
                                        def changed_owner(ref, after, receipt):
                                            workflow.store.update(rid, replans=47)
                                            acceptance_race.append(True)
                                            return publish(ref, after, receipt)
                                        publication = changed_owner
                                    return accept(candidate, metadata, publication=publication)
                                monkeypatch.setattr(candidates, "retain_gate", actual_gate)
                                monkeypatch.setattr(candidates, "accept", actual_accept)
                                if final_input_drift.endswith("_acceptance_gate_cut"):
                                    with pytest.raises(asyncio.CancelledError):
                                        await owner.accept_final_candidate(rid, key)
                                    assert gate_calls == ["formal_checks"] and acceptance_calls == []
                                    assert workflow.store.get(rid, key + "/final-acceptance/gates/formal_checks")
                                    assert workflow.store.get(rid, key + "/final-acceptance/gates/final_review") is None
                                    assert workflow.store.get(rid, key + "/final-acceptance") is None
                                    def resume_gate(candidate, gate, evidence, **kwargs):
                                        assert gate == "final_review", "Completed formal gate must not be issued again"
                                        return actual_gate(candidate, gate, evidence, **kwargs)
                                    monkeypatch.setattr(candidates, "retain_gate", resume_gate)
                                elif final_input_drift.endswith("_acceptance_budget"):
                                    with pytest.raises(StateConflict):
                                        await owner.accept_final_candidate(rid, key)
                                    assert acceptance_race == [True] and gate_calls == ["formal_checks", "final_review"]
                                    assert acceptance_calls == [current.id] and workflow.store.run(rid)["data"]["replans"] == 47
                                    assert workflow.store.get(rid, key + "/final-acceptance") is None
                                    after = candidates.record(current)
                                    assert after["status"] != "ACCEPTED" and not after.get("acceptance") and not after.get("commit")
                                    assert workflow.store.task_origin_state(rid) == before_budget and len(final_reviews) == len(check_sources) == len(environments) == 1
                                    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                    raise asyncio.CancelledError("Final acceptance transaction refused budget drift, preserving new value and original source")
                                accepted = await owner.accept_final_candidate(rid, key)
                                after = candidates.record(current)
                                assert accepted["candidate"] == current.model_dump() and after["status"] == "ACCEPTED"
                                assert after["acceptance"] == accepted["acceptance"] and not after.get("commit") and not after.get("writer")
                                mutable = {"status", "acceptance", "gates", "gate_history"}
                                assert {k: v for k, v in after.items() if k not in mutable} == {k: v for k, v in checked.items() if k not in mutable}
                                receipt = workflow.artifacts.json(accepted["acceptance"])
                                assert receipt["seal"] == current.seal and receipt["contracts"] == checked["spec"]["contracts"]
                                assert {"formal_checks", "final_review"} <= receipt["gates"].keys()
                                assert workflow.artifacts.json(receipt["metadata"]) == pending["metadata"]
                                assert gate_calls == ["formal_checks", "final_review"] and acceptance_calls == [current.id]
                                def no_acceptance_replay(*args, **kwargs):
                                    pytest.fail("Completed final acceptance must consume its original producer read-only")
                                monkeypatch.setattr(candidates, "retain_gate", no_acceptance_replay)
                                monkeypatch.setattr(candidates, "accept", no_acceptance_replay)
                                assert await owner.accept_final_candidate(rid, key) == accepted
                                assert candidates.record(current) == after and workflow.store.task_origin_state(rid) == before_budget
                                assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                if "_acceptance_git_" in final_input_drift:
                                    from auto_agents_2.workspace import CandidateGit, git
                                    git_dir = Path(git(workflow.project, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                                    shared_index = (git_dir / "index").read_bytes()
                                    public_head = git(workflow.project, "rev-parse", "HEAD")
                                    private_ref = f"refs/aa2/{rid}/candidates/{current.id}"
                                    assert git(workflow.project, "for-each-ref", "--format=%(objectname)", private_ref) == ""
                                    def no_git_write(*args, **kwargs):
                                        pytest.fail("Final Git input reservation must not build a tree, commit or accept Git")
                                    committing = "_git_commit" in final_input_drift or "_git_handoff" in final_input_drift
                                    if not committing:
                                        monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
                                        monkeypatch.setattr(CandidateGit, "commit", no_git_write)
                                        monkeypatch.setattr(workflow.workspaces, "accept_candidate", no_git_write)
                                    pointer, git_input = await owner.reserve_final_git(rid, key)
                                    assert git_input["before"] == after and git_input["acceptance"] == accepted
                                    assert git_input["control"]["index"] == str(workflow.store.root / "candidate-control" / rid / current.id / "index")
                                    put = workflow.artifacts.put
                                    def no_new_git_input(value, kind, *args, **kwargs):
                                        assert kind != "delivery_final_git_input", "Reserved input must be consumed read-only"
                                        return put(value, kind, *args, **kwargs)
                                    monkeypatch.setattr(workflow.artifacts, "put", no_new_git_input)
                                    assert await owner.reserve_final_git(rid, key) == (pointer, git_input)
                                    expected_ref, expected_candidate = "", after
                                    if committing:
                                        integration = Path(workflow.store.get(rid, key + "/plan-activation")["journal"]["integration"])
                                        integration_head = git(integration, "rev-parse", "HEAD")
                                        if final_input_drift.endswith("_git_commit_after_git"):
                                            git_accept = workflow.workspaces.accept_candidate
                                            git_cut = []
                                            def after_real_private_git(service, ref, acceptance, message, **kwargs):
                                                publication = kwargs["publication"]
                                                def before_store(candidate, source):
                                                    if source["status"] == "COMMITTED" and not git_cut:
                                                        assert git(workflow.project, "for-each-ref", "--format=%(objectname)", private_ref) == source["commit"]
                                                        git_cut.append(source["commit"])
                                                        raise asyncio.CancelledError("Real private Git/ref completed before Store commit publication")
                                                    return publication(candidate, source)
                                                return git_accept(service, ref, acceptance, message, **{**kwargs, "publication": before_store})
                                            monkeypatch.setattr(workflow.workspaces, "accept_candidate", after_real_private_git)
                                            with pytest.raises(asyncio.CancelledError):
                                                await owner.commit_final_candidate(rid, key)
                                            assert len(git_cut) == 1
                                            assert workflow.store.get(rid, key + "/final-git")["phase"] == "intent"
                                            assert candidates.record(current)["status"] == "ACCEPTED"
                                            monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
                                            monkeypatch.setattr(CandidateGit, "commit", no_git_write)
                                            monkeypatch.setattr(workflow.workspaces, "accept_candidate", no_git_write)
                                        elif final_input_drift.endswith("_git_commit_before_tree"):
                                            git_accept = workflow.workspaces.accept_candidate
                                            tree_race = []
                                            def changed_before_first_git(service, ref, acceptance, message, **kwargs):
                                                before_tree = kwargs["before_tree"]
                                                def drift_before_tree(candidate, source, *args):
                                                    workflow.store.update(rid, replans=47)
                                                    tree_race.append(True)
                                                    return before_tree(candidate, source, *args)
                                                return git_accept(service, ref, acceptance, message,
                                                    **{**kwargs, "before_tree": drift_before_tree})
                                            monkeypatch.setattr(workflow.workspaces, "accept_candidate", changed_before_first_git)
                                            monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
                                            monkeypatch.setattr(CandidateGit, "commit", no_git_write)
                                            with pytest.raises(StateConflict):
                                                await owner.commit_final_candidate(rid, key)
                                            assert tree_race == [True] and workflow.store.run(rid)["data"]["replans"] == 47
                                            assert candidates.record(current) == after
                                            assert workflow.store.get(rid, key + "/final-git")["phase"] == "reserved"
                                            assert workflow.store.get(rid, key + "/final-git-intent") is None
                                            assert (git_dir / "index").read_bytes() == shared_index
                                            assert git(workflow.project, "rev-parse", "HEAD") == public_head
                                            assert git(integration, "rev-parse", "HEAD") == integration_head
                                            assert git(workflow.project, "for-each-ref", "--format=%(objectname)", private_ref) == ""
                                            assert workflow.store.task_origin_state(rid) == before_budget
                                            raise asyncio.CancelledError("Actual before-tree budget drift refused without Git write or source replacement")
                                        committed_ref, commit = await owner.commit_final_candidate(rid, key)
                                        assert committed_ref == current
                                        expected_ref, expected_candidate = commit, candidates.record(current)
                                        assert expected_candidate["status"] == "COMMITTED" and expected_candidate["commit"] == commit
                                        intent = expected_candidate["commit_intent"]
                                        assert intent["seal"] == current.seal and intent["acceptance"] == accepted["acceptance"]
                                        assert intent["parents"] == [after["baseline"]["commit"]]
                                        controller = CandidateGit(workflow.project, Path(current.source),
                                            workflow.store.root / "candidate-control" / rid / current.id, readonly=True)
                                        controller.require_tree(intent["tree"], after["baseline"], candidates.verify_seal(current, current.seal), workflow.artifacts)
                                        controller.require_checkout_bytes(intent["tree"], candidates.verify_seal(current, current.seal))
                                        controller.require_commit(intent, commit)
                                        assert workflow.artifacts.json(workflow.store.get(rid, key + "/final-git-intent")) == {
                                            "version": 1, "input": pointer, "intent": intent}
                                        assert workflow.store.get(rid, key + "/final-git")["phase"] == "committed"
                                        assert git(integration, "rev-parse", "HEAD") == integration_head
                                        monkeypatch.setattr(CandidateGit, "build_tree", no_git_write)
                                        monkeypatch.setattr(CandidateGit, "commit", no_git_write)
                                        monkeypatch.setattr(workflow.workspaces, "accept_candidate", no_git_write)
                                        assert await owner.commit_final_candidate(rid, key) == (current, commit)
                                        if "_git_handoff_ff" in final_input_drift:
                                            if final_input_drift.endswith("_handoff_ff_after_git"):
                                                handoff = workflow.workspaces.handoff_candidate
                                                ff_cut = []
                                                def ff_before_store(service, ref, target, **kwargs):
                                                    publication = kwargs["publication"]
                                                    def before_store(candidate, source):
                                                        if source["status"] == "INTEGRATED" and not ff_cut:
                                                            assert git(integration, "rev-parse", "HEAD") == commit
                                                            ff_cut.append(commit)
                                                            raise asyncio.CancelledError("Actual final FF completed before Store receipt publication")
                                                        return publication(candidate, source)
                                                    return handoff(service, ref, target, **{**kwargs, "publication": before_store})
                                                monkeypatch.setattr(workflow.workspaces, "handoff_candidate", ff_before_store)
                                                with pytest.raises(asyncio.CancelledError):
                                                    await owner.handoff_final_candidate(rid, key)
                                                assert ff_cut == [commit]
                                                assert workflow.store.get(rid, key + "/final-handoff")["phase"] == "intent"
                                                assert candidates.record(current)["status"] == "COMMITTED"
                                                monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_git_write)
                                            elif final_input_drift.endswith("_handoff_ff_budget"):
                                                handoff = workflow.workspaces.handoff_candidate
                                                after_ff_race = []
                                                def ff_then_budget_drift(service, ref, target, **kwargs):
                                                    publication = kwargs["publication"]
                                                    def changed_before_store(candidate, source):
                                                        if source["status"] == "INTEGRATED" and not after_ff_race:
                                                            assert git(integration, "rev-parse", "HEAD") == commit
                                                            after_ff_race.append((candidates.record(current),
                                                                workflow.store.get(rid, key + "/final-handoff")))
                                                            workflow.store.update(rid, replans=47)
                                                        return publication(candidate, source)
                                                    return handoff(service, ref, target, **{**kwargs, "publication": changed_before_store})
                                                monkeypatch.setattr(workflow.workspaces, "handoff_candidate", ff_then_budget_drift)
                                                with pytest.raises(StateConflict):
                                                    await owner.handoff_final_candidate(rid, key)
                                                assert len(after_ff_race) == 1 and workflow.store.run(rid)["data"]["replans"] == 47
                                                assert candidates.record(current) == after_ff_race[0][0]
                                                assert workflow.store.get(rid, key + "/final-handoff") == after_ff_race[0][1]
                                                assert after_ff_race[0][1]["phase"] == "intent"
                                                assert candidates.record(current)["status"] == "COMMITTED"
                                                assert git(integration, "rev-parse", "HEAD") == commit
                                                monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_git_write)
                                                with pytest.raises(StateConflict):
                                                    await owner.handoff_final_candidate(rid, key)
                                                assert git(integration, "rev-parse", "HEAD") == commit
                                                assert (git_dir / "index").read_bytes() == shared_index
                                                assert git(workflow.project, "rev-parse", "HEAD") == public_head
                                                assert workflow.store.task_origin_state(rid) == before_budget
                                                assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                                raise asyncio.CancelledError("Actual FF afterimage retained while final Store publication atomically refused budget drift")
                                            handed_ref, handed_commit = await owner.handoff_final_candidate(rid, key)
                                            assert (handed_ref, handed_commit) == (current, commit)
                                            integrated = candidates.record(current)
                                            assert integrated["status"] == "INTEGRATED" and integrated["commit"] == commit
                                            assert integrated["handoff_receipt"] == {**integrated["handoff_intent"], "status": "completed"}
                                            mutable = {"status", "handoff_intent", "handoff_receipt"}
                                            assert {k: v for k, v in integrated.items() if k not in mutable} == {
                                                k: v for k, v in expected_candidate.items() if k not in mutable}
                                            expected_candidate = integrated
                                            assert git(integration, "rev-parse", "HEAD") == commit
                                            assert workflow.store.get(rid, key + "/final-handoff")["phase"] == "completed"
                                            frozen_tasks = workflow.artifacts.json(workflow.store.get(rid, key + "/final-input"))["tasks"]
                                            for task_id, original in frozen_tasks.items():
                                                assert workflow.store.get(rid, "develop/task/" + task_id) == original["consumer"]
                                                assert workflow.store.get(rid, "task_state/" + task_id) == original["state"]
                                            monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_git_write)
                                            assert await owner.handoff_final_candidate(rid, key) == (current, commit)
                                            assert candidates.record(current) == integrated
                                            assert git(integration, "rev-parse", "HEAD") == commit
                                            assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                            assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                            if "_handoff_ff_result" in final_input_drift:
                                                original_globals = {name: workflow.store.get(rid, name) for name in (
                                                    "verify/identity", "verify/checks", "verify/review", "verify/candidate",
                                                    "automation/final-round", "automation/progress/final", "rounds/final",
                                                    "recovery/final-action", "delivery/journal")}
                                                if final_input_drift.endswith("_ff_result_refusals"):
                                                    from auto_agents_2.review_evidence import ReviewEvidence
                                                    put_result, read_result = workflow.artifacts.put, workflow.artifacts.json
                                                    produced, missing_reads, races = [], [], []
                                                    consumer_key = key + "/final-checks/review-evidence"
                                                    consumer_before = workflow.store.get(rid, consumer_key)
                                                    def unreadable_result(ref):
                                                        if produced and ref == produced[0]:
                                                            missing_reads.append(ref)
                                                            raise ValueError("Injected final result storage read fault before BEGIN publication")
                                                        return read_result(ref)
                                                    def result_then_read_fault(body, kind, *args, **kwargs):
                                                        pointer = put_result(body, kind, *args, **kwargs)
                                                        if kind == "delivery_final_verified" and not produced:
                                                            produced.append(pointer)
                                                            monkeypatch.setattr(workflow.artifacts, "json", unreadable_result)
                                                        return pointer
                                                    monkeypatch.setattr(workflow.artifacts, "put", result_then_read_fault)
                                                    with pytest.raises(StateConflict):
                                                        await owner.publish_final_verified(rid, key)
                                                    assert len(produced) == 1 and missing_reads
                                                    assert workflow.store.get(rid, key + "/final-verified") is None
                                                    assert workflow.store.get(rid, consumer_key) == consumer_before
                                                    assert workflow.store.task_origin_state(rid) == before_budget
                                                    assert {name: workflow.store.get(rid, name) for name in original_globals} == original_globals
                                                    monkeypatch.setattr(workflow.artifacts, "json", read_result)
                                                    assert read_result(produced[0])["candidate"] == integrated
                                                    monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                    monkeypatch.setattr(owner, "handoff_final_candidate", no_git_write)
                                                    complete_result = ReviewEvidence.complete
                                                    def budget_before_result_transaction(service, *args, **kwargs):
                                                        workflow.store.update(rid, replans=47)
                                                        races.append(47)
                                                        return complete_result(service, *args, **kwargs)
                                                    monkeypatch.setattr(ReviewEvidence, "complete", budget_before_result_transaction)
                                                    with pytest.raises(StateConflict):
                                                        await owner.publish_final_verified(rid, key)
                                                    assert races == [47] and workflow.store.run(rid)["data"]["replans"] == 47
                                                    assert workflow.store.get(rid, key + "/final-verified") is None
                                                    assert workflow.store.get(rid, consumer_key) == consumer_before
                                                    assert candidates.record(current) == integrated
                                                    assert workflow.store.task_origin_state(rid) == before_budget
                                                    assert {name: workflow.store.get(rid, name) for name in original_globals} == original_globals
                                                    with pytest.raises(StateConflict):
                                                        await owner.publish_final_verified(rid, key)
                                                    assert races == [47] and len(final_reviews) == len(check_sources) == len(environments) == 1
                                                    raise asyncio.CancelledError("Final result read fault and real pre-BEGIN budget drift refused atomically")
                                                if final_input_drift.endswith("_ff_result_cut"):
                                                    put_result, put_checkpoint = workflow.artifacts.put, workflow.store._put
                                                    produced, transactional = [], []
                                                    def artifact_before_publication(body, kind, *args, **kwargs):
                                                        pointer = put_result(body, kind, *args, **kwargs)
                                                        if kind == "delivery_final_verified" and not produced:
                                                            produced.append((pointer, copy.deepcopy(body)))
                                                            raise asyncio.CancelledError("Actual final result artifact before consumer transaction")
                                                        return pointer
                                                    monkeypatch.setattr(workflow.artifacts, "put", artifact_before_publication)
                                                    with pytest.raises(asyncio.CancelledError):
                                                        await owner.publish_final_verified(rid, key)
                                                    assert len(produced) == 1
                                                    assert workflow.store.get(rid, key + "/final-verified") is None
                                                    original_consumer = workflow.store.get(rid, key + "/final-checks/review-evidence")
                                                    assert original_consumer["phase"] == "pending"
                                                    monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                    monkeypatch.setattr(owner, "handoff_final_candidate", no_git_write)
                                                    def result_before_consumer(db, run, slot, body):
                                                        result = put_checkpoint(db, run, slot, body)
                                                        if slot == key + "/final-verified" and not transactional:
                                                            transactional.append(copy.deepcopy(body))
                                                            raise asyncio.CancelledError("Actual final result write before evidence-consumer write")
                                                        return result
                                                    monkeypatch.setattr(workflow.store, "_put", result_before_consumer)
                                                    with pytest.raises(asyncio.CancelledError):
                                                        await owner.publish_final_verified(rid, key)
                                                    assert transactional == [produced[0][0]]
                                                    assert workflow.store.get(rid, key + "/final-verified") is None
                                                    assert workflow.store.get(rid, key + "/final-checks/review-evidence") == original_consumer
                                                    assert {name: workflow.store.get(rid, name) for name in original_globals} == original_globals
                                                    assert workflow.store.task_origin_state(rid) == before_budget
                                                    monkeypatch.setattr(workflow.store, "_put", put_checkpoint)
                                                verified = await owner.publish_final_verified(rid, key)
                                                result_pointer = workflow.store.get(rid, key + "/final-verified")
                                                assert workflow.artifacts.json(result_pointer) == verified
                                                assert verified["candidate"] == integrated
                                                assert verified["result"]["candidate"] == commit
                                                assert verified["result"]["work"] == str(integration)
                                                assert verified["result"]["candidate_binding"]["candidate"] == current.model_dump()
                                                assert verified["result"]["candidate_binding"]["handoff"] == integrated["handoff_receipt"]
                                                assert verified["result"]["plan"] == workflow.store.get(rid, "plan")
                                                assert workflow.store.get(rid, key + "/final-checks/review-evidence") == {
                                                    "phase": "consumed", "observation": digest(verified["checks"]["checks"])}
                                                monkeypatch.setattr(owner, "handoff_final_candidate", no_git_write)
                                                assert await owner.publish_final_verified(rid, key) == verified
                                                if "_ff_result_adoption" in final_input_drift:
                                                    put_adoption = workflow.artifacts.put
                                                    if final_input_drift.endswith("_adoption_recovery"):
                                                        from auto_agents_2.delivery_design_reentry import (
                                                            data_registered,
                                                        )
                                                        starts, recorded = [], []
                                                        def before_adoption_record(body, kind, *args, **kwargs):
                                                            if kind == "delivery_final_adoption_input":
                                                                starts.append(workflow.store.get(rid, key + "/final-adoption/start"))
                                                                raise asyncio.CancelledError("Actual adoption start committed before first output registration")
                                                            return put_adoption(body, kind, *args, **kwargs)
                                                        monkeypatch.setattr(workflow.artifacts, "put", before_adoption_record)
                                                        with pytest.raises(asyncio.CancelledError):
                                                            await owner.reserve_final_adoption(rid, key)
                                                        assert len(starts) == 1 and starts[0]["value"]["before"]["delivery/journal"] == value["journal"]
                                                        with workflow.store.connect() as db:
                                                            assert not data_registered(db, rid, starts[0]["input"])
                                                        def after_adoption_record(body, kind, *args, **kwargs):
                                                            pointer = put_adoption(body, kind, *args, **kwargs)
                                                            if kind == "delivery_final_adoption_input":
                                                                recorded.append(pointer)
                                                                raise asyncio.CancelledError("Actual adoption output registered before consumer pointer")
                                                            return pointer
                                                        monkeypatch.setattr(workflow.artifacts, "put", after_adoption_record)
                                                        monkeypatch.setattr(owner, "publish_final_verified", no_git_write)
                                                        with pytest.raises(asyncio.CancelledError):
                                                            await owner.reserve_final_adoption(rid, key)
                                                        assert recorded == [starts[0]["input"]]
                                                        assert workflow.store.get(rid, key + "/final-adoption/input") is None
                                                        assert workflow.store.get(rid, key + "/final-adoption/start") == starts[0]
                                                        assert workflow.artifacts.json(recorded[0]) == starts[0]["value"]
                                                        monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                    elif final_input_drift.endswith("_adoption_cas"):
                                                        started = []
                                                        def adoption_before_counter_drift(body, kind, *args, **kwargs):
                                                            pointer = put_adoption(body, kind, *args, **kwargs)
                                                            if kind == "delivery_final_adoption_input" and not started:
                                                                started.append(workflow.store.get(rid, key + "/final-adoption/start"))
                                                                workflow.store.checkpoint(rid, "automation/final-round", 47)
                                                            return pointer
                                                        monkeypatch.setattr(workflow.artifacts, "put", adoption_before_counter_drift)
                                                        with pytest.raises(StateConflict):
                                                            await owner.reserve_final_adoption(rid, key)
                                                        assert len(started) == 1 and started[0]["value"]["before"]["automation/final-round"] != 47
                                                        assert workflow.store.get(rid, "automation/final-round") == 47
                                                        assert workflow.store.get(rid, key + "/final-adoption/input") is None
                                                        assert workflow.store.get(rid, key + "/final-adoption/start") == started[0]
                                                        monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                        monkeypatch.setattr(owner, "publish_final_verified", no_git_write)
                                                        with pytest.raises(StateConflict):
                                                            await owner.reserve_final_adoption(rid, key)
                                                        assert workflow.store.get(rid, "automation/final-round") == 47
                                                        assert workflow.store.get(rid, key + "/final-adoption/start") == started[0]
                                                        assert workflow.store.get(rid, key + "/final-adoption/input") is None
                                                        assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                                        assert workflow.store.task_origin_state(rid) == before_budget
                                                        assert candidates.record(current) == integrated
                                                        assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                                        raise asyncio.CancelledError("Final adoption preserves new observation counter and refuses input refresh")
                                                    adoption_pointer, adoption = await owner.reserve_final_adoption(rid, key)
                                                    assert workflow.artifacts.json(adoption_pointer) == adoption
                                                    assert adoption["verified"] == result_pointer
                                                    assert adoption["before"]["delivery/journal"] == value["journal"]
                                                    assert adoption["origin_state"] == before_budget
                                                    assert adoption["journal_after"] == {**value["journal"], **verified["result"],
                                                        "old": value["journal"]["incoming"], "phase": "ready"}
                                                    assert adoption["journal_after"]["reintegrations"] == value["journal"]["reintegrations"]
                                                    monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                    monkeypatch.setattr(owner, "publish_final_verified", no_git_write)
                                                    assert await owner.reserve_final_adoption(rid, key) == (adoption_pointer, adoption)
                                                    if "_adoption_progress" in final_input_drift:
                                                        monkeypatch.setattr(workflow.artifacts, "put", put_adoption)
                                                        progress_pointer, progress = await owner.reserve_final_progress(rid, key)
                                                        assert workflow.artifacts.json(progress_pointer) == progress
                                                        assert progress["adoption"] == adoption_pointer and progress["verified"] == result_pointer
                                                        assert progress["candidate"] == current.model_dump()
                                                        assert progress["checks"] == verified["checks"]
                                                        assert progress["counter_before"] == original_globals["automation/final-round"]
                                                        assert progress["token"] == ["final", (original_globals["automation/final-round"] or 0) + 1]
                                                        assert progress["observation"]["comparable"] and progress["approved"] is True
                                                        assert progress["observation"]["source_hash"] == verified["result"]["candidate_binding"]["source_hash"]
                                                        assert workflow.store.get(rid, progress["receipt"]) is None
                                                        monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                        monkeypatch.setattr(owner, "reserve_final_adoption", no_git_write)
                                                        assert await owner.reserve_final_progress(rid, key) == (progress_pointer, progress)
                                                        if "_progress_observe" in final_input_drift:
                                                            progress_name = key + "/final-progress/result"
                                                            if final_input_drift.endswith("_observe_cut"):
                                                                put_progress, observe_progress = workflow.store._put, workflow.convergence.observe
                                                                rolled_back, committed = [], []
                                                                def after_owned_progress_write(db, run, slot, body):
                                                                    result = put_progress(db, run, slot, body)
                                                                    if slot == progress_name and not rolled_back:
                                                                        rolled_back.append(copy.deepcopy(body))
                                                                        raise asyncio.CancelledError("Real final progress owner write before transaction commit")
                                                                    return result
                                                                monkeypatch.setattr(workflow.store, "_put", after_owned_progress_write)
                                                                with pytest.raises(asyncio.CancelledError):
                                                                    await owner.observe_final_progress(rid, key)
                                                                assert len(rolled_back) == 1
                                                                assert workflow.store.get(rid, progress_name) is None
                                                                assert workflow.store.get(rid, progress["receipt"]) is None
                                                                assert workflow.store.get(rid, "automation/progress/final") == progress["prior"]
                                                                assert workflow.store.get(rid, "automation/final-round") == progress["counter_before"]
                                                                monkeypatch.setattr(workflow.store, "_put", put_progress)
                                                                def after_observation_commit(*args, **kwargs):
                                                                    observe_progress(*args, **kwargs)
                                                                    committed.append(workflow.store.get(rid, progress_name))
                                                                    raise asyncio.CancelledError("Real final progress commit before caller completion")
                                                                monkeypatch.setattr(workflow.convergence, "observe", after_observation_commit)
                                                                with pytest.raises(asyncio.CancelledError):
                                                                    await owner.observe_final_progress(rid, key)
                                                                assert committed == rolled_back
                                                                monkeypatch.setattr(workflow.convergence, "observe", no_git_write)
                                                                resumed_owner = type(owner)(workflow)
                                                                measured = await resumed_owner.observe_final_progress(rid, key)
                                                            elif final_input_drift.endswith("_observe_counter"):
                                                                from auto_agents_2 import (
                                                                    convergence as convergence_module,
                                                                )
                                                                assess_progress, races = convergence_module.assess, []
                                                                def counter_before_observation_begin(*args, **kwargs):
                                                                    result = assess_progress(*args, **kwargs)
                                                                    if not races:
                                                                        workflow.store.checkpoint(rid, "automation/final-round", 47)
                                                                        races.append(47)
                                                                    return result
                                                                monkeypatch.setattr(convergence_module, "assess", counter_before_observation_begin)
                                                                with pytest.raises(StateConflict):
                                                                    await owner.observe_final_progress(rid, key)
                                                                monkeypatch.setattr(convergence_module, "assess", assess_progress)
                                                                assert races == [47] and workflow.store.get(rid, "automation/final-round") == 47
                                                                assert workflow.store.get(rid, progress_name) is None
                                                                assert workflow.store.get(rid, progress["receipt"]) is None
                                                                assert workflow.store.get(rid, "automation/progress/final") == progress["prior"]
                                                                monkeypatch.setattr(workflow.convergence, "observe", no_git_write)
                                                                with pytest.raises(StateConflict):
                                                                    await owner.observe_final_progress(rid, key)
                                                                assert workflow.store.get(rid, "automation/final-round") == 47
                                                                assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                                                assert candidates.record(current) == integrated
                                                                assert workflow.store.task_origin_state(rid) == before_budget
                                                                assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                                                raise asyncio.CancelledError("Actual final observation pre-BEGIN counter drift refused without measurement or retry")
                                                            else:
                                                                measured = await owner.observe_final_progress(rid, key)
                                                            receipt = measured["receipt"]
                                                            assert measured == workflow.store.get(rid, key + "/final-progress/result")
                                                            assert measured["input"] == progress_pointer
                                                            assert receipt == workflow.store.get(rid, progress["receipt"])
                                                            assert receipt["observation"] == progress["observation"] and receipt["approved"] is True
                                                            assert receipt["state"]["observations"] == (progress["prior"] or {}).get("observations", 0) + 1
                                                            assert workflow.store.get(rid, "automation/final-round") == progress["counter_after"]
                                                            assert workflow.store.get(rid, "rounds/final") == original_globals["rounds/final"]
                                                            original_globals = {**original_globals,
                                                                "automation/final-round": progress["counter_after"],
                                                                "automation/progress/final": receipt["state"]}
                                                            reserve_progress = owner.reserve_final_progress
                                                            monkeypatch.setattr(workflow.convergence, "observe", no_git_write)
                                                            monkeypatch.setattr(owner, "reserve_final_progress", no_git_write)
                                                            assert await owner.observe_final_progress(rid, key) == measured
                                                            with workflow.store.connect() as db:
                                                                db.execute("BEGIN")
                                                                assert owner.require_final_verified(db, rid, key) == verified
                                                            if "_observe_publish" in final_input_drift:
                                                                publication_inputs = []
                                                                def record_first_global_input(body, kind, *args, **kwargs):
                                                                    assert kind == "delivery_final_publication_input"
                                                                    pointer = put_adoption(body, kind, *args, **kwargs)
                                                                    publication_inputs.append(pointer)
                                                                    if final_input_drift.endswith("_publish_cut"):
                                                                        raise asyncio.CancelledError("Actual global publication input registered before pointer")
                                                                    return pointer
                                                                monkeypatch.setattr(workflow.artifacts, "put", record_first_global_input)
                                                                global_slots = ("candidate/readme", "readme", "verify/identity", "verify/checks",
                                                                    "verify/review", "verify/review_identity", "verify/visuals", "verify/candidate",
                                                                    "verify/checkout_policy", "verify/review-evidence", "replanning/evidence/final-checks")
                                                                globals_before = {slot: workflow.store.get(rid, slot) for slot in global_slots}
                                                                if final_input_drift.endswith("_publish_cut"):
                                                                    with pytest.raises(asyncio.CancelledError):
                                                                        await owner.publish_final_consumers(rid, key)
                                                                    assert len(publication_inputs) == 1
                                                                    assert workflow.store.get(rid, key + "/final-publication/input") is None
                                                                    assert workflow.store.get(rid, key + "/final-publication") is None
                                                                    assert {slot: workflow.store.get(rid, slot) for slot in global_slots} == globals_before
                                                                    monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                                    put_global, rolled_back = workflow.store._put, []
                                                                    def after_global_marker_write(db, run, slot, body):
                                                                        result = put_global(db, run, slot, body)
                                                                        if slot == key + "/final-publication":
                                                                            rolled_back.append(copy.deepcopy(body))
                                                                            raise asyncio.CancelledError("Actual global consumers and marker written before transaction commit")
                                                                        return result
                                                                    monkeypatch.setattr(workflow.store, "_put", after_global_marker_write)
                                                                    with pytest.raises(asyncio.CancelledError):
                                                                        await owner.publish_final_consumers(rid, key)
                                                                    assert len(rolled_back) == 1
                                                                    assert workflow.store.get(rid, key + "/final-publication/input") == publication_inputs[0]
                                                                    assert workflow.store.get(rid, key + "/final-publication") is None
                                                                    assert {slot: workflow.store.get(rid, slot) for slot in global_slots} == globals_before
                                                                    assert workflow.store.get(rid, progress_name) == measured
                                                                    assert workflow.store.get(rid, "automation/final-round") == progress["counter_after"]
                                                                    assert workflow.store.task_origin_state(rid) == before_budget
                                                                    monkeypatch.setattr(workflow.store, "_put", put_global)
                                                                elif final_input_drift.endswith("_publish_cas"):
                                                                    from auto_agents_2.review_evidence import (
                                                                        ReviewEvidence,
                                                                    )
                                                                    complete_global, races = ReviewEvidence.complete, []
                                                                    def run_counter_before_global_begin(service, *args, **kwargs):
                                                                        workflow.store.update(rid, replans=47)
                                                                        races.append(47)
                                                                        return complete_global(service, *args, **kwargs)
                                                                    monkeypatch.setattr(ReviewEvidence, "complete", run_counter_before_global_begin)
                                                                    with pytest.raises(StateConflict):
                                                                        await owner.publish_final_consumers(rid, key)
                                                                    assert races == [47] and workflow.store.run(rid)["data"]["replans"] == 47
                                                                    assert len(publication_inputs) == 1
                                                                    assert workflow.store.get(rid, key + "/final-publication/input") == publication_inputs[0]
                                                                    assert workflow.store.get(rid, key + "/final-publication") is None
                                                                    assert {slot: workflow.store.get(rid, slot) for slot in global_slots} == globals_before
                                                                    assert workflow.store.get(rid, progress_name) == measured
                                                                    monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                                    monkeypatch.setattr(owner, "observe_final_progress", no_git_write)
                                                                    with pytest.raises(StateConflict):
                                                                        await owner.publish_final_consumers(rid, key)
                                                                    assert races == [47] and workflow.store.run(rid)["data"]["replans"] == 47
                                                                    assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                                                    assert workflow.store.task_origin_state(rid) == before_budget
                                                                    assert candidates.record(current) == integrated
                                                                    assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                                                    raise asyncio.CancelledError("Actual global publication pre-BEGIN run counter drift refused without consumer changes or repeat")
                                                                publication = await owner.publish_final_consumers(rid, key)
                                                                assert publication_inputs == [publication["input"]]
                                                                monkeypatch.setattr(workflow.artifacts, "put", no_git_write)
                                                                assert publication == workflow.store.get(rid, key + "/final-publication")
                                                                assert workflow.store.get(rid, "readme") == verified["metadata"]
                                                                assert workflow.store.get(rid, "verify/checks") == verified["checks"]["checks"]
                                                                assert workflow.store.get(rid, "verify/review") == verified["review"]["review"]
                                                                assert workflow.store.get(rid, "verify/candidate") == verified["result"]["candidate_binding"]
                                                                assert workflow.store.get(rid, "verify/identity") == verified["result"]["validation"]
                                                                assert workflow.store.get(rid, "candidate/readme")["candidate"] == current.model_dump()
                                                                assert workflow.store.get(rid, "candidate/readme")["phase"] == "published"
                                                                assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                                                original_globals = {**original_globals, **publication["updates"]}
                                                                monkeypatch.setattr(owner, "observe_final_progress", no_git_write)
                                                                assert await owner.publish_final_consumers(rid, key) == publication
                                                                with workflow.store.connect() as db:
                                                                    db.execute("BEGIN")
                                                                    assert owner.require_final_verified(db, rid, key) == verified
                                                                if "_publish_adopt" in final_input_drift:
                                                                    monkeypatch.setattr(owner, "publish_final_consumers", no_git_write)
                                                                    if final_input_drift.endswith("_adopt_cut"):
                                                                        put_journal, interrupted = workflow.store._put, []
                                                                        for selected_slot in ("delivery/journal", key + "/final-adoption/result"):
                                                                            def after_adoption_write(db, run, slot, body, selected=selected_slot):
                                                                                result = put_journal(db, run, slot, body)
                                                                                if slot == selected:
                                                                                    interrupted.append((selected, copy.deepcopy(body)))
                                                                                    raise asyncio.CancelledError("Actual journal/adoption result write before transaction commit")
                                                                                return result
                                                                            monkeypatch.setattr(workflow.store, "_put", after_adoption_write)
                                                                            with pytest.raises(asyncio.CancelledError):
                                                                                await owner.adopt_final(rid, key)
                                                                            assert workflow.store.get(rid, "delivery/journal") == value["journal"]
                                                                            assert workflow.store.get(rid, key + "/final-adoption/result") is None
                                                                            assert all(workflow.store.get(rid, slot) == body for slot, body in publication["updates"].items())
                                                                            assert workflow.store.get(rid, progress_name) == measured
                                                                            assert workflow.store.get(rid, "automation/final-round") == progress["counter_after"]
                                                                            assert workflow.store.task_origin_state(rid) == before_budget
                                                                            assert candidates.record(current) == integrated
                                                                            monkeypatch.setattr(workflow.store, "_put", put_journal)
                                                                        assert [slot for slot, _ in interrupted] == ["delivery/journal", key + "/final-adoption/result"]
                                                                    elif final_input_drift.endswith("_adopt_cas"):
                                                                        checkpoint_journal, races = workflow.store.checkpoints, []
                                                                        concurrent = {**value["journal"], "runtime_budget_used": 47}
                                                                        def user_journal_before_adoption_begin(run, updates, **kwargs):
                                                                            if "delivery/journal" in updates and not races:
                                                                                checkpoint_journal(run, {"delivery/journal": concurrent})
                                                                                races.append(copy.deepcopy(concurrent))
                                                                            return checkpoint_journal(run, updates, **kwargs)
                                                                        monkeypatch.setattr(workflow.store, "checkpoints", user_journal_before_adoption_begin)
                                                                        with pytest.raises(StateConflict):
                                                                            await owner.adopt_final(rid, key)
                                                                        assert races == [concurrent]
                                                                        assert workflow.store.get(rid, "delivery/journal") == concurrent
                                                                        assert workflow.store.get(rid, key + "/final-adoption/result") is None
                                                                        assert all(workflow.store.get(rid, slot) == body for slot, body in publication["updates"].items())
                                                                        monkeypatch.setattr(workflow.store, "checkpoints", no_git_write)
                                                                        with pytest.raises(StateConflict):
                                                                            await owner.adopt_final(rid, key)
                                                                        assert workflow.store.get(rid, "delivery/journal") == concurrent
                                                                        assert workflow.store.get(rid, progress_name) == measured
                                                                        assert workflow.store.task_origin_state(rid) == before_budget
                                                                        assert candidates.record(current) == integrated
                                                                        assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                                                        raise asyncio.CancelledError("Actual changed original journal preserved before adoption, no overwrite or repeated work")
                                                                    adopted = await owner.adopt_final(rid, key)
                                                                    assert adopted == workflow.store.get(rid, key + "/final-adoption/result")
                                                                    assert adopted["journal"] == adoption["journal_after"]
                                                                    assert workflow.store.get(rid, "delivery/journal") == adopted["journal"]
                                                                    assert adopted["journal"]["old"] == value["journal"]["incoming"]
                                                                    for field in ("target", "incoming", "reintegrations", "runtime_budget_used", "outcome"):
                                                                        assert adopted["journal"].get(field) == value["journal"].get(field)
                                                                    assert adopted["journal"]["candidate_binding"] == verified["result"]["candidate_binding"]
                                                                    assert adopted["journal"]["phase"] == "ready"
                                                                    original_globals = {**original_globals, "delivery/journal": adopted["journal"]}
                                                                    monkeypatch.setattr(workflow.store, "checkpoints", no_git_write)
                                                                    assert await owner.adopt_final(rid, key) == adopted
                                                                    with workflow.store.connect() as db:
                                                                        db.execute("BEGIN")
                                                                        assert owner.require_final_verified(db, rid, key) == verified
                                                                        assert owner.require_final_publication_result(db, rid, key) == publication
                                                            if final_input_drift.endswith("_observe_loss"):
                                                                from auto_agents_2.diagnostics import (
                                                                    references,
                                                                )
                                                                get_progress, read_progress = workflow.store.get, workflow.store.checkpoint_get_db
                                                                missing_producer = []
                                                                def lost_progress_get(run, slot, *args, **kwargs):
                                                                    if run == rid and slot == progress_name:
                                                                        missing_producer.append(slot)
                                                                        return None
                                                                    return get_progress(run, slot, *args, **kwargs)
                                                                def lost_progress_db(db, run, slot, *args, **kwargs):
                                                                    if run == rid and slot == progress_name:
                                                                        missing_producer.append(slot)
                                                                        return None
                                                                    return read_progress(db, run, slot, *args, **kwargs)
                                                                monkeypatch.setattr(owner, "reserve_final_progress", reserve_progress)
                                                                monkeypatch.setattr(workflow.store, "get", lost_progress_get)
                                                                monkeypatch.setattr(workflow.store, "checkpoint_get_db", lost_progress_db)
                                                                with pytest.raises(StateConflict):
                                                                    await owner.observe_final_progress(rid, key)
                                                                assert missing_producer
                                                                monkeypatch.setattr(workflow.store, "get", get_progress)
                                                                monkeypatch.setattr(workflow.store, "checkpoint_get_db", read_progress)
                                                                assert workflow.store.get(rid, progress_name) == measured
                                                                assert await type(owner)(workflow).observe_final_progress(rid, key) == measured
                                                                task_refs = {ref["hash"] for ref in references(frozen_tasks)}
                                                                report = next(row["report"] for row in verified["checks"]["checks"]
                                                                    if row.get("report") and row["report"]["hash"] not in task_refs)
                                                                assert workflow.artifacts.bytes(report)
                                                                report_path = workflow.artifacts.root / report["hash"][:2] / report["hash"]
                                                                report_path.unlink()
                                                                with pytest.raises(StateConflict):
                                                                    await owner.observe_final_progress(rid, key)
                                                                assert not report_path.exists()
                                                                assert workflow.store.get(rid, progress_name) == measured
                                                                assert workflow.store.get(rid, progress["receipt"]) == receipt
                                                                assert {name: workflow.store.get(rid, name) for name in original_globals} == original_globals
                                                                assert workflow.store.task_origin_state(rid) == before_budget
                                                                assert candidates.record(current) == integrated
                                                                assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                                                raise asyncio.CancelledError("Completed producer read loss and unique final JUnit loss refuse without rebuilding or recounting")
                                                assert {name: workflow.store.get(rid, name) for name in original_globals} == original_globals
                                                assert candidates.record(current) == integrated
                                                assert workflow.store.task_origin_state(rid) == before_budget
                                                assert len(final_reviews) == len(check_sources) == len(environments) == 1
                                        if "_git_handoff_input" in final_input_drift:
                                            monkeypatch.setattr(workflow.workspaces, "handoff_candidate", no_git_write)
                                            if final_input_drift.endswith("_handoff_input_drift"):
                                                put_handoff = workflow.artifacts.put
                                                handoff_race = []
                                                user_path = integration / "calc.py"
                                                user_body = "# Preserve concurrent integration change before handoff input publication\n"
                                                def changed_handoff_input(value, kind, *args, **kwargs):
                                                    pointer = put_handoff(value, kind, *args, **kwargs)
                                                    if kind == "delivery_final_handoff_input" and not handoff_race:
                                                        user_path.write_text(user_body)
                                                        handoff_race.append(pointer)
                                                    return pointer
                                                monkeypatch.setattr(workflow.artifacts, "put", changed_handoff_input)
                                                with pytest.raises(StateConflict):
                                                    await owner.reserve_final_handoff(rid, key)
                                                assert len(handoff_race) == 1 and user_path.read_text() == user_body
                                                assert workflow.store.get(rid, key + "/final-handoff-input") is None
                                                assert workflow.store.get(rid, key + "/final-handoff") is None
                                                assert candidates.record(current) == expected_candidate
                                                assert git(integration, "rev-parse", "HEAD") == integration_head
                                                assert git(workflow.project, "rev-parse", "HEAD") == public_head
                                                assert (git_dir / "index").read_bytes() == shared_index
                                                assert workflow.store.task_origin_state(rid) == before_budget
                                                raise asyncio.CancelledError("Handoff input transaction refused concurrent source, preserving user bytes and committed candidate")
                                            handoff_pointer, handoff_input = await owner.reserve_final_handoff(rid, key)
                                            frozen_final = workflow.artifacts.json(workflow.store.get(rid, key + "/final-input"))
                                            assert handoff_input["before"] == frozen_final["scene"]
                                            assert handoff_input["candidate"] == expected_candidate
                                            assert handoff_input["intent"]["target"] == str(integration)
                                            assert handoff_input["intent"]["before"] == integration_head
                                            assert handoff_input["intent"]["commit"] == commit
                                            assert handoff_input["intent"]["seal"] == current.seal
                                            assert workflow.store.get(rid, key + "/final-handoff") == {
                                                "version": 1, "phase": "reserved", "input": handoff_pointer}
                                            put_handoff = workflow.artifacts.put
                                            def no_repeated_handoff_input(value, kind, *args, **kwargs):
                                                assert kind != "delivery_final_handoff_input", "Completed reservation is consumed read-only"
                                                return put_handoff(value, kind, *args, **kwargs)
                                            monkeypatch.setattr(workflow.artifacts, "put", no_repeated_handoff_input)
                                            assert await owner.reserve_final_handoff(rid, key) == (handoff_pointer, handoff_input)
                                            assert git(integration, "rev-parse", "HEAD") == integration_head
                                    elif final_input_drift.endswith("_git_input_control"):
                                        control = Path(git_input["control"]["path"])
                                        retained = control.with_name(control.name + "-retained-original-control")
                                        control.rename(retained)
                                        control.mkdir()
                                        with pytest.raises(StateConflict, match="repository/control/owner"):
                                            await owner.reserve_final_git(rid, key)
                                        assert control.is_dir() and retained.is_dir()
                                        assert workflow.store.get(rid, key + "/final-git-input") == pointer
                                    assert (git_dir / "index").read_bytes() == shared_index
                                    assert git(workflow.project, "rev-parse", "HEAD") == public_head
                                    assert git(workflow.project, "for-each-ref", "--format=%(objectname)", private_ref) == expected_ref
                                    assert candidates.record(current) == expected_candidate and workflow.store.task_origin_state(rid) == before_budget
                    if final_input_drift.endswith("_static_reserved"):
                        assert workflow.store.get(rid, native_key) == reserved_journal
                        completed = workflow.store.get(rid, key + "/final-preparation/static/agent_instructions/completed")
                        assert completed["receipt"] == finished["receipt"]
                        assert pending["static"]["agent_instructions"]["receipt"] == finished["receipt"]
                    elif "_static_" in final_input_drift:
                        name = key + "/final-preparation"
                        bad_pending = workflow.store.get(rid, name)
                        initial_step = workflow.store.get(rid, name + "/static/agent_instructions/input")
                        native_key = "candidate-static/" + digest([current.id, initial_step["candidate"]["seal"], "agent_instructions", "1", "AGENTS.md"])
                        bad_ref = current
                        if final_input_drift.endswith("_static_consumer"):
                            bad_pending.pop("static")
                            workflow.store.checkpoint(rid, name, bad_pending)
                        elif final_input_drift.endswith(("_static_journal_missing", "_static_journal_tamper")):
                            native_bad = workflow.store.get(rid, native_key)
                            native_bad = None if final_input_drift.endswith("missing") else {**native_bad, "path": "Preserve substituted native journal"}
                            workflow.store.checkpoint(rid, native_key, native_bad)
                        elif final_input_drift.endswith("_static_duplicate"):
                            bad_ref, extra_receipt = candidates.derive_text(current, generator="agent_instructions", version="1", path="AGENTS.md",
                                text=Path(current.source, "AGENTS.md").read_text())
                            assert extra_receipt != pending["static"]["agent_instructions"]["receipt"]
                        before_candidate = candidates.record(bad_ref)
                        frozen_calls = list(calls)
                        def no_render_or_derive(*args, **kwargs):
                            pytest.fail("Completed fixed static evidence cannot authorize rendering or derivation again")
                        async def no_static_replay(*args, **kwargs):
                            pytest.fail("Completed static corruption cannot dispatch a model/environment")
                        monkeypatch.setattr(candidates, "derive_text", no_render_or_derive)
                        monkeypatch.setattr(workflow, "_agent_instruction_text", no_render_or_derive)
                        monkeypatch.setattr(workflow, "_runtime_instruction_text", no_render_or_derive)
                        monkeypatch.setattr(workflow.agent, "invoke", no_static_replay)
                        monkeypatch.setattr(workflow, "_candidate_environment", no_static_replay)
                        with pytest.raises(StateConflict, match="unique original receipt" if final_input_drift.endswith("duplicate") else None):
                            await owner.prepare_final_environment(rid, key)
                        assert workflow.store.get(rid, name) == bad_pending and calls == frozen_calls
                        assert candidates.record(bad_ref) == before_candidate
                        assert workflow.store.task_origin_state(rid) == before_budget
                        if "_static_journal_" in final_input_drift:
                            assert workflow.store.get(rid, native_key) == native_bad
                        raise asyncio.CancelledError("Original fixed static proof loss/duplication refused without rerender/rederive")
                    if protected:
                        assert protection_results and all(result[1]["approved"] for _, result in protection_results)
                        assert ready.get("execution_gate") and ready["gates"].get("protection")
                        if final_input_drift.endswith("_protection_missing_artifact"):
                            protection = workflow.artifacts.json(ready["gates"]["protection"])
                            pointer = protection["invocation"]["artifact"]
                            path = workflow.artifacts.root / pointer["hash"][:2] / pointer["hash"]
                            path.unlink()
                            snapshot = workflow.store.get(rid, key + "/final-preparation")
                            frozen_calls = list(calls)
                            async def no_cached_reviewer(*args, **kwargs):
                                pytest.fail("Completed final protection loss cannot replay a reviewer")
                            monkeypatch.setattr(workflow.agent, "invoke", no_cached_reviewer)
                            with pytest.raises(StateConflict):
                                await owner.prepare_final_environment(rid, key)
                            assert not path.exists() and calls == frozen_calls and len(environments) == 1
                            assert workflow.store.get(rid, key + "/final-preparation") == snapshot
                    if final_input_drift.endswith("_environment_cache"):
                        name = key + "/final-preparation"
                        changed = workflow.store.get(rid, name)
                        changed["environment_completion"]["plan_hash"] = "Preserve coherent cached replacement"
                        env_name = "candidate-environment/" + current.id
                        changed_env = workflow.store.get(rid, env_name)
                        changed_env["plan_hash"] = "Preserve coherent cached replacement"
                        producer = workflow.store.get(rid, name + "/environment")
                        assert producer
                        workflow.store.checkpoints(rid, {name: changed, env_name: changed_env})
                        frozen_calls = list(calls)
                        with pytest.raises(StateConflict):
                            await owner.prepare_final_environment(rid, key)
                        assert len(environments) == 1 and calls == frozen_calls
                        assert workflow.store.get(rid, name) == changed and workflow.store.get(rid, env_name) == changed_env
                        assert workflow.store.get(rid, name + "/environment") == producer
                        assert workflow.store.task_origin_state(rid) == before_budget
                    raise asyncio.CancelledError("Actual normal final statics/environment ready; final checks/adoption remain pending")
                if "completed_" in final_input_drift:
                    producer_key = key + "/final/initialization"
                    if final_input_drift.endswith("candidate"):
                        changed = {**data, "status": "PREPARED"}
                        target = "workspace-candidate/" + ref.id
                        workflow.store.checkpoint(rid, target, changed)
                    else:
                        target = producer_key
                        changed = (None if final_input_drift.endswith("missing") else
                            workflow.artifacts.put({"version": 1, "candidate": {"status": "INITIALIZED"}}, "corrupt_final_producer_fixture"))
                        with pytest.raises(StateConflict, match="immutable"):
                            workflow.store.checkpoint(rid, target, changed)
                        # Simulate damaged persisted bytes only after proving the
                        # normal producer API rejects replacement.
                        from auto_agents_2.state_codec import put_wire_db
                        with workflow.store.connect() as db:
                            db.execute("BEGIN IMMEDIATE")
                            put_wire_db(db, rid, target, json.dumps(changed), replace=True)
                    with pytest.raises(StateConflict):
                        owner.prepare_final_source(rid, key)
                    assert workflow.store.get(rid, target) == changed
                    assert calls == before_calls and workflow.store.task_origin_state(rid) == before_budget
                    raise asyncio.CancelledError("Completed initialization drift refused without recreation or status repair")
                changed = copy.deepcopy(data)
                changed["spec"]["purpose"] = "documentation"
                changed["spec"]["contracts"].pop("delivery_final_reentry")
                workflow.store.checkpoint(rid, "workspace-candidate/" + ref.id, changed)
                with pytest.raises(StateConflict, match="cannot issue an author lease"):
                    candidates.begin_write(ref, attempt="must-not-reopen-final-author")
                assert workflow.store.get(rid, "workspace-candidate/" + ref.id) == changed
        assert calls == before_calls and workflow.store.task_origin_state(rid) == before_budget
        raise asyncio.CancelledError("Independent accepted task retained; affected task freshly inspected and integrated")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)


async def test_final_continuation_creation_cut_resumes_same_readonly_source_without_new_writer(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart")


async def test_final_continuation_runs_normal_static_and_environment_path_without_new_author(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment")


@pytest.mark.parametrize("boundary", ["cache", "return"])
async def test_final_environment_consumes_original_completed_plan_envelope_without_reexecution(tmp_path, monkeypatch, boundary):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_" + boundary)


@pytest.mark.parametrize("outcome", ["resume", "tamper"])
async def test_final_environment_completed_publication_before_adapter_is_bound_and_resumable(tmp_path, monkeypatch, outcome):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_published_" + outcome)


@pytest.mark.parametrize("boundary", ["normal", "protection_drift", "pending_drift", "protection_candidate", "protection_missing_invocation", "protection_missing_artifact"])
async def test_final_preparation_protection_and_pending_publication_use_owner_cas(tmp_path, monkeypatch, boundary):
    suffix = "protection" if boundary == "normal" else boundary
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_" + suffix)


@pytest.mark.parametrize("case", ["reserved", "consumer", "journal_missing", "journal_tamper", "duplicate"])
async def test_final_fixed_statics_consume_only_original_native_journal_and_unique_receipt(tmp_path, monkeypatch, case):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_static_" + case)


async def test_final_continuation_runs_actual_same_candidate_final_checks_without_accepting(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks")


async def test_final_continuation_independent_review_consumes_same_source_checks_and_caches_without_acceptance(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review")


async def test_final_continuation_accepts_same_candidate_once_with_original_gate_evidence(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance")


@pytest.mark.parametrize("boundary", ["normal", "control"])
async def test_final_private_git_input_binds_original_accepted_source_without_git_writes(tmp_path, monkeypatch, boundary):
    suffix = "git_input" if boundary == "normal" else "git_input_control"
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_" + suffix)


async def test_final_private_commit_uses_original_fixed_intent_and_readonly_completed_replay(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_commit")


async def test_final_private_git_completed_before_store_reconciles_without_repeating_git(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_commit_after_git")


async def test_final_private_commit_before_tree_rechecks_full_owner_without_git_writes(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_commit_before_tree")


@pytest.mark.parametrize("boundary", ["normal", "drift"])
async def test_final_handoff_input_freezes_complete_original_integration_without_ff(tmp_path, monkeypatch, boundary):
    suffix = "git_handoff_input" if boundary == "normal" else "git_handoff_input_drift"
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_" + suffix)


async def test_final_verified_candidate_uses_ordinary_ff_and_preserves_original_task_sources(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff")


async def test_final_ff_completed_before_store_reconciles_without_repeating_ff(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_after_git")


async def test_final_ff_publication_rechecks_budget_after_git_without_overwrite_or_repeat(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_budget")


async def test_final_verified_result_consumes_own_observation_and_preserves_original_delivery(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result")


async def test_final_verified_result_resumes_record_and_consumer_transaction_without_reexecution(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_cut")


async def test_final_verified_result_publication_refuses_storage_loss_and_preserves_new_budget(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_refusals")


async def test_final_journal_adoption_reserves_original_journal_and_exact_result_without_publication(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption")


async def test_final_adoption_start_and_registered_output_resume_without_refresh_or_reproduction(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_recovery")


async def test_final_adoption_input_rejects_new_counter_without_resampling_on_restart(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_cas")


async def test_final_progress_reservation_binds_actual_checks_and_next_token_without_accounting(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress")


async def test_final_progress_measures_exactly_once_and_replays_full_original_evidence(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe")


async def test_final_progress_atomic_write_and_committed_return_interruptions_preserve_once_only_measurement(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_cut")


async def test_final_progress_pre_begin_counter_drift_preserves_new_value_without_observation(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_counter")


async def test_completed_final_progress_refuses_lost_producer_and_unique_final_report_without_reexecution(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_loss")


async def test_final_global_consumers_publish_same_verified_source_and_replay_without_journal_adoption(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_publish")


async def test_final_global_publication_input_and_consumer_transaction_interruptions_resume_without_repeat(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_publish_cut")


async def test_final_global_publication_pre_begin_run_counter_drift_preserves_all_consumers(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_publish_cas")


async def test_original_delivery_journal_adopts_exact_verified_result_and_replays_without_new_work(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_publish_adopt")


async def test_original_journal_and_adoption_result_transaction_interruptions_resume_without_repeat(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_publish_adopt_cut")


async def test_original_journal_concurrent_budget_change_is_preserved_before_adoption_and_restart(tmp_path, monkeypatch):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_git_handoff_ff_result_adoption_progress_observe_publish_adopt_cas")


async def test_owner_continuation_delivers_original_journal_with_one_implementation(tmp_path, monkeypatch):
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.workspace import git, tree_hash

    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch)
    rid, key = value["rid"], value["key"]
    old_source = Path(value["journal"]["candidate_binding"]["candidate"]["source"])
    old_hash = tree_hash(old_source)
    original_rounds = workflow.store.task_origin_state(rid)
    original_replans = workflow.store.run(rid)["data"].get("replans", 0)
    invoke = workflow.agent.invoke

    async def no_unexpected_recovery(stage, context, *args, **kwargs):
        if context.get("review_kind") == "recovery_diagnosis":
            pytest.fail("Unexpected recovery diagnosis in the normal approved owner-continuation path")
        return await invoke(stage, context, *args, **kwargs)

    monkeypatch.setattr(workflow.agent, "invoke", no_unexpected_recovery)

    async def run_owner(run, **kwargs):
        adopted = await owner.continue_owner(run, key)
        assert adopted["journal"]["phase"] == "ready"
        assert adopted["journal"]["old"] == value["journal"]["incoming"]
        for field in ("reintegrations", "runtime_budget_used"):
            assert adopted["journal"][field] == value["journal"][field]
        assert tree_hash(old_source) == old_hash
        # Re-enter the real engine before its ordinary delivery audit/view. No
        # publication, runtime or resource-completion consumer is substituted.
        return await WorkflowEngine._execute(workflow, run)

    monkeypatch.setattr(workflow, "_execute", run_owner)
    result = await workflow.start(run_id=rid)
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
    assert sum(stage == "implement" for stage, _ in workflow.agent.calls) == 1
    assert len(writes) == len(reviews) == 1
    assert workflow.store.task_origin_state(rid)["budgets"]["T1"]["round"] == original_rounds["budgets"]["T1"]["round"] == 1
    assert workflow.store.get(rid, "plan_revision/current")["revision"] == 2
    assert result["data"]["replans"] == original_replans + 1
    receipt = workflow.store.get(rid, "delivery/receipt")
    assert receipt["reintegrations"] == value["journal"]["reintegrations"]
    assert (workflow.project / ARCHITECTURE).read_text() == ORIGINAL + "Keep this concurrent integration note when delivering.\n"
    assert git(workflow.project, "rev-parse", "HEAD") == receipt["candidate"]
    assert not git(workflow.project, "status", "--porcelain")


@pytest.mark.parametrize("boundary", ["gate_cut", "budget"])
async def test_final_acceptance_actual_gate_interruption_and_publication_cas(tmp_path, monkeypatch, boundary):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_acceptance_" + boundary)


@pytest.mark.parametrize("boundary", ["return_identity", "last_await"])
async def test_final_independent_review_actual_return_and_dispatch_use_frozen_owner(tmp_path, monkeypatch, boundary):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_review_" + boundary)


@pytest.mark.parametrize("fault", ["action", "input", "report", "wrapper"])
async def test_final_check_dispatch_and_publication_consume_original_input_and_evidence(tmp_path, monkeypatch, fault):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_" + fault)


@pytest.mark.parametrize("outcome", ["retained", "wrapper"])
async def test_final_checks_preserve_real_no_junit_command_failure_and_reject_false_green_wrapper(tmp_path, monkeypatch, outcome):
    suffix = "failure_wrapper" if outcome == "wrapper" else "failure"
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_environment_checks_" + suffix)


@pytest.mark.parametrize("cut", ["after_start", "after_outputs"])
async def test_final_initialization_reconciles_deterministic_record_production(tmp_path, monkeypatch, cut):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_" + cut)


@pytest.mark.parametrize("output", ["observation", "initialization"])
async def test_prepared_final_initialization_refuses_lost_registration_without_reproduction(tmp_path, monkeypatch, output):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_registered_" + output)


@pytest.mark.parametrize("damage", ["observation_missing", "observation_corrupt", "completed_candidate", "completed_missing", "completed_replaced"])
async def test_final_initialization_requires_original_observation_and_exact_completed_producer(tmp_path, monkeypatch, damage):
    await test_normal_develop_rechecks_affected_task_and_retains_independent_accepted_task(
        tmp_path, monkeypatch, "source_restart_" + damage)


@pytest.mark.parametrize("damage", ["environment_envelope", "protection_artifact", "final_window_archive"])
async def test_native_retained_task_consumes_original_proof_at_capture_and_final_publication(tmp_path, monkeypatch, damage):
    from auto_agents_2 import task_plan_continuity
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.models import parse_plan
    workflow, value, owner, calls, writes, reviews = await design_plan_review_fixture(tmp_path, monkeypatch, two_tasks=True)
    rid, key = value["rid"], value["key"]
    evidence, manifest = task_plan_continuity._native_design_evidence, task_plan_continuity._committed_manifest
    frozen = {}
    def captured(*args, **kwargs):
        result = evidence(*args, **kwargs)
        if args[3].id == "T2":
            frozen["captured"] = True
        return result
    def final_loss(manager, commit):
        result = manifest(manager, commit)
        if frozen.get("captured") and not frozen.get("deleted") and commit == frozen["saved"]["commit"]:
            frozen["path"].unlink()
            frozen["deleted"] = True
        return result
    async def no_dispatch(*args, **kwargs):
        pytest.fail("Missing original retention evidence cannot dispatch an author/check/review/installer")
    async def run_owner(run, **kwargs):
        await owner.publish_design(run, key)
        await owner.dispatch_task_followup(run, key)
        activation = workflow.store.get(rid, key + "/plan-activation")
        plan = parse_plan(workflow.store.get(rid, "plan"))
        saved = workflow.store.get(rid, "develop/task/T2")
        ref = CandidateRef.model_validate(saved["candidate"])
        data = workflow.authoring.candidates.record(ref)
        frozen.update(saved=saved, calls=list(calls), budget=workflow.store.task_origin_state(rid),
            done=workflow.store.get(rid, "develop/done"), state=workflow.store.get(rid, "task_state/T2"))
        if damage == "environment_envelope":
            name = "candidate-environment/" + ref.id
            changed = workflow.store.get(rid, name)
            changed["plan_hash"] = "Preserve substituted original environment contract"
            workflow.store.checkpoint(rid, name, changed)
            frozen.update(name=name, changed=changed)
        else:
            artifact = data["gates"]["protection"] if damage == "protection_artifact" else data["acceptance"]
            frozen["path"] = workflow.artifacts.root / artifact["hash"][:2] / artifact["hash"]
            if damage == "protection_artifact":
                frozen["path"].unlink()
            else:
                monkeypatch.setattr(task_plan_continuity, "_native_design_evidence", captured)
                monkeypatch.setattr(task_plan_continuity, "_committed_manifest", final_loss)
        monkeypatch.setattr(workflow.agent, "invoke", no_dispatch)
        monkeypatch.setattr(workflow, "_checks", no_dispatch)
        monkeypatch.setattr(workflow, "_candidate_environment", no_dispatch)
        with pytest.raises(StateConflict):
            await workflow._develop(rid, Path(activation["journal"]["integration"]), plan,
                {"specification": workflow.store.get(rid, "clarify"), "design": workflow.store.get(rid, "design")})
        assert workflow.store.get(rid, "authority/task-continuity/T2") is None
        assert workflow.store.get(rid, "develop/task/T2") == saved
        assert workflow.store.get(rid, "task_state/T2") == frozen["state"]
        assert workflow.store.get(rid, "develop/done") == frozen["done"]
        assert workflow.store.task_origin_state(rid) == frozen["budget"] and calls == frozen["calls"]
        if damage == "environment_envelope":
            assert workflow.store.get(rid, frozen["name"]) == frozen["changed"]
        else:
            assert not frozen["path"].exists()
            if damage == "final_window_archive":
                assert frozen.get("captured") and frozen.get("deleted")
        assert len(writes) == len(reviews) == 1
        raise asyncio.CancelledError("Original proof loss refused without new continuity, permission or task mutation")
    monkeypatch.setattr(workflow, "_execute", run_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
