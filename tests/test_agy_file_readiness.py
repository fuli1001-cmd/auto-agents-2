"""AGY controller-bound file metadata; no client, service, or real credential."""

import os
from dataclasses import replace
from pathlib import Path

import pytest

from auto_agents_2 import provider_login_readiness as readiness
from auto_agents_2.config import Config, ProviderConfig
from auto_agents_2.private_provider_backing import PrivateProviderBacking, backing_root
from auto_agents_2.provider_login_readiness import LoginState


def no_work(*args, **kwargs):
    pytest.fail("AGY readiness reached a file read, process, lookup, or alternate provider")


@pytest.fixture
def scope(tmp_path, monkeypatch):
    project_state = tmp_path / "project" / ".aa2"
    project_state.mkdir(parents=True)
    state = tmp_path / "synthetic-owner" / ".local/state/aa2-controller-private"
    state.mkdir(mode=0o700, parents=True)
    root = backing_root(state)
    root.mkdir(mode=0o700)
    home = root / "antigravity"
    home.mkdir(mode=0o700)
    gemini = home / ".gemini"
    gemini.mkdir(mode=0o700)
    private = gemini / "antigravity-cli"
    private.mkdir(mode=0o700)
    leaf = private / "antigravity-oauth-token"
    leaf.write_text("synthetic marker, never credentials")
    leaf.chmod(0o600)
    provider = ProviderConfig(kind="antigravity", binary="/synthetic/nonlaunchable-agy", profile_map={})
    config = Config(active_provider="agy-one", providers={"agy-one": provider, "agy-other": provider},
                    isolated_provider_login=True, config_revision=7)
    binding = PrivateProviderBacking.observe(provider="agy-one", kind="antigravity", approved_root=root,
        authorization_ref=readiness.agy_file_readiness_ref("agy-one", config.config_revision, project_state),
        forbidden=(project_state.parent,))

    monkeypatch.setattr(readiness, "_installed_controller_state", lambda: state)
    monkeypatch.setattr("auto_agents_2.agy_keyring.require_keyring", no_work)
    monkeypatch.setattr("auto_agents_2.codex_local_status.codex_local_session_recognized", no_work)
    monkeypatch.setattr("auto_agents_2.managed_process.spawn_managed", no_work)
    return config, project_state, binding, home, private, leaf


@pytest.mark.parametrize("native_mode", [0o700, 0o755])
async def test_issued_agy_binding_reports_only_metadata_and_still_blocks_startup(scope, monkeypatch, native_mode):
    config, project_state, binding, _, private, leaf = scope
    private.parent.chmod(native_mode)
    private.chmod(native_mode)
    before = leaf.stat()
    os_open, os_stat = os.open, os.stat
    leaves = []

    def only_directory(path, flags, *args, **kwargs):
        assert flags & os.O_DIRECTORY
        return os_open(path, flags, *args, **kwargs)

    def track_stat(path, *args, **kwargs):
        if path == leaf.name:
            assert kwargs.get("dir_fd") is not None and not kwargs["follow_symlinks"]
            leaves.append(path)
        return os_stat(path, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "open", only_directory)
        scoped.setattr(os, "stat", track_stat)
        scoped.setattr("builtins.open", no_work)
        scoped.setattr(Path, "open", no_work)
        options = dict(project_state=project_state, agy_file_backing=binding)
        status, guidance = await readiness.configured_startup_report(config, None, **options)
        assert status.kind == "antigravity" and status.state is LoginState.PRESENT_UNVALIDATED
        assert guidance is None and "未验证登录或网络" in status.message()
        with pytest.raises(readiness.StartupLoginBlocked, match="未启动或恢复任务") as stop:
            await readiness.require_configured_startup_login(config, None, **options)
        assert stop.value.guidance is None and str(leaf) not in str(stop.value)
    assert leaves == [leaf.name, leaf.name] and leaf.stat() == before


def test_unissued_stale_wrong_provider_or_wrong_project_never_looks_at_root(scope, monkeypatch):
    config, project_state, binding, _, _, _ = scope
    monkeypatch.setattr(readiness, "_installed_controller_state", no_work)

    def inspect(config=config, explicit=None, *, state=project_state, backing=binding):
        return readiness.startup_login_status(config, explicit, project_state=state, agy_file_backing=backing).state

    assert inspect(backing=None) is LoginState.UNAVAILABLE
    assert inspect(config.model_copy(update={"isolated_provider_login": False})) is LoginState.UNBOUND
    assert inspect(config.model_copy(update={"config_revision": 8})) is LoginState.UNKNOWN
    assert inspect(explicit="agy-other") is LoginState.UNKNOWN
    assert inspect(state=project_state.parent.parent / "other-project/.aa2") is LoginState.UNKNOWN
    assert inspect(backing=replace(binding, forbidden=(project_state.parent / "unrelated",))) is LoginState.UNKNOWN
    assert inspect(backing=replace(binding, kind="codex")) is LoginState.UNKNOWN
    assert inspect(backing={"not": "a typed controller binding"}) is LoginState.UNKNOWN


@pytest.mark.parametrize("drift", ["absent-leaf", "absent-native-config", "unsafe-mode", "hardlink", "symlink",
                                  "replaced-backing", "ancestor-symlink", "writable-ancestor",
                                  "writable-native-config", "wrong-controller"])
def test_unprepared_or_unsafe_bound_agy_file_never_suggests_login_missing(scope, drift, monkeypatch):
    config, project_state, binding, home, private, leaf = scope
    if drift == "absent-leaf":
        leaf.unlink()
    elif drift == "absent-native-config":
        private.rename(private.with_name("other-native-config"))
    elif drift == "unsafe-mode":
        leaf.chmod(0o644)
    elif drift == "hardlink":
        os.link(leaf, leaf.with_name("alternate"))
    elif drift == "symlink":
        other = leaf.rename(leaf.with_name("alternate"))
        leaf.symlink_to(other)
    elif drift == "replaced-backing":
        home.rename(home.with_name("old"))
        home.mkdir(mode=0o700)
    elif drift == "ancestor-symlink":
        other = private.parent.rename(home / "linked-gemini")
        private.parent.symlink_to(other, target_is_directory=True)
    elif drift == "writable-ancestor":
        private.parent.chmod(0o775)
    elif drift == "writable-native-config":
        private.chmod(0o757)
    elif drift == "wrong-controller":
        state = project_state.parent.parent / "other" / "aa2-controller-private"
        state.mkdir(mode=0o700, parents=True)
        monkeypatch.setattr(readiness, "_installed_controller_state", lambda: state)
    status = readiness.startup_login_status(config, None, project_state=project_state, agy_file_backing=binding)
    assert status.state is LoginState.UNKNOWN
    assert "不意味着需要重新登录" in status.message()
