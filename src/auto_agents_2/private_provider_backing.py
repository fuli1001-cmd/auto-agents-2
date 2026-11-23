"""A narrow private-directory binding, not an auth status or mount authority.

Only an already authorized controller may supply the exact approved scope.
No production selector, credential lookup, or SandboxRunner exception is
connected to this contract.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .errors import PolicyViolation
from .provider_permissions import ProviderMount, canonical_path, invocation_environment
from .safe_files import directory_fd
from .util import digest

_KINDS = frozenset({"codex", "antigravity"})
INVOCATION_BACKING = "native_private_backing"
CODEX_AUTH_STORE_KEY = "cli_auth_credentials_store"
CODEX_AUTH_STORE = "file"
_INVOCATION_ROOT = "native-private-backing"
_CONTROLLER_DIRECTORY = "aa2-controller-private"


def _overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def _private_stat(fd: int) -> tuple[int, int, int]:
    row = os.fstat(fd)
    if not stat.S_ISDIR(row.st_mode) or row.st_uid != os.geteuid() or stat.S_IMODE(row.st_mode) != 0o700:
        raise PolicyViolation("Private provider backing requires an exact owner-controlled directory")
    return row.st_dev, row.st_ino, row.st_uid


def _identities(root: Path, kind: str):
    try:
        with directory_fd(root) as parent:
            outer = _private_stat(parent)
            child = os.open(kind, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                return outer, _private_stat(child)
            finally:
                os.close(child)
    except (OSError, ValueError):
        raise PolicyViolation("Private provider backing is absent or cannot be safely identified") from None


@dataclass(frozen=True)
class PrivateProviderBacking:
    """Keep a provider's exact directory identity independent of changes to its leaves."""

    provider: str
    kind: str
    root: Path
    authorization_ref: str
    identities: tuple[tuple[int, int, int], tuple[int, int, int]]
    forbidden: tuple[Path, ...]

    @classmethod
    def observe(cls, *, provider: str, kind: str, approved_root: Path, authorization_ref: str,
                forbidden: tuple[Path, ...]) -> PrivateProviderBacking:
        if (kind not in _KINDS or not provider or not authorization_ref or not forbidden):
            raise PolicyViolation("Private provider backing needs an approved provider and protected paths")
        root = canonical_path(str(approved_root))
        blocked = tuple(canonical_path(str(path)) for path in forbidden)
        if any(_overlaps(root, path) for path in blocked):
            raise PolicyViolation("Private provider backing overlaps a protected path")
        return cls(provider, kind, root, authorization_ref, _identities(root, kind), blocked)

    def require(self, *, provider: str, kind: str, root: Path, backing: Path, authorization_ref: str) -> None:
        if (kind not in _KINDS or not provider or not authorization_ref or not self.forbidden
                or (provider, kind, root, backing, authorization_ref) !=
                (self.provider, self.kind, self.root, self.root / self.kind, self.authorization_ref)):
            raise PolicyViolation("Private provider backing differs from its exact approved selection")
        if (any(_overlaps(canonical_path(str(root)), canonical_path(str(path))) for path in self.forbidden)
                or _identities(root, kind) != self.identities):
            raise PolicyViolation("Private provider backing or protected path identity changed")

def require_controller_backing_state(state: Path, project_state: Path) -> Path:
    """Explicit controller namespace, never derived from project or provider settings."""
    state = canonical_path(str(state))
    if state.name != _CONTROLLER_DIRECTORY or _overlaps(state, project_state.parent):
        raise PolicyViolation("Provider backing needs its separate controller namespace")
    try:
        with directory_fd(state) as fd:
            _private_stat(fd)
    except (OSError, ValueError):
        raise PolicyViolation("Provider controller backing state is absent or unsafe") from None
    return state


def backing_root(state: Path) -> Path:
    return canonical_path(str(state / _INVOCATION_ROOT))


def require_backing_path(backing, *, state, provider, kind, authorization_ref) -> Path:
    if type(backing) is not PrivateProviderBacking:
        raise PolicyViolation("Invocation private backing requires its exact controller authorization")
    root = backing_root(state)
    selected = root / kind
    backing.require(provider=provider, kind=kind, root=root, backing=selected,
                    authorization_ref=authorization_ref)
    return selected


def invocation_backing_ref(owner: str, transport_attempt: str) -> str:
    return digest([INVOCATION_BACKING, owner, transport_attempt])


def prepare_invocation_backing(backing, policy, *, state, workspace, transport_attempt,
                               cli_environment, tool_environment, forbidden, controller_state=None):
    """Bind one preapproved private directory, without authorizing a spawn."""
    if type(transport_attempt) is not str or not transport_attempt:
        raise PolicyViolation("Invocation private backing requires its exact controller authorization")
    ref = invocation_backing_ref(policy.authorization_ref, transport_attempt)
    scope = state if controller_state is None else require_controller_backing_state(controller_state, state)
    selected = require_backing_path(backing, state=scope, provider=policy.provider, kind=policy.kind,
                                    authorization_ref=ref)
    root = selected.parent
    if any(_overlaps(root, canonical_path(str(p))) for p in (workspace, *forbidden)):
        raise PolicyViolation("Invocation private backing overlaps a protected path")
    # The scope cannot carry a second private mount or disguise the selected
    # root, its sibling, or its children as another kind of projection.
    if any(row.purpose == "native_private" or any(_overlaps(root, canonical_path(path))
               for path in (row.source, row.target)) for row in policy.mounts):
        raise PolicyViolation("Invocation private backing permits exactly one controlled projection")
    if any(row.permission == "write" and not Path(row.source).is_relative_to(state)
           for row in policy.mounts):
        raise PolicyViolation("Provider writes require invocation-owned state subdirectories")
    try:
        home = canonical_path(tool_environment["HOME"])
        temporary = canonical_path(tool_environment["TMPDIR"])
        path = tool_environment["PATH"]
        if not isinstance(path, str):
            raise ValueError
        tools = [canonical_path(p) for p in path.split(os.pathsep)]
        if (any(not p.is_relative_to(state) or p == state for p in (home, temporary))
                or any(_overlaps(root, p) for p in (home, temporary, *tools))):
            raise ValueError
        expected_cli, expected_tool = invocation_environment({}, path=tools, home=home, temporary=temporary,
            native={"CODEX_HOME": str(selected)} if policy.kind == "codex" else None)
        if policy.kind == "antigravity":
            # The CLI discovers its own .gemini state below its private home.
            # Do not resolve any host/user profile or carry a real session bus.
            expected_cli["HOME"] = str(selected)
        if expected_tool != tool_environment or expected_cli != cli_environment:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise PolicyViolation("Invocation private backing needs an exact provider-only environment") from None
    return (ProviderMount(source=str(selected), target=str(selected), permission="write", purpose="native_private"),
            digest([ref, policy.provider, policy.kind, backing.identities]))
