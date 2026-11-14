"""Production amendment author/review/activation boundaries on an actual candidate."""
import asyncio
from pathlib import Path

import pytest
from evidence_test_fixtures import empty_contract, evidence_review
from test_recovery_policy import ready

from auto_agents_2.decisions import DecisionResult
from auto_agents_2.errors import AA2Error
from auto_agents_2.evidence_admission import admission_context
from auto_agents_2.models import parse_plan
from auto_agents_2.plan_proposals import EvidencePlanMetadata
from auto_agents_2.recovery import RecoveryDecision
from auto_agents_2.util import digest
from auto_agents_2.workspace import git


class Planner:
    def __init__(self):
        self.calls = []

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access=None):
        if stage == "decision":
            return DecisionResult(action="approve", selected_action="plan_patch",
                reason="Controlled fixture approves this exact amendment attempt", evidence_refs=["failure"],
                expected_result="A source-bound amendment and independent review")
        self.calls.append((stage, work, access.mode if access else None))
        if stage == "plan":
            assert schema is EvidencePlanMetadata and access.mode == "candidate_write"
            previous = parse_plan(context["plan"])
            task = previous.tasks[2].model_copy(deep=True)
            task.allowed_paths.append("fixture_extra.py")
            path = work / "docs/aa2/plan.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            if not getattr(self, "unchanged_document", False):
                path.write_text("# Complete amended plan\nRetain all tasks, checks and origins; extend only T3 scope.\n")
            writer = self.engine.authoring.candidates.record(access.candidate)["writer"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-amendment-fixture", "lease": access.lease})
            return EvidencePlanMetadata(base_revision=context["base_revision"], failure_ids=[context["failure"]["id"]],
                reason="Extend the evidenced task scope", upsert_tasks=[task], proposal_version=1,
                base_plan_hash=digest(previous.model_dump()),
                evidence_update={"mode": "preserve", "base_contract_hash": digest(previous.evidence_contract.model_dump())})
        assert stage == "review" and access.mode == "read_only" and context["review_kind"] == "plan_patch"
        assert "document" not in context["plan"] and "document" not in context["patch"]
        if getattr(self, "unchanged_document", False):
            assert (work / "docs/aa2/plan.md").read_text() == self.original_document
        else:
            assert (work / "docs/aa2/plan.md").read_text().startswith("# Complete amended plan")
        return evidence_review(context)


async def setup(tmp_path, monkeypatch, *, legacy_document=False, unchanged_document=False):
    agent = Planner()
    engine, rid, work, plan, failure = ready(tmp_path, agent)
    agent.engine = engine
    context = admission_context(lambda key: engine.store.get(rid, key),
                                shared_browsers=engine.config.load().shared_cache.enabled)
    plan.evidence_contract = empty_contract(context)
    engine.store.checkpoints(rid, {"plan": plan.model_dump(),
        "task_origins": {task.id: task.origin_id for task in plan.tasks}})
    engine.store.checkpoint(rid, "rounds/T3", {"round": 7, "stalled": 2})
    if legacy_document:
        from auto_agents_2.plan_revision import materialize_plan
        materialize_plan(engine.store, rid, work, plan)
        # This is an existing historical controller file, not today's writer.
        (work / "docs/aa2/plan.md").chmod(0o600)
        engine.workspaces.checkpoint(work, "refs/aa2/fixture/legacy-plan", "existing controller plan")
    agent.unchanged_document = unchanged_document
    agent.original_document = plan.document
    decision = RecoveryDecision(failure_id=failure.id, action="plan_patch", task_ids=["T3"],
        budget_owner="T3", reason="Extend the existing task scope", evidence_refs=failure.evidence_refs)
    active = engine.store.get(rid, "recovery/active")
    _, permit = await engine.recovery_policy.authorize(rid, failure, active, work, plan, decision,
        operation="fixture-plan-patch", force_decision=True, candidates={"plan_patch": decision})
    active.update(permit=permit, decision=decision.model_dump())
    engine.store.checkpoint(rid, "recovery/active", active)
    engine.recovery_policy.start(rid, permit)
    def forbidden(*args, **kwargs):
        raise AssertionError("New plan amendment must never apply JSON source or render a document body")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", forbidden)
    monkeypatch.setattr("auto_agents_2.plan_revision.atomic_write", forbidden)
    return engine, rid, work, plan, failure, active, agent


async def test_plan_author_and_review_accept_actual_file_before_atomic_activation(tmp_path, monkeypatch):
    engine, rid, work, plan, failure, active, agent = await setup(tmp_path, monkeypatch)
    old = plan.model_dump()
    assert await engine.recovery._patch(rid, active, failure, plan, work), engine.store.get(
        rid, f"recovery/patch-rejection/{failure.id}/1")
    journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
    assert journal["output_protocol"] == "workspace-files-v1" and journal["phase"] == "activated"
    assert journal["handoff_completed"] and engine.store.get(rid, "plan_revision/pending-handoff") is None
    assert engine.store.get(rid, "plan_revision/history/1")["plan"] == old
    assert engine.store.get(rid, "rounds/T3") == {"round": 7, "stalled": 2}
    assert [row[0] for row in agent.calls] == ["plan", "review"]
    assert len({row[1] for row in agent.calls}) == 1 and agent.calls[0][1] != work
    assert (work / "docs/aa2/plan.md").read_bytes() == Path(journal["candidate"]["source"], "docs/aa2/plan.md").read_bytes()
    assert git(work, "rev-parse", "HEAD") == journal["candidate_commit"]


@pytest.mark.parametrize("when", ["before_activation", "after_activation", "after_git"])
async def test_activation_resume_reuses_exact_author_review_and_commit(tmp_path, monkeypatch, when):
    engine, rid, work, plan, failure, active, agent = await setup(tmp_path, monkeypatch)
    target, name = ((engine.store, "finish_plan_candidate_handoff") if when == "after_git"
                    else (engine.store, "activate_plan_patch"))
    original = getattr(target, name)
    stopped = False
    def interrupt(*args, **kwargs):
        nonlocal stopped
        if not stopped:
            stopped = True
            if when == "after_activation":
                original(*args, **kwargs)
            raise asyncio.CancelledError()
        return original(*args, **kwargs)
    monkeypatch.setattr(target, name, interrupt)
    with pytest.raises(asyncio.CancelledError):
        await engine.recovery._patch(rid, active, failure, plan, work)
    journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
    assert journal and len(agent.calls) == 2
    monkeypatch.setattr(target, name, original)
    assert await engine.recovery._patch(rid, active, failure, plan, work)
    assert len(agent.calls) == 2 and engine.store.get(rid, "plan_revision/current")["revision"] == 2
    assert engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")["candidate_commit"] == journal["candidate_commit"]


@pytest.mark.parametrize("change", ["answer", "specification", "source", "receipt", "budget"])
async def test_stale_plan_review_cannot_activate_new_authority(tmp_path, monkeypatch, change):
    engine, rid, work, plan, failure, active, agent = await setup(tmp_path, monkeypatch)
    activate = engine.store.activate_plan_patch
    def drift(run, identity):
        if change == "answer":
            q = engine.store.request(rid, "clarify/concurrent/0", "New requirement", "new-input")
            engine.store.answer(q["id"], "Preserve this answer")
        elif change == "specification":
            value = engine.store.get(rid, "clarify")
            engine.store.checkpoint(rid, "clarify", {**value, "summary": "New specification"})
        elif change == "receipt":
            engine.store.checkpoint(rid, "authority/accepted/design", {"changed": True})
        elif change == "budget":
            engine.store.checkpoint(rid, "rounds/T3", {"round": 8, "stalled": 2})
        else:
            journal = engine.store.get(rid, f"plan_revision/journal/{identity}")
            Path(journal["candidate"]["source"], "docs/aa2/plan.md").write_text("Keep concurrent source change")
        return activate(run, identity)
    monkeypatch.setattr(engine.store, "activate_plan_patch", drift)
    with pytest.raises(AA2Error):
        await engine.recovery._patch(rid, active, failure, plan, work)
    assert engine.store.get(rid, "plan") == plan.model_dump()
    assert engine.store.get(rid, "plan_revision/current", {}).get("revision", 1) == 1
    journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
    assert journal["phase"] == "prepared" and len(agent.calls) == 2
    assert git(work, "rev-parse", "HEAD") == journal["base_commit"]


async def test_plan_activation_preserves_unaccepted_candidate_without_public_git_snapshot(tmp_path, monkeypatch):
    from test_candidate_workspace import sealed

    from auto_agents_2.candidate_workspace import CandidateSpec, source_identity_scope
    from auto_agents_2.workspace import tree_hash
    engine, rid, work, plan, failure, active, agent = await setup(tmp_path, monkeypatch)
    candidates = engine.authoring.candidates
    spec = CandidateSpec(run=rid, operation="develop/task/T3", stage="implement", purpose="implementation",
        generation=7, task="T3", origin="T3", allowed_paths=plan.tasks[2].allowed_paths)
    ref = candidates.create(spec, git(work, "rev-parse", "HEAD"))
    ref = sealed(candidates, ref, lambda path: (path / "fixture_extra.py").write_text("retained = 7\n"))
    state = candidates.record(ref)
    with source_identity_scope(ref, state["spec"]["sensitive_paths"], state["placeholders"]):
        source = tree_hash(Path(ref.source))
    saved = {"output_protocol": "workspace-files-v1", "candidate": ref.model_dump(),
        "workspace": ref.source, "source_hash": source, "phase": "rejected", "base": state["baseline"]["commit"],
        "contracts": {}, "generation": 7, "request": {}, "implementation": {"summary": "Retained unaccepted work"}}
    engine.store.checkpoint(rid, "develop/task/T3", saved)
    checkpoint = engine.workspaces.checkpoint_intent
    def no_public_git(path, *args, **kwargs):
        assert path != Path(ref.source), "New candidate snapshots must never use its public Git as real history"
        return checkpoint(path, *args, **kwargs)
    monkeypatch.setattr(engine.workspaces, "checkpoint_intent", no_public_git)
    assert await engine.recovery._patch(rid, active, failure, plan, work)
    journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
    snapshot = journal["snapshots"]["T3"]
    assert snapshot["candidate"] == ref.model_dump() and "commit" not in snapshot
    current = engine.store.get(rid, "develop/task/T3")
    assert current["output_protocol"] == "workspace-files-v1" and current["candidate"] == ref.model_dump()
    assert current["previous_evidence"] == saved and current["phase"] == "rejected"
    assert candidates.record(ref) == state and not state.get("acceptance")
    assert Path(ref.source, "fixture_extra.py").read_text() == "retained = 7\n"
    assert not (work / "fixture_extra.py").exists()
    assert engine.store.get(rid, "rounds/T3") == {"round": 7, "stalled": 2}


async def test_answer_after_activation_blocks_final_handoff_publication(tmp_path, monkeypatch):
    engine, rid, work, plan, failure, active, agent = await setup(tmp_path, monkeypatch)
    finish = engine.store.finish_plan_candidate_handoff
    changed = False
    def concurrent(*args):
        nonlocal changed
        if not changed:
            changed = True
            q = engine.store.request(rid, "clarify/handoff/0", "Concurrent answer", "fixture-new-source")
            engine.store.answer(q["id"], "Preserve the new requirement")
        return finish(*args)
    monkeypatch.setattr(engine.store, "finish_plan_candidate_handoff", concurrent)
    with pytest.raises(AA2Error, match="authority or answers"):
        await engine.recovery._patch(rid, active, failure, plan, work)
    journal = engine.store.get(rid, f"plan_revision/journal/{failure.id}/1")
    assert journal["phase"] == "activated" and not journal.get("handoff_completed")
    assert engine.store.get(rid, "plan_revision/pending-handoff")
    assert engine.store.get(rid, "candidate/plan") is None
    assert len(engine.store.submitted_answers(rid)) == 1 and len(agent.calls) == 2
    with pytest.raises(AA2Error, match="authority or answers"):
        await engine.recovery._patch(rid, active, failure, plan, work)
    assert len(agent.calls) == 2


@pytest.mark.parametrize('boundary', ['acceptance', 'private_commit'])
async def test_plan_acceptance_before_journal_reconciles_without_another_author_or_review(tmp_path, monkeypatch, boundary):
    engine, rid, work, plan, failure, active, agent = await setup(tmp_path, monkeypatch)
    target = engine.authoring.candidates if boundary == 'acceptance' else engine.workspaces
    name = 'accept' if boundary == 'acceptance' else 'accept_candidate'
    original = getattr(target, name)
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise asyncio.CancelledError()
    monkeypatch.setattr(target, name, interrupted)
    with pytest.raises(asyncio.CancelledError):
        await engine.recovery._patch(rid, active, failure, plan, work)
    pending = engine.store.get(rid, f'candidate/plan-amendment/{failure.id}/1')
    from auto_agents_2.candidate_workspace import CandidateRef
    ref = CandidateRef.model_validate(pending['candidate'])
    accepted = engine.authoring.candidates.record(ref)
    assert accepted['acceptance'] and len(agent.calls) == 2
    assert engine.store.get(rid, f'plan_revision/journal/{failure.id}/1') is None
    assert engine.store.get(rid, 'plan') == plan.model_dump()
    assert git(work, 'rev-parse', 'HEAD') == pending['base_commit']
    counts = engine.store.get(rid, 'rounds/T3')
    monkeypatch.setattr(target, name, original)
    assert await engine.recovery._patch(rid, active, failure, plan, work)
    final = engine.authoring.candidates.record(ref)
    assert final['acceptance'] == accepted['acceptance']
    if boundary == 'private_commit':
        assert final['commit'] == accepted['commit']
    assert len(agent.calls) == 2 and engine.store.get(rid, 'rounds/T3') == counts
    assert engine.store.get(rid, f'plan_revision/journal/{failure.id}/1')['handoff_completed']
