"""One closed cross-project managed run proof; no native login or model."""
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from native_qualification_fixture import RESULT, output
from test_native_qualification_fixture import require_ordinary_closed, reserve_author, reserve_review, setup_lab
from test_private_provider_backing import CLIENT, TOOL, private
from test_provider_permissions import policy as make_policy
from test_skill_policy import source as fixture_source

from auto_agents_2.config import ConfigStore
from auto_agents_2.errors import ConfigurationError, PolicyViolation
from auto_agents_2.managed_process import spawn_managed
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.native_ordinary_owner import ordinary_owner
from auto_agents_2.native_ordinary_prepare import compile_local
from auto_agents_2.private_provider_backing import PrivateProviderBacking, invocation_backing_ref
from auto_agents_2.provider_login_readiness import codex_enrollment_ref, prepare_codex_enrollment
from auto_agents_2.provider_permissions import ProviderMount, invocation_environment
from auto_agents_2.util import digest, write_json
from auto_agents_2.workspace import git


def mount(path, permission, purpose):
    return ProviderMount(source=str(path), target=str(path), permission=permission, purpose=purpose)


def formal_seal(source):
    return (git(source.project, "rev-parse", "HEAD"), (source.project / ".git/index").read_bytes(),
            (source.project / "README.md").read_bytes(), (source.package / "SKILL.md").read_bytes())


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
async def test_durable_fixture_same_backing_across_two_sealed_project_starts(tmp_path, kind, monkeypatch):
    import tempfile

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "synthetic-unselected-home"))

    def no_native_inputs(*args, **kwargs):
        pytest.fail("attempted forbidden native profile discovery")

    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", no_native_inputs)
    realm = private(tmp_path / "aa2-controller-private")
    root = private(realm / "native-private-backing")
    selected = private(root / kind)
    other_kind = "antigravity" if kind == "codex" else "codex"
    sibling = private(root / other_kind)
    other_marker = sibling / "not-this-provider"
    other_marker.write_bytes(b"other synthetic provider")
    executable = ExecutableObservation.read(sys.executable)
    exe, runtime = Path(executable.path), Path(sys.prefix).resolve()
    libraries = Path("/usr/lib/x86_64-linux-gnu")
    bwrap, bash = Path("/usr/bin/bwrap"), Path("/usr/bin/bash")
    assert bwrap.is_file() and bash.is_file()
    proof = []
    fake = None
    for index, phase in enumerate(("first", "reopened")):
        # Genuine distinct project state databases, owner proofs and candidate seals.
        source = fixture_source.__wrapped__(private(tmp_path / ("project-fixture-" + phase)))
        service, spec, lab = setup_lab(source, kind)
        prior_formal = formal_seal(source)
        config = lab.router.config
        cfg = config.load()
        cfg.providers[kind].binary = str(exe)
        cfg.providers[kind].environment = {}  # Exact isolated inline fixture, not the legacy default CODEX_HOME.
        write_json(config.path, cfg.model_dump(mode="json"))
        if phase == "first":
            assert not list(selected.iterdir())
            if kind == "codex":
                with tempfile.TemporaryDirectory(prefix="aa2-durable-fake-enrollment-", dir="/tmp") as name:
                    owner_cwd = Path(name)
                    enroll = PrivateProviderBacking.observe(provider=kind, kind=kind, approved_root=root,
                        authorization_ref=codex_enrollment_ref(kind, cfg.config_revision, executable, owner_cwd),
                        forbidden=(source.project,))
                    recipe = prepare_codex_enrollment(cfg, None, state=realm, backing=enroll,
                                                       executable=executable, cwd=owner_cwd)
                    assert all(f"CODEX_HOME={selected}" in command for command in recipe.values())
                    assert all('cli_auth_credentials_store="file"' in command for command in recipe.values())
                    assert not list(owner_cwd.iterdir()) and not list(selected.iterdir())
            leaf = selected if kind == "codex" else private(private(selected / ".gemini") / "antigravity-cli")
            fake = leaf / "fixture-storage-marker"
            fake.write_bytes(b"synthetic initial")
            fake.chmod(0o600)
            initial_inode = fake.stat().st_ino
        assert fake.is_relative_to(selected)
        stage_spec, author = await reserve_author(lab, service, spec, source.base, "first")
        (Path(author.access.candidate.source) / RESULT).write_bytes(output(kind, "first"))
        case = reserve_review(lab, service, stage_spec, author, {
            "binding": {"attempt": service.record(author.access.candidate)["writer"]["attempt"]},
            "supervisor": "fixture-source-only-no-author-process",
        })
        work = Path(case.access.candidate.source)
        before_seal = service.verify_seal(case.access.candidate, case.access.input_seal)
        already_frozen = lab.store.get(lab.run, "skills/policy")
        owner = ordinary_owner(lab.router, case.stage, case.context, case.schema, work, lab.run, case.operation,
                               True, case.access, already_frozen)
        assert owner["role"] == "read_only" and owner["provider"] == kind
        transport_attempt = digest(["cross-project-fake-only", owner, phase])
        bound = PrivateProviderBacking.observe(provider=kind, kind=kind, approved_root=root,
            authorization_ref=invocation_backing_ref(digest(owner), transport_attempt), forbidden=(source.project,))
        scratch = private(lab.store.root / "selected-test-scratch")
        cli_env, tool_env = invocation_environment({}, path=[runtime / "bin", Path("/usr/bin")],
                          home=scratch, temporary=scratch, native={"CODEX_HOME": str(selected)} if kind == "codex" else None)
        if kind == "antigravity":
            cli_env["HOME"] = str(selected)
        effective = config.resolve(case.stage, kind, isolated_native=True)
        assert effective["environment"] == {} and Path(effective["binary"]) == exe
        native = {"features": {"plugins": False}} if kind == "codex" else {"permissions": {}}
        base_mounts = [mount(work, "read", "source"), mount(scratch, "write", "scratch"),
                       mount(runtime, "read", "runtime"), mount(libraries, "read", "system"),
                       mount(bwrap, "read", "runtime"), mount(bash, "read", "runtime")]
        policy = make_policy(**{field: owner[field] for field in (
            "stage", "role", "run", "operation", "attempt", "provider", "kind")}, version=2, purpose=case.access.purpose,
            access_hash=owner["access"], authorization_ref=digest(owner), model=effective["model"], effort=effective["effort"],
            mounts=base_mounts, runtime_links={"/lib": str(libraries), "/lib64": str(libraries)},
            base_config=effective["fingerprint"], native_identity={"executable": executable.path,
            "executable_sha256": executable.sha256}, cli_environment_hash=digest(cli_env),
            tool_environment_hash=digest(tool_env), constraints_hash=digest(native))
        forbidden = (source.project / ".git", source.project / "README.md")
        prepared = compile_local(lab.router, case.stage, case.context, case.schema, work, lab.run, case.operation,
            fresh=True, access=case.access, policy=policy, cwd=work, transport_attempt=transport_attempt,
            native_settings=native, cli_environment=cli_env, tool_environment=tool_env, forbidden=forbidden,
            private_backing=bound, controller_state=realm)
        if kind == "codex":
            assert prepared.codex_layer["cli_auth_credentials_store"] == "file"
            assert prepared.codex_layer["permissions"]["aa2-invocation"]["filesystem"][str(selected)] == "deny"
        else:
            settings = json.loads(prepared.agy_arguments[-1])
            assert f"read_file({selected})" in settings["permissions"]["deny"] and settings["enableTerminalSandbox"]
        # Source the nested view from the candidate already mounted by the outer
        # owner; its frozen skills are present as an immutable mounted subtree.
        # The outer sandbox never exposes the original snapshot backing path.
        nested_policy = prepared.policy.model_copy(update={"mounts": base_mounts, "skill_projection": None})
        contents = 'b"controlled fixture" + bytes([10])'
        term_tool = TOOL.replace("source.txt", "README.md").replace('b"synthetic source"', contents)
        term_tool = term_tool.replace("read_project()\nabsent(", """read_project()
frozen = Path(".agents/skills/demo/SKILL.md")
assert frozen.read_bytes() == b"# Existing fixture skill\\n"
try:
    frozen.write_bytes(b"tool must not change frozen instructions")
except OSError:
    pass
else:
    raise AssertionError("frozen skill was writable in the inner tool namespace")
absent(""")
        client_tool = CLIENT.replace("source.txt", "README.md").replace('b"synthetic source"', contents)
        client_tool = client_tool.replace("check=True,timeout=12)", "check=False,timeout=12)")
        client_tool = client_tool.replace("assert got.stdout.strip()", "assert got.returncode == 0, got.stderr\nassert got.stdout.strip()")
        nested = lab.runner.provider_command([str(bash), "--noprofile", "--norc", "-c", 'exec "$@"', "fixture-terminal",
            str(exe), "-I", "-S", "-B", "-c", term_tool, str(fake)], work, nested_policy, forbidden=forbidden)
        nested.insert(1, "--unshare-net")
        # The fixture client gets only the fake store; the nested terminal only sees the tool environment.
        selector = "CODEX_HOME" if kind == "codex" else "HOME"
        client_tool = (f"import os\nassert os.environ[{selector!r}] == {str(selected)!r}\n" +
                       client_tool.replace("subprocess.run(json.loads(nested),",
                                           "subprocess.run(json.loads(nested),env=" + repr(tool_env) + ","))
        argv = [str(exe), "-I", "-S", "-B", "-c", client_tool, phase, str(fake), str(other_marker), json.dumps(nested)]
        with pytest.raises(PolicyViolation, match="invocation-owned state subdirectories"):
            lab.runner.provider_command(argv, work, prepared.policy, forbidden=forbidden)
        for changed in (replace(prepared, transport_attempt="different-attempt"),
                        replace(prepared, policy=prepared.policy.model_copy(update={"role": "author"}))):
            with pytest.raises(PolicyViolation, match="exact controller backing preparation"):
                lab.runner.prepare_offline_backed_projection(argv, work, cli_env, changed,
                                                                controller_state=realm, forbidden=forbidden)
        with pytest.raises(PolicyViolation, match="exact owner, executable, or environment"):
            lab.runner.prepare_offline_backed_projection(argv, work, {**cli_env, "UNRELATED": "synthetic"}, prepared,
                                                            controller_state=realm, forbidden=forbidden)
        command = lab.runner.prepare_offline_backed_projection(argv, work, cli_env, prepared,
                                                               controller_state=realm, forbidden=forbidden)
        assert "--unshare-net" in command and "--share-net" not in command
        child = await spawn_managed(command, work, cli_env, lab.store.root,
                                    [Path(m.source) for m in prepared.policy.mounts])
        try:
            async with asyncio.timeout(15):
                stdout, stderr = await child.communicate()
        finally:
            await lab.runner.stop(child)
        assert child.returncode == 0, stderr.decode("utf-8", "replace")
        assert stdout.decode().strip() == phase + ":client-read/private-update/terminal-child-denied"
        assert child.cleanup_confirmed and not child.record.exists()
        assert fake.read_bytes() == b"synthetic refreshed"
        assert fake.stat().st_ino != initial_inode
        if index == 0:
            updated_inode = fake.stat().st_ino
        else:
            assert fake.stat().st_ino == updated_inode
        assert other_marker.read_bytes() == b"other synthetic provider"
        assert service.verify_seal(case.access.candidate, case.access.input_seal) == before_seal
        assert formal_seal(source) == prior_formal and lab.store.get(lab.run, "skills/policy") == already_frozen
        await require_ordinary_closed(lab, case)
        proof.append((source.project, case.access.candidate.run, owner["attempt"], transport_attempt, bound.identities))
    assert all(proof[0][column] != proof[1][column] for column in range(4))
    assert proof[0][4] == proof[1][4]  # Both launches consumed the same persistent provider directory.


@pytest.mark.parametrize("override", ["named-native", "profile-file", "environment"])
def test_isolated_selection_refuses_native_configuration_before_reading_it(tmp_path, monkeypatch, override):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "synthetic-unselected-home"))
    store = ConfigStore(tmp_path)
    cfg = store.initialize()
    cfg.active_provider = "codex"
    provider = cfg.providers["codex"]
    provider.binary = str(Path(sys.executable).resolve())
    provider.environment = {}
    level = cfg.efforts["review"]
    if override == "named-native":
        provider.profile_map[level] = "synthetic-native-alias"
    elif override == "profile-file":
        from auto_agents_2.config import Profile
        provider.profile_map[level] = Profile(file="missing-private-profile-fixture")
    else:
        from auto_agents_2.config import Profile
        provider.profile_map[level] = Profile(model="synthetic-model")
        provider.environment = {"CODEX_HOME": "/not-a-real-profile"}
    write_json(store.path, cfg.model_dump(mode="json"))

    def must_not_read(*args, **kwargs):
        pytest.fail("looked for an external/native profile")

    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", must_not_read)
    with pytest.raises(ConfigurationError, match="exact executable and inline profile"):
        store.resolve("review", "codex", isolated_native=True)
