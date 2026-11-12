"""Late-bound lock paths require exact completed preparation, never author scope."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2 import candidate_exports
from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.environment import Environment
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.util import digest
from auto_agents_2.workspace import git

candidate = candidate_fixture


def prepared(candidate, *, author_export=False):
    service, initial, project = candidate
    fingerprint = digest("controlled environment fixture")
    output = "docs/aa2/environments/" + fingerprint + "/requirements.lock"
    spec = CandidateSpec(run=initial.run, operation="readme", stage="readme", purpose="documentation",
        generation=1, allowed_paths=["README.md", "docs", ".env.example"],
        contracts={candidate_exports.GENERATOR: candidate_exports.CONTRACT})
    ref = service.create(spec, git(project, "rev-parse", "HEAD"))
    def author(source):
        (source / "README.md").write_text("# User documentation\n")
        if author_export:
            (source / output).parent.mkdir(parents=True)
            (source / output).write_text("Unverified author lock\n")
    ref = sealed(service, ref, author)
    if author_export:
        return service, ref, output
    service.precheck(ref)
    service.authorize_execution(ref)
    prefix = project / ".aa2/fixture-environment"
    prefix.mkdir()
    (prefix / "aa2-pip.lock").write_text("-e " + str(prefix / "aa2-source") + "\n")
    (prefix / "aa2-conda.lock").write_text("@EXPLICIT\n# Synthetic export only\n")
    environment = Environment(prefix, fingerprint)
    completion = {"version": 1, "status": "completed", "final_seal": ref.seal, "plan_hash": "fixture-plan",
        "environment": {"prefix": str(prefix), "fingerprint": fingerprint, "resolution": {}, "candidate_source": {}}}
    service.store.checkpoint(ref.run, "candidate-environment/" + ref.id, completion)
    engine = SimpleNamespace(authoring=SimpleNamespace(candidates=service), store=service.store,
        artifacts=service.artifacts, environments=SimpleNamespace(valid=lambda path, value: path == prefix and value == fingerprint))
    return engine, ref, environment, output


def test_environment_export_contract_never_authorizes_author_writes(candidate):
    service, ref, output = prepared(candidate, author_export=True)
    with pytest.raises(PolicyViolation, match="owning stage"):
        service.precheck(ref)
    assert Path(ref.source, output).read_text() == "Unverified author lock\n"
    assert not service.record(ref).get("execution_gate")


def test_environment_export_rechecks_installed_integrity_after_capture(candidate):
    engine, ref, environment, output = prepared(candidate)
    calls = []
    def changed(prefix, fingerprint):
        calls.append((prefix, fingerprint))
        return len(calls) == 1
    engine.environments.valid = changed
    with pytest.raises(StateConflict, match="changed while"):
        candidate_exports.reserve(engine, ref, environment)
    assert len(calls) == 2
    assert engine.store.get(ref.run, "candidate-environment-exports/" + ref.id) is None
    assert not Path(ref.source, output).parent.exists()


@pytest.mark.parametrize("fault", [None, "unfinished", "forged_owner", "wrong_text", "after_file", "completion_drift"])
def test_environment_export_resolves_only_exact_completed_output_bytes(candidate, monkeypatch, fault):
    engine, ref, environment, output = prepared(candidate)
    service = engine.authoring.candidates
    key = "candidate-environment/" + ref.id
    if fault == "unfinished":
        engine.store.checkpoint(ref.run, key, {**engine.store.get(ref.run, key), "status": "started"})
        with pytest.raises(StateConflict, match="completed"):
            candidate_exports.reserve(engine, ref, environment)
        assert not Path(ref.source, output).parent.exists()
        return
    proof_ref = candidate_exports.reserve(engine, ref, environment)
    proof = engine.artifacts.json(proof_ref)
    assert proof_ref == candidate_exports.reserve(engine, ref, environment)
    assert engine.artifacts.bytes(proof["outputs"][output]) == b"-e .\n"
    if fault == "forged_owner":
        forged = engine.artifacts.put({**proof, "contract": "different-contract"}, "candidate_environment_exports")
        engine.store.checkpoint(ref.run, "candidate-environment-exports/" + ref.id, forged)
    def produce():
        return service.derive_text(ref, generator=candidate_exports.GENERATOR, version=candidate_exports.VERSION,
            path=output, text="Substituted bytes\n" if fault == "wrong_text" else "-e .\n")
    if fault in {"forged_owner", "wrong_text"}:
        with pytest.raises(StateConflict):
            produce()
        assert not Path(ref.source, output).parent.exists()
        return
    if fault == "after_file":
        from auto_agents_2 import safe_files
        original = safe_files.write_regular
        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("controlled export interruption")
        monkeypatch.setattr(safe_files, "write_regular", interrupted)
        with pytest.raises(OSError, match="export interruption"):
            produce()
        def no_rewrite(*args, **kwargs):
            raise AssertionError("Export postimage must not be rewritten on restart")
        monkeypatch.setattr(safe_files, "write_regular", no_rewrite)
    updated, receipt = produce()
    assert updated.source == ref.source and Path(ref.source, output).read_text() == "-e .\n"
    assert not service.record(updated)["spec"]["generated_paths"]
    intent = engine.artifacts.json(engine.artifacts.json(receipt)["intent"])
    assert intent["output_reservation"] == proof_ref
    assert produce() == (updated, receipt)
    if fault == "completion_drift":
        completion = engine.store.get(ref.run, key)
        engine.store.checkpoint(ref.run, key, {**completion, "plan_hash": "unrelated-plan"})
        with pytest.raises(StateConflict):
            service.precheck(updated)
        assert not service.record(updated).get("acceptance")
