"""Formal execution and controller derivation boundaries on the authored source."""
import sys
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Command
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.verification import VerificationService

candidate = candidate_fixture


def declaration(service, ref, paths):
    data = service.record(ref)
    data["spec"]["generated_paths"] = paths
    service._save(ref, data)


def test_protected_delta_blocks_execution_without_a_review(candidate):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda p: (p / "test_app.py").write_text("assert False\n"))
    precheck = service.precheck(ref)
    assert service.artifacts.json(precheck)["protected_paths"] == ["test_app.py"]
    with pytest.raises(StateConflict, match="independent protection review"):
        service.authorize_execution(ref)
    with pytest.raises(StateConflict, match="not authorized"):
        service.execution_binding(ref, [])


@pytest.mark.parametrize("path", [".gitignore", ".gitattributes", "package-lock.json", "pyproject.toml"])
def test_config_and_ignore_changes_require_protection_review(candidate, path):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda p: (p / path).write_text("changed\n"))
    service.precheck(ref)
    with pytest.raises(StateConflict, match="independent protection review"):
        service.authorize_execution(ref)


def test_generator_exact_targets_new_seal_and_supplemental_protection(candidate):
    service, ref, _ = candidate
    declaration(service, ref, ["package-lock.json"])
    ref = sealed(service, ref, lambda _: None)
    author_seal = ref.seal
    service.precheck(ref)
    service.authorize_execution(ref)
    intent = service.begin_derivation(ref, generator="lock-fixture", version="1", outputs=["package-lock.json"],
                                      execution=True)
    (Path(ref.source) / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
    updated, receipt = service.finish_derivation(ref, intent, cleanup={"status": "cleaned", "identity": "fixture"})
    assert updated.source == ref.source and updated.seal != author_seal
    assert service.record(updated)["author_seal"] == author_seal
    assert "package-lock.json" not in service.artifacts.json(author_seal)["entries"]
    assert service.artifacts.json(receipt)["input_seal"] == author_seal
    with pytest.raises(StateConflict, match="independent protection review"):
        service.authorize_execution(updated)
    with pytest.raises(StateConflict, match="identity changed"):
        service.execution_binding(ref, [])


@pytest.mark.parametrize("extra", ["app.py", "test_app.py", "ignored.bin"])
def test_generator_undeclared_writes_preserve_intent_and_block(candidate, extra):
    service, ref, _ = candidate
    declaration(service, ref, ["next-env.d.ts"])
    ref = sealed(service, ref, lambda _: None)
    service.precheck(ref)
    intent = service.begin_derivation(ref, generator="types-fixture", version="1", outputs=["next-env.d.ts"])
    (Path(ref.source) / "next-env.d.ts").write_text("// fixture declaration\n")
    (Path(ref.source) / extra).write_text("unknown postimage\n")
    with pytest.raises(StateConflict, match="undeclared source"):
        service.finish_derivation(ref, intent, cleanup={"status": "cleaned", "identity": "fixture"})
    assert service.record(ref)["pending_derivation"] == intent
    assert (Path(ref.source) / extra).read_text() == "unknown postimage\n"
    with pytest.raises(StateConflict):
        service.begin_derivation(ref, generator="types-fixture", version="1", outputs=["next-env.d.ts"])


def test_runtime_mount_must_not_shadow_any_author_source(candidate):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda _: None)
    service.precheck(ref)
    service.authorize_execution(ref)
    backing = Path(ref.source).parent / "runtime/dependency"
    backing.mkdir()
    with pytest.raises(PolicyViolation, match="masks source"):
        service.execution_binding(ref, [], mounts=[{"path": "app.py", "backing": str(backing)}])


async def test_formal_command_runs_on_same_source_and_reuses_completed_observation(candidate, monkeypatch):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda p: (p / "app.py").write_text("value = 7\n"))
    service.precheck(ref)
    service.authorize_execution(ref)
    command = Command(argv=[sys.executable, "-B", "-c",
        "import pathlib; assert pathlib.Path.cwd() == pathlib.Path(" + repr(ref.source) + "); "
        "assert pathlib.Path('app.py').read_text() == 'value = 7\\n'; print('same-source verified')"])
    binding = service.execution_binding(ref, [command], environment={"fingerprint": "host"})
    verifier = VerificationService(service.store.root, SandboxRunner(service.store.root), service.resources)
    results = await verifier.run_candidate(binding)
    assert len(results) == 1 and results[0].exit_code == 0
    assert "same-source verified" in results[0].output
    service.verify_seal(ref, ref.seal)
    async def no_replay(*args, **kwargs):
        raise AssertionError("completed verification was executed again")
    monkeypatch.setattr(verifier, "run", no_replay)
    assert await verifier.run_candidate(binding) == results


async def test_postcheck_ignored_file_drift_cannot_publish_success(candidate, monkeypatch):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda _: None)
    service.precheck(ref)
    service.authorize_execution(ref)
    binding = service.execution_binding(ref, [], environment={"fingerprint": "host"})
    verifier = VerificationService(service.store.root, SandboxRunner(service.store.root), service.resources)
    async def mutate(*args):
        (Path(ref.source) / "after-check.bin").write_bytes(b"\x00")
        return []
    monkeypatch.setattr(verifier, "run", mutate)
    with pytest.raises(StateConflict, match="drifted"):
        await verifier.run_candidate(binding)
    with pytest.raises(StateConflict):
        await verifier.run_candidate(binding)
