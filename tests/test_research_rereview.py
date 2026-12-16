"""Offline native-shaped research re-review and fault-injection coverage."""
import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier

import httpx
import pytest
from test_ordinary_dispatch import _RESEARCH_RESPONSE, fixture_runtime

from auto_agents_2 import context_plan, research_documents
from auto_agents_2 import research_rereview as rereview
from auto_agents_2.collection_worker import execute
from auto_agents_2.config import ConfigStore
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import BusyProject, RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.research import ResearchService
from auto_agents_2.util import digest
from auto_agents_2.workspace import WorkspaceManager, git

REASON = "The quoted source dispute is solely the missing original response bytes in the v8 delivery."


async def offline_rereview(tmp_path, monkeypatch, outcome, *, overlap=()):
    project = tmp_path / "research"
    project.mkdir()
    (project / "README.md").write_text("Offline baseline")
    ConfigStore(project).initialize()
    WorkspaceManager(project).initialize()
    git(project, "add", "README.md")
    git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")

    async def permit(question):
        assert question["key"].startswith("recovery-cycle/")
        return "y"

    engine = WorkflowEngine(project, question_handler=permit)
    mixed = overlap == (0,)
    case = "research-rereview-" + ("mixed-" if mixed else "") + outcome
    fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case=case)
    captures = []

    async def offline_capture(service, url):
        captures.append(url)
        index = int(url.rpartition("/")[2])
        if index in overlap:
            mime, raw = "text/plain", f"Verified fixture reference for source {index}.\n".encode() * 420
        else:
            capture = 3 if mixed and index == 4 else index
            mime, raw = "text/html", _RESEARCH_RESPONSE + f"<!-- source {capture} -->".encode()
        return execute(service.artifacts.store.root, {"action": "research", "source": url, "final_url": url,
            "mime": mime, "raw": base64.b64encode(raw).decode()})

    async def preflight():
        return {"version": 1, "ok": True, "checks": {}}

    async def no_storage_change(*args, **kwargs):
        pass

    async def forbid(*args, **kwargs):
        pytest.fail("Unexpected project workflow or network call")

    async def prerequisite(run, error):
        diagnostic = tmp_path / "inert-driver-error"
        pytest.fail(f"Offline workflow hit prerequisite {error}: {diagnostic.read_text() if diagnostic.exists() else ''}")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbid)
    monkeypatch.setattr(engine.toolchain, "check", preflight)
    monkeypatch.setattr(engine, "_storage_boundary", no_storage_change)
    monkeypatch.setattr(engine, "_wait_prerequisite", prerequisite)
    with monkeypatch.context() as old:
        # The v8 request used v1 source manifests and predates per-method repair
        # observations. Only setup uses those defaults. Admission and resume
        # still check every retained receipt and the actual files.
        candidates = engine.authoring.candidates
        old.setattr(candidates, "create", partial(candidates.create, comparison=1))
        old.setattr("auto_agents_2.repair_history.observations", lambda *_: {})
        old.setattr(ResearchService, "capture", offline_capture)
        old.setattr(context_plan, "presentation_version", lambda purpose: context_plan.CONTEXT_VERSION)
        research = context_plan._Selection.research
        old.setattr(context_plan._Selection, "research",
                    lambda self, row, path, **kw: research(self, row, path, include_raw=False))
        old.setattr(research_documents, "raw_response_materials", lambda *args: {})
        paused = await engine.start(requirements_text="Preserve the committed README.", stop_after="provider_research")
    assert paused["status"] == "PAUSED" and paused["data"]["last_error"] == RecoveryPathExhausted.code
    assert paused["data"]["replans"] == 2
    assert len(captures) == 5
    run = paused["id"]

    def reopen(*, ordinary=False):
        controller = WorkflowEngine(project, question_handler=forbid)
        monkeypatch.setattr(controller.sandbox, "binary", engine.sandbox.binary)
        monkeypatch.setattr(controller, "_storage_boundary", no_storage_change)
        monkeypatch.setattr(controller.authoring, "generate", forbid)
        monkeypatch.setattr(controller.authority, "route_dispute", forbid)
        monkeypatch.setattr(controller, "_resume_replan", forbid)
        if ordinary:
            monkeypatch.setattr(controller.toolchain, "check", preflight)
        else:
            monkeypatch.setattr(controller, "_execute", forbid)
            monkeypatch.setattr(controller.toolchain, "check", forbid)
        return controller

    monkeypatch.setattr(ResearchService, "capture", forbid)
    return project, run, reopen


def _snapshot(store, run):
    with store.connect() as db:
        return {key: value for key, value in store.checkpoint_rows_db(db, run, prefix="")}


def _launches(store, run):
    with store.connect() as db:
        return [json.loads(row[0])["operation"] for row in db.execute(
            "SELECT data FROM events WHERE run_id=? AND kind='agent.started' ORDER BY seq", (run,))]


@pytest.mark.parametrize(("outcome", "crash"), [
    ("approve", None), ("reject", None), ("invalid", None),
    ("approve", "spend"), ("approve", "dispatch"), ("approve", "publication"), ("approve", "normalization"),
    ("approve", "gate"), ("approve", "handoff"), ("approve", "tampered-publication"),
])
async def test_exactly_one_native_rereview(tmp_path, monkeypatch, outcome, crash):
    mixed = outcome == "approve" and crash is None
    project, run, reopen = await offline_rereview(tmp_path, monkeypatch, outcome, overlap=(0,) if mixed else ())
    engine = reopen()
    store = engine.store
    initial = _snapshot(store, run)
    launches = _launches(store, run)
    artifact_paths = sorted(path.relative_to(store.root) for path in (store.root / "artifacts").rglob("*"))
    captures = [row["retrieval"]["raw"]["hash"] for row in initial[rereview.PENDING]["retrieved"]]
    required = [captures[3], captures[1]] if mixed else []
    quote = rereview.prepare(project, run, REASON, required_raw_sha256=required)
    assert _snapshot(store, run) == initial and store.run(run)["status"] == "PAUSED"
    assert sorted(path.relative_to(store.root) for path in (store.root / "artifacts").rglob("*")) == artifact_paths
    plan, sha = quote["plan"], quote["plan_sha256"]
    parent, child = plan["parent"], plan["child"]
    assert parent == "research-review/candidate/" + plan["seal"]["hash"]
    assert [role["artifact"]["hash"] for role in plan["raw_responses"]] == captures
    assert plan["missing_raw_responses"] == (plan["raw_responses"][1:4] if mixed else plan["raw_responses"])
    assert set(captures) <= plan["v9_projection"].keys()
    assert plan["required_raw_sha256"] == sorted(required)
    if mixed:
        assert captures[3] == captures[4]
        with pytest.raises(StateConflict, match="outside the verified delivery gap"):
            rereview.prepare(project, run, REASON, required_raw_sha256=[captures[0]])
        with pytest.raises(StateConflict, match="quote is stale"):
            rereview.authorize(project, run, REASON, sha, required_raw_sha256=[captures[1]])
    preserved_keys = {key for key in plan["history"] if key in initial}
    preserved_keys.update(key for key in initial if key.startswith((
        "recovery/permits/", "recovery/cycles/", "proposal-recovery/count/", "author-sequence/")))
    preserved_keys -= {"authority/correction", rereview.PENDING}
    preserved_keys -= {key for key in preserved_keys if key.startswith("recovery/research-acquisition/episodes/")}
    with store.connect() as db:
        preserved_wire = {key: store.checkpoint_wire_sha256_db(db, run, key) for key in preserved_keys}
    slot = rereview.PREFIX + parent
    auth = rereview.authorize(project, run, REASON, sha, required_raw_sha256=required)
    assert rereview.authorize(project, run, REASON, sha, required_raw_sha256=required[::-1]) == auth
    if mixed:
        with pytest.raises(StateConflict, match="one exact authorization"):
            rereview.authorize(project, run, REASON, sha)
    with pytest.raises(StateConflict, match="one exact authorization"):
        rereview.authorize(project, run, REASON + " changed", sha, required_raw_sha256=required)
    assert (await engine.start(run_id=run, allow_resume=False))["status"] == "PAUSED"
    assert store.get(run, slot + "/spent") is None

    with monkeypatch.context() as patch:
        if crash == "spend":
            async def interrupt(*args, **kwargs):
                assert store.get(run, slot + "/spent") is not None
                raise asyncio.CancelledError("fixture crash")
            patch.setattr(engine, "_invoke_once", interrupt)
        elif crash in {"dispatch", "publication", "normalization", "tampered-publication"}:
            save = store.checkpoints

            def interrupt(rid, values, **kwargs):
                native_publication = "provider-result/" + child in values
                if crash == "dispatch" and native_publication:
                    raise asyncio.CancelledError("fixture crash")
                save(rid, values, **kwargs)
                invocation = values.get("invocation/" + child, {})
                if ("provider_receipt" in invocation if crash == "normalization" else native_publication):
                    raise asyncio.CancelledError("fixture crash")
            patch.setattr(store, "checkpoints", interrupt)
        elif crash == "gate":
            candidates = engine.authoring.candidates
            retain = candidates.retain_gate

            def interrupt(*args, **kwargs):
                retain(*args, **kwargs)
                raise asyncio.CancelledError("fixture crash")
            patch.setattr(candidates, "retain_gate", interrupt)
        elif crash == "handoff":
            handoff = engine.workspaces.handoff_candidate

            def interrupt(*args, **kwargs):
                handoff(*args, **kwargs)
                raise asyncio.CancelledError("fixture crash")
            patch.setattr(engine.workspaces, "handoff_candidate", interrupt)
        if crash:
            with pytest.raises(asyncio.CancelledError, match="fixture crash"):
                await engine.start(run_id=run)
            assert store.get(run, "provider_research") is None
        else:
            await engine.start(run_id=run)

    if crash in {"spend", "publication"}:
        # Model a killed controller before it could write the cancellation pause.
        store.update(run, status="RUNNING", pause_reason=None)
    if crash == "tampered-publication":
        key = "provider-result/" + child
        store.checkpoint(run, key, {**store.get(run, key), "attempt": plan["parent_attempt"]})
    engine = reopen()
    current = store.run(run)
    assert await engine.start(run_id=run, allow_resume=False) == current
    if crash or outcome != "approve":
        current = await engine.start(run_id=run)
    assert current["status"] == "PAUSED" and current["data"]["replans"] == 2
    assert _launches(store, run) == launches + ([] if crash == "spend" else [child])
    should_publish = outcome == "approve" and crash not in {"spend", "dispatch", "tampered-publication"}
    for key in (*plan["history"], *(k for k in initial if k.startswith(("recovery/permits/", "recovery/cycles/")))):
        if key == "authority/correction" and should_publish:
            assert store.get(run, key)["completed"]["review_key"].startswith("authority/reviews/")
        elif key == rereview.PENDING and should_publish:
            assert store.get(run, key)["integrated"] is True
        elif key.startswith("recovery/research-acquisition/episodes/") and should_publish:
            assert {k: v for k, v in store.get(run, key).items() if k != "completed"} == initial[key]
        else:
            assert store.get(run, key) == initial[key], key
    with store.connect() as db:
        assert {key: store.checkpoint_wire_sha256_db(db, run, key) for key in preserved_keys} == preserved_wire
    verdict = store.get(run, slot + "/verdict")
    finished = store.get(run, slot + "/finished")
    accepted = store.get(run, "provider_research")
    if crash in {"spend", "dispatch", "tampered-publication"} or outcome == "invalid":
        assert verdict is finished is accepted is None
        failure = store.get(run, slot + "/failure")
        if crash == "tampered-publication":
            assert failure is None and "exact physical result" in current["data"]["pause_reason"]
        else:
            assert failure["status"] == ("invalid_structured_response" if outcome == "invalid" else "dispatch_unconfirmed")
        assert await engine.start(run_id=run) == current
        assert _launches(store, run) == launches + ([] if crash == "spend" else [child])
    elif outcome == "reject":
        assert verdict["approved"] is False and finished["status"] == "rejected" and accepted is None
        assert store.get(run, "invocation/" + child)["result"] == initial["invocation/" + parent]["result"]
        issues = store.get(run, "issues")
        assert sum(issue["count"] for issue in issues.values()) == sum(issue["count"] for issue in initial["issues"].values()) + 1
        assert await engine.start(run_id=run) == current and store.get(run, "issues") == issues
    else:
        assert current["stage"] == "provider_research" and accepted is not None
        assert verdict["approved"] is True and finished["status"] == "approved"
        assert engine.authority.accepted(run, "provider_research", accepted)
        assert store.get(run, "authority/reviews/" + verdict["review"])["operation"] == child
        if crash is None:
            ordinary = reopen(ordinary=True)
            resumed = await ordinary.start(run_id=run, stop_after="provider_research")
            assert resumed["status"] == "PAUSED" and resumed["stage"] == "provider_research"
            assert store.get(run, "provider_research") == accepted and _launches(store, run) == launches + [child]


async def test_rereview_rejects_when_every_raw_response_was_already_delivered(tmp_path, monkeypatch):
    project, run, reopen = await offline_rereview(tmp_path, monkeypatch, "approve", overlap=tuple(range(5)))
    store = reopen().store
    initial = _snapshot(store, run)
    with pytest.raises(StateConflict, match="All raw response bytes were already delivered"):
        rereview.prepare(project, run, REASON)
    assert _snapshot(store, run) == initial


async def test_rereview_admission_requires_current_complete_evidence(tmp_path, monkeypatch):
    project, run, reopen = await offline_rereview(tmp_path, monkeypatch, "approve")
    engine = reopen()
    store = engine.store
    initial = _snapshot(store, run)
    launches = _launches(store, run)
    plan = rereview.prepare(project, run, REASON)
    parent = plan["plan"]["parent"]
    raw = plan["plan"]["raw_responses"][0]["artifact"]
    path = store.root / "artifacts" / raw["hash"][:2] / raw["hash"]
    body = path.read_bytes()
    path.unlink()
    with pytest.raises(StateConflict, match="missing or unsafe"):
        rereview.prepare(project, run, REASON)
    path.write_bytes(body + b"corruption")
    with pytest.raises(StateConflict, match="integrity changed"):
        rereview.prepare(project, run, REASON)
    path.write_bytes(body)
    with store.connect() as db:
        db.execute("DELETE FROM artifact_owners WHERE hash=? AND run_id=?", (raw["hash"], run))
        db.execute("INSERT INTO artifact_owners VALUES(?,?)", (raw["hash"], "foreign-run"))
    with pytest.raises(StateConflict, match="run owner"):
        rereview.prepare(project, run, REASON)
    with store.connect() as db:
        db.execute("DELETE FROM artifact_owners WHERE hash=? AND run_id=?", (raw["hash"], "foreign-run"))
        db.execute("INSERT INTO artifact_owners VALUES(?,?)", (raw["hash"], run))

    pending = initial[rereview.PENDING]
    changed_ref = {**pending["candidate"], "seal": {**pending["candidate"]["seal"], "hash": "0" * 64}}
    store.checkpoint(run, rereview.PENDING, {**pending, "candidate": changed_ref})
    with pytest.raises(StateConflict, match="Candidate identity changed"):
        rereview.prepare(project, run, REASON)
    store.checkpoint(run, rereview.PENDING, pending)

    key = "authority/no-progress/" + initial["authority/correction"]["lineage"]
    first, last = initial[key]
    correction = initial["authority/corrections/" + last]
    foreign = {**correction, "owner": "clarify"}
    foreign["id"] = digest({k: v for k, v in foreign.items() if k not in {"id", "lineage", "progress_facts", "reason"}})
    foreign_key = "authority/corrections/" + foreign["id"]
    store.checkpoint(run, foreign_key, foreign)
    store.checkpoint(run, key, [first, foreign["id"]])
    with pytest.raises(StateConflict, match="attempts must belong to research"):
        rereview.prepare(project, run, REASON)
    store.checkpoint(run, key, [first, last])
    store.invalidate(run, [foreign_key])

    with pytest.raises(StateConflict, match="quote is stale"):
        rereview.authorize(project, run, REASON, "0" * 64)
    child = plan["plan"]["child"]
    store.checkpoint(run, "infra/" + child + "/codex", {"pending": True})
    with pytest.raises(StateConflict, match="invocation is unresolved"):
        rereview.authorize(project, run, REASON, plan["plan_sha256"])
    store.invalidate(run, ["infra/" + child + "/codex"])

    store.update(run, status="PAUSED", pause_reason="Different workflow pause")
    with pytest.raises(StateConflict, match="current pause"):
        rereview.prepare(project, run, REASON)
    assert store.get(run, "invocation/" + parent) == initial["invocation/" + parent]
    assert store.get(run, rereview.PREFIX + parent + "/authorized") is None
    assert not store.get(run, "provider_research") and _launches(store, run) == launches


async def test_rereview_authorization_race_and_submitted_answer_drift(tmp_path, monkeypatch):
    project, run, reopen = await offline_rereview(tmp_path, monkeypatch, "approve")
    engine = reopen()
    store = engine.store
    plan = rereview.prepare(project, run, REASON)
    parent = plan["plan"]["parent"]
    slot = rereview.PREFIX + parent
    launches = _launches(store, run)
    barrier = Barrier(2)

    def authorize():
        barrier.wait(timeout=10)
        try:
            return rereview.authorize(project, run, REASON, plan["plan_sha256"])
        except BusyProject:
            return None

    with ThreadPoolExecutor(2) as executor:
        requests = [executor.submit(authorize) for _ in range(2)]
        receipts = [request.result(timeout=20) for request in requests]
    auth = store.get(run, slot + "/authorized")
    assert auth in receipts and all(item is None or item == auth for item in receipts)
    assert rereview.authorize(project, run, REASON, plan["plan_sha256"]) == auth
    with store.connect() as db:
        assert store.checkpoint_keys_db(db, run, prefix=rereview.PREFIX) == [slot + "/authorized"]
    with pytest.raises(StateConflict, match="immutable"):
        store.checkpoint(run, slot + "/authorized", auth)
    with pytest.raises(StateConflict, match="immutable"):
        store.invalidate(run, [rereview.PREFIX.rstrip("/")])

    question = store.request(run, "provider_research/0", "New requirement for the same report", "fixture-binding")
    store.answer(question["id"], "Use the newly submitted requirement.")
    paused = await engine.start(run_id=run)
    assert paused["status"] == "PAUSED"
    assert store.get(run, slot + "/spent") is None and _launches(store, run) == launches
    assert not store.get(run, "provider_research")


async def test_rereview_additional_blocker_is_ineligible(tmp_path, monkeypatch):
    project, run, reopen = await offline_rereview(tmp_path, monkeypatch, "extra")
    store = reopen().store
    launches = _launches(store, run)
    with pytest.raises(StateConflict, match="additional or ambiguous blocker"):
        rereview.prepare(project, run, REASON)
    assert store.run(run)["status"] == "PAUSED" and _launches(store, run) == launches
    assert not store.get(run, "provider_research")
