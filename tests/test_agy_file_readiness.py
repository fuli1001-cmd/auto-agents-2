"""AGY controller-bound file metadata; no client, service, or real credential."""

import os
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from auto_agents_2 import cli
from auto_agents_2 import provider_login_readiness as readiness
from auto_agents_2.config import Config, ProviderConfig
from auto_agents_2.private_provider_backing import PrivateProviderBacking, backing_root
from auto_agents_2.provider_login_readiness import LoginState
from auto_agents_2.store import Store
from auto_agents_2.util import write_json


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
    assert inspect(Config.model_validate(config.model_dump(mode="json"))) is LoginState.UNBOUND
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


@pytest.fixture
def enrolled(scope):
    _, project_state, backing, _, _, _ = scope
    state = backing.root.parent
    realm = state.parent.parent.parent / ".aa2-agy-keyring"
    home = realm / "enroll-home"
    realm.mkdir(mode=0o700)
    home.mkdir(mode=0o700)
    private = home / ".gemini" / "antigravity-cli"
    private.parent.mkdir(mode=0o755)
    private.mkdir(mode=0o755)
    leaf = private / "antigravity-oauth-token"
    leaf.write_text("isolated synthetic marker, not credentials")
    leaf.chmod(0o600)
    record = state / readiness.AGY_NATIVE_FILE_RECORD

    def identity(path):
        info = path.stat()
        return [info.st_dev, info.st_ino, info.st_uid]

    row = {"version": 1, "provider": "antigravity", "backend": "native_file",
           "realm_identity": identity(realm), "home_identity": identity(home)}
    provider = ProviderConfig(kind="antigravity", binary="/synthetic/nonlaunchable-agy", profile_map={})
    config = Config(active_provider="antigravity", providers={"antigravity": provider, "agy-other": provider},
                    isolated_provider_login=True)
    return config, project_state, record, row, realm, home, leaf


async def test_installed_file_authority_connects_existing_startup_and_never_opens_the_token(enrolled, monkeypatch):
    config, project_state, record, row, _, _, leaf = enrolled
    write_json(record, row)
    os_open = os.open
    leaf_stat = leaf.stat()

    def allowed_open(path, flags, *args, **kwargs):
        assert flags & os.O_DIRECTORY or path == readiness.AGY_NATIVE_FILE_RECORD
        return os_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "open", allowed_open)
        scoped.setattr(Path, "open", no_work)
        scoped.setattr("builtins.open", no_work)
        status, guide = await readiness.configured_startup_report(config, None, project_state=project_state)
        assert status.kind == "antigravity" and status.state is LoginState.PRESENT_UNVALIDATED
        assert guide is None and "未验证登录或网络" in status.message()
        with pytest.raises(readiness.StartupLoginBlocked, match="未启动或恢复任务") as stop:
            await readiness.require_configured_startup_login(config, None, project_state=project_state)
        assert str(leaf) not in str(stop.value)
    assert leaf.stat() == leaf_stat


def test_retired_login_cli_does_not_touch_historical_owner_record(enrolled, monkeypatch):
    config, project_state, record, row, _, _, leaf = enrolled
    write_json(record, row)
    store = Store(project_state.parent)
    cfg = project_state / "config.json"
    write_json(cfg, config.model_dump(mode="json") | {"isolated_provider_login": True})
    before = (cfg.read_bytes(), record.read_bytes(), leaf.stat())
    monkeypatch.setattr(cli, "WorkflowEngine", no_work)
    monkeypatch.setattr(readiness, "_installed_controller_state", no_work)
    result = CliRunner().invoke(cli.app, ["run", "--project", str(project_state.parent), "--check-login"])
    assert result.exit_code == 2 and "No such option" in result.output
    assert str(leaf) not in result.output and store.current() is None
    assert (cfg.read_bytes(), record.read_bytes(), leaf.stat()) == before


@pytest.mark.parametrize("damage", ["missing", "alternate-backend", "record-mode", "record-symlink",
                                   "record-hardlink", "extra-path", "wrong-realm", "wrong-home",
                                   "realm-alias", "home-alias", "writable-realm", "writable-home"])
def test_installed_file_authority_refuses_selection_or_path_drift_before_leaf(enrolled, damage, monkeypatch):
    config, project_state, record, row, realm, home, _ = enrolled
    if damage == "alternate-backend":
        row["backend"] = "keyring"
    elif damage == "extra-path":
        row["home_path"] = str(home)
    elif damage == "wrong-realm":
        row["realm_identity"][1] += 1
    elif damage == "wrong-home":
        row["home_identity"][1] += 1
    if damage != "missing":
        write_json(record, row)
    if damage == "record-mode":
        record.chmod(0o644)
    elif damage == "record-symlink":
        record.symlink_to(record.rename(record.with_suffix(".other")))
    elif damage == "record-hardlink":
        os.link(record, record.with_suffix(".other"))
    elif damage == "realm-alias":
        realm.symlink_to(realm.rename(realm.with_suffix(".other")), target_is_directory=True)
    elif damage == "home-alias":
        home.symlink_to(home.rename(home.with_suffix(".other")), target_is_directory=True)
    elif damage == "writable-realm":
        realm.chmod(0o770)
    elif damage == "writable-home":
        home.chmod(0o770)

    def no_leaf(parent, filename):
        no_work()

    monkeypatch.setattr(readiness, "_dedicated_leaf_metadata", no_leaf)
    if damage in {"missing", "alternate-backend", "record-mode", "record-symlink", "record-hardlink", "extra-path"}:
        open_dir = readiness.directory_fd

        def no_realm(path, *args, **kwargs):
            assert path == record.parent, "unapproved selection probed a provider directory"
            return open_dir(path, *args, **kwargs)

        monkeypatch.setattr(readiness, "directory_fd", no_realm)
    status = readiness.startup_login_status(config, None, project_state=project_state)
    assert status.state is (LoginState.UNAVAILABLE if damage == "missing" else LoginState.UNKNOWN)
    assert "不意味着需要重新登录" in status.message()


def test_other_alias_and_project_overlap_cannot_inherit_owner_selection(enrolled, monkeypatch):
    config, project_state, record, row, realm, _, _ = enrolled
    write_json(record, row)
    monkeypatch.setattr(readiness, "_dedicated_leaf_metadata", no_work)
    assert readiness.startup_login_status(config, "agy-other", project_state=project_state).state is LoginState.UNAVAILABLE
    assert readiness.startup_login_status(config, None, project_state=realm / ".aa2").state is LoginState.UNKNOWN
