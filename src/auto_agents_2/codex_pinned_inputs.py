"""Pin selected native input bytes at the real bubblewrap launch, not a path check."""
import fcntl
import hashlib
import os
import sys
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .errors import PolicyViolation
from .native_executable import ExecutableObservation
from .safe_files import directory_fd

# Linux UAPI values; this project's conda Python does not export these macros.
_F_ADD_SEALS = getattr(fcntl, 'F_ADD_SEALS', 1033)
_F_GET_SEALS = getattr(fcntl, 'F_GET_SEALS', 1034)
_SEALS = 0x1 | 0x2 | 0x4 | 0x8
_O_PATH = getattr(os, 'O_PATH', 0o10000000)
_CLOSER = ('count=$1; shift; while (( count-- )); do fd=$1; shift; '
           'exec {fd}<&- || exit 125; [ ! -e "/proc/self/fd/$fd" ] || exit 125; '
           'done; exec -- "$@"')



def _memfd():
    name, flags = 'aa2-codex-image', 0x1 | 0x2  # MFD_CLOEXEC | MFD_ALLOW_SEALING
    if hasattr(os, 'memfd_create'):
        return os.memfd_create(name, flags)
    # Same libc/Linux feature for conda builds where Python omits the wrapper.
    import ctypes
    create = ctypes.CDLL(None, use_errno=True).memfd_create
    create.argtypes = (ctypes.c_char_p, ctypes.c_uint)
    create.restype = ctypes.c_int
    number = create(name.encode(), flags)
    if number < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return number


def leaf_identity(parent, leaf):
    if (parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700
            or not stat.S_ISREG(leaf.st_mode) or leaf.st_uid != os.geteuid()
            or stat.S_IMODE(leaf.st_mode) != 0o600 or leaf.st_nlink != 1):
        return None
    return (parent.st_dev, parent.st_ino, leaf.st_dev, leaf.st_ino,
            leaf.st_size, leaf.st_mtime_ns, leaf.st_ctime_ns)


def _replace(command, src, dst, replacement):
    """The launch may not retain the original unchecked bind as a second path."""
    matches = [i for i in range(len(command) - 2)
               if command[i:i + 3] == ['--ro-bind', str(src), str(dst)]]
    if len(matches) != 1 or matches[0] >= command.index('--remount-ro'):
        raise PolicyViolation('Pinned Codex input must have exactly one immutable projection')
    i, = matches
    command[i:i + 3] = replacement


def _image(image, keep):
    source = os.open(image.path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    keep.callback(os.close, source)
    ident = ExecutableObservation._identity
    if ident(os.fstat(source)) != image.identity:
        raise PolicyViolation('Approved Codex image changed before it could be pinned')
    sealed = _memfd()
    keep.callback(os.close, sealed)
    observed = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(source, 1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > image.identity[3]:
            raise PolicyViolation('Approved Codex image size changed while pinning')
        observed.update(chunk)
        view = memoryview(chunk)
        while view:
            view = view[os.write(sealed, view):]
    if (observed.hexdigest() != image.sha256 or total != image.identity[3]
            or ident(os.fstat(source)) != image.identity):
        raise PolicyViolation('Approved Codex image bytes changed while pinning')
    return _seal(sealed)


def _seal(fd):
    fcntl.fcntl(fd, _F_ADD_SEALS, _SEALS)
    if fcntl.fcntl(fd, _F_GET_SEALS) != _SEALS:
        raise PolicyViolation("Kernel could not seal the selected native input")
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


def _bytes_file(data, keep):
    fd = _memfd()
    keep.callback(os.close, fd)
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]
    return _seal(fd)


@contextmanager
def pin_codex_inputs(command, images, *, leaf, leaf_target, stamp, frozen_files=()):
    """Pin approved images and the exact auth inode without reading credential bytes.

    The supervisor passes only these input descriptors to bubblewrap. The
    system bubblewrap retains O_PATH after a bind, so a no-profile trusted
    bootstrap inside its projection closes them before exec of the native CLI.
    """
    actual = list(command)
    try:
        if (sys.platform != 'linux' or not stamp or not images or any(type(image) is not ExecutableObservation for image in images)
                or len({image.path for image in images}) != len(images)
                or actual.count('--remount-ro') != 1):
            raise PolicyViolation('Expected exact read-only Codex input anchors')
        with ExitStack() as keep:
            inherited = []
            for image in images:
                fd = _image(image, keep)
                _replace(actual, image.path, image.path, ['--perms', '0555', '--ro-bind-data', str(fd), image.path])
                inherited.append(fd)
            for source, target, data in frozen_files:
                # These are controller-rendered configuration/schema bytes,
                # never a credential or arbitrary native-home input.
                fd = _bytes_file(data, keep)
                _replace(actual, source, target, ['--perms','0400','--ro-bind-data',str(fd),str(target)])
                inherited.append(fd)
            with directory_fd(Path(leaf).parent) as parent:
                fd = os.open(Path(leaf).name, _O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
                keep.callback(os.close, fd)
                if leaf_identity(os.fstat(parent), os.fstat(fd)) != stamp:
                    raise PolicyViolation('Dedicated Codex credential leaf changed before launch')
            _replace(actual, leaf, leaf_target, ['--ro-bind', f'/proc/self/fd/{fd}', str(leaf_target)])
            inherited.append(fd)
            boundary = actual.index('--', actual.index('--remount-ro'))
            if actual[0]!='/usr/bin/bwrap' or not any(actual[i:i+3]==
                    ['--ro-bind','/usr/bin/bash','/usr/bin/bash'] for i in range(boundary-2)):
                raise PolicyViolation('Pinned Codex launch lacks the trusted descriptor-close bootstrap')
            bootstrap = ['/usr/bin/bash','--noprofile','--norc','-c',_CLOSER,'aa2-codex-before-exec',
                         str(len(inherited)),*map(str,inherited)]
            actual[boundary+1:boundary+1] = bootstrap
            yield actual, tuple(inherited)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise PolicyViolation('Exact Codex executable or dedicated credential could not be pinned') from exc
