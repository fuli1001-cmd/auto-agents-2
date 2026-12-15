"""Offline large HTTP capture, managed extraction and stdout protocol boundaries."""
import asyncio
import base64
import gzip
import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from rich.console import Console

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.collection_worker import read_request
from auto_agents_2.display import ProgressDisplay
from auto_agents_2.errors import DocumentBodyLimitExceeded
from auto_agents_2.faults import known_exception
from auto_agents_2.http_body import MAX_BODY, MAX_RESEARCH_HTML, read_body, research_body_limit
from auto_agents_2.interaction import choice_spec, question_for_display
from auto_agents_2.prototype_review_slots import load_json
from auto_agents_2.provider_failure import NativeStdoutRejected, ProviderFailureFacts
from auto_agents_2.providers import EventDecoder
from auto_agents_2.research import ResearchService
from auto_agents_2.research_documents import ResearchDocumentLedger, raw_response_materials, validate_capture
from auto_agents_2.store import Store

URL = "https://reference.example.test/api"


class Body(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


@pytest.mark.parametrize("encoded", [True, False])
async def test_large_html_survives_helper_and_full_revalidation(tmp_path, monkeypatch, encoded):
    store = Store(tmp_path)
    run = store.admit("offline", {})["id"]
    service = ResearchService(ArtifactStore(store.root))
    raw = b"<p>Start</p><script>" + b"x" * (7 * 1024**2) + b"</script>\n<p>Last clause</p>"

    def respond(request):
        headers = {"content-type": "Text/HTML; charset=utf-8"}
        if encoded:
            headers["content-encoding"] = "gzip"
        return httpx.Response(200, headers=headers, stream=Body(gzip.compress(raw) if encoded else raw))

    monkeypatch.setattr("auto_agents_2.research.PublicHTTPTransport", lambda **kw: httpx.MockTransport(respond))
    capture = await service.capture(URL)
    excerpt = capture.pop("excerpt")
    assert "Start" in excerpt and "Last clause" in excerpt
    assert service.artifacts.bytes(capture["raw"]) == raw
    assert validate_capture(store, run, URL, capture) == excerpt
    assert raw_response_materials(store, run, [{"retrieval": capture}]) == {
        capture["raw"]["hash"]: capture["raw"]}


async def test_independent_wire_and_decoded_limits():
    assert research_body_limit("application/xhtml+xml") == MAX_RESEARCH_HTML
    assert research_body_limit("text/plain") == research_body_limit("") == MAX_BODY
    raw = b"x" * 1024
    data = gzip.compress(raw)
    for wire, decoded, reason in ((8, 1024, "wire"), (128, 1023, "decoded")):
        response = httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Body(data))
        with pytest.raises(DocumentBodyLimitExceeded) as result:
            await read_body(response, wire, decoded_limit=decoded)
        assert result.value.details["representation"] == reason
    response = httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Body(data))
    assert await read_body(response, 128, decoded_limit=1024) == raw


@pytest.mark.parametrize(("action", "size"), [
    ("requirements", 3), ("research", 2), ("research", 4), ("research", MAX_RESEARCH_HTML + 1)
])
def test_binary_body_framing_rejects_truncation_trailing_and_wrong_owner(action, size):
    header = json.dumps({"action": action, "mime": "text/html", "body_bytes": size}).encode()
    with pytest.raises(ValueError):
        read_request(io.BytesIO(header + b"\nabc"))


def codex_frames(extra=()):
    facts = ProviderFailureFacts("codex")
    parser = EventDecoder("codex")
    for line in [b"Reading prompt from stdin...\r", b'{"type":"thread.started","thread_id":"t"}',
                 b"  ", b'{"type":"turn.started"}', *extra, b'{"type":"turn.completed"}']:
        event = facts.parse_event(bytearray(line), load_json)
        if event is not None:
            facts.event(event)
            parser.feed(event)
    return facts, parser


def test_only_known_preamble_and_whitespace_can_be_ignored():
    facts, parser = codex_frames()
    facts.require_compatible_protocol(parser, returncode=0, expected_session="t")
    assert facts.stdout_summary() == dict(stdout_counts=dict(stdin_notice=1, blank=1), unverified_lines=0)
    assert not facts.clean_interruption()


def test_completed_turn_still_refuses_unknown_lines_and_keeps_content_free_evidence():
    facts, parser = codex_frames([b"EXAMPLE_PRIVATE_LINE", b"\xff", b"[]", b'{"x":1,"x":2}',
                                  b"Reading prompt from stdin...", *([b"EXAMPLE_PRIVATE_LINE"] * 15)])
    with pytest.raises(NativeStdoutRejected) as error:
        facts.require_compatible_protocol(parser, returncode=0)
    fact = facts.record(run_id="run", attempt="a", stage="provider_research", operation="op",
                        provider="codex", input_identity="input", process=SimpleNamespace(returncode=0),
                        decoder=parser, phase="structured_response", error=None)
    assert fact["unverified_lines"] == len(fact["stdout_lines"]) == 20
    assert fact["decoder_finished"] and not fact["stdout_lines_truncated"]
    assert [row["classification"] for row in fact["stdout_lines"][:4]] == [
        "invalid_json", "invalid_encoding", "non_object", "strict_json_rejected"]
    assert fact["stdout_lines"][0]["line"] == 5
    assert "EXAMPLE_PRIVATE" not in json.dumps(fact)
    prompt = known_exception(error.value, "provider_research").requirement.prompt()
    assert "标准输出" in prompt and "认证" not in prompt
    displayed, _ = question_for_display(prompt, choice_spec(["retry", "pause"], yes_no=True))
    assert "标准输出" in displayed and "认证" not in displayed
    facts, _ = codex_frames([b"!" for _ in range(70)])
    assert facts.stdout_summary()["unverified_lines"] == 70


async def test_recover_prior_collection_without_reissuing_rejected_writer(tmp_path, monkeypatch):
    from test_ordinary_dispatch import _RESEARCH_RESPONSE, fixture_runtime

    from auto_agents_2 import research_capture_resume as recovery
    from auto_agents_2.collection_worker import execute
    from auto_agents_2.config import ConfigStore
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.errors import DocumentAcquisitionUnavailable
    from auto_agents_2.faults import StateConflict
    from auto_agents_2.research_acquisition import ResearchAcquisitionRecovery
    from auto_agents_2.workspace import WorkspaceManager, git

    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("Offline baseline")
    ConfigStore(project).initialize()
    WorkspaceManager(project).initialize()
    git(project, "add", "README.md")
    git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
    engine = WorkflowEngine(project)
    store = engine.store
    fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case="research-lineage-html")
    fetched = []

    async def capture(service, url):
        fetched.append(url)
        if url.endswith("/spec") and fetched.count(url) == 1:
            raise DocumentAcquisitionUnavailable(url, DocumentBodyLimitExceeded(MAX_BODY, "decoded", "size"))
        return execute(store.root, {"action": "research", "source": url, "final_url": url,
            "mime": "text/html", "raw": base64.b64encode(_RESEARCH_RESPONSE).decode()})

    async def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network or user interaction")

    async def preflight(*args, **kwargs):
        return {"version": 1, "ok": True, "checks": {}, "fixture": True}

    async def pause(run, error):
        assert error.reason_code == "PROVIDER_STDOUT_UNVERIFIED", str(error)
        raise asyncio.CancelledError("pause after mixed output")

    monkeypatch.setattr(ResearchService, "capture", capture)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(engine.toolchain, "check", preflight)
    monkeypatch.setattr(engine, "_storage_boundary", preflight)
    monkeypatch.setattr(engine, "_wait_prerequisite", pause)
    engine.question_handler = forbidden
    with pytest.raises(asyncio.CancelledError, match="pause after mixed output"):
        await engine.start(requirements_text="Preserve the committed README.", stop_after="provider_research")
    rid = store.current()["id"]
    original = store.get(rid, "clarify")
    pending = store.get(rid, recovery.PENDING)
    history = store.get(rid, "recovery/gate-history/0")
    previous = history["checkpoints"][recovery.PENDING]
    path = Path(pending["integration"])
    proposal = recovery.plan(engine, rid, path, pending)
    old, record, receipt, rejected, _ = proposal
    assert old == previous and len(receipt["outcomes"]) == 1
    # The mock returned matching terminal and file JSON. Unknown stdout still blocks it.
    failure = engine.artifacts.json(store.get(rid, "provider-failure/" + receipt["attempt"]))
    assert failure["result_agreement"] == "matched"
    assert failure["stdout_counts"] == {"invalid_json": 1}
    assert "EXAMPLE_UNVERIFIED_STDOUT" not in json.dumps(failure)
    output = io.StringIO()
    display = ProgressDisplay(Console(file=output, width=200), False)
    for event in store.events(rid):
        if event["kind"] in {"agent.started", "agent.finished"}:
            display.event(event)
    display.close()
    assert "标准输出中有未核实的事件" in output.getvalue()
    assert len(fetched) == 2 and not store.get(rid, "provider_research")
    cleanup_key = "candidate-cleanup/" + rejected["author"]["attempt"]
    store.checkpoint(rid, cleanup_key, {**rejected["cleanup"], "lease": "different"})
    with pytest.raises(StateConflict):
        recovery.plan(engine, rid, path, pending)
    store.checkpoint(rid, cleanup_key, rejected["cleanup"])
    current = Path(rejected["candidate"]["ref"]["source"])
    (current / "extra").touch()
    with pytest.raises(StateConflict):
        recovery.plan(engine, rid, path, pending)
    (current / "extra").unlink()
    assert store.get(rid, recovery.PENDING) == pending
    assert store.get(rid, "clarify") == original
    persist = store.checkpoints

    def pause_after_restore(*args, **kwargs):
        result = persist(*args, **kwargs)
        if (kwargs.get("event") or [None])[0] == recovery.EVENT:
            raise asyncio.CancelledError("restored")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "checkpoints", pause_after_restore)
        with pytest.raises(asyncio.CancelledError, match="restored"):
            await engine.start(run_id=rid, stop_after="provider_research")
    assert store.get(rid, recovery.PENDING) == previous
    assert store.get(rid, recovery.PREFIX + record["id"])["rejected"] == rejected
    assert not store.get(rid, "provider_research") and len(fetched) == 2
    episode_key = "recovery/research-acquisition/episodes/" + record["id"]
    active = store.get(rid, episode_key)
    acquisition = ResearchAcquisitionRecovery(engine)
    ledger = ResearchDocumentLedger(acquisition, rid, episode_key,
                                    acquisition.dispatch_binding(rid, previous["document"]))
    failed_url = next(url for url in fetched if url.endswith("/spec"))
    assert ledger.previous(failed_url) is None
    store.checkpoint(rid, episode_key, {**active, "html_recheck": {**receipt, "limit": 123}})
    with pytest.raises(StateConflict):
        ledger.previous(failed_url)
    store.checkpoint(rid, episode_key, active)
    monkeypatch.setattr(engine, "_wait_prerequisite", forbidden)
    await engine.start(run_id=rid, stop_after="provider_research")
    selected = store.get(rid, "provider_research")
    assert selected and engine.authority.accepted(rid, "provider_research", selected)
    assert store.get(rid, "clarify") == original
    assert store.get(rid, "recovery/gate-history/0") == history
    assert sorted(url.split("/")[-1] for url in fetched) == ["cached", "spec", "spec"]
    assert "Never accept" in (current / "docs/aa2/provider_research.md").read_text()
    assert "Never accept" not in (path / "docs/aa2/provider_research.md").read_text()
    episode = ResearchAcquisitionRecovery(engine).episode(rid)
    assert episode["completed"]["mode"] == "initial_collection"
    assert len(episode["documents"][fetched[-1]]["outcomes"]) == 2
    assert [e["data"]["operation"] for e in store.events(rid) if e["kind"] == "agent.started"] == [
        "clarify/workspace/1", "coverage-review/0", "provider_research/workspace/1",
        "provider_research/workspace/2", "research-review"]
