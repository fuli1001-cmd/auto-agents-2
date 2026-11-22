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



@pytest.mark.parametrize("kind", ["codex", "antigravity"])
@pytest.mark.parametrize("role", ["author", "read_only"])
async def test_only_exact_ordinary_owner_is_bound_before_native_qualification(source, monkeypatch, kind, role):
    from test_candidate_workspace import sealed

    from auto_agents_2.authoring import AuthoringService
    from auto_agents_2.review_evidence import ReviewEvidence
    from auto_agents_2.util import write_json

    source.bindings = {"codex": {"kind": "codex", "status": "unqualified"},
                       "antigravity": {"kind": "antigravity", "status": "unqualified"}}
    service, spec, policy = candidate(source)
    spec = spec.model_copy(update={"operation": "develop/task/T1", "revision": "1"})
    rid, store = spec.run, source.store
    store.update(rid, status="RUNNING")
    config = ConfigStore(source.project)
    raw = config.load().model_dump(mode="json")
    provider, = [name for name, row in raw["providers"].items() if row["kind"] == kind]
    raw["active_provider"] = provider
    write_json(config.path, raw)
    runner = SandboxRunner(store.root)
    router = ProviderRouter(config, store, runner)
    request = {"task": {"id": "T1"}}
    saved = {"output_protocol": spec.protocol, "phase": "authoring",
             "generation": spec.generation, "contracts": spec.contracts, "request": request}
    store.checkpoints(rid, {spec.operation: saved, "task_state/T1": {
        "revision": int(spec.revision), "implementation": "in_progress"}})

    async def forbidden(*args, **kwargs):
        pytest.fail("policy without observed qualification may not start any provider, material probe or spawn")

    def no_native_discovery(*args, **kwargs):
        pytest.fail("owner qualification cannot inspect an unqualified native adapter")

    monkeypatch.setattr(router, "effective", no_native_discovery)
    monkeypatch.setattr(router, "_call", forbidden)
    monkeypatch.setattr(router, "_ensure_material_read", forbidden)
    monkeypatch.setattr(runner, "spawn", forbidden)
    monkeypatch.setattr(runner, "spawn_provider", forbidden)
    blocked = "normal_native_policy_dispatch_unqualified"
    if role == "author":
        authority = AuthoringService(store, service.resources, router)
        with pytest.raises(AA2Error, match=blocked):
            await authority.generate(spec, source.base, request)
        owner_key = "authoring/" + digest([spec.operation, spec.generation])
        producer = store.get(rid, owner_key)
        access = WorkspaceAccess.model_validate(producer["access"])
        operation = spec.operation + "/workspace/" + str(spec.generation)
        bad_operation = operation + "-wrong"
        with pytest.raises(AA2Error):
            await router.invoke("implement", producer["context"], ImplementationMetadata,
                                Path(access.candidate.source), rid, bad_operation, fresh=True, access=access)
        attempt = producer["attempt"]
        context, schema = producer["context"], ImplementationMetadata
    else:
        ref = service.create(spec, source.base)
        ref = sealed(service, ref, lambda _: None)
        service.precheck(ref)
        service.authorize_execution(ref)
        access = WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)
        checks = [{"exit_code": 0, "argv": ["controlled-fixture-check"]}]
        observation = "fixture-current-check"
        metadata = ImplementationMetadata(summary="retained source").model_dump()
        owner_key = "develop/review-evidence/T1"
        saved.update(phase="tested", checks=checks, candidate=ref.model_dump(), source_hash=observation,
                     observation_id=["implementation", "T1", 7], implementation=metadata)
        assert ReviewEvidence(store).retain(rid, owner_key, checks, updates={spec.operation: saved})
        context = {**request, "checks": checks, "review_kind": "implementation", "source_hash": observation,
                   "candidate_seal": ref.seal, "implementation": metadata,
                   "verification_observation": {"checks_hash": digest(checks), "source_hash": observation}}
        operation = spec.operation + "/candidate-review/" + digest([ref.seal, saved["observation_id"], None])
        with pytest.raises(AA2Error, match=blocked):
            await router.invoke("review", context, ReviewResult, Path(ref.source), rid, operation, fresh=True, access=access)
        # Neither a new operation nor a review that attempts native session reuse
        # may borrow the original verification consumer.
        with pytest.raises(AA2Error, match=blocked):
            await router.invoke("review", context, ReviewResult, Path(ref.source), rid, operation + "-wrong",
                                fresh=False, access=access)
        producer = store.get(rid, owner_key)
        attempt = digest([operation, producer["observation"]])
        schema = ReviewResult
    assert store.get(rid, "skills/policy") == policy
    assert store.get(rid, "rounds/T1") == {"round": 7}
    with store.connect() as db:
        rows = [record for _, record in store.checkpoint_rows_db(db, rid, prefix="skills/dispatch-blocked/")]
        for prefix in ("candidate-dispatch/", "infra/", "provider-result/", "materials/"):
            assert not store.checkpoint_rows_db(db, rid, prefix=prefix)
    bound, = [row["ordinary_owner"] for row in rows if "ordinary_owner" in row]
    assert bound["role"] == role and bound["kind"] == kind and bound["provider"] == provider
    assert bound["source_seal"] == access.input_seal and bound["operation"] == operation
    assert bound["producer"] == owner_key and bound["producer_hash"] == digest(producer)
    assert bound["attempt"] == attempt and bound["access"] == digest(access.model_dump())
    assert all(row["status"] == "not_dispatched" for row in rows)

    # Exercise the identical local production preparer using declared fixture
    # identity, not an observation, CapabilityReceipt or fake approval.
    from test_provider_permissions import policy as policy_fixture

    from auto_agents_2.native_executable import ExecutableObservation
    from auto_agents_2.native_ordinary_prepare import compile_local
    from auto_agents_2.provider_permissions import ProviderMount

    fixture_executable = source.project.parent / "offline-native-shape"
    fixture_executable.write_text("no execution allowed in this fixture\n")
    fixture_executable.chmod(0o700)
    executable = ExecutableObservation.read(fixture_executable)
    effective = {"provider": provider, "kind": kind, "level": bound["level"], "binary": str(fixture_executable),
                 "model": "test", "effort": "high", "fingerprint": "offline-selected-config",
                 "args": ["--settings", '{"useG1Credits": false}'] if kind == "antigravity" else []}

    def offline_effective(stage, selected):
        assert stage == bound["stage"] and selected == provider
        return effective

    native = ({"sandbox_mode": "workspace-write", "approval_policy": "on-request",
               "features": {"plugins": False}} if kind == "codex" else
              {"permissions": {"deny": ["custom-deny"], "ask": ["custom-ask"]}})
    work = Path(access.candidate.source)
    tool_environment = {"PATH": "/offline-tool-path"}
    cli_environment = dict(tool_environment)
    p = policy_fixture(version=2, role=role, stage=bound["stage"], purpose=access.purpose,
        run=rid, operation=operation, attempt=attempt, access_hash=bound["access"],
        authorization_ref=digest(bound), provider=provider, kind=kind, model=effective["model"],
        effort=effective["effort"], base_config=effective["fingerprint"],
        native_identity={"cli_version": "0.167.0" if kind == "codex" else "1.5.4", "core": "offline-only",
                         "executable": executable.path, "executable_sha256": executable.sha256},
        cli_environment_hash=digest(cli_environment), tool_environment_hash=digest(tool_environment),
        constraints_hash=digest(native),
        mounts=[ProviderMount(source=str(work), target=str(work),
                             permission="write" if role == "author" else "read", purpose="source")])
    monkeypatch.setattr(router, "effective", offline_effective)
    standard = {"policy": p, "cwd": work, "transport_attempt": "offline-physical-attempt", "fresh": True,
                "access": access, "native_settings": native, "cli_environment": cli_environment,
                "tool_environment": tool_environment}
    case_args = (router, bound["stage"], context, schema, work, rid, operation)
    result = compile_local(*case_args, **standard)
    assert result.policy.version == 2 and result.policy.skill_projection
    assert result.policy.provider == provider and result.policy.role == role and result.logical_owner == digest(bound)
    assert result.transport_attempt == standard["transport_attempt"]
    snapshot, = [row for row in result.policy.mounts if row.purpose == "skill_snapshot"]
    assert snapshot.permission == "read" and (Path(snapshot.source) / "demo/SKILL.md").is_file()
    assert all(m.permission == "read" for m in result.policy.mounts if m.purpose.startswith("skill_")) or role == "author"
    if kind == "codex":
        assert result.agy_arguments is None and result.codex_layer["features"]["plugins"] is False
        assert result.codex_layer["permissions"]["aa2-invocation"]["filesystem"][str(work)] == p.mounts[0].permission
        with pytest.raises(AA2Error, match="enabled or unknown plugin"):
            enabled = {**native, "features": {"plugins": True}}
            compile_local(*case_args, **{**standard, "native_settings": enabled,
                "policy": p.model_copy(update={"constraints_hash": digest(enabled)})})
    else:
        import json

        assert result.codex_layer is None
        settings = json.loads(result.agy_arguments[-1])
        assert settings["useG1Credits"] is False
        assert "custom-deny" in settings["permissions"]["deny"] and settings["permissions"]["ask"] == ["custom-ask"]
    with pytest.raises(AA2Error, match="differ from the exact selected"):
        compile_local(*case_args, **{**standard, "policy": p.model_copy(update={"attempt": "another-logical-attempt"})})
    for label in ("999.0-next", ""):
        identity = {k: v for k, v in p.native_identity.items() if k != "cli_version"}
        if label:
            identity["cli_version"] = label
        unchanged = compile_local(*case_args, **{**standard, "policy": p.model_copy(update={
            "native_identity": identity})})
        assert unchanged.executable == executable
        assert unchanged.codex_layer == result.codex_layer and unchanged.agy_arguments == result.agy_arguments
    absent = {k: v for k, v in p.native_identity.items() if k != "executable_sha256"}
    with pytest.raises(AA2Error, match="executable observation is missing or changed"):
        compile_local(*case_args, **{**standard, "policy": p.model_copy(update={"native_identity": absent})})
    fixture_executable.write_text("changed executable after the plan\n")
    with pytest.raises(AA2Error, match="executable observation is missing or changed"):
        compile_local(*case_args, **standard)
    # Bind a genuinely changed local fixture image before a fresh preparation.
    # No executable/version probe or previous native receipt is involved.
    upgraded = ExecutableObservation.read(fixture_executable)
    assert upgraded.sha256 != executable.sha256
    effective["fingerprint"] = "offline-upgraded-config"
    current = p.model_copy(update={"base_config": effective["fingerprint"], "native_identity": {
        **p.native_identity, "cli_version": "999.0-next", "executable_sha256": upgraded.sha256}})
    prepared_current = compile_local(*case_args, **{**standard, "policy": current})
    assert prepared_current.executable == upgraded
    assert prepared_current.codex_layer == result.codex_layer and prepared_current.agy_arguments == result.agy_arguments
    # A successful local compilation must not change the ordinary launch refusal.
    with pytest.raises(AA2Error, match=blocked):
        await router.invoke(bound["stage"], context, schema, work, rid, operation, fresh=True, access=access)
