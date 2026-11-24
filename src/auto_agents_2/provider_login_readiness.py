"""Readiness only, never authentication, network probing, or dispatch authority."""
from __future__ import annotations

import json
import os
import shlex
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, NoReturn

from .config import Config
from .errors import AA2Error, ConfigurationError, PolicyViolation
from .native_executable import ExecutableObservation
from .private_provider_backing import (
    CODEX_AUTH_STORE,
    CODEX_AUTH_STORE_KEY,
    PrivateProviderBacking,
    backing_root,
    require_backing_path,
    require_controller_backing_state,
)
from .provider_permissions import canonical_path
from .safe_files import directory_fd, regular_file
from .util import digest


class LoginState(str, Enum):
    UNBOUND = "unbound"
    ABSENT = "absent"
    PRESENT_UNVALIDATED = "present_unvalidated"
    LOCAL_RECOGNIZED = "local_recognized"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"
    VERIFIED = "verified"


_LABELS = {"codex": "Codex", "antigravity": "AGY"}
AGY_NATIVE_FILE_RECORD = "agy-native-file-readiness.json"
_AGY_OWNER_REALM = ".aa2-agy-keyring"
_AGY_ENROLLED_HOME = "enroll-home"
_AGY_RECORD_LIMIT = 1024
_MESSAGES = {
    LoginState.UNBOUND: "尚未绑定专用存储，无法验证；未检查日常登录。",
    LoginState.ABSENT: "未发现专用登录记录。仅使用经验证的独立终端登录指引。",
    LoginState.PRESENT_UNVALIDATED: "专用存储文件存在；未验证登录或网络。",
    LoginState.LOCAL_RECOGNIZED: "本机已识别专用登录；尚未验证服务端或凭据刷新。",
    LoginState.UNKNOWN: "无法安全确认专用登录状态；这不意味着需要重新登录。",
    LoginState.UNAVAILABLE: "专用登录验证暂不可用；这不意味着需要重新登录。",
    LoginState.VERIFIED: "已通过受信任的登录就绪验证；这不授予任务启动权限。",
}


@dataclass(frozen=True)
class StartupLoginStatus:
    kind: str
    state: LoginState

    def message(self) -> str:
        # A provider alias, native path or OS error can contain private input.
        label = _LABELS.get(self.kind, "所选 provider")
        return f"{label}｜AA2 专用登录：{_MESSAGES[self.state]}"


def _selection(config: Config, explicit: str | None) -> tuple[str, str]:
    name = explicit or config.active_provider
    selected = config.providers.get(name)
    if selected is None:
        raise ConfigurationError("指定的 provider 未在项目配置中定义；未检查登录。")
    return name, selected.kind


def _installed_controller_state() -> Path:
    # A project, its environment, or an advertised native home must not pick
    # an arbitrary host location. Use the local account's fixed AA2 namespace.
    import pwd
    home = canonical_path(pwd.getpwuid(os.geteuid()).pw_dir)
    return home / ".local/state/aa2-controller-private"


def _configured_codex_backing(provider: str, project_state: Path, authorization_ref: str):
    state = require_controller_backing_state(_installed_controller_state(), project_state)
    backing = PrivateProviderBacking.observe(provider=provider, kind="codex",
        approved_root=backing_root(state), authorization_ref=authorization_ref, forbidden=(project_state.parent,))
    return state, backing


def agy_file_readiness_ref(provider: str, revision: int, project_state: Path) -> str:
    """Bind an externally authorized AGY file observation; issue no authority."""
    project = canonical_path(str(project_state))
    return digest(["agy-dedicated-file-readiness-v1", provider, revision, str(project)])


def _private_directory_identity(folder: int) -> tuple[int, int, int] | None:
    info = os.fstat(folder)
    if info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700:
        return info.st_dev, info.st_ino, info.st_uid
    return None


def _agy_dedicated_file_present(parent: int, identity: tuple[int, int, int]) -> bool:
    # The outer directory is owner-only, but native AGY creates nested config
    # directories with mode 0755 before umask. Require the same pinned root
    # and exact owner-controlled, non-writable-by-others descendants.
    if _private_directory_identity(parent) != identity:
        return False
    with ExitStack() as nested:
        for component in (".gemini", "antigravity-cli"):
            parent = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            nested.callback(os.close, parent)
            info = os.fstat(parent)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
                return False
        return _dedicated_leaf_metadata(parent, "antigravity-oauth-token") is LoginState.PRESENT_UNVALIDATED


def _configured_agy_file_metadata(provider: str, project_state: Path | None) -> LoginState:
    # The controller's exact opt-in record may select only the original
    # enrollment layout. Project config, env and record data cannot select a
    # HOME path. No approved record means do not look at the enrollment realm.
    if provider != "antigravity":
        return LoginState.UNAVAILABLE
    if project_state is None:
        return LoginState.UNKNOWN
    try:
        state = _installed_controller_state()
        if (state.name, state.parent.name, state.parent.parent.name) != ("aa2-controller-private", "state", ".local"):
            return LoginState.UNKNOWN
        realm = state.parent.parent.parent / _AGY_OWNER_REALM
        project = canonical_path(str(project_state)).parent
        if any(root.is_relative_to(project) or project.is_relative_to(root) for root in (state, realm)):
            return LoginState.UNKNOWN
        with directory_fd(state) as folder:
            if _private_directory_identity(folder) is None:
                return LoginState.UNKNOWN
            with regular_file(folder, AGY_NATIVE_FILE_RECORD) as stream:
                info = os.fstat(stream.fileno())
                if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
                        or info.st_nlink != 1 or info.st_size > _AGY_RECORD_LIMIT):
                    return LoginState.UNKNOWN
                raw = stream.read(_AGY_RECORD_LIMIT + 1)
            if len(raw) > _AGY_RECORD_LIMIT:
                return LoginState.UNKNOWN
    except FileNotFoundError:
        return LoginState.UNAVAILABLE
    except (PolicyViolation, ImportError, KeyError, OSError, TypeError, ValueError):
        return LoginState.UNKNOWN

    def valid_identity(identity):
        return (type(identity) is list and len(identity) == 3
                and all(type(part) is int and part >= 0 for part in identity) and identity[2] == os.geteuid())

    try:
        row = json.loads(raw)
        if (type(row) is not dict or set(row) != {"version", "provider", "backend", "realm_identity", "home_identity"}
                or type(row["version"]) is not int or row["version"] != 1
                or row["provider"] != provider or row["backend"] != "native_file"
                or not valid_identity(row["realm_identity"]) or not valid_identity(row["home_identity"])):
            return LoginState.UNKNOWN
        with directory_fd(realm) as parent:
            if _private_directory_identity(parent) != tuple(row["realm_identity"]):
                return LoginState.UNKNOWN
            home = os.open(_AGY_ENROLLED_HOME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                if _agy_dedicated_file_present(home, tuple(row["home_identity"])):
                    return LoginState.PRESENT_UNVALIDATED
            finally:
                os.close(home)
    except (OSError, TypeError, ValueError):
        pass
    return LoginState.UNKNOWN


def _agy_file_metadata(config, provider, project_state, backing):
    if backing is None:
        return _configured_agy_file_metadata(provider, project_state)
    if type(backing) is not PrivateProviderBacking or project_state is None:
        return LoginState.UNKNOWN
    try:
        project_state = canonical_path(str(project_state))
        nonce = agy_file_readiness_ref(provider, config.config_revision, project_state)
        if ((backing.provider, backing.kind, backing.authorization_ref) != (provider, "antigravity", nonce)
                or project_state.parent not in backing.forbidden):
            return LoginState.UNKNOWN
        state = require_controller_backing_state(_installed_controller_state(), project_state)

        def bound_home():
            return require_backing_path(backing, state=state, provider=provider, kind="antigravity",
                                        authorization_ref=nonce)

        home = bound_home()
        # Installed ordinary print CLI uses this path under its own HOME.
        # Do not read the file, probe any service, inspect keyring or fall back
        # to other storage. An absent or unsafe path does not imply re-login.
        with directory_fd(home) as folder:
            present = _agy_dedicated_file_present(folder, backing.identities[1])
        if present:
            bound_home()
            return LoginState.PRESENT_UNVALIDATED
    except (PolicyViolation, KeyError, ImportError, OSError, TypeError, ValueError):
        pass
    return LoginState.UNKNOWN


def _startup_metadata(config: Config, explicit: str | None, project_state: Path | None, *,
                      agy_file_backing: PrivateProviderBacking | None = None):
    """Metadata only for the configured isolated provider; never inspect a daily profile."""
    provider, kind = _selection(config, explicit)
    if not config.retired_dedicated_login:
        return StartupLoginStatus(kind, LoginState.UNBOUND), None
    if kind == "antigravity":
        return StartupLoginStatus(kind, _agy_file_metadata(config, provider, project_state, agy_file_backing)), None
    if kind != "codex":
        return StartupLoginStatus(kind, LoginState.UNAVAILABLE), None
    if project_state is None:
        return StartupLoginStatus(kind, LoginState.UNKNOWN), None
    try:
        nonce = digest(["codex-readiness-metadata", provider, config.config_revision, str(project_state)])
        state, binding = _configured_codex_backing(provider, project_state, nonce)
        private = require_backing_path(binding, state=state, provider=provider, kind=kind, authorization_ref=nonce)
        result = observe_dedicated_file(private, "auth.json")
        require_backing_path(binding, state=state, provider=provider, kind=kind, authorization_ref=nonce)
    except (PolicyViolation, ImportError, AttributeError, KeyError, OSError, ValueError):
        return StartupLoginStatus(kind, LoginState.UNKNOWN), None
    return StartupLoginStatus(kind, result), (provider, state, binding, private, nonce)


def startup_login_status(config: Config, explicit: str | None, *, project_state: Path | None = None,
                         agy_file_backing: PrivateProviderBacking | None = None) -> StartupLoginStatus:
    return _startup_metadata(config, explicit, project_state, agy_file_backing=agy_file_backing)[0]


async def configured_startup_report(config: Config, explicit: str | None, *,
                                    project_state: Path, cwd: Path | None = None,
                                    agy_file_backing: PrivateProviderBacking | None = None):
    status, scope = _startup_metadata(config, explicit, project_state, agy_file_backing=agy_file_backing)
    if status.kind == "codex" and status.state is LoginState.PRESENT_UNVALIDATED and scope is not None:
        from .codex_local_status import codex_local_session_recognized

        provider, state, binding, private, nonce = scope
        if await codex_local_session_recognized(state, private, config.providers[provider].binary, project_state):
            try:
                require_backing_path(binding, state=state, provider=provider, kind="codex", authorization_ref=nonce)
            except PolicyViolation:
                status = StartupLoginStatus("codex", LoginState.UNKNOWN)
            else:
                status = StartupLoginStatus("codex", LoginState.LOCAL_RECOGNIZED)
    return status, _codex_startup_guidance(config, explicit, status, scope, project_state=project_state, cwd=cwd)


async def require_configured_startup_login(config: Config, explicit: str | None, *, project_state: Path,
                                           agy_file_backing: PrivateProviderBacking | None = None) -> NoReturn:
    # No live login/qualification issuer is installed. Even positive metadata
    # can never open dispatch, fall through to daily auth, or switch providers.
    status, guide = await configured_startup_report(config, explicit, project_state=project_state,
                                                     agy_file_backing=agy_file_backing)
    raise StartupLoginBlocked(status.message() + "未启动或恢复任务，也未尝试其他 provider。", guidance=guide)


def codex_enrollment_ref(provider: str, revision: int, executable: ExecutableObservation, cwd: Path) -> str:
    return digest(["codex-owner-enrollment-v1", provider, revision, executable.path, executable.sha256, str(cwd)])


def prepare_codex_enrollment(config: Config, explicit: str | None, *, state: Path, backing,
                             executable: ExecutableObservation, cwd: Path) -> dict[str, str]:
    """Render owner-terminal instructions only. Do not create paths or run commands."""
    provider, kind = _selection(config, explicit)
    if (kind != "codex" or type(executable) is not ExecutableObservation
            or config.providers[provider].binary != executable.path
            or ExecutableObservation.read(executable.path) != executable):
        raise PolicyViolation("Codex enrollment needs its exact selected executable")
    cwd = canonical_path(str(cwd))
    selected = require_backing_path(backing, state=state, provider=provider, kind=kind,
        authorization_ref=codex_enrollment_ref(provider, config.config_revision, executable, cwd))
    if (cwd.parent != Path("/tmp")
            or any(cwd.is_relative_to(path) or path.is_relative_to(cwd) for path in (state, *backing.forbidden))):
        raise PolicyViolation("Codex enrollment needs a disjoint private working directory")
    try:
        # Initial enrollment must not load templates/config from any old home.
        # Never open native files or infer login from directory contents.
        with directory_fd(cwd) as folder, directory_fd(selected) as native:
            for fd in (folder, native):
                info = os.fstat(fd)
                if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
                        or os.listdir(fd)):
                    raise ValueError
    except (OSError, ValueError):
        raise PolicyViolation("Codex enrollment needs fresh owner-only directories") from None
    env = ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "LC_ALL=C.UTF-8", f"HOME={cwd}", f"TMPDIR={cwd}",
        f"XDG_CONFIG_HOME={cwd / 'config'}", f"XDG_DATA_HOME={cwd / 'data'}", f"XDG_CACHE_HOME={cwd / 'cache'}",
        f"CODEX_HOME={selected}"]
    login = [*env, executable.path, "login", "-c", f'{CODEX_AUTH_STORE_KEY}="{CODEX_AUTH_STORE}"']
    prefix = f"(cd -- {shlex.quote(str(cwd))} && umask 077 && exec "
    return {name: f"{prefix}{shlex.join([*login, *args])})" for name, args in
            (("sign_in", []), ("check_local_status", ["status"]), ("device_sign_in", ["--device-auth"]))}


def prepare_configured_codex_enrollment(config: Config, explicit: str | None, *, project_state: Path,
                                          executable: ExecutableObservation, cwd: Path) -> dict[str, str]:
    """For an authorized local operator; return an owner command, never execute it."""
    provider, kind = _selection(config, explicit)
    if not config.retired_dedicated_login or kind != "codex" or type(executable) is not ExecutableObservation:
        raise PolicyViolation("No configured isolated Codex enrollment is authorized")
    ref = codex_enrollment_ref(provider, config.config_revision, executable, cwd)
    state, backing = _configured_codex_backing(provider, project_state, ref)
    return prepare_codex_enrollment(config, explicit, state=state, backing=backing, executable=executable, cwd=cwd)


_CODEX_GUIDANCE_UNAVAILABLE = ("AA2 的专用目录或可信安装尚未准备好或无法验证；没有生成登录命令。", None)


def _codex_startup_guidance(config: Config, explicit: str | None, status: StartupLoginStatus, scope, *,
                            project_state: Path, cwd: Path | None = None) -> tuple[str, str | None] | None:
    """Show only trusted, confirmed-absent owner guidance. Never create paths or log in."""
    if not config.retired_dedicated_login or status.kind != "codex":
        return None
    if status.state is LoginState.UNKNOWN:
        return _CODEX_GUIDANCE_UNAVAILABLE
    if status.state is not LoginState.ABSENT:
        return None

    from .codex_local_status import _approved_executable

    if scope is None:
        return _CODEX_GUIDANCE_UNAVAILABLE
    provider, state, binding, private, nonce = scope
    executable = _approved_executable(state, config.providers[provider].binary, project_state)
    if executable is None:
        return _CODEX_GUIDANCE_UNAVAILABLE
    try:
        if cwd is not None:
            command = prepare_configured_codex_enrollment(config, explicit, project_state=project_state,
                                                          executable=executable, cwd=cwd)["sign_in"]
            return "如需登录，请在本机 WSL 终端执行下面的独立命令；不要分享登录链接或验证码。", command
        # The owner creates the private temp cwd only if they choose to request
        # display of the login command. This process creates nothing.
        with directory_fd(private) as folder:
            if os.listdir(folder):
                return _CODEX_GUIDANCE_UNAVAILABLE
        require_backing_path(binding, state=state, provider=provider, kind="codex", authorization_ref=nonce)
    except (PolicyViolation, OSError, ValueError):
        return _CODEX_GUIDANCE_UNAVAILABLE
    request = shlex.join(["aa2", "run", "--project", str(project_state.parent), "--provider", provider,
                          "--check-login", "--login-command-cwd"])
    command = ('(umask 077; aa2_login_tmp="$(/usr/bin/mktemp -d /tmp/aa2-codex-owner-enrollment.XXXXXXXX)"'
               f' && {request} "$aa2_login_tmp")')
    return "在本机 WSL 终端运行下面这条命令，只显示独立登录指引，不会登录：", command


class StartupLoginBlocked(AA2Error):
    code = "PROVIDER_LOGIN_NOT_READY"

    def __init__(self, message, *, guidance=None):
        super().__init__(message)
        self.guidance = guidance


@dataclass(frozen=True)
class ArmedStartupLogin:
    """In-process boundary for a trusted, already-validated isolated provider.

    Not made from project config, CLI arguments, automations or provider output.
    No production Ready issuer exists. The configured metadata-only selector
    must never manufacture a Ready observation or authorize ordinary dispatch.
    """

    provider: str
    kind: str
    revision: int
    observe: Callable[[], LoginState]

    def require(self, config: Config, explicit: str | None) -> None:
        name, kind = _selection(config, explicit)
        state = LoginState.UNKNOWN
        if (name, kind, config.config_revision) == (self.provider, self.kind, self.revision) and kind in _LABELS:
            try:
                observed = self.observe()
            except Exception:
                # Report only a bounded local state, never arbitrary native output.
                observed = LoginState.UNKNOWN
            if type(observed) is LoginState:
                state = observed
        if state is not LoginState.VERIFIED:
            raise StartupLoginBlocked(StartupLoginStatus(kind, state).message() + "未启动或恢复任务。")


def observe_dedicated_file(parent: Path, filename: str) -> LoginState:
    """Classify only an already-authorized private directory and leaf by metadata.

    A missing or unsafe parent is not evidence the user needs to log in.
    The recognized leaf is inspected only with stat, not opened.
    """
    if (not parent.is_absolute() or ".." in parent.parts or not filename
            or Path(filename).name != filename or filename in {".", ".."}):
        return LoginState.UNKNOWN
    try:
        with directory_fd(parent) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                return LoginState.UNKNOWN
            return _dedicated_leaf_metadata(fd, filename)
    except (OSError, ValueError):
        return LoginState.UNKNOWN


def _dedicated_leaf_metadata(parent: int, filename: str) -> LoginState:
    try:
        info = os.stat(filename, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return LoginState.ABSENT
    if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1):
        return LoginState.PRESENT_UNVALIDATED
    return LoginState.UNKNOWN
