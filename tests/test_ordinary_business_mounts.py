"""Pure mount preparation and bwrap argv assertions; no process is started."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from test_provider_permissions import policy

from auto_agents_2 import skill_projection
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.ordinary_business_mounts import prepare_business_policy, require_adapter_outside_project
from auto_agents_2.provider_permissions import ProviderMount
from auto_agents_2.readview import create_artifact_view
from auto_agents_2.review_materials import ReviewMaterialChanged, ReviewMaterials
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import digest


@pytest.fixture
def projection(tmp_path, monkeypatch):
    state = tmp_path / "project" / ".aa2"
    source = state / "candidates" / "run" / "candidate_fixture" / "source"
    git = source.parent / "public-git"
    attempt = state / "attempts" / "run" / "attempt_fixture"
    frozen = state / "frozen"
    for path in (source / ".git", git, attempt / "out", attempt / "tmp", frozen):
        path.mkdir(parents=True)
    (git / "HEAD").write_text("synthetic public Git data")
    (state / "controller.sqlite").write_text("synthetic private controller marker")
    (state.parent / "original.txt").write_text("synthetic original source")
    (frozen / "SKILL.md").write_text("synthetic frozen skill")
    schema, prompt = attempt / "schema.json", attempt / "prompt.txt"
    schema.write_text("{}")
    prompt.write_text("synthetic prompt")
    sha = digest(b"synthetic evidence")
    artifacts = state / "artifacts"
    evidence = artifacts / sha[:2] / sha
    evidence.parent.mkdir(parents=True)
    evidence.write_bytes(b"synthetic evidence")
    view = create_artifact_view(artifacts, attempt / "artifact-view", [evidence])
    rows = [{"source": str(frozen), "target": str(source / ".agents/skills"),
             "purpose": "skill_snapshot", "permission": "read"}]

    def require(candidates, invocation, work, *, cwd):
        assert candidates.store.root == state and work == cwd == source
        assert invocation.skill_projection == {"fixture": "verified upstream"}
        return rows

    monkeypatch.setattr(skill_projection, "require_projection", require)
    access = SimpleNamespace(candidate=SimpleNamespace(run="run", id="candidate_fixture", source=str(source)),
                             model_dump=lambda: {"candidate": str(source), "fixture_access": True})
    candidates = SimpleNamespace(store=SimpleNamespace(root=state))
    return SimpleNamespace(**locals())


def business(f, *, role="author", kind="codex", selected_attempt="attempt_fixture",
             more_reads=(), invocation_updates=None):
    materials = ReviewMaterials(f.git if role == "author" else f.source)
    materials.admit_files([f.schema, f.prompt, f.evidence, *more_reads])
    materials.admit_projection(f.view, f.artifacts)
    result = prepare_business_policy(f.candidates, policy(
        version=2, role=role, kind=kind, provider=kind, run="run", access_hash=digest(f.access.model_dump()),
        skill_projection={"fixture": "verified upstream"}, **(invocation_updates or {})),
        f.access, transport_attempt=selected_attempt, materials=materials)
    return result


@pytest.mark.parametrize("role", ["author", "read_only"])
@pytest.mark.parametrize("kind", ["codex", "antigravity"])
def test_exact_business_projection_uses_existing_provider_command(projection, tmp_path, role, kind):
    f = projection
    prepared = business(f, role=role, kind=kind)
    fake_binary = tmp_path / "runtime-only-file"
    fake_binary.touch()
    runtime = [ProviderMount(source=str(fake_binary), target=str(fake_binary), purpose="runtime", permission="read")]
    require_adapter_outside_project(f.state.parent, runtime)
    runner = SandboxRunner(f.state, binary=str(fake_binary))
    combined = prepared.model_copy(update={"mounts": [*prepared.mounts, *runtime]})
    command = runner.provider_command([str(fake_binary), "--synthetic-never-executed"], f.source, combined)
    mounts = {Path(command[i + 2]): (arg, Path(command[i + 1]))
              for i, arg in enumerate(command) if arg in {"--bind", "--ro-bind"}}
    assert {path for path, (flag, _) in mounts.items() if flag == "--bind"} == (
        {f.attempt / "tmp", f.attempt / "out"} | ({f.source} if role == "author" else set()))
    assert mounts[f.source / ".git"] == ("--ro-bind", f.git)
    assert mounts[f.source / ".agents/skills"] == ("--ro-bind", f.frozen)
    assert mounts[f.artifacts] == ("--ro-bind", f.view)
    assert mounts[f.schema] == ("--ro-bind", f.schema)
    assert mounts[f.prompt] == ("--ro-bind", f.prompt)
    for protected in (f.state, f.state.parent, f.state / "controller.sqlite", f.state.parent / "original.txt"):
        assert protected not in mounts
    assert command[-7:] == ["--remount-ro", "/", "--chdir", str(f.source), "--", str(fake_binary),
                             "--synthetic-never-executed"]


@pytest.mark.parametrize("problem", ["scratch-alias", "other-attempt", "extra-read", "unselected-view-file",
                                    "prefilled-rows", "skill-over-controller"])
def test_preparation_refuses_paths_outside_owned_business_inputs(projection, problem):
    f = projection
    kwargs = {}
    if problem == "scratch-alias":
        scratch = f.attempt / "tmp"
        scratch.rmdir()
        scratch.symlink_to(f.state, target_is_directory=True)
    elif problem == "other-attempt":
        kwargs["selected_attempt"] = "attempt_different"
    elif problem == "extra-read":
        kwargs["more_reads"] = (f.state / "controller.sqlite",)
    elif problem == "unselected-view-file":
        (f.view / "extra.txt").write_text("synthetic unselected file")
    elif problem == "prefilled-rows":
        kwargs["invocation_updates"] = {"mounts": [
            ProviderMount(source=str(f.state), target=str(f.state), permission="write", purpose="scratch")]}
    elif problem == "skill-over-controller":
        f.rows[0]["target"] = str(f.state / "other-controller-dir")
    with pytest.raises((PolicyViolation, ReviewMaterialChanged)):
        business(f, **kwargs)


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("relative", ["..", ".", ".aa2", ".aa2/controller.sqlite"])
def test_adapter_mount_cannot_reopen_project_by_backing_or_destination(projection, tmp_path, side, relative):
    f = projection
    paths = {"source": str(tmp_path / "safe-runtime"), "target": "/synthetic-runtime"}
    paths[side] = str((f.state.parent / relative).resolve())
    row = ProviderMount(**paths, purpose="runtime", permission="read")
    with pytest.raises(PolicyViolation, match="overlaps the project or controller state"):
        require_adapter_outside_project(f.state.parent, [row])
