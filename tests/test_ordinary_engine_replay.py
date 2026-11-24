"""Synthetic post-router crash: only durable public transport and cleanup are read."""

import pytest
from test_ordinary_provider_resolution import no_native_io, ordinary

from auto_agents_2.candidate_workspace import CandidateRef, WorkspaceAccess
from auto_agents_2.evidence import invocation_identity
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata, strict_schema
from auto_agents_2.providers import ORDINARY_EXECUTION_PROTOCOL
from auto_agents_2.util import digest, write_json


@pytest.fixture
def completion(ordinary, monkeypatch):
    engine, native, _, _ = ordinary

    def create(kind):
        cfg = engine.config.load()
        cfg.active_provider = "ordinary-code" if kind == "codex" else "ordinary-agy"
        write_json(engine.config.path, cfg.model_dump(mode="json"))
        stage, key = "readme", "readme/workspace/1"
        rid = engine.store.admit("synthetic-source", {})["id"]
        work = engine.store.root / "candidates" / rid / "candidate_fixture" / "source"
        work.mkdir(parents=True)
        seal = {"hash": digest("original synthetic source")}
        candidate = CandidateRef(run=rid, id="candidate_fixture", source=str(work),
                                 directory_identity=[1, 2], directory_mode=0o700, baseline={}, seal=seal)
        access = WorkspaceAccess(mode="candidate_write", purpose="documentation",
                                 candidate=candidate, lease="lease", input_seal=seal)
        cfg, context, schema = engine.config.load(), {"scope": "synthetic exact request"}, DocumentMetadata
        provider, selection, access_hash = cfg.active_provider, digest("original public selection"), digest(access.model_dump())
        scope = digest(["ordinary fixture owner", rid, key])
        schema_wire = strict_schema(schema)
        logical_attempt, attempt = "author_fixture", "attempt_fixture"
        result = DocumentMetadata(output_protocol="workspace-files-v1", summary="accepted fixture result")
        body = result.model_dump(mode="json")
        artifact = engine.artifacts.put(body, stage)
        source = digest(seal)
        execution = digest([ORDINARY_EXECUTION_PROTOCOL, stage, selection])
        engine_identity = invocation_identity(stage, context, schema, work, cfg, source, execution)
        transport_identity = invocation_identity(stage, context, schema, work, cfg, source,
            digest(["ordinary-shared-transport-v1", provider, selection]))
        transport = {"version": 1, "kind": kind, "selection": selection, "owner": scope,
                     "request": digest([context, schema_wire]), "schema": digest(schema_wire),
                     "access": access_hash, "source_seal": source, "logical_attempt": logical_attempt,
                     "engine_identity": engine_identity}
        supervisor = str(engine.store.root / "processes" / "managed.json")
        invocation_key, result_key = "invocation/" + key, "provider-result/" + key
        infra_key = "infra/" + key + "/" + provider
        cleanup_key, writer_key = "provider-cleanup/" + attempt, "candidate-cleanup/" + logical_attempt
        rows = {
            invocation_key: {"attempt": attempt, "provider": provider, "identity": transport_identity,
                "result": body, "artifact": artifact, "cleanup_record": supervisor, "workspace_access": access_hash,
                "ordinary_transport": dict(transport)},
            result_key: {"attempt": attempt, "artifact": artifact, "ordinary_transport": dict(transport)},
            infra_key: {"version": 1, "kind": "ordinary_shared_provider", "status": "completed", "pending": False,
                "run": rid, "stage": stage, "operation": key, "provider": provider, "role": "author",
                "attempt": attempt, "logical_attempt": logical_attempt, "owner": scope, "process_record": supervisor},
            cleanup_key: {"version": 1, "run": rid, "attempt": attempt, "operation": key, "stage": stage,
                "provider": provider, "config_hash": selection, "input_identity": transport_identity,
                "status": "cleaned", "supervisor": supervisor, "supervisor_pid": 2, "command_pid": 3,
                "process_start": "4", "outcome": "success"},
            writer_key: {"version": 1, "attempt": logical_attempt, "transport_attempt": attempt, "status": "cleaned",
                "supervisor": supervisor, "lease": access.lease, "outcome": "success"},
        }
        no_native_io(monkeypatch, native)

        def forbidden(*args, **kwargs):
            pytest.fail("Committed ordinary replay resolved or launched a native runtime")

        for name in ("invoke", "effective", "execution_identity", "_session_overlay"):
            monkeypatch.setattr(engine.agent, name, forbidden)
        monkeypatch.setattr(engine.config, "resolve_ordinary", forbidden)
        return stage, context, schema, work, rid, key, access, invocation_key, result_key, infra_key, cleanup_key, writer_key, rows, result

    return engine, create


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
async def test_crash_after_ordinary_router_publish_recovers_using_original_cleanup(completion, kind):
    engine, create = completion
    stage, context, schema, work, rid, key, access, invocation, output, _, _, _, rows, result = create(kind)
    engine.store.checkpoints(rid, rows)
    for _ in range(2):
        assert await engine._invoke_once(stage, context, schema, work, rid, key, workspace_access=access) == result
    saved = engine.store.get(rid, invocation)
    assert saved["execution_protocol"] == ORDINARY_EXECUTION_PROTOCOL
    assert saved["identity"] == rows[output]["ordinary_transport"]["engine_identity"]
    assert saved["provider_receipt"]["ordinary_transport"] == rows[output]["ordinary_transport"]
    assert len([event for event in engine.store.events(rid) if event["kind"] == "artifact.created"]) == 1


@pytest.mark.parametrize("damage", ["request", "source", "missing-raw-invocation", "missing-result",
    "claim-without-result", "transport-drift", "claim", "missing-cleanup", "wrong-cleanup",
    "wrong-writer-cleanup", "result-artifact"])
async def test_crash_replay_refuses_mixed_or_unconfirmed_ordinary_evidence_without_dispatch(completion, damage):
    engine, create = completion
    stage, context, schema, work, rid, key, access, invocation, output, infra, cleanup, writer, rows, _ = create("antigravity")
    if damage == "request":
        context = {"scope": "different request"}
    elif damage == "source":
        access = access.model_copy(update={"input_seal": {"hash": "different seal"}})
    elif damage == "missing-raw-invocation":
        del rows[invocation]
    elif damage == "missing-result":
        del rows[output]
    elif damage == "claim-without-result":
        del rows[invocation], rows[output]
    elif damage == "transport-drift":
        rows[output]["ordinary_transport"]["selection"] = digest("shifted public selection")
    elif damage == "claim":
        rows[infra]["owner"] = digest("some other owner")
    elif damage == "missing-cleanup":
        del rows[cleanup]
    elif damage == "wrong-cleanup":
        rows[cleanup]["outcome"] = "error"
    elif damage == "wrong-writer-cleanup":
        rows[writer]["lease"] = "another-lease"
    elif damage == "result-artifact":
        rows[invocation]["result"] = {**rows[invocation]["result"], "summary": "different result"}
    engine.store.checkpoints(rid, rows)
    with pytest.raises(StateConflict):
        await engine._invoke_once(stage, context, schema, work, rid, key, workspace_access=access)
    assert engine.store.get(rid, invocation) == rows.get(invocation)
    assert not any(event["kind"] == "artifact.created" for event in engine.store.events(rid))
