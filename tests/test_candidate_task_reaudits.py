import asyncio
import copy
from pathlib import Path

import pytest
from test_candidate_task import fixture

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.errors import AA2Error, PostCommitError
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.workspace import git


@pytest.mark.parametrize("fault", [None, "after_review", "after_publication", "authority", "answer", "source",
                                   "integration", "budget", "reject", "receipt"])
async def test_verdict_reaudit_keeps_candidate_acceptance_and_never_executes_or_authors(tmp_path, monkeypatch, fault):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    commit = await workflow._task(rid, task, base, plan, {"specification": {}})
    integration = workflow.store.root / "worktrees" / rid / "integration"
    workflow.workspaces.integrate(integration, commit)
    base = git(integration, "rev-parse", "HEAD")
    key = "develop/task/" + task.id
    original = workflow.store.get(rid, key)
    ref = CandidateRef.model_validate(original["candidate"])
    candidate = workflow.authoring.candidates.record(ref)
    rounds = workflow.store.get(rid, "rounds/" + task.id)
    damaged = copy.deepcopy(original)
    damaged["review"].pop("authority")
    workflow.store.checkpoints(rid, {key: damaged, "develop/done": [task.id], "authority/protocol": 1})
    pending = workflow.authority.retain_task(rid, task, damaged, work=integration)
    assert pending["output_protocol"] == "workspace-files-v1" and pending["candidate"] == ref.model_dump()
    assert pending["phase"] == "reaudit" and workflow.store.get(rid, "develop/done") == []
    invoke, publications = agent.invoke, ReviewEvidence.complete
    reviews = []
    async def observed(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        assert stage == "review" and context["review_kind"] == "implementation"
        assert work == Path(ref.source) and access.mode == "read_only" and access.candidate == ref
        reviews.append(operation)
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
    monkeypatch.setattr(agent, "invoke", observed)
    if fault == "reject":
        agent.reject = True
    def forbidden(*args, **kwargs):
        raise AssertionError("Verdict re-audit cannot reinstall, run formal commands or author")
    monkeypatch.setattr(workflow.verifier, "run", forbidden)
    monkeypatch.setattr(workflow.authoring, "generate", forbidden)
    monkeypatch.setattr(workflow.environments, "ensure_candidate", forbidden)
    def publish(self, run, consumer, checks, **kwargs):
        if kwargs.get("integration_source"):
            if fault == "after_review":
                raise asyncio.CancelledError()
            if fault == "authority":
                workflow.store.checkpoint(rid, "clarify", {"summary": "Changed specification"})
            elif fault == "answer":
                row = workflow.store.request(rid, "clarify/new/0", "New product answer", "version")
                workflow.store.answer(row["id"], "preserve this answer")
            elif fault == "source":
                (Path(ref.source) / "user.txt").write_text("preserve candidate edit")
            elif fault == "integration":
                (integration / "user.txt").write_text("preserve integration edit")
            elif fault == "budget":
                workflow.store.checkpoint(rid, "rounds/" + task.id, {**rounds, "round": rounds["round"] + 1})
        result = publications(self, run, consumer, checks, **kwargs)
        if fault == "after_publication" and kwargs.get("integration_source"):
            raise PostCommitError("controlled after-publication interruption")
        return result
    monkeypatch.setattr(ReviewEvidence, "complete", publish)
    if fault in {"after_review", "after_publication"}:
        with pytest.raises(asyncio.CancelledError if fault == "after_review" else PostCommitError):
            await workflow._task(rid, task, base, plan, {"specification": {}})
        monkeypatch.setattr(ReviewEvidence, "complete", publications)
    elif fault in {"authority", "answer", "source", "integration", "budget", "reject"}:
        with pytest.raises(RecoveryNeeded if fault == "reject" else AA2Error):
            await workflow._task(rid, task, base, plan, {"specification": {}})
        saved = workflow.store.get(rid, key)
        assert saved["phase"] == ("rejected" if fault == "reject" else "reaudit")
        assert workflow.authoring.candidates.record(ref) == candidate
        assert len(reviews) == 1 and len(prepared) == 1
        if fault == "budget":
            assert workflow.store.get(rid, "rounds/" + task.id)["round"] == rounds["round"] + 1
        else:
            assert workflow.store.get(rid, "rounds/" + task.id) == rounds
        if fault == "source":
            assert (Path(ref.source) / "user.txt").read_text() == "preserve candidate edit"
        if fault == "integration":
            assert (integration / "user.txt").read_text() == "preserve integration edit"
        if fault == "answer":
            assert workflow.store.submitted_answers(rid)
        return
    assert await workflow._task(rid, task, base, plan, {"specification": {}}) == commit
    accepted = workflow.store.get(rid, key)
    assert accepted["candidate"] == ref.model_dump() and accepted["checks"] == original["checks"]
    assert workflow.authoring.candidates.record(ref) == candidate
    assert workflow.store.get(rid, "rounds/" + task.id) == rounds and len(reviews) == 1 and len(prepared) == 1
    if fault == "receipt":
        receipt = workflow.store.get(rid, accepted["candidate_reaudit_receipt"])
        workflow.store.checkpoint(rid, accepted["candidate_reaudit_receipt"], {**receipt, "phase": "reserved"})
        with pytest.raises(AA2Error):
            await workflow._task(rid, task, base, plan, {"specification": {}})
    else:
        assert await workflow._task(rid, task, base, plan, {"specification": {}}) == commit
    assert len(reviews) == 1
