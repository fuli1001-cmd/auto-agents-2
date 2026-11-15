"""Archive actual old report-recovery source, never replace it with Git HEAD."""
from pathlib import Path

import pytest
from test_verification_recovery import blocked_workflow

from auto_agents_2.faults import StateConflict
from auto_agents_2.legacy_report_reassessment import prepare_input


@pytest.mark.parametrize('damage', [None, 'source', 'directory', 'mode', 'budget', 'archive'])
async def test_report_input_preserves_uncommitted_source_and_old_operation(tmp_path, damage):
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    saved = workflow.store.get(rid, 'develop/task/' + task.id)
    origins = workflow.store.task_origin_state(rid)
    key, record = prepare_input(workflow, rid, task, base, plan, saved)
    capture = workflow.artifacts.json(record['capture'])
    assert {'calc.py', 'tests/test_calc.py'} <= capture['entries'].keys()
    assert workflow.artifacts.bytes(capture['entries']['calc.py']['object']) == (work / 'calc.py').read_bytes()
    assert workflow.workspaces.entries(base).get('calc.py') is None
    before = workflow.store.get(rid, record['inputs']['recovery'])
    if damage == 'source':
        (work / 'calc.py').write_text('user changed source\n')
    elif damage == 'directory':
        (work / 'nested/empty').mkdir(parents=True)
    elif damage == 'mode':
        (work / 'calc.py').chmod(0o600)
    elif damage == 'budget':
        workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 1})
    elif damage == 'archive':
        ref = capture['entries']['calc.py']['object']
        (workflow.artifacts.root / ref['hash'][:2] / ref['hash']).unlink()
    if damage:
        with pytest.raises((StateConflict, FileNotFoundError)):
            prepare_input(workflow, rid, task, base, plan, saved)
    else:
        assert prepare_input(workflow, rid, task, base, plan, saved) == (key, record)
        assert workflow.store.task_origin_state(rid) == origins
    assert workflow.store.get(rid, record['inputs']['recovery']) == before
    assert workflow.store.get(rid, 'develop/task/' + task.id) == saved
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    assert not workflow.agent.calls
    assert Path(work).exists()


@pytest.mark.parametrize('fault', ['interrupted', 'budget', 'process'])
async def test_report_capture_interruption_preserves_unknown_without_recapture(tmp_path, monkeypatch, fault):
    import asyncio

    import auto_agents_2.legacy_report_reassessment as report
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    saved = workflow.store.get(rid, 'develop/task/' + task.id)
    original, calls = report.scene, []
    def interrupted(*args, **kwargs):
        value = original(*args, **kwargs)
        if kwargs.get('archive'):
            calls.append(value)
            if fault == 'budget':
                workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 1})
            elif fault == 'process':
                processes = workflow.store.root / 'processes'
                processes.mkdir(exist_ok=True)
                (processes / 'unknown.json').write_text('{"status":"unknown"}')
            else:
                raise asyncio.CancelledError('captured files but publication unknown')
        return value
    monkeypatch.setattr(report, 'scene', interrupted)
    with pytest.raises(asyncio.CancelledError if fault == 'interrupted' else StateConflict):
        prepare_input(workflow, rid, task, base, plan, saved)
    (work / 'new-empty/nested').mkdir(parents=True)
    with pytest.raises(StateConflict):
        prepare_input(workflow, rid, task, base, plan, saved)
    assert len(calls) == 1 and not workflow.agent.calls
    assert workflow.store.get(rid, 'develop/task/' + task.id) == saved
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('damage', [None, 'revision', 'generated_paths', 'input', 'empty'])
async def test_report_initialization_materializes_exact_unaccepted_source_without_writer(tmp_path, damage):
    from auto_agents_2.candidate_workspace import CandidateSpec, _shape, collect
    from auto_agents_2.legacy_report_reassessment import prepare_initialization
    from auto_agents_2.util import digest
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    saved = workflow.store.get(rid, 'develop/task/' + task.id)
    if damage == 'empty':
        (work / 'tests/empty/nested').mkdir(parents=True)
    value = prepare_initialization(workflow, rid, task, base, plan, saved)
    spec = CandidateSpec.for_run(workflow.store, run=rid, operation='develop/task/' + task.id, stage='implement',
        purpose='implementation', generation=2, task=task.id, origin=task.origin_id or task.id, revision='1',
        allowed_paths=task.allowed_paths, sensitive_paths=workflow.config.load().sensitive_paths,
        contracts={'task': digest(task.model_dump()), 'plan': digest(plan.model_dump()), 'authority': digest(workflow.authority.identity(rid))})
    if damage in {'revision', 'generated_paths'}:
        spec = spec.model_copy(update={damage: '2' if damage == 'revision' else ['unrelated/package-lock.json']})
    elif damage == 'input':
        (work / 'new-empty/nested').mkdir(parents=True)
    if damage in {'revision', 'generated_paths', 'input'}:
        with pytest.raises(StateConflict):
            workflow.authoring.candidates.create(spec, base, initialization=value)
        return
    ref = workflow.authoring.candidates.create(spec, base, initialization=value)
    data = workflow.authoring.candidates.record(ref)
    assert _shape(collect(Path(ref.source), placeholders=data['placeholders'])) == _shape(value['entries'])
    assert (Path(ref.source) / 'calc.py').read_bytes() == (work / 'calc.py').read_bytes()
    assert ref.source != str(work) and ref.directory_identity != [work.stat().st_dev, work.stat().st_ino]
    assert data['baseline']['commit'] == base and 'calc.py' not in data['baseline']['public']
    assert not data.get('writer') and not data.get('acceptance')
    with pytest.raises(StateConflict, match='reserved author handoff'):
        workflow.authoring.candidates.begin_write(ref, attempt='unreserved')
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2 and not workflow.agent.calls


async def test_report_private_initialization_unknown_does_not_rebuild(tmp_path, monkeypatch):
    import asyncio

    from auto_agents_2.legacy_report_reassessment import prepare_initialization
    from auto_agents_2.workspace import CandidateGit, git
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    saved = workflow.store.get(rid, 'develop/task/' + task.id)
    original, calls = CandidateGit.build_tree, []
    before = git(work, 'rev-parse', 'HEAD')
    def cut(self, *args, **kwargs):
        tree = original(self, *args, **kwargs)
        calls.append(tree)
        raise asyncio.CancelledError('private tree complete before receipt')
    monkeypatch.setattr(CandidateGit, 'build_tree', cut)
    with pytest.raises(asyncio.CancelledError):
        prepare_initialization(workflow, rid, task, base, plan, saved)
    with pytest.raises(StateConflict, match='outcome unknown'):
        prepare_initialization(workflow, rid, task, base, plan, saved)
    assert len(calls) == 1 and not workflow.agent.calls
    assert git(work, 'rev-parse', 'HEAD') == before
    assert workflow.store.get(rid, 'develop/task/' + task.id) == saved
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('damage', [None, 'consumer', 'state', 'budget'])
async def test_report_author_reserves_old_round_without_writer_dispatch(tmp_path, damage):
    from auto_agents_2.legacy_report_author import reserve
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    saved = workflow.store.get(rid, 'develop/task/' + task.id)
    origins = workflow.store.task_origin_state(rid)
    author = reserve(workflow, rid, task, base, plan, saved, {'specification': {}})
    assert author['generation'] == 2 and author['previous_evidence'] == saved
    assert author['feedback']['controller_recheck'] == saved['feedback']['controller_recheck']
    assert not author.get('recovery_permit') and not author.get('candidate')
    assert workflow.store.task_origin_state(rid) == origins and not workflow.agent.calls
    if damage == 'consumer':
        workflow.store.checkpoint(rid, 'develop/task/' + task.id, {**author, 'request': {'changed': True}})
    elif damage == 'state':
        workflow.store.checkpoint(rid, 'task_state/' + task.id, {'revision': 999})
    elif damage == 'budget':
        workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 1})
    if damage:
        with pytest.raises(StateConflict):
            reserve(workflow, rid, task, base, plan, saved, {'specification': {}})
    else:
        assert reserve(workflow, rid, task, base, plan, saved, {'specification': {}}) == author
        assert workflow.store.get(rid, author['legacy_report_author'])['consumer'] == author
    assert not workflow.agent.calls
    assert (work / 'calc.py').exists()
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('damage', ['report', 'log', 'resolution', 'unknown_exit'])
@pytest.mark.parametrize('captured', [False, True])
async def test_report_admission_revalidates_actual_observation_without_execution(tmp_path, monkeypatch, damage, captured):
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    saved = workflow.store.get(rid, 'develop/task/' + task.id)
    recovery_key = 'candidate/verification-recovery/T1/p0'
    recovered = workflow.store.get(rid, recovery_key)
    if captured:
        prepare_input(workflow, rid, task, base, plan, saved)
    if damage == 'unknown_exit':
        recovered['checks'][0]['process_exit_code'] = None
    elif damage == 'resolution':
        ref = workflow.artifacts.put({'version': 1, 'environment_hash': 'different'}, 'environment_resolution')
        recovered['checks'][0]['environment_resolution'] = ref
    else:
        check = recovered['checks'][0]
        ref = check['report'] if damage == 'report' else check['logs'][0]
        path = workflow.artifacts.root / ref['hash'][:2] / ref['hash']
        path.write_bytes(b'corrupted actual evidence')
    if damage in {'unknown_exit', 'resolution'}:
        workflow.store.checkpoint(rid, recovery_key, recovered)
        saved['feedback']['checks'] = recovered['checks']
        workflow.store.checkpoint(rid, 'develop/task/T1', saved)
    before = workflow.store.task_origin_state(rid)
    async def forbidden(*args, **kwargs):
        raise AssertionError('invalid observation must not rerun commands/environment')
    monkeypatch.setattr(workflow, '_environment', forbidden)
    monkeypatch.setattr(workflow, '_run_checks', forbidden)
    with pytest.raises(StateConflict, match='evidence'):
        prepare_input(workflow, rid, task, base, plan, saved)
    assert workflow.store.get(rid, 'develop/task/T1') == saved
    assert workflow.store.task_origin_state(rid) == before and not workflow.agent.calls


@pytest.mark.parametrize('damage', ['mode', 'empty'])
async def test_report_capture_cannot_certify_coherent_replacement_scene(tmp_path, monkeypatch, damage):
    from auto_agents_2.legacy_report_reassessment import scene
    from auto_agents_2.workspace import tree_hash
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    saved = workflow.store.get(rid, 'develop/task/T1')
    key, record = prepare_input(workflow, rid, task, base, plan, saved)
    source_hash = tree_hash(work)
    if damage == 'mode':
        (work / 'calc.py').chmod(0o600)
    else:
        (work / 'new-empty/nested').mkdir(parents=True)
    assert tree_hash(work) == source_hash
    replacement = workflow.artifacts.put(scene(workflow, work, base, archive=True), 'legacy_report_source')
    changed = {**record, 'capture': replacement}
    workflow.store.checkpoint(rid, key, changed)
    def forbidden(*args, **kwargs):
        raise AssertionError('captured consumer replacement must not recapture')
    monkeypatch.setattr('auto_agents_2.legacy_report_reassessment.scene', forbidden)
    with pytest.raises(StateConflict, match='immutable producer'):
        prepare_input(workflow, rid, task, base, plan, saved)
    assert workflow.store.get(rid, key) == changed
    assert workflow.store.get(rid, key + '/capture-producer') == record['capture_producer']
    assert not workflow.agent.calls


async def test_report_scene_rejects_same_head_root_swap_after_collection(tmp_path, monkeypatch):
    import shutil

    import auto_agents_2.legacy_report_reassessment as report
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    collect = report.collect
    retained = work.with_name(work.name + '-retained')
    def changed(*args, **kwargs):
        result = collect(*args, **kwargs)
        work.rename(retained)
        shutil.copytree(retained, work)
        return result
    monkeypatch.setattr(report, 'collect', changed)
    with pytest.raises(StateConflict, match='root/marker/HEAD'):
        report.scene(workflow, work, base)
    assert retained.is_dir() and work.is_dir()
    assert (work / 'calc.py').read_bytes() == (retained / 'calc.py').read_bytes()
    assert not workflow.agent.calls
