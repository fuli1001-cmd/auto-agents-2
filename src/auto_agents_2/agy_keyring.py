"""Opaque, dedicated Linux Secret Service for the protected AGY client only."""
import os
import re
import socket
import stat
import struct
import subprocess
from pathlib import Path

from .errors import PolicyViolation
from .provider_permissions import ProviderMount, canonical_path, invocation_environment
from .safe_files import directory_fd
from .util import digest

ADDRESS = 'DBUS_SESSION_BUS_ADDRESS'
DIRECTORY = 'agy_keyring_ipc'
BUS_PID = 'agy_keyring_bus_pid'
SERVICE_PID = 'agy_keyring_service_pid'
IDENTITY = 'agy_keyring_identity'
MARKERS = frozenset({DIRECTORY, BUS_PID, SERVICE_PID, IDENTITY})
BASE_ENV = frozenset({'PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_GLOBAL'})
GDBUS = '/usr/bin/gdbus'
DBUS_DAEMON = '/usr/bin/dbus-daemon'
KEYRING = '/usr/bin/gnome-keyring-daemon'
SERVICE = 'org.freedesktop.secrets'
DBUS = 'org.freedesktop.DBus'
SERVICE_PATH = '/org/freedesktop/secrets'


def _path(directory):
    directory = canonical_path(str(directory))
    target = str(directory / 'bus')
    if directory.name != 'ipc' or len(target.encode()) > 103 or not re.fullmatch(r'/[A-Za-z0-9_./-]+', target):
        raise PolicyViolation('AGY requires an exact private pathname keyring socket')
    return directory, 'unix:path=' + target


def private_bus_config(directory):
    """A process-local D-Bus configuration; no session service activation or host includes."""
    _, address = _path(directory)
    return (f'<busconfig><type>session</type><listen>{address}</listen><auth>EXTERNAL</auth>'
            '<policy context="default"><allow send_destination="*"/><allow receive_sender="*"/>'
            '<allow own="org.freedesktop.secrets"/></policy></busconfig>\n')


def _socket_identity(directory):
    with directory_fd(directory) as fd, directory_fd(directory.parent) as parent_fd:
        root, info = os.fstat(parent_fd), os.fstat(fd)
        if any(x.st_uid != os.geteuid() or stat.S_IMODE(x.st_mode) != 0o700 for x in (root, info)):
            raise PolicyViolation('AGY keyring directory must be private and controller-owned')
        if set(os.listdir(fd)) != {'bus'}:
            raise PolicyViolation('AGY keyring projection needs its single opaque socket only')
        sock = os.stat('bus', dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISSOCK(sock.st_mode) or sock.st_uid != os.geteuid() or sock.st_nlink != 1:
            raise PolicyViolation('AGY keyring endpoint is not its exact opaque socket')
        return [[x.st_dev, x.st_ino, x.st_uid, x.st_mode] for x in (root, info, sock)]


def _call(address, destination, object_path, method, *arguments):
    # No inherited address, environment, stderr, or Secret Service payloads.
    result = subprocess.run([GDBUS, 'call', '--address', address, '--dest', destination, '--object-path',
                             object_path, '--method', method, *arguments],
                            env={'LANG': 'C'}, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, text=True, timeout=3, check=True)
    return result.stdout.strip()


def _probe(directory, bus_pid, service_pid):
    directory, address = _path(directory)
    if any(type(pid) is not int or pid <= 1 for pid in (bus_pid, service_pid)) or bus_pid == service_pid:
        raise PolicyViolation('AGY keyring requires its managed bus and service processes')
    try:
        from .sandbox import process_start

        before = _socket_identity(directory)
        starts = [process_start(pid) for pid in (bus_pid, service_pid)]
        if not all(starts):
            raise PolicyViolation('AGY private keyring process identity is unavailable')
        for pid, program in ((bus_pid, DBUS_DAEMON), (service_pid, KEYRING)):
            if Path(f'/proc/{pid}/exe').resolve(strict=True) != Path(program).resolve(strict=True):
                raise PolicyViolation('AGY keyring process differs from its registered packaged daemon')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(1)
            peer.connect(str(directory / 'bus'))
            pid, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if (pid, uid) != (bus_pid, os.geteuid()):
                raise PolicyViolation('AGY private socket is not served by its registered local bus')
        def bus(method, *args):
            return _call(address, DBUS, '/org/freedesktop/DBus', DBUS + '.' + method, *args)
        bus_id = re.fullmatch(r"\('([0-9a-f]{32})',\)", bus('GetId'))
        # Ask the bus, not the service, to avoid activating an unrelated or stopped keyring.
        owner = re.fullmatch(r"\('(:[0-9]+\.[0-9]+)',\)", bus('GetNameOwner', SERVICE))
        if (not bus_id or not owner
                or bus('GetConnectionUnixProcessID', owner[1]) != f'(uint32 {service_pid},)'
                or bus('GetConnectionUnixUser', owner[1]) != f'(uint32 {os.geteuid()},)'):
            raise PolicyViolation('AGY keyring service identity is not the registered private daemon')
        alias = re.fullmatch(r"\(objectpath '(/org/freedesktop/secrets/collection/[A-Za-z0-9_]+)',\)",
                            _call(address, owner[1], SERVICE_PATH, 'org.freedesktop.Secret.Service.ReadAlias', 'default'))
        if not alias or alias[1].endswith('/session'):
            raise PolicyViolation('AGY keyring requires its persistent default collection')
        locked = _call(address, owner[1], alias[1], DBUS + '.Properties.Get',
                       'org.freedesktop.Secret.Collection', 'Locked')
        if locked != '(<false>,)':
            raise PolicyViolation('AGY private keyring is locked or not ready; no automatic unlock')
        if (before != _socket_identity(directory) or bus('GetNameOwner', SERVICE) != owner[0]
                or starts != [process_start(pid) for pid in (bus_pid, service_pid)]):
            raise PolicyViolation('AGY private keyring changed during readiness check')
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise PolicyViolation('AGY private keyring is unavailable; no host or file-auth fallback') from exc
    return digest([before, bus_id[1], owner[1], bus_pid, service_pid, starts, alias[1]])


def _require_projection(policy, directory, env):
    realm = directory.parent
    socket_mount = ProviderMount(source=str(directory), target=str(directory), permission='read', purpose='native_private')
    if policy.mounts.count(socket_mount) != 1 or any(
            any(p.is_relative_to(realm) or realm.is_relative_to(p) for p in map(Path, (row.source, row.target)))
            for row in policy.mounts if row != socket_mount):
        raise PolicyViolation('AGY may project only its socket directory, never keyring backing data')
    home, temp = (canonical_path(env[k]) for k in ('HOME', 'TMPDIR'))
    sources = [Path(row.target) for row in policy.mounts if row.purpose == 'source']
    def overlaps(a, b):
        return a.is_relative_to(b) or b.is_relative_to(a)
    if (len(sources) != 1 or overlaps(home, temp) or any(overlaps(p, sources[0]) for p in (home, temp))):
        raise PolicyViolation('AGY client HOME and scratch must be separate from the candidate')
    home_mount = ProviderMount(source=str(home), target=str(home), permission='write', purpose='native_private')
    temp_mount = ProviderMount(source=str(temp), target=str(temp), permission='write', purpose='scratch')
    if policy.mounts.count(home_mount) != 1 or policy.mounts.count(temp_mount) != 1:
        raise PolicyViolation('AGY needs exact controller-private HOME and separate scratch mounts')
    legacy = home / '.gemini/antigravity-cli/antigravity-oauth-token'
    for row in policy.mounts:
        target = Path(row.target)
        if row != home_mount and target.is_relative_to(home) and (
                row.permission != 'read' or row.purpose != 'native_settings' or overlaps(target, legacy)):
            raise PolicyViolation('AGY private HOME cannot project legacy file authentication or another tree')
    try:
        for folder in (home, temp):
            with directory_fd(folder) as fd:
                info = os.fstat(fd)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise PolicyViolation('AGY client HOME and scratch must be controller-owned 0700 directories')
        with directory_fd(legacy.parent) as parent:
            try:
                os.stat(legacy.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise PolicyViolation('AGY keyring route refuses legacy file authentication')
    except FileNotFoundError:
        # HOME/TMPDIR were checked above; absence of the legacy subdirectories
        # is normal on new native homes. Other errors are not an absence proof.
        if not home.is_dir() or not temp.is_dir():
            raise PolicyViolation('AGY client HOME or scratch is missing') from None
    except OSError as exc:
        raise PolicyViolation('AGY private HOME or scratch is not an exact safe directory') from exc


def _require_environment(base):
    if set(base) != BASE_ENV or any(type(value) is not str for value in base.values()):
        raise PolicyViolation('AGY protected launch cannot carry inherited or credential-bearing environment')
    _, expected = invocation_environment({}, path=base['PATH'].split(os.pathsep),
                                         home=base['HOME'], temporary=base['TMPDIR'])
    if base != expected:
        raise PolicyViolation('AGY protected launch needs the exact controller-built environment')


def bind_keyring(policy, base_environment, directory, bus_pid, service_pid):
    """Prepare an exact controller-owned launch input; never starts or admits AGY."""
    if policy.kind != 'antigravity' or policy.version != 2 or MARKERS.intersection(policy.native_identity):
        raise PolicyViolation('AGY needs its original unbound protected launch policy')
    _require_environment(base_environment)
    directory, address = _path(directory)
    snapshot = _probe(directory, bus_pid, service_pid)
    env = {**base_environment, ADDRESS: address}
    mount = ProviderMount(source=str(directory), target=str(directory), permission='read', purpose='native_private')
    bound = policy.model_copy(update={'native_identity': {**policy.native_identity, DIRECTORY: str(directory),
        BUS_PID: str(bus_pid), SERVICE_PID: str(service_pid), IDENTITY: snapshot}, 'mounts': [*policy.mounts, mount],
        'cli_environment_hash': digest(env)})
    _require_projection(bound, directory, env)
    return bound, env


def require_keyring(policy, env):
    """Identical availability and projection check for managed start and resume."""
    values = policy.native_identity
    if (policy.kind != 'antigravity' or policy.version != 2 or not MARKERS <= values.keys()
            or set(env) - (BASE_ENV | {ADDRESS}) or digest(env) != policy.cli_environment_hash
            or not all(re.fullmatch(r'[1-9][0-9]{0,10}', values[key]) for key in (BUS_PID, SERVICE_PID))):
        raise PolicyViolation('AGY protected launch requires its dedicated keyring and no credential environment')
    _require_environment({key: val for key, val in env.items() if key != ADDRESS})
    directory, address = _path(values[DIRECTORY])
    if env.get(ADDRESS) != address:
        raise PolicyViolation('AGY protected launch cannot use a host or alternate keyring address')
    _require_projection(policy, directory, env)
    if _probe(directory, int(values[BUS_PID]), int(values[SERVICE_PID])) != values[IDENTITY]:
        raise PolicyViolation('AGY dedicated keyring binding changed; no dispatch')
