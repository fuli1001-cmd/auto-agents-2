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


async def test_unqualified_metadata_correction_does_not_inspect_original_native_inputs(source, monkeypatch):
    from test_candidate_workspace import sealed
    from auto_agents_2.provider_admission import SharedProviderUnqualified

    service, spec, _ = candidate(source)
    ref = sealed(service, service.create(spec, source.base), lambda work: None)
    access = WorkspaceAccess(mode="read_only", purpose="metadata_correction", candidate=ref, input_seal=ref.seal)
    router = ProviderRouter(ConfigStore(source.project), source.store, SandboxRunner(source.store.root))

    def forbidden(*args, **kwargs):
        pytest.fail("unqualified metadata correction tried to fingerprint native auth or start a process")

    for target, methods in ((router, ("effective", "_call")), (router.sandbox, ("spawn", "spawn_provider"))):
        for method in methods:
            monkeypatch.setattr(target, method, forbidden)
    before = service.record(ref)
    operation = spec.operation + "/metadata-recovery"
    with pytest.raises(SharedProviderUnqualified, match="codex read_only"):
        await router.invoke("implement", {}, ImplementationMetadata, Path(ref.source), ref.run, operation,
                            fresh=True, access=access)
    assert service.record(ref) == before
    for checkpoint in ("candidate-metadata-dispatch/" + digest(operation),
                       "provider-result/" + operation, "invocation/" + operation):
        assert source.store.get(ref.run, checkpoint) is None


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
    if role == "author":
        from auto_agents_2.authoring import author_instructions

        instructions = author_instructions(bound["stage"], access.purpose)
    else:
        from auto_agents_2.prompts import PromptCompiler

        model = "gpt-6.2-sol" if kind == "codex" else "gemini-fixture"
        prompt, _ = PromptCompiler().compile(bound["stage"], context, model=model)
        instructions = prompt.split("</context>", 1)[1]
    assert instructions.count("不得读取、输出或复制登录凭据。") == 1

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
    if kind == "antigravity":
        monkeypatch.setattr(router.config, "resolve", offline_effective)
    else:
        monkeypatch.setattr(router, "_legacy_effective", offline_effective)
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
    _exercise_controller_private_backing(source, runner, case_args, standard, effective, monkeypatch)
    if kind == "codex":
        _exercise_protected_codex_fixture(source, runner, case_args, standard, fixture_executable, work)
        assert result.agy_arguments is None and result.codex_layer["features"]["plugins"] is False
        assert result.codex_layer["permissions"]["aa2-invocation"]["filesystem"][str(work)] == p.mounts[0].permission
        with pytest.raises(AA2Error, match="enabled or unknown plugin"):
            enabled = {**native, "features": {"plugins": True}}
            compile_local(*case_args, **{**standard, "native_settings": enabled,
                "policy": p.model_copy(update={"constraints_hash": digest(enabled)})})
    else:
        import json

        from auto_agents_2.native_ordinary_prepare import codex_fixture_config

        assert result.codex_layer is None
        with pytest.raises(AA2Error, match="original typed compilation"):
            codex_fixture_config(result)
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



def _exercise_controller_private_backing(source, runner, case_args, standard, effective, monkeypatch):
    import json

    from auto_agents_2.native_ordinary_prepare import compile_local
    from auto_agents_2.private_provider_backing import INVOCATION_BACKING, PrivateProviderBacking, invocation_backing_ref
    from auto_agents_2.provider_permissions import ProviderMount, invocation_environment

    router = case_args[0]
    policy = standard["policy"]
    root = source.store.root / "native-private-backing"
    root.mkdir(mode=0o700)
    selected = root / policy.kind
    selected.mkdir(mode=0o700)
    sibling = root / ("codex" if policy.kind == "antigravity" else "antigravity")
    sibling.mkdir(mode=0o700)
    daily = source.project.parent / "synthetic-unapproved-daily"
    daily.mkdir(mode=0o700)
    shaped_state = selected / ".gemini" / "antigravity-cli" if policy.kind == "antigravity" else selected
    shaped_state.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = shaped_state / "dummy-private-file"
    marker.touch(mode=0o600)
    fake = b"strictly synthetic provider state"
    marker.write_bytes(fake)
    scratch = source.store.root / "controller-test-scratch"
    scratch.mkdir(mode=0o700)
    enabled = {**effective, "args": [], "native_profile": ""}
    forbidden = (daily, source.package, source.project / "README.md")
    binding_ref = invocation_backing_ref(policy.authorization_ref, standard["transport_attempt"])

    def observe(root, kind, provider):
        return PrivateProviderBacking.observe(provider=provider, kind=kind, approved_root=root,
            authorization_ref=binding_ref, forbidden=forbidden)

    def projection(path, permission, purpose, *, target=None):
        return ProviderMount(source=str(path), target=str(path if target is None else target),
                             permission=permission, purpose=purpose)

    bound = observe(root, policy.kind, policy.provider)
    cli, tools = invocation_environment({}, path=[Path("/usr/bin")], home=scratch, temporary=scratch,
        native={"CODEX_HOME": str(selected)} if policy.kind == "codex" else None)
    if policy.kind == "antigravity":
        cli["HOME"] = str(selected)
    executable = Path(effective["binary"])
    rows = [*policy.mounts, projection(scratch, "write", "scratch"), projection(executable, "read", "runtime")]
    private_policy = policy.model_copy(update={"cli_environment_hash": digest(cli), "tool_environment_hash": digest(tools),
                                               "mounts": rows})
    ready = {**standard, "policy": private_policy, "private_backing": bound, "forbidden": forbidden,
             "cli_environment": cli, "tool_environment": tools}
    with monkeypatch.context() as isolated:
        def no_legacy_fingerprint(*args, **kwargs):
            pytest.fail("a backed preparation must not discover or fingerprint default native inputs")

        isolated.setattr(router, "effective", no_legacy_fingerprint)
        def resolve_inline(stage, provider, *, isolated_native=False):
            assert isolated_native
            return enabled
        isolated.setattr(router.config, "resolve", resolve_inline)
        prepared = compile_local(*case_args, **ready)
        native_mount, = [row for row in prepared.policy.mounts if row.purpose == "native_private"]
        assert native_mount == projection(selected, "write", "native_private")
        assert prepared.policy.native_identity[INVOCATION_BACKING] and not prepared.codex_fixture_binding
        assert not prepared.agy_preparation and prepared.policy.mounts[0] == policy.mounts[0]
        assert all(not any(Path(path).is_relative_to(p) for p in (daily, sibling))
                   for row in prepared.policy.mounts for path in (row.source, row.target))
        if policy.kind == "codex":
            assert prepared.codex_layer["permissions"]["aa2-invocation"]["filesystem"][str(selected)] == "deny"
            assert prepared.codex_layer["cli_auth_credentials_store"] == "file"
            assert tools["HOME"] != cli["CODEX_HOME"] and "CODEX_HOME" not in tools
        else:
            settings = json.loads(prepared.agy_arguments[-1])
            assert f"read_file({selected})" in settings["permissions"]["deny"]
            assert settings["enableTerminalSandbox"] is True and not settings["allowNonWorkspaceAccess"]
            if policy.role == "read_only":
                assert settings["toolPermission"] == "request-review"  # No separate keyring grant.
            assert tools["HOME"] != cli["HOME"] and prepared.codex_layer is None
        command = runner.provider_command([str(executable)], standard["cwd"], prepared.policy, forbidden=forbidden)
        assert command.count(str(selected)) == 2 and ["--bind", str(selected), str(selected)] == \
            command[command.index(str(selected))-1:command.index(str(selected))+2]
        assert marker.read_bytes() == fake

        proposed = "CODEX_HOME" if policy.kind == "codex" else "HOME"
        malformed_tools = {**tools, "PATH": None}
        with pytest.raises(AA2Error, match="exact provider-only environment"):
            compile_local(*case_args, **{**ready, "tool_environment": malformed_tools,
                "policy": private_policy.model_copy(update={"tool_environment_hash": digest(malformed_tools)})})
        for value in (str(daily), str(sibling), str(standard["cwd"]), str(source.package)):
            changed = {**cli, proposed: value}
            changed_policy = private_policy.model_copy(update={"cli_environment_hash": digest(changed)})
            with pytest.raises(AA2Error, match="exact provider-only environment"):
                compile_local(*case_args, **{**ready, "cli_environment": changed, "policy": changed_policy})
        for extra in ({"DBUS_SESSION_BUS_ADDRESS": "synthetic-unsupported-socket"},
                      {"XDG_CONFIG_HOME": str(daily)}, {"EXAMPLE_AUTH_INPUT": "not-a-real-credential"}):
            changed = cli | extra
            changed_policy = private_policy.model_copy(update={"cli_environment_hash": digest(changed)})
            with pytest.raises(AA2Error, match="one controller-owned binding|exact provider-only environment"):
                compile_local(*case_args, **{**ready, "cli_environment": changed, "policy": changed_policy})
        for mount in (projection(sibling, "read", "runtime"), projection(scratch, "read", "material", target=selected),
                      projection(marker, "read", "native_settings"), projection(daily, "read", "native_private")):
            with pytest.raises(AA2Error, match="exactly one controlled projection"):
                compile_local(*case_args, **{**ready, "policy": private_policy.model_copy(update={"mounts": [*rows, mount]})})
        with pytest.raises(AA2Error, match="invocation-owned state subdirectories"):
            outside = projection(daily, "write", "scratch")
            compile_local(*case_args, **{**ready, "policy": private_policy.model_copy(update={"mounts": [*rows, outside]})})
        wrong_kind = sibling.name
        for wrong in (observe(root, wrong_kind, policy.provider), observe(root, policy.kind, "wrong-provider")):
            with pytest.raises(AA2Error, match="exact approved selection"):
                compile_local(*case_args, **{**ready, "private_backing": wrong})
        with pytest.raises(AA2Error, match="exact approved selection"):
            compile_local(*case_args, **{**ready, "transport_attempt": "different-physical-attempt"})
        with pytest.raises(AA2Error, match="one controller-owned binding"):
            compile_local(*case_args, **{**ready, "private_backing": None, "policy": private_policy.model_copy(update={
                "native_identity": prepared.policy.native_identity})})
        enabled["args"] = ["--unsupported-config-override"]
        with pytest.raises(AA2Error, match="cannot substitute selected native overrides"):
            compile_local(*case_args, **ready)
        enabled["args"] = []
        selected.rename(root / "retired-fake")
        selected.mkdir(mode=0o700)
        with pytest.raises(AA2Error, match="identity changed"):
            compile_local(*case_args, **ready)


def _exercise_protected_codex_fixture(source, runner, case_args, standard, executable, work):
    import json
    from dataclasses import replace
    from uuid import uuid4

    from auto_agents_2.native_executable import ExecutableObservation
    from auto_agents_2.native_ordinary_prepare import codex_fixture_config, codex_fixture_launch, compile_local
    from auto_agents_2.provider_permissions import ProviderMount

    def toml(value):
        if isinstance(value, dict):
            return "{ " + ", ".join(json.dumps(key) + " = " + toml(item)
                                      for key, item in value.items()) + " }"
        if type(value) is list:
            return "[" + ", ".join(map(toml, value)) + "]"
        return json.dumps(value)

    host = executable.with_name("codex-code-mode-host")
    host.write_text("unexecutable test content; never invoke this file\n")
    host.chmod(0o700)
    helper = ExecutableObservation.read(host)
    scratch = source.store.root / "protected-codex-fixture"
    private, output_dir = scratch / "private-home", scratch / "output"
    private.mkdir(parents=True)
    output_dir.mkdir()
    config, schema_file, output = private / "config.toml", scratch / "schema.json", output_dir / "result.json"
    catalog = private / "bundled-model.json"
    # A common string prefix is not a descendant directory.
    sibling = scratch / "private-home-sibling" / "bundled-model.json"
    sibling.parent.mkdir()
    sibling.write_text("separate synthetic protected leaf")
    config.touch()
    catalog_body = json.dumps({"models": [{"slug": standard["policy"].model, "tool_mode": "code_mode_only",
                                          "apply_patch_tool_type": "freeform"}]})
    catalog.write_text(catalog_body)
    schema_file.write_text(json.dumps(strict_schema(case_args[3])))
    def mount(path, permission, purpose):
        return ProviderMount(source=str(path), target=str(path), permission=permission, purpose=purpose)

    env = {"CODEX_HOME": str(private), "PATH": "/fixture-bin"}
    p = standard["policy"]
    native = {**standard["native_settings"], "model_provider": "aa2_fixture", "model_providers": {
        "aa2_fixture": {"name": "AA2 offline fixture", "base_url": "http://127.0.0.1:18881/v1",
                        "wire_api": "responses", "requires_openai_auth": False, "supports_websockets": False,
                        "request_max_retries": 0, "stream_max_retries": 0}}}
    p = p.model_copy(update={"cli_environment_hash": digest(env), "constraints_hash": digest(native),
        "native_identity": {**p.native_identity, "code_mode_host": helper.path, "code_mode_host_sha256": helper.sha256,
                            "fixture_catalog": str(catalog), "fixture_catalog_sha256": digest(catalog_body)},
        "mounts": [*p.mounts, mount(executable, "read", "runtime"), mount(host, "read", "runtime"),
                   mount(private, "write", "native_private"), mount(config, "read", "native_settings"),
                   mount(catalog, "read", "native_settings"), mount(sibling, "read", "native_settings"),
                   mount(output_dir, "write", "output"), mount(schema_file, "read", "material")]})
    selected = {**standard, "native_settings": native, "policy": p, "cli_environment": env}
    prepared = compile_local(*case_args, **selected)
    expected = codex_fixture_config(prepared)
    doc = "".join(json.dumps(key) + " = " + toml(value) + "\n" for key, value in expected.items())
    config.write_text(doc)
    assert prepared.codex_layer["features"]["code_mode_host"] is False
    assert expected["model_catalog_json"] == str(catalog)
    assert expected["features"]["code_mode_host"] == {"enabled": True, "disable_in_process_fallback": True}
    assert expected["features"]["multi_agent_v2"] == {"enabled": False, "disable_native_tools": True}
    fs = expected["permissions"]["aa2-invocation"]["filesystem"]
    legacy_fs = prepared.codex_layer["permissions"]["aa2-invocation"]["filesystem"]
    assert fs[str(work)] == ("write" if p.role == "author" else "read")
    assert fs[str(private)] == fs[str(sibling)] == "deny"
    assert set(legacy_fs) - set(fs) == {str(config), str(catalog)}
    assert legacy_fs[str(config)] == legacy_fs[str(catalog)] == "deny"
    # An intervening writable or readable grant invalidates equivalence;
    # neither a substituted outer private mount nor a partial config may launch.
    unexpected = private / "not-client-private"
    unexpected.write_text("ambiguous protected fixture file")
    for mounts in ([*p.mounts, mount(unexpected, "read", "material")],
                   [row.model_copy(update={"purpose": "scratch"}) if row.target == str(private) else row
                    for row in p.mounts]):
        changed = compile_local(*case_args, **{**selected, "policy": p.model_copy(update={"mounts": mounts})})
        with pytest.raises(AA2Error, match="fully denied native private directory"):
            codex_fixture_config(changed)
    unexpected.unlink()
    call = dict(cwd=work, schema=schema_file, output=output, cli_environment=env,
                logical_owner=prepared.logical_owner, role=p.role, transport_attempt=prepared.transport_attempt)
    launch = codex_fixture_launch(prepared, **call)
    assert launch.argv == (str(executable), "exec", "--skip-git-repo-check", "-C", str(work), "--json",
                           "--output-schema", str(schema_file), "-o", str(output), "-")
    assert launch.config_sha256 == digest(doc)
    outer = runner.provider_command(launch.argv, work, prepared.policy, forbidden=[source.project / "README.md"])
    assert tuple(outer[-len(launch.argv):]) == launch.argv
    for path in (config, catalog, sibling):
        start = outer.index(str(path))
        assert outer[start - 1:start + 2] == ["--ro-bind", str(path), str(path)]
    assert json.loads(catalog.read_text())["models"][0]["slug"] == p.model

    session = str(uuid4())
    resume = codex_fixture_launch(prepared, **call, prior_thread=session, prior_binding=launch.binding)
    assert resume.argv == (*launch.argv[:-1], "resume", session, "-") and resume.binding == launch.binding
    for change in ({"role": "read_only" if p.role == "author" else "author"},
                   {"logical_owner": "other"}, {"transport_attempt": "other"},
                   {"cli_environment": {**env, "CODEX_HOME": str(scratch)}}):
        with pytest.raises(AA2Error, match="owner, role, attempt or private environment changed"):
            codex_fixture_launch(prepared, **{**call, **change})
    with pytest.raises(AA2Error, match="original frozen launch binding"):
        codex_fixture_launch(prepared, **call, prior_thread=session, prior_binding="other")
    with pytest.raises(AA2Error, match="original typed compilation"):
        codex_fixture_launch(replace(prepared, policy=prepared.policy.model_copy(update={"provider": "different"})), **call)
    with pytest.raises(AA2Error, match="exact account-free loopback selection"):
        different = {**native, "model_providers": {"aa2_fixture": {
            **native["model_providers"]["aa2_fixture"], "base_url": "https://example.invalid/v1"}}}
        codex_fixture_config(compile_local(*case_args, **{**selected, "native_settings": different,
            "policy": p.model_copy(update={"constraints_hash": digest(different)})}))
    disallowed = {**native, "features": {**native["features"], "code_mode_host": False}}
    with pytest.raises(AA2Error, match="original typed compilation"):
        codex_fixture_config(compile_local(*case_args, **{**selected, "native_settings": disallowed,
            "policy": p.model_copy(update={"constraints_hash": digest(disallowed)})}))
    for malformed in ("[", doc.replace("aa2-invocation", "unexpected-profile")):
        config.write_text(malformed)
        with pytest.raises(AA2Error, match="projected configuration missing, malformed or changed"):
            codex_fixture_launch(prepared, **call)
    config.write_text(doc)
    for path in (config, catalog):
        backing = path.with_suffix(".temporary-backup")
        path.rename(backing)
        path.symlink_to(backing)
        with pytest.raises(AA2Error, match="linked or changed|free of aliases"):
            codex_fixture_launch(prepared, **call)
        path.unlink()
        backing.rename(path)
    schema_file.write_text("{}")
    with pytest.raises(AA2Error, match="output schema changed"):
        codex_fixture_launch(prepared, **call)
    schema_file.write_text(json.dumps(strict_schema(case_args[3])))
    catalog.write_text(catalog_body.replace("code_mode_only", "direct"))
    with pytest.raises(AA2Error, match="selected Code Mode catalog drifted"):
        codex_fixture_launch(prepared, **call)
    catalog.write_text(catalog_body)
    host.write_text("different test content\n")
    with pytest.raises(AA2Error, match="exact observed Code Mode host"):
        codex_fixture_launch(prepared, **call)
    host.write_text("unexecutable test content; never invoke this file\n")
