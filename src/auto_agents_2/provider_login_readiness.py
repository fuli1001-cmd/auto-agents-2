"""Status only: never authenticate, probe the network, or issue dispatch authority.

A future, explicitly armed isolated binding must be checked inside
WorkflowEngine.start's nonblocking controller lock, before migrate, provider
activation, admission or checkpoint writes. No isolated mode is wired here.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .config import Config
from .errors import ConfigurationError
from .safe_files import directory_fd


class LoginState(str, Enum):
    UNBOUND = "unbound"
    ABSENT = "absent"
    PRESENT_UNVALIDATED = "present_unvalidated"
    UNKNOWN = "unknown"


_LABELS = {"codex": "Codex", "antigravity": "AGY"}
_MESSAGES = {
    LoginState.UNBOUND: "尚未绑定专用存储，无法验证；未检查日常登录。",
    LoginState.ABSENT: "未发现专用登录记录。请等待 AA2 提供经验证的独立终端登录指引。",
    LoginState.PRESENT_UNVALIDATED: "专用存储文件存在；未验证登录或网络。",
    LoginState.UNKNOWN: "无法安全确认专用登录状态；这不意味着需要重新登录。",
}


@dataclass(frozen=True)
class StartupLoginStatus:
    kind: str
    state: LoginState

    def message(self) -> str:
        # A provider alias, native path or OS error can contain private input.
        label = _LABELS.get(self.kind, "所选 provider")
        return f"{label}｜AA2 专用登录：{_MESSAGES[self.state]}"


def startup_login_status(config: Config, explicit: str | None) -> StartupLoginStatus:
    """Use the configured selection without resolving any native auth inputs."""
    selected = config.providers.get(explicit or config.active_provider)
    if selected is None:
        raise ConfigurationError("指定的 provider 未在项目配置中定义；未检查登录。")
    return StartupLoginStatus(selected.kind, LoginState.UNBOUND)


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
