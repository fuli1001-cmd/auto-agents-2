"""Controller-observed executable identity, independent of version labels."""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .errors import PolicyViolation


@dataclass(frozen=True)
class ExecutableObservation:
    path: str
    sha256: str
    identity: tuple[int, ...]

    @staticmethod
    def _identity(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    @classmethod
    def read(cls, selected):
        """Read only the selected executable. Do not execute recovery or version probes."""
        try:
            path = Path(selected).resolve(strict=True)
            if not path.is_absolute():
                raise ValueError
            descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
                    raise ValueError
                identity = cls._identity(info)
                checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
                if (cls._identity(os.fstat(stream.fileno())) != identity
                        or cls._identity(path.stat(follow_symlinks=False)) != identity
                        or Path(selected).resolve(strict=True) != path):
                    raise ValueError
            return cls(str(path), checksum, identity)
        except (OSError, ValueError, TypeError) as exc:
            raise PolicyViolation('Selected native executable cannot be observed without drift') from exc

    def require(self, native_identity):
        """Check the current concrete executable, not a claimed version or support flag."""
        if (native_identity.get('executable') != self.path
                or native_identity.get('executable_sha256') != self.sha256):
            raise PolicyViolation('Selected native executable observation is missing or changed')
