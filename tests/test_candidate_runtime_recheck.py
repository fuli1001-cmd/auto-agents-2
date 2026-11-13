"""Published runtime inspection keeps exact authority and never creates an author."""
import asyncio
import sys
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import source_identity_scope
from auto_agents_2.delivery import RuntimeVerificationError
from auto_agents_2.recovery import Diagnosis
from auto_agents_2.workspace import tree_hash


class RecheckAgent(CodingAgent):
    async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
        if context.get("review_kind") == "recovery_diagnosis":
            self.calls.append((stage, fresh))
            return Diagnosis(action="recheck", reason="Controlled transient runtime failure requires one inspection",
                             evidence_refs=context["failure"]["evidence_refs"])
        assert not operation.startswith("delivery-repair/"), "recheck must never become a new author"
        return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)


@pytest.mark.parametrize("damage", [None, "source", "permit", "reservation", "environment", "answers", "budget"])
async def test_published_runtime_recheck_gets_exact_normal_permit_before_any_inspection(tmp_path, monkeypatch, damage):
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, RecheckAgent())
    runtime = workflow.delivery.runtime
    runtime_calls = []
    async def failed(*args):
        runtime_calls.append(True)
        if len(runtime_calls) == 1:
            raise RuntimeVerificationError([{"failure": "controlled transient runtime observation"}])
        return await runtime(*args)
    monkeypatch.setattr(workflow.delivery, "runtime", failed)
    decide = workflow.recovery.delivery_decision
    observed = []
    async def stop(run, work, feedback, scopes, **kwargs):
        action = await decide(run, work, feedback, scopes, **kwargs)
        assert action == "recheck"
        key = workflow.store.get(run, "recovery/delivery-recheck-active")
        reservation = workflow.store.get(run, key)
        permit = workflow.recovery_policy.validate_consumption(run, reservation["permit"], expected={"recheck"})
        assert permit and permit["phase"] == "started" and permit["owner"] == "delivery"
        journal = workflow.store.get(run, "delivery/journal")
        from auto_agents_2.candidate_workspace import CandidateRef
        ref = CandidateRef.model_validate(journal["candidate_binding"]["candidate"])
        data = workflow.authoring.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            assert reservation["source_hash"] == permit["source_hash"] == tree_hash(Path(ref.source))
        assert reservation["workspace"] == str(work) == ref.source
        assert journal["runtime_budget_used"] == 1
        assert workflow.store.get(run, "rounds/delivery") is None
        observed.append(reservation)
        raise asyncio.CancelledError("bounded permit checkpoint before recheck execution")
    monkeypatch.setattr(workflow.recovery, "delivery_decision", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(requirements_text="Add two numbers")
    assert len(observed) == 1 and runtime_calls == [True]
    assert [stage for stage, _ in workflow.agent.calls].count("implement") == 1
    assert workflow.store.current()["status"] == "PAUSED"

    if damage is not None:
        from auto_agents_2.errors import AA2Error
        from auto_agents_2.util import digest
        run = workflow.store.current()["id"]
        journal = workflow.store.get(run, "delivery/journal")
        ref = journal["candidate_binding"]["candidate"]
        reservation_key = workflow.store.get(run, "recovery/delivery-recheck-active")
        reservation = workflow.store.get(run, reservation_key)
        if damage == "source":
            Path(ref["source"], "calc.py").write_text("preserve concurrent candidate edit\n")
        elif damage == "permit":
            permit = workflow.store.get(run, reservation["permit"])
            workflow.store.checkpoint(run, reservation["permit"], {**permit, "source_hash": "unrelated"})
        elif damage == "reservation":
            workflow.store.checkpoint(run, reservation_key, {**reservation, "workspace": "/EXAMPLE_UNRELATED_SOURCE"})
        elif damage == "environment":
            key = "candidate-environment/" + ref["id"]
            workflow.store.checkpoint(run, key, {**workflow.store.get(run, key), "status": "started"})
        elif damage == "answers":
            question = workflow.store.request(run, "clarify/runtime-drift/0", "New fixture requirement?", digest("fixture drift"))
            workflow.store.answer(question["id"], "Preserve an additional explicit requirement", question["artifact_hash"])
            assert workflow.store.submitted_answers(run)
        else:
            journal = {**journal, "runtime_budget_used": workflow.config.load().delivery.max_runtime_retries + 1}
            workflow.store.checkpoint(run, "delivery/journal", journal)
        counts = workflow.store.get(run, "rounds/T1")
        async def forbidden(*args, **kwargs):
            pytest.fail("changed inspection binding executed commands or invoked a provider")
        monkeypatch.setattr(workflow.recovery, "delivery_decision", decide)
        monkeypatch.setattr(workflow.verifier, "_check", forbidden)
        monkeypatch.setattr(workflow.agent, "invoke", forbidden)
        with pytest.raises(AA2Error):
            await workflow._execute(run)
        assert workflow.store.get(run, "rounds/T1") == counts
        assert workflow.store.get(run, "rounds/delivery") is None and runtime_calls == [True]
        assert workflow.store.get(run, "delivery/journal")["runtime_budget_used"] == journal["runtime_budget_used"]
        if damage == "source":
            assert Path(ref["source"], "calc.py").read_text() == "preserve concurrent candidate edit\n"


async def test_completed_browser_refusal_closes_inspection_without_repeating_browser_or_author(tmp_path, monkeypatch):
    from browser_fixtures import prototype_rows
    from visual_design_fixtures import URL, acquired_source, visual_brief

    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.errors import AA2Error, PrototypeBrowserError
    from auto_agents_2.models import (
        Change,
        Command,
        DesignSelection,
        DocumentResult,
        PreviewSpec,
        SourceEvidence,
    )
    class FrontendRecheck(RecheckAgent):
        async def _respond(self, stage, context, schema, work, run, operation, fresh=False):
            if stage == "prototype":
                self.calls.append((stage, fresh))
                return DocumentResult(summary="prototype", document="Static counter",
                    sources=[SourceEvidence(url=URL, claim="style")],
                    design_selection=[DesignSelection(url=URL, rationale="Simple counter", adaptations=["Keep clear controls"])],
                    files=[Change(path="design/prototypes/index.html", content="<h1>Counter</h1>"),
                           Change(path="DESIGN.md", content="Simple monochrome counter")])
            result = await super()._respond(stage, context, schema, work, run, operation, fresh)
            if stage == "clarify":
                result.frontend = True
                result.visual_brief = visual_brief(update="required")
            if stage == "plan":
                result.preview = PreviewSpec(command=Command(argv=[sys.executable, "-m", "http.server", "{port}"]))
            return result
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, FrontendRecheck())
    rendered, reviewed_browser, questions, runtime = [], [], [], []
    async def catalogue(*args):
        return [{"url": URL, "revision": "a" * 40}]
    async def sources(service, items):
        return [acquired_source(workflow.artifacts, body="Simple monochrome counter") for _ in items]
    async def prototype(directory, output, actions):
        rendered.append(str(directory))
        return prototype_rows(directory, actions, workflow.artifacts)
    async def application(preview, work, output, *args):
        binding = current_execution()
        assert binding is not None and work == Path(binding.candidate.source)
        rows = prototype_rows(work / "design/prototypes", preview.actions, workflow.artifacts)
        reviewed_browser.append(str(output))
        if len(reviewed_browser) == 2:
            raise PrototypeBrowserError("Controlled completed recheck browser refusal", rows)
        return rows
    async def ensure(*args):
        return None
    async def answer(question):
        assert question["key"] == "prototype-approval" and rendered
        questions.append(question["id"])
        return "1"  # Explicit fixture human response; never product auto-approval.
    async def failed_runtime(*args):
        runtime.append(True)
        raise RuntimeVerificationError([{"failure": "controlled published UI runtime failure"}])
    async def preserve_boundary(run, boundary):
        raise boundary
    monkeypatch.setattr("auto_agents_2.engine.DesignCatalog.candidates", catalogue)
    monkeypatch.setattr("auto_agents_2.engine.ResearchService.verify", sources)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", prototype)
    monkeypatch.setattr("auto_agents_2.engine.inspect_application", application)
    monkeypatch.setattr(workflow, "_ensure_browser", ensure)
    monkeypatch.setattr(workflow, "_wait_prerequisite", preserve_boundary)
    monkeypatch.setattr(workflow.delivery, "runtime", failed_runtime)
    workflow.question_handler = answer
    with pytest.raises(AA2Error):
        await workflow.start(requirements_text="Addition with a frontend")
    run = workflow.store.current()["id"]
    with workflow.store.connect() as db:
        records = workflow.store.checkpoint_rows_db(db, run, prefix="candidate/delivery-runtime/")
    key, record = next((key, row) for key, row in records if key.endswith("/recheck"))
    assert record["phase"] == "failed" and record["browser_error"]
    assert record["outcome"]["failure"]["step"] == "runtime_recheck_browser"
    assert len(reviewed_browser) == 2 and reviewed_browser[0] != reviewed_browser[1]
    assert len(questions) == 1 and runtime == [True]
    calls = list(workflow.agent.calls)
    with pytest.raises(AA2Error):
        await workflow.start(run_id=run)
    assert workflow.agent.calls == calls and len(reviewed_browser) == 2
    assert workflow.store.get(run, key) == record and workflow.store.get(run, "rounds/delivery") is None


@pytest.mark.parametrize("boundary", ["normal", "after_checks", "after_review", "after_completion"])
async def test_runtime_recheck_runs_once_on_original_candidate_and_finishes_without_author(tmp_path, monkeypatch, boundary):
    from auto_agents_2.workspace import git
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, RecheckAgent())
    runtime = workflow.delivery.runtime
    runtime_calls, rechecks, reviews, executed = [], [], [], []
    original_candidate = []
    async def failed(run, journal, environment):
        runtime_calls.append(journal["runtime_attempt_id"])
        if len(runtime_calls) == 1:
            original_candidate.append(journal["candidate_binding"])
            raise RuntimeVerificationError([{"failure": "controlled transient runtime observation"}])
        return await runtime(run, journal, environment)
    monkeypatch.setattr(workflow.delivery, "runtime", failed)
    checks = workflow._checks
    async def same_checks(run, commands, work, environment, *args, **kwargs):
        if str(kwargs.get("operation", "")).endswith("/recheck"):
            assert str(work) == original_candidate[0]["candidate"]["source"]
            rechecks.append(str(work))
        return await checks(run, commands, work, environment, *args, **kwargs)
    monkeypatch.setattr(workflow, "_checks", same_checks)
    run_one = workflow.verifier._check
    async def count_execution(*args, **kwargs):
        run = workflow.store.current()["id"]
        if workflow.store.get(run, "recovery/delivery-recheck-active"):
            executed.append(True)
        return await run_one(*args, **kwargs)
    monkeypatch.setattr(workflow.verifier, "_check", count_execution)
    invoke = workflow.agent.invoke
    async def same_review(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if operation.endswith("/recheck/review"):
            assert stage == "verify" and fresh and access.mode == "read_only"
            assert access.candidate.model_dump() == original_candidate[0]["candidate"]
            assert str(work) == access.candidate.source
            reviews.append(str(work))
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)
    monkeypatch.setattr(workflow.agent, "invoke", same_review)
    if boundary != "normal":
        from auto_agents_2 import candidate_runtime_recheck
        from auto_agents_2.review_evidence import ReviewEvidence
        if boundary == "after_checks":
            original = candidate_runtime_recheck._save
            def interrupt(service, run, key, before, after, journal, **kwargs):
                if "checks" in after and before and "checks" not in before:
                    raise asyncio.CancelledError("after completed checker before consumer receipt")
                return original(service, run, key, before, after, journal, **kwargs)
            target, name = candidate_runtime_recheck, "_save"
        else:
            original = ReviewEvidence.complete
            def interrupt(self, run, key, checks, **kwargs):
                if any(name.endswith("/recheck") and row.get("phase") == "completed"
                       for name, row in kwargs.get("updates", {}).items() if isinstance(row, dict)):
                    if boundary == "after_completion":
                        original(self, run, key, checks, **kwargs)
                    raise asyncio.CancelledError("runtime inspection consumer interruption")
                return original(self, run, key, checks, **kwargs)
            target, name = ReviewEvidence, "complete"
        with monkeypatch.context() as patch:
            patch.setattr(target, name, interrupt)
            with pytest.raises(asyncio.CancelledError):
                await workflow.start(requirements_text="Add two numbers")
        before_executed = len(executed)
        assert before_executed > 0
        result = await workflow.start(run_id=workflow.store.current()["id"])
        assert len(executed) == before_executed
    else:
        result = await workflow.start(requirements_text="Add two numbers")
    assert result["status"] == "SUCCEEDED"
    run = result["id"]
    assert len(rechecks) == (2 if boundary == "after_checks" else 1)
    assert len(reviews) == 1 and len(set(runtime_calls)) == 2 and executed
    assert workflow.store.get(run, "rounds/delivery") is None
    assert [stage for stage, _ in workflow.agent.calls].count("implement") == 1
    assert [stage for stage, _ in workflow.agent.calls].count("readme") == 1
    assert workflow.store.get(run, "verify/candidate") == original_candidate[0]
    assert git(project, "rev-parse", "HEAD") == original_candidate[0]["commit"]
    assert workflow.store.get(run, "delivery/journal")["runtime_budget_used"] == 2
    with workflow.store.connect() as db:
        rows = workflow.store.checkpoint_rows_db(db, run, prefix="recovery/delivery-rechecks/")
    reservation, = [row for _, row in rows]
    assert reservation["phase"] == "completed"
    assert workflow.store.get(run, reservation["permit"])["phase"] == "completed"
    assert not list((workflow.store.root / "processes").glob("*.json"))


@pytest.mark.parametrize("failure", ["checks", "review"])
@pytest.mark.parametrize("interrupted", [False, True])
async def test_failed_runtime_inspection_is_atomic_terminal_and_never_replayed(tmp_path, monkeypatch, failure, interrupted):
    from authority_review_fixtures import authority_review

    from auto_agents_2.errors import AA2Error
    from auto_agents_2.models import Command
    from auto_agents_2.review_evidence import ReviewEvidence
    class RefusingAgent(RecheckAgent):
        async def _respond(self, stage, context, schema, work, run, operation, fresh=False):
            result = await super()._respond(stage, context, schema, work, run, operation, fresh)
            if stage == "plan":
                probe = Command(argv=[sys.executable, "-c", "import os,sys; sys.exit(7 if os.environ.get('AA2_FIXTURE_RECHECK_FAIL') == 'yes' else 0)"])
                return result.model_copy(update={"final_checks": [*result.final_checks, probe]})
            if failure == "review" and operation.endswith("/recheck/review"):
                return authority_review(context, approved=False, summary="Independent fixture rejects this inspected candidate")
            return result
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, RefusingAgent())
    runtime_calls = []
    async def failed_runtime(*args):
        runtime_calls.append(True)
        assert len(runtime_calls) == 1, "a rejected inspection cannot authorize another runtime attempt"
        if failure == "checks":
            monkeypatch.setenv("AA2_FIXTURE_RECHECK_FAIL", "yes")
        raise RuntimeVerificationError([{"failure": "controlled initial runtime observation"}])
    monkeypatch.setattr(workflow.delivery, "runtime", failed_runtime)
    async def preserve_boundary(run, boundary):
        raise boundary
    monkeypatch.setattr(workflow, "_wait_prerequisite", preserve_boundary)
    complete = ReviewEvidence.complete
    def cut(self, run, key, checks, **kwargs):
        result = complete(self, run, key, checks, **kwargs)
        if any(name.endswith("/recheck") and row.get("phase") in {"failed", "rejected"}
               for name, row in kwargs.get("updates", {}).items() if isinstance(row, dict)):
            raise asyncio.CancelledError("after durable rejected inspection before caller observes it")
        return result
    with monkeypatch.context() as patch:
        if interrupted:
            patch.setattr(ReviewEvidence, "complete", cut)
        with pytest.raises(asyncio.CancelledError if interrupted else AA2Error):
            await workflow.start(requirements_text="Add two numbers")
    run = workflow.store.current()["id"]
    with workflow.store.connect() as db:
        rows = workflow.store.checkpoint_rows_db(db, run, prefix="candidate/delivery-runtime/")
    key, record = next((key, row) for key, row in rows if key.endswith("/recheck"))
    assert record["phase"] == ("failed" if failure == "checks" else "rejected")
    assert record["outcome"]["failure"]["component"] == "delivery"
    assert record["outcome"]["failure"]["evidence_refs"] == [key]
    if failure == "checks":
        assert any(row["process_exit_code"] == 7 and row["exit_code"] != 0 for row in record["checks"])
        assert "review" not in record
    else:
        assert not record["review"]["approved"] and all(row["exit_code"] == 0 for row in record["checks"])
    permit = workflow.store.get(run, record["permit"])
    reservation = workflow.store.get(run, record["reservation_key"])
    cycle = workflow.store.get(run, "recovery/cycles/" + permit["cycle_id"])
    assert permit["phase"] == reservation["phase"] == cycle["phase"] == "completed"
    assert permit["outcome"] == reservation["outcome"] == cycle["outcomes"] == record["outcome"]
    assert workflow.store.get(run, "recovery/delivery-recheck-active") is None
    calls, task_rounds = list(workflow.agent.calls), workflow.store.get(run, "rounds/T1")
    async def forbidden(*args, **kwargs):
        pytest.fail("terminal rejection repeated commands or review")
    monkeypatch.setattr(workflow.verifier, "_check", forbidden)
    monkeypatch.setattr(workflow.agent, "invoke", forbidden)
    with pytest.raises(AA2Error):
        await workflow.start(run_id=run)
    assert workflow.agent.calls == calls and workflow.store.get(run, "rounds/T1") == task_rounds
    assert workflow.store.get(run, key) == record
    assert workflow.store.get(run, "rounds/delivery") is None and runtime_calls == [True]
    assert workflow.store.get(run, "delivery/journal")["runtime_budget_used"] == 1
    assert workflow.store.current()["status"] == "PAUSED"
