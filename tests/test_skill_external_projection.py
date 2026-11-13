"""Controlled kernel projection, not native discovery or system installation proof."""
import shutil
import sys
from pathlib import Path

import pytest
from test_provider_permissions import projection
from test_skill_external_inputs import roots as roots_fixture
from test_skill_external_policy import binding
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import CandidateSpec, CandidateWorkspace, WorkspaceAccess
from auto_agents_2.config import Cleanup
from auto_agents_2.errors import AA2Error
from auto_agents_2.managed_process import spawn_managed
from auto_agents_2.provider_permissions import ProviderMount
from auto_agents_2.resources import ResourceManager
from auto_agents_2.skill_projection import prepare_projection, require_snapshot
from auto_agents_2.util import digest

roots, source = roots_fixture, source_fixture


def projected(source, roots, role):
    args = binding(source, roots)
    frozen = source.service.freeze_once(source.run, source.base, source.bindings, source.authority, **args)
    service = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    spec = CandidateSpec(run=source.run, operation="external-skill-fixture", stage="implement", purpose="implementation",
        generation=1, allowed_paths=["*"], contracts={"task_skill_policy": frozen["hash"]})
    ref = service.create(spec, source.base)
    access = (service.begin_write(ref, attempt="fixture-attempt") if role == "author" else
              WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal))
    receipt = prepare_projection(service, access)
    value = service.artifacts.json(receipt)
    runner, _, _, policy, env, _ = projection((service, ref, source.project), role)
    descriptor = roots[0]
    env.update(HOME=descriptor["invocation"]["home"], CODEX_HOME=descriptor["invocation"]["codex_home"])
    policy = policy.model_copy(update={"version": 2, "run": ref.run, "access_hash": digest(access.model_dump()),
        "stage": spec.stage if role == "author" else "review", "purpose": access.purpose,
        "operation": spec.operation + "/workspace/1" if role == "author" else "review",
        "native_identity": value["invocation"]["native_identity"], "skill_projection": receipt,
        "cli_environment_hash": digest(env),
        "mounts": [*policy.mounts, *[ProviderMount(**row) for row in value["mounts"]]]})
    return service, ref, access, value, runner, policy, env


@pytest.mark.parametrize("role,variant", [("author", "present"), ("read_only", "present"),
                                          ("author", "absent_system"), ("author", "readonly_root")])
async def test_managed_projection_has_exact_readonly_roots_without_host_installation(source, roots, role, variant):
    native = Path(roots[0]["invocation"]["codex_home"])
    if variant == "absent_system":
        shutil.rmtree(native / "skills/.system")
    elif variant == "readonly_root":
        (native / "skills").chmod(0o555)
    service, ref, access, value, runner, policy, env = projected(source, roots, role)
    external = value["external"]
    assert len(external["roots"]) == 4 and len(external["snapshots"]) == 3
    system = next(row for row in external["roots"] if row["root"]["scope"] == "System")
    assert system["relative"] == ".system"  # Same subtree, never a later overlay reopening F.
    if variant == "absent_system":
        owner = service.artifacts.json(system["snapshot"])
        assert owner["namespace_anchors"] == [".system"]
        assert system["original_presence"] == "absent"
    script = '''
from pathlib import Path
import os, sys
source, role, variant = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
native = Path(os.environ['CODEX_HOME'])
assert not (native/'auth.json').exists()
for name in sys.argv[4:]:
    root = Path(name)
    assert root.is_dir()
    try: (root/'new-skill').mkdir()
    except OSError: pass
    else: raise AssertionError('external frozen root writable')
if variant != 'absent_system':
    marker = native/'skills/.system/.codex-system-skills.marker'
    assert marker.read_text() == 'UNMISTAKABLE_FIXTURE_FINGERPRINT\\n'
    assert (native/'skills/.system/demo/scripts/helper').read_bytes() == b'fixture\\x00\\xff'
    for target in [marker, native/'skills/.system/demo/SKILL.md']:
        try: target.write_text('unexpected native update')
        except OSError: pass
        else: raise AssertionError('system content writable')
else:
    assert not list((native/'skills/.system').iterdir())
target = source/'ordinary.py'
if role == 'author': target.write_text('value = 1\\n')
else:
    try: target.write_text('forbidden')
    except OSError: pass
    else: raise AssertionError('readonly candidate writable')
'''
    command = runner.provider_command([str(Path(sys.executable).resolve()), "-c", script, ref.source, role, variant,
        *[row["root"]["path"] for row in external["roots"]]], Path(ref.source), policy)
    process = await spawn_managed(command, Path(ref.source), env, runner.root, [Path(row.source) for row in policy.mounts])
    try:
        _, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
    finally:
        await runner.stop(process)
    assert process.cleanup_confirmed and not process.record.exists()
    assert (native / "auth.json").read_text() == "UNMISTAKABLE_PRIVATE_FIXTURE_SENTINEL"
    assert external["native_installation"] == "unproven"
    if variant == "absent_system":
        assert not (native / "skills/.system").exists()
    for item in external["snapshots"]:
        require_snapshot(service, ref.run, value["policy"], item["snapshot"], external_root=item["root"])
    if role == "author":
        from test_skill_development import stopped
        service.precheck(stopped(service, access))


@pytest.mark.parametrize("damage", ["omit_root", "snapshot_member", "system_marker"])
def test_external_projection_drift_does_not_construct_a_provider_command(source, roots, damage):
    service, ref, _, value, runner, policy, _ = projected(source, roots, "author")
    if damage == "omit_root":
        value["external"]["snapshots"].pop()
        policy = policy.model_copy(update={"skill_projection": service.artifacts.put(value, "skill_projection")})
    else:
        parent = next(row for row in value["external"]["snapshots"] if row["root"].endswith(".codex/skills"))
        path = Path(service.artifacts.json(parent["snapshot"])["path"])
        target = path / (".system/.codex-system-skills.marker" if damage == "system_marker" else "extra.txt")
        target.write_text("preserve unexpected frozen-tree edit")
    with pytest.raises(AA2Error):
        runner.provider_command([str(Path(sys.executable).resolve()), "-c", "raise AssertionError('not launched')"], Path(ref.source), policy)
    assert not list((runner.root / "processes").glob("*.json"))
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


@pytest.mark.parametrize("boundary", ["complete", "partial", "after_commit"])
def test_external_snapshot_reentry_uses_archives_and_preserves_unknown_materialization(source, roots, monkeypatch, boundary):
    from auto_agents_2 import skill_external_inputs, skill_projection
    args = binding(source, roots)
    frozen = source.service.freeze_once(source.run, source.base, source.bindings, source.authority, **args)
    service = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    root = str(Path(roots[0]["invocation"]["codex_home"]) / "skills")
    key = "skills/snapshot/" + digest([frozen, "external", root])
    write, require = skill_projection.write_regular, skill_projection.require_snapshot
    writes = []
    def partial(*items, **kwargs):
        write(*items, **kwargs)
        writes.append(True)
        raise OSError("controlled interruption after real snapshot member")
    def after_commit(*items, **kwargs):
        require(*items, **kwargs)
        raise OSError("controlled interruption after owned snapshot completion")
    if boundary == "partial":
        monkeypatch.setattr(skill_projection, "write_regular", partial)
    elif boundary == "after_commit":
        monkeypatch.setattr(skill_projection, "require_snapshot", after_commit)
    if boundary == "complete":
        receipt = skill_projection.materialize_snapshot(service, source.run, frozen, external_root=root)
    else:
        with pytest.raises(OSError, match="controlled interruption"):
            skill_projection.materialize_snapshot(service, source.run, frozen, external_root=root)
    record = source.store.get(source.run, key)
    snapshot = Path(record["path"])
    observed = {p.relative_to(snapshot).as_posix(): p.read_bytes() for p in snapshot.rglob("*") if p.is_file()}
    shutil.rmtree(Path(root))
    monkeypatch.setattr(skill_projection, "require_snapshot", require)
    monkeypatch.setattr(skill_projection, "write_regular", lambda *a, **k: pytest.fail("retained snapshot rewritten"))
    monkeypatch.setattr(skill_external_inputs, "observe", lambda *a, **k: pytest.fail("original native root rediscovered"))
    if boundary == "partial":
        with pytest.raises(AA2Error, match="materialization_unknown"):
            skill_projection.materialize_snapshot(service, source.run, frozen, external_root=root)
        assert writes == [True] and record["phase"] == "started"
    else:
        replay = skill_projection.materialize_snapshot(service, source.run, frozen, external_root=root)
        assert replay == record["receipt"] and record["phase"] == "completed"
        if boundary == "complete":
            assert replay == receipt
    assert observed == {p.relative_to(snapshot).as_posix(): p.read_bytes() for p in snapshot.rglob("*") if p.is_file()}
    with source.store.connect() as db:
        assert db.execute("SELECT 1 FROM resource_holds WHERE id=?", (record["hold"],)).fetchone()
