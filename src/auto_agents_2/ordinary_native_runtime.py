"""Opaque normal-Linux app-state input for ordinary bwrap argument preparation.

This does not resolve native policies or login readiness and grants no dispatch.
Only the explicit Codex reviewer compatibility check reads selected settings.
Authentication, sessions and unrelated app-state entries are not inspected.
"""

from __future__ import annotations

import os
import platform
import re
import stat
import sys
import sysconfig
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .config import validate_extra_args
from .errors import ConfigurationError, PolicyViolation, ToolchainUnavailable
from .native_executable import ExecutableObservation
from .provider_permissions import ProviderMount, canonical_path, invocation_environment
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


_RESOLVER = Path("/etc/resolv.conf")


def _resolver():
    try:
        value = _RESOLVER.resolve(strict=True)
        if value not in {_RESOLVER, Path("/mnt/wsl/resolv.conf")} or not stat.S_ISREG(value.lstat().st_mode):
            raise ValueError
        return value
    except (OSError, RuntimeError, ValueError):
        raise PolicyViolation("Ordinary native runtime has no supported Linux resolver") from None



def is_linux_resolver_mount(row):
    return (row.purpose == "system" and row.permission == "read" and row.target == str(_RESOLVER)
            and row.source == str(_resolver()))

def selected_linux_executable(selected):
    """Resolve the selected symlink only, never fall back to another installation."""
    try:
        target = Path(selected).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise PolicyViolation("Selected ordinary Linux executable is unavailable") from None
    if any(_overlaps(target, root) for root in _HOST_INTERFACES):
        raise PolicyViolation("Select the installed Linux provider, not an executable under a host mount")
    observed = ExecutableObservation.read(str(target))
    if Path(selected).resolve(strict=True) != target:
        raise PolicyViolation("Selected ordinary Linux executable alias changed")
    return observed


def _linux_elf(path):
    machine = {"x86_64": 62, "aarch64": 183}.get(platform.machine())
    try:
        with path.open("rb") as stream:
            head = stream.read(20)
        return (len(head) == 20 and head[:6] == b"\x7fELF\x02\x01" and machine is not None
                and int.from_bytes(head[18:20], "little") == machine)
    except OSError:
        return False


def _system_rows():
    multiarch = sysconfig.get_config_var("MULTIARCH")
    if multiarch not in {"x86_64-linux-gnu", "aarch64-linux-gnu"}:
        raise PolicyViolation("Ordinary native provider has no supported Linux loader layout")
    paths = [Path("/usr/bin"), Path("/usr/lib") / multiarch, Path("/etc/hosts"),
             Path("/etc/nsswitch.conf"), Path("/etc/ssl/certs/ca-certificates.crt")]
    links = {}
    library_paths = {"/lib": Path("/usr/lib"), "/lib64": Path("/usr/lib64"), "/bin": Path("/usr/bin")}
    for alias, target in library_paths.items():
        path = Path(alias)
        if not path.is_symlink():
            continue
        if path.resolve(strict=True) != target:
            raise PolicyViolation("Ordinary native provider has an unsupported Linux runtime alias")
        links[alias] = str(target)
        if alias == "/lib64":
            paths.append(target)
    if any(not p.exists() or p != p.resolve() for p in paths):
        raise PolicyViolation("Ordinary native provider has a missing or aliased Linux system input")
    return [ProviderMount(source=str(p), target=str(p), permission="read", purpose="system") for p in paths
            ] + [ProviderMount(source=str(_resolver()), target=str(_RESOLVER), permission="read", purpose="system")], links


def _codex_review_mode_is_compatible(workspace, app, profile):
    if os.path.lexists(workspace / ".codex" / "config.toml") or not os.path.lexists(app / "config.toml"):
        return False
    from .transports import native_input_bytes

    try:
        config = tomllib.loads(native_input_bytes(app / "config.toml", optional=True).decode())
        if profile:
            if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", profile)
                    or profile in config.get("profiles", {})):
                return False
            selected = tomllib.loads(native_input_bytes(app / (profile + ".config.toml")).decode())
            if selected.keys() - {"model", "model_reasoning_effort", "model_provider", "service_tier"}:
                return False
    except (ConfigurationError, PolicyViolation, TypeError, ValueError):
        return False
    return (config.get("sandbox_mode") == "workspace-write"
            and not config.keys() & {"permissions", "default_permissions", "sandbox_read_only"})


def _codex_review_argv(ticket, effective, app, argv):
    """Narrow a legacy writable default while preserving the selected model profile."""
    if (ticket.kind, ticket.role) != ("codex", "read_only"):
        return argv
    try:
        validate_extra_args(effective["args"], kind="codex", model_selection_only=True)
    except ConfigurationError:
        return argv
    if not _codex_review_mode_is_compatible(ticket.workspace, app, effective["native_profile"]):
        return argv
    return (*argv[:2], "-s", "read-only", *argv[2:])


def selected_node_interpreter(target, command_path, *, home=None):
    """Resolve the wrapper dependency used by the ordinary Linux launch."""
    if _linux_elf(target):
        return None
    from .toolchain import interpreter_requirement

    if home is None:
        _, home = _linux_login()
    nodes = home / ".nvm" / "versions" / "node"
    if not target.is_relative_to(nodes) or len(target.relative_to(nodes).parts) < 2:
        raise PolicyViolation("Ordinary provider wrapper has no supported exact Linux Node release")
    version = nodes / target.relative_to(nodes).parts[0]
    expected_interpreter = version / "bin" / "node"
    try:
        selected = interpreter_requirement(target, {"PATH": command_path})
        interpreter = Path(selected).resolve(strict=True) if selected is not None else None
    except (ToolchainUnavailable, OSError, RuntimeError, ValueError):
        raise PolicyViolation("Selected ordinary Node interpreter is unavailable") from None
    if interpreter != expected_interpreter or not _linux_elf(expected_interpreter):
        raise PolicyViolation("Ordinary provider wrapper does not use its selected Linux Node version")
    return expected_interpreter


def prepare_adapter_inputs(ticket, effective, business, argv):
    """Compile only built-in native runtime dependencies and scoped transport variables."""
    if (ticket.kind not in {"codex", "antigravity"} or effective["kind"] != ticket.kind
            or not argv or argv[0] != effective["binary"]):
        raise PolicyViolation("Ordinary native projection requires the selected built-in executable")
    _, home = _linux_login()
    executable = selected_linux_executable(effective["binary"])
    target = Path(executable.path)
    app = _configured_codex_home(home) if ticket.kind == "codex" else home / ".gemini"
    system, links = _system_rows()
    runtime = []
    path = [Path("/usr/bin")]
    releases = app / "packages" / "standalone" / "releases"
    interpreter = selected_node_interpreter(target, effective["command_path"], home=home)
    if interpreter is not None:
        runtime.append(interpreter.parent.parent)
        path.insert(0, interpreter.parent)
    elif ticket.kind == "codex" and target.is_relative_to(releases):
        relative = target.relative_to(releases)
        if len(relative.parts) < 2:
            raise PolicyViolation("Ordinary Codex requires its own immutable executable release")
        runtime.append(releases / relative.parts[0])
    elif not any(target.is_relative_to(Path(row.source)) for row in system):
        runtime.append(target)
    scratch, = (Path(row.source) for row in business.mounts if row.purpose == "scratch")
    env, _ = invocation_environment(os.environ, path=path, home=home, temporary=scratch,
                                           native={"CODEX_HOME": str(app)} if ticket.kind == "codex" else None)
    # Keep approvals and writer settings; align a known Codex writable default
    # with the outer review-only projection without weakening either boundary.
    argv = _codex_review_argv(ticket, effective, app, argv)
    if business.purpose == "metadata_correction" and business.stage == "provider_research":
        from .research_interruption import CHILD, classification_operation
        if business.operation == CHILD or classification_operation(business.operation):
            if ticket.kind != "codex" or ticket.role != "read_only" or argv[-1] != "-":
                raise PolicyViolation("Interrupted research indexing requires a read-only Codex request")
            argv = (*argv[:-1], "-c", 'web_search="disabled"', "-")
    mounts = [*business.mounts, *system, *(ProviderMount(source=str(p), target=str(p), permission="read",
                       purpose="runtime") for p in runtime)]
    return (str(target), *argv[1:]), env, business.model_copy(update={
        "mounts": mounts, "runtime_links": links,
        "native_identity": {"executable": executable.path, "executable_sha256": executable.sha256},
        "backend": "ordinary-normal-linux",
    })


def _identity(path, *, dependency):
    try:
        info = canonical_path(str(path)).lstat()
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError
        base = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)
        return base + ((info.st_size, info.st_mtime_ns, info.st_ctime_ns) if dependency else ())
    except (OSError, RuntimeError, ValueError):
        raise PolicyViolation("Selected ordinary projection input is unavailable or changed") from None


@dataclass(frozen=True)
class NativeProjectionBinding:
    """Exact args-only compiler output and selected input identities, not launch authority."""
    command: tuple[str, ...]
    paths: tuple[Path, ...]
    selected_binary: str
    executable: ExecutableObservation
    sandbox: ExecutableObservation
    opaque_app: Path
    kind: str
    resolver: Path
    rows: tuple[tuple[Path, bool, tuple], ...]
    review_mode: tuple[Path, str] | None

    def require(self, runner, command, paths):
        _, home = _linux_login()
        app = _configured_codex_home(home) if self.kind == "codex" else home / ".gemini"
        if (tuple(command) != self.command or tuple(paths) != self.paths or runner.test_unconfined
                or runner.binary != self.command[0] or app != self.opaque_app or _resolver() != self.resolver
                or selected_linux_executable(self.selected_binary) != self.executable
                or ExecutableObservation.read(self.command[0]) != self.sandbox
                or any(_identity(path, dependency=dep) != identity for path, dep, identity in self.rows)):
            raise PolicyViolation("Ordinary native runtime or projection changed before subprocess creation")
        if self.review_mode is not None:
            workspace, profile = self.review_mode
            if not _codex_review_mode_is_compatible(workspace, app, profile):
                raise PolicyViolation("Codex review settings changed before subprocess creation")


def bind_projection(runner, argv, cwd, env, policy, *, selected_binary):
    """Use the normal app-state compiler and freeze the validated mount/dependency plan."""
    argv = tuple(argv)
    executable = selected_linux_executable(selected_binary)
    if not argv or argv[0] != executable.path:
        raise PolicyViolation("Ordinary native projection does not launch the selected executable")
    _, home = _linux_login()
    app = _configured_codex_home(home) if policy.kind == "codex" else home / ".gemini"
    resolver = _resolver()
    sources = tuple(dict.fromkeys((Path(row.source), row.purpose in {"runtime", "system"}) for row in policy.mounts))
    rows = tuple((path, dep, _identity(path, dependency=dep)) for path, dep in (*sources, (app, False)))
    command = tuple(runner.prepare_normal_native_projection(argv, cwd, env, policy))
    if command[-len(argv)-1:] != ("--", *argv) or command[0] != runner.binary:
        raise PolicyViolation("Normal native compiler returned a different executable command")
    sandbox = ExecutableObservation.read(command[0])
    review_mode = None
    if (policy.kind, policy.role, argv[1:4]) == ("codex", "read_only", ("exec", "-s", "read-only")):
        profile = argv[5] if argv[4:5] == ("-p",) else ""
        review_mode = (cwd, profile)
    return NativeProjectionBinding(command, tuple(dict.fromkeys(path for path, _ in sources)),
                                   selected_binary, executable, sandbox, app, policy.kind, resolver, rows, review_mode)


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
        resolver_alias = is_linux_resolver_mount(row)
        if runtime and (row.permission != "read" or not resolver_alias and (backing != target
                        or any(_overlaps(backing, root) for root in _HOST_INTERFACES))):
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
