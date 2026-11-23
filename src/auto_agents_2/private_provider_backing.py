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
from .provider_permissions import canonical_path
from .safe_files import directory_fd

_KINDS = frozenset({"codex", "antigravity"})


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
