"""A genuine dispatched repair can prepare private input, but no writer yet."""
from pathlib import Path

import pytest
from test_candidate_initial_resolution import prepared

from auto_agents_2.candidate_initial_repair import KIND, PREFIX, prepare
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
from auto_agents_2.decisions import DecisionResult
from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.util import digest
from auto_agents_2.workspace import CandidateGit, git


async def dispatched(tmp_path, monkeypatch, *, protected_fixture=True):
    workflow, rid, plan, base = prepared(tmp_path, manifest_scope=True)
    respond = workflow.agent._respond

    async def source_with_directory(stage, context, schema, work, run, operation, fresh=False):
        result = await respond(stage, context, schema, work, run, operation, fresh)
        if stage == 'implement' and not protected_fixture:
            return result.model_copy(update={'changes': [row for row in result.changes if row.path == 'calc.py']})
        if stage == 'implement':
            directory = work / 'tests/nested'
            directory.mkdir(parents=True)
            payload = directory / 'payload.txt'
            payload.write_text('Retain this scoped executable mode\n')
            payload.chmod(0o755)
        return result

    monkeypatch.setattr(workflow.agent, '_respond', source_with_directory)
    with pytest.raises(RecoveryNeeded) as observed:
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert observed.value.failure.kind == 'environment'
    assert observed.value.failure.evidence['candidate_environment_failure']['failure_kind'] == 'initial_resolution'
    invoke = workflow.agent.invoke

    async def scoped_decision(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if stage == 'decision':
            return DecisionResult(action='approve', selected_action='repair',
                reason='Fixture chooses the declared existing manifest repair scope',
                expected_result='Prepare a distinct source; do not retry the failed command',
                evidence_refs=list(context['decision_request']['evidence']))
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)

    monkeypatch.setattr(workflow.agent, 'invoke', scoped_decision)
    workflow.recovery.submit(rid, observed.value.failure)
    await workflow.recovery.resume(rid)
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert saved.get('recovery_permit') and not workflow.store.get(rid, 'recovery/active')
    return workflow, rid, plan, base, saved


async def test_dispatched_initial_resolution_prepares_complete_private_input_without_writer(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    ref = CandidateRef.model_validate(saved['candidate'])
    before = candidates.record(ref)
    source_inode = Path(ref.source).stat().st_ino
    seal = candidates.verify_seal(ref, ref.seal)
    index = workflow.project / '.git/index'
    shared = index.read_bytes(), git(workflow.project, 'rev-parse', 'HEAD'), git(workflow.project, 'show-ref')
    permit = workflow.store.get(rid, saved['recovery_permit'])
    rounds = workflow.store.get(rid, 'rounds/T1')
    calls = list(workflow.agent.calls)
    receipt = prepare(workflow, rid, plan.tasks[0], base, plan, saved)
    assert receipt['kind'] == KIND and receipt['source'] == ref.seal
    assert receipt['entries'] == seal.entries and receipt['root_mode'] == seal.root_mode
    assert receipt['entries']['tests/nested'] == seal.entries['tests/nested']
    assert receipt['entries']['tests/nested']['mode'] == 0o755
    assert receipt['entries']['tests/nested/payload.txt']['mode'] == 0o755
    assert 'restored_output_preimages' not in receipt and 'retained_failed_outputs' not in receipt
    key = PREFIX + digest([saved['recovery_permit'], saved['candidate_environment_failure']['observation'], 'T1', base])
    controller = CandidateGit(workflow.project, Path(ref.source), Path(workflow.store.get(rid, key)['control']), readonly=True)
    assert 'tests/nested' not in controller.entries(receipt['tree'])
    assert controller.entries(receipt['tree'])['tests/nested/payload.txt']['mode'] == '100755'
    assert candidates.record(ref) == before and Path(ref.source).stat().st_ino == source_inode
    assert (index.read_bytes(), git(workflow.project, 'rev-parse', 'HEAD'), git(workflow.project, 'show-ref')) == shared
    assert workflow.store.get(rid, saved['recovery_permit']) == permit
    assert workflow.store.get(rid, 'rounds/T1') == rounds and workflow.agent.calls == calls

    def forbidden(*args, **kwargs):
        pytest.fail('Completed private input cannot rebuild a tree, write evidence or call an author/installer')
    monkeypatch.setattr(CandidateGit, 'build_tree', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(candidates.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    assert prepare(workflow, rid, plan.tasks[0], base, plan, saved) == receipt
    assert candidates.record(ref) == before and workflow.store.get(rid, 'rounds/T1') == rounds


@pytest.mark.parametrize('damage', ['control', 'version', 'receipt'])
async def test_completed_initial_repair_input_damage_refuses_without_git_or_refresh(tmp_path, monkeypatch, damage):
    import json

    from auto_agents_2.state_codec import update_wire_db
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    result = prepare(workflow, rid, plan.tasks[0], base, plan, saved)
    key = PREFIX + digest([saved['recovery_permit'], saved['candidate_environment_failure']['observation'], 'T1', base])
    record = workflow.store.get(rid, key)
    if damage == 'control':
        control = Path(record['control'])
        control.rename(control.with_name(control.name + '-retained'))
        control.mkdir(mode=0o700)
    elif damage == 'version':
        record = {**record, 'version': 77}
        with workflow.store.connect() as db:
            update_wire_db(db, rid, key, json.dumps(record))
    else:
        pointer = result['receipt']
        (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()

    def forbidden(*args, **kwargs):
        pytest.fail('Damaged input cannot run Git writes, reconstruct records, install or author')
    monkeypatch.setattr(CandidateGit, 'build_tree', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    for _ in range(2):
        with pytest.raises(StateConflict):
            prepare(workflow, rid, plan.tasks[0], base, plan, saved)
    assert workflow.store.get(rid, key) == record
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    if damage == 'receipt':
        assert not (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).exists()


async def test_initial_repair_input_final_budget_cas_preserves_new_origin(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    put = workflow.authoring.candidates.artifacts.put
    shared = (workflow.project / '.git/index').read_bytes(), git(workflow.project, 'rev-parse', 'HEAD')
    reached = []

    def drift_after_artifact(value, kind='document'):
        pointer = put(value, kind)
        if kind == KIND:
            workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
            reached.append(True)
        return pointer

    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', drift_after_artifact)
    with pytest.raises(StateConflict):
        prepare(workflow, rid, plan.tasks[0], base, plan, saved)
    assert reached == [True]
    key = PREFIX + digest([saved['recovery_permit'], saved['candidate_environment_failure']['observation'], 'T1', base])
    record = workflow.store.get(rid, key)
    assert record['phase'] == 'started' and not record.get('receipt')
    assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    assert ((workflow.project / '.git/index').read_bytes(), git(workflow.project, 'rev-parse', 'HEAD')) == shared


async def test_private_input_receipt_cannot_authorize_a_broad_candidate(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    result = prepare(workflow, rid, plan.tasks[0], base, plan, saved)
    candidates = workflow.authoring.candidates
    with workflow.store.connect() as db:
        before = workflow.store.checkpoint_rows_db(db, rid, prefix='workspace-candidate/')
    spec = CandidateSpec(run=rid, operation='not-the-authorized-task', stage='implement',
        purpose='implementation', generation=2, allowed_paths=['*'])
    with pytest.raises(StateConflict, match='controller reservation'):
        candidates.create(spec, base, initialization=result)
    with workflow.store.connect() as db:
        assert workflow.store.checkpoint_rows_db(db, rid, prefix='workspace-candidate/') == before
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1


async def test_control_parent_swap_after_fd_open_cannot_create_input_in_replacement(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from auto_agents_2 import candidate_initial_repair
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    parent = workflow.store.root / 'candidate-control' / rid
    retained = parent.with_name(parent.name + '-retained')
    opened = candidate_initial_repair.directory_fd
    reached = []

    @contextmanager
    def changed_parent(path):
        with opened(path) as descriptor:
            if path == parent:
                parent.rename(retained)
                parent.mkdir(mode=0o700)
                reached.append(True)
            yield descriptor

    monkeypatch.setattr(candidate_initial_repair, 'directory_fd', changed_parent)
    with pytest.raises(StateConflict, match='input or repository changed'):
        prepare(workflow, rid, plan.tasks[0], base, plan, saved)
    assert reached == [True] and list(parent.iterdir()) == []
    assert not list(retained.glob('initial_repair_*'))
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
