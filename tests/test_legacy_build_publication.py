import pytest
from test_build_contracts import blocked_workflow

from auto_agents_2.errors import AA2Error


@pytest.mark.parametrize("failing", [False, True])
@pytest.mark.parametrize("damage", ["plan", "authority", "answer", "question", "budget", "invocation"])
async def test_build_refresh_publication_preserves_concurrent_upstream_and_question(tmp_path, monkeypatch, failing, damage):
    workflow, rid, plan, _, _, pending = await blocked_workflow(tmp_path, failing=failing)
    key = "develop/task/T004"
    original = workflow.store.get(rid, key)
    rounds = workflow.store.get(rid, "rounds/T004")
    method = "observe_task_replan" if failing else "recover_task_replan"
    publish = getattr(workflow.store, method)
    changed = []
    def before_publication(*args, **kwargs):
        assert not changed
        changed.append(True)
        if damage == "plan":
            workflow.store.checkpoint(rid, "plan", {**plan.model_dump(), "summary": "concurrent plan"})
        elif damage == "authority":
            workflow.store.checkpoint(rid, "clarify", {"summary": "concurrent specification"})
        elif damage == "answer":
            row = workflow.store.request(rid, "clarify/new/0", "New requirement", "answer-version")
            workflow.store.answer(row["id"], "preserve concurrent answer")
        elif damage == "question":
            row = workflow.store.decision_questions(rid, [f"replan-stalled/{pending['evaluation']}"])[0]
            workflow.store.answer(row["id"], "n")
        elif damage == "budget":
            workflow.store.checkpoint(rid, "rounds/T004", {**rounds, "round": rounds["round"] + 1})
        else:
            invocation = workflow.store.get(rid, "invocation/" + key)
            workflow.store.checkpoint(rid, "invocation/" + key, {**invocation, "identity": "concurrent-operation"})
        return publish(*args, **kwargs)
    monkeypatch.setattr(workflow.store, method, before_publication)
    with pytest.raises(AA2Error):
        await workflow._refresh_legacy_build_checks(rid)
    assert changed and not workflow.agent.calls
    assert workflow.store.get(rid, "replanning/pending") == pending
    assert workflow.store.get(rid, key) == original
    observed = workflow.store.get(rid, "candidate/build-recovery/T004/p0")
    assert observed["checks"] and not observed.get("recovered")
    assert workflow.store.get(rid, "rounds/T004") == ({**rounds, "round": rounds["round"] + 1} if damage == "budget" else rounds)
    questions = workflow.store.decision_questions(rid, [f"replan-stalled/{pending['evaluation']}"])
    assert len(questions) == 1 and questions[0]["answer"] == ("n" if damage == "question" else None)
    if damage == "answer":
        assert workflow.store.submitted_answers(rid)


@pytest.mark.parametrize("answer", ["y", "n"])
async def test_already_answered_old_replan_stays_with_its_owner(tmp_path, monkeypatch, answer):
    workflow, rid, _, _, _, pending = await blocked_workflow(tmp_path)
    row = workflow.store.decision_questions(rid, [f"replan-stalled/{pending['evaluation']}"])[0]
    workflow.store.answer(row["id"], answer)
    original = workflow.store.get(rid, "develop/task/T004")
    def no_execution(*args, **kwargs):
        raise AssertionError("An answered old request cannot be consumed by automatic prerequisite refresh")
    monkeypatch.setattr(workflow, "_environment", no_execution)
    monkeypatch.setattr(workflow, "_run_checks", no_execution)
    assert not await workflow._refresh_legacy_build_checks(rid)
    assert workflow.store.get(rid, "develop/task/T004") == original
    assert workflow.store.get(rid, "replanning/pending") == pending
    assert workflow.store.decision_questions(rid, [row["key"]])[0]["answer"] == answer
