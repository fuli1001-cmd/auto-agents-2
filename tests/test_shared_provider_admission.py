"""Normal public admission and preserved refusals for retired native routes."""
import json

import pytest
from typer.testing import CliRunner

from auto_agents_2 import cli
from auto_agents_2.config import ConfigStore, default_config
from auto_agents_2.errors import AA2Error, ConfigurationError
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.provider_admission import SharedProviderUnqualified, select_provider
from auto_agents_2.util import write_json


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "unused-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "unused-native-home"))
    root = tmp_path / "project"
    root.mkdir()
    cfg = ConfigStore(root)
    config = default_config()
    config.providers = {"primary": config.providers["codex"], "secondary": config.providers["antigravity"]}
    for instance in config.providers.values():
        binary = tmp_path / instance.binary
        binary.write_text("#!/bin/sh\nexit 97\n")
        binary.chmod(0o700)
        instance.binary = str(binary)
    config.active_provider = "primary"
    write_json(cfg.path, config.model_dump(mode="json"))
    return root, cfg


@pytest.mark.parametrize("name,kind", [("primary", "codex"), ("secondary", "antigravity")])
async def test_normal_selection_reaches_admission_without_native_inputs(project, monkeypatch, name, kind):
    root, config = project
    workflow = WorkflowEngine(root)
    assert workflow.agent.execution_identity("clarify")

    def forbidden(*args, **kwargs):
        pytest.fail("unqualified provider preparation touched native settings, storage or run state")
    for callback in ("effective", "_native_inputs", "_session_overlay"):
        monkeypatch.setattr(workflow.agent, callback, forbidden)
    def at_local_admission():
        raise AA2Error("reached local admission")

    monkeypatch.setattr(workflow.store, "migrate", at_local_admission)
    monkeypatch.setattr(workflow.store, "admit", forbidden)
    monkeypatch.setattr(workflow.sandbox, "spawn", forbidden)
    before = config.path.read_bytes()
    assert select_provider(config.load(), name).kind == kind
    with pytest.raises(AA2Error, match="reached local admission"):
        await workflow.start(requirements_text="Add a local fixture document.", provider=name)
    assert workflow.store.current() is None and config.path.read_bytes() == before


@pytest.mark.parametrize("legacy", [True, False])
async def test_retired_login_marker_is_inert_and_not_rewritten(project, monkeypatch, legacy):
    root, cfg = project
    before = json.loads(cfg.path.read_bytes())
    before["isolated_provider_login"] = legacy
    write_json(cfg.path, before)
    bytes_before = cfg.path.read_bytes()
    parsed = cfg.load()
    assert parsed.retired_dedicated_login is legacy
    assert "isolated_provider_login" not in parsed.model_dump(mode="json")
    engine = WorkflowEngine(root)
    def at_local_admission():
        raise AA2Error("reached local admission")
    monkeypatch.setattr(engine.store, "migrate", at_local_admission)
    error = ConfigurationError if legacy else AA2Error
    with pytest.raises(error, match="explicit migration" if legacy else "reached local admission"):
        await engine.start(requirements_text="Add a local reading fixture.")
    assert cfg.path.read_bytes() == bytes_before and engine.store.current() is None
    if legacy:
        with pytest.raises(ConfigurationError, match="explicit migration"):
            cfg.activate("secondary")
        assert cfg.path.read_bytes() == bytes_before
        old = engine.store.admit("unused-historical-source", {})
        engine.store.update(old["id"], status="SUCCEEDED")
        assert (await engine.start(run_id=old["id"]))["status"] == "SUCCEEDED"


def test_paused_dedicated_login_resume_stops_before_recovery_reads_or_mutation(project, monkeypatch):
    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.store import Store

    root, cfg = project
    before = cfg.load().model_dump(mode="json")
    before["isolated_provider_login"] = True
    write_json(cfg.path, before)
    config_bytes = cfg.path.read_bytes()
    store = Store(root)
    rid = store.admit("unused-historical-source", {})["id"]
    store.update(rid, status="PAUSED", stage="develop")
    store.checkpoint(rid, "recovery/active", {"historic": "leave untouched"})
    with store.connect() as db:
        snapshot = list(db.iterdump())

    def forbidden(*args, **kwargs):
        pytest.fail("unqualified resume reached native profile resolution or recovery")

    monkeypatch.setattr(ConfigStore, "resolve", forbidden)
    monkeypatch.setattr(ProviderRouter, "effective", forbidden)
    monkeypatch.setattr(Store, "migrate", forbidden)
    monkeypatch.setattr("auto_agents_2.output_limit_runtime.profile_snapshot", forbidden)
    result = CliRunner().invoke(cli.app, ["resume", "--project", str(root), "--run", rid, "--provider", "secondary"])
    assert result.exit_code == 2 and "explicit migration" in result.output
    assert cfg.path.read_bytes() == config_bytes
    with store.connect() as db:
        assert list(db.iterdump()) == snapshot


@pytest.mark.parametrize("command, option", [
    ("run", "--check-login"), ("run", "--login-command-cwd"),
    ("resume", "--check-login"), ("doctor", "--check-login"),
])
def test_old_check_login_switch_is_gone(project, command, option):
    root, cfg = project
    before = cfg.path.read_bytes()
    result = CliRunner().invoke(cli.app, [command, "--project", str(root), option])
    assert result.exit_code == 2 and "No such option" in result.output
    assert cfg.path.read_bytes() == before


def test_doctor_reports_ordinary_aliases_without_discovering_native_login(project, monkeypatch):
    from pathlib import Path

    from test_ordinary_provider_resolution import no_native_io
    from auto_agents_2.providers import ProviderRouter

    root, cfg = project
    WorkflowEngine(root)  # Give the official CLI the initialized fixture store it requires.
    body = cfg.load().model_dump(mode="json")
    body["providers"]["primary"]["profile_map"]["balanced"] = "normal-profile-selector"
    write_json(cfg.path, body)
    before = cfg.path.read_bytes()
    native = Path(body["providers"]["primary"]["environment"]["CODEX_HOME"])
    no_native_io(monkeypatch, native)
    monkeypatch.setattr(cli.ToolchainPreflight, "inspect", lambda *a: {
        "ok": True, "checks": {"sandbox": {"ok": True}, "conda": {"ok": True}},
    })

    def forbidden(*args, **kwargs):
        pytest.fail("The ordinary doctor tried to dispatch or inspect an account")

    monkeypatch.setattr(ProviderRouter, "invoke", forbidden)
    result = CliRunner().invoke(cli.app, ["doctor", "--project", str(root)])
    assert result.exit_code == 0, result.output
    providers = json.loads(result.output)["providers"]
    assert set(providers) == {"primary", "secondary"}
    assert providers["primary"]["kind"] == "codex"
    assert providers["primary"]["native_profile"] == "normal-profile-selector"
    assert providers["secondary"]["kind"] == "antigravity"
    assert all(not ({"environment", "args", "command_path"} & set(row)) for row in providers.values())
    assert cfg.path.read_bytes() == before


async def test_old_runtime_cannot_launch_and_shared_attempt_is_durable(project):
    from pathlib import Path

    from auto_agents_2.errors import PolicyViolation
    from auto_agents_2.provider_admission import reserve_owned_attempt
    from auto_agents_2.sandbox import SandboxRunner
    from auto_agents_2.store import Store

    root, _ = project
    runner = SandboxRunner(root / ".aa2")
    with pytest.raises(PolicyViolation, match="Retired AA2 dedicated"):
        await runner.spawn_provider((), Path(root), {}, None, None, ordinary_codex=object())

    store = Store(root)
    run = store.admit("unused-synthetic-source", {})["id"]
    op = "fixture-proposal"
    policy = {"fixture": "existing-frozen-policy"}
    claim = {"pending": True, "attempt": "fixture-only"}
    store.checkpoints(run, {"skills/policy": policy, "fixture/owner": True})
    owns = lambda get: get("fixture/owner") is True
    reserve_owned_attempt(store, run, op, "secondary", claim, frozen_policy=policy, owns=owns)
    key = "infra/fixture-proposal/secondary"
    assert Store(root, readonly=True).get(run, key) == claim
    with pytest.raises(PolicyViolation, match="occupied"):
        reserve_owned_attempt(store, run, op, "secondary", {"attempt": "other"}, frozen_policy=policy, owns=owns)
    assert Store(root, readonly=True).get(run, key) == claim


@pytest.mark.parametrize("scope_kind", ["first-project", "isolated-review"])
async def test_retired_scope_never_rebinds_or_enters_managed_dispatch(project, monkeypatch, scope_kind):
    from types import SimpleNamespace

    from auto_agents_2 import codex_ordinary_scope, codex_project_scope
    from auto_agents_2.models import ReviewResult

    root, cfg = project
    engine = WorkflowEngine(root)
    router, store = engine.agent, engine.store
    rid = store.admit("retained fixture source", {})["id"]
    scope = (codex_project_scope.project_scope if scope_kind == "first-project"
             else codex_ordinary_scope.ordinary_codex_scope)
    marker = SimpleNamespace(state=store.root, run=rid)

    def forbidden(*args, **kwargs):
        pytest.fail("A retired provider scope selected login metadata, rebound the owner, or dispatched")

    # Even a future qualified ordinary runtime must not accept these scopes.
    monkeypatch.setattr(codex_project_scope, "bind_action", forbidden)
    monkeypatch.setattr(router, "_invoke_access", forbidden)
    monkeypatch.setattr(cfg, "load", forbidden)
    monkeypatch.setattr(engine.config, "load", forbidden)
    monkeypatch.setattr(router, "_native_inputs", forbidden)
    monkeypatch.setattr(router.sandbox, "spawn", forbidden)
    monkeypatch.setattr(router.sandbox, "spawn_provider", forbidden)
    with store.connect() as db:
        before = list(db.iterdump())
    with scope(marker):
        for call in (
            router.invoke("review", {}, ReviewResult, root, rid, "fixture", True),
            router._call({}, "review", {}, ReviewResult, root, rid, "fixture", True),
            router._call_with_materials({}, "review", {}, ReviewResult, root, rid, "fixture", True),
        ):
            with pytest.raises(SharedProviderUnqualified, match="retired AA2 dedicated"):
                await call
    with store.connect() as db:
        assert list(db.iterdump()) == before


async def test_active_historical_incident_cannot_prepare_native_recovery(project, monkeypatch):
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.output_limit_recovery import CALL, KEY

    root, _ = project
    engine = WorkflowEngine(root)
    store, router = engine.store, engine.agent
    run = store.admit("offline historical incident fixture", {})["id"]
    store.checkpoint(run, KEY, {"state": "active"})
    store.update(run, status="RUNNING")

    def forbidden(*args, **kwargs):
        pytest.fail("ordinary activation touched the historical native realm")

    monkeypatch.setattr(router, "ordinary_ticket", forbidden)
    monkeypatch.setattr(router, "_legacy_effective", forbidden)
    monkeypatch.setattr(router, "_native_inputs", forbidden)
    monkeypatch.setattr("auto_agents_2.output_limit_runtime.profile_snapshot", forbidden)
    monkeypatch.setattr("auto_agents_2.output_limit_runtime.ensure_runtime", forbidden)
    monkeypatch.setattr(router.sandbox, "spawn_provider", forbidden)
    monkeypatch.setattr(router.sandbox, "spawn", forbidden)
    before = store.get(run, KEY)
    token = CALL.set(object())
    try:
        with pytest.raises(SharedProviderUnqualified, match="retained native incident owner"):
            await router.invoke("review", {}, ReviewResult, root, run, "fixture/old-incident", True)
        with pytest.raises(SharedProviderUnqualified, match="exact shared ticket"):
            await router._call({}, "review", {}, ReviewResult, root, run, "fixture/old-incident", True)
    finally:
        CALL.reset(token)
    assert store.get(run, KEY) == before
    with store.connect() as db:
        for prefix in ("infra/", "materials/", "provider-result/"):
            assert not store.checkpoint_rows_db(db, run, prefix=prefix)
