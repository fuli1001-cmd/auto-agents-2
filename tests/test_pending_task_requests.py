"""Unadjudicated author requests survive siblings, cancellation and restart."""
import asyncio
import copy
from pathlib import Path

import pytest
from test_decisions import configure
from test_recovery_policy import ready
from test_task_feedback import InputAgent, bound_feedback
from test_workflow import engine

from auto_agents_2.faults import StateConflict
from auto_agents_2.issues import IssueLedger
from auto_agents_2.models import Finding, ImplementationResult, ReviewResult
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.task_baselines import refresh_task_baseline
from auto_agents_2.task_batch import collect_batch
from auto_agents_2.workspace import git, tree_hash


def sibling_observation(workflow, rid):
    IssueLedger(workflow.store, workflow.artifacts).record(rid, "task/T1", ReviewResult(
        approved=False, summary="Sibling review completed", findings=[Finding(
            severity="major", location="part1.py", description="Sibling binding is incomplete",
            evidence="Independent T1 fixture observation",
            resolution="Repair T1 within its existing scope")]), {"task": {"id": "T1"}})


class ParallelRequests(InputAgent):
    def __init__(self, legacy):
        super().__init__()
        self.legacy = legacy
        self.started = set()
        self.barrier = asyncio.Event()
        self.results = {}

    async def invoke(self, stage, context, schema, *args, **kwargs):
        if stage != "implement":
            return await super().invoke(stage, context, schema, *args, **kwargs)
        task_id = context["task"]["id"]
        self.started.add(task_id)
        if len(self.started) == 2:
            self.barrier.set()
        await asyncio.wait_for(self.barrier.wait(), 10)
        result = await super().invoke(stage, context, schema, *args, **kwargs)
        result.summary = f"Original {task_id} request, author call {self.author_calls}"
        self.results.setdefault(task_id, result.model_dump())
        return result


def persist_historical_request(workflow, rid, task, work, *, round_number, saved=None):
    """An old completed JSON request with its actual input presentation; no author call."""
    from auto_agents_2.context_plan import ContextPlanner
    from auto_agents_2.evidence import invocation_identity
    from auto_agents_2.task_feedback import author_input, selected_feedback
    key = 'develop/task/' + task.id
    source = tree_hash(work)
    proposal = ImplementationResult(summary='Persisted historical ' + task.id + ' request',
        replan_stage='plan', replan_reason='Request formal scope adjudication; no edits authorized')
    value = {**(saved or {}), 'phase': 'implementing', 'workspace': str(work), 'source_hash': source,
        'observation_id': ['implementation', task.origin_id or task.id, round_number],
        'implementation': proposal.model_dump(), 'patch': [],
        'authority_sources': workflow.authority.identity(rid)}
    feedback = selected_feedback(value)
    value['author_input'] = author_input(workflow, rid, task, value, feedback, capture='author_invocation')
    context = {'task': task.model_dump(), 'specification': {}, 'feedback': feedback,
               'verification_contract': workflow._verification_contract(task.checks)}
    identity = invocation_identity('implement', context, ImplementationResult, work,
                                   workflow.config.load(), source)
    prepared = ContextPlanner(workflow.artifacts).prepare('implement', context, work, key, run_id=rid)
    invocation = {'identity': identity, 'result': proposal.model_dump(),
                  'artifact': workflow.artifacts.put(proposal.model_dump(), 'implement')}
    workflow.store.checkpoints(rid, {key: value, 'invocation/' + key: invocation,
        'presentation/' + key + '/' + identity: {'identity': identity,
            'artifact': workflow.artifacts.put(prepared.record(), 'prepared_context')},
        'rounds/' + task.id: {'round': round_number, 'stalled': 0, 'failure': ''},
        'task_state/' + task.id: {'version': 1, 'revision': 1, 'implementation': 'in_progress', 'evidence': 'absent'}})
    return proposal.model_dump(), invocation


@pytest.mark.parametrize("legacy", [False, True])
async def test_parallel_request_replays_original_after_sibling_and_restart_until_formal_repair(tmp_path, legacy):
    agent = ParallelRequests(legacy)
    workflow, rid, work, plan, _ = ready(tmp_path, agent)
    plan.tasks = [t.model_copy(update={"depends_on": []}) for t in plan.tasks[:2]]
    configure(workflow, execution={"max_parallel_tasks": 2})
    workflow.store.checkpoints(rid, {"recovery/active": None, "plan": plan.model_dump()})
    historical_calls = {}
    if legacy:
        for task in plan.tasks:
            old_work = workflow.workspaces.allocate(rid, 'historical-request-' + task.id, git(work, 'rev-parse', 'HEAD'))
            raw, invocation = persist_historical_request(workflow, rid, task, old_work, round_number=1)
            agent.results[task.id] = raw
            historical_calls['invocation/develop/task/' + task.id] = invocation
        agent.barrier.set()  # A later single authorized writer has no new sibling author.
    with workflow.store.connect() as db:
        historical_wire = {key: workflow.store.checkpoint_wire_bytes_db(db, rid, key) for key in historical_calls}
    initial_calls = 0 if legacy else 2
    with pytest.raises(RecoveryNeeded) as first:
        await workflow._develop(rid, work, plan, {"specification": {}})
    assert first.value.failure.task_id == "T1" and agent.author_calls == initial_calls
    task = plan.tasks[1]
    before = workflow.store.get(rid, "develop/task/T2")
    counters = workflow.store.get(rid, "rounds/T2")
    source = tree_hash(Path(before["workspace"]))
    sibling_observation(workflow, rid)
    resumed = engine(tmp_path, agent)
    with pytest.raises(RecoveryNeeded) as pending:
        await resumed._task(rid, task, git(work, "rev-parse", "HEAD"), plan, {"specification": {}})
    assert agent.author_calls == initial_calls
    assert all(resumed.store.get(rid, key) == value for key, value in historical_calls.items())
    with resumed.store.connect() as db:
        assert {key: resumed.store.checkpoint_wire_bytes_db(db, rid, key) for key in historical_wire} == historical_wire
    assert pending.value.failure.proposal == agent.results["T2"]
    assert pending.value.failure.evidence["author_input"] == before["author_input"]
    assert resumed.store.get(rid, "rounds/T2") == counters
    assert not resumed.store.get(rid, "develop/done")
    assert tree_hash(Path(before["workspace"])) == source
    assert resumed.store.get(rid, "plan") == plan.model_dump()
    # Only the existing decision/diagnosis/permit path can dispatch a new author.
    resumed.recovery.submit(rid, pending.value.failure)
    await resumed.recovery.resume(rid)
    dispatched = resumed.store.get(rid, "develop/task/T2")
    assert dispatched["phase"] == "rejected" and dispatched["recovery_permit"]
    assert resumed.store.get(rid, "recovery/active") is None
    with pytest.raises(RecoveryNeeded):
        await resumed._task(rid, task, git(work, "rev-parse", "HEAD"), plan, {"specification": {}})
    assert agent.author_calls == initial_calls + 1
    assert resumed.store.get(rid, "rounds/T2")["round"] == counters["round"] + 1
    assert agent.author["task"]["allowed_paths"] == task.allowed_paths
    assert tree_hash(Path(before["workspace"])) == source


def request_fixture(tmp_path, *, historical=False):
    agent = InputAgent()
    workflow, rid, work, plan, _ = ready(tmp_path, agent)
    task = plan.tasks[2]
    saved, _, _ = bound_feedback(workflow, rid, work, task)
    saved["authority_sources"] = workflow.authority.identity(rid)
    if not historical:
        saved["phase"] = "pending"  # One new direct author will reserve round seven.
    workflow.store.checkpoints(rid, {"recovery/active": None, "develop/task/" + task.id: saved,
        "rounds/" + task.id: {"round": 7 if historical else 6, "stalled": 0, "failure": ""}})
    if historical:
        persist_historical_request(workflow, rid, task, work, round_number=7, saved=saved)
    return workflow, rid, work, plan, task, agent


@pytest.mark.parametrize("boundary", ["aggregation", "publication"])
async def test_completed_request_survives_pause_before_batch_failure_is_consumed(tmp_path, monkeypatch, boundary):
    workflow, rid, work, plan, task, agent = request_fixture(tmp_path)
    original = workflow._task_progress

    async def author():
        return await workflow._task(rid, task, git(work, "rev-parse", "HEAD"), plan, {"specification": {}})

    if boundary == "publication":
        def stop(*args, **kwargs):
            raise asyncio.CancelledError()
        monkeypatch.setattr(workflow, "_task_progress", stop)
        with pytest.raises(asyncio.CancelledError):
            await author()
        monkeypatch.setattr(workflow, "_task_progress", original)
    else:
        observed = asyncio.Event()
        async def completed_request():
            try:
                return await author()
            finally:
                observed.set()
        async def sibling_pause():
            await observed.wait()
            raise asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await collect_batch([completed_request(), sibling_pause()])
    sibling_observation(workflow, rid)
    resumed = engine(tmp_path, agent)
    with pytest.raises(RecoveryNeeded):
        await resumed._task(rid, task, git(work, "rev-parse", "HEAD"), plan, {"specification": {}})
    assert agent.author_calls == 1
    assert resumed.store.get(rid, "rounds/" + task.id)["round"] == 7
    assert not resumed.store.get(rid, "develop/done")
    assert not resumed.store.get(rid, "recovery/active")


async def test_pending_request_never_rebinds_to_unrecorded_source_edit(tmp_path):
    workflow, rid, work, plan, task, agent = request_fixture(tmp_path)
    with pytest.raises(RecoveryNeeded):
        await workflow._task(rid, task, git(work, "rev-parse", "HEAD"), plan, {"specification": {}})
    before = copy.deepcopy(workflow.store.get(rid, "develop/task/" + task.id))
    # Positive reentry must reuse this exact request before testing user drift.
    with pytest.raises(RecoveryNeeded) as replay:
        await workflow._task(rid, task, git(work, "rev-parse", "HEAD"), plan, {"specification": {}})
    assert replay.value.failure.proposal == before["implementation"] and agent.author_calls == 1
    source = Path(before["workspace"])
    (source / "part3.py").write_text("# preserve user edit\n")
    with pytest.raises(StateConflict):
        await workflow._task(rid, task, git(work, "rev-parse", "HEAD"), plan, {"specification": {}})
    assert agent.author_calls == 1
    assert workflow.store.get(rid, "develop/task/" + task.id)["author_input"] == before["author_input"]
    assert (source / "part3.py").read_text() == "# preserve user edit\n"
    assert not workflow.store.get(rid, "develop/done")


async def test_dependency_refresh_archives_pending_request_without_authorizing_it(tmp_path):
    workflow, rid, work, plan, task, agent = request_fixture(tmp_path, historical=True)
    base = git(work, "rev-parse", "HEAD")
    with pytest.raises(RecoveryNeeded) as caught:
        await workflow._task(rid, task, base, plan, {"specification": {}})
    saved = workflow.store.get(rid, "develop/task/" + task.id)
    dependency = workflow.workspaces.allocate(rid, "dependency-update", base)
    (dependency / "part1.py").write_text("# accepted dependency change\n")
    incoming = workflow.workspaces.checkpoint(dependency, f"refs/aa2/{rid}/dependency-fixture", "dependency fixture")
    updated, _ = refresh_task_baseline(workflow, rid, task, saved, work, incoming, 1)
    assert updated["phase"] == "rejected" and "implementation" not in updated
    assert updated["source_hash"] != saved["source_hash"]
    from auto_agents_2.util import digest
    journal = workflow.store.get(rid, f"recovery/task-baselines/{task.id}/" + digest([str(work), incoming])[:16])
    assert journal["previous_task"]["implementation"] == caught.value.failure.proposal
    assert updated["author_input"] == saved["author_input"]
    assert not workflow.recovery_policy.task_authorized(rid, updated, task)
    assert agent.author_calls == 0
