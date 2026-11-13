"""Actual frozen materialization; it is not a native discovery qualification."""
import shutil
import sys
from pathlib import Path

import pytest
from test_skill_candidate_anchors import candidate
from test_skill_policy import source as source_fixture

from auto_agents_2.errors import AA2Error
from auto_agents_2.skill_projection import materialize_snapshot, require_snapshot

source = source_fixture


def test_materialize_complete_frozen_package_without_recapturing_host_or_candidate(source, monkeypatch):
    service, spec, policy = candidate(source)
    ref = service.create(spec, source.base)
    shutil.rmtree(source.package)
    snapshot = materialize_snapshot(service, source.run, policy)
    record = require_snapshot(service, source.run, policy, snapshot)
    root = Path(record["path"])
    assert (root / "demo/SKILL.md").read_bytes() == b"# Existing fixture skill\n"
    assert (root / "demo/assets/icon.bin").read_bytes() == b"\x00\xfffixture-resource"
    assert (root / "demo/scripts/run.py").stat().st_mode & 0o777 == 0o755
    assert (root / "demo/empty/nested").is_dir()
    assert not (Path(ref.source) / ".agents/skills/demo").exists()
    monkeypatch.setattr("auto_agents_2.skill_projection.write_regular", lambda *a, **k: pytest.fail("snapshot rewritten"))
    assert materialize_snapshot(service, source.run, policy) == snapshot
    with source.store.connect() as db:
        assert db.execute("SELECT id FROM resource_holds WHERE id=?", (record["hold"],)).fetchone()
        assert db.execute("SELECT kind FROM resources WHERE id=?", (record["resource"],)).fetchone()[0] == "skill_snapshot"


@pytest.mark.parametrize("damage", ["body", "mode", "member", "link", "root"])
def test_snapshot_drift_is_retained_and_cannot_refresh_from_host(source, damage):
    service, _, policy = candidate(source)
    snapshot = materialize_snapshot(service, source.run, policy)
    root = Path(service.artifacts.json(snapshot)["path"])
    if damage == "body":
        (root / "demo/SKILL.md").write_text("preserve changed snapshot")
    elif damage == "mode":
        (root / "demo/scripts/run.py").chmod(0o644)
    elif damage == "member":
        (root / "demo/new/nested").mkdir(parents=True)
    elif damage == "link":
        (root / "demo/link").symlink_to("SKILL.md")
    else:
        root.rename(root.with_name("retained-tree"))
        root.mkdir()
    with pytest.raises((AA2Error, OSError)):
        materialize_snapshot(service, source.run, policy)
    assert source.store.get(source.run, "skills/snapshot/" + policy["hash"])["receipt"] == snapshot
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    if damage == "body":
        assert (root / "demo/SKILL.md").read_text() == "preserve changed snapshot"


def test_interrupted_materialization_never_overwrites_partial_snapshot(source, monkeypatch):
    service, _, policy = candidate(source)
    from auto_agents_2.skill_projection import write_regular
    writes = []
    def interrupted(*args, **kwargs):
        write_regular(*args, **kwargs)
        writes.append(True)
        raise OSError("controlled interruption after persisted member")
    monkeypatch.setattr("auto_agents_2.skill_projection.write_regular", interrupted)
    with pytest.raises(OSError, match="persisted member"):
        materialize_snapshot(service, source.run, policy)
    intent = source.store.get(source.run, "skills/snapshot/" + policy["hash"])
    root = Path(intent["path"])
    observed = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    (source.package / "SKILL.md").write_text("changed host version")
    with pytest.raises(AA2Error, match="materialization_unknown"):
        materialize_snapshot(service, source.run, policy)
    assert writes == [True] and observed
    assert observed == {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert source.store.get(source.run, "skills/snapshot/" + policy["hash"]) == intent


def projected(source, mode, *, single_file=False):
    from test_provider_permissions import projection
    from test_skill_development import authorized

    from auto_agents_2.candidate_workspace import WorkspaceAccess
    from auto_agents_2.provider_permissions import ProviderMount
    from auto_agents_2.skill_projection import prepare_projection
    from auto_agents_2.util import digest
    from auto_agents_2.workspace import git
    if mode == "development":
        service, spec, _, authority, _ = authorized(source,
            **({"kind": "file_in_place", "path": ".agents/skills/demo/SKILL.md"} if single_file else {}))
    else:
        service, spec, _ = candidate(source)
        authority = None
    (source.project / ".agents/sibling.txt").write_text("ordinary source\n")
    git(source.project, "add", ".agents/sibling.txt", ".agents/skills/demo/SKILL.md")
    git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "candidate fixture source")
    ref = service.create(spec, git(source.project, "rev-parse", "HEAD"), edit_authority=authority)
    role = "read_only" if mode == "review" else "author"
    access = (WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)
              if role == "read_only" else service.begin_write(ref, attempt="fixture-attempt"))
    receipt = prepare_projection(service, access)
    runner, root, scratch, policy, env, project = projection((service, ref, source.project), role)
    frozen = service.artifacts.json(receipt)
    policy = policy.model_copy(update={"version": 2, "run": ref.run, "access_hash": digest(access.model_dump()),
        "stage": "review" if role == "read_only" else spec.stage, "purpose": access.purpose,
        "operation": "review" if role == "read_only" else spec.operation + "/workspace/1",
        "skill_projection": receipt, "mounts": [*policy.mounts, *[ProviderMount(**row) for row in frozen["mounts"]]]})
    return service, ref, access, runner, policy, env, frozen


@pytest.mark.parametrize("mode", ["ordinary", "development", "review"])
async def test_managed_bwrap_keeps_frozen_skills_and_exact_same_source_entry(source, mode):
    from auto_agents_2.managed_process import spawn_managed
    service, ref, access, runner, policy, env, frozen = projected(source, mode)
    alias = next(row["alias"] for row in frozen["entries"] if row["path"] == ".agents/skills/demo")
    script = '''
from pathlib import Path
import sys
root, alias, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
formal = root / '.agents/skills/demo/SKILL.md'
assert formal.read_text() == '# Existing fixture skill\\n'
for blocked in [formal, root/'.agents/skills/new-skill/SKILL.md']:
    try:
        blocked.parent.mkdir(exist_ok=True)
        blocked.write_text('not allowed')
    except OSError: pass
    else: raise AssertionError('frozen discovery tree was writable')
try: (root/'.agents').rename(root/'moved-agents')
except OSError: pass
else: raise AssertionError('anchor root could be replaced')
if mode == 'development':
    temporary = alias/'replacement'
    temporary.write_text('candidate v2')
    temporary.replace(alias/'SKILL.md')
    assert (alias/'SKILL.md').read_text() == 'candidate v2'
else:
    try: (alias/'SKILL.md').write_text('unauthorized')
    except OSError: pass
    else: raise AssertionError('ungranted skill source was writable')
assert formal.read_text() == '# Existing fixture skill\\n'
if mode == 'review':
    try: (root/'.agents/sibling.txt').write_text('unauthorized')
    except OSError: pass
    else: raise AssertionError('review source writable')
else:
    (root/'.agents/sibling.txt').write_text('ordinary sibling changed')
'''
    argv = [str(Path(sys.executable).resolve()), "-c", script, ref.source, alias, mode]
    command = runner.provider_command(argv, Path(ref.source), policy, forbidden=[source.project / ".git"])
    # Deliberately run a controlled script via the real managed launcher. No
    # fabricated CapabilityReceipt or native provider is involved.
    process = await spawn_managed(command, Path(ref.source), env, runner.root,
                                  [Path(row.source) for row in policy.mounts])
    try:
        _, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
    finally:
        await runner.stop(process)
    assert process.cleanup_confirmed and not process.record.exists()
    assert not list((runner.root / "processes").glob("*.json"))
    assert (Path(ref.source) / ".agents/skills/demo/SKILL.md").read_text() == (
        "candidate v2" if mode == "development" else "# Existing fixture skill\n")
    require_snapshot(service, ref.run, frozen["policy"], frozen["snapshot"])
    if mode != "review":
        from test_skill_development import stopped
        updated = stopped(service, access)
        check = service.artifacts.json(service.precheck(updated))
        if mode == "development":
            assert ".agents/skills/demo/SKILL.md" in check["protected_paths"]
            with pytest.raises(AA2Error):
                service.authorize_execution(updated)


@pytest.mark.parametrize("damage", ["unowned", "role", "purpose", "lease", "alias", "alias_parent", "frozen_child", "snapshot"])
def test_projection_drift_or_alias_cannot_reopen_skill_capabilities(source, damage):
    from auto_agents_2.provider_permissions import ProviderMount
    service, ref, access, runner, policy, _, frozen = projected(source, "development")
    if damage == "unowned":
        policy = policy.model_copy(update={"skill_projection": service.artifacts.put(
            {**frozen, "qualification": "forged"}, "skill_projection")})
    elif damage == "role":
        policy = policy.model_copy(update={"role": "read_only"})
    elif damage == "purpose":
        policy = policy.model_copy(update={"purpose": "metadata_correction"})
    elif damage == "lease":
        state = service.record(ref)
        state["writer"]["lease"] = "different-current-lease"
        service._save(ref, state)
    elif damage == "snapshot":
        root = Path(service.artifacts.json(frozen["snapshot"])["path"])
        (root / "demo/SKILL.md").write_text("preserve unexpected replacement")
    else:
        scratch = next(row.source for row in policy.mounts if row.purpose == "scratch")
        if damage == "alias":
            extra = ProviderMount(source=str(Path(ref.source) / ".agents"), target="/EXAMPLE_UNREGISTERED_ALIAS",
                                  permission="read", purpose="material")
        elif damage == "alias_parent":
            extra = ProviderMount(source=scratch, target="/aa2-skill-data", permission="write", purpose="scratch")
        else:
            extra = ProviderMount(source=scratch, target=str(Path(ref.source) / ".agents/skills/demo"),
                                  permission="read", purpose="material")
        policy = policy.model_copy(update={"mounts": [*policy.mounts, extra]})
    with pytest.raises(AA2Error):
        runner.provider_command([str(Path(sys.executable).resolve()), "-c", "raise AssertionError('must not start')"],
                                Path(ref.source), policy)
    assert not list((runner.root / "processes").glob("*.json"))
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    assert service.record(ref)["status"] == "WRITING" and not service.record(ref).get("acceptance")


@pytest.mark.parametrize("operation", ["in_place", "atomic_replace"])
async def test_managed_single_file_entry_has_no_writable_parent_or_replacement_fallback(source, operation):
    from auto_agents_2.managed_process import spawn_managed
    service, ref, access, runner, policy, env, frozen = projected(source, "development", single_file=True)
    entry = next(row for row in frozen["entries"] if row["kind"] == "file_in_place")
    actual = Path(ref.source) / entry["path"]
    identity = actual.stat().st_ino
    scratch = next(row.source for row in policy.mounts if row.purpose == "scratch")
    script = '''
import errno, os, sys
from pathlib import Path
alias, scratch, operation = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
try: (alias.parent/'unregistered-sibling').write_text('forbidden')
except OSError: pass
else: raise AssertionError('single-file parent was widened')
if operation == 'in_place':
    alias.write_text('in-place candidate v2')
else:
    replacement = scratch/'replacement'
    replacement.write_text('must not replace the entry root')
    try: os.replace(replacement, alias)
    except OSError as exc:
        assert exc.errno in {errno.EBUSY, errno.EXDEV}, exc
    else: raise AssertionError('single-file bind unexpectedly replaced')
    assert replacement.read_text() == 'must not replace the entry root'
    assert alias.read_text() == '# Existing fixture skill\\n'
'''
    argv = [str(Path(sys.executable).resolve()), "-c", script, entry["alias"], scratch, operation]
    command = runner.provider_command(argv, Path(ref.source), policy)
    process = await spawn_managed(command, Path(ref.source), env, runner.root, [Path(row.source) for row in policy.mounts])
    try:
        _, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
    finally:
        await runner.stop(process)
    assert process.cleanup_confirmed and not process.record.exists()
    assert actual.stat().st_ino == identity
    assert actual.read_text() == ("in-place candidate v2" if operation == "in_place" else "# Existing fixture skill\n")
    require_snapshot(service, ref.run, frozen["policy"], frozen["snapshot"])
