"""Controller-observed protocol facts, not native/provider qualification."""

import pytest

from auto_agents_2.errors import ProviderError
from auto_agents_2.provider_failure import NativeProtocolIncompatible, ProviderFailureFacts
from auto_agents_2.providers import EventDecoder


def events(kind, session=None):
    if kind == "codex":
        return ([{"type": "thread.started", "thread_id": session}] if session else []) + [
            {"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 3}}]
    return [{"event": "result", "result": {"status": "SUCCESS",
        **({"conversation_id": session} if session else {}),
        "structured_output": {"ok": True}}}]


def observe(kind, frames):
    facts, decoder = ProviderFailureFacts(kind), EventDecoder(kind)
    for frame in frames:
        facts.event(frame)
        decoder.feed(frame)
    return facts, decoder


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
@pytest.mark.parametrize("session", [None, "exact-original-session"])
def test_protocol_is_independently_observed_from_each_selected_adapter(kind, session):
    facts, parser = observe(kind, events(kind, session))
    facts.require_compatible_protocol(parser, returncode=0, expected_session=session)


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
@pytest.mark.parametrize("problem", ["claim-only", "missing-resume", "wrong-resume",
                                     "duplicate-terminal", "lost-bytes", "wrong-selected-adapter"])
def test_missing_operation_capability_does_not_borrow_another_or_accept_claim(kind, problem):
    frames = events(kind)
    expected_session = None
    if problem == "claim-only":
        frames = [{"type": "capability", "event": "capability", "status": "passed",
                   "terminal": "SUCCESS", "resume": True, "version": "999.9"}]
    elif problem == "duplicate-terminal":
        frames += frames
    elif problem == "missing-resume":
        expected_session = "exact-original-session"
    elif problem == "wrong-resume":
        expected_session = "exact-original-session"
        frames = events(kind, "silently-replaced")
    elif problem == "wrong-selected-adapter":
        frames = events("antigravity" if kind == "codex" else "codex")
    facts, parser = observe(kind, frames)
    if problem == "lost-bytes":
        facts.stream("stdout_non_json", b"partial")
    message = "required native session" if expected_session else "complete structured protocol"
    with pytest.raises(ProviderError, match=message):
        facts.require_compatible_protocol(parser, returncode=0, expected_session=expected_session)
    other = "antigravity" if kind == "codex" else "codex"
    unaffected, parser = observe(other, events(other))
    unaffected.require_compatible_protocol(parser, returncode=0)


def test_agy_success_label_is_not_evidence_if_native_report_includes_error():
    frames = events("antigravity")
    frames[0]["result"]["error"] = {"code": "forbidden"}
    facts, parser = observe("antigravity", frames)
    assert parser.finished
    with pytest.raises(ProviderError, match="complete structured protocol"):
        facts.require_compatible_protocol(parser, returncode=0)


def test_agy_cannot_rehabilitate_a_different_session_by_echoing_expected_at_terminal():
    expected = "exact-original-session"
    frames = [{"event": "step_update", "conversation_id": "different-session"},
              *events("antigravity", expected)]
    facts, parser = observe("antigravity", frames)
    assert parser.session == expected
    with pytest.raises(ProviderError, match="required native session"):
        facts.require_compatible_protocol(parser, returncode=0, expected_session=expected)



@pytest.mark.parametrize("kind", ["codex", "antigravity"])
async def test_observed_protocol_incompatibility_cannot_fallback_or_replay(tmp_path, monkeypatch, kind):
    from test_runtime import configured

    from auto_agents_2.models import ReviewResult
    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.sandbox import SandboxRunner
    from auto_agents_2.util import write_json

    config, store = configured(tmp_path)
    body = config.load().model_dump(mode="json")
    body["active_provider"] = kind
    body["execution"]["infra_retries"] = 2
    write_json(config.path, body)
    run = store.admit("offline protocol rejection", {})["id"]
    router = ProviderRouter(config, store, SandboxRunner(store.root))
    selected = []

    def effective(stage, provider):
        selected.append(provider)
        assert provider == kind
        return {"provider": provider}

    async def observed_rejection(*args):
        facts, parser = observe(kind, events(kind))
        facts.require_compatible_protocol(parser, returncode=0, expected_session="required-id")

    monkeypatch.setattr(router, "effective", effective)
    monkeypatch.setattr(router, "_call", observed_rejection)
    for _ in range(2):
        with pytest.raises(NativeProtocolIncompatible):
            await router.invoke("review", {}, ReviewResult, tmp_path, run, "exact-current-operation")
    assert selected == [kind] and config.load().active_provider == kind
    key = "infra/exact-current-operation/" + kind
    saved = store.get(run, key)
    assert saved["error_kind"] == "native_protocol_incompatible" and saved["failures"] == 1
    assert saved["pending"] is False
    assert store.get(run, "provider-result/exact-current-operation") is None


@pytest.mark.parametrize("after_terminal", [False, True])
def test_agy_known_protocol_activity_must_precede_unique_terminal(after_terminal):
    step = {"event": "step_update", "step_update": {"step_type": "tool",
              "tool_name": "read_file", "tool_info": {"name": "read_file"}}}
    terminal = events("antigravity")
    facts, parser = observe("antigravity", [*terminal, step] if after_terminal else [step, *terminal])
    if after_terminal:
        with pytest.raises(ProviderError, match="complete structured protocol"):
            facts.require_compatible_protocol(parser, returncode=0)
    else:
        facts.require_compatible_protocol(parser, returncode=0)



def agy_native_frames():
    conversation = "native-fixture-session"
    return conversation, [
        {"event": "init", "conversation_id": conversation},
        {"event": "step_update", "step_update": {"conversation_id": conversation, "step_type": "agent_response"}},
        *events("antigravity", conversation),
    ]


@pytest.mark.parametrize("announce_before_result", [False, True])
def test_fresh_agy_reads_one_native_terminal_object(announce_before_result):
    conversation, frames = agy_native_frames()
    facts, parser = observe("antigravity", frames if announce_before_result else frames[-1:])
    assert parser.require_agy_native_result(facts, returncode=0) == (conversation, {"ok": True})


@pytest.mark.parametrize("problem", [
    "missing-terminal", "missing-terminal-conversation", "blank-terminal-conversation",
    "mismatched-conversation", "nested-step-conversation-drift", "nested-step-conversation-invalid",
    "flat-event", "response-only", "string-output", "duplicate-terminal", "post-terminal-init",
    "post-terminal-step", "denied-actions", "reported-error", "failure-status", "non-json", "nonzero-exit",
])
def test_fresh_agy_refuses_incomplete_ambiguous_or_refused_native_result(problem):
    conversation, frames = agy_native_frames()
    terminal = frames[-1]["result"]
    if problem == "missing-terminal":
        frames.pop()
    elif problem == "missing-terminal-conversation":
        del terminal["conversation_id"]
    elif problem == "blank-terminal-conversation":
        terminal["conversation_id"] = "  "
    elif problem == "mismatched-conversation":
        terminal["conversation_id"] = "different-session"
    elif problem == "nested-step-conversation-drift":
        frames[1]["step_update"]["conversation_id"] = "different-session"
    elif problem == "nested-step-conversation-invalid":
        frames[1]["step_update"]["conversation_id"] = None
    elif problem == "flat-event":
        frames[-1] = {"event": "result", **terminal}
    elif problem == "response-only":
        del terminal["structured_output"]
        terminal["response"] = '{"ok": true}'
    elif problem == "string-output":
        terminal["structured_output"] = '{"ok": true}'
    elif problem == "duplicate-terminal":
        frames.append(frames[-1])
    elif problem == "post-terminal-init":
        frames.append(frames[0])
    elif problem == "post-terminal-step":
        frames.append(frames[1])
    elif problem == "denied-actions":
        terminal["denied_actions"] = [{"tool_name": "run_command"}]
    elif problem == "reported-error":
        terminal["error"] = {"code": "forbidden"}
    elif problem == "failure-status":
        terminal["status"] = "FAILED"
    facts, parser = observe("antigravity", frames)
    if problem == "non-json":
        facts.stream("stdout_non_json", b"unparsed frame")
    with pytest.raises(NativeProtocolIncompatible):
        parser.require_agy_native_result(facts, returncode=1 if problem == "nonzero-exit" else 0)
    if problem in {"missing-terminal-conversation", "flat-event", "response-only", "string-output"}:
        # The stricter fresh-result boundary does not change legacy event decoding.
        assert parser.session == conversation and parser.finished
        facts.require_compatible_protocol(parser, returncode=0)
