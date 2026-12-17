"""Read-only completion under a recoverable Codex stream interruption."""
import json
from types import SimpleNamespace

import pytest
import test_ordinary_dispatch as driver
from browser_fixtures import prototype_rows
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source

from auto_agents_2 import providers, review_completion
from auto_agents_2.engine import Replan
from auto_agents_2.models import IntakeResult, Requirement
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.provider_failure import LIMIT, ProviderFailureFacts, verified_websocket_reconnect
from auto_agents_2.util import digest

REFRESH = (b"2026-01-02T03:04:05.999800Z ERROR codex_models_manager::manager: "
           b"failed to refresh available models: request timed out\n")
RECONNECT = {"type": "error", "message": "Reconnecting... 2/5 (stream disconnected before completion: "
             "websocket closed by server before response.completed)"}
MESSAGE = {"type": "item.completed", "item": {"type": "agent_message", "text": "EXAMPLE_RESPONSE"}}
COMPLETE = {"type": "turn.completed"}


def observation(*events, stderr=REFRESH):
    facts = ProviderFailureFacts("codex")
    decoder = providers.EventDecoder("codex")
    for event in events:
        facts.event(event)
        decoder.feed(event)
    for chunk in (stderr[:21], stderr[21:]):
        if chunk:
            facts.stream("stderr", chunk)
    return facts.record(run_id="r", attempt="a", stage="review", operation="op", provider="alias",
        input_identity="input", process=SimpleNamespace(returncode=0), decoder=decoder,
        phase="terminal_validation", error=None)


def test_reconnect_needs_every_error_and_diagnostic_and_a_new_reply():
    fact = observation(RECONNECT, MESSAGE, COMPLETE)
    assert verified_websocket_reconnect(fact)
    assert verified_websocket_reconnect(observation(RECONNECT, RECONNECT, MESSAGE, COMPLETE, stderr=b""))
    assert verified_websocket_reconnect(observation(RECONNECT, MESSAGE, COMPLETE, stderr=REFRESH * 2))
    assert "Reconnecting" not in json.dumps(fact) and "EXAMPLE_RESPONSE" not in json.dumps(fact)
    for stderr in (REFRESH + b"unknown", b"permission denied", REFRESH[:-1], b"x" * 4100):
        assert not verified_websocket_reconnect(observation(RECONNECT, MESSAGE, COMPLETE, stderr=stderr))
    for events in [
        [MESSAGE, RECONNECT, COMPLETE], [RECONNECT, MESSAGE, COMPLETE, COMPLETE],
        [RECONNECT, MESSAGE, COMPLETE, RECONNECT], [RECONNECT, {"type": "turn.failed"}, MESSAGE, COMPLETE],
        [RECONNECT] * (LIMIT + 1) + [MESSAGE, COMPLETE],
        [{**RECONNECT, "code": "PERMISSION_DENIED"}, MESSAGE, COMPLETE],
        [RECONNECT, {"type": "error", "message": "permission denied"}, MESSAGE, COMPLETE],
        [RECONNECT, {"type": "item.completed", "item": {"status": "denied"}}, MESSAGE, COMPLETE],
        [{**RECONNECT, "message": RECONNECT["message"] + " "}, MESSAGE, COMPLETE],
    ]:
        assert not verified_websocket_reconnect(observation(*events))
    for change in ({"kind": "antigravity"}, {"returncode": 1}, {"projection_complete": False},
                   {"error_count": 2}, {"stderr_lines": []}, {"tool_error_count": 1},
                   {"error_sources": ["controller.terminal_validation", "error"]}, {"result_agreement": "unverified"}):
        assert not verified_websocket_reconnect({**fact, **change})


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("mode", ["legacy", "disagree", "schema"])
async def test_prototype_completion_after_reconnect(product, monkeypatch, mode):
    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    work = engine.workspaces.allocate(run, "integration", source.base)
    spec = IntakeResult(summary="UI", document="Keep the fixture control visible.", frontend=True,
        requirements=[Requirement(id="FR-02", description="Show the control", acceptance=["Demonstrate the control"])])
    store.checkpoints(run, {"baseline": source.base, "clarify": spec.model_dump()})
    reconnect = f"""
if context.get('prototype_review_completion'):
    print({REFRESH!r}.decode(), end='', file=sys.stderr)
    print(json.dumps({RECONNECT!r}))
    if {mode!r} == "disagree":
        sys.argv[4] = "bad-native"
    if {mode!r} == "schema":
        sys.argv[2] = "{{}}"
"""
    monkeypatch.setattr(driver, "_PROTOTYPE_RESPONSE", driver._PROTOTYPE_RESPONSE + reconnect)
    driver.fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype-correction-dispositions-new")
    browsers = []

    async def observe(directory, output, actions):
        browsers.append(directory)
        return prototype_rows(directory, actions, engine.artifacts)

    async def ready(*args):
        pass

    async def prepare():
        await engine._prepare_prototype(run, work, spec, spec.model_dump(), {}, "Show the fixture.",
                                        frozen_design_candidates=[])

    monkeypatch.setattr(engine, "_ensure_browser", ready)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", observe)
    with controller_lock(store.root):
        if mode != "legacy":
            for _ in range(2):
                with pytest.raises(review_completion.ReviewCompletionStopped):
                    await prepare()
            with store.connect() as db:
                key, = store.checkpoint_keys_db(db, run, prefix="prototype-review-completion/")
            state = store.get(run, key)
            assert not state.get("result") and state["disputed"]
            assert store.get(run, "prototype_approval") is None
            if mode == "disagree":
                assert state["round"] == 1 and not state["observations"]
            else:
                assert state["round"] == 3 and state["no_progress"] == 2 and state["stopped"]
            return

        with monkeypatch.context() as old:
            # The old transport rejected all stream errors before reading the final output.
            old.setattr(providers, "verified_websocket_reconnect", lambda _: False)
            with pytest.raises(review_completion.ReviewCompletionStopped, match="最终响应"):
                await prepare()
        with store.connect() as db:
            key, = store.checkpoint_keys_db(db, run, prefix="prototype-review-completion/")
        before = store.get(run, key)
        assert before["round"] == 1 and before["items"] and before["disputed"]
        child = key + "/round/1"
        slot = "infra/" + child + "/" + alias
        claim = store.get(run, slot)
        failure = "provider-failure/" + claim["attempt"]
        cleanup = "provider-cleanup/" + claim["attempt"]
        receipts = {name: store.get(run, name) for name in (slot, failure, cleanup)}
        assert engine.artifacts.json(receipts[failure])["phase"] == "terminal_validation"
        usage = store.usage_summary(run)
        for name, field in ((slot, "owner"), (cleanup, "input_identity")):
            store.checkpoint(run, name, {**receipts[name], field: "changed"})
            with pytest.raises(review_completion.ReviewCompletionStopped):
                await prepare()
            assert store.get(run, key) == before
            store.checkpoint(run, name, receipts[name])

        save = review_completion.save

        def stop_after_save(*args, **kwargs):
            save(*args, **kwargs)
            raise RuntimeError("cut after settling round")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(review_completion, "save", stop_after_save)
            with pytest.raises(RuntimeError, match="cut after settling round"):
                await prepare()
        settled = store.get(run, key)
        assert settled["round"] == 2 and settled["no_progress"] == 1
        assert all(settled[k] == before[k] for k in ("items", "visuals", "disputed", "errors"))
        assert all(settled["observations"][k] == digest(v) for k, v in receipts.items())
        assert "result" not in settled and store.usage_summary(run) == usage
        # The new rounds also reconnect. They must pass the ordinary checks and keep the blocker.
        with pytest.raises(Replan) as rejection:
            await prepare()
        assert rejection.value.diagnostic == "prototype_review_defect"
        final = store.get(run, key)
        assert final["dispositions"].keys() == before["disputed"].keys()
        assert not engine.artifacts.json(final["result"])["approved"]
        assert store.get(run, "prototype_approval") is None
        assert store.get(run, "invocation/" + child) is None and store.get(run, "provider-result/" + child) is None
        assert all(store.get(run, name) == row for name, row in receipts.items())
        with store.connect() as db:
            starts = [r[0] for r in db.execute("SELECT json_extract(data,'$.operation') FROM events "
                "WHERE run_id=? AND kind='agent.started' AND json_extract(data,'$.operation') LIKE ? ORDER BY seq",
                (run, key + "/round/%"))]
        assert starts == [child, key + "/round/2", key + "/round/3"]
        assert len(browsers) == 1
