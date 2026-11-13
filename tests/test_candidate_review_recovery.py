from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_candidate_task import DirectAgent, fixture

from auto_agents_2.decisions import DecisionResult
from auto_agents_2.errors import PostCommitError, ProviderError, RecoveryPathExhausted
from auto_agents_2.faults import StateConflict


class ReviewAgent(DirectAgent):
    def __init__(self, workflow, mode):
        super().__init__()
        self.engine, self.mode = workflow, mode
        self.reviews, self.decisions = [], 0

    async def invoke(self, stage, context, schema, workspace, rid, operation, fresh=False, *, access=None):
        if stage == "decision":
            self.decisions += 1
            if self.mode == "source":
                (Path(self.reviews[0].candidate.source) / "part.py").write_text("user = 'preserve'\n")
            request = context["decision_request"]
            return DecisionResult(action="approve", selected_action="recheck",
                reason="Controlled fixture authorizes only the supplied read-only review correction",
                expected_result="A grounded verdict on the unchanged sealed source", evidence_refs=list(request["evidence"]))
        if context.get("review_kind") == "test_changes":
            assert access.mode == "read_only" and fresh
            self.reviews.append(access)
            if self.mode == "denied":
                raise ProviderError("Controlled native refusal; do not retry")
            result = authority_review(context)
            if len(self.reviews) == 1 or self.mode == "exhausted":
                result.authority["coverage"][0]["criterion_id"] = "invented:criterion"
            return result
        return await super().invoke(stage, context, schema, workspace, rid, operation, fresh, access=access)


@pytest.mark.parametrize("mode", ["correct", "exhausted", "denied", "source", "completion"])
async def test_candidate_review_correction_preserves_seal_readonly_access_and_budget(tmp_path, monkeypatch, mode):
    workflow, rid, base, task, plan, _, prepared = fixture(tmp_path, monkeypatch)
    agent = ReviewAgent(workflow, mode)
    workflow.agent = agent
    complete = workflow.recovery_policy.complete
    def interruption(run, key, outcome):
        complete(run, key, outcome)
        if mode == "completion" and outcome.get("status") == "response_validated":
            raise PostCommitError("controlled review completion interruption")
    monkeypatch.setattr(workflow.recovery_policy, "complete", interruption)
    if mode in {"correct", "completion"}:
        if mode == "completion":
            with pytest.raises(PostCommitError):
                await workflow._task(rid, task, base, plan, {"specification": {}})
            assert len(agent.reviews) == 2 and not prepared
            monkeypatch.setattr(workflow.recovery_policy, "complete", complete)
        commit = await workflow._task(rid, task, base, plan, {"specification": {}})
        assert commit and len(agent.reviews) == 2 and len(prepared) == 1
        assert agent.decisions == 1
        assert agent.reviews[0] == agent.reviews[1]
        assert await workflow._task(rid, task, base, plan, {"specification": {}}) == commit
        assert len(agent.reviews) == 2
    else:
        error = {"exhausted": RecoveryPathExhausted, "denied": ProviderError, "source": StateConflict}[mode]
        with pytest.raises(error):
            await workflow._task(rid, task, base, plan, {"specification": {}})
        assert not prepared
        assert len(agent.reviews) == (2 if mode == "exhausted" else 1)
        assert agent.decisions == (0 if mode == "denied" else 1)
        saved = workflow.store.get(rid, "develop/task/" + task.id)
        assert not saved.get("commit")
        if mode == "source":
            assert (Path(agent.reviews[0].candidate.source) / "part.py").read_text() == "user = 'preserve'\n"
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1
