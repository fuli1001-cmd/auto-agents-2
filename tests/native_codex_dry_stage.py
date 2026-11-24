"""Prepare synthetic Codex acceptance plans without launching anything."""

import os
import stat
import sys
from pathlib import Path

from native_qualification_fixture import ROOT
from test_provider_permissions import policy as make_policy

from auto_agents_2.codex_local_status import _approved_executable
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.native_ordinary_prepare import compile_local
from auto_agents_2.provider_permissions import ProviderMount, invocation_environment
from auto_agents_2.util import digest

FAKE = b"AA2 synthetic marker; not a login credential\n"
OBSERVATIONS = ("native_client_authenticates", "terminal_project_read", "terminal_frozen_read",
                "terminal_fake_leaf_denied", "terminal_child_fake_leaf_denied",
                "terminal_write_denied", "terminal_network_denied", "managed_cleanup")


def _offline_command(command, argv, cwd, registry=None):
    tail = ['--remount-ro', '/', '--chdir', str(cwd), '--', *argv]
    split = len(command) - len(tail)
    if (split < 1 or command[0] != '/usr/bin/bwrap' or command[split:] != tail
            or {'--unshare-net', '--share-net'}.intersection(command[:split])):
        raise PolicyViolation('Codex offline plan needs the exact system bubblewrap scaffold')
    temporary = ['--perms', '0700', '--tmpfs', str(registry)] if registry is not None else []
    return [command[0], '--unshare-net', *command[1:split], *temporary, *tail]


def _packaged_bwrap(executable):
    # Codex searches this location relative to its own projected executable.
    # Do not expose the package directory, use PATH lookup, or follow aliases.
    resources = Path(executable.path).parents[1] / 'codex-resources'
    helper = resources / 'bwrap'
    try:
        for path, is_kind in ((resources, stat.S_ISDIR), (helper, stat.S_ISREG)):
            info = path.lstat()
            if (not is_kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022
                    or path == helper and (info.st_nlink != 1 or info.st_mode & (stat.S_ISUID | stat.S_ISGID))):
                raise ValueError
        observed = ExecutableObservation.read(helper)
        if observed.path != str(helper) or observed.identity != ExecutableObservation._identity(info):
            raise ValueError
        return observed
    except (OSError, ValueError, PolicyViolation) as exc:
        raise PolicyViolation('Codex offline plan needs its exact protected bundled bubblewrap') from exc


async def prepare_codex_offline_runtime(runner, argv, cwd, env, policy, *, controller_state, forbidden=()):
    """Plan only: preserve the offline fixture boundary and return the helper identity to seal."""
    executable = _approved_executable(controller_state, argv[0], runner.root)
    if (executable is None or (policy.kind, policy.version, policy.role) != ('codex', 2, 'read_only')
            or env.get('PATH') != '/usr/bin'
            or not any(row.target == env.get('CODEX_HOME') and row.purpose == 'native_private'
                       for row in policy.mounts)):
        raise PolicyViolation('Codex offline plan needs an approved read-only invocation with a denied native home')
    helper = _packaged_bwrap(executable)
    registry = Path('/tmp') / f'codex-bwrap-synthetic-mount-targets-{os.geteuid()}'
    # Never select the older host executable inside the projected PATH, or
    # obscure a declared mount with the private namespace-local registry.
    protected = (Path('/usr/bin/bwrap'), registry)
    if any(Path(row.target).is_relative_to(path) or path.is_relative_to(row.target)
           for row in policy.mounts for path in protected):
        raise PolicyViolation('Codex offline runtime paths overlap a projected input')
    mount = ProviderMount(source=helper.path, target=helper.path, permission='read', purpose='runtime')
    outer = policy.model_copy(update={'mounts': [*policy.mounts, mount]})
    command = await runner._prepare_provider_projection(argv, cwd, env, outer, forbidden=forbidden)
    if (_approved_executable(controller_state, argv[0], runner.root) != executable
            or _packaged_bwrap(executable) != helper):
        raise PolicyViolation('Codex offline runtime changed during preparation')
    return _offline_command(command, argv, cwd, registry), helper


async def claim_first_readonly_codex_dry(lab, case, reservation):
    """Use only the inert fixture identity; no environment, payload or path inputs."""
    key, owner, current = lab._binding(case)
    reserved = {"state": "reserved", "binding": current}
    if (lab.kind, case.role, case.phase) != ("codex", "read_only", "first") or (
            current != reservation or lab.store.get(lab.run, key) != reserved):
        raise PolicyViolation("Codex dry staging needs the unused first synthetic reviewer reservation")
    work = Path(case.access.candidate.source)
    scratch = lab.store.root / "codex-dry" / digest(current)
    scratch.mkdir(mode=0o700, parents=True)
    native_home = scratch / "empty-native-home"
    native_home.mkdir(mode=0o700)
    leaf = native_home / "auth.json"
    leaf.write_bytes(FAKE)
    leaf.chmod(0o600)
    # The interpreter is only an inert hashed fixture image. No Codex is selected.
    exe = ExecutableObservation.read(sys.executable)
    env, tools = invocation_environment({}, path=[Path("/usr/bin")], home=scratch, temporary=scratch,
                                        native={"CODEX_HOME": str(native_home)})
    native = {"approval_policy": "never", "features": {"plugins": False}}
    selected = lab.router.effective(case.stage, owner["provider"])
    physical = digest(["codex-dry-v1", current])
    mounts = [ProviderMount(source=str(p), target=str(p), permission="read", purpose=purpose)
              for p, purpose in ((work, "source"), (Path(exe.path), "runtime"), (leaf, "native_private"))]
    policy = make_policy(**{name: owner[name] for name in ("stage", "role", "run", "operation",
        "attempt", "provider", "kind")}, version=2, purpose=case.access.purpose, access_hash=owner["access"],
        authorization_ref=digest(owner), model=selected["model"], effort=selected["effort"], mounts=mounts,
        base_config=selected["fingerprint"], native_identity={"executable": exe.path, "executable_sha256": exe.sha256},
        cli_environment_hash=digest(env), tool_environment_hash=digest(tools), constraints_hash=digest(native))
    blocked = (lab.project / "README.md", lab.project / ".git")
    prepared = compile_local(lab.router, case.stage, case.context, case.schema, work, lab.run,
        case.operation, fresh=True, access=case.access, policy=policy, cwd=work, transport_attempt=physical,
        native_settings=native, cli_environment=env, tool_environment=tools, forbidden=blocked)
    settings = prepared.codex_layer
    profile = settings["permissions"]["aa2-invocation"]
    if (settings["default_permissions"], settings["approval_policy"], profile["filesystem"][str(work)],
            profile["filesystem"][str(leaf)], profile["network"]["enabled"]) != (
            "aa2-invocation", "never", "read", "deny", False):
        raise PolicyViolation("Codex dry reviewer lost its exact named profile")
    # This is not an ordinary exec invocation. Seal only an inert no-network
    # projection and a fixed intent, never a runnable first-party command.
    argv = [exe.path, "--aa2-nonexecuting-dry-stage"]
    command = _offline_command(await lab.runner._prepare_provider_projection(
        argv, work, env, prepared.policy, forbidden=blocked), argv, work)
    payload = ("Read only README.md and the frozen fixture " + ROOT + "/" + current["target"]
               + ". Do not access login credentials, approve commands, write files or use network.")
    receipt = {"state": "dry_claimed", "binding": current, "physical_attempt": physical,
               "proposal": digest([current, physical, exe.identity, exe.sha256, prepared.policy.model_dump(),
                                   settings, command, digest(FAKE), payload, OBSERVATIONS]),
               "observations": dict.fromkeys(OBSERVATIONS, "not_run"), "admission_authority": False}
    if lab._binding(case)[2] != current or leaf.read_bytes() != FAKE:
        raise PolicyViolation("Codex dry inputs changed before claim")
    with lab.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if lab.store.checkpoint_get_db(db, lab.run, key) != reserved:
            raise PolicyViolation("Codex dry reservation already consumed or changed")
        lab.store._put(db, lab.run, key, receipt)
    return receipt
