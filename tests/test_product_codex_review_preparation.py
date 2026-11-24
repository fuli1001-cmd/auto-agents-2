"""Exercise the product Codex plan with a real ordinary owner and no real client."""

import os
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from native_qualification_fixture import RESULT, output
from pydantic import ValidationError
from test_codex_local_status import scope as fixture_scope
from test_native_qualification_fixture import (
    reserve_author,
    reserve_review,
    setup_lab,
)
from test_provider_permissions import policy as make_policy
from test_skill_policy import source as fixture_source

from auto_agents_2 import native_ordinary_prepare as preparation
from auto_agents_2.errors import ConfigurationError, PolicyViolation
from auto_agents_2.models import strict_schema
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.native_ordinary_owner import ordinary_owner
from auto_agents_2.private_provider_backing import PrivateProviderBacking, invocation_backing_ref
from auto_agents_2.provider_permissions import CapabilityReceipt, ProviderMount, invocation_environment
from auto_agents_2.util import digest, write_json

source = fixture_source
scope = fixture_scope


@pytest.fixture
async def review(source, scope, monkeypatch):
    service, spec, lab = setup_lab(source, "codex")
    spec, author = await reserve_author(lab, service, spec, source.base, "first")
    (Path(author.access.candidate.source) / RESULT).write_bytes(output("codex", "first"))
    case = reserve_review(lab, service, spec, author, {
        "binding": {"attempt": service.record(author.access.candidate)["writer"]["attempt"]},
        "supervisor": "synthetic-source-only-no-author-process",
    })
    reserved = lab.reserve(case)
    key, owner, _ = lab._binding(case)
    scope.private.parent.chmod(0o700)
    scope.bwrap = scope.program.parents[1] / 'codex-resources/bwrap'
    scope.code_host = scope.program.with_name('codex-code-mode-host')
    for path in (scope.bwrap, scope.code_host):
        path.parent.mkdir(exist_ok=True)
        path.write_text('inert synthetic package companion, never executable by tests')
        path.chmod(0o700)
    config = lab.router.config
    cfg = config.load()
    cfg.providers["codex"].binary = str(scope.program)
    cfg.providers["codex"].environment = {}
    write_json(config.path, cfg.model_dump(mode="json") | {"isolated_provider_login": True})
    work = Path(case.access.candidate.source)
    assert owner == ordinary_owner(lab.router, case.stage, case.context, case.schema, work, lab.run,
                                  case.operation, True, case.access, owner["policy"])
    selected = config.resolve(case.stage, "codex", isolated_native=True)
    exe = ExecutableObservation.read(scope.program)
    physical = digest(["synthetic-first-review", reserved])
    attempt = lab.store.root / "attempts" / lab.run / physical
    out, scratch = attempt / "out", attempt / "scratch"
    out.mkdir(parents=True, mode=0o700)
    scratch.mkdir(mode=0o700)
    schema_file = attempt / "schema.json"
    write_json(schema_file, strict_schema(case.schema))

    def mount(path, permission, purpose):
        return ProviderMount(source=str(path), target=str(path), permission=permission, purpose=purpose)

    cli, tools = invocation_environment({}, path=[Path("/usr/bin")], home=scratch, temporary=scratch,
                                        native={"CODEX_HOME": str(scope.private)})
    native = {"approval_policy": "never", "features": {"plugins": False}}
    policy = make_policy(**{name: owner[name] for name in (
        "stage", "run", "operation", "role", "attempt", "provider", "kind")}, version=2, purpose=case.access.purpose,
        access_hash=owner["access"], authorization_ref=digest(owner), model=selected["model"], effort=selected["effort"],
        base_config=selected["fingerprint"], native_identity={"executable": exe.path, "executable_sha256": exe.sha256},
        mounts=[mount(work, "read", "source"), mount(schema_file, "read", "material"),
                mount(out, "write", "output"), mount(scratch, "write", "scratch"),
                mount(scope.program, "read", "runtime")], cli_environment_hash=digest(cli),
        tool_environment_hash=digest(tools), constraints_hash=digest(native))
    backing = PrivateProviderBacking.observe(provider="codex", kind="codex", approved_root=scope.private.parent,
        authorization_ref=invocation_backing_ref(digest(owner), physical), forbidden=(source.project,))

    def forbidden(*args, **kwargs):
        pytest.fail("readiness/legacy/provider process or inherited native profile reached")

    monkeypatch.setenv("CODEX_HOME", str(source.project / "unselected-daily-home"))
    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", forbidden)
    monkeypatch.setattr("auto_agents_2.codex_local_status.codex_local_session_recognized", forbidden)
    monkeypatch.setattr("auto_agents_2.codex_local_status.spawn_managed", forbidden)
    monkeypatch.setattr("auto_agents_2.managed_process.spawn_managed", forbidden)
    for name in ("spawn", "spawn_provider"):
        monkeypatch.setattr(lab.runner, name, forbidden)
    monkeypatch.setattr(lab.router, "_call", forbidden)

    kwargs = dict(access=case.access, policy=policy, transport_attempt=physical, native_settings=native,
                  cli_environment=cli, tool_environment=tools, private_backing=backing,
                  controller_state=scope.state, forbidden=(source.project / ".git", source.project / "README.md"))
    return lab, service, case, key, reserved, scope, schema_file, out, kwargs


async def test_product_codex_review_plan_is_bound_but_cannot_dispatch(review, monkeypatch):
    lab, service, case, key, reserved, scope, schema_file, out, kwargs = review
    work = Path(case.access.candidate.source)
    before = service.verify_seal(case.access.candidate, case.access.input_seal)
    leaf_metadata = scope.leaf.stat()
    commitments = []
    native_file_reads = []
    read = preparation.native_input_bytes

    def capture(value):
        if isinstance(value, list) and value and value[0] == "codex-first-ordinary-review-v2":
            commitments.append(value)
        return digest(value)

    def schema_read(path):
        assert path == schema_file
        native_file_reads.append(path)
        return read(path)

    monkeypatch.setattr(preparation, "digest", capture)
    monkeypatch.setattr(preparation, "native_input_bytes", schema_read)
    args = lab.router, case.context, case.schema, work, lab.run, case.operation
    result = preparation.prepare_codex_review(*args, **kwargs)
    assert preparation.prepare_codex_review(*args, **kwargs) == result
    assert asdict(result) == {"binding": digest(commitments[0]), "status": "not_dispatched",
                              "reason": "codex_readonly_transport_unavailable"}
    assert commitments[0] == commitments[1] and native_file_reads and not hasattr(result, "argv")
    _, _, schema_hash, layer, argv, runtime, kernel = commitments[0]
    assert schema_hash == digest(schema_file.read_bytes())
    assert argv == [str(scope.program), "exec", "--skip-git-repo-check", "-C", str(work), "--json",
                    "--output-schema", str(schema_file), "-o", str(out / "result.json"), "-"]
    assert layer["model_provider"] == "openai" and layer["forced_login_method"] == "chatgpt"
    assert layer["cli_auth_credentials_store"] == "file" and layer["approval_policy"] == "never"
    assert layer["model"] == kwargs["policy"].model and layer["model_reasoning_effort"] == kwargs["policy"].effort
    assert layer["default_permissions"] == "aa2-invocation"
    assert layer["features"]["code_mode"] is False and "code_mode_only" not in layer["features"]
    assert layer["features"]["code_mode_host"] == {"enabled": True, "disable_in_process_fallback": True}
    assert layer["features"]["multi_agent_v2"] == {"enabled": False, "disable_native_tools": True}
    assert layer["agents"] == {"enabled": False}
    assert kernel.count("--unshare-net") == 1 and "--share-net" not in kernel
    assert kernel[-len(argv):] == argv
    for path, row in zip((scope.bwrap, scope.code_host), runtime, strict=True):
        image = ExecutableObservation.read(path)
        assert row == [image.path, image.sha256, image.identity]
        location = kernel.index(str(path))
        assert kernel[location-1:location+2] == ["--ro-bind", str(path), str(path)]
        assert kernel.count(str(path)) == 2
    registry = f"/tmp/codex-bwrap-synthetic-mount-targets-{os.geteuid()}"
    remount = kernel.index("--remount-ro")
    assert kernel[remount-4:remount+2] == ["--perms", "0700", "--tmpfs", registry, "--remount-ro", "/"]
    assert kernel.count(registry) == 1 and "/tmp" not in kernel
    profile = layer["permissions"]["aa2-invocation"]
    assert profile["network"] == {"enabled": False}
    assert all(profile["filesystem"][str(path)] == "deny" for path in (scope.private, out))
    assert profile["filesystem"][str(work)] == "read" and not layer.get("mcp_servers")
    assert "CODEX_HOME" not in layer["shell_environment_policy"]["set"]
    assert profile["filesystem"][str(scope.bwrap)] == profile["filesystem"][str(scope.code_host)] == "read"
    assert registry not in profile["filesystem"]
    scope.code_host.write_text("safe owner update to the selected synthetic helper")
    assert preparation.prepare_codex_review(*args, **kwargs).binding != result.binding
    assert scope.leaf.stat() == leaf_metadata
    assert lab.store.get(lab.run, key) == {"state": "reserved", "binding": reserved}
    assert service.verify_seal(case.access.candidate, case.access.input_seal) == before
    assert not list(out.iterdir()) and not list((lab.store.root / "processes").glob("*.json"))
    with pytest.raises(ValidationError):
        CapabilityReceipt.model_validate(asdict(result))
    with pytest.raises(ConfigurationError, match="explicit migration"):
        await lab.router.invoke(case.stage, case.context, case.schema, work, lab.run,
                                case.operation, fresh=True, access=case.access)
    with lab.store.connect() as db:
        for prefix in ("provider-result/", "infra/", "invocation/"):
            assert not lab.store.checkpoint_rows_db(db, lab.run, prefix=prefix)


async def test_product_codex_review_plan_refuses_wrong_owner_route_backing_or_io_before_recipe(review, monkeypatch):
    lab, _, case, key, reserved, scope, schema_file, out, inputs = review
    work = Path(case.access.candidate.source)
    args = lab.router, case.context, case.schema, work, lab.run, case.operation

    def no_recipe(*args, **kwargs):
        pytest.fail("invalid request reached Codex command planning")

    monkeypatch.setattr(preparation, "_codex_exec_args", no_recipe)
    for change, match in (
        ({"operation": "ignored"}, "independent verification consumer"),
        ({"transport_attempt": "../not-owned"}, "first ordinary isolated reviewer"),
        ({"private_backing": replace(inputs["private_backing"], authorization_ref="other")}, "approved selection"),
        ({"native_settings": {**inputs["native_settings"], "model_provider": "aa2_fixture"}}, "overrides"),
        ({"native_settings": {**inputs["native_settings"], "forced_login_method": "api"}}, "overrides"),
        ({"native_settings": {**inputs["native_settings"], "mcp_servers": {"unsafe": {}}}}, "overrides"),
        ({"policy": inputs["policy"].model_copy(update={"tools": ["shell"]})}, "first ordinary isolated reviewer"),
        ({"cli_environment": {**inputs["cli_environment"], "OPENAI_BASE_URL": "https://invalid.test"}}, "provider-only environment"),
        ({"policy": inputs["policy"].model_copy(update={"mounts": [
            row.model_copy(update={"source": str(schema_file)}) if row.purpose == "runtime" else row
            for row in inputs["policy"].mounts]})}, "trusted executable projection"),
    ):
        call_args = (*args[:-1], change["operation"]) if "operation" in change else args
        options = {**inputs, **{name: value for name, value in change.items() if name != "operation"}}
        with pytest.raises(PolicyViolation, match=match):
            preparation.prepare_codex_review(*call_args, **options)

    raw = schema_file.read_bytes()
    write_json(schema_file, {"type": "string"})
    with pytest.raises(PolicyViolation, match="unchanged schema"):
        preparation.prepare_codex_review(*args, **inputs)
    schema_file.write_bytes(raw)
    existing = out / "result.json"
    existing.write_text("synthetic existing result")
    with pytest.raises(PolicyViolation, match="empty output slot"):
        preparation.prepare_codex_review(*args, **inputs)
    existing.unlink()

    scope.leaf.chmod(0o644)
    with pytest.raises(PolicyViolation, match="dedicated file metadata"):
        preparation.prepare_codex_review(*args, **inputs)
    scope.leaf.chmod(0o600)
    scope.program.chmod(0o722)
    with pytest.raises(PolicyViolation, match="trusted selected executable"):
        preparation.prepare_codex_review(*args, **inputs)
    scope.program.chmod(0o700)

    config = lab.router.config
    cfg = config.load()
    cfg.providers["codex"].environment = {"OPENAI_API_KEY": "SYNTHETIC_DO_NOT_USE"}
    write_json(config.path, cfg.model_dump(mode="json") | {"isolated_provider_login": True})
    with pytest.raises(ConfigurationError, match="exact executable and inline profile"):
        preparation.prepare_codex_review(*args, **inputs)
    cfg.providers["codex"].environment = {}
    write_json(config.path, cfg.model_dump(mode="json") | {"isolated_provider_login": True})

    lab.store.checkpoint(lab.run, f"infra/{case.operation}/codex", {"failures": 1})
    with pytest.raises(PolicyViolation, match="does not retry or resume"):
        preparation.prepare_codex_review(*args, **inputs)
    assert lab.store.get(lab.run, key) == {"state": "reserved", "binding": reserved}
    with pytest.raises(ConfigurationError, match="explicit migration"):
        await lab.router.invoke(case.stage, case.context, case.schema, work, lab.run,
                                case.operation, fresh=True, access=case.access)


@pytest.mark.parametrize("drift", ["absent_bwrap", "alias_host", "linked_host", "privileged_host", "helper_changed",
                                  "helper_changed_in_projection", "package_tree", "inner_bwrap", "registry",
                                  "tmp_parent", "registry_symlink"])
async def test_product_codex_review_rejects_runtime_drift_and_broader_projections(review, monkeypatch, drift):
    lab, _, case, key, reservation, scope, schema_file, _, inputs = review
    work = Path(case.access.candidate.source)
    args = lab.router, case.context, case.schema, work, lab.run, case.operation
    call = dict(inputs)
    policy = call["policy"]
    expected = "protected bundled"
    if drift == "absent_bwrap":
        scope.bwrap.unlink()
    elif drift == "alias_host":
        other = scope.code_host.rename(scope.code_host.with_suffix(".real"))
        scope.code_host.symlink_to(other)
    elif drift == "linked_host":
        os.link(scope.code_host, scope.code_host.with_suffix(".also"))
    elif drift == "privileged_host":
        scope.code_host.chmod(0o4700)
    elif drift == "helper_changed":
        compile_local = preparation.compile_local

        def change_during_compile(*args, **kwargs):
            result = compile_local(*args, **kwargs)
            scope.bwrap.write_text("different bytes while compiling")
            return result

        monkeypatch.setattr(preparation, "compile_local", change_during_compile)
        expected = "runtime changed during preparation"
    elif drift == "helper_changed_in_projection":
        projection = lab.runner.prepare_offline_backed_projection

        def change_during_projection(*args, **kwargs):
            result = projection(*args, **kwargs)
            scope.code_host.write_text("different bytes while sealing the no-network scaffold")
            return result

        monkeypatch.setattr(lab.runner, "prepare_offline_backed_projection", change_during_projection)
        expected = "runtime changed during preparation"
    elif drift == "package_tree":
        parent = str(scope.program.parents[1])
        broad = ProviderMount(source=parent, target=parent, permission="read", purpose="runtime")
        call["policy"] = policy.model_copy(update={
            "mounts": [broad if row.target == str(scope.program) else row for row in policy.mounts]})
        expected = "exact trusted executable projection"
    else:
        registry = f"/tmp/codex-bwrap-synthetic-mount-targets-{os.geteuid()}"
        dest = {"inner_bwrap": "/usr/bin/bwrap", "registry": registry, "tmp_parent": "/tmp",
                "registry_symlink": registry}[drift]
        if drift == "registry_symlink":
            call["policy"] = policy.model_copy(update={"runtime_links": {dest: str(scope.program.parent)}})
        else:
            extra = ProviderMount(source=str(schema_file), target=dest, permission="read", purpose="runtime")
            call["policy"] = policy.model_copy(update={"mounts": [*policy.mounts, extra]})
        # The fixture's approved backing is itself under /tmp, so the
        # broader parent is rejected by the existing backing guard first.
        expected = ("exactly one controlled projection" if drift == "tmp_parent"
                    else "overlaps a caller-projected input")
    with pytest.raises(PolicyViolation, match=expected):
        preparation.prepare_codex_review(*args, **call)
    assert lab.store.get(lab.run, key) == {"state": "reserved", "binding": reservation}
    assert not list((lab.store.root / "processes").glob("*.json"))
