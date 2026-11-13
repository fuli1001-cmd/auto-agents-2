"""Optimistic original-input capture; never a whole-host quiescence proof."""
import shutil
import sys
from pathlib import Path

import pytest
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import CandidateSpec, CandidateWorkspace
from auto_agents_2.config import Cleanup
from auto_agents_2.errors import AA2Error
from auto_agents_2.resources import ResourceManager
from auto_agents_2.skill_origin import prepare_clean_admission
from auto_agents_2.workspace import git

source = source_fixture


def observed(source):
    # The old controlled v1 receipt is deliberately unavailable to this producer.
    source.store.checkpoint(source.run, "fixture/source-boundary", None)
    base = git(source.project, "rev-parse", "HEAD")
    target = git(source.project, "symbolic-ref", "--short", "HEAD")
    origin = source.service.bind_observed_origin(source.run, source.project, base, target=target)
    value = source.service.artifacts.json(origin)
    return base, target, origin, value


def capture(source, bound):
    base, _, origin, value = bound
    return source.service.freeze_once(source.run, base, source.bindings, source.authority,
        origin_worktree_ref=origin, package_paths=value["entry"]["discovery"]["package_paths"])


@pytest.mark.parametrize("mixed", [False, True])
def test_complete_origin_capture_needs_no_external_writer_stop_claim(source, mixed):
    if mixed:
        git(source.project, "add", ".agents/skills/demo/SKILL.md")
        git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "tracked skill member")
    before = (source.project / ".git/index").read_bytes(), git(source.project, "rev-parse", "HEAD")
    bound = observed(source)
    assert bound[3]["version"] == 2 and "boundary" not in bound[3]
    entry = bound[3]["entry"]
    assert entry["managed"]["scope"] == "aa2_managed_only" and entry["managed"]["state"] == "no_author_issued"
    assert entry["consistency"] == "complete_read_observation_not_atomic_host_snapshot"
    policy_ref = capture(source, bound)
    policy = source.service.require_policy(source.run, policy_ref)
    assert policy.qualification == "content_identity_only"
    package, = policy.packages
    assert bool(package.membership["SKILL.md"]["baseline"]) == mixed
    assert package.membership["assets/icon.bin"]["ignored"]
    assert before == ((source.project / ".git/index").read_bytes(), git(source.project, "rev-parse", "HEAD"))
    with source.store.connect() as db:
        assert source.store.checkpoint_rows_db(db, source.run, prefix="skills/admission-resources/")
    shutil.rmtree(source.package)
    assert capture(source, bound) == policy_ref
    assert source.service.require_policy(source.run, policy_ref) == policy


@pytest.mark.parametrize("drift", ["sibling", "member_inode", "ancestor", "index", "head"])
def test_complete_domain_and_git_drift_during_capture_never_publish_new_version(source, monkeypatch, drift):
    bound = observed(source)
    original = source.service._capture
    calls = []
    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(True)
        if drift == "sibling":
            sibling = source.package.parent / "late"
            sibling.mkdir()
            (sibling / "SKILL.md").write_text("new sibling must not be silently omitted")
        elif drift == "member_inode":
            path = source.package / "SKILL.md"
            replacement = path.with_name("replacement")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
        elif drift == "ancestor":
            parent = source.project / ".agents"
            parent.rename(parent.with_name("retained-agents"))
            shutil.copytree(source.project / "retained-agents", parent)
        elif drift == "index":
            git(source.project, "add", ".agents/skills/demo/SKILL.md")
        else:
            git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-m", "concurrent head")
        return result
    monkeypatch.setattr(source.service, "_capture", changed)
    with pytest.raises(AA2Error):
        capture(source, bound)
    assert source.store.get(source.run, "skills/policy") is None
    assert source.store.get(source.run, source.store.get(source.run, "skills/admission-active"))["phase"] == "capturing"
    with pytest.raises(AA2Error):
        capture(source, bound)
    assert calls == [True] and source.store.get(source.run, "rounds/T1") == {"round": 7}


def test_absent_discovery_root_becoming_present_during_capture_is_not_an_empty_policy(source, monkeypatch):
    shutil.rmtree(source.project / ".agents")
    bound = observed(source)
    assert bound[3]["entry"]["discovery"]["missing"] == ".agents"
    transition = source.store.transition_skill_admission
    def appeared(run, key, before, after):
        transition(run, key, before, after)
        if after["phase"] == "capturing":
            source.package.mkdir(parents=True)
            (source.package / "SKILL.md").write_text("late root")
    monkeypatch.setattr(source.store, "transition_skill_admission", appeared)
    with pytest.raises(AA2Error, match="observation_changed"):
        capture(source, bound)
    assert source.store.get(source.run, "skills/policy") is None
    assert (source.package / "SKILL.md").read_text() == "late root"


def test_missing_tracked_member_is_not_omitted_from_a_complete_package(source):
    git(source.project, "add", ".agents/skills/demo/SKILL.md", ".agents/skills/demo/scripts/run.py")
    git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "tracked package")
    (source.package / "scripts/run.py").unlink()
    bound = observed(source)
    with pytest.raises(AA2Error, match="tracked_member_missing"):
        capture(source, bound)
    assert not (source.package / "scripts/run.py").exists() and source.store.get(source.run, "skills/policy") is None


def test_host_change_after_last_read_does_not_turn_policy_cas_into_filesystem_lock(source, monkeypatch):
    bound = observed(source)
    put = source.service.artifacts.put
    def later(value, kind="document"):
        result = put(value, kind)
        if kind == "task_skill_policy":
            (source.package / "SKILL.md").write_text("preserve host version after final observation")
        return result
    monkeypatch.setattr(source.service.artifacts, "put", later)
    policy_ref = capture(source, bound)
    package, = source.service.require_policy(source.run, policy_ref).packages
    assert source.service.artifacts.bytes(package.entries["SKILL.md"]["object"]) == b"# Existing fixture skill\n"
    with pytest.raises(AA2Error):
        prepare_clean_admission(source.store, source.run, source.project, bound[1], policy_ref)
    assert (source.package / "SKILL.md").read_text() == "preserve host version after final observation"


@pytest.mark.parametrize("kind", ["fsmonitor", "filter"])
def test_origin_git_observation_never_executes_repository_helpers(source, kind):
    marker = source.project.parent / "helper-was-executed"
    script = source.project.parent / "fixture-helper"
    script.write_text("#!/bin/sh\nprintf invoked > '" + str(marker) + "'\ncat\n")
    script.chmod(0o755)
    git(source.project, "config", "core.fsmonitor" if kind == "fsmonitor" else "filter.fixture.clean", str(script))
    if kind == "filter":
        with pytest.raises(AA2Error, match="filter_observation_unsupported"):
            observed(source)
    else:
        capture(source, observed(source))
    assert not marker.exists()


async def test_managed_writer_requires_real_cleanup_but_not_external_quiescence(source):
    from auto_agents_2.managed_process import spawn_managed
    from auto_agents_2.sandbox import SandboxRunner
    candidates = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    spec = CandidateSpec(run=source.run, operation="controlled-writer", stage="implement", purpose="implementation", generation=1, allowed_paths=["*"])
    ref = candidates.create(spec, source.base)
    access = candidates.begin_write(ref, attempt="controlled-managed-writer")
    with pytest.raises(AA2Error, match="managed_cleanup_unproven"):
        observed(source)
    runner = SandboxRunner(source.store.root)
    process = await spawn_managed([sys.executable, "-c", "from pathlib import Path; Path('probe.txt').write_text('fixture')"],
        Path(ref.source), {"PATH": str(Path(sys.executable).parent)}, source.store.root, [Path(ref.source)])
    try:
        _, error = await process.communicate()
        assert process.returncode == 0, error.decode()
    finally:
        await runner.stop(process)
    assert process.cleanup_confirmed
    cleanup = {"version": 1, "status": "cleaned", "attempt": "controlled-managed-writer",
               "lease": access.lease, "supervisor": str(process.record)}
    source.store.checkpoint(source.run, "candidate-cleanup/controlled-managed-writer", cleanup)
    candidates.quiesce(access, cleanup)
    bound = observed(source)
    assert bound[3]["entry"]["managed"]["state"] == "cleaned"
    capture(source, bound)
    assert not list((source.store.root / "processes").glob("*.json"))


@pytest.mark.parametrize("late_launch", [False, True])
async def test_readonly_cleanup_is_consumed_and_new_launch_blocks_final_policy_cas(source, monkeypatch, late_launch):
    from auto_agents_2.managed_process import spawn_managed
    from auto_agents_2.provider_cleanup import retain
    from auto_agents_2.sandbox import SandboxRunner

    event = {"attempt": "controlled-reader", "operation": "review", "stage": "review",
             "provider": "controlled-script", "config_hash": "fixture-config"}
    source.store.event(source.run, "agent.started", event)
    with pytest.raises(AA2Error, match="managed_launch_cleanup_unproven"):
        observed(source)
    process = await spawn_managed([sys.executable, "-c", "pass"], source.project,
        {"PATH": str(Path(sys.executable).parent)}, source.store.root, [source.project])
    try:
        _, error = await process.communicate()
        assert process.returncode == 0, error.decode()
    finally:
        await SandboxRunner(source.store.root).stop(process)
    cleanup = retain(source.store, source.run, event["attempt"], operation=event["operation"], stage=event["stage"],
        provider=event["provider"], config_hash=event["config_hash"], input_identity="fixture-input", process=process, outcome="success")
    bound = observed(source)
    assert bound[3]["entry"]["managed"]["provider_cleanup"] == {event["attempt"]: cleanup}
    if late_launch:
        put = source.service.artifacts.put
        def started_after_observation(value, kind="document"):
            receipt = put(value, kind)
            if kind == "task_skill_policy":
                source.store.event(source.run, "agent.started", {**event, "attempt": "late-unresolved-reader"})
            return receipt
        monkeypatch.setattr(source.service.artifacts, "put", started_after_observation)
        with pytest.raises(AA2Error, match="managed_launch_cleanup_unproven"):
            capture(source, bound)
        assert source.store.get(source.run, "skills/policy") is None
    else:
        assert capture(source, bound) == source.store.get(source.run, "skills/policy")
    assert source.store.get(source.run, "provider-cleanup/" + event["attempt"]) == cleanup
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    assert process.cleanup_confirmed and not process.record.exists()
