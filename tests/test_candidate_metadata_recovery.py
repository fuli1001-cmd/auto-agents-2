"""Invalid metadata never grants a second author writer."""
import pytest
from test_candidate_task import DirectAgent, fixture

from auto_agents_2.decisions import DecisionResult
from auto_agents_2.errors import InvalidStructuredResponse
from auto_agents_2.models import ImplementationMetadata
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.util import digest


class MetadataAgent(DirectAgent):
    def __init__(self, engine, *, fail_correction=False, unknown_cleanup=False):
        super().__init__()
        self.engine = engine
        self.fail_correction = fail_correction
        self.unknown_cleanup = unknown_cleanup
        self.corrections = 0

    async def invoke(self, stage, context, schema, workspace, rid, operation, fresh=False, *, access=None):
        if stage == "decision":
            assert access.mode == "read_only" and access.purpose == "decision" and not access.lease
            assert access.candidate.source == str(workspace) and access.input_seal == access.candidate.seal
            self.engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
            self.decision_access = access
            request = context["decision_request"]
            return DecisionResult(action="approve", selected_action="recheck",
                reason="Controlled fixture authorizes the supplied read-only metadata correction",
                expected_result="Observe schema-valid metadata without source changes", evidence_refs=list(request["evidence"]))
        if stage == "implement" and access.mode == "read_only":
            self.corrections += 1
            assert access.purpose == "metadata_correction"
            assert (workspace / "part.py").read_text() == "value = 7\n"
            assert self.engine.authoring.candidates.record(access.candidate)["status"] == "AUTHOR_SEALED"
            if self.fail_correction:
                raise InvalidStructuredResponse("controlled invalid metadata correction")
            return ImplementationMetadata(summary="Corrected metadata; source remains the original author's output")
        result = await super().invoke(stage, context, schema, workspace, rid, operation, fresh, access=access)
        if stage == "implement":
            store = self.engine.store
            record = self.engine.authoring.candidates.record(access.candidate)
            store.checkpoint(rid, "candidate-invalid-metadata/" + access.lease, {"version": 1,
                "attempt": "synthetic-metadata-failure", "workspace_access": digest(access.model_dump()),
                "response": self.engine.artifacts.put("INVALID_METADATA_PLACEHOLDER", "unaccepted_author_metadata")})
            if self.unknown_cleanup:
                store.checkpoint(rid, "candidate-cleanup/" + record["writer"]["attempt"], None)
            raise InvalidStructuredResponse("controlled invalid author metadata")
        return result


async def test_invalid_metadata_uses_one_authorized_readonly_correction(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, _, _ = fixture(tmp_path, monkeypatch)
    agent = MetadataAgent(workflow)
    workflow.agent = agent
    commit = await workflow._task(rid, task, base, plan, {"specification": {}})
    assert commit and agent.corrections == 1
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1
    assert await workflow._task(rid, task, base, plan, {"specification": {}}) == commit
    assert agent.corrections == 1


async def test_invalid_correction_exhaustion_retains_files_and_never_redispatches(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, _, _ = fixture(tmp_path, monkeypatch)
    agent = MetadataAgent(workflow, fail_correction=True)
    workflow.agent = agent
    with pytest.raises(InvalidStructuredResponse):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    with pytest.raises(RecoveryNeeded):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert agent.corrections == 1
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1
    owner = "proposal/" + digest(["implement", "develop/task/T3/workspace/1"])
    assert workflow.store.get(rid, "proposal-recovery/count/" + owner) == 2


async def test_unknown_writer_cleanup_blocks_metadata_correction(tmp_path, monkeypatch):
    from auto_agents_2.faults import StateConflict
    workflow, rid, base, task, plan, _, _ = fixture(tmp_path, monkeypatch)
    agent = MetadataAgent(workflow, unknown_cleanup=True)
    workflow.agent = agent
    with pytest.raises(StateConflict, match="cleanup is unknown"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert agent.corrections == 0
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1


async def test_decision_candidate_control_drift_refuses_permit_publication(tmp_path, monkeypatch):
    from auto_agents_2.faults import StateConflict
    workflow, rid, base, task, plan, _, _ = fixture(tmp_path, monkeypatch)
    agent = MetadataAgent(workflow)
    workflow.agent = agent
    apply = workflow.store.apply_decision
    replaced = []

    def drift(run, *args, **kwargs):
        key = "workspace-candidate/" + agent.decision_access.candidate.id
        original = workflow.store.get(run, key)
        changed = {**original, "execution_gate": {"replacement": "concurrent-controller-change"}}
        workflow.store.checkpoint(run, key, changed)
        replaced.append((key, changed))
        return apply(run, *args, **kwargs)

    monkeypatch.setattr(workflow.store, "apply_decision", drift)
    with pytest.raises(StateConflict, match="decision candidate changed"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert len(replaced) == 1
    key, changed = replaced[0]
    assert workflow.store.get(rid, key) == changed
    with workflow.store.connect() as db:
        assert not workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/permits/")
    assert agent.corrections == 0
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1


async def test_readonly_review_format_retry_keeps_candidate_for_decision(tmp_path, monkeypatch):
    from pathlib import Path

    from authority_review_fixtures import authority_review
    from test_candidate_workspace import sealed

    from auto_agents_2.candidate_workspace import CandidateSpec, WorkspaceAccess
    from auto_agents_2.models import ReviewResult

    workflow, rid, base, _, _, _, _ = fixture(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    spec = CandidateSpec(run=rid, operation="readonly-format-fixture", stage="implement",
        purpose="implementation", generation=1, allowed_paths=["part.py"])
    ref = sealed(candidates, candidates.create(spec, base), lambda work: None)
    original = candidates.record(ref)

    class Agent(MetadataAgent):
        reviews = 0

        async def invoke(self, stage, context, schema, work, run, operation, fresh=False, *, access=None):
            if stage == "review":
                assert access == review_access and work == Path(ref.source)
                self.reviews += 1
                if self.reviews == 1:
                    raise InvalidStructuredResponse("controlled malformed readonly review")
                assert context["validation_feedback"]["attempt"] == 1
                return authority_review(context, approved=True, summary="Corrected readonly review")
            return await super().invoke(stage, context, schema, work, run, operation, fresh, access=access)

    review_access = WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)
    agent = Agent(workflow)
    workflow.agent = agent
    context = {"review_kind": "implementation"}
    result = await workflow._invoke("review", context, ReviewResult, Path(ref.source), rid,
        "readonly-format-review", fresh=True, workspace_access=review_access)
    assert result.approved and agent.reviews == 2
    assert agent.decision_access == review_access.model_copy(update={"purpose": "decision"})
    assert candidates.record(ref) == original
    replay = await workflow._invoke("review", context, ReviewResult, Path(ref.source), rid,
        "readonly-format-review", fresh=True, workspace_access=review_access)
    assert replay.model_dump() == result.model_dump()
    assert agent.reviews == 2
