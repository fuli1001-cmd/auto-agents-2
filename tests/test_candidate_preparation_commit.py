"""Normal fixed-intent private commit of the original preparation candidate."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.candidate_workspace import CandidateWorkspace
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.store import Store
from auto_agents_2.util import digest
from auto_agents_2.workspace import CandidateGit, git


async def test_original_accepted_candidate_commits_privately_without_shared_index_head_or_task_success(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_commit as commit_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    head = git(workflow.project, 'rev-parse', 'HEAD')
    index = workflow.project / '.git/index'
    index_bytes = index.read_bytes()
    commit, observed = commit_owner.commit, []
    def after_private(*args):
        value = commit(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual fixed-intent private commit completed before task/integration publication')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(commit_owner, 'commit', after_private)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    candidate = workflow.authoring.candidates.record(ref)
    assert candidate['status'] == 'COMMITTED' and candidate['commit'] == observed[0]
    assert candidate['ref'] == before[0]['ref'] and candidate['spec'] == before[0]['spec']
    assert candidate['writer'] == before[0]['writer'] and candidate['author_seal'] == before[0]['author_seal']
    assert candidate['failed_preparation'] == before[0]['failed_preparation']
    assert workflow.store.task_origin_state(rid) == before[1]
    assert git(workflow.project, 'rev-parse', 'HEAD') == head and index.read_bytes() == index_bytes
    controller = commit_owner.controller(workflow.authoring.candidates, ref)
    assert controller.run('for-each-ref', '--format=%(objectname)', candidate['commit_intent']['ref']).decode().strip() == observed[0]
    controller.require_commit(candidate['commit_intent'], observed[0])
    assert workflow.store.get(rid, key + '/candidate-commit')['commit'] == observed[0]
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.store.get(rid, 'task_state/T1')['implementation'] != 'accepted'
    def no_write(*args, **kwargs):
        pytest.fail('Completed private commit must only validate original tree/intent/ref, not build or commit again')
    monkeypatch.setattr(workflow.workspaces, 'accept_candidate', no_write)
    monkeypatch.setattr(workflow.artifacts, 'put', no_write)
    monkeypatch.setattr(workflow, '_invoke', no_write)
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    assert commit(workflow, rid, plan.tasks[0], plan, workflow.store.get(rid, 'develop/task/T1'), environment, context) == observed[0]
    assert git(workflow.project, 'rev-parse', 'HEAD') == head and index.read_bytes() == index_bytes
    assert len(calls) == len(commands) == 1


async def test_real_private_git_return_budget_drift_cannot_publish_committed_candidate(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    head = git(workflow.project, 'rev-parse', 'HEAD')
    index = (workflow.project / '.git/index').read_bytes()
    native_commit, returned = CandidateGit.commit, []
    def drift_after_git(self, intent):
        value = native_commit(self, intent)
        if self.source == Path(ref.source):
            before = deepcopy(workflow.authoring.candidates.record(ref))
            changed = {**workflow.store.get(rid, 'rounds/T1'), 'stalled': 47}
            workflow.store.checkpoint(rid, 'rounds/T1', changed)
            returned.append((value, before, changed))
        return value
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(CandidateGit, 'commit', drift_after_git)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(returned) == len(calls) == len(commands) == 1
    fixed, before, changed = returned[0]
    assert before['status'] == 'ACCEPTED' and before.get('commit') is None
    assert workflow.authoring.candidates.record(ref) == before
    assert workflow.store.get(rid, key + '/candidate-commit') is None
    assert workflow.store.get(rid, 'rounds/T1') == changed
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.store.get(rid, 'task_state/T1')['implementation'] != 'accepted'
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    controller = CandidateGit(workflow.project, Path(ref.source),
                              workflow.store.root / 'candidate-control' / ref.run / ref.id, readonly=True)
    assert controller.run('for-each-ref', '--format=%(objectname)', before['commit_intent']['ref']).decode().strip() == fixed
    controller.require_commit(before['commit_intent'], fixed)
    assert git(workflow.project, 'rev-parse', 'HEAD') == head
    assert (workflow.project / '.git/index').read_bytes() == index


async def test_private_git_success_and_candidate_transaction_interruptions_reconcile_without_git_repeat(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_commit as commit_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    head, index = git(workflow.project, 'rev-parse', 'HEAD'), (workflow.project / '.git/index').read_bytes()
    native_commit, completed = CandidateGit.commit, []
    def after_git(self, intent):
        result = native_commit(self, intent)
        if self.source == Path(ref.source):
            completed.append((intent, result))
            raise asyncio.CancelledError('Actual private commit/ref succeeded before SQLite candidate/consumer publication')
        return result
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(CandidateGit, 'commit', after_git)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(completed) == len(calls) == 1
    intent, fixed = completed[0]
    before = workflow.authoring.candidates.record(ref)
    assert before['status'] == 'ACCEPTED' and before['commit_intent'] == intent
    assert workflow.store.get(rid, key + '/candidate-commit') is None
    budgets = workflow.store.task_origin_state(rid)
    def no_git(*args, **kwargs):
        pytest.fail('Completed Git must only reconcile exact intent/tree/commit/private-ref; never rebuild or commit again')
    async def no_call(*args, **kwargs):
        pytest.fail('Private commit recovery cannot repeat model/check/metadata')
    monkeypatch.setattr(CandidateGit, 'commit', no_git)
    monkeypatch.setattr(CandidateGit, 'build_tree', no_git)
    monkeypatch.setattr(workflow.workspaces, 'accept_candidate', no_git)
    monkeypatch.setattr(workflow.artifacts, 'put', no_git)
    monkeypatch.setattr(workflow, '_invoke', no_call)
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    monkeypatch.setattr(workflow, '_checks', no_call)
    monkeypatch.setattr(workflow.environments, '_command', no_call)
    original_put, cuts = workflow.store._put, []
    def after_candidate(db, run, slot, body):
        result = original_put(db, run, slot, body)
        if slot == workflow.authoring.candidates._key(ref.id) and body['status'] == 'COMMITTED':
            assert workflow.store.checkpoint_get_db(db, run, key + '/candidate-commit')['commit'] == fixed
            cuts.append(True)
            raise asyncio.CancelledError('Actual committed candidate and consumer writes before commit')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_candidate)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert cuts == [True]
    assert workflow.authoring.candidates.record(ref) == before
    assert workflow.store.get(rid, key + '/candidate-commit') is None
    monkeypatch.setattr(workflow.store, '_put', original_put)
    commit, observed = commit_owner.commit, []
    def after_complete(*args):
        value = commit(*args)
        observed.append(value)
        raise asyncio.CancelledError('Original fixed private Git success reconciled before Task success')
    monkeypatch.setattr(commit_owner, 'commit', after_complete)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert observed == [fixed]
    current = workflow.authoring.candidates.record(ref)
    assert current['status'] == 'COMMITTED' and current['commit'] == fixed
    assert current['commit_intent'] == intent
    assert current['writer'] == before['writer'] and current['author_seal'] == before['author_seal']
    assert workflow.store.task_origin_state(rid) == budgets
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert git(workflow.project, 'rev-parse', 'HEAD') == head and (workflow.project / '.git/index').read_bytes() == index
    assert len(calls) == len(commands) == 1


async def test_completed_private_commit_rejects_coherent_tree_message_date_and_ref_substitutions(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_commit as commit_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    commit, observed = commit_owner.commit, []
    def after_committed(*args):
        value = commit(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual normal private commit before read-only integrity probes')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(commit_owner, 'commit', after_committed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    data = workflow.authoring.candidates.record(ref)
    intent = data['commit_intent']
    inputs = workflow.store.get(rid, key + '/candidate-commit-input')
    original_pointer = workflow.store.get(rid, key + '/candidate-commit-intent')
    original_result = workflow.store.get(rid, key + '/candidate-commit')
    controller = commit_owner.controller(workflow.authoring.candidates, ref)
    head, index = git(workflow.project, 'rev-parse', 'HEAD'), (workflow.project / '.git/index').read_bytes()
    alternatives = {}
    for label in ('message', 'date', 'tree'):
        alternate = {**intent, 'ref': f'refs/aa2/{rid}/integrity-probe/{ref.id}/{label}', 'before': ''}
        if label == 'message':
            alternate['message'] = intent['message'] + 'Different controller message\n'
        elif label == 'date':
            alternate['date'] = (datetime.fromisoformat(intent['date']) + timedelta(seconds=1)).isoformat()
        else:
            alternate['tree'] = controller.tree(data['baseline']['commit'])
            assert alternate['tree'] != intent['tree']
        replacement_commit = controller.commit(alternate)
        controller.require_commit(alternate, replacement_commit)
        alternatives[label] = (alternate, replacement_commit)
    wrong_tree_intent = {**intent, 'tree': alternatives['tree'][0]['tree']}
    wrong_tree_pointer = workflow.artifacts.put({'version': 1, 'input': digest(inputs), 'intent': wrong_tree_intent},
                                               'candidate_commit_intent')
    readonly = Store(workflow.project, readonly=True)
    artifacts = ArtifactStore(readonly.root, readonly=True)
    candidates = CandidateWorkspace(readonly, None)
    candidates.artifacts = artifacts
    with readonly.connect() as db:
        db.execute('BEGIN')
        assert commit_owner.expected(candidates, db, ref, inputs['before']) == data
    get_db, run_git = readonly.checkpoint_get_db, CandidateGit.run
    for damage in ('missing_ref', 'message', 'date', 'tree', 'intent_artifact'):
        with monkeypatch.context() as fault:
            alternate_commit = '' if damage == 'missing_ref' else alternatives[damage][1] if damage in alternatives else observed[0]
            changed_result = {**original_result, 'commit': alternate_commit}
            if damage == 'tree':
                changed_result['intent'] = wrong_tree_pointer
            def replacement_row(db, run, name, *args, **kwargs):
                if run == rid and name == key + '/candidate-commit' and damage in {'message', 'date', 'tree'}:
                    return deepcopy(changed_result)
                if run == rid and name == key + '/candidate-commit-intent' and damage == 'tree':
                    return wrong_tree_pointer
                return get_db(db, run, name, *args, **kwargs)
            def replacement_ref(self, *args, **kwargs):
                if args == ('for-each-ref', '--format=%(objectname)', intent['ref']):
                    return alternate_commit.encode() + (b'\n' if alternate_commit else b'')
                return run_git(self, *args, **kwargs)
            read = artifacts.read
            def absent_intent(pointer):
                if damage == 'intent_artifact' and pointer == original_pointer:
                    raise OSError('Unavailable original immutable fixed-intent artifact')
                return read(pointer)
            fault.setattr(readonly, 'checkpoint_get_db', replacement_row)
            fault.setattr(CandidateGit, 'run', replacement_ref)
            fault.setattr(artifacts, 'read', absent_intent)
            try:
                with pytest.raises((StateConflict, OSError)):
                    with readonly.connect() as db:
                        db.execute('BEGIN')
                        commit_owner.expected(candidates, db, ref, inputs['before'])
            except BaseException as exc:
                raise AssertionError('Private commit integrity target: ' + damage) from exc
    assert git(workflow.project, 'rev-parse', 'HEAD') == head
    assert (workflow.project / '.git/index').read_bytes() == index
    assert workflow.store.get(rid, key + '/candidate-commit') == original_result
    assert controller.run('for-each-ref', '--format=%(objectname)', intent['ref']).decode().strip() == observed[0]
    assert len(calls) == len(commands) == 1
