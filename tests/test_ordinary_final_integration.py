"""Check that the existing final workflow reaches ordinary read-only dispatch."""
import pytest

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.util import write_json
from auto_agents_2.providers import ProviderRouter
from authority_review_fixtures import authority_review
import test_candidate_final as candidate
from test_ordinary_dispatch import fixture_runtime


@pytest.mark.parametrize("provider", ["codex", "antigravity"])
async def test_ordinary_final_review_dispatch_uses_formal_observation(tmp_path, monkeypatch, provider):
    original = candidate.CodingAgent.invoke
    observed = []
    engine_factory = candidate.engine

    def configured_engine(*args, **kwargs):
        engine = engine_factory(*args, **kwargs)
        config = engine.config.load().model_dump(mode="json")
        config["active_provider"] = provider
        write_json(engine.config.path, config)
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
                fixture_runtime(engine, alias, cfg.providers[alias].kind, patch,
                                response=authority_review(context).model_dump_json(), case="success")
                with patch.context() as invalid:
                    def no_spawn(*args, **kwargs):
                        pytest.fail("Changed final evidence must not reach a model process")

                    invalid.setattr("auto_agents_2.managed_process.asyncio.create_subprocess_exec", no_spawn)
                    with pytest.raises(PolicyViolation, match="exact checked final candidate"):
                        await router.invoke(stage, {**context, "evidence": []}, schema, workspace,
                                            run_id, operation, fresh, access=access)
                result = await router.invoke(stage, context, schema, workspace, run_id, operation, fresh, access=access)
        finally:
            engine.config.path.write_bytes(original_config)
        observed.append((operation, result.approved))
        return result

    monkeypatch.setattr(candidate.CodingAgent, "invoke", invoke)
    await candidate.test_production_final_candidate_uses_no_json_application_and_same_source(tmp_path, monkeypatch, None)
    assert observed == [("final-review", True)]
