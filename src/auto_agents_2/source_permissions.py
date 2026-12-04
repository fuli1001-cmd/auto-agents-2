"""Git-visible modes for public source and physical permissions for writeback."""
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .errors import PolicyViolation


@contextmanager
def public_directory(path, private_root=None, *, create=False):
    """Check replaceable ancestors and establish isolation at an owned AA2 directory."""
    path = Path(path).absolute()
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    directory = Path(path.anchor)
    private = False
    try:
        for part in path.parts:
            if part != path.anchor:
                if part == "..":
                    raise PolicyViolation("Public source parent traversal")
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, mode=0o777, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                directory /= part
            info = os.fstat(fd)
            if info.st_uid not in {0, os.geteuid()}:
                raise PolicyViolation("Public source has an untrusted directory owner")
            if not (private or info.st_mode & stat.S_ISVTX) and info.st_mode & 0o022:
                raise PolicyViolation("Public source has an externally writable directory")
            if (private_root is not None and directory.is_relative_to(private_root)
                    and info.st_uid == os.geteuid() and not info.st_mode & 0o077):
                private = True
        yield fd, private
    finally:
        os.close(fd)


def directory_access(path, private_root=None):
    with public_directory(path, private_root) as (_, private):
        return private


def public_mode(mode, *, directory=False, private=False):
    if mode & 0o7000:
        raise PolicyViolation("Public source has special permission bits")
    if not private and mode & 0o022:
        raise PolicyViolation("Public source is externally writable")
    return 0o755 if directory or mode & stat.S_IXUSR else 0o644


def writeback_mode(mode, executable):
    """Preserve the destination's access bits when applying a Git executable change."""
    if executable == bool(mode & stat.S_IXUSR):
        return mode
    if executable:
        return mode | stat.S_IXUSR | ((mode & 0o044) >> 2)
    return mode & ~0o111


def observed_mode(path, info, comparison, private_root=None):
    mode = stat.S_IMODE(info.st_mode)
    if comparison == 1:
        return mode
    if comparison != 2:
        raise PolicyViolation("Unknown public source comparison version")
    private = directory_access(path.parent, private_root)
    if info.st_uid not in {0, os.geteuid()}:
        raise PolicyViolation("Public source has an untrusted owner")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise PolicyViolation("Public source must be a single-link regular file")
    return public_mode(mode, directory=stat.S_ISDIR(info.st_mode), private=private)
