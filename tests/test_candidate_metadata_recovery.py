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
