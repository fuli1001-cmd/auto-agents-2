"""Final document questions preserve their actual draft and exact submitted answer."""
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.models import Change, DocumentResult
from auto_agents_2.sandbox import SandboxRunner


async def test_readme_answer_continues_from_actual_draft_without_replanning_tasks(tmp_path, monkeypatch):
    authors, reviews, checks, questions = [], [], [], []
    class Agent(CodingAgent):
        async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
            if stage == "readme":
                authors.append(str(work))
                if len(authors) == 1:
                    return DocumentResult(summary="Partial guide", document="Guide question",
                        files=[Change(path="README.md", content="# Guide\nUNIQUE_RETAINED_DRAFT\n")],
                        questions=["Which verification command should this guide show?"])
                assert len(authors) == 2 and "UNIQUE_RETAINED_DRAFT" in (work / "README.md").read_text()
                assert context["readme_answers"] == [{"question": "Which verification command should this guide show?",
                                                      "answer": "python -m pytest -q tests"}]
                return DocumentResult(summary="Completed guide", document="Complete guide",
                    files=[Change(path="README.md", content=(work / "README.md").read_text() + "Run python -m pytest -q tests.\n")])
            if stage == "verify":
                reviews.append(str(work))
            return await super()._respond(stage, context, schema, work, rid, operation, fresh)
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, Agent())
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    async def answer(question):
        questions.append(question)
        assert question["key"].startswith("readme/")
        return "python -m pytest -q tests"
    workflow.question_handler = answer
    check = workflow._checks
    async def observed(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["stage"] == "readme":
            checks.append(binding.candidate.source)
        return await check(*args, **kwargs)
    monkeypatch.setattr(workflow, "_checks", observed)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("New author used JSON apply"))
    result = await workflow.start(requirements_text="Add two numbers and document verification.")
    rid = result["id"]
    assert result["status"] == "SUCCEEDED" and len(questions) == 1
    assert len(authors) == 2 and authors[0] != authors[1] and reviews == [authors[1]]
    assert checks and set(checks) == {authors[1]}
    assert Path(authors[0], "README.md").read_text() == "# Guide\nUNIQUE_RETAINED_DRAFT\n"
    pending = workflow.store.get(rid, "candidate/readme")
    child = workflow.authoring.candidates.record(CandidateRef.model_validate(pending["candidate"]))
    assert child["parent"]["source"] == authors[0]
    assert workflow.store.get(rid, "rounds/T1")["round"] == 1
    assert workflow.store.run(rid)["data"].get("replans", 0) == 0


@pytest.mark.parametrize("boundary", ["answered", "reserved", "late_answer", "forged_answer"])
async def test_readme_question_handoff_reconciles_or_rejects_exact_answer_drift(tmp_path, monkeypatch, boundary):
    import asyncio

    import test_workflow

    from auto_agents_2.errors import AA2Error
    from auto_agents_2.review_evidence import ReviewEvidence
    create = engine
    state = {}
    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        state["workflow"] = workflow
        put = workflow.store._put
        def saved(db, rid, key, value):
            result = put(db, rid, key, value)
            if (key == "candidate/readme" and isinstance(value, dict) and not state.get("interrupted")
                    and (boundary in {"answered", "forged_answer"} and value.get("phase") == "answered"
                         or boundary == "reserved" and value.get("parent") and value.get("phase") == "reserved")):
                state["interrupt_after_commit"] = True
            return result
        # Interrupt after the real transaction, not at an unmapped checkpoint hook.
        from auto_agents_2 import candidate_final_questions
        publish = candidate_final_questions.publish
        def published(*items, **options):
            result = publish(*items, **options)
            if state.pop("interrupt_after_commit", False) and not state.get("interrupted"):
                state["interrupted"] = True
                raise asyncio.CancelledError("Controlled answer continuation publication interruption")
            return result
        monkeypatch.setattr(workflow.store, "_put", saved)
        monkeypatch.setattr(candidate_final_questions, "publish", published)
        return workflow
    monkeypatch.setattr(test_workflow, "engine", configured)
    monkeypatch.setitem(globals(), "engine", configured)
    complete = ReviewEvidence.complete
    def changed_answer(self, rid, key, rows, **options):
        if boundary == "late_answer" and options.get("question_guards"):
            original = options["question_guards"][0]
            self.store.supersede_questions(rid, original["key"], include_answered=True)
            state["interrupted"] = True
            state["original_question"] = original
        return complete(self, rid, key, rows, **options)
    monkeypatch.setattr(ReviewEvidence, "complete", changed_answer)
    with pytest.raises(AA2Error if boundary == "late_answer" else asyncio.CancelledError):
        await test_readme_answer_continues_from_actual_draft_without_replanning_tasks(tmp_path, monkeypatch)
    assert state.get("interrupted")
    workflow = state["workflow"]
    rid = workflow.store.current()["id"]
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
    assert workflow.store.get(rid, "rounds/T1")["round"] == 1
    if boundary == "late_answer":
        assert workflow.store.question(state["original_question"]["id"])["superseded"]
        return
    if boundary == "forged_answer":
        pending = workflow.store.get(rid, "candidate/readme")
        pending["answers"][0]["answer"] = "UNSUBMITTED_FIXTURE_ANSWER"
        workflow.store.checkpoint(rid, "candidate/readme", pending)
        before = list(workflow.agent.calls)
        with pytest.raises(AA2Error):
            await workflow.start(run_id=rid)
        assert workflow.agent.calls == before and workflow.store.get(rid, "author-sequence/readme") is None
        assert workflow.store.get(rid, "candidate/readme") == pending
        return
    result = await workflow.start(run_id=rid)
    assert result["status"] == "SUCCEEDED"
    assert workflow.store.get(rid, "author-sequence/readme") == 2
    assert workflow.store.run(rid)["data"].get("replans", 0) == 0
