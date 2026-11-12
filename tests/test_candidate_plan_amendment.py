"""Actual plan files with metadata amendments and unchanged structural safeguards."""
import copy
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed
from test_plan_proposals import sample

from auto_agents_2.errors import AA2Error
from auto_agents_2.models import PlanMetadata, strict_schema
from auto_agents_2.plan_proposals import (
    PROTOCOL_KEY,
    EvidencePlanMetadata,
    instructions,
    materialize,
    protocol,
)
from auto_agents_2.plan_revision import PlanPatchMetadata, apply_patch, parse_plan_patch
from auto_agents_2.util import digest

candidate = candidate_fixture
BODY = "# Revised plan\nPreserve the tasks, substantive checks and budget origins.\n"


def amendment(candidate):
    service, ref, _ = candidate
    def write(work):
        path = work / "docs/aa2/plan.md"
        path.parent.mkdir(parents=True)
        path.write_text(BODY)
    ref = sealed(service, ref, write)
    previous, context, legacy = sample()
    context = {**context, PROTOCOL_KEY: protocol("workspace-files-v1")}
    proposal = EvidencePlanMetadata.model_validate({
        **legacy.model_dump(exclude={"document"}), "output_protocol": "workspace-files-v1",
        "document_refs": [service.document(ref, "docs/aa2/plan.md").model_dump()]})
    return service, ref, previous, context, proposal


def test_metadata_amendment_materializes_complete_contract_from_actual_document(candidate):
    service, ref, previous, context, proposal = amendment(candidate)
    original = previous.model_dump()
    patch = materialize(proposal, previous, context)
    assert isinstance(patch, PlanPatchMetadata)
    updated, affected, reopened = apply_patch(previous, patch, proposal.base_revision,
        set(proposal.failure_ids), {task.id: task.origin_id for task in previous.tasks})
    assert isinstance(updated, PlanMetadata) and "document" not in updated.model_dump()
    assert updated.document_refs == proposal.document_refs and updated.evidence_contract == previous.evidence_contract
    assert not affected and not reopened
    assert previous.model_dump() == original
    assert service.artifacts.read(updated.document_refs[0]["object"]) == BODY
    assert (Path(ref.source) / "docs/aa2/plan.md").read_text() == BODY
    assert parse_plan_patch(patch.model_dump()) == patch
    assert "document" not in strict_schema(EvidencePlanMetadata)["properties"]
    assert "EvidencePlanMetadata" in instructions(context) and "return no file body" in instructions(context)


@pytest.mark.parametrize("damage", ["base", "contract", "count", "origin", "document"])
def test_metadata_amendment_preserves_staleness_check_and_budget_guards(candidate, damage):
    _, _, previous, context, proposal = amendment(candidate)
    original = copy.deepcopy(previous.model_dump())
    if damage == "base":
        proposal.base_plan_hash = "0" * 64
    elif damage == "contract":
        proposal.evidence_update.base_contract_hash = "0" * 64
    elif damage == "document":
        proposal.document_refs = []
    else:
        task = previous.tasks[0].model_copy(deep=True)
        if damage == "count":
            task.checks[0].expected_tests = max(0, task.checks[0].expected_tests - 1)
            assert task.checks[0].expected_tests != previous.tasks[0].checks[0].expected_tests
        else:
            task.origin_id = "EXAMPLE_UNOWNED_ORIGIN"
        proposal.upsert_tasks = [task]
    with pytest.raises(AA2Error):
        patch = materialize(proposal, previous, context)
        apply_patch(previous, patch, proposal.base_revision, set(proposal.failure_ids),
                    {task.id: task.origin_id for task in previous.tasks})
    assert previous.model_dump() == original


def test_legacy_and_metadata_protocols_cannot_be_mixed_or_silently_downgraded(candidate):
    _, _, previous, context, proposal = amendment(candidate)
    legacy_previous, legacy_context, legacy = sample()
    old_wire = legacy.model_dump()
    for author, frozen in ((proposal, legacy_context), (legacy, context)):
        with pytest.raises(AA2Error, match="frozen output protocol"):
            materialize(author, previous, frozen)
    patch = materialize(proposal, previous, context)
    values = patch.model_dump()
    values.pop("output_protocol")
    with pytest.raises(AA2Error, match="explicit protocol"):
        parse_plan_patch(values)
    assert legacy.model_dump() == old_wire and protocol() == legacy_context[PROTOCOL_KEY]
    assert digest(legacy_previous.model_dump()) == legacy.base_plan_hash


async def recorded_amendment(candidate):
    from auto_agents_2.authoring import AuthoringService
    from auto_agents_2.candidate_workspace import CandidateSpec
    from auto_agents_2.plan_proposals import record_materialization
    from auto_agents_2.workspace import git, tree_hash
    service, fixture_ref, project = candidate
    previous, context, legacy = sample()
    context = {**context, PROTOCOL_KEY: protocol("workspace-files-v1")}
    operation = "recovery/patch/fixture/1"
    class Author:
        async def invoke(self, stage, request, schema, work, rid, key, fresh=False, *, access):
            path = work / "docs/aa2/plan.md"
            path.parent.mkdir(parents=True)
            path.write_text(BODY)
            metadata = schema.model_validate(legacy.model_dump(exclude={"document"}))
            writer = service.record(access.candidate)["writer"]
            service.store.checkpoints(rid, {
                "candidate-cleanup/" + writer["attempt"]: {"version": 1, "status": "cleaned",
                    "attempt": writer["attempt"], "supervisor": "controlled-plan-fixture", "lease": access.lease},
                "invocation/" + key: {"identity": digest([request, access.model_dump()]),
                    "result": metadata.model_dump(), "artifact": service.artifacts.put(metadata.model_dump(), "plan"),
                    "workspace_access": digest(access.model_dump())}})
            return metadata
    authors = AuthoringService(service.store, service.resources, Author())
    spec = CandidateSpec(run=fixture_ref.run, operation=operation, stage="plan", purpose="plan_amendment",
                         generation=1, allowed_paths=["docs/aa2/plan.md"])
    result = await authors.generate(spec, git(project, "rev-parse", "HEAD"), context)
    ref = result.candidate_ref
    proposal = result.metadata.model_copy(update={"output_protocol": "workspace-files-v1",
        "document_refs": [service.document(ref, "docs/aa2/plan.md").model_dump()]})
    patch = materialize(proposal, previous, context)
    updated, _, _ = apply_patch(previous, patch, 1, set(patch.failure_ids), {t.id: t.origin_id for t in previous.tasks})
    author = service.store.get(ref.run, "authoring/" + digest([operation, 1]))
    invocation = service.store.get(ref.run, "invocation/" + operation + "/workspace/1")
    receipt = record_materialization(service.artifacts, operation, tree_hash(project), previous, proposal, patch, context,
        candidate=ref, authoring=author, invocation=invocation, generation=1)
    journal = {"output_protocol": "workspace-files-v1", "candidate": ref.model_dump(), "base_revision": 1,
        "source_hash": tree_hash(project), "previous_plan": previous.model_dump(), "patch": patch.model_dump(),
        "plan": updated.model_dump(), "proposal_materialization": receipt,
        "materialized_candidate": service.artifacts.put(updated.model_dump(), "materialized_plan_candidate")}
    service.store.checkpoints(ref.run, {"recovery/patch-context/fixture/1": context,
        "recovery/patch-materialization/fixture/1": receipt})
    return service, ref, journal


async def test_metadata_materialization_reconciles_the_exact_saved_writer(candidate):
    from auto_agents_2.plan_proposals import validate_materialization
    service, ref, journal = await recorded_amendment(candidate)
    validate_materialization(journal, lambda key: service.store.get(ref.run, key), service.store.root, "fixture/1")
    assert journal["proposal_materialization"]["version"] == 2
    assert "document" not in journal["patch"] and "document" not in journal["plan"]


@pytest.mark.parametrize("damage", ["source", "author", "wire", "operation"])
async def test_metadata_activation_materialization_refuses_changed_provenance(candidate, damage):
    from auto_agents_2.plan_proposals import validate_materialization
    service, ref, journal = await recorded_amendment(candidate)
    if damage == "source":
        Path(ref.source, "docs/aa2/plan.md").write_text("Changed source must be retained")
    elif damage == "author":
        key = "authoring/" + digest(["recovery/patch/fixture/1", 1])
        saved = service.store.get(ref.run, key)
        service.store.checkpoint(ref.run, key, {**saved, "request": "unrelated"})
    elif damage == "wire":
        key = "invocation/recovery/patch/fixture/1/workspace/1"
        saved = service.store.get(ref.run, key)
        service.store.checkpoint(ref.run, key, {**saved, "workspace_access": "unrelated"})
    else:
        journal["proposal_materialization"]["author_operation"] = "recovery/patch/other/workspace/1"
    with pytest.raises(AA2Error):
        validate_materialization(journal, lambda key: service.store.get(ref.run, key), service.store.root, "fixture/1")


def test_recording_transition_reads_the_owned_plan_file_without_rendering(candidate):
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.recording_recovery import _plan_document_matches
    service, ref, previous, context, proposal = amendment(candidate)
    workflow = WorkflowEngine(service.store.root.parent)
    updated, _, _ = apply_patch(previous, materialize(proposal, previous, context), 1,
        set(proposal.failure_ids), {t.id: t.origin_id for t in previous.tasks})
    path = Path(ref.source) / 'docs/aa2/plan.md'
    assert _plan_document_matches(workflow, updated, path)
    path.write_text(BODY.replace('Revised', 'Altered'))
    assert not _plan_document_matches(workflow, updated, path)
    assert service.artifacts.read(updated.document_refs[0]['object']) == BODY


@pytest.mark.parametrize('damage', [None, 'scope', 'checks', 'other-task', 'evidence'])
async def test_metadata_recording_amendment_preserves_exact_structured_limits(tmp_path, damage):
    from test_recording_recovery import admit, formal_case, recording_patch

    workflow, rid, previous, work, failure = await formal_case(tmp_path)
    _, _, record = await admit(workflow, rid, previous, work)
    legacy = recording_patch(previous, failure.id)
    # Structural validation uses the reference identity; ownership/bytes are
    # separately exercised above and by the real candidate activation path.
    patch = PlanPatchMetadata.model_validate({**legacy.model_dump(exclude={'document'}),
        'output_protocol': 'workspace-files-v1', 'document_refs': [{'path': 'docs/aa2/plan.md'}]})
    if damage == 'scope':
        patch.upsert_tasks[0].allowed_paths.append('unrelated.py')
    elif damage == 'checks':
        patch.upsert_tasks[0].checks[0].expected_tests = 0
    elif damage == 'other-task':
        patch.upsert_tasks.append(previous.tasks[0])
    elif damage == 'evidence':
        patch.evidence_contract.obligations[0].id = 'unrelated'
    args = (previous, patch, 1, {failure.id}, {'T0': 'T0', 'T1': 'T1'})
    if damage:
        with pytest.raises(AA2Error):
            apply_patch(*args, recording_scope=record)
    else:
        result, affected, reopened = apply_patch(*args, recording_scope=record)
        assert affected == reopened == {'T1'}
        assert result.tasks[0] == previous.tasks[0]
        assert 'document' not in result.model_dump()


def test_file_transport_change_cannot_reset_retained_rejection_counts_or_stops(tmp_path):
    from test_recovery_policy import ready

    from auto_agents_2.errors import RecoveryPathExhausted
    from auto_agents_2.plan_proposals import protocol
    from auto_agents_2.state_codec import checkpoint_wire_bytes_db
    from auto_agents_2.workspace import tree_hash
    workflow, rid, work, plan, failure = ready(tmp_path)
    guard = workflow.recovery_policy.progress
    context = guard.inputs(rid, failure, work, plan)
    source = tree_hash(work)
    current = guard.basis(context, source, 'plan_patch')
    legacy = guard.basis({**context, PROTOCOL_KEY: protocol()}, source, 'plan_patch')
    retained = guard.basis(context, source, 'plan_patch', _retained_metadata_wire=True)
    assert current == legacy and retained != current
    guard.record(rid, failure.origin_id, 'plan_patch', retained, 'old-operation', {'status': 'rejected'})
    guard.record(rid, failure.origin_id, 'plan_patch', current, 'new-operation', {'status': 'rejected'})
    old_key = f'recovery/no-progress/plan_patch/{retained}'
    stop_key = guard._stop_key('fixture-cycle', 'fixture-selection')
    original_facts = {**guard._facts(rid, failure, work, plan), 'plan_patch': retained}
    workflow.store.checkpoint(rid, stop_key, {'facts': original_facts, 'question_key': 'fixture-unasked',
        'excluded_actions': {'plan_patch': {'operations': ['old-operation', 'new-operation']}},
        'reason': 'Two completed refusals on identical evidence'})
    with workflow.store.connect() as db:
        before = {key: checkpoint_wire_bytes_db(db, rid, key) for key in (old_key, stop_key)}
    exclusion = guard.exclusions(rid, failure, work, plan)['plan_patch']
    assert set(exclusion['operations']) == {'old-operation', 'new-operation'}
    with pytest.raises(RecoveryPathExhausted):
        guard.resume_operation(rid, failure, work, plan, 'fixture-cycle', 'fixture-selection')
    with workflow.store.connect() as db:
        assert {key: checkpoint_wire_bytes_db(db, rid, key) for key in before} == before
