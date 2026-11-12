"""Bind the actual traversal descriptor to the expected source root identity."""
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2 import candidate_workspace
from auto_agents_2.candidate_workspace import scoped_source_manifest, source_identity_scope
from auto_agents_2.faults import StateConflict

candidate = candidate_fixture


@pytest.mark.parametrize("consumer", ["verify", "manifest", "author_seal", "derivation"])
@pytest.mark.parametrize("mutation", ["chmod", "replace"])
def test_change_immediately_before_collection_open_is_not_adopted(candidate, monkeypatch, consumer, mutation):
    service, ref, _ = candidate
    if consumer == "author_seal":
        access = service.begin_write(ref, attempt="root-race-fixture")
        service.quiesce(access, {"version": 1, "status": "cleaned", "attempt": "root-race-fixture",
                                "supervisor": "fixture-supervisor", "lease": access.lease})
    else:
        ref = sealed(service, ref, lambda _: None)
    source = Path(ref.source)
    if consumer == "derivation":
        data = service.record(ref)
        data["spec"]["generated_paths"] = ["generated.txt"]
        service._save(ref, data)
        service.precheck(ref)
        intent = service.begin_derivation(ref, generator="fixture", version="1", outputs=["generated.txt"])
        (source / "generated.txt").write_text("known generator output")
    before = service.store.get(ref.run, service._key(ref.id))
    original = candidate_workspace.directory_fd
    opens = 0
    @contextmanager
    def raced(path, **options):
        nonlocal opens
        if path == source:
            opens += 1
            if opens == 2:  # record()/identity check finished; collect has not opened its FD yet.
                if mutation == "chmod":
                    source.chmod(0o777)
                else:
                    retained = source.with_name("retained-root-before-replacement")
                    source.rename(retained)
                    shutil.copytree(retained, source)
        with original(path, **options) as fd:
            yield fd
    monkeypatch.setattr(candidate_workspace, "directory_fd", raced)
    with pytest.raises(StateConflict):
        if consumer == "verify":
            service.verify_seal(ref, ref.seal)
        elif consumer == "manifest":
            with source_identity_scope(ref):
                scoped_source_manifest(source)
        elif consumer == "author_seal":
            service.seal_author(ref)
        else:
            service.finish_derivation(ref, intent, cleanup={"status": "cleaned", "identity": "fixture"})
    assert opens >= 2
    if mutation == "chmod":
        assert source.stat().st_mode & 0o777 == 0o777
    else:
        assert source.stat().st_ino != ref.directory_identity[1]
    assert service.store.get(ref.run, service._key(ref.id)) == before
