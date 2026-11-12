"""Controller document annotations are same-source, exact and recoverable."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.faults import StateConflict

candidate = candidate_fixture


def prepared(candidate):
    service, ref, _ = candidate
    data = service.record(ref)
    data["spec"]["generated_paths"] = ["app.py"]
    service._save(ref, data)
    ref = sealed(service, ref, lambda p: (p / "app.py").write_text("# actual author source\n"))
    service.precheck(ref)
    return service, ref


def derive(service, ref):
    return service.derive_text(ref, generator="fixture-annotation", version="1", path="app.py",
                               text="# actual author source\n# controller annotation\n")


def test_static_derivation_preserves_author_seal_and_same_source(candidate):
    service, ref = prepared(candidate)
    updated, receipt = derive(service, ref)
    assert updated.source == ref.source and updated.directory_identity == ref.directory_identity
    assert updated.seal != ref.seal and service.record(updated)["author_seal"] == ref.seal
    assert service.artifacts.json(receipt)["input_seal"] == ref.seal
    assert Path(ref.source, "app.py").stat().st_mode & 0o777 == 0o644
    assert derive(service, ref) == (updated, receipt)


@pytest.mark.parametrize("boundary", ["after_file", "after_seal", "after_receipt"])
def test_static_derivation_interruptions_do_not_repeat_writes(candidate, monkeypatch, boundary):
    service, ref = prepared(candidate)
    if boundary == "after_file":
        from auto_agents_2 import safe_files
        target, name, original = safe_files, "write_regular", safe_files.write_regular
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("injected static interruption")
    elif boundary == "after_seal":
        target, name, original = service, "_save", service._save
        def interrupt(ref, data):
            original(ref, data)
            if data["status"] == "AUTHOR_SEALED":
                raise OSError("injected static interruption")
    else:
        target, name, original = service.store, "checkpoint", service.store.checkpoint
        def interrupt(run, key, value):
            if key.startswith("candidate-static/") and value.get("status") == "completed":
                raise OSError("injected static interruption")
            original(run, key, value)
    monkeypatch.setattr(target, name, interrupt)
    with pytest.raises(OSError):
        derive(service, ref)
    monkeypatch.setattr(target, name, original)
    def no_write(*args, **kwargs):
        raise AssertionError("The exact static postimage must not be rewritten")
    monkeypatch.setattr("auto_agents_2.safe_files.write_regular", no_write)
    updated, _ = derive(service, ref)
    assert service.record(updated)["status"] == "PRECHECKED"
    assert len(service.record(updated)["derivations"]) == 1


def test_static_generator_preserves_third_postimage(candidate, monkeypatch):
    service, ref = prepared(candidate)
    original = service.begin_derivation
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("injected before static write")
    monkeypatch.setattr(service, "begin_derivation", interrupt)
    with pytest.raises(OSError):
        derive(service, ref)
    monkeypatch.setattr(service, "begin_derivation", original)
    path = Path(ref.source) / "app.py"
    path.write_text("third user content\n")
    with pytest.raises(StateConflict, match="third postimage"):
        derive(service, ref)
    assert path.read_text() == "third user content\n"
    assert service.record(ref)["pending_derivation"]


@pytest.mark.parametrize("fault", [None, "after_file", "after_parent", "third_file", "parent_mode", "undeclared"])
def test_new_static_document_requires_exact_output_and_preserves_interruption(candidate, monkeypatch, fault):
    service, ref, _ = candidate
    target = "docs/runtime/guide.md"
    data = service.record(ref)
    data["spec"]["generated_paths"] = [] if fault == "undeclared" else [target]
    data["spec"]["allowed_paths"] = ["app.py"]
    service._save(ref, data)
    ref = sealed(service, ref, lambda p: (p / "app.py").write_text("value = 2\n"))
    service.precheck(ref)
    def produce():
        return service.derive_text(ref, generator="fixture-new-runtime-document", version="1",
                                   path=target, text="# Exact controller guide\n")
    from auto_agents_2 import safe_files
    original = safe_files.write_regular
    if fault in {"after_file", "after_parent", "third_file", "parent_mode"}:
        def interrupted(*args, **kwargs):
            if fault in {"after_file", "third_file"}:
                original(*args, **kwargs)
            raise OSError("controlled new-document interruption")
        monkeypatch.setattr(safe_files, "write_regular", interrupted)
        with pytest.raises(OSError, match="new-document interruption"):
            produce()
        monkeypatch.setattr(safe_files, "write_regular", original)
    path = Path(ref.source) / target
    if fault in {"third_file", "parent_mode", "undeclared"}:
        from auto_agents_2.errors import PolicyViolation
        if fault == "third_file":
            path.write_text("Concurrent user content\n")
        elif fault == "parent_mode":
            path.parent.chmod(0o700)
        with pytest.raises((StateConflict, PolicyViolation)):
            produce()
        if fault == "third_file":
            assert path.read_text() == "Concurrent user content\n"
        if fault == "undeclared":
            assert not path.parent.exists()
        assert not service.record(ref).get("derivations")
        return
    if fault == "after_file":
        def no_write(*args, **kwargs):
            raise AssertionError("Exact completed static bytes cannot be written again")
        monkeypatch.setattr(safe_files, "write_regular", no_write)
    updated, receipt = produce()
    assert updated.source == ref.source and path.read_text() == "# Exact controller guide\n"
    assert path.stat().st_mode & 0o777 == 0o644 and path.parent.stat().st_mode & 0o777 == 0o755
    assert service.record(updated)["author_seal"] == ref.seal
    assert service.artifacts.json(receipt)["outputs"] == [target]
    assert {row["path"] for row in service.artifacts.json(receipt)["delta"]} == {"docs", "docs/runtime", target}
    assert produce() == (updated, receipt)
