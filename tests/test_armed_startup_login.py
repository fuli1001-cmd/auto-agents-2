import pytest
from typer.testing import CliRunner

from auto_agents_2 import cli
from auto_agents_2.config import ConfigStore
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import AA2Error, BusyProject
from auto_agents_2.provider_login_readiness import ArmedStartupLogin, LoginState
from auto_agents_2.store import Store
from auto_agents_2.util import file_lock


def no_side_effects(*args, **kwargs):
    raise AssertionError("Unready isolated preflight reached a work side effect")


@pytest.fixture
def startup(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    project = tmp_path / "project"
    cfg = ConfigStore(project)
    cfg.initialize()
    store = Store(project)

    async def render(store, stop, *args):
        await stop.wait()

    monkeypatch.setattr(cli, "render", render)
    monkeypatch.setattr(ConfigStore, "resolve", no_side_effects)
    return project, cfg, store


def snapshot(cfg, store):
    with store.connect() as db:
        state = tuple(db.iterdump())
    return cfg.path.read_bytes(), state


def arm(startup, monkeypatch, *, provider, observe, revision=None):
    project, cfg, store = startup
    sel = cfg.load()
    kind = sel.providers[provider].kind
    binding = ArmedStartupLogin(provider, kind, sel.config_revision if revision is None else revision, observe)
    real_engine = WorkflowEngine
    monkeypatch.setattr(cli, "WorkflowEngine", lambda *a, **kw: real_engine(*a, **kw, startup_login=binding))


@pytest.mark.parametrize(("entry", "provider", "state", "message"), [
    ("run", "antigravity", LoginState.ABSENT, "经验证的独立终端登录指引"),
    ("resume", "codex", LoginState.ABSENT, "经验证的独立终端登录指引"),
    ("resume", "codex", LoginState.PRESENT_UNVALIDATED, "未验证登录或网络"),
    ("resume", "codex", LoginState.UNAVAILABLE, "暂不可用"),
    ("resume", "codex", LoginState.UNKNOWN, "无法安全确认"),
    ("resume", "codex", "verified", "无法安全确认"),
])
def test_entrypoint_blocks_before_state_or_provider_changes(startup, monkeypatch, entry, provider, state, message):
    project, cfg, store = startup
    if entry == "resume":
        run = store.admit("synthetic requirement", {})["id"]
        store.update(run, status="PAUSED", pause_reason="fixture paused")
        store.checkpoint(run, "fixture/retained", {"saved": True})
        source = ["--run", run]
    else:
        source = ["--requirements", "unused-unread-source.txt", "--provider", provider]
    calls = []

    def observe():
        with pytest.raises(BusyProject):
            with file_lock(store.root / "controller.lock", blocking=False):
                pass
        calls.append(provider)
        return state

    arm(startup, monkeypatch, provider=provider, observe=observe)
    before = snapshot(cfg, store)
    monkeypatch.setattr(Store, "migrate", no_side_effects)
    monkeypatch.setattr(ConfigStore, "activate", no_side_effects)
    result = CliRunner().invoke(cli.app, [entry, "--project", str(project), *source])
    assert result.exit_code == 2, result.output
    assert "PROVIDER_LOGIN_NOT_READY" in result.output and message in result.output
    if state is not LoginState.ABSENT:
        assert "独立终端登录指引" not in result.output
    assert calls == [provider] and snapshot(cfg, store) == before


def test_explicit_unbound_provider_and_stale_selection_never_probe(startup, monkeypatch):
    project, cfg, store = startup
    run = store.admit("synthetic requirement", {})["id"]
    before = snapshot(cfg, store)
    calls = []
    def should_not_observe():
        calls.append("unexpected")
        return LoginState.UNKNOWN
    arm(startup, monkeypatch, provider="codex", observe=should_not_observe)
    args = ["resume", "--project", str(project), "--run", run]
    wrong = CliRunner().invoke(cli.app, [*args, "--provider", "antigravity"])
    arm(startup, monkeypatch, provider="codex", revision=cfg.load().config_revision + 1, observe=should_not_observe)
    stale = CliRunner().invoke(cli.app, args)
    assert all(r.exit_code == 2 and "无法安全确认" in r.output for r in (wrong, stale))
    assert "AGY" in wrong.output and "Codex" in stale.output and not calls
    assert snapshot(cfg, store) == before


def test_native_error_is_unknown_without_echoing_private_text(startup, monkeypatch):
    project, cfg, store = startup
    run = store.admit("synthetic requirement", {})["id"]
    before = snapshot(cfg, store)
    def observe():
        raise OSError("sensitive-diagnostic-fixture-marker")
    arm(startup, monkeypatch, provider="codex", observe=observe)
    result = CliRunner().invoke(cli.app, ["resume", "--project", str(project), "--run", run])
    assert result.exit_code == 2 and "无法安全确认" in result.output
    assert "sensitive-diagnostic-fixture-marker" not in result.output
    assert snapshot(cfg, store) == before


def test_verified_fake_proof_reaches_migration_only_after_observation(startup, monkeypatch):
    project, cfg, store = startup
    run = store.admit("synthetic requirement", {})["id"]
    trace = []

    def observe():
        trace.append("readiness")
        return LoginState.VERIFIED

    def stop_at_migrate(self):
        trace.append("migrate")
        raise AA2Error("fixture stopped before work")

    arm(startup, monkeypatch, provider="codex", observe=observe)
    monkeypatch.setattr(Store, "migrate", stop_at_migrate)
    result = CliRunner().invoke(cli.app, ["resume", "--project", str(project), "--run", run])
    assert result.exit_code == 2 and "fixture stopped before work" in result.output
    assert trace == ["readiness", "migrate"]


def test_completed_resume_needs_no_login_preflight(startup, monkeypatch):
    project, cfg, store = startup
    run = store.admit("synthetic requirement", {})["id"]
    store.update(run, status="SUCCEEDED")
    before = snapshot(cfg, store)
    arm(startup, monkeypatch, provider="codex", observe=no_side_effects)
    monkeypatch.setattr(Store, "migrate", no_side_effects)
    result = CliRunner().invoke(cli.app, ["resume", "--project", str(project), "--run", run])
    assert result.exit_code == 0, result.output
    assert snapshot(cfg, store) == before


def test_busy_attach_cannot_probe_or_switch_armed_provider(startup, monkeypatch):
    project, cfg, store = startup
    run = store.admit("synthetic requirement", {})["id"]
    arm(startup, monkeypatch, provider="antigravity", observe=no_side_effects)
    before = snapshot(cfg, store)
    monkeypatch.setattr(ConfigStore, "activate", no_side_effects)
    with file_lock(store.root / "controller.lock", blocking=False):
        result = CliRunner().invoke(cli.app, ["resume", "--project", str(project), "--run", run,
                                            "--provider", "antigravity"])
    assert result.exit_code == 2 and "未切换" in result.output
    assert snapshot(cfg, store) == before


def test_configuration_drift_during_ready_observation_fails_before_work(startup, monkeypatch):
    project, cfg, store = startup
    run = store.admit("synthetic requirement", {})["id"]
    _, saved_state = snapshot(cfg, store)

    def observe():
        cfg.activate("antigravity")  # Controlled simulation of an independent configuration writer.
        return LoginState.VERIFIED

    arm(startup, monkeypatch, provider="codex", observe=observe)
    monkeypatch.setattr(Store, "migrate", no_side_effects)
    result = CliRunner().invoke(cli.app, ["resume", "--project", str(project), "--run", run])
    assert result.exit_code == 2 and "配置已变化" in result.output
    assert cfg.load().active_provider == "antigravity" and snapshot(cfg, store)[1] == saved_state


async def test_paused_attach_noop_does_not_probe_armed_provider(startup, monkeypatch):
    project, cfg, store = startup
    run = store.admit("synthetic requirement", {})["id"]
    store.update(run, status="PAUSED", pause_reason="fixture pause")
    stored = snapshot(cfg, store)
    binding = ArmedStartupLogin("codex", "codex", cfg.load().config_revision, no_side_effects)
    engine = WorkflowEngine(project, startup_login=binding)
    monkeypatch.setattr(Store, "migrate", no_side_effects)
    result = await engine.start(run_id=run, allow_resume=False)
    assert result["status"] == "PAUSED" and snapshot(cfg, store) == stored
