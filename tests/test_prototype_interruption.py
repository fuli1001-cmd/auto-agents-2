"""A failed native writer keeps its own lease and result history, even when retrying."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_ordinary_dispatch as driver
from browser_fixtures import prototype_rows
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source

from auto_agents_2.errors import RecoveryStopped
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import IntakeResult
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.provider_failure import (
    CODEX_ROUTING_TIMEOUT,
    ProviderFailureFacts,
    verified_routing_timeout,
)
from auto_agents_2.util import digest

DIAGNOSTICS = (
    b"2026-01-02T03:04:05.111111Z ERROR codex_models_manager::manager: failed to refresh available models: request timed out\n"
    b"2026-01-02T03:04:10.222222Z ERROR codex_models_manager::manager: failed to initialize model catalog: request timed out\n"
    b'2026-01-02T03:04:30.333333Z  WARN codex_mcp_startup: MCP server unavailable server_name="codex_apps" reason="startup timed out"\n'
)
ERRORS = [{"type": "error", "message": f"Reconnecting... {i}/5 ({CODEX_ROUTING_TIMEOUT})"}
          for i in (2, 3, 4, 5, 1, 2, 3, 4, 5)]
END = [{"type": "error", "message": CODEX_ROUTING_TIMEOUT},
       {"type": "turn.failed", "error": {"message": CODEX_ROUTING_TIMEOUT}}]


def observation(stderr=DIAGNOSTICS, events=None):
    facts = ProviderFailureFacts("codex")
    for chunk in (stderr[:9], stderr[9:]):
        if chunk:
            facts.stream("stderr", chunk)
    for event in events or ERRORS + END:
        facts.event(event)
    return facts.record(run_id="fixture", attempt="attempt", stage="prototype", operation="prototype/workspace/1",
        provider="fixture", input_identity="input", process=SimpleNamespace(returncode=1),
        decoder=SimpleNamespace(finished=False, error=True), phase="terminal_validation", error=None)


def test_routing_timeout_is_verified_from_complete_facts_only():
    fact = observation()
    assert verified_routing_timeout(fact)
    assert verified_routing_timeout(observation(b""))
    assert CODEX_ROUTING_TIMEOUT not in json.dumps(fact)
    assert not verified_routing_timeout(observation(DIAGNOSTICS + b"additional timeout\n"))
    assert not verified_routing_timeout(observation(events=ERRORS[::-1] + END))
    for event in ({"type": "error", "message": "permission denied"},
                  {**ERRORS[-1], "code": "PERMISSION_DENIED"},
                  {"type": "item.completed", "item": {"status": "denied"}},
                  {"type": "turn.completed"}):
        assert not verified_routing_timeout(observation(events=[event, *ERRORS, *END]))
    for change in ({"errors_truncated": True}, {"terminal_count": 2}, {"projection_complete": False},
                   {"stderr_sample_truncated": True}, {"tool_error_count": 1}, {"returncode": 0},
                   {"stderr_lines": fact["stderr_lines"][1:]}, {"kind": "antigravity"}):
        assert not verified_routing_timeout({**fact, **change})


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("mode", ["retry", "pause", "edited", "receipt", "unknown", "crash", "profile"])
async def test_prototype_outage_uses_a_new_writer_only_after_exact_consent(product, monkeypatch, mode):
    engine, original, alias, kind, _ = product
    store, rid = engine.store, original.run
    work = engine.workspaces.allocate(rid, "integration", original.base)
    spec = IntakeResult(summary="UI", document="Show the fixture.", frontend=True)
    store.checkpoints(rid, {"baseline": original.base, "clarify": spec.model_dump()})
    first = engine.project.parent / "fixture-first-call"
    diagnostics = DIAGNOSTICS + (b"unknown\n" if mode == "unknown" else b"")
    failure = f"""
import json
if not pathlib.Path({str(first)!r}).exists():
    pathlib.Path({str(first)!r}).touch()
    sys.stdin.buffer.read()
    sys.stderr.buffer.write({diagnostics!r})
    for item in {ERRORS + END!r}:
        print(json.dumps(item))
    raise SystemExit(1)
"""
    monkeypatch.setattr(driver, "_PROTOTYPE_RESPONSE", failure + driver._PROTOTYPE_RESPONSE)
    driver.fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype")
    prompts = []
    claim_key = "infra/prototype/workspace/1/" + alias

    async def answer(question):
        prompts.append(question)
        if question["key"] == "prototype-approval":
            return "1"
        assert question["key"] == "provider/prototype/workspace/1"
        assert "临时" in question["prompt"] and "Codex" in question["prompt"] and "路由" in question["prompt"]
        assert not store.get(rid, "prototype")
        if mode == "pause" and len(prompts) == 1:
            return "n"
        if mode == "receipt":
            claim = store.get(rid, claim_key)
            store.checkpoint(rid, claim_key, {**claim, "owner": digest("changed")})
        if mode == "edited":
            author = store.get(rid, "authoring/" + digest(["prototype", 1]))
            (Path(author["candidate"]["source"]) / "README.md").write_text("Preserve this edit")
        return "y"

    async def browser(directory, output, actions):
        return prototype_rows(directory, actions, engine.artifacts)

    async def ensure(*args):
        pass

    async def prepare():
        with controller_lock(store.root):
            return await engine._prepare_prototype(rid, work, spec, spec.model_dump(), {}, spec.document,
                                                   frozen_design_candidates=[])

    monkeypatch.setattr(engine, "question_handler", answer)
    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", browser)
    if mode == "pause":
        with pytest.raises(asyncio.CancelledError):
            await prepare()
        assert store.get(rid, "author-sequence/prototype") == 1
        assert store.get(rid, claim_key)["pending"]
        assert store.question(prompts[0]["id"])["answer"] == "n"
    if mode in {"crash", "profile"}:
        save = store.checkpoints

        def interrupt(*args, **kwargs):
            save(*args, **kwargs)
            if kwargs.get("event") and kwargs["event"][0] == "prototype.timeout_archived":
                raise asyncio.CancelledError()

        with monkeypatch.context() as patch:
            patch.setattr(store, "checkpoints", interrupt)
            with pytest.raises(asyncio.CancelledError):
                await prepare()
        assert store.get(rid, "author-sequence/prototype") == 2 and len(prompts) == 1
        if mode == "profile":
            engine.config.activate("antigravity")
            with pytest.raises(RecoveryStopped):
                await prepare()
            assert not store.get(rid, "authoring/" + digest(["prototype", 2]))
            return
    if mode in {"edited", "receipt", "unknown"}:
        with pytest.raises((RecoveryStopped, StateConflict)):
            await prepare()
        assert len(prompts) == (0 if mode == "unknown" else 1)
        assert store.get(rid, "author-sequence/prototype") == 1
        assert store.get(rid, claim_key)["pending"] and not store.get(rid, "candidate/prototype-interrupted/1")
        return
    await prepare()
    archive = store.get(rid, "candidate/prototype-interrupted/1")
    assert archive["claim"]["pending"] and store.get(rid, claim_key)["status"] == "interrupted"
    assert store.get(rid, "author-sequence/prototype") == 2
    successor = store.get(rid, "authoring/" + digest(["prototype", 2]))
    assert successor["candidate"]["id"] != archive["author"]["candidate"]["id"]
    assert not store.get(rid, "invocation/prototype/workspace/1")
    assert store.get(rid, "invocation/prototype/workspace/2")["result"]
    assert prompts[-1]["key"] == "prototype-approval" and archive["question"] == prompts[-2]["id"]
    assert not store.pending(rid)
    assert len(prompts) == (3 if mode == "pause" else 2)
    assert any(e["kind"] == "agent.finished" and e["data"]["diagnostic"] == CODEX_ROUTING_TIMEOUT
               for e in store.events(rid))
