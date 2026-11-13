"""Freeze a complete declared repo domain before any author; not native closure."""
import shutil
import sys
from pathlib import Path

import pytest
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import CandidateSpec, CandidateWorkspace
from auto_agents_2.config import Cleanup
from auto_agents_2.errors import AA2Error
from auto_agents_2.resources import ResourceManager
from auto_agents_2.skill_projection import materialize_snapshot, prepare_projection, require_snapshot
from auto_agents_2.util import digest
from auto_agents_2.workspace import git

source = source_fixture


def inputs(source, *, adapter="codex-repo-domain-v1"):
    for prefix in ("app", "app/sub", "extra", "empty/child"):
        directory = source.project / prefix
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "code.txt").write_text("existing project source")
        git(source.project, "add", prefix + "/code.txt")
    git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "existing source directories")
    for prefix in ("app", "app/sub", "extra"):
        package = source.project / prefix / ".agents/skills/demo"
        package.mkdir(parents=True)
        (package / "SKILL.md").write_text("# " + prefix + " distinct same-name skill\n")
        (package / "binary.bin").write_bytes(prefix.encode() + b"\x00\xff")
    (source.project / "empty/.agents/skills").mkdir(parents=True)
    layout = {"cwd": "app/sub", "additional_dirs": ["empty/child", "extra"],
        "native_identity": {"core_sha256": digest("synthetic native identity; never executed")}, "adapter": adapter}
    base = git(source.project, "rev-parse", "HEAD")
    target = git(source.project, "symbolic-ref", "--short", "HEAD")
    origin = source.service.bind_observed_origin(source.run, source.project, base, target=target, repo_layout=layout)
    value = source.service.artifacts.json(origin)
    roots = value["entry"]["repo_domain"]["roots"]
    packages = [path for row in roots for path in row["observation"]["package_paths"]]
    args = dict(origin_worktree_ref=origin, package_paths=packages)
    return base, roots, args


def test_v2_frozen_repo_layout_reaches_exact_candidate_projection_in_root_order(source):
    from auto_agents_2.skill_repo_domain import ADAPTER
    base, roots, args = inputs(source, adapter=ADAPTER)
    policy = source.service.freeze_once(source.run, base, source.bindings, source.authority, **args)
    expected = [".agents/skills", "app/.agents/skills", "app/sub/.agents/skills"]
    assert [row["observation"]["root"] for row in roots] == expected
    service = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    spec = CandidateSpec(run=source.run, operation="v2-repo-layout", stage="implement", purpose="implementation",
        generation=1, allowed_paths=["*"], contracts={"task_skill_policy": policy["hash"]})
    ref = service.create(spec, base)
    access = service.begin_write(ref, attempt="fixture-v2")
    value = service.artifacts.json(prepare_projection(service, access))
    assert [row["root"] for row in value["snapshot"]["roots"]] == expected
    domain = service.artifacts.json(value["repo_domain"])
    assert domain["adapter"] == ADAPTER and [row["relative"] for row in domain["roots"]] == expected
    assert len(domain["additional_dirs"]) == 2 and len(domain["locations"]) == 3
    assert value["qualification"] == "local_origin_projection_only"
    assert not list((source.store.root / "processes").glob("*.json"))


def test_same_name_packages_and_empty_roots_materialize_from_one_frozen_domain(source):
    base, roots, args = inputs(source)
    policy_ref = source.service.freeze_once(source.run, base, source.bindings, source.authority, **args)
    policy = source.service.require_policy(source.run, policy_ref)
    assert [package.logical_path for package in policy.packages] == args["package_paths"]
    assert len(policy.packages) == 6  # Repeated root occurrences are not a name-based winner selection.
    source_roots = [row["observation"]["root"] for row in roots]
    for name in sorted(set(source_roots), key=len, reverse=True):
        if (source.project / name).exists():
            shutil.rmtree(source.project / name)
    service = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    observed = []
    for name in source_roots:
        receipt = materialize_snapshot(service, source.run, policy_ref, root_relative=name)
        row = require_snapshot(service, source.run, policy_ref, receipt, root_relative=name)
        path = Path(row["path"])
        observed.append((name, (path / "demo/SKILL.md").read_bytes() if (path / "demo/SKILL.md").exists() else None))
    assert observed[:3] == [("app/sub/.agents/skills", b"# app/sub distinct same-name skill\n"),
        ("app/.agents/skills", b"# app distinct same-name skill\n"), (".agents/skills", b"# Existing fixture skill\n")]
    assert observed[3][1] is observed[4][1] is None
    assert source.service.require_policy(source.run, policy_ref) == policy
    with pytest.raises(AA2Error, match="root_not_frozen"):
        materialize_snapshot(service, source.run, policy_ref, root_relative="unselected/.agents/skills")


def test_late_sibling_in_any_declared_root_blocks_policy_publication(source, monkeypatch):
    # Keep Git status unchanged: the complete discovery observation must catch
    # ignored siblings as well as ordinary untracked packages.
    with (source.project / ".git/info/exclude").open("a") as stream:
        stream.write("\nextra/.agents/skills/late/\n")
    base, _, args = inputs(source)
    capture = source.service._capture
    changed = []
    def drift(*items, **kwargs):
        result = capture(*items, **kwargs)
        if not changed:
            changed.append(True)
            package = source.project / "extra/.agents/skills/late"
            package.mkdir()
            (package / "SKILL.md").write_text("late unrelated package")
        return result
    monkeypatch.setattr(source.service, "_capture", drift)
    with pytest.raises(AA2Error, match="repo_domain_changed"):
        source.service.freeze_once(source.run, base, source.bindings, source.authority, **args)
    assert source.store.get(source.run, "skills/policy") is None
    assert (source.project / "extra/.agents/skills/late/SKILL.md").read_text() == "late unrelated package"


def bound_candidate(source):
    base, roots, args = inputs(source)
    policy = source.service.freeze_once(source.run, base, source.bindings, source.authority, **args)
    service = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    spec = CandidateSpec(run=source.run, operation="repo-skill-fixture", stage="implement", purpose="implementation",
        generation=1, allowed_paths=["*"], contracts={"task_skill_policy": policy["hash"]})
    return service, spec, service.create(spec, base), [row["observation"]["root"] for row in roots]


def test_all_declared_roots_have_collected_anchors_and_protected_children(source):
    from test_skill_development import stopped
    service, _, ref, roots = bound_candidate(source)
    record = service.record(ref)
    binding = service.artifacts.json(record["skill_binding"])
    assert binding["discovery_roots"] == roots
    seal = service.verify_seal(ref, ref.seal)
    assert all(seal.entries[root]["kind"] == "directory" for root in roots)
    access = service.begin_write(ref, attempt="fixture-attempt")
    child = Path(ref.source) / "empty/child/.agents/skills/new/nested"
    child.mkdir(parents=True)
    (child / "SKILL.md").write_text("unreviewed author skill")
    updated = stopped(service, access)
    assert "empty/child/.agents/skills/new/nested/SKILL.md" in service.verify_seal(updated, updated.seal).entries
    with pytest.raises(AA2Error, match="exact development authority"):
        service.precheck(updated)
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


async def test_managed_projection_freezes_every_repo_root_and_keeps_siblings_writable(source):
    from test_provider_permissions import projection
    from test_skill_development import stopped

    from auto_agents_2.managed_process import spawn_managed
    from auto_agents_2.provider_permissions import ProviderMount

    service, spec, ref, roots = bound_candidate(source)
    access = service.begin_write(ref, attempt="fixture-attempt")
    receipt = prepare_projection(service, access)
    value = service.artifacts.json(receipt)
    assert [row["root"] for row in value["snapshot"]["roots"]] == list(dict.fromkeys(roots))
    runner, _, _, policy, env, _ = projection((service, ref, source.project), "author")
    policy = policy.model_copy(update={"version": 2, "run": ref.run, "access_hash": digest(access.model_dump()),
        "stage": spec.stage, "purpose": access.purpose, "operation": spec.operation + "/workspace/1",
        "native_identity": value["invocation"]["native_identity"],
        "skill_projection": receipt, "mounts": [*policy.mounts, *[ProviderMount(**row) for row in value["mounts"]]]})
    script = '''
from pathlib import Path
import sys
root = Path(sys.argv[1])
assert Path.cwd() == root/'app/sub'
for name in sys.argv[2:]:
    skill_root = root/name
    assert skill_root.is_dir()
    try: (skill_root/'new').mkdir()
    except OSError: pass
    else: raise AssertionError('frozen root writable: '+name)
    (skill_root.parent/'ordinary.txt').write_text('ordinary candidate sibling')
    try: skill_root.parent.rename(skill_root.parent.with_name('moved-agents'))
    except OSError: pass
    else: raise AssertionError('discovery ancestor replaceable')
assert (root/'app/sub/.agents/skills/demo/SKILL.md').read_text() == '# app/sub distinct same-name skill\\n'
assert (root/'app/.agents/skills/demo/SKILL.md').read_text() == '# app distinct same-name skill\\n'
assert (root/'.agents/skills/demo/SKILL.md').read_text() == '# Existing fixture skill\\n'
'''
    cwd = Path(ref.source) / "app/sub"
    command = runner.provider_command([str(Path(sys.executable).resolve()), "-c", script, ref.source,
                                       *dict.fromkeys(roots)], cwd, policy)
    process = await spawn_managed(command, cwd, env, runner.root,
                                  [Path(row.source) for row in policy.mounts])
    try:
        _, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
    finally:
        await runner.stop(process)
    assert process.cleanup_confirmed and not process.record.exists()
    assert not list((runner.root / "processes").glob("*.json"))
    for root in roots:
        assert not (Path(ref.source) / root / "demo").exists()  # F never imported into C.
        assert (Path(ref.source) / root).parent.joinpath("ordinary.txt").read_text() == "ordinary candidate sibling"
    service.precheck(stopped(service, access))


@pytest.mark.parametrize("drift", ["cwd", "native", "kind", "public_git", "additional_dir"])
def test_frozen_repo_invocation_drift_blocks_command_before_launch(source, drift):
    from test_provider_permissions import projection

    from auto_agents_2.provider_permissions import ProviderMount

    service, spec, ref, _ = bound_candidate(source)
    access = service.begin_write(ref, attempt="fixture-attempt")
    receipt = prepare_projection(service, access)
    value = service.artifacts.json(receipt)
    runner, _, _, policy, _, _ = projection((service, ref, source.project), "author")
    policy = policy.model_copy(update={"version": 2, "run": ref.run, "access_hash": digest(access.model_dump()),
        "stage": spec.stage, "purpose": access.purpose, "operation": spec.operation + "/workspace/1",
        "native_identity": value["invocation"]["native_identity"], "skill_projection": receipt,
        "mounts": [*policy.mounts, *[ProviderMount(**row) for row in value["mounts"]]]})
    cwd = Path(value["invocation"]["cwd"])
    if drift == "cwd":
        cwd = cwd.parent
    elif drift == "native":
        policy = policy.model_copy(update={"native_identity": {"core_sha256": "changed"}})
    elif drift == "kind":
        policy = policy.model_copy(update={"kind": "antigravity"})
    elif drift == "public_git":
        path = Path(ref.source).parent / "public-git"
        path.rename(path.with_name("retained-public-git"))
        path.mkdir()
    else:
        path = Path(ref.source) / "extra"
        path.rename(path.with_name("retained-extra"))
        path.mkdir()
    with pytest.raises(AA2Error):
        runner.provider_command([str(Path(sys.executable).resolve()), "-c", "raise AssertionError('not launched')"], cwd, policy)
    assert not list((runner.root / "processes").glob("*.json"))
    assert service.record(ref)["status"] == "WRITING"
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
