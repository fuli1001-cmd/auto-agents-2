"""Architecture drift returns to design and plan before fresh final acceptance."""
import copy
from pathlib import Path

import pytest
from test_decisions import ApprovingAgent
from test_delivery import commit, fixture
from test_workflow import engine

from auto_agents_2.util import digest
from auto_agents_2.workspace import git, tree_hash

ARCHITECTURE = "docs/aa2/design-integration.md"
ORIGINAL = "# Addition integration\nKeep the public add(a, b) interface.\n"
INCOMING = ORIGINAL + "Keep this concurrent integration note when delivering.\n"


class ArchitectureAdvancingAgent(ApprovingAgent):
    def __init__(self, project, stale, *, owner_continuation=False):
        super().__init__()
        self.project = project
        self.stale = stale
        self.original_review = None
        self.original_context = None
        self.reintegrated_contexts = []
        self.incoming_commit = None
        self.owner_continuation = owner_continuation
        self.owner_stages = []

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access=None):
        from auto_agents_2.plan_proposals import DesignPlanMetadata
        if self.owner_continuation and schema is DesignPlanMetadata:
            assert stage == "plan" and access.mode == "candidate_write" and access.lease
            assert access.candidate.source == str(work) and (work / "docs/aa2/plan.md").is_file()
            transition = context["delivery_design_transition"]
            self.owner_stages.append("plan-author")
            writer = self.direct_engine.authoring.candidates.record(access.candidate)["writer"]
            self.direct_engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-architecture-plan-author", "lease": access.lease})
            # The real candidate already contains the complete unchanged plan.
            # Submit metadata through its actual lease, without a JSON patch.
            return DesignPlanMetadata(proposal_version=1, base_plan_hash=transition["plan_hash"],
                base_revision=transition["base_revision"], failure_ids=[context["failure"]["id"]],
                reason="Retain the addition task after reviewing the compatible architecture note",
                evidence_update={"mode": "amend", "base_contract_hash": context["plan_proposal_base"]["evidence_hash"], "changes": []},
                design_impact={"input_hash": transition["binding"], **{name: [
                    {**row, "disposition": "retain", "reason": "The complete task/obligation and method remain unchanged"}
                    for row in transition[name]] for name in ("tasks", "globals")}})
        return await super().invoke(stage, context, schema, work, rid, operation, fresh, access=access)

    async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
        if self.owner_continuation:
            from authority_review_fixtures import authority_review
            from evidence_test_fixtures import evidence_review

            from auto_agents_2.delivery_design_reentry import DesignReassessmentReview, DesignSubmission
            from auto_agents_2.plan_proposals import DesignPlanReview
            if schema is DesignSubmission:
                self.owner_stages.append("design-submission")
                return DesignSubmission(input_hash=context["input_hash"], disposition="submit_existing",
                    summary="Submit the complete current documents, preserving the addition interface")
            if isinstance(schema, type) and issubclass(schema, DesignReassessmentReview):
                self.owner_stages.append("design-review")
                transition = context["delivery_design_transition"]
                def quote(row, side):
                    document = row[side]
                    return self.direct_engine.artifacts.bytes(document["document"]["object"]).decode() if document else ""
                base = authority_review(context, summary="The added note preserves the complete interface commitment")
                return schema.model_validate({**base.model_dump(), "transition": {
                    "input_hash": transition["input_hash"], "changes": [
                        {"change_id": row["id"], "status": "preserved", "previous_quote": quote(row, "before"),
                         "current_quote": quote(row, "after"), "reason": "The same add(a,b) method and obligations remain"}
                        for row in transition["changes"]], "previous_choices": [],
                    "all_commitments_reviewed": True, "plan_obligations": []}})
            if isinstance(schema, type) and issubclass(schema, DesignPlanReview):
                self.owner_stages.append("plan-review")
                assert context["design_review"]["status"] == "approved"
                assert context["plan"]["tasks"] == context["previous_plan"]["tasks"]
                transition = context["delivery_design_transition"]
                base = evidence_review(context)
                return schema.model_validate({**base.model_dump(), "design_impact": {
                    "input_hash": transition["binding"], **{name: [
                        {**row, "disposition": "retain", "reason": "Independently inspected unchanged full task/obligation"}
                        for row in transition[name]] for name in ("tasks", "globals")}},
                    "proposed_impact_hash": context["proposed_design_impact_hash"]})
        owner_final = (self.owner_continuation and operation.startswith("delivery/design-reentry/")
                       and operation.endswith(("/final-review", "/final-review/response-retry/1")))
        if operation.startswith("reintegration-review/") or owner_final:
            assert fresh
            assert (work / ARCHITECTURE).read_text() == INCOMING
            self.reintegrated_contexts.append(copy.deepcopy(context))
            basis = context["controller_review_basis"]
            old_basis = self.original_context["controller_review_basis"]
            assert basis["source_hash"] == tree_hash(work) != old_basis["source_hash"]
            assert basis["hash"] != old_basis["hash"]
            assert basis["candidate_hash"] != old_basis["candidate_hash"]
            design = context["design_review"]
            if owner_final:
                assert self.owner_stages == ["design-submission", "design-review", "plan-author", "plan-review"]
                assert design["status"] == "approved"
                assert design["documents"][ARCHITECTURE]["hash"] == digest(INCOMING.encode())
            else:
                assert design["status"] == "unverified"
                assert design["current_documents"][ARCHITECTURE]["hash"] == digest(INCOMING.encode())
                assert design["records"] == []
            assert context["incoming"] == self.incoming_commit
            assert context["evidence"]
            assert all(row["source_hash"] == basis["source_hash"] and row["exit_code"] == 0
                       and not row["failure_reasons"] for row in context["evidence"])
            assert {row["command_hash"] for row in context["evidence"]} == {
                row["command_hash"] for row in self.original_context["evidence"]}
            if self.stale:
                # A well-formed, previously approved response, now for the wrong
                # source and evidence. Production authority validation must reject it.
                return schema.model_validate(copy.deepcopy(self.original_review))
        result = await super()._respond(stage, context, schema, work, rid, operation, fresh)
        if operation == "final-review" and self.original_review is None:
            assert context["design_review"]["status"] == "approved"
            assert context["design_review"]["documents"][ARCHITECTURE]["hash"] == digest(ORIGINAL.encode())
            self.original_context = copy.deepcopy(context)
            self.original_review = result.model_dump()
            (self.project / ARCHITECTURE).write_text(INCOMING)
            self.incoming_commit = commit(self.project, "Concurrent architecture note")
        return result


@pytest.mark.parametrize("stale", [False, True], ids=["current-review", "replayed-old-review"])
async def test_architecture_change_and_target_advance_require_current_reintegration_review(tmp_path, stale):
    project, request = fixture(tmp_path)
    agent = ArchitectureAdvancingAgent(project, stale, owner_continuation=True)
    workflow = engine(project, agent)
    (project / ARCHITECTURE).parent.mkdir(parents=True)
    (project / ARCHITECTURE).write_text(ORIGINAL)
    baseline = commit(project, "Original architecture note")

    result = await workflow.start(str(request))
    rid = result["id"]
    assert workflow.workspaces.is_ancestor(baseline, agent.incoming_commit)
    assert (project / ARCHITECTURE).read_text() == INCOMING
    assert sum(stage == "implement" for stage, _ in agent.calls) == 1
    assert workflow.store.get(rid, "rounds/T1")["round"] == 1
    assert result["data"]["replans"] == 1
    assert workflow.store.get(rid, "plan_revision/current")["revision"] == 2
    assert agent.owner_stages == ["design-submission", "design-review", "plan-author", "plan-review"]
    assert workflow.store.get(rid, "task_state/T1")["implementation"] == "accepted"
    invalid = [e for e in workflow.store.events(rid) if e["kind"] == "review.authority_invalid"]

    if stale:
        assert result["status"] == "PAUSED"
        assert len(agent.reintegrated_contexts) == len(invalid) == 2
        assert {e["data"]["code"] for e in invalid} == {"stale_review_binding"}
        assert workflow.store.get(rid, "recovery/path-exhausted")
        assert workflow.store.get(rid, "delivery/receipt") is None
        assert git(project, "rev-parse", "HEAD") == agent.incoming_commit
        assert not (project / "calc.py").exists()  # No candidate was published.
        journal = workflow.store.get(rid, "delivery/journal")
        assert journal["phase"] == "reintegrating" and journal["reintegrations"] == 1
        # Reentry freezes the private merged scene before its read-only final
        # review. The normal journal still owns the preceding checkout and must
        # not be advanced to either the merged or an unapproved final source.
        original_work = Path(journal["work"])
        assert git(original_work, "rev-parse", "HEAD") == journal["candidate"]
        assert (original_work / ARCHITECTURE).read_text() == ORIGINAL
        assert not git(original_work, "status", "--porcelain")
        identity = digest([journal["candidate_binding"], journal["incoming"]])
        owner = "delivery/design-reentry/" + identity
        frozen = workflow.artifacts.json(workflow.store.get(rid, owner + "/final-input"))
        pending = workflow.store.get(rid, "candidate/delivery-recheck/" + identity)
        retained_work = Path(frozen["scene"]["path"])
        assert retained_work.is_dir() and retained_work != original_work
        assert str(retained_work) == pending["integration"]
        assert workflow.store.get(rid, owner + "/final-review") is None
        assert workflow.store.get(rid, owner + "/final-verified") is None
        retained_head = git(retained_work, "rev-parse", "HEAD")
        assert retained_head == frozen["scene"]["head"]
        assert not git(retained_work, "status", "--porcelain")
        assert git(retained_work, "cat-file", "-t", retained_head) == "commit"
        assert workflow.workspaces.is_ancestor(journal["candidate"], retained_head)
        assert workflow.workspaces.is_ancestor(agent.incoming_commit, retained_head)
        assert (retained_work / "calc.py").is_file()
        assert (retained_work / ARCHITECTURE).read_text() == INCOMING
        # Superseded approval is retained as immutable history, not left in
        # the active slot of the newly reviewed source.
        assert workflow.store.get(rid, "verify/review") is None
        archived = workflow.artifacts.json(workflow.store.get(rid, owner + "/input")["input"])
        prior = workflow.store.get(rid, "invocation/final-review")
        assert archived["guards"]["verify/review"] == prior["result"] == agent.original_review
        assert workflow.artifacts.json(prior["artifact"]) == agent.original_review
    else:
        assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
        assert len(agent.reintegrated_contexts) == 1 and not invalid
        receipt = workflow.store.get(rid, "delivery/receipt")
        assert receipt["reintegrations"] == 1
        assert workflow.workspaces.is_ancestor(agent.incoming_commit, receipt["candidate"])
        assert git(project, "rev-parse", "HEAD") == receipt["candidate"]
        new_review = workflow.store.get(rid, "verify/review")
        basis = agent.reintegrated_contexts[0]["controller_review_basis"]
        assert new_review["authority"]["basis_hash"] == basis["hash"]
        assert new_review["authority"]["basis_hash"] != agent.original_review["authority"]["basis_hash"]
        assert receipt["evidence"]["verify/review"] == new_review
        assert (project / "calc.py").is_file()
        assert not git(project, "status", "--porcelain")
