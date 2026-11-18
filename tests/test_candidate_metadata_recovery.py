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
            if stage == "decision":
                from auto_agents_2.faults import StateConflict
                from auto_agents_2.recovery_policy import require_readonly_decision_dispatch
                # The independent probe keeps its own workspace/access contract,
                # while this additional guard still requires the original run.
                require_readonly_decision_dispatch("material_probe", work.parent, run, operation + "/probe", None)
                with pytest.raises(StateConflict, match="registered source/access"):
                    require_readonly_decision_dispatch("material_probe", work.parent, run + "_other", operation + "/probe", None)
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


@pytest.mark.parametrize("boundary", ["engine_await", "native_preparation"])
async def test_decision_control_drift_before_dispatch_never_calls_provider(tmp_path, monkeypatch, boundary):
    from types import SimpleNamespace

    from auto_agents_2.faults import StateConflict
    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.transports import CodexTransport

    workflow, rid, base, task, plan, _, _ = fixture(tmp_path, monkeypatch)
    agent = MetadataAgent(workflow)
    workflow.agent = agent
    selected, replacements = {}, []

    def drift():
        access = selected["access"]
        key = "workspace-candidate/" + access.candidate.id
        original = workflow.store.get(rid, key)
        changed = {**original, "execution_gate": {"replacement": boundary}}
        workflow.store.checkpoint(rid, key, changed)
        replacements.append((key, changed))

    if boundary == "engine_await":
        prepare, storage = workflow._prepare_invocation_context, workflow._storage_boundary

        def capture(stage, context, schema, work, run, operation, workspace_access=None):
            result = prepare(stage, context, schema, work, run, operation, workspace_access)
            if stage == "decision":
                selected["access"] = workspace_access
            return result

        async def after_await(*args, **kwargs):
            await storage(*args, **kwargs)
            if selected and not replacements:
                drift()

        monkeypatch.setattr(workflow, "_prepare_invocation_context", capture)
        monkeypatch.setattr(workflow, "_storage_boundary", after_await)
    else:
        # Actual Router preparation and final hook, with native spawn forbidden.
        # This synthetic historical admission has no run skill inventory; none is removed.
        assert workflow.store.get(rid, "skills/policy") is None
        native = workflow.store.root / "no-launch-native"
        native.mkdir()
        transport = CodexTransport()
        monkeypatch.setattr(transport, "native_home", lambda _: native)
        router = ProviderRouter(workflow.config, workflow.store, workflow.sandbox, transports={"codex": transport})
        effective = {"kind": "codex", "provider": "codex", "binary": "/usr/bin/false", "model": "EXAMPLE_MODEL",
            "effort": "high", "native_profile": "", "level": "fixture", "prompt_profile": "", "args": [],
            "environment": {"CODEX_HOME": str(native)}, "fingerprint": digest("no-launch-decision-boundary")}
        monkeypatch.setattr(router, "effective", lambda *args: effective)
        monkeypatch.setattr(router, "_prepare_context", lambda *args: SimpleNamespace(
            payload={"fixture": "readonly decision boundary"}, version="fixture-inline", purpose="review",
            selections=[], reference_map={}))
        argv, invoke = transport.argv, agent.invoke

        def after_preparation(*args, **kwargs):
            result = argv(*args, **kwargs)
            drift()
            return result

        async def no_spawn(*args, **kwargs):
            pytest.fail("Changed readonly decision candidate must refuse before native spawn")

        async def decide(stage, context, schema, work, run, operation, fresh=False, *, access=None):
            if stage == "decision":
                selected["access"] = access
                return await router.invoke(stage, context, schema, work, run, operation, fresh, access=access)
            return await invoke(stage, context, schema, work, run, operation, fresh, access=access)

        monkeypatch.setattr(transport, "argv", after_preparation)
        monkeypatch.setattr(router.sandbox, "spawn", no_spawn)
        monkeypatch.setattr(agent, "invoke", decide)

    with pytest.raises(StateConflict, match="decision candidate changed"):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert len(replacements) == 1
    key, changed = replacements[0]
    assert workflow.store.get(rid, key) == changed
    assert not hasattr(agent, "decision_access") and agent.corrections == 0
    with workflow.store.connect() as db:
        assert not workflow.store.checkpoint_rows_db(db, rid, prefix="recovery/permits/")
    assert sum(stage == "implement" for stage, *_ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T3")["round"] == 1
    assert not list((workflow.store.root / "processes").glob("*.json"))
