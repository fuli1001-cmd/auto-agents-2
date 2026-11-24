"""Opaque normal-Linux app-state input for ordinary bwrap argument preparation.

This does not resolve native policies or login readiness and grants no dispatch.
Only directory metadata is checked; no native app-state entry is inspected.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .errors import PolicyViolation
from .native_executable import ExecutableObservation
from .provider_permissions import canonical_path
from .safe_files import directory_fd


_BASE_ENV = frozenset({
    "HOME", "PATH", "TMPDIR", "LANG", "LC_ALL",
    "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})
_HOST_INTERFACES = tuple(map(Path, (
    "/proc", "/dev", "/sys", "/run", "/mnt",
    "/tmp/.X11-unix", "/tmp/.ICE-unix", "/tmp/.XIM-unix", "/tmp/.font-unix",
)))


def _overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def _linux_login():
    if sys.platform != "linux" or os.getuid() == 0 or os.getuid() != os.geteuid():
        raise PolicyViolation("Normal provider projection requires an unprivileged Linux login")
    import pwd

    try:
        return os.getuid(), canonical_path(pwd.getpwuid(os.getuid()).pw_dir)
    except (OSError, KeyError, ValueError):
        raise PolicyViolation("Normal Linux account home cannot be selected") from None


def _configured_codex_home(home):
    # An invocation's child environment cannot supply mount authority. Only the
    # normal controller login's effective CODEX_HOME (or its default) selects it.
    value = os.environ.get("CODEX_HOME")
    if value is None:
        return home / ".codex"
    if value.startswith("~/"):
        value = str(home / value[2:])
    return canonical_path(value)


def normal_app_state(policy, argv, env, *, state, cwd, mounts, forbidden):
    if (policy.version != 2 or not policy.skill_projection or policy.kind not in {"codex", "antigravity"}
            or policy.role not in {"author", "read_only"}):
        raise PolicyViolation("Normal app state needs the ordinary business projection")
    uid, login_home = _linux_login()
    codex = policy.kind == "codex"
    if (env.get("HOME") != str(login_home)
            or set(env) - (_BASE_ENV | ({"CODEX_HOME"} if codex else set()))):
        raise PolicyViolation("Normal provider environment must use only the selected Linux login and transport inputs")
    scratch = [row for row in mounts if row.purpose == "scratch"]
    output = [row for row in mounts if row.purpose == "output"]
    if len(scratch) != 1 or len(output) != 1:
        raise PolicyViolation("Normal provider requires one scratch and output pair")
    tmp = Path(scratch[0].source)
    out = tmp.parent / "out"
    if (tmp.name != "tmp" or tmp.parent.parent != state / "attempts" / policy.run
            or tmp.parent.parent.parent != state / "attempts"
            or scratch[0].permission != "write" or scratch[0].target != env.get("TMPDIR")
            or scratch[0].source != scratch[0].target or not tmp.is_dir()
            or output[0].permission != "write" or output[0].source != str(out)
            or output[0].target != str(out) or not out.is_dir()):
        raise PolicyViolation("Normal provider scratch and output must be its own invocation directories")
    app = _configured_codex_home(login_home) if codex else login_home / ".gemini"
    other_app = login_home / (".gemini" if codex else ".codex")
    if (app == login_home or not app.is_relative_to(login_home)
            or _overlaps(app, other_app) or any(_overlaps(app, root) for root in (state.parent, cwd, *forbidden))
            or any(_overlaps(app, root) for root in _HOST_INTERFACES)
            or codex and env.get("CODEX_HOME", str(login_home / ".codex")) != str(app)):
        raise PolicyViolation("Normal provider app-state path is outside its approved Linux account scope")

    executable = canonical_path(argv[0])
    # Standalone Codex is commonly installed under its own app-state path. The
    # selected release must be projected back over the writable parent, in one
    # immutable same-path mount covering the executable and its colocated deps.
    releases = app / "packages" / "standalone" / "releases"
    release = None
    if codex and executable.is_relative_to(releases) and len(executable.relative_to(releases).parts) > 1:
        release = releases / executable.relative_to(releases).parts[0]
    # A selected Node installation may need its version's interpreter and
    # libraries. Never restore the other versions or the entire .nvm/.local.
    nodes = login_home / ".nvm" / "versions" / "node"
    node = None
    if executable.is_relative_to(nodes) and len(executable.relative_to(nodes).parts) > 1:
        node = nodes / executable.relative_to(nodes).parts[0]
    for row in mounts:
        backing, target = Path(row.source), Path(row.target)
        runtime = row.purpose in {"runtime", "system"}
        if (row.purpose in {"native_private", "native_settings"}
                or any(_overlaps(path, other_app) or path == login_home or login_home.is_relative_to(path)
                       for path in (backing, target))):
            raise PolicyViolation("Normal provider cannot open another app state or the whole Linux home")
        if runtime and (backing != target or row.permission != "read"
                        or any(_overlaps(backing, root) for root in _HOST_INTERFACES)):
            raise PolicyViolation("Normal provider runtime must be same-path, read-only Linux inputs")
        if (any(_overlaps(path, app) for path in (backing, target))
                and not (runtime and backing == target == release)):
            raise PolicyViolation("Normal provider app state overlaps another projection")
        if (runtime and backing.is_relative_to(login_home)
                and backing not in (executable, release)
                and not (node and backing.is_relative_to(node))):
            raise PolicyViolation("Normal provider runtime cannot restore unrelated login home paths")
    if executable.is_relative_to(app) and not any(
            row.purpose == "runtime" and row.source == str(release) and row.target == str(release) for row in mounts):
        raise PolicyViolation("Normal provider executable inside app state requires its immutable release")
    ExecutableObservation.read(str(executable)).require(policy.native_identity)
    try:
        # No iteration, reads, credential checks or persistent path/identity
        # records. A real launch still needs independently qualified ownership
        # and a mount/executable drift strategy; this is argument preparation.
        with directory_fd(app) as fd:
            info = os.fstat(fd)
            if info.st_uid != uid or info.st_mode & 0o022:
                raise ValueError
    except (OSError, ValueError):
        raise PolicyViolation("Normal provider app-state directory is absent, aliased or not owned") from None
    return app
