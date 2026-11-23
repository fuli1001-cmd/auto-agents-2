"""Bounded first-party local status only; never a readiness or dispatch grant."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

from .errors import AA2Error
from .managed_process import spawn_managed
from .native_executable import ExecutableObservation
from .private_provider_backing import CODEX_AUTH_STORE, CODEX_AUTH_STORE_KEY
from .provider_permissions import ProviderInvocationPolicy, ProviderMount, canonical_path, invocation_environment
from .safe_files import directory_fd, regular_file
from .sandbox import SandboxRunner
from .util import digest

# The local owner/operator approves a protected official package install root
# (not project config, a version allowlist, or an OAuth record). Exact bytes
# are observed for each check; an owner-installed update at the same canonical
# package root needs no new OAuth or per-version approval.
EXECUTABLE_RECORD = "codex-local-status-executable.json"
_PACKAGE_ENTRY = Path("vendor/x86_64-unknown-linux-musl/bin/codex")
_STATUS_TIMEOUT = 10
_OUTPUT_LIMIT = 2048


def _approved_executable(controller_state: Path, configured: str, project_state: Path) -> ExecutableObservation | None:
    try:
        with directory_fd(controller_state) as folder, regular_file(folder, EXECUTABLE_RECORD) as stream:
            parent, info = os.fstat(folder), os.fstat(stream.fileno())
            if (parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700
                    or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1 or info.st_size > _OUTPUT_LIMIT):
                return None
            raw = stream.read(_OUTPUT_LIMIT + 1)
        if len(raw) > _OUTPUT_LIMIT:
            return None
        record = json.loads(raw)
        if (type(record) is not dict or set(record) != {"version", "package_root"}
                or type(record["version"]) is not int or record["version"] != 1
                or type(record["package_root"]) is not str
                or controller_state.parent.name != "state" or controller_state.parent.parent.name != ".local"):
            return None
        package = canonical_path(record["package_root"])
        home = controller_state.parents[2]
        entry = package / _PACKAGE_ENTRY
        if (package.name != "codex-linux-x64" or package.parent.name != "@openai"
                or package.parent.parent.name != "node_modules" or not package.is_relative_to(home)
                or configured != str(entry) or canonical_path(configured) != entry
                or package.is_relative_to(project_state.parent) or project_state.parent.is_relative_to(package)
                or package.is_relative_to(controller_state)):
            return None
        # Project execution cannot write this outer trust anchor. Reject any
        # movable/untrusted component; concrete executable is re-observed after status.
        current = entry
        while current.is_relative_to(home):
            row = current.lstat()
            if (row.st_uid != os.geteuid() or stat.S_IMODE(row.st_mode) & 0o022
                    or (current == entry and (not stat.S_ISREG(row.st_mode) or row.st_nlink != 1))
                    or (current != entry and not stat.S_ISDIR(row.st_mode))):
                return None
            current = current.parent
        return ExecutableObservation.read(entry)
    except (AA2Error, OSError, TypeError, ValueError):
        return None


def _leaf_stamp(path: Path):
    with directory_fd(path.parent) as folder:
        parent = os.fstat(folder)
        leaf = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
    if (parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700
            or not stat.S_ISREG(leaf.st_mode) or leaf.st_uid != os.geteuid()
            or stat.S_IMODE(leaf.st_mode) != 0o600 or leaf.st_nlink != 1):
        return None
    return (parent.st_dev, parent.st_ino, leaf.st_dev, leaf.st_ino, leaf.st_size, leaf.st_mtime_ns, leaf.st_ctime_ns)


async def _bounded(stream):
    try:
        await stream.readexactly(_OUTPUT_LIMIT + 1)
    except asyncio.IncompleteReadError as exc:
        return exc.partial
    return None


async def codex_local_session_recognized(controller_state: Path, private: Path, configured: str,
                                         project_state: Path) -> bool:
    """Parse one exact native status, with only its authorized real leaf read-only."""
    executable = _approved_executable(controller_state, configured, project_state)
    if executable is None:
        return False
    leaf = private / "auth.json"
    lab = None
    try:
        stamp = _leaf_stamp(leaf)
        if stamp is None:
            return False
        lab = Path(tempfile.mkdtemp(prefix="aa2-codex-local-status-", dir="/tmp"))
        work, state = lab / "empty-cwd", lab / "state"
        work.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        cli, tools = invocation_environment({}, path=[Path("/usr/bin")], home=work, temporary=work,
                                            native={"CODEX_HOME": str(private)})
        argv = (executable.path, "login", "-c", f'{CODEX_AUTH_STORE_KEY}="{CODEX_AUTH_STORE}"', "status")
        mounts = [ProviderMount(source=str(path), target=str(path), permission="read", purpose=purpose)
                  for path, purpose in ((work, "source"), (Path(executable.path), "runtime"), (leaf, "native_private"))]
        policy = ProviderInvocationPolicy(version=2, role="read_only", stage="review", purpose="local_login_status_only",
            run="codex-local-status", operation="no-model", attempt="single-local-status", access_hash=digest("no-task"),
            provider="codex", kind="codex", model="no-model", effort="", base_config=digest("no-profile"),
            native_identity={"executable": executable.path, "executable_sha256": executable.sha256}, mounts=mounts,
            cli_environment_hash=digest(cli), tool_environment_hash=digest(tools), tools=[], backend="codex-local-status",
            constraints_hash=digest("leaf-only-readonly-no-network"), authorization_ref=digest(executable.sha256))
        runner = SandboxRunner(state, binary="/usr/bin/bwrap")
        if _leaf_stamp(leaf) != stamp:
            return False
        command = await runner._prepare_provider_projection(argv, work, cli, policy, forbidden=(project_state.parent,))
        command.insert(1, "--unshare-net")
        child = None
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT):
                child = await spawn_managed(command, work, cli, state, [Path(row.source) for row in mounts])
                child.stdin.close()
                stdout, stderr, exit_code = await asyncio.gather(
                    _bounded(child.stdout), _bounded(child.stderr), child.wait())
            recognized = (exit_code == 0 and stdout is not None and stderr is not None
                          and b"Logged in using ChatGPT" in (stdout + b"\n" + stderr).splitlines())
        finally:
            if child is not None:
                await runner.stop(child)
        return (recognized and child.cleanup_confirmed and _leaf_stamp(leaf) == stamp
                and _approved_executable(controller_state, configured, project_state) == executable)
    except (AA2Error, OSError, TypeError, ValueError):
        return False
    finally:
        # A failed supervisor may have retained its owned process receipt.
        # Do not discard that evidence or touch the selected backing.
        if lab is not None and not any((lab / "state/processes").glob("*.json")):
            shutil.rmtree(lab, ignore_errors=True)
