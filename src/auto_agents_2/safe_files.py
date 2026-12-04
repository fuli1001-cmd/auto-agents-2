"""Descriptor-based reads of files produced across a sandbox boundary."""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def directory_fd(path: Path, *, create=False):
    path = path.absolute()
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:]:
            if part == "..":
                raise ValueError("Parent traversal is not a safe directory")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def regular_exists(parent, name):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected an owned regular file")
    return True


def write_regular(parent, name, value, *, mode=None, create_mode=None, expected=None):
    """Atomically replace a leaf through an already validated parent descriptor."""
    from .util import identifier
    regular_exists(parent, name)
    if create_mode is not None and mode is not None:
        raise ValueError("Exclusive creation and replacement modes are mutually exclusive")
    requested = create_mode if create_mode is not None else mode
    temporary = identifier(".write")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600 if requested is None else requested, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if mode is not None:
                os.fchmod(fd, mode)
            elif create_mode is not None:
                from .source_permissions import public_mode
                result = public_mode(stat.S_IMODE(os.fstat(fd).st_mode))
                if (result == 0o755) != bool(create_mode & stat.S_IXUSR):
                    raise ValueError("Destination creation policy prevents the accepted executable mode")
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None:
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_ctime_ns) != (
                    expected.st_dev, expected.st_ino, expected.st_ctime_ns):
                raise ValueError("File changed during atomic replacement")
        if create_mode is not None:
            # Atomic no-replace installation of a newly created public file.
            from ctypes import CDLL, get_errno

            if CDLL(None, use_errno=True).renameat2(parent, os.fsencode(temporary), parent, os.fsencode(name), 1):
                error = get_errno()
                raise OSError(error, os.strerror(error))
        else:
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass


def regular_file(parent, name):
    if not name or Path(name).name != name or name in {".", ".."}:
        raise ValueError("Expected a single filename")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_regular(path: Path, limit: int) -> bytes:
    """Read one bounded, regular file without following any path component links."""
    with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
        if os.fstat(stream.fileno()).st_size > limit:
            raise ValueError("File exceeds the supported size")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("File exceeds the supported size")
        return data


def regular_files(directory: Path):
    """Yield open files; directory and leaf links are rejected, never traversed."""
    def visit(parent, prefix):
        for name in sorted(os.listdir(parent)):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            relative = prefix / name
            if stat.S_ISDIR(info.st_mode):
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    yield from visit(fd, relative)
                finally:
                    os.close(fd)
            else:
                with regular_file(parent, name) as stream:
                    yield relative.as_posix(), stream
    with directory_fd(directory) as parent:
        yield from visit(parent, Path())
