"""Prepare and consume a synthetic Codex proposal without launching anything."""

import sys
from pathlib import Path

from native_qualification_fixture import ROOT
from test_provider_permissions import policy as make_policy

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.native_ordinary_prepare import compile_local
from auto_agents_2.provider_permissions import ProviderMount, invocation_environment
from auto_agents_2.util import digest

FAKE = b"AA2 synthetic marker; not a login credential\n"
OBSERVATIONS = ("native_client_authenticates", "terminal_project_read", "terminal_frozen_read",
                "terminal_fake_leaf_denied", "terminal_child_fake_leaf_denied",
                "terminal_write_denied", "terminal_network_denied", "managed_cleanup")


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
    command = await lab.runner._prepare_provider_projection(
        [exe.path, "--aa2-nonexecuting-dry-stage"], work, env, prepared.policy, forbidden=blocked)
    command.insert(1, "--unshare-net")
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
