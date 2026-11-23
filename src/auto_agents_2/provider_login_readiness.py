"""Readiness only, never authentication, network probing, or dispatch authority."""
from __future__ import annotations

import os
import shlex
import stat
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
from .safe_files import directory_fd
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
_MESSAGES = {
    LoginState.UNBOUND: "尚未绑定专用存储，无法验证；未检查日常登录。",
    LoginState.ABSENT: "未发现专用登录记录。请等待 AA2 提供经验证的独立终端登录指引。",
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


def _startup_metadata(config: Config, explicit: str | None, project_state: Path | None):
    """Metadata only for the configured isolated provider; never inspect a daily profile."""
    provider, kind = _selection(config, explicit)
    if not config.isolated_provider_login:
        return StartupLoginStatus(kind, LoginState.UNBOUND), None
    # No authenticated ordinary AGY file backend or issuer is approved. Do
    # not inspect a prior enrollment, old keyring, or another provider instead.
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


def startup_login_status(config: Config, explicit: str | None, *, project_state: Path | None = None) -> StartupLoginStatus:
    return _startup_metadata(config, explicit, project_state)[0]


async def observe_startup_login_status(config: Config, explicit: str | None, *, project_state: Path) -> StartupLoginStatus:
    status, scope = _startup_metadata(config, explicit, project_state)
    if status.state is not LoginState.PRESENT_UNVALIDATED or scope is None:
        return status
    from .codex_local_status import codex_local_session_recognized
    provider, state, binding, private, nonce = scope
    if await codex_local_session_recognized(state, private, config.providers[provider].binary, project_state):
        try:
            require_backing_path(binding, state=state, provider=provider, kind="codex", authorization_ref=nonce)
        except PolicyViolation:
            return StartupLoginStatus("codex", LoginState.UNKNOWN)
        return StartupLoginStatus("codex", LoginState.LOCAL_RECOGNIZED)
    return status


async def require_configured_startup_login(config: Config, explicit: str | None, *, project_state: Path) -> NoReturn:
    # No live login/qualification issuer is installed. Even positive metadata
    # can never open dispatch, fall through to daily auth, or switch providers.
    status = await observe_startup_login_status(config, explicit, project_state=project_state)
    raise StartupLoginBlocked(status.message() + "未启动或恢复任务，也未尝试其他 provider。")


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
    if not config.isolated_provider_login or kind != "codex" or type(executable) is not ExecutableObservation:
        raise PolicyViolation("No configured isolated Codex enrollment is authorized")
    ref = codex_enrollment_ref(provider, config.config_revision, executable, cwd)
    state, backing = _configured_codex_backing(provider, project_state, ref)
    return prepare_codex_enrollment(config, explicit, state=state, backing=backing, executable=executable, cwd=cwd)


class StartupLoginBlocked(AA2Error):
    code = "PROVIDER_LOGIN_NOT_READY"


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
            try:
                info = os.stat(filename, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return LoginState.ABSENT
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1):
                return LoginState.PRESENT_UNVALIDATED
    except (OSError, ValueError):
        pass
    return LoginState.UNKNOWN
