import pytest
from typer.testing import CliRunner

from auto_agents_2 import cli
from auto_agents_2.config import ConfigStore
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import AA2Error, BusyProject
from auto_agents_2.provider_login_readiness import ArmedStartupLogin, LoginState
from auto_agents_2.store import Store
from auto_agents_2.util import file_lock, write_json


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

def enable_configured_isolation(cfg):
    selected = cfg.load()
    assert "isolated_provider_login" not in selected.model_dump()
    selected.isolated_provider_login = True
    write_json(cfg.path, selected.model_dump(mode="json"))
    assert cfg.load().isolated_provider_login


def empty_configured_codex_root(tmp_path):
    state = tmp_path / "aa2-controller-private"
    state.mkdir(mode=0o700)
    root = state / "native-private-backing"
    root.mkdir(mode=0o700)
    codex = root / "codex"
    codex.mkdir(mode=0o700)
    return state, codex


@pytest.mark.parametrize(("entry", "explicit", "file_state", "message"), [
    ("run", None, "absent", "经验证的独立终端登录指引"),
    ("resume", None, "present", "未验证登录或网络"),
    ("resume", "antigravity", "present", "暂不可用"),
    ("resume", None, "symlink", "无法安全确认"),
    ("run", None, "unbound", "无法安全确认"),
])
def test_configured_preflight_real_cli_blocks_before_mutation(startup, tmp_path, monkeypatch,
                                                            entry, explicit, file_state, message):
    from pathlib import Path
    from auto_agents_2 import provider_login_readiness as readiness
    from auto_agents_2.providers import ProviderRouter

    project, cfg, store = startup
    enable_configured_isolation(cfg)
    state, selected = empty_configured_codex_root(tmp_path)
    leaf = selected / "auth.json"
    if file_state == "present":
        leaf.write_text("synthetic-readiness-content-never-read")
        leaf.chmod(0o600)
    elif file_state == "symlink":
        decoy = tmp_path / "synthetic-unselected"
        decoy.write_text("synthetic-readiness-content-never-read")
        leaf.symlink_to(decoy)
    elif file_state == "unbound":
        selected.rmdir()
    agy_state = tmp_path / "selected-owner/.local/state/aa2-controller-private"
    agy_state.mkdir(parents=True, mode=0o700)
    calls = []

    def state_for_current_provider_only():
        with pytest.raises(BusyProject):
            with file_lock(store.root / "controller.lock", blocking=False):
                pass
        calls.append("agy-authority-only" if explicit == "antigravity" else "selected")
        return agy_state if explicit == "antigravity" else state

    monkeypatch.setattr(readiness, "_installed_controller_state", state_for_current_provider_only)
    real_open = Path.open

    def refuse_bytes(path, *args, **kwargs):
        if path == leaf:
            pytest.fail("readiness must not open an auth file")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_bytes)
    monkeypatch.setattr(Store, "migrate", no_side_effects)
    monkeypatch.setattr(ConfigStore, "activate", no_side_effects)
    monkeypatch.setattr(ProviderRouter, "invoke", no_side_effects)
    args = [entry, "--project", str(project)]
    if entry == "resume":
        rid = store.admit("retained-synthetic-source", {})["id"]
        store.update(rid, status="PAUSED", pause_reason="fixture paused")
        store.checkpoint(rid, "fixture/kept", {"retained": True})
        args += ["--run", rid]
    else:
        args += ["--requirements", "unread-synthetic-requirements"]
    if explicit:
        args += ["--provider", explicit]
    before = snapshot(cfg, store)
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 2 and "PROVIDER_LOGIN_NOT_READY" in result.output, result.output
    reflowed = result.output.replace("\n", "")
    assert message in reflowed and "未尝试其他 provider" in reflowed
    assert ("AGY" if explicit else "Codex") in result.output
    assert str(selected) not in result.output and "synthetic-readiness-content" not in result.output
    assert calls == (["agy-authority-only"] if explicit else ["selected"]) and snapshot(cfg, store) == before


def test_configured_check_only_and_owner_handoff_agree_on_exact_store(startup, tmp_path, monkeypatch):
    import tempfile
    from pathlib import Path
    from auto_agents_2 import provider_login_readiness as readiness
    from auto_agents_2.native_executable import ExecutableObservation

    project, cfg, store = startup
    enable_configured_isolation(cfg)
    state, selected = empty_configured_codex_root(tmp_path)
    monkeypatch.setattr(readiness, "_installed_controller_state", lambda: state)
    binary = tmp_path / "negative-executable-stand-in"
    binary.write_text("synthetic file; cannot run")
    binary.chmod(0o700)
    cfg_snapshot = cfg.load()
    cfg_snapshot.providers["codex"].binary = str(binary)
    write_json(cfg.path, cfg_snapshot.model_dump(mode="json"))
    exe = ExecutableObservation.read(binary)
    before = snapshot(cfg, store)
    result = CliRunner().invoke(cli.app, ["run", "--project", str(project), "--check-login"])
    assert result.exit_code == 0 and "未发现专用登录记录" in result.output
    monkeypatch.setattr(cli, "Store", no_side_effects)
    monkeypatch.setattr(cli, "WorkflowEngine", no_side_effects)
    with tempfile.TemporaryDirectory(prefix="aa2-configured-codex-fake-", dir="/tmp") as name:
        commands = readiness.prepare_configured_codex_enrollment(cfg_snapshot, None, project_state=store.root,
                                                               executable=exe, cwd=Path(name))
        assert f"CODEX_HOME={selected}" in commands["sign_in"]
        assert "exec /usr/bin/env -i " in commands["sign_in"] and f"{binary} login -c" in commands["sign_in"]
        assert 'cli_auth_credentials_store="file"' in commands["sign_in"]
        assert commands["device_sign_in"].endswith("--device-auth)") and commands["check_local_status"].endswith("status)")
        assert not list(selected.iterdir()) and not list(Path(name).iterdir())
    assert snapshot(cfg, store) == before


def test_configured_busy_and_completed_paths_do_not_probe_or_switch(startup, monkeypatch):
    from auto_agents_2 import provider_login_readiness as readiness

    project, cfg, store = startup
    enable_configured_isolation(cfg)
    rid = store.admit("synthetic", {})["id"]
    args = ["resume", "--project", str(project), "--run", rid, "--provider", "antigravity"]
    monkeypatch.setattr(readiness, "_installed_controller_state", no_side_effects)
    monkeypatch.setattr(ConfigStore, "activate", no_side_effects)
    before = snapshot(cfg, store)
    with file_lock(store.root / "controller.lock", blocking=False):
        res = CliRunner().invoke(cli.app, args)
    assert res.exit_code == 2 and "未切换" in res.output and snapshot(cfg, store) == before
    store.update(rid, status="SUCCEEDED")
    before = snapshot(cfg, store)
    res = CliRunner().invoke(cli.app, args)
    assert res.exit_code == 0 and snapshot(cfg, store) == before

@pytest.mark.parametrize("entry", ["run", "resume", "check"])
def test_native_local_status_enriches_only_selected_cli_and_never_grants_ready(startup, tmp_path, monkeypatch, entry):
    from auto_agents_2 import codex_local_status as native_status
    from auto_agents_2 import provider_login_readiness as readiness

    project, cfg, store = startup
    enable_configured_isolation(cfg)
    state, selected = empty_configured_codex_root(tmp_path)
    leaf = selected / "auth.json"
    leaf.write_text("strictly synthetic marker, never read")
    leaf.chmod(0o600)
    monkeypatch.setattr(readiness, "_installed_controller_state", lambda: state)
    calls = []

    async def recognize(controller, private, binary, project_state):
        assert (controller, private, binary, project_state) == (state, selected, "codex", store.root)
        if entry != "check":
            with pytest.raises(BusyProject):
                with file_lock(store.root / "controller.lock", blocking=False):
                    pass
        calls.append(True)
        return True

    monkeypatch.setattr(native_status, "codex_local_session_recognized", recognize)
    monkeypatch.setattr(Store, "migrate", no_side_effects)
    args = [entry if entry != "check" else "run", "--project", str(project)]
    if entry == "resume":
        run = store.admit("retained synthetic work", {})["id"]
        args += ["--run", run]
    elif entry == "run":
        args += ["--requirements", "unused-unread-source.txt"]
    else:
        args += ["--check-login"]
    before = snapshot(cfg, store)
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == (0 if entry == "check" else 2), result.output
    body = result.output.replace("\n", "")
    assert "本机已识别专用登录" in body and "尚未验证服务端" in body
    assert "已通过受信任" not in body and str(selected) not in body
    if entry != "check":
        assert "PROVIDER_LOGIN_NOT_READY" in body
    assert calls == [True] and snapshot(cfg, store) == before

@pytest.fixture
def guidance_fixture(startup, tmp_path, monkeypatch):
    from auto_agents_2 import codex_local_status as native
    from auto_agents_2 import provider_login_readiness as readiness

    project, cfg, store = startup
    state = tmp_path / "isolated-test-owner/.local/state/aa2-controller-private"
    backing = state / "native-private-backing"
    selected = backing / "codex"
    selected.mkdir(parents=True, mode=0o700)
    state.chmod(0o700)
    backing.chmod(0o700)
    package = state.parents[2] / "official-install-test/node_modules/@openai/codex-linux-x64"
    program = package / "vendor/x86_64-unknown-linux-musl/bin/codex"
    program.parent.mkdir(parents=True)
    program.write_text("This synthetic fixture cannot be executed")
    program.chmod(0o700)
    authority = state / native.EXECUTABLE_RECORD
    write_json(authority, {"version": 1, "package_root": str(package)})
    authority.chmod(0o600)
    setup = cfg.load()
    setup.isolated_provider_login = True
    setup.providers["codex"].binary = str(program)
    write_json(cfg.path, setup.model_dump(mode="json"))
    monkeypatch.setattr(readiness, "_installed_controller_state", lambda: state)
    monkeypatch.setattr(Store, "migrate", no_side_effects)
    return project, cfg, store, selected, authority, program


def test_startup_and_explicit_display_reuse_the_selected_verified_recipe(guidance_fixture, monkeypatch):
    import shlex
    import subprocess
    import tempfile
    from pathlib import Path
    from auto_agents_2 import codex_local_status as native

    project, cfg, store, selected, _, program = guidance_fixture
    before = snapshot(cfg, store)
    monkeypatch.setattr(native, "spawn_managed", no_side_effects)
    args = ["run", "--project", str(project), "--provider", "codex"]
    initial = CliRunner().invoke(cli.app, [*args, "--requirements", "unused-synthetic-source"])
    assert initial.exit_code == 2 and "PROVIDER_LOGIN_NOT_READY" in initial.output
    prepare, = [line for line in initial.output.splitlines() if line.startswith("(umask 077;")]
    expected = shlex.join(["aa2", *args, "--check-login", "--login-command-cwd"])
    assert f'&& {expected} "$aa2_login_tmp")' in prepare
    assert "/usr/bin/mktemp -d /tmp/aa2-codex-owner-enrollment." in prepare and " login -c" not in prepare
    assert "只显示独立登录指引" in initial.output
    with tempfile.TemporaryDirectory(prefix="aa2-synthetic-enrollment-guide-", dir="/tmp") as cwd:
        output = CliRunner().invoke(cli.app, [*args, "--check-login", "--login-command-cwd", cwd])
        assert output.exit_code == 0, output.output
        login, = [line for line in output.output.splitlines() if line.startswith("(cd --")]
        assert f"CODEX_HOME={selected}" in login and f"{program} login -c" in login
        assert 'cli_auth_credentials_store="file"' in login and "&& umask 077 && exec /usr/bin/env -i" in login
        for shown in (prepare, login):
            result = subprocess.run(["/usr/bin/bash", "--noprofile", "--norc", "-n"], input=shown+"\n",
                                    env={"PATH":"/usr/bin:/bin"}, capture_output=True, text=True, timeout=5)
            assert result.returncode == 0 and not result.stdout and not result.stderr
        assert not list(Path(cwd).iterdir()) and not list(selected.iterdir())
    assert snapshot(cfg, store) == before


@pytest.mark.parametrize("state", ["no_authority", "no_backing", "unexpected_file", "present", "local_recognized",
                                   "invalid_cwd", "unselected_agy"])
def test_no_signin_advice_outside_the_verified_absent_scope(guidance_fixture, monkeypatch, state):
    import tempfile
    from pathlib import Path
    from auto_agents_2 import codex_local_status as native

    project, cfg, store, selected, authority, _ = guidance_fixture
    if state=="no_authority":
        authority.unlink()
    elif state=="no_backing":
        selected.rmdir()
    elif state=="unexpected_file":
        (selected/"noncredential-placeholder").write_text("no content may be read")
    elif state in {"present", "local_recognized"}:
        fake=selected/"auth.json"
        fake.write_text("noncredential synthetic marker")
        fake.chmod(0o600)
        async def observation(*args):
            return state=="local_recognized"
        monkeypatch.setattr(native, "codex_local_session_recognized", observation)
    monkeypatch.setattr(native,"spawn_managed",no_side_effects)
    original=snapshot(cfg,store)
    with tempfile.TemporaryDirectory(prefix="aa2-synthetic-enrollment-guide-",dir="/tmp") as cwd:
        if state=="invalid_cwd":
            (Path(cwd)/"sentinel").touch()
        arg_provider="antigravity" if state=="unselected_agy" else "codex"
        result=CliRunner().invoke(cli.app,["run","--project",str(project),"--provider",arg_provider,"--check-login",
                                           "--login-command-cwd",cwd])
        assert result.exit_code==0 and " login -c" not in result.output and "mktemp" not in result.output
        output=result.output.replace("\n","")
        if state in {"no_authority", "no_backing", "unexpected_file", "invalid_cwd"}:
            assert "没有生成登录命令" in output
        else:
            assert "独立登录指令" not in output
    assert snapshot(cfg,store)==original


def test_login_cwd_flag_cannot_be_used_for_a_workload(guidance_fixture, monkeypatch):
    project, cfg, store, *_ = guidance_fixture
    monkeypatch.setattr(cli, "run_session", no_side_effects)
    before = snapshot(cfg,store)
    result = CliRunner().invoke(cli.app, ["run","--project",str(project),"--login-command-cwd","/tmp/test-only"])
    assert result.exit_code==2 and "只能与 --check-login 同时使用" in result.output
    assert snapshot(cfg,store)==before
