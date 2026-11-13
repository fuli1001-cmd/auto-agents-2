"""Normal router must not bypass unfinished native admission via legacy launch."""
from pathlib import Path

import pytest
from test_skill_candidate_anchors import candidate
from test_skill_policy import source as source_fixture
from test_skill_projection import projected

from auto_agents_2.candidate_workspace import WorkspaceAccess
from auto_agents_2.config import ConfigStore
from auto_agents_2.errors import AA2Error
from auto_agents_2.models import ImplementationMetadata, ReviewResult, strict_schema
from auto_agents_2.providers import ProviderRouter
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.transports import AntigravityTransport, CodexTransport
from auto_agents_2.util import digest

source = source_fixture


@pytest.mark.parametrize("role", ["author", "review", "diagnosis"])
async def test_normal_router_blocks_unqualified_policy_before_dispatch_or_budget_change(source, monkeypatch, role):
    service, spec, policy = candidate(source)
    ref = service.create(spec, source.base)
    if role == "author":
        access = service.begin_write(ref, attempt="fixture-author")
        stage, operation, schema = "implement", spec.operation + "/workspace/1", ImplementationMetadata
    else:
        access = WorkspaceAccess(mode="read_only", purpose="implementation_review" if role == "review" else "diagnosis",
                                 candidate=ref, input_seal=ref.seal)
        stage, operation, schema = "review" if role == "review" else "recovery_diagnosis", role, ReviewResult
    runner = SandboxRunner(source.store.root)
    router = ProviderRouter(ConfigStore(source.project), source.store, runner)
    async def forbidden(*args, **kwargs):
        pytest.fail("unqualified policy reached a native launch or old transport")
    monkeypatch.setattr(runner, "spawn", forbidden)
    monkeypatch.setattr(runner, "spawn_provider", forbidden)
    monkeypatch.setattr(router, "_call", forbidden)
    original = service.record(ref)
    for _ in range(2):
        with pytest.raises(AA2Error, match="normal_native_policy_dispatch_unqualified"):
            await router.invoke(stage, {}, schema, Path(ref.source), ref.run, operation, access=access)
    assert service.record(ref) == original
    assert source.store.get(ref.run, "skills/policy") == policy
    assert source.store.get(ref.run, "rounds/T1") == {"round": 7}
    with source.store.connect() as db:
        assert not source.store.checkpoint_rows_db(db, ref.run, prefix="provider/")
        assert not source.store.checkpoint_rows_db(db, ref.run, prefix="candidate-dispatch/")
        rows = source.store.checkpoint_rows_db(db, ref.run, prefix="skills/dispatch-blocked/")
    assert len(rows) == 1 and rows[0][1]["status"] == "not_dispatched"
    assert not list((source.store.root / "processes").glob("*.json"))


async def test_exact_saved_author_result_is_consumed_without_new_native_admission(source, monkeypatch):
    service, spec, _ = candidate(source)
    ref = service.create(spec, source.base)
    access = service.begin_write(ref, attempt="fixture-author")
    operation = spec.operation + "/workspace/1"
    result = ImplementationMetadata(summary="retained completed metadata")
    source.store.checkpoints(ref.run, {
        "candidate-dispatch/" + access.lease: {"input": digest(["implement", {}, strict_schema(ImplementationMetadata), access.model_dump()])},
        "invocation/" + operation: {"workspace_access": digest(access.model_dump()), "result": result.model_dump()},
        "candidate-cleanup/fixture-author": {"status": "cleaned", "fixture": "historically completed operation"}})
    router = ProviderRouter(ConfigStore(source.project), source.store, SandboxRunner(source.store.root))
    async def forbidden(*args, **kwargs):
        pytest.fail("retained result redispatched")
    monkeypatch.setattr(router, "_call", forbidden)
    assert await router.invoke("implement", {}, ImplementationMetadata, Path(ref.source), ref.run, operation, access=access) == result
    assert source.store.get(ref.run, "rounds/T1") == {"round": 7}


def test_codex_skill_layer_preserves_candidate_cwd_and_exact_frozen_vs_source_permissions(source):
    _, ref, _, _, policy, _, frozen = projected(source, "development")
    native = {"sandbox_mode": "workspace-write", "approval_policy": "on-request", "features": {"plugins": False}}
    policy.native_identity["cli_version"] = "0.167.0"
    policy.constraints_hash = digest(native)
    policy.tool_environment_hash = digest({})
    layer = CodexTransport().policy_layer(native, policy, {})
    assert "skip_host_skill_discovery" not in layer["features"]
    filesystem = layer["permissions"]["aa2-invocation"]["filesystem"]
    assert filesystem[ref.source + "/.agents"] == "write"
    assert filesystem[ref.source + "/.agents/skills"] == "read"
    assert filesystem[frozen["entries"][0]["alias"]] == "write"
    assert layer["projects"] == {ref.source: {"trust_level": "untrusted"}}
    assert native == {"sandbox_mode": "workspace-write", "approval_policy": "on-request", "features": {"plugins": False}}


@pytest.mark.parametrize("constraint", ["deny", "ask"])
def test_agy_cannot_move_native_constraints_out_of_reach_through_skill_alias(source, constraint):
    _, ref, _, _, policy, _, _ = projected(source, "development")
    native = {"permissions": {constraint: ["write_file(" + ref.source + "/.agents/skills/demo)"]}}
    policy.kind = policy.provider = "antigravity"
    policy.native_identity["cli_version"] = "1.5.4"
    policy.constraints_hash = digest(native)
    before = digest(native)
    with pytest.raises(AA2Error, match="proven native deny/ask intersection"):
        AntigravityTransport().policy_settings(native, policy)
    assert digest(native) == before
