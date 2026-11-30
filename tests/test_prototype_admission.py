"""Offline CLI admission, native question provenance, and destination publication."""
import json
import os
import shutil
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from browser_fixtures import prototype_rows
from prototype_review_fixtures import prototype_verdict
from test_runtime import configured
from typer.testing import CliRunner

from auto_agents_2 import cli, contract_reentry
from auto_agents_2 import prototype_admission as admission
from auto_agents_2.approvals import prototype_identity
from auto_agents_2.candidate_workspace import directory_identity
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import AA2Error, PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.interaction import choice_spec
from auto_agents_2.models import BrowserAction, Coverage, DocumentResult, IntakeResult, Requirement
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.state_codec import delete_query_db, put_wire_db
from auto_agents_2.state_connection import migration_gate
from auto_agents_2.store import Store
from auto_agents_2.util import digest
from auto_agents_2.workspace import WorkspaceManager, git

SOURCE_TEXT = "Source requirements for the historical fixture."
DESTINATION_TEXT = "Current requirements: show the heading and verify the button."
CHOICE = choice_spec(["Accept", "Reject"], ["approve", "reject"])


def checkpoints(engine, run, base, text):
    artifact = engine.artifacts.put(text, "original-input")
    engine.store.checkpoints(run, {"baseline": base, "capture": {"artifact": artifact, "hash": artifact["hash"]},
        "clarify": IntakeResult(summary="UI", document=text, frontend=True, ui_changes=False,
            requirements=[Requirement(id="R1", description=text, acceptance=["Visible heading and button"])],
            coverage=[Coverage(requirement_id="R1", status="changed", rationale="Test current UI")]).model_dump(),
        "provider_research": DocumentResult(summary="Research", document="Local fixture findings").model_dump()})


def freeze_review_policy(engine, run, base):
    service = SkillPolicyService(engine.store)
    project = engine.project
    key = "fixture/quiescent"
    engine.store.checkpoint(run, key, {"version": 1, "run": run, "source": str(project),
        "root_identity": [*directory_identity(project), project.stat().st_mode & 0o7777], "status": "quiescent",
        "evidence": engine.artifacts.put({"fixture": "No open writers"}, "fixture_source_boundary")})
    origin = service.bind_origin(run, project, base, boundary_key=key)
    service.freeze_once(run, base, {name: {"kind": row.kind, "status": "unqualified"}
                                  for name, row in engine.config.load().providers.items()},
                        {"source": "offline fixture"}, origin_worktree_ref=origin, package_paths=[], guards={})


@pytest.fixture
def case(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    configured(source)
    manager = WorkspaceManager(source)
    manager.initialize()
    (source / "DESIGN.md").write_text("# Tracked fixture design\n")
    (source / "design/prototypes").mkdir(parents=True)
    (source / "design/prototypes/index.html").write_text("<h1>Fixture</h1><button>Next</button>\n")
    source_head = manager.checkpoint(source, "refs/aa2/fixture/base", "Original fixture prototype")
    source_engine = WorkflowEngine(source)
    src_run = source_engine.store.admit("fixture source", {})["id"]
    src_work = manager.allocate(src_run, "integration", source_head)
    checkpoints(source_engine, src_run, source_head, SOURCE_TEXT)
    legacy = DocumentResult(summary="Historical prose", document="Historical source-only explanation",
        browser_actions=[BrowserAction(route="/index.html", action="expect_text", selector="h1", value="Fixture"),
                         BrowserAction(route="/index.html", action="click", selector="button")])
    actions = legacy.model_dump()["browser_actions"]
    expected = prototype_identity(src_work, actions)
    source_engine.store.checkpoint(src_run, "prototype", legacy.model_dump())
    question = source_engine.store.request(src_run, "prototype-approval", "Approve this exact test prototype?",
                                           expected["identity"], CHOICE)
    source_engine.store.answer(question["id"], "1", expected["identity"])
    visuals = prototype_rows(src_work / "design/prototypes", legacy.browser_actions, source_engine.artifacts)
    basis, _ = source_engine.approvals.review_inputs(src_run, src_work, actions, visuals)
    old_review = prototype_verdict({"prototype_review_basis": basis}, summary="Source verdict").model_dump()
    source_engine.approvals.publish(src_run, src_work, actions,
        source_engine.approvals.human(src_run, src_work, actions), old_review, visuals, source_engine.browser_check_version())
    source_engine.store.update(src_run, status="PAUSED", stage="prototype")
    source_approval = source_engine.store.get(src_run, "prototype_approval")
    # Last source writer removes the SQLite sidecars when it closes.
    with controller_lock(source_engine.store.root):
        source_engine.store.event(src_run, "fixture.closed", {})

    destination = tmp_path / "destination"
    git(tmp_path, "clone", "--no-hardlinks", str(source), str(destination))
    configured(destination)
    manager = WorkspaceManager(destination)
    manager.initialize()
    (destination / "README.md").write_text("Destination-only commit.\n")
    dest_head = manager.checkpoint(destination, "refs/aa2/fixture/base", "Destination descendant")
    engine = WorkflowEngine(destination)
    run = engine.store.admit("fixture destination", {})["id"]
    work = manager.allocate(run, "integration", dest_head)
    checkpoints(engine, run, dest_head, DESTINATION_TEXT)
    freeze_review_policy(engine, run, dest_head)
    engine.store.update(run, status="PAUSED", stage="provider_research", pause_reason="requested_stage_boundary")

    observed = SimpleNamespace(browser=[], review=[], reject=None, guard=[], ticket=[])
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected provider, browser setup, question, generation or downstream execution")

    # Keep the real CLI, engine, ordinary review ticket, response validation,
    # browser report, approval verification and publication. Replace transports.
    def controller(project, **kwargs):
        fresh = WorkflowEngine(project, **kwargs)
        async def preflight():
            return {"ok": True, "fixture": "offline"}
        async def storage(*args, **kwargs):
            pass
        async def browser_ready(rid, supplied):
            observed.guard.append(supplied)
        async def invoke(stage, context, schema, workspace, rid, operation, fresh_call, *, access=None):
            assert stage == "review" and fresh_call and access.mode == "read_only"
            assert context["prototype_requirement_source"]["raw_requirements"] == DESTINATION_TEXT
            assert "Historical source-only explanation" not in json.dumps(context)
            assert (workspace / "DESIGN.md").read_text() == (work / "DESIGN.md").read_text()
            ticket = fresh.agent.ordinary_ticket(stage, context, schema, workspace, rid, operation, fresh_call, access)
            assert ticket.producer == admission.REVIEW_SOURCE and ticket.role == "read_only"
            with fresh.store.connect() as db:
                assert ticket.owns_db(fresh.store, db)
            with pytest.raises(PolicyViolation):
                fresh.authoring.candidates.begin_write(access.candidate, attempt="forged")
            observed.ticket.append(ticket)
            observed.review.append(context)
            if observed.reject == "mid-review-git":
                (work / "DESIGN.md").write_text("Changed while the current review was running")
            return prototype_verdict(context, approved=observed.reject != "review", summary="Destination verdict")
        monkeypatch.setattr(fresh, "_storage_boundary", storage)
        monkeypatch.setattr(fresh.toolchain, "check", preflight)
        monkeypatch.setattr(fresh, "_ensure_browser", browser_ready)
        monkeypatch.setattr(fresh, "_prepare_prototype", forbidden)
        monkeypatch.setattr(fresh, "_approve_prototype", forbidden)
        monkeypatch.setattr(fresh, "_candidate_design", forbidden)
        monkeypatch.setattr(fresh, "_candidate_plan", forbidden)
        monkeypatch.setattr(fresh, "_ask", forbidden)
        monkeypatch.setattr(fresh.agent, "invoke", invoke)
        monkeypatch.setattr(fresh.agent, "_native_inputs", forbidden)
        return fresh

    async def render(directory, output, ordered):
        from auto_agents_2.errors import PrototypeBrowserError
        assert directory == work / "design/prototypes"
        observed.browser.append([action.model_dump() for action in ordered])
        if observed.reject == "browser":
            raise PrototypeBrowserError("Fixture browser action failed", [])
        rows = prototype_rows(directory, ordered, engine.artifacts)
        if observed.reject == "missing-viewport":
            rows.pop()
        return rows

    monkeypatch.setattr(cli, "WorkflowEngine", controller)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", render)
    return SimpleNamespace(source=source, source_engine=source_engine, src_run=src_run, src_work=src_work,
                           question=question, source_approval=source_approval, expected=expected, actions=actions,
                           destination=destination, engine=engine, store=engine.store, run=run, work=work,
                           observed=observed, dest_head=dest_head)


def invoke(case, *args):
    return CliRunner().invoke(cli.app, [*args, "--project", str(case.destination), "--run", case.run])


def admit(case, source=None, run=None):
    return invoke(case, "admit-prototype", "--source-project", str(source or case.source),
                  "--source-run", run or case.src_run)


def resume(case):
    result = invoke(case, "resume", "--stop-after", "prototype")
    assert result.exit_code == 0, (result.output, result.exception)
    return case.store.run(case.run)


def clean_snapshot(root):
    snapshot = {}
    for path in (root, *root.rglob("*")):
        info = path.lstat()
        snapshot[path.relative_to(root)] = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, digest(path.read_bytes()) if path.is_file() else None)
    return snapshot


def retain_sidecars(case, *, reconciled):
    path = case.source_engine.store.path
    wal, shm = (path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("PRAGMA user_version=1")
        db.commit()
        if reconciled:
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        wal_bytes, shm_bytes = wal.read_bytes(), shm.read_bytes()
    wal.write_bytes(wal_bytes)
    shm.write_bytes(shm_bytes)
    assert (wal.stat().st_size == 0) == reconciled
    assert shm.stat().st_size == 32768
    return wal, shm


def assert_pending(case, result):
    assert result.exit_code == 2, (result.output, result.exception)
    assert case.store.get(case.run, admission.SELECTION)["phase"] == "pending"
    assert case.store.get(case.run, admission.RECEIPT) is None
    assert case.store.get(case.run, admission.CANDIDATE) is None


def held(case):
    result = resume(case)
    assert (result["status"], result["stage"]) == ("PAUSED", "provider_research")
    assert result["data"]["last_error"] == admission.Blocked.code
    assert case.store.get(case.run, "prototype") is None
    assert case.store.get(case.run, admission.PUBLICATION) is None
    assert case.store.get(case.run, "replanning/pending") is None
    assert_no_questions(case)


def assert_no_questions(case):
    with case.store.connect() as db:
        assert db.execute("SELECT 1 FROM questions WHERE run_id=?", (case.run,)).fetchone() is None


def retain_contract_chain(case, *, unsettled=False):
    from test_contract_reentry import accept, review_for, rollback

    store, rid = case.store, case.run
    clarify, research = (store.get(rid, key) for key in ("clarify", "provider_research"))
    rollback(case.engine, rid, "clarify")

    def get(key):
        return store.get(rid, key)

    if unsettled:
        store.invalidate(rid, [contract_reentry.ACTIVE])
        latest = {**clarify, "document": "Legacy intermediate specification"}
        records = {"recovery/gate-history/0": get("recovery/gate-history/0"), "clarify": latest}
        store.checkpoints(rid, {"clarify": latest, **contract_reentry.legacy_baseline(records, rid, 1)})
    else:
        for _ in range(2):
            context, review = review_for(case.engine, rid, "clarify", clarify)
            accept(case.engine, rid, "clarify", clarify, context, review)
        store.checkpoint(rid, "authority/correction", {"owner": "clarify", "completed": get("authority/accepted/clarify")})
    store.checkpoint(rid, "provider_research", research)
    store.update(rid, status="PAUSED", stage="provider_research", pause_reason="requested_stage_boundary")
    current = contract_reentry.state(get)
    assert current["specification"] == get("clarify")
    assert [row["owner"] for row in current["receipts"]] == ([] if unsettled else ["clarify", "clarify"])
    assert contract_reentry.needs_clarification(get) == unsettled
    return current


def test_admission_preserves_settled_contract_chain(case):
    current = retain_contract_chain(case)

    def get(key):
        return case.store.get(case.run, key)

    correction = get("authority/correction")
    result = admit(case)
    assert result.exit_code == 0, (result.output, result.exception)
    receipt = get(admission.RECEIPT)
    checkpoints = [get(key) for key in ("capture", "clarify", "provider_research", "ui_design/brief")]
    assert receipt["input_state"] == digest([checkpoints, [], current["binding"]])
    assert contract_reentry.state(get) == current
    assert resume(case)["stage"] == "prototype"
    assert resume(case)["stage"] == "prototype"
    assert contract_reentry.state(get) == current
    assert get("authority/correction") == correction
    assert get(admission.RECEIPT) == receipt
    assert get(admission.PUBLICATION)
    assert len(case.observed.browser) == len(case.observed.review) == 1
    assert_no_questions(case)


def test_published_admission_accepts_only_the_exact_successor_plan_closure(case):
    from evidence_test_fixtures import evidence_plan
    from test_contract_reentry import accept, review_for
    from test_recovery_contracts import plan

    from auto_agents_2.evidence_admission import admission_context

    current = retain_contract_chain(case)
    assert admit(case).exit_code == 0
    assert resume(case)["stage"] == "prototype"

    def get(key):
        return case.store.get(case.run, key)

    receipt = get(admission.RECEIPT)
    case.store.checkpoint(case.run, "design", DocumentResult(summary="Design", document="Fixture design").model_dump())
    assert admission.resolve(case.store, case.engine.artifacts, case.run)[3] == get(admission.PUBLICATION)
    assert contract_reentry.state(get) == current

    successor = evidence_plan(plan(), admission_context(get)).model_dump()
    context, review = review_for(case.engine, case.run, "plan", successor)
    accept(case.engine, case.run, "plan", successor, context, review)
    assert get(contract_reentry.ACTIVE) is None
    assert get("plan") == successor
    assert admission.resolve(case.store, case.engine.artifacts, case.run)[1] == receipt

    # The live plan and approval alone cannot substantiate removal of the pin.
    with case.store.connect() as db:
        closure, = [key for key in case.store.checkpoint_keys_db(db, case.run, prefix=contract_reentry.ROOT)
                    if key.endswith("/closed")]
    case.store.invalidate(case.run, [closure])
    with pytest.raises(admission.Blocked, match="accepted plan closure"):
        admission.resolve(case.store, case.engine.artifacts, case.run)


@pytest.mark.parametrize(("damage", "reason"), [
    ("unsettled", "requires settled clarification"), ("mismatch", "requires settled clarification"),
    ("history", "verify the destination contract reentry chain"), ("malformed", "binding is invalid"),
    ("question", "questions or recovery"), ("correction", "questions or recovery"),
    ("recovery", "downstream work"), ("plan", "downstream work"),
])
def test_retained_contract_does_not_allow_conflicting_or_invalid_state(case, damage, reason):
    current = retain_contract_chain(case, unsettled=damage == "unsettled")
    store, rid = case.store, case.run
    if damage == "mismatch":
        store.checkpoint(rid, "clarify", {**current["specification"], "document": "Unaccepted change"})
    elif damage == "history":
        store.checkpoint(rid, current["base"]["history_key"], {"fixture": "altered history"})
    elif damage == "malformed":
        store.checkpoint(rid, contract_reentry.ACTIVE, {})
    elif damage == "question":
        store.request(rid, "clarify/fixture/1", "Outstanding fixture question")
    elif damage == "correction":
        store.checkpoint(rid, "authority/correction", {"owner": "clarify"})
    elif damage in {"recovery", "plan"}:
        store.checkpoint(rid, "recovery/active" if damage == "recovery" else "plan", {"fixture": True})
    result = admit(case)
    assert result.exit_code == 2 and admission.Blocked.code in result.output, (result.output, result.exception)
    assert reason in " ".join(result.output.split())
    assert store.get(rid, admission.SELECTION) is None
    assert store.get(rid, admission.RECEIPT) is None


def rewind_contract_head(case, current):
    binding = {**current["binding"], "head": current["receipts"][0]["key"]}
    case.store.checkpoint(case.run, contract_reentry.ACTIVE, binding)


def test_admission_rechecks_the_pinned_head_in_receipt_transaction(case, monkeypatch):
    current = retain_contract_chain(case)
    original = admission._source_proof

    def source_proof(*args):
        proof = original(*args)
        rewind_contract_head(case, current)
        return proof

    monkeypatch.setattr(admission, "_source_proof", source_proof)
    result = admit(case)
    assert_pending(case, result)
    assert "binding changed" in " ".join(result.output.split())
    assert case.store.get(case.run, admission.SELECTION)["contract_reentry"] == current["binding"]
    assert_pending(case, admit(case))


@pytest.mark.parametrize("damage", ["valid-head-drift", "missing-active", "invalid-successor-review"])
def test_resume_holds_on_contract_drift_before_any_gate(case, damage):
    current = retain_contract_chain(case)
    assert admit(case).exit_code == 0
    if damage == "valid-head-drift":
        rewind_contract_head(case, current)
        rewound = contract_reentry.state(lambda key: case.store.get(case.run, key))
        assert rewound["specification"] == case.store.get(case.run, "clarify")
    elif damage == "missing-active":
        case.store.invalidate(case.run, [contract_reentry.ACTIVE])
    else:
        key = current["receipts"][-1]["review_key"]
        review = case.store.get(case.run, key)
        case.store.checkpoint(case.run, key, {**review, "basis": {**review["basis"], "hash": "corrupt"}})
        assert case.store.get(case.run, contract_reentry.ACTIVE) == current["binding"]
    held(case)
    assert case.observed.browser == case.observed.review == []


def test_publication_revalidates_contract_evidence_in_its_transaction(case, monkeypatch):
    current = retain_contract_chain(case)
    assert admit(case).exit_code == 0
    original = admission.publish

    def publish(*args):
        case.store.invalidate(case.run, [current["receipts"][0]["review_key"]])
        return original(*args)

    monkeypatch.setattr(admission, "publish", publish)
    held(case)
    assert case.store.get(case.run, contract_reentry.ACTIVE) == current["binding"]
    assert case.store.get(case.run, "prototype_approval") is None
    assert len(case.observed.browser) == len(case.observed.review) == 1


def test_cli_admission_restart_and_publication(case):
    before = clean_snapshot(case.source)
    result = admit(case)
    assert result.exit_code == 0, (result.output, result.exception)
    receipt = case.store.get(case.run, admission.RECEIPT)
    assert receipt["origin"]["checkpoint"]["sha256"] == digest(case.source_approval)
    assert receipt["origin"]["question"]["id"] == case.question["id"]
    assert receipt["origin"]["question"]["answer"] == "1"
    assert receipt["origin"]["git"]["head"] != receipt["destination_git"]["head"]
    assert case.store.get(case.run, "prototype") is None
    assert case.store.run(case.run)["stage"] == "provider_research"
    assert admit(case).exit_code == 0
    assert clean_snapshot(case.source) == before
    # An old result from this exact prototype identity is still from another
    # invocation and set of requirements.
    case.store.checkpoint(case.run, "invocation/prototype-approval-review/" + case.expected["identity"],
                          {"result": case.source_approval["review"]})
    shutil.move(case.source, case.source.with_name("retained-source"))
    stopped = resume(case)
    assert (stopped["status"], stopped["stage"]) == ("PAUSED", "prototype")
    assert stopped["data"]["pause_reason"] == "requested_stage_boundary"
    reopened = WorkflowEngine(case.destination)
    published = reopened.store.get(case.run, "prototype_approval")
    assert published == reopened.approvals.current(case.run, case.work, case.actions, reopened.browser_check_version())
    assert published["human"]["run_id"] == case.src_run
    assert published["human"]["question_id"] == case.question["id"]
    assert published["review"]["summary"] == "Destination verdict"
    assert published["review"]["basis_hash"] != case.source_approval["review"]["basis_hash"]
    assert {row["viewport"] for row in published["visuals"]} == {390, 1440}
    assert all(row["actions"] == case.actions for row in published["visuals"])
    assert reopened.store.get(case.run, admission.RECEIPT) == receipt
    status = json.loads(invoke(case, "status").output)
    assert status["prototype_admission"]["receipt"] == receipt
    assert status["prototype_admission"]["publication"]["approval"] == digest(published)
    assert reopened.store.get(case.run, "design") is None
    assert reopened.store.get(case.run, "plan") is None
    assert resume(case)["stage"] == "prototype"
    assert case.observed.browser == [case.actions] and case.observed.guard == [case.work]
    assert len(case.observed.review) == len(case.observed.ticket) == 1
    assert_no_questions(case)


def test_admits_reconciled_source_with_retained_sidecars_without_mutation(case):
    retain_sidecars(case, reconciled=True)
    before = clean_snapshot(case.source)
    result = admit(case)
    assert result.exit_code == 0, (result.output, result.exception)
    receipt = case.store.get(case.run, admission.RECEIPT)
    assert receipt["origin"]["question"]["id"] == case.question["id"]
    assert clean_snapshot(case.source) == before


@pytest.mark.parametrize("lock", [controller_lock, migration_gate])
def test_busy_source_lock_blocks_admission_without_mutation(case, lock):
    before = clean_snapshot(case.source)
    with lock(case.source_engine.store.root):
        assert_pending(case, admit(case))
    assert clean_snapshot(case.source) == before


@pytest.mark.parametrize("name", ["controller.lock", "migration.lock"])
def test_missing_source_lock_is_not_created(case, name):
    (case.source_engine.store.root / name).unlink()
    before = clean_snapshot(case.source)
    assert_pending(case, admit(case))
    assert clean_snapshot(case.source) == before


def test_nonempty_source_wal_blocks_admission_without_mutation(case):
    retain_sidecars(case, reconciled=False)
    before = clean_snapshot(case.source)
    assert_pending(case, admit(case))
    assert clean_snapshot(case.source) == before


@pytest.mark.parametrize("sidecar", ["-journal", "-wal", "-shm"])
def test_journal_or_symlinked_source_sidecar_blocks_admission(case, sidecar):
    path = case.source_engine.store.path
    companion = path.with_name(path.name + sidecar)
    if sidecar == "-journal":
        companion.touch()
    else:
        empty = path.with_name("fixture-empty")
        empty.touch()
        companion.symlink_to(empty)
    before = clean_snapshot(case.source)
    assert_pending(case, admit(case))
    assert clean_snapshot(case.source) == before


def test_source_snapshot_detects_in_place_shm_change_during_read(case):
    _, shm = retain_sidecars(case, reconciled=True)
    os.utime(shm, ns=(shm.stat().st_atime_ns, 1_000_000_000))
    with Store.immutable_snapshot(case.source) as source:
        with pytest.raises(AA2Error, match="Source state changed during the read-only snapshot"):
            with source.connect() as db:
                assert db.execute("SELECT 1 FROM runs WHERE id=?", (case.src_run,)).fetchone()
                with shm.open("r+b") as stream:
                    first = stream.read(1)
                    stream.seek(0)
                    stream.write(bytes([first[0] ^ 1]))
        with pytest.raises(AA2Error, match="Source state changed during the read-only snapshot"):
            with source.connect():
                pytest.fail("Changed source snapshot reached SQLite")


@pytest.mark.parametrize("sidecar", ["wal", "shm"])
def test_source_sidecar_replacement_before_target_commit_rolls_back_admission(case, monkeypatch, sidecar):
    wal, shm = retain_sidecars(case, reconciled=True)
    path = wal if sidecar == "wal" else shm
    replacement = path.with_name("fixture-replacement")
    replacement.write_bytes(path.read_bytes())
    original = Store._put

    def replace_sidecar(self, db, rid, key, value, **kwargs):
        original(self, db, rid, key, value, **kwargs)
        if key == admission.RECEIPT:
            replacement.replace(path)

    monkeypatch.setattr(Store, "_put", replace_sidecar)
    assert_pending(case, admit(case))
    assert not replacement.exists()


def test_pending_before_verification_and_atomic_retry(case, monkeypatch):
    original = Store._put
    def interrupted(self, db, rid, key, value, **kwargs):
        original(self, db, rid, key, value, **kwargs)
        if key == admission.RECEIPT:
            raise KeyboardInterrupt()
    with monkeypatch.context() as patch:
        patch.setattr(Store, "_put", interrupted)
        result = admit(case)
        assert result.exit_code != 0
    pending = case.store.get(case.run, admission.SELECTION)
    assert pending["phase"] == "pending"
    assert case.store.get(case.run, admission.CANDIDATE) is None
    assert case.store.get(case.run, admission.RECEIPT) is None
    held(case)
    assert case.observed.browser == case.observed.review == []
    assert admit(case, run="run_other").exit_code != 0
    assert case.store.get(case.run, admission.SELECTION) == pending
    assert admit(case).exit_code == 0
    assert case.store.get(case.run, admission.SELECTION)["id"] == pending["id"]
    assert resume(case)["stage"] == "prototype"


def test_interrupted_publication_reuses_only_its_destination_review(case, monkeypatch):
    assert admit(case).exit_code == 0
    original = Store._put

    def interrupted(self, db, rid, key, value, **kwargs):
        original(self, db, rid, key, value, **kwargs)
        if key == admission.PUBLICATION:
            raise StateConflict("Fixture interrupted the publication transaction")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_put", interrupted)
        held(case)
    assert case.store.get(case.run, "prototype_approval") is None
    assert len(case.observed.browser) == len(case.observed.review) == 1
    assert resume(case)["stage"] == "prototype"
    assert len(case.observed.browser) == len(case.observed.review) == 1


@pytest.mark.parametrize("damage", ["question-id", "foreign-question", "checkpoint", "source-run", "content-only", "text", "reject",
                                    "superseded", "source-dirty", "different-tree", "unrelated-history"])
def test_original_approval_and_git_counterparts_hold_pending(case, damage):
    src = case.source_engine.store
    checkpoint = case.source_approval
    human = checkpoint["human"]
    if damage == "question-id":
        src.checkpoint(case.src_run, "prototype_approval", {**checkpoint, "human": {**human, "question_id": "missing"}})
    elif damage == "foreign-question":
        src.update(case.src_run, status="SUCCEEDED")
        other = src.admit("Different native run", {})["id"]
        question = src.request(other, "prototype-approval", "Exact identity, different run", case.expected["identity"], CHOICE)
        src.answer(question["id"], "1", case.expected["identity"])
        src.checkpoint(case.src_run, "prototype_approval", {**checkpoint, "human": {**human, "question_id": question["id"]}})
    elif damage == "checkpoint":
        src.invalidate(case.src_run, ["prototype_approval"])  # Exact slot is absent.
        src.checkpoint(case.src_run, "prototype_approval/other", checkpoint)
    elif damage == "source-run":
        src.checkpoint(case.src_run, "prototype_approval", {**checkpoint, "human": {**human, "run_id": "run_other"}})
    elif damage in {"content-only", "text", "reject", "superseded"}:
        with src.connect() as db:
            if damage == "content-only":
                db.execute("UPDATE questions SET artifact_hash=? WHERE id=?", (case.expected["hash"], case.question["id"]))
            elif damage == "text":
                db.execute("UPDATE questions SET interaction=?,answer='approve' WHERE id=?",
                           (json.dumps({"kind": "text"}), case.question["id"]))
            elif damage == "reject":
                db.execute("UPDATE questions SET answer='2' WHERE id=?", (case.question["id"],))
            else:
                db.execute("UPDATE questions SET superseded=1 WHERE id=?", (case.question["id"],))
    elif damage == "source-dirty":
        (case.src_work / "DESIGN.md").write_text("Uncommitted source bytes")
    elif damage == "different-tree":
        (case.work / "design/prototypes/index.html").write_text("<h1>Different committed UI</h1>")
        WorkspaceManager(case.destination).checkpoint(case.work, "refs/aa2/fixture/drift", "Changed prototype")
    else:
        # Preserve exact bytes but give the source run a sibling HEAD absent from
        # the destination's ancestry.
        git(case.src_work, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "commit", "--allow-empty", "-m", "Unrelated source descendant")
    before = clean_snapshot(case.source)
    result = admit(case)
    assert result.exit_code == 2, (result.output, result.exception)
    assert clean_snapshot(case.source) == before
    assert case.store.get(case.run, admission.SELECTION)["phase"] == "pending"
    assert case.store.get(case.run, admission.RECEIPT) is None
    held(case)
    assert case.observed.browser == case.observed.review == []


@pytest.mark.parametrize("damage", ["forged", "reordered", "missing-receipt", "altered-receipt", "git",
                                    "requirements", "cached", "ignored-untracked"])
def test_resume_verifies_protected_selection_before_any_gate(case, damage):
    assert admit(case).exit_code == 0
    case.store.event(case.run, "fixture.unchanged", {})
    if damage in {"forged", "reordered"}:
        data = case.store.get(case.run, admission.CANDIDATE)
        if damage == "forged":
            data.update(receipt="forged", source_db=str(case.source / ".aa2/state.sqlite"), approved=True)
        else:
            data["browser_actions"].reverse()
        case.store.checkpoint(case.run, admission.CANDIDATE, data)
    elif damage in {"missing-receipt", "altered-receipt"}:
        original = case.store.get(case.run, admission.RECEIPT)
        with pytest.raises(StateConflict):
            case.store.checkpoint(case.run, admission.RECEIPT, original)
        with pytest.raises(StateConflict):
            case.store.invalidate(case.run, ["prototype-admission"])
        # Fault injection beneath the controller checkpoint API.
        with case.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if damage == "missing-receipt":
                delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?",
                                (case.run, admission.RECEIPT))
            else:
                put_wire_db(db, case.run, admission.RECEIPT, json.dumps({**original, "stage": "design"}))
    elif damage == "git":
        git(case.work, "update-index", "--assume-unchanged", "DESIGN.md")
        (case.work / "DESIGN.md").write_text("Drift hidden from ordinary Git status")
    elif damage == "requirements":
        artifact = case.engine.artifacts.put("Changed current requirements", "original-input")
        case.store.checkpoint(case.run, "capture", {"artifact": artifact, "hash": artifact["hash"]})
    elif damage == "cached":
        case.store.checkpoint(case.run, "prototype_approval", case.source_approval)
    else:
        (case.work / "design/prototypes/.gitignore").write_text("*\n")
        (case.work / "design/prototypes/ignored.html").write_text("Untracked page")
    held(case)
    assert case.observed.browser == case.observed.review == []


@pytest.mark.parametrize("failure", ["browser", "missing-viewport", "review", "mid-review-git"])
def test_automation_failure_keeps_selected_candidate_and_stage(case, failure):
    assert admit(case).exit_code == 0
    case.observed.reject = failure
    held(case)
    assert case.observed.browser == [case.actions]
    assert len(case.observed.review) == (failure in {"review", "mid-review-git"})
    assert case.store.get(case.run, "prototype_approval") is None
    assert case.store.get(case.run, admission.CANDIDATE)["browser_actions"] == case.actions
    assert case.store.get(case.run, admission.RECEIPT) is not None


def test_admission_lock_and_existing_work_conflicts(case):
    with controller_lock(case.store.root):
        assert admit(case).exit_code == 2
    assert case.store.get(case.run, admission.SELECTION) is None
    candidate = {"document": "Keep existing attempt"}
    case.store.checkpoint(case.run, "prototype/pending", candidate)
    assert admit(case).exit_code == 2
    assert case.store.get(case.run, admission.SELECTION) is None
    assert case.store.get(case.run, "prototype/pending") == candidate


@pytest.mark.parametrize("damage", ["browser-pointer", "published-review", "git"])
def test_published_cache_rechecks_evidence_before_continuing(case, damage):
    assert admit(case).exit_code == 0
    assert resume(case)["stage"] == "prototype"
    if damage == "browser-pointer":
        case.store.invalidate(case.run, ["prototype_browser_report"])
    elif damage == "published-review":
        approved = case.store.get(case.run, "prototype_approval")
        case.store.checkpoint(case.run, "prototype_approval", {**approved, "review": case.source_approval["review"]})
    else:
        (case.work / "design/prototypes/index.html").write_text("<h1>Changed after publication</h1>")
    stopped = resume(case)
    assert stopped["stage"] == "prototype" and stopped["status"] == "PAUSED"
    assert stopped["data"]["last_error"] == admission.Blocked.code
    assert case.store.get(case.run, admission.PUBLICATION)
    assert len(case.observed.browser) == len(case.observed.review) == 1
    assert_no_questions(case)


def test_published_prototype_gate_runs_before_operator_design_reentry(case, monkeypatch):
    from auto_agents_2 import design_rejection

    assert admit(case).exit_code == 0
    assert resume(case)["stage"] == "prototype"
    report = case.store.get(case.run, "prototype_browser_report")
    (case.engine.artifacts.root / report["hash"][:2] / report["hash"]).unlink()

    async def forbidden(*args, **kwargs):
        pytest.fail("Operator design re-entry reached before the prototype gate")

    monkeypatch.setattr(design_rejection, "start_corrected_design", forbidden)
    stopped = resume(case)
    assert stopped["status"] == "PAUSED" and stopped["data"]["last_error"] == admission.Blocked.code
    assert len(case.observed.browser) == len(case.observed.review) == 1


def test_operator_design_reentry_uses_current_published_prototype_screenshots(case):
    from auto_agents_2 import design_rejection

    assert admit(case).exit_code == 0
    assert resume(case)["stage"] == "prototype"
    assert design_rejection._prototype(case.engine, case.run, case.work)[3]
    image = case.store.get(case.run, "prototype_approval")["visuals"][0]["image_artifact"]
    (case.engine.artifacts.root / image["hash"][:2] / image["hash"]).unlink()
    # The separate report and its reference still match the protected admission.
    assert admission.resolve(case.store, case.engine.artifacts, case.run)[3]
    with pytest.raises(admission.Blocked, match="browser evidence or review is no longer current"):
        design_rejection._prototype(case.engine, case.run, case.work)
    stopped = resume(case)
    assert stopped["status"] == "PAUSED" and stopped["data"]["last_error"] == admission.Blocked.code
    assert len(case.observed.browser) == len(case.observed.review) == 1
