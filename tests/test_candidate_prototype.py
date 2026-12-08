"""Actual prototype source, unchanged human gates and interrupted publication."""
import asyncio
from pathlib import Path

import pytest
from browser_fixtures import prototype_rows
from prototype_review_fixtures import prototype_verdict
from test_recovery_policy import ready

from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import BrowserAction, DocumentMetadata, IntakeResult
from auto_agents_2.util import digest
from auto_agents_2.workspace import git


class Author:
    def __init__(self):
        self.calls = []
        self.omit_design = False
        self.omit_page = False
        self.questions = []

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access=None):
        if stage == "decision":
            from auto_agents_2.decisions import DecisionResult
            if context["decision_request"]["kind"] == "technical_clarification":
                return DecisionResult(action="ask_user", reason="Controlled fixture requires the genuine product answer")
            return DecisionResult(action="approve", reason="Controlled fixture authorizes the exact supplied recovery",
                evidence_refs=list(context["decision_request"]["evidence"]),
                selected_action=next(iter(context["decision_request"]["scope"]["candidates"])),
                expected_result="Observe the bounded prototype continuation")
        assert access is not None
        if access.purpose == "visual_nomination":
            from auto_agents_2.visual_study import Nomination
            writer = self.engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1,
                "status": "cleaned", "attempt": writer, "supervisor": "fixture", "lease": access.lease})
            return Nomination(explore=False, reason="The fixture has a defined visual direction.", key_page="Index",
                              catalog_urls=[], public_examples=[], search_terms="")
        self.calls.append((stage, work, access.mode))
        if stage == "prototype":
            assert access.mode == "candidate_write" and schema is DocumentMetadata
            assert context["controller_prototype_output"]["version"] == 3
            for name, text in {"design/prototypes/index.html": "<h1>Fixture</h1>",
                               "DESIGN.md": "# Fixture UI",
                               "docs/aa2/prototype.md": "# Complete prototype explanation"}.items():
                if self.omit_page and name.startswith("design/prototypes/"):
                    continue
                if name == "DESIGN.md" and self.omit_design:
                    assert (work / name).read_text() == "# Fixture UI"
                    continue
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            writer = self.engine.authoring.candidates.record(access.candidate)["writer"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-prototype-fixture", "lease": access.lease})
            return DocumentMetadata(summary="Fixture UI", questions=self.questions, browser_actions=[] if self.omit_page else [
                BrowserAction(route="/index.html", action="expect_text", selector="h1", value="Fixture")])
        assert stage == "review" and access.mode == "read_only"
        assert "document" not in context["prototype"] and "files" not in context["prototype"]
        return prototype_verdict(context)


def setup(tmp_path, monkeypatch):
    author = Author()
    engine, rid, work, _, _ = ready(tmp_path, author)
    author.engine = engine
    engine.store.invalidate(rid, ["plan", "recovery/active"])
    engine.store.checkpoint(rid, "baseline", git(work, "rev-parse", "HEAD"))
    spec = IntakeResult(summary="UI", document="Show the fixture", frontend=True)
    engine.store.checkpoint(rid, "clarify", spec.model_dump())
    seen = {"browser": [], "human": []}
    async def ensure(*args):
        assert current_execution() is not None
    async def render(directory, output, actions):
        binding = current_execution()
        assert binding is not None
        assert directory == Path(binding.candidate.source) / "design/prototypes"
        assert engine.authoring.candidates.record(binding.candidate)["execution_gate"]
        seen["browser"].append(directory)
        return prototype_rows(directory, actions, engine.artifacts)
    async def answer(question):
        assert question["key"] == "prototype-approval"
        assert seen["browser"] and author.calls[-1][0] == "review"
        seen["human"].append(question["id"])
        return "1"
    def no_apply(*args, **kwargs):
        raise AssertionError("New prototype must never apply a JSON proposal")
    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", render)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", no_apply)
    engine.question_handler = answer
    return engine, rid, work, spec, author, seen


async def run(case, **kwargs):
    engine, rid, work, spec, _, _ = case
    return await engine._prepare_prototype(rid, work, spec, spec.model_dump(), {}, "Fixture UI",
                                           frozen_design_candidates=[], **kwargs)


async def test_author_browser_review_consent_use_same_candidate_then_git(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, _, author, seen = case
    document, _ = await run(case)
    pending = engine.store.get(rid, "prototype/pending")
    assert pending["integrated"] and document.output_protocol == "workspace-files-v1"
    source = Path(pending["candidate"]["source"])
    assert source != work and all(row[1] == source for row in author.calls)
    assert seen["browser"] == [source / "design/prototypes"] and len(seen["human"]) == 1
    assert engine.store.get(rid, "prototype_approval")["human"]["question_id"] == seen["human"][0]
    assert (work / "design/prototypes/index.html").read_bytes() == (source / "design/prototypes/index.html").read_bytes()
    ref = CandidateRef.model_validate(pending["candidate"])
    assert engine.authoring.candidates.record(ref)["status"] == "INTEGRATED"


async def test_design_only_scope_without_html_returns_to_clarify_before_authoring(tmp_path, monkeypatch):
    from auto_agents_2.engine import Replan

    case = setup(tmp_path, monkeypatch)
    engine, rid, _, spec, author, seen = case
    spec.prototype_paths = ["DESIGN.md"]
    engine.store.checkpoint(rid, "clarify", spec.model_dump())

    with pytest.raises(Replan, match="prototype_paths grants no paths") as caught:
        await run(case)

    assert caught.value.stage == "clarify"
    assert not author.calls and not seen["browser"] and not seen["human"]
    assert engine.store.get(rid, "prototype/pending") is None
    assert not engine.store.get(rid, "replanning/evidence/contracts")["criteria"]["prototype_scope"]


@pytest.mark.parametrize("answered", [False, True])
async def test_retained_missing_html_replan_keeps_evidence_and_revises_scope(tmp_path, monkeypatch, answered):
    from auto_agents_2 import candidate_prototype
    from auto_agents_2.design import inspect_prototype
    from auto_agents_2.engine import Replan
    from auto_agents_2.interaction import choice_spec
    from auto_agents_2.prototype_recheck import recover_missing_page_scope

    case = setup(tmp_path, monkeypatch)
    engine, rid, work, spec, author, seen = case
    spec.prototype_paths = ["DESIGN.md"]
    engine.store.checkpoint(rid, "clarify", spec.model_dump())
    with monkeypatch.context() as old_version:
        old_version.setattr(candidate_prototype, "missing_page_scope", lambda *_: False)
        old_version.setattr("auto_agents_2.engine.inspect_prototype", inspect_prototype)
        author.omit_page = True
        with pytest.raises(Replan, match="Prototype has no HTML pages") as caught:
            await run(case)
        engine._controller_replan(rid, caught.value)

    pending = engine.store.get(rid, "prototype/pending")
    replan = engine.store.get(rid, "replanning/pending")
    failure = engine._upstream_replan_failure(replan)
    cycle = engine.recovery_policy.cycle_id(failure, {"attempt": replan["evaluation"]})
    key = "recovery-cycle/" + digest([cycle, "controller-replan"])
    question = engine.store.request(rid, key, "Retry prototype?", digest(replan),
                                    choice_spec(["Continue", "Pause"], ["continue", "pause"], yes_no=True))
    if answered:
        engine.store.answer(question["id"], "y")
        assert not recover_missing_page_scope(engine, rid, replan, work)
        assert engine.store.get(rid, "replanning/pending") == replan
        assert engine.store.question(question["id"])["answer"] == "y"
        return

    await engine._resume_replan(rid)
    assert engine.store.get(rid, "replanning/pending") is None
    assert engine.store.get(rid, "prototype/pending") == pending
    assert engine.store.decision_questions(rid, [key]) == []
    assert engine.artifacts.json(pending["report"])["error"] == "Prototype has no HTML pages"
    assert not engine.store.run(rid)["data"].get("replans")
    with pytest.raises(Replan, match="prototype_paths grants no paths") as caught:
        await run(case)
    assert caught.value.stage == "clarify"
    assert len(author.calls) == 1 and not seen["browser"] and not seen["human"]
    engine._controller_replan(rid, caught.value)
    await engine._resume_replan(rid)
    assert engine.store.get(rid, "recovery/gate-history/0")["checkpoints"]["prototype/pending"] == pending

    spec.prototype_paths = ["DESIGN.md", "design/prototypes/index.html"]
    engine.store.checkpoint(rid, "clarify", spec.model_dump())
    (work / "revised-specification.md").write_text("Authorized entry point added to the specification.")
    author.omit_page = False
    await run(case)
    assert engine.store.get(rid, "prototype/pending")["parent"] is None
    assert engine.store.get(rid, "prototype_approval") is not None
    assert len(seen["browser"]) == len(seen["human"]) == 1


async def test_browser_preparation_pause_resumes_same_sealed_candidate(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    ensure = engine._ensure_browser

    async def interrupted(*args):
        raise asyncio.CancelledError()

    monkeypatch.setattr(engine, "_ensure_browser", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await run(case)
    pending = engine.store.get(rid, "prototype/pending")
    assert "browser_started" not in pending

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    await run(case)
    assert engine.store.get(rid, "prototype/pending")["candidate"] == pending["candidate"]
    assert [stage for stage, _, _ in author.calls] == ["prototype", "review"]
    assert len(seen["human"]) == 1


@pytest.mark.parametrize("historical", [False, True])
async def test_browser_startup_failure_reobserves_the_same_candidate(tmp_path, monkeypatch, historical):
    from auto_agents_2 import engine as engine_module
    from auto_agents_2.engine import Replan
    from auto_agents_2.errors import PrototypeBrowserError, PrototypeBrowserStartupError
    from auto_agents_2.faults import HumanIntervention

    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    render = engine_module.inspect_prototype
    answer = engine.question_handler
    missing = engine.store.root / "cache/browsers/chromium_headless_shell-123/chrome-linux/headless_shell"
    message = f"Prototype browser startup failed: BrowserType.launch: Executable doesn't exist at {missing}\nFixture"
    failure = PrototypeBrowserError if historical else PrototypeBrowserStartupError

    async def no_browser(*args):
        raise failure(message, [])

    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", no_browser)
    with pytest.raises(Replan if historical else HumanIntervention) as interrupted:
        await run(case)
    pending = engine.store.get(rid, "prototype/pending")
    old_ref = engine.store.get(rid, "prototype_browser_report")
    assert engine.artifacts.json(old_ref)["error"] == message
    assert not seen["browser"] and not seen["human"]
    if historical:
        engine._controller_replan(rid, interrupted.value)
        replan = engine.store.get(rid, "replanning/pending")
        async def wrong_recovery(*args, **kwargs):
            pytest.fail("A missing shell must not authorize a stage rollback")
        monkeypatch.setattr(engine, "_grant_replan", wrong_recovery)
    else:
        assert engine.store.get(rid, "replanning/pending") is None
        assert engine.store.get(rid, "environment/prerequisite-wait")
        async def confirm_retry(question):
            assert question["key"].startswith("prerequisite/")
            return "y"
        engine.question_handler = confirm_retry
        await engine._resume_environment_waits(rid)
        engine.question_handler = answer

    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", render)
    if historical:
        await engine._resume_replan(rid)
        retained = engine.store.get(rid, "recovery/prototype-browser-startup/" + digest(old_ref))
        assert retained["replan"] == replan and retained["previous_report"] == old_ref
        assert engine.store.get(rid, "replanning/pending") is None
        assert not engine.store.run(rid)["data"].get("replans")
    await run(case)
    assert engine.store.get(rid, "prototype/pending")["candidate"] == pending["candidate"]
    assert engine.artifacts.json(old_ref)["error"] == message
    assert [stage for stage, _, _ in author.calls] == ["prototype", "review"]
    assert len(seen["browser"]) == len(seen["human"]) == 1


@pytest.mark.parametrize("kind", ["browser_capture", "browser_observation_unconfirmed"])
async def test_incomplete_browser_observation_requires_resolution_and_reuses_candidate(tmp_path, monkeypatch, kind):
    from auto_agents_2 import engine as engine_module
    from auto_agents_2.errors import PrototypeBrowserError
    from auto_agents_2.faults import HumanIntervention

    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    render, approve = engine_module.inspect_prototype, engine.question_handler

    async def failed(*args):
        raise PrototypeBrowserError("fixture browser observation details", [], failure_kind=kind)

    monkeypatch.setattr(engine_module, "inspect_prototype", failed)
    with pytest.raises(HumanIntervention) as stopped:
        await run(case)
    assert stopped.value.reason_code == "prototype_browser_observation_failed"
    before = engine.store.get(rid, "prototype/pending")
    retained = engine.store.get(rid, "prototype_browser_report")
    assert engine.artifacts.json(retained)["failure_kind"] == kind
    assert engine.store.get(rid, "replanning/pending") is None
    assert [stage for stage, _, _ in author.calls] == ["prototype"]

    async def confirm_retry(question):
        assert question["key"].startswith("prerequisite/")
        return "y"

    engine.question_handler = confirm_retry
    await engine._resume_environment_waits(rid)
    engine.question_handler = approve
    monkeypatch.setattr(engine_module, "inspect_prototype", render)
    await run(case)
    assert engine.store.get(rid, "prototype/pending")["candidate"] == before["candidate"]
    assert engine.store.get(rid, "recovery/prototype-browser-observation/" + retained["hash"]) == retained
    assert not engine.store.run(rid)["data"].get("replans")
    assert [stage for stage, _, _ in author.calls] == ["prototype", "review"]
    assert len(seen["browser"]) == len(seen["human"]) == 1


@pytest.mark.parametrize("boundary", ["acceptance", "handoff", "publication"])
async def test_restart_reuses_writer_browser_review_and_real_consent(tmp_path, monkeypatch, boundary):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    target, name = {"acceptance": (engine.workspaces, "accept_candidate"),
                    "handoff": (engine.workspaces, "handoff_candidate"),
                    "publication": (engine.store, "publish_candidate_stage")}[boundary]
    original = getattr(target, name)
    def crash(*args, **kwargs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(target, name, crash)
    with pytest.raises(asyncio.CancelledError):
        await run(case)
    assert engine.store.get(rid, "prototype") is None
    assert engine.store.get(rid, "prototype_approval") is None
    assert len(seen["human"]) == 1 and len(seen["browser"]) == 1 and len(author.calls) == 2
    monkeypatch.setattr(target, name, original)
    await run(case)
    assert len(seen["human"]) == 1 and len(seen["browser"]) == 1 and len(author.calls) == 2
    assert engine.store.get(rid, "prototype")["output_protocol"] == "workspace-files-v1"


@pytest.mark.parametrize("change", ["answer", "specification", "source", "checkout", "directory_mode"])
async def test_stale_approval_cannot_publish_prototype(tmp_path, monkeypatch, change):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, _, _ = case
    original = engine.store.publish_candidate_stage
    def drift(*args, **kwargs):
        if change == "answer":
            q = engine.store.request(rid, "clarify/late/0", "Changed product requirement", "fixture")
            engine.store.answer(q["id"], "Preserve a new requirement")
        elif change == "specification":
            spec = engine.store.get(rid, "clarify")
            engine.store.checkpoint(rid, "clarify", {**spec, "document": "Concurrent specification"})
        elif change == "source":
            pending = engine.store.get(rid, "prototype/pending")
            Path(pending["candidate"]["source"], "DESIGN.md").write_text("Concurrent source change")
        elif change == "checkout":
            (case[2] / "DESIGN.md").write_text("Concurrent checkout change")
        else:
            (case[2] / "design/prototypes").chmod(0o700)
        return original(*args, **kwargs)
    monkeypatch.setattr(engine.store, "publish_candidate_stage", drift)
    with pytest.raises(StateConflict):
        await run(case)
    assert engine.store.get(rid, "prototype") is None
    assert engine.store.get(rid, "prototype_approval") is None
    assert len(engine.store.submitted_answers(rid)) == (1 if change == "answer" else 0)


async def test_comparison_has_no_consent_acceptance_or_publication(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, _, seen = case
    await run(case, defer_human=True)
    pending = engine.store.get(rid, "prototype/pending")
    assert not seen["human"] and len(seen["browser"]) == 1
    assert engine.store.get(rid, "prototype") is None and engine.store.get(rid, "prototype_approval") is None
    assert not engine.authoring.candidates.record(CandidateRef.model_validate(pending["candidate"])).get("acceptance")


async def test_execute_stops_after_direct_prototype_without_design_or_plan(tmp_path, monkeypatch):
    from visual_design_fixtures import visual_brief

    from auto_agents_2.models import Coverage, DocumentResult, Requirement
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    spec = IntakeResult(summary="UI", document="Show the fixture", frontend=True,
        visual_brief=visual_brief(), requirements=[
            Requirement(id="R1", description="Show the fixture", acceptance=["Visible heading"])],
        coverage=[Coverage(requirement_id="R1", status="changed", rationale="New UI")])
    captured = engine.store.get(rid, "capture")
    engine.store.checkpoint(rid, "capture", {**captured, "hash": captured["artifact"]["hash"]})
    engine.store.checkpoints(rid, {"clarify": spec.model_dump(),
        "provider_research": DocumentResult(summary="Retained research", document="No external service").model_dump()})
    from auto_agents_2.prototype_contract import prototype_context
    from auto_agents_2.visual_design import UIDesign
    engine.store.checkpoints(rid, UIDesign(engine.store, engine.artifacts).brief_updates(
        rid, spec.model_dump(), prototype_context(engine, rid)["prototype_requirement_source"]))
    async def catalog(*args):
        return []
    async def forbidden(*args, **kwargs):
        raise AssertionError("Requested prototype boundary cannot invoke design or planning")
    monkeypatch.setattr("auto_agents_2.candidate_prototype.DesignCatalog.candidates", catalog)
    monkeypatch.setattr(engine, "_candidate_design", forbidden)
    monkeypatch.setattr(engine, "_candidate_plan", forbidden)
    # Exercise the same stage boundary the resume CLI uses.
    result = await engine._execute(rid, stop_after="prototype")
    assert result["status"] == "PAUSED" and result["stage"] == "prototype"
    assert result["data"]["pause_reason"] == "requested_stage_boundary"
    assert [row[0] for row in author.calls] == ["prototype", "review"] and len(seen["human"]) == 1
    assert engine.store.get(rid, "design") is None and engine.store.get(rid, "plan") is None


async def test_browser_failure_inherits_sealed_design_only_after_completed_replan(tmp_path, monkeypatch):
    from visual_design_fixtures import visual_brief

    from auto_agents_2.engine import Replan
    from auto_agents_2.errors import PrototypeBrowserError
    from auto_agents_2.prototype_contract import prototype_context
    from auto_agents_2.visual_design import UIDesign
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, spec, author, seen = case
    spec.visual_brief = visual_brief(update="required")
    spec.prototype_paths = ["design/prototypes/index.html", "DESIGN.md"]
    engine.store.checkpoint(rid, "clarify", spec.model_dump())
    engine.store.checkpoints(rid, UIDesign(engine.store, engine.artifacts).brief_updates(
        rid, spec.model_dump(), prototype_context(engine, rid)["prototype_requirement_source"]))
    original = engine._prototype_browser_report
    async def failed(*args, **kwargs):
        async def capture_failure(directory, output, actions):
            raise PrototypeBrowserError("Fixture browser observation failed", [], failure_kind="prototype_text_mismatch")
        with monkeypatch.context() as patch:
            patch.setattr("auto_agents_2.engine.inspect_prototype", capture_failure)
            return await original(*args, **kwargs)
    monkeypatch.setattr(engine, "_prototype_browser_report", failed)
    with pytest.raises(Replan, match="Fixture browser observation failed") as failure:
        await run(case)
    first = engine.store.get(rid, "prototype/pending")
    assert engine.artifacts.json(first["design_application"])["version"] == 2
    assert not (work / "DESIGN.md").exists() and not seen["human"]
    engine._controller_replan(rid, failure.value)
    await engine._resume_replan(rid)
    history = engine.store.get(rid, "recovery/gate-history/0")
    assert history["checkpoints"]["prototype/pending"] == first
    event = next(event for event in engine.store.events(rid) if event["kind"] == "replan.completed")
    assert event["data"]["diagnostic"] == "prototype_text_mismatch"
    assert "Fixture browser observation failed" not in str(event["data"])
    author.omit_design = True
    async def no_second_study(*args):
        pytest.fail("A browser-only correction should reuse the parent's frozen visual direction")
    monkeypatch.setattr("auto_agents_2.candidate_prototype.prepare_study", no_second_study)
    monkeypatch.setattr(engine, "_prototype_browser_report", original)
    await run(case)
    second = engine.store.get(rid, "prototype/pending")
    assert second["parent"] == first["candidate"] and second["candidate"] != first["candidate"]
    assert second["parent_design_application"] == first["design_application"]
    assert (work / "DESIGN.md").read_text() == "# Fixture UI"
    assert len(seen["human"]) == 1 and engine.store.run(rid)["data"]["replans"] == 1
    assert engine.store.get(rid, "recovery/gate-history/0") == history


async def test_browser_upgrade_rechecks_original_accepted_source_without_new_consent(tmp_path, monkeypatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, _, author, seen = case
    await run(case)
    pending = engine.store.get(rid, "prototype/pending")
    ref = CandidateRef.model_validate(pending["candidate"])
    before = engine.authoring.candidates.record(ref)
    human = engine.store.get(rid, "prototype_approval")["human"]
    version = engine.browser_check_version()
    monkeypatch.setattr(engine, "browser_check_version", lambda: str(version) + ":fixture-upgrade")
    receipt = await engine._ensure_prototype_approval(rid, work)
    assert receipt["human"] == human and len(seen["human"]) == 1
    assert seen["browser"] == [Path(ref.source) / "design/prototypes"] * 2
    assert [row[0] for row in author.calls] == ["prototype", "review", "review"]
    assert author.calls[-1][1] == Path(ref.source) and author.calls[-1][2] == "read_only"
    assert engine.authoring.candidates.record(ref) == before
    with pytest.raises(StateConflict, match="immutable"):
        engine.authoring.candidates.begin_derivation(ref, generator="fixture", version="1",
                                                     outputs=["DESIGN.md"], execution=True)


@pytest.mark.parametrize("missing", ["report", "screenshot", "checkpoint"])
async def test_design_reentry_requires_current_in_run_prototype_evidence(tmp_path, monkeypatch, missing):
    from auto_agents_2 import design_rejection, prototype_admission

    case = setup(tmp_path, monkeypatch)
    engine, rid, work, _, author, seen = case
    await run(case)
    assert prototype_admission.resolve(engine.store, engine.artifacts, rid) is None
    report = engine.store.get(rid, "prototype_browser_report")
    approval = engine.store.get(rid, "prototype_approval")
    assert design_rejection._prototype(engine, rid, work)["report"] == report
    if missing == "checkpoint":
        engine.store.invalidate(rid, ["prototype"])
        assert engine.store.get(rid, "prototype_approval") == approval
    else:
        ref = report if missing == "report" else approval["visuals"][0]["image_artifact"]
        (engine.artifacts.root / ref["hash"][:2] / ref["hash"]).unlink()
    with pytest.raises(prototype_admission.Blocked, match="browser (report|evidence)|original prototype checkpoint"):
        design_rejection._prototype(engine, rid, work)
    assert len(author.calls) == 2 and len(seen["browser"]) == 1 and len(seen["human"]) == 1


@pytest.mark.parametrize("damage", ["checkout", "candidate", "acceptance"])
async def test_accepted_source_drift_blocks_recapture_before_browser(tmp_path, monkeypatch, damage):
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, _, author, seen = case
    await run(case)
    pending = engine.store.get(rid, "prototype/pending")
    ref = CandidateRef.model_validate(pending["candidate"])
    if damage in {"checkout", "candidate"}:
        target = work if damage == "checkout" else Path(ref.source)
        (target / "DESIGN.md").write_text("Keep this later user edit")
    else:
        data = engine.authoring.candidates.record(ref)
        acceptance = engine.artifacts.json(data["acceptance"])
        acceptance["metadata"] = engine.artifacts.put({"summary": "EXAMPLE_OTHER"}, "accepted_candidate_metadata")
        data["acceptance"] = engine.artifacts.put(acceptance, "candidate_acceptance")
        engine.authoring.candidates._save(ref, data)
    monkeypatch.setattr(engine, "browser_check_version", lambda: "fixture-new-checker")
    with pytest.raises(StateConflict):
        await engine._ensure_prototype_approval(rid, work)
    assert len(seen["browser"]) == 1 and len(author.calls) == 2 and len(seen["human"]) == 1


async def test_recovery_recheck_keeps_permit_source_and_observes_original_candidate(tmp_path, monkeypatch):
    from auto_agents_2.prototype_recheck import recheck_prototype
    from auto_agents_2.recovery import FailureRecord
    from auto_agents_2.util import digest
    from auto_agents_2.workspace import tree_hash
    case = setup(tmp_path, monkeypatch)
    engine, rid, work, _, author, seen = case
    await run(case)
    ref = CandidateRef.model_validate(engine.store.get(rid, "prototype/pending")["candidate"])
    permit_key = "recovery/permits/EXAMPLE_CONTROLLED_PROTOTYPE_RECHECK"
    permit = {"prototype_binding": engine.approvals.recheck_binding(rid, work),
              "source_hash": tree_hash(work), "plan_hash": digest(engine.store.get(rid, "plan"))}
    engine.store.checkpoint(rid, permit_key, permit)
    failure = FailureRecord.create(kind="review", component="prototype_verification", origin_id="fixture",
                                   step="prototype_recheck", obligations=["Retain the approved UI"])
    assert await recheck_prototype(engine, rid, work, permit_key, failure) is None
    assert seen["browser"] == [Path(ref.source) / "design/prototypes"] * 2
    assert len(seen["human"]) == 1 and author.calls[-1][1] == Path(ref.source)
    assert engine.store.get(rid, permit_key) == permit
    calls = len(author.calls)
    assert await recheck_prototype(engine, rid, work, permit_key, failure) is None
    assert len(author.calls) == calls and len(seen["browser"]) == 2


@pytest.mark.parametrize("mismatch", [False, True])
async def test_completed_browser_report_reconciles_only_its_exact_candidate(tmp_path, monkeypatch, mismatch):
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    checkpoint = engine.store.checkpoint
    def interrupt(run_id, key, value):
        if key == "prototype/pending" and value.get("report"):
            raise asyncio.CancelledError()
        return checkpoint(run_id, key, value)
    monkeypatch.setattr(engine.store, "checkpoint", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await run(case)
    assert len(author.calls) == 1 and len(seen["browser"]) == 1 and not seen["human"]
    pending = engine.store.get(rid, "prototype/pending")
    report_ref = engine.store.get(rid, "prototype_browser_report")
    report = engine.artifacts.json(report_ref)
    assert report["candidate"] == pending["candidate"] and pending["browser_started"] and "report" not in pending
    monkeypatch.setattr(engine.store, "checkpoint", checkpoint)
    if mismatch:
        report["candidate"] = {**report["candidate"], "id": "candidate_unrelated"}
        engine.store.checkpoint(rid, "prototype_browser_report", engine.artifacts.put(report, "prototype-browser"))
        with pytest.raises(StateConflict, match="exact receipt"):
            await run(case)
        assert len(author.calls) == 1 and not seen["human"] and engine.store.get(rid, "prototype") is None
    else:
        await run(case)
        assert engine.store.get(rid, "prototype/pending")["report"] == report_ref
        assert len(author.calls) == 2 and len(seen["human"]) == 1
    assert len(seen["browser"]) == 1


@pytest.mark.parametrize("own_answer", [False, True])
async def test_waiting_prototype_admits_only_its_exact_product_answer(tmp_path, monkeypatch, own_answer):
    from auto_agents_2.util import digest
    case = setup(tmp_path, monkeypatch)
    engine, rid, _, _, author, seen = case
    author.questions = ["Which exact label should be shown?"]
    approve = engine.question_handler
    async def pause(question):
        assert question["key"] == "prototype-clarification/0"
        raise asyncio.CancelledError()
    engine.question_handler = pause
    with pytest.raises(asyncio.CancelledError):
        await run(case)
    question = engine.store.pending(rid)[0]
    if own_answer:
        engine.store.answer(question["id"], "Keep Fixture", question["artifact_hash"])
    else:
        other = engine.store.request(rid, "clarify/late/0", "New requirement", "unrelated-input")
        engine.store.answer(other["id"], "Preserve this new requirement")
    author.questions = []
    engine.question_handler = approve
    if own_answer:
        await run(case)
        pending = engine.store.get(rid, "prototype/pending")
        assert pending["spec"]["generation"] == 2
        assert pending["spec"]["contracts"]["authority"] == digest(pending["authority_sources"])
        assert engine.store.question(question["id"])["answer"] == "Keep Fixture"
        assert [row[0] for row in author.calls] == ["prototype", "prototype", "review"]
    else:
        with pytest.raises(StateConflict, match="Unrelated submitted answers"):
            await run(case)
        assert engine.store.question(question["id"])["answer"] is None
        assert len(author.calls) == 1 and not seen["browser"] and not seen["human"]
