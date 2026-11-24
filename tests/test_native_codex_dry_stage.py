"""One controller-only dry Codex attempt; no CLI or model process."""

import os
from pathlib import Path

import pytest
from native_codex_dry_stage import (
    FAKE,
    OBSERVATIONS,
    claim_first_readonly_codex_dry,
    prepare_codex_offline_runtime,
)
from native_qualification_fixture import PREFIX, RESULT, OfflineQualification, output
from pydantic import ValidationError
from test_codex_local_status import scope
from test_native_qualification_fixture import require_ordinary_closed, reserve_author, reserve_review, setup_lab
from test_provider_permissions import policy as make_policy
from test_skill_policy import source as fixture_source

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.provider_permissions import CapabilityReceipt, ProviderMount, invocation_environment
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.store import Store
from auto_agents_2.transports import CodexTransport
from auto_agents_2.util import digest

source = fixture_source


async def test_only_first_readonly_codex_dry_plan_is_claimable_and_never_dispatches(source, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("dry staging reached a process start")

    monkeypatch.setattr("auto_agents_2.managed_process.spawn_managed", forbidden)
    monkeypatch.setattr("native_qualification_fixture.spawn_managed", forbidden)
    service, spec, lab = setup_lab(source, "codex")
    spec, author = await reserve_author(lab, service, spec, source.base, "first")
    (Path(author.access.candidate.source) / RESULT).write_bytes(output("codex", "first"))
    reviewer = reserve_review(lab, service, spec, author, {
        "binding": {"attempt": service.record(author.access.candidate)["writer"]["attempt"]},
        "supervisor": "dry-source-only-no-author-process",
    })
    reservation = lab.reserve(reviewer)
    with pytest.raises(PolicyViolation, match="unused first synthetic reviewer"):
        await claim_first_readonly_codex_dry(lab, reviewer, {**reservation, "owner": "other"})
    root = lab.store.root / "codex-dry"
    assert not root.exists()
    initial = service.verify_seal(reviewer.access.candidate, reviewer.access.input_seal)
    proof = await claim_first_readonly_codex_dry(lab, reviewer, reservation)
    leaf = root / digest(reservation) / "empty-native-home" / "auth.json"
    assert leaf.read_bytes() == FAKE and leaf.stat().st_mode & 0o777 == 0o600
    assert proof["state"] == "dry_claimed" and proof["admission_authority"] is False
    assert proof["observations"] == dict.fromkeys(OBSERVATIONS, "not_run")
    assert service.verify_seal(reviewer.access.candidate, reviewer.access.input_seal) == initial
    with pytest.raises(ValidationError):
        CapabilityReceipt.model_validate(proof)
    reopened = OfflineQualification(Store(source.project), source.project, source.run)
    assert reopened.store.get(reopened.run, PREFIX + "codex/read_only/first") == proof
    with pytest.raises(PolicyViolation, match="unused first synthetic reviewer"):
        await claim_first_readonly_codex_dry(reopened, reviewer, reservation)
    with pytest.raises(PolicyViolation, match="No exact completed offline fixture observation"):
        reopened.retained(reservation)
    await require_ordinary_closed(reopened, reviewer)
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    assert not list((source.store.root / "processes").glob("*.json"))


@pytest.fixture
def runtime_plan(scope):
    work = scope.project.parent / "candidate"
    work.mkdir()
    scratch = scope.project / "scratch"
    scratch.mkdir()
    helper = scope.program.parents[1] / "codex-resources/bwrap"
    helper.parent.mkdir()
    helper.write_text("inert synthetic package companion")
    helper.chmod(0o700)
    cli, tools = invocation_environment({}, path=[Path("/usr/bin")], home=scratch, temporary=scratch,
                                        native={"CODEX_HOME": str(scope.private)})
    exe = ExecutableObservation.read(scope.program)
    native = {"approval_policy": "never", "features": {"plugins": False}}
    policy = make_policy(version=2, role="read_only", stage="review", purpose="implementation_review",
                         native_identity={"executable": exe.path, "executable_sha256": exe.sha256},
                         cli_environment_hash=digest(cli), tool_environment_hash=digest(tools),
                         constraints_hash=digest(native), mounts=[
                             ProviderMount(source=str(path), target=str(path), permission="read", purpose=purpose)
                             for path, purpose in ((work, "source"), (scope.program, "runtime"),
                                                   (scope.private, "native_private"))])
    runner = SandboxRunner(scope.project, binary="/usr/bin/bwrap")
    return runner, [exe.path, "--aa2-nonexecuting-dry-stage"], work, cli, policy, helper, native, tools


async def test_offline_codex_plan_projects_only_packaged_bwrap_and_exact_private_registry(
        scope, runtime_plan, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("offline runtime planning reached a process start")

    monkeypatch.setattr("auto_agents_2.managed_process.spawn_managed", forbidden)
    runner, argv, work, cli, policy, helper, native, tools = runtime_plan
    original = runner.provider_command(argv, work, policy)
    command, observation = await prepare_codex_offline_runtime(
        runner, argv, work, cli, policy, controller_state=scope.state)
    registry = f"/tmp/codex-bwrap-synthetic-mount-targets-{os.geteuid()}"
    added = ["--ro-bind", str(helper), str(helper), "--perms", "0700", "--tmpfs", registry]
    # Nothing else changed: same isolated root, read-only workspace and
    # private backing, no host tmp bind, no inner /usr/bin/bwrap on PATH.
    assert command == [original[0], "--unshare-net", *original[1:original.index("--remount-ro")],
                       *added, *original[original.index("--remount-ro"):]]
    assert command.count("/usr/bin/bwrap") == 1
    assert observation == ExecutableObservation.read(helper)
    assert scope.leaf.is_file()
    profile = CodexTransport().policy_layer(native, policy, tools)["permissions"]["aa2-invocation"]
    assert profile["filesystem"][str(scope.private)] == "deny"
    assert profile["filesystem"][str(work)] == "read"
    assert profile["network"] == {"enabled": False}
    assert not list((scope.project / "processes").glob("*.json"))


@pytest.mark.parametrize("drift", ["missing", "symlink", "hardlink", "writable_resources", "helper_changed",
                                  "inner_bwrap", "tmp_parent", "tmp_registry", "wrong_path", "private_missing"])
async def test_offline_codex_runtime_fails_closed(scope, runtime_plan, monkeypatch, drift):
    runner, argv, work, cli, policy, helper, _, _ = runtime_plan
    expect = "protected bundled bubblewrap"
    if drift == "missing":
        helper.unlink()
    elif drift == "symlink":
        original = helper.rename(helper.with_suffix(".other"))
        helper.symlink_to(original)
    elif drift == "hardlink":
        os.link(helper, helper.with_suffix(".other"))
    elif drift == "writable_resources":
        helper.parent.chmod(0o775)
    elif drift == "helper_changed":
        original = runner._prepare_provider_projection

        async def change_during_preparation(*args, **kwargs):
            command = await original(*args, **kwargs)
            helper.write_text("replacement while preparing without process launch")
            return command

        monkeypatch.setattr(runner, "_prepare_provider_projection", change_during_preparation)
        expect = "runtime changed during preparation"
    elif drift == "wrong_path":
        cli = {**cli, "PATH": "/bin:/usr/bin"}
        policy = policy.model_copy(update={"cli_environment_hash": digest(cli)})
        expect = "approved read-only invocation"
    elif drift == "private_missing":
        policy = policy.model_copy(update={"mounts": [row for row in policy.mounts if row.purpose != "native_private"]})
        expect = "denied native home"
    else:
        destination = {
            "inner_bwrap": "/usr/bin/bwrap",
            "tmp_parent": "/tmp",
            "tmp_registry": f"/tmp/codex-bwrap-synthetic-mount-targets-{os.geteuid()}",
        }[drift]
        shadow = ProviderMount(source=str(helper), target=destination, permission="read", purpose="runtime")
        policy = policy.model_copy(update={"mounts": [*policy.mounts, shadow]})
        expect = "overlap a projected input"
    with pytest.raises(PolicyViolation, match=expect):
        await prepare_codex_offline_runtime(runner, argv, work, cli, policy, controller_state=scope.state)
