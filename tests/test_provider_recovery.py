"""Real controller, SQLite, ticket and supervisor with inert native-shaped streams."""
import asyncio
import json
import time
from pathlib import Path

import pytest
import test_ordinary_dispatch as driver
from authority_review_fixtures import authority_review
from test_candidate_workspace import sealed
from test_ordinary_provider_ticket import make_spec
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source

from auto_agents_2 import provider_recovery as recovery
from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
from auto_agents_2.errors import RecoveryStopped
from auto_agents_2.models import IntakeMetadata, ReviewResult
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.ordinary_provider_ticket import coverage_source
from auto_agents_2.task_batch import collect_batch
from auto_agents_2.util import digest, write_json


def inject(engine, alias, kind, monkeypatch, response, count, *, extra=""):
    calls = engine.project.parent / "fixture-calls"
    failure = f"""
import json, sys, pathlib, uuid
log = pathlib.Path({str(calls)!r})
index = len(log.read_text().splitlines()) if log.exists() else 0
with log.open("a") as f:
    print(argv[argv.index("--chdir")+1], file=f)
if index < {count}:
    sys.stdin.read()
    session = str(uuid.uuid4())
    {extra}
    if sys.argv[1] == "codex":
        print(json.dumps({{"type": "thread.started", "thread_id": session}}))
        print(json.dumps({{"type": "turn.started"}}))
        if index % 2:
            message = "workspace routing discovery failed"
            print(json.dumps({{"type":"error","message":message}}))
            error = {{"message":message}}
        else:
            error = {{"code":"UNAVAILABLE"}}
        print(json.dumps({{"type":"turn.failed","error":error}}))
    else:
        print(json.dumps({{"event":"result", "result":{{"conversation_id":session, "status":"ERROR",
            "error":{{"code":"RATE_LIMITED"}}, "usage":{{"input_tokens":12,"total_tokens":12}}}}}}))
    raise SystemExit(1)
"""
    monkeypatch.setattr(driver, "_INERT_PROCESS", failure + driver._INERT_PROCESS)
    driver.fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(response), case="success")
    waits = []

    async def advance(until):
        waits.append(round(until - time.time()))

    monkeypatch.setattr(recovery, "wait_until", advance)
    return calls, waits


def writer(product, monkeypatch, count, **kw):
    engine, project, alias, kind, _ = product
    run, spec = project.run, make_spec(project)
    raw = {"raw_requirements": "Keep the original fixture."}
    engine.store.checkpoint(run, "candidate/clarify", {"spec": spec.model_dump(), "request": raw,
                                                     "base": project.base, "phase": "authoring"})
    calls, waits = inject(engine, alias, kind, monkeypatch, IntakeMetadata(summary="fixture").model_dump(), count, **kw)

    async def generate():
        with controller_lock(engine.store.root):
            return await engine.authoring.generate(spec, project.base, raw)

    return generate, calls, waits


async def test_ordinary_writer_durable_backoff_and_separate_candidates(product, monkeypatch):
    engine, project, alias, kind, _ = product
    store, run = engine.store, project.run
    generate, calls, waits = writer(product, monkeypatch, 4)
    prompts = []

    async def answer(q):
        prompts.append(q)
        assert len(calls.read_text().splitlines()) == 4
        return "n" if len(prompts) == 1 else "y"

    monkeypatch.setattr(engine, "question_handler", answer)
    with pytest.raises(asyncio.CancelledError):
        await generate()
    assert waits == [15, 60, 180]
    status, = recovery.status(store, run)
    assert status["status"] == "waiting_user" and status["automatic_retries_used"] == 3
    outcome = await generate()
    assert outcome.metadata.summary == "fixture"
    assert len(prompts) == 2 and store.question(prompts[0]["id"])["superseded"]
    assert len(set(calls.read_text().splitlines())) == 5
    root = recovery._key(run, "clarify/workspace/1")
    rows = [store.get(run, root + f"attempts/{n}") for n in range(5)]
    assert len({r["access"]["lease"] for r in rows}) == 5
    assert len({r["claim"]["attempt"] for r in rows}) == 5
    for row in rows[:4]:
        data = store.get(run, "workspace-candidate/" + row["access"]["candidate"]["id"])
        assert data["status"] == "INTERRUPTED" and data["spec"]["generation"] == 1
        assert store.get(run, "provider-failure/" + row["claim"]["attempt"])
    assert store.get(run, root+"completion")["attempt"] == rows[4]["claim"]["attempt"]
    assert not recovery.status(store, run)
    assert (await generate()).candidate_ref == outcome.candidate_ref
    assert len(calls.read_text().splitlines()) == 5
    if kind == "antigravity":
        assert store.usage_summary(run)["total_tokens"] == 4 * 12 + 2


@pytest.mark.parametrize("change", [False, True])
async def test_ordinary_read_retry_reuses_candidate_and_committed_result(product, monkeypatch, change):
    engine, project, alias, kind, _ = product
    store, run = engine.store, project.run
    candidates, spec = engine.authoring.candidates, make_spec(project)
    ref = sealed(candidates, candidates.create(spec, project.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    metadata = IntakeMetadata(summary="frozen review").model_dump()
    store.checkpoint(run, "candidate/clarify", {"spec": spec.model_dump(), "candidate": ref.model_dump(),
                                                "metadata": metadata, "phase": "sealed"})
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    work, stage, operation = Path(ref.source), "coverage_review", "coverage-review/0"
    data = candidates.record(ref)
    with (controller_lock(store.root), coverage_source(store, ref, operation),
          source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"])):
        context, schema = engine._prepare_invocation_context(stage,
            {"assessment": metadata, "candidate_seal": ref.seal}, ReviewResult, work, run, operation, access)
        response = authority_review(context).model_dump(mode="json")
        calls, waits = inject(engine, alias, kind, monkeypatch, response, 1)
        if change:
            async def reselect(until):
                waits.append(round(until - time.time()))
                cfg = engine.config.load()
                cfg.providers[alias].extra_args = ["--model", "after-service-failure"]
                write_json(engine.config.path, cfg.model_dump(mode="json"))
            monkeypatch.setattr(recovery, "wait_until", reselect)
        for number in range(2):
            if number and change:
                cfg = engine.config.load()
                cfg.efforts["coverage_review"] = "deep"
                write_json(engine.config.path, cfg.model_dump(mode="json"))
            result = await engine._invoke_once(stage, context, schema, work, run, operation, fresh=True,
                                               workspace_access=access, interactive_retry=False)
            assert result.approved
        assert calls.read_text().splitlines() == [str(work), str(work)]
        assert waits == [15]
        if change:
            started = [e["data"] for e in store.events(run) if e["kind"] == "agent.started"]
            assert [e["model"] for e in started] == ["synthetic-selected-model", "after-service-failure"]


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("breakpoint", ["wait", "edited", "cleanup", "claim", "materials", "authorized", "model", "legacy-model", "billing"])
async def test_resume_after_pause_or_drift(product, monkeypatch, breakpoint):
    engine, project, alias, _, _ = product
    store, run = engine.store, project.run
    generate, calls, waits = writer(product, monkeypatch, 1)
    deadline = []
    if breakpoint == "legacy-model":
        cfg = engine.config.load()
        cfg.providers[alias].extra_args = []
        write_json(engine.config.path, cfg.model_dump(mode="json"))

    async def interrupt(until):
        deadline.append(until)
        raise asyncio.CancelledError()

    with monkeypatch.context() as patch:
        if breakpoint == "legacy-model":
            patch.setattr("auto_agents_2.model_selection.record_selection", lambda *_: None)
        if breakpoint == "authorized":
            patch.setattr(recovery.ProviderRecovery, "_new_writer", lambda _: (_ for _ in ()).throw(asyncio.CancelledError()))
        else:
            patch.setattr(recovery, "wait_until", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await generate()
    state, = recovery.status(store, run)
    assert state["automatic_retries_used"] == 0
    if breakpoint in {"model", "legacy-model", "billing"}:
        cfg = engine.config.load()
        cfg.providers[alias].extra_args = ["--model", "changed-writer", "--effort", "high"]
        if breakpoint == "billing":
            cfg.providers[alias].extra_args.extend(["-c", "service_tier=fast"])
        write_json(engine.config.path, cfg.model_dump(mode="json"))
    if breakpoint in {"wait", "authorized", "model", "legacy-model"}:
        if deadline:
            assert state["next_retry_at"] == deadline[0]
        assert (await generate()).metadata.summary == "fixture"
        assert len(calls.read_text().splitlines()) == 2
        if breakpoint in {"model", "legacy-model"}:
            root = recovery._key(run, "clarify/workspace/1")
            assert store.get(run, root+"attempts/1")["ticket"]["selection"] == engine.config.resolve_ordinary("clarify")["fingerprint"]
            assert store.get(run, root+"state")["automatic_retries_used"] == 1
        return
    if breakpoint == "edited":
        (Path(calls.read_text().strip()) / "README.md").write_text("preserve operator changes")
    elif breakpoint == "cleanup":
        store.checkpoint(run, "provider-cleanup/" + state["attempt"], None)
    elif breakpoint == "materials":
        store.checkpoint(run, "materials/clarify/workspace/1", {})
    else:
        key = "infra/clarify/workspace/1/" + alias
        store.checkpoint(run, key, {**store.get(run, key), "owner": digest("drift")})
    with pytest.raises(RecoveryStopped):
        await generate()
    assert len(calls.read_text().splitlines()) == 1 and not store.pending(run)


async def test_questions_wait_for_live_siblings_in_schedule_order():
    order = []
    async def park(n):
        await asyncio.sleep(0)
        from auto_agents_2.task_batch import wait_for_batch
        await wait_for_batch()
        order.append(n)

    async def sibling():
        await asyncio.sleep(0.01)
        order.append("committed")

    await asyncio.wait_for(collect_batch([park(1), sibling(), park(2)]), 2)
    assert order == ["committed", 1, 2]
@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("stage", ["design", "provider_research", "prototype", "plan", "implement", "readme"])
async def test_stage_writer_recovers_without_business_round(product, monkeypatch, stage):
    from evidence_test_fixtures import evidence_plan, seed_requirements
    from test_recovery_contracts import plan

    from auto_agents_2.candidate_workspace import CandidateSpec
    from auto_agents_2.evidence_admission import admission_context
    from auto_agents_2.models import DocumentMetadata, ImplementationMetadata, PlanMetadata
    from auto_agents_2.ordinary_provider_ticket import _STAGE_WRITERS

    engine, project, alias, kind, _ = product
    store, rid = engine.store, project.run
    raw = {}
    response = DocumentMetadata(summary="fixture")
    if stage == "implement":
        spec = make_spec(project, implementation=True)
        key = spec.operation
        raw = {"task": {"id": "T1"}}
        response = ImplementationMetadata(summary="fixture")
        store.checkpoint(rid, "task_state/T1", {"revision": 1, "implementation": "in_progress"})
    else:
        purpose, key = _STAGE_WRITERS[stage]
        spec = CandidateSpec.for_run(store, run=rid, operation=stage, generation=1, stage=stage,
                                     purpose=purpose, allowed_paths=["README.md"])
        if stage == "plan":
            draft = plan()
            seed_requirements(engine, rid, draft)
            raw = admission_context(lambda name: store.get(rid, name))
            response = PlanMetadata.model_validate(evidence_plan(draft, raw).model_dump(exclude={"document"}))
    owner = {"spec": spec.model_dump(), "phase": "authoring", "request": raw, "generation": 1,
             "base": project.base, "authority_sources": engine.authority.identity(rid), "parent": None,
             "contracts": spec.contracts, "output_protocol": spec.protocol}
    if stage == "prototype":
        owner["integration"] = str(engine.workspaces.allocate(rid, "integration", project.base))
    store.checkpoint(rid, key, owner)
    calls, waits = inject(engine, alias, kind, monkeypatch, response.model_dump(), 1)
    with controller_lock(store.root):
        result = await engine.authoring.generate(spec, project.base, raw)
    assert len(set(calls.read_text().splitlines())) == 2 and waits == [15]
    assert result.metadata.summary == response.summary
    assert store.get(rid, key) == owner
    assert store.get(rid, "rounds/T1") == {"round": 7}


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_manual_grant_never_refills_or_transfers(product, monkeypatch):
    engine, project, _, _, _ = product
    generate, calls, waits = writer(product, monkeypatch, 5)
    questions = []

    async def answer(q):
        questions.append(q)
        return "y" if len(questions) == 1 else "n"

    monkeypatch.setattr(engine, "question_handler", answer)
    with pytest.raises(asyncio.CancelledError):
        await generate()
    assert len(calls.read_text().splitlines()) == 5
    assert len(questions) == 2 and questions[0]["artifact_hash"] != questions[1]["artifact_hash"]
    state, = recovery.status(engine.store, project.run)
    assert state["automatic_retries_used"] == 3 and state["manual_retries_used"] == 1
    assert waits[:3] == [15, 60, 180]


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_resumed_retry_does_not_overwrite_a_new_manual_edit(product, monkeypatch):
    engine, project, _, _, _ = product
    generate, calls, _ = writer(product, monkeypatch, 1)
    create = recovery.ProviderRecovery._new_writer

    def after_switch(self):
        create(self)
        raise asyncio.CancelledError()

    with monkeypatch.context() as patch:
        patch.setattr(recovery.ProviderRecovery, "_new_writer", after_switch)
        with pytest.raises(asyncio.CancelledError):
            await generate()
    author = engine.store.get(project.run, "authoring/" + digest(["clarify", 1]))
    path = Path(author["candidate"]["source"]) / "README.md"
    path.write_text("Keep this change.")
    from auto_agents_2.faults import StateConflict
    with pytest.raises((RecoveryStopped, StateConflict)):
        await generate()
    assert len(calls.read_text().splitlines()) == 1 and path.read_text() == "Keep this change."
@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_screens_retry_preserves_order_and_verifies_native_input(product, monkeypatch):
    import os

    from browser_fixtures import PNG
    from test_screen_interruption import native

    from auto_agents_2 import codex_review_failure, reference_previews
    from auto_agents_2.transports import CodexTransport
    from auto_agents_2.visual_study import SELECT, _author

    engine, project, alias, kind, _ = product
    store, run = engine.store, project.run
    key = "ui_design/study/" + digest("screen retry") + "/more/screens"
    view = engine.artifacts.put(PNG, "design-reference-image")
    path = str(engine.artifacts.root / view["hash"][:2] / view["hash"])
    request = {"instruction": reference_previews.INSPECT, "design_constraints": {}, "reference_views": {
        "r1": {"source": "r1", "image": {"image_artifact": view, "screenshot": path}}}}
    store.checkpoint(run, key, {"request": request, "binding": digest("images")})
    monkeypatch.setattr(CodexTransport, "display_profile_settings", lambda *_: {"display_effort": "max"})
    prompt = engine.project.parent / "fixture-screen-prompt"
    calls, waits = inject(engine, alias, kind, monkeypatch, {"screens": [], "replacement_urls": []}, 2,
                          extra=f"pathlib.Path({str(prompt)!r}).write_text(session + '\\n' + pathlib.Path(provider[provider.index('--output-schema')+1]).with_name('prompt.txt').read_text())")
    check = codex_review_failure.corroborate_screens
    proofs = []

    def verify(fact, work, material, profile, start, end, outputs):
        if not proofs:
            import sqlite3
            home = Path(os.environ["CODEX_HOME"])
            thread, content = prompt.read_text().split("\n", 1)
            native(home, work, start, end, content, [path],
                   model="synthetic-selected-model")
            with sqlite3.connect(home / "state_5.sqlite") as db:
                db.execute("UPDATE threads SET id=?,tokens_used=123", (thread,))
            with sqlite3.connect(home / "thread_history_1.sqlite") as db:
                for table in ("thread_turns", "thread_items", "thread_history_projection_state"):
                    db.execute(f"UPDATE {table} SET thread_id=?", (thread,))
        result = check(fact, work, material, profile, start, end, outputs)
        proofs.append(result)
        return result

    monkeypatch.setattr(codex_review_failure, "corroborate_screens", verify)
    with controller_lock(store.root):
        result = await _author(engine, run, project.base, key, SELECT, ["design/prototypes/aa2-study/screens.md"], request)
    assert result.metadata.screens == [] and waits == [15, 60]
    assert len(proofs) >= 2 and all(p == proofs[0] for p in proofs)
    assert len(set(calls.read_text().splitlines())) == 3
    assert store.get(run, key)["request"] == request and not store.pending(run)


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("defect", ["denial", "partial", "write", "settings"])
async def test_conflicting_native_evidence_never_starts_another_process(product, monkeypatch, defect):
    from auto_agents_2.errors import ProviderError
    from auto_agents_2.faults import StateConflict

    engine, project, alias, kind, _ = product
    extra = {
        "denial": 'print(json.dumps({"type":"error","message":"PERMISSION_DENIED"}))',
        "partial": 'pathlib.Path(output).write_text("partial")',
        "write": 'pathlib.Path(argv[argv.index("--chdir")+1], "README.md").write_text("changed")',
        "settings": "pass",
    }[defect]
    generate, calls, _ = writer(product, monkeypatch, 1, extra=extra)
    if defect == "settings":
        async def change(_):
            engine.config.activate("antigravity")
        monkeypatch.setattr(recovery, "wait_until", change)
    with pytest.raises((RecoveryStopped, StateConflict, ProviderError)):
        await generate()
    assert len(calls.read_text().splitlines()) == 1 and not engine.store.pending(project.run)
    assert not engine.store.get(project.run, "invocation/clarify/workspace/1")
    assert not engine.store.get(project.run, recovery._key(project.run, "clarify/workspace/1")+"authorizations/1")
