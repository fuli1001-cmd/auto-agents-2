"""Execution mappings, real output mounts and finite source generators."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.authoring import AuthoringService
from auto_agents_2.candidate_workspace import execution_path, execution_scope
from auto_agents_2.config import ConfigStore
from auto_agents_2.environment import Environment, EnvironmentManager
from auto_agents_2.errors import EnvironmentCommandError, PolicyViolation
from auto_agents_2.evidence import input_identity, reusable
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Command, ReviewResult
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.verification import VerificationService

candidate = candidate_fixture


@pytest.mark.parametrize("entry", ["environment", "node", "checks", "browser", "preview"])
async def test_bare_candidate_path_cannot_bypass_formal_execution_gate(candidate, monkeypatch, entry):
    from auto_agents_2.design import PreviewServer, inspect_prototype
    service, ref, project = candidate
    source = Path(ref.source)
    manager = EnvironmentManager(ConfigStore(project), SandboxRunner(service.store.root))
    verifier = VerificationService(service.store.root, manager.sandbox, service.resources)
    def forbidden(*args, **kwargs):
        raise AssertionError("execution was reached before the candidate protection gate")
    monkeypatch.setattr(manager.sandbox, "spawn", forbidden)
    with pytest.raises(PolicyViolation, match="explicit execution binding"):
        if entry == "environment":
            await manager.ensure(source, "python")
        elif entry == "node":
            await manager.install_node(source, Environment(Path(sys.prefix), "fixture"))
        elif entry == "checks":
            await verifier.run([], source)
        elif entry == "browser":
            await inspect_prototype(source, project / "unused-output")
        else:
            PreviewServer(source)


async def protect(service, ref, *, approved=True):
    service.precheck(ref)
    async def review(stage, context, schema, workspace, rid, operation, fresh, *, access):
        assert stage == "review" and fresh and access.mode == "read_only"
        assert context["candidate_seal"] == ref.seal
        result = ReviewResult(approved=approved, summary="Controlled independent protection fixture")
        service.store.checkpoint(rid, "invocation/" + operation, {"result": result.model_dump()})
        return result
    author = AuthoringService(service.store, service.resources, SimpleNamespace(invoke=review))
    return await author.review_protection(ref, {"requirements": "Preserve every assertion"})


async def test_build_and_inputs_use_backing_while_source_remains_same(candidate):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda _: None)
    await protect(service, ref)
    service.prepare_runtime(ref, [{"path": "dist", "role": "output"}, {"path": "node_modules", "role": "dependency"}])
    source = Path(ref.source)
    modules = source.parent / "runtime/node_modules"
    (modules / "fixture.txt").write_text("dependency")
    command = Command(argv=[sys.executable, "-B", "-c", "from pathlib import Path; "
        "assert Path('node_modules/fixture.txt').read_text() == 'dependency'; "
        "Path('dist/result.txt').write_text(Path('app.py').read_text())"], outputs=["dist"])
    binding = service.execution_binding(ref, [command], environment={"fingerprint": "host"})
    verifier = VerificationService(service.store.root, SandboxRunner(service.store.root), service.resources)
    results = await verifier.run_candidate(binding)
    assert results[0].exit_code == 0, results[0].output
    assert not list((source / "dist").iterdir())
    assert (source.parent / "runtime/dist/result.txt").read_text() == "value = 1\n"
    service.verify_seal(ref, ref.seal)
    with execution_scope(binding, service):
        assert reusable([command], results, source, None, service.artifacts).allowed
        before = input_identity(source, command)
        (modules / "fixture.txt").write_text("different dependency")
        assert input_identity(source, command) != before
    with pytest.raises(StateConflict, match="binding changed"):
        await verifier.run_candidate(binding)


def test_runtime_registration_does_not_hide_authored_dependency_directory(candidate):
    service, ref, _ = candidate
    def edit(source):
        (source / "node_modules").mkdir()
        (source / "node_modules/author.txt").write_text("author output")
    ref = sealed(service, ref, edit)
    service.precheck(ref)
    with pytest.raises(PolicyViolation, match="masks source"):
        service.prepare_runtime(ref, [{"path": "node_modules", "role": "dependency"}])
    assert (Path(ref.source) / "node_modules/author.txt").read_text() == "author output"


async def test_real_npm_lock_is_derived_on_same_source_and_needs_supplemental_review(candidate):
    service, ref, project = candidate
    data = service.record(ref)
    data["spec"]["generated_paths"] = ["package-lock.json"]
    service._save(ref, data)
    ref = sealed(service, ref, lambda p: (p / "package.json").write_text(json.dumps({
        "name": "isolated-candidate-fixture", "version": "1.0.0", "private": True})))
    await protect(service, ref)
    environment = Environment(Path(sys.prefix), "fixture-existing-toolchain")
    binding = service.execution_binding(ref, [], environment=environment.execution_binding())
    manager = EnvironmentManager(ConfigStore(project), SandboxRunner(service.store.root))
    updated, receipt = await manager.generate_candidate_lock(binding, environment)
    assert updated.source == ref.source
    assert service.artifacts.json(receipt)["generator"] == "npm-package-lock-only"
    assert json.loads((Path(ref.source) / "package-lock.json").read_text())["lockfileVersion"] in {2, 3}
    with pytest.raises(StateConflict, match="independent protection review"):
        service.authorize_execution(updated)
    assert "package-lock.json" not in service.artifacts.json(service.record(updated)["author_seal"])["entries"]


@pytest.mark.parametrize("mutate_config", [False, True])
async def test_next_type_generator_gets_only_declared_source_target(candidate, mutate_config):
    service, ref, project = candidate
    data = service.record(ref)
    data["spec"]["generated_paths"] = ["next-env.d.ts"]
    service._save(ref, data)
    ref = sealed(service, ref, lambda p: (p / "tsconfig.json").write_text("{}\n"))
    await protect(service, ref)
    service.prepare_runtime(ref, [{"path": "node_modules", "role": "dependency"}, {"path": ".next", "role": "output"}])
    source = Path(ref.source)
    package = source.parent / "runtime/node_modules/next"
    (package / "dist/bin").mkdir(parents=True)
    (package / "package.json").write_text('{"version":"15.5.0"}')
    body = "require('fs').writeFileSync('next-env.d.ts', '// This file should not be edited\\n');\n"
    if mutate_config:
        body += "require('fs').writeFileSync('tsconfig.json', 'unsafe');\n"
    (package / "dist/bin/next").write_text(body)
    environment = Environment(Path(sys.prefix), "fixture-existing-toolchain")
    binding = service.execution_binding(ref, [], environment=environment.execution_binding())
    manager = EnvironmentManager(ConfigStore(project), SandboxRunner(service.store.root))
    if mutate_config:
        with pytest.raises(EnvironmentCommandError, match="EROFS"):
            await manager.generate_candidate_types(binding, environment)
        assert service.record(ref)["pending_derivation"]
        assert (source / "next-env.d.ts").read_text() == "// This file should not be edited\n"
    else:
        updated, receipt = await manager.generate_candidate_types(binding, environment)
        assert updated.source == ref.source and updated.seal != ref.seal
        assert service.artifacts.json(receipt)["outputs"] == ["next-env.d.ts"]
        service.verify_seal(updated, updated.seal)
    assert (source / "tsconfig.json").read_text() == "{}\n"


async def test_readonly_editable_alias_points_at_candidate_inode(candidate):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda p: (p / "app.py").write_text("value = 99\n"))
    await protect(service, ref)
    # Isolated dependency-build snapshot is deliberately stale. The execution
    # alias must read the author directory, not this installation input copy.
    prefix = service.store.root / "environments/fixture"
    (prefix / "aa2-source").mkdir(parents=True)
    (prefix / "aa2-source/app.py").write_text("value = -1\n")
    env_binding = {"fingerprint": "fixture", "prefix": str(prefix), "candidate_source": {
        "source": ref.source, "editable": True}}
    binding = service.execution_binding(ref, [], environment=env_binding)
    sandbox = SandboxRunner(service.store.root)
    with execution_scope(binding, service):
        assert execution_path(Path(ref.source) / "app.py") == Path(ref.source) / "app.py"
        process = await sandbox.spawn([sys.executable, "-B", "-c",
            "from pathlib import Path; import os; "
            f"source=Path({ref.source!r}); alias=Path({str(prefix / 'aa2-source')!r}); "
            "assert (alias/'app.py').read_text() == 'value = 99\\n'; "
            "assert os.stat(alias/'app.py').st_ino == os.stat(source/'app.py').st_ino"],
            Path(ref.source), {}, [], readable=[Path(sys.prefix), prefix])
        try:
            stdout, stderr = await process.communicate()
            assert process.returncode == 0, stderr
        finally:
            await sandbox.stop(process)
    assert (prefix / "aa2-source/app.py").read_text() == "value = -1\n"
