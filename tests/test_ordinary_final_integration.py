"""Check that the existing final workflow reaches ordinary read-only dispatch."""
import pytest

from auto_agents_2.errors import PolicyViolation, ProviderError
from auto_agents_2.util import write_json
from auto_agents_2.providers import ProviderRouter
from authority_review_fixtures import authority_review
import test_candidate_final as candidate
from test_ordinary_dispatch import fixture_runtime
from test_approved_actions import action_fixture, transport_receipt
from test_ordinary_approved_actions import assert_material_read, invalid_material, material_reader


@pytest.mark.parametrize("provider", ["codex", "antigravity"])
@pytest.mark.parametrize("supplement", [False, True], ids=["original", "supplement"])
async def test_ordinary_final_review_dispatch_uses_formal_observation(tmp_path, monkeypatch, provider, supplement):
    original = candidate.CodingAgent.invoke
    observed = []
    engine_factory = candidate.engine

    def configured_engine(*args, **kwargs):
        engine = engine_factory(*args, **kwargs)
        config = engine.config.load().model_dump(mode="json")
        config["active_provider"] = provider
        write_json(engine.config.path, config)
        # Feed an already-approved synthetic attachment at the pre-freeze seam.
        # This non-UI fixture does not stand in for human consent or browser testing.
        receipt = transport_receipt(engine.store, action_fixture())
        verify = engine._verify_final

        async def with_material(run, work, plan, context, *args, **kwargs):
            return await verify(run, work, plan, {**context, "prototype_approval": receipt}, *args, **kwargs)

        monkeypatch.setattr(engine, "_verify_final", with_material)
        return engine

    monkeypatch.setattr(candidate, "engine", configured_engine)

    async def invoke(agent, stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
        if stage != "verify" or operation != "final-review":
            return await original(agent, stage, context, schema, workspace, run_id, operation, fresh, access=access)
        engine = agent.direct_engine
        assert access.mode == "read_only"
        assert context["verification_observation"]["status"] == "valid_at_gate_entry"
        router = ProviderRouter(engine.config, engine.store, engine.sandbox)
        cfg = engine.config.load()
        alias = cfg.active_provider
        # The inert runtime is for this review only. Restore the environment
        # and configuration before the unchanged post-review evidence check.
        original_config = engine.config.path.read_bytes()
        try:
            with monkeypatch.context() as patch:
                case = "authority-completion" if supplement else "success"
                fixture_runtime(engine, alias, cfg.providers[alias].kind, patch,
                                response=authority_review(context).model_dump_json(), case=case)
                if supplement:
                    from auto_agents_2.proposal_recovery import ProposalRecovery

                    engine.agent = router
                    try:
                        result = await ProposalRecovery(engine).invoke(stage, context, schema, workspace, run_id,
                            operation, fresh, workspace_access=access, interactive_retry=False)
                    finally:
                        engine.agent = agent
                    saved = engine.store.get(run_id, "invocation/" + operation)
                    progress = engine.store.get(run_id, saved["completion"])
                    assert result.approved and len(progress["items"]) >= 2 and progress["round"] >= 3
                    assert engine.store.get(run_id, "provider-result/" + operation) is None
                    first = engine.store.get(run_id, "infra/" + operation + "/" + alias)
                    assert first["pending"] and engine.store.get(
                        run_id, "provider-cleanup/" + first["attempt"])["status"] == "cleaned"
                    assert engine.store.get(run_id, "delivery/journal") is None
                    observed.append((operation, result.approved))
                    return result
                with patch.context() as invalid:
                    def no_spawn(*args, **kwargs):
                        pytest.fail("Changed final evidence must not reach a model process")

                    invalid.setattr("auto_agents_2.managed_process.asyncio.create_subprocess_exec", no_spawn)
                    with pytest.raises(PolicyViolation, match="exact checked final candidate"):
                        await router.invoke(stage, {**context, "evidence": []}, schema, workspace,
                                            run_id, operation, fresh, access=access)
                receipt = context["prototype_approval"]
                _, sentinel = material_reader(engine, receipt)
                with patch.context() as invalid:
                    invalid_material(engine, receipt, invalid, "missing", router=router)
                    with pytest.raises(ProviderError, match="unavailable|invalid"):
                        await router.invoke(stage, context, schema, workspace, run_id, operation, fresh, access=access)
                # Restore the synthetic source for the positive invocation.
                assert receipt == transport_receipt(engine.store, action_fixture())
                result = await router.invoke(stage, context, schema, workspace, run_id, operation, fresh, access=access)
                assert_material_read(engine.store, run_id, operation, receipt, sentinel)
        finally:
            engine.config.path.write_bytes(original_config)
        observed.append((operation, result.approved))
        return result

    monkeypatch.setattr(candidate.CodingAgent, "invoke", invoke)
    await candidate.test_production_final_candidate_uses_no_json_application_and_same_source(tmp_path, monkeypatch, None)
    assert observed == [("final-review", True)]
