"""Exercise the product Codex plan with a real ordinary owner and no real client."""

from dataclasses import asdict, replace
from pathlib import Path

import pytest
from native_qualification_fixture import RESULT, output
from pydantic import ValidationError
from test_codex_local_status import scope as fixture_scope
from test_native_qualification_fixture import (
    require_ordinary_closed,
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
    config = lab.router.config
    cfg = config.load()
    cfg.isolated_provider_login = True
    cfg.providers["codex"].binary = str(scope.program)
    cfg.providers["codex"].environment = {}
    write_json(config.path, cfg.model_dump(mode="json"))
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
    for name in ("spawn", "spawn_provider", "prepare_offline_backed_projection"):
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
        if isinstance(value, list) and value and value[0] == "codex-first-ordinary-review-v1":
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
    _, _, schema_hash, layer, argv = commitments[0]
    assert schema_hash == digest(schema_file.read_bytes())
    assert argv == [str(scope.program), "exec", "--skip-git-repo-check", "-C", str(work), "--json",
                    "--output-schema", str(schema_file), "-o", str(out / "result.json"), "-"]
    assert layer["model_provider"] == "openai" and layer["forced_login_method"] == "chatgpt"
    assert layer["cli_auth_credentials_store"] == "file" and layer["approval_policy"] == "never"
    assert layer["model"] == kwargs["policy"].model and layer["model_reasoning_effort"] == kwargs["policy"].effort
    assert layer["default_permissions"] == "aa2-invocation"
    profile = layer["permissions"]["aa2-invocation"]
    assert profile["network"] == {"enabled": False}
    assert all(profile["filesystem"][str(path)] == "deny" for path in (scope.private, out))
    assert profile["filesystem"][str(work)] == "read" and not layer.get("mcp_servers")
    assert "CODEX_HOME" not in layer["shell_environment_policy"]["set"]
    assert scope.leaf.stat() == leaf_metadata
    assert lab.store.get(lab.run, key) == {"state": "reserved", "binding": reserved}
    assert service.verify_seal(case.access.candidate, case.access.input_seal) == before
    assert not list(out.iterdir()) and not list((lab.store.root / "processes").glob("*.json"))
    with pytest.raises(ValidationError):
        CapabilityReceipt.model_validate(asdict(result))
    await require_ordinary_closed(lab, case)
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
    write_json(config.path, cfg.model_dump(mode="json"))
    with pytest.raises(ConfigurationError, match="exact executable and inline profile"):
        preparation.prepare_codex_review(*args, **inputs)
    cfg.providers["codex"].environment = {}
    write_json(config.path, cfg.model_dump(mode="json"))

    lab.store.checkpoint(lab.run, f"infra/{case.operation}/codex", {"failures": 1})
    with pytest.raises(PolicyViolation, match="does not retry or resume"):
        preparation.prepare_codex_review(*args, **inputs)
    assert lab.store.get(lab.run, key) == {"state": "reserved", "binding": reserved}
    await require_ordinary_closed(lab, case)
