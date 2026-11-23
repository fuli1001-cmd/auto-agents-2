"""Readiness only, never authentication, network probing, or dispatch authority."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from .config import Config
from .errors import AA2Error, ConfigurationError
from .safe_files import directory_fd


class LoginState(str, Enum):
    UNBOUND = "unbound"
    ABSENT = "absent"
    PRESENT_UNVALIDATED = "present_unvalidated"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"
    VERIFIED = "verified"


_LABELS = {"codex": "Codex", "antigravity": "AGY"}
_MESSAGES = {
    LoginState.UNBOUND: "尚未绑定专用存储，无法验证；未检查日常登录。",
    LoginState.ABSENT: "未发现专用登录记录。请等待 AA2 提供经验证的独立终端登录指引。",
    LoginState.PRESENT_UNVALIDATED: "专用存储文件存在；未验证登录或网络。",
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


def startup_login_status(config: Config, explicit: str | None) -> StartupLoginStatus:
    """Use the configured selection without resolving any native auth inputs."""
    _, kind = _selection(config, explicit)
    return StartupLoginStatus(kind, LoginState.UNBOUND)


class StartupLoginBlocked(AA2Error):
    code = "PROVIDER_LOGIN_NOT_READY"


@dataclass(frozen=True)
class ArmedStartupLogin:
    """In-process boundary for a trusted, already-validated isolated provider.

    Not made from project config, CLI arguments, automations or provider output.
    No production issuer or selector is wired yet. A future issuer owns real
    native observations; the authentication and dispatch gates are separate.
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

    No callers select a real directory in this increment. A missing or unsafe
    parent is not evidence the user needs to log in.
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
