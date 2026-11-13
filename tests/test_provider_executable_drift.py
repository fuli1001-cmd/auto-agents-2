"""Synthetic executable identity only; no installed provider is run or replaced."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture

from auto_agents_2.config import ConfigStore
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ImplementationMetadata, strict_schema
from auto_agents_2.providers import ProviderRouter
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import digest, write_json

candidate = candidate_fixture


def router_for(service, project):
    binary = project / "EXAMPLE_PROVIDER_NOT_EXECUTED"
    binary.write_bytes(b"EXAMPLE_OLD_EXECUTABLE_IDENTITY\n")
    binary.chmod(0o755)
    config = ConfigStore(project)
    body = config.load().model_dump(mode="json")
    selected = body["providers"]["antigravity"]
    selected.update(binary=str(binary), profile_map={name: {"model": "EXAMPLE_MODEL_NOT_CALLED", "effort": "high"}
                                                  for name in ("balanced", "deep", "max")})
    body.update(active_provider="antigravity", providers={"antigravity": selected})
    write_json(config.path, body)
    class NoNativeInputs:
        def native_home(self, environment):
            return project / "EXAMPLE_EMPTY_NATIVE_HOME"
        def input_files(self, effective):
            return ()
    router = ProviderRouter(config, service.store, SandboxRunner(service.store.root),
                            transports={"antigravity": NoNativeInputs()})
    return router, binary


def test_current_executable_bytes_change_existing_execution_fingerprint(candidate):
    service, _, project = candidate
    router, binary = router_for(service, project)
    old = router.effective("implement", "antigravity")
    binary.write_bytes(b"EXAMPLE_CHANGED_EXECUTABLE_IDENTITY\n")
    new = router.effective("implement", "antigravity")
    assert old["fingerprint"] != new["fingerprint"]
    assert old["model"] == new["model"] == "EXAMPLE_MODEL_NOT_CALLED"
    assert old["effort"] == new["effort"] == "high"
    assert old["binary"] == new["binary"] == str(binary)
    assert not list((service.store.root / "processes").glob("*.json"))


async def test_unknown_author_dispatch_is_not_refreshed_after_executable_identity_change(candidate, monkeypatch):
    service, ref, project = candidate
    router, binary = router_for(service, project)
    access = service.begin_write(ref, attempt="persisted-fixture-attempt")
    operation = service.record(ref)["spec"]["operation"] + "/workspace/1"
    effective = router.effective("implement", "antigravity")
    key = "candidate-dispatch/" + access.lease
    original = {"version": 1, "status": "reserved", "input": digest([
        "implement", {}, strict_schema(ImplementationMetadata), access.model_dump()]),
        "provider": "antigravity", "model": effective["model"], "effort": effective["effort"],
        "config_hash": effective["fingerprint"], "attempt": "persisted-fixture-attempt"}
    service.store.checkpoints(ref.run, {key: original, "rounds/T1": {"round": 7}})
    with service.store.connect() as db:
        wire = service.store.checkpoint_wire_bytes_db(db, ref.run, key)
    binary.write_bytes(b"EXAMPLE_CHANGED_EXECUTABLE_IDENTITY\n")
    async def forbidden(*args, **kwargs):
        pytest.fail("identity drift or unknown outcome was dispatched")
    monkeypatch.setattr(router, "_call", forbidden)
    monkeypatch.setattr(router.sandbox, "spawn", forbidden)
    for _ in range(2):
        with pytest.raises(StateConflict, match="already reserved or failed"):
            await router.invoke("implement", {}, ImplementationMetadata, Path(ref.source), ref.run, operation, access=access)
    assert service.store.get(ref.run, key) == original
    with service.store.connect() as db:
        assert service.store.checkpoint_wire_bytes_db(db, ref.run, key) == wire
        assert not service.store.checkpoint_rows_db(db, ref.run, prefix="infra/")
    assert service.store.get(ref.run, "rounds/T1") == {"round": 7}
    assert service.record(ref)["status"] == "WRITING"
    assert not list((service.store.root / "processes").glob("*.json"))
