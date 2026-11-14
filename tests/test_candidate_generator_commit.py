"""Ordinary private Git acceptance preserves source and leaves consumers pending."""
from pathlib import Path

import pytest
from test_candidate_generator_recheck import dispatched

from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import git


@pytest.mark.parametrize('fault', [None, 'after_intent', 'after_git', 'commit_publication'])
async def test_generator_inspection_private_commit_preserves_shared_head_index_and_source(tmp_path, monkeypatch, fault):
    import asyncio
    import sqlite3

    from auto_agents_2.workspace import CandidateGit
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False, before_commit=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    head = git(tmp_path, 'rev-parse', 'HEAD')
    index = Path(git(tmp_path, 'rev-parse', '--path-format=absolute', '--git-path', 'index'))
    index_before = index.read_bytes() if index.exists() else None
    counts = engine.store.task_origin_state(rid)
    ref_writes = []
    run_git = CandidateGit.run
    def observed_git(controller, *args, **kwargs):
        if args[:2] == ('update-ref', f'refs/aa2/{rid}/candidates/{original.id}'):
            ref_writes.append(args)
        return run_git(controller, *args, **kwargs)
    monkeypatch.setattr(CandidateGit, 'run', observed_git)
    if fault:
        native_commit = CandidateGit.commit
        put = engine.store._put
        def interrupted(controller, intent):
            if fault == 'after_git':
                native_commit(controller, intent)
            raise asyncio.CancelledError('Private Git intent/result boundary interrupted')
        def rollback(db, run, name, value):
            put(db, run, name, value)
            if name.startswith('workspace-candidate/') and value.get('status') == 'COMMITTED':
                raise sqlite3.IntegrityError('Interrupt private commit consumer publication')
        with monkeypatch.context() as patch:
            if fault == 'commit_publication':
                patch.setattr(engine.store, '_put', rollback)
                error = sqlite3.IntegrityError
            else:
                patch.setattr(CandidateGit, 'commit', interrupted)
                error = asyncio.CancelledError
            with pytest.raises(error):
                await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        partial = engine.store.get(rid, engine.authoring.candidates._key(original.id))
        journal = engine.store.get(rid, partial['generator_recheck'] + '/git')
        assert journal['phase'] == 'intent' and partial['status'] == 'ACCEPTED'
        assert engine.store.get(rid, 'develop/task/T1') == saved and engine.store.task_origin_state(rid) == counts
        async def no_replay(*args, **kwargs):
            pytest.fail('Git reconciliation must reuse author/check/review and runtime evidence')
        monkeypatch.setattr(engine.sandbox, 'spawn', no_replay)
        monkeypatch.setattr(engine.agent, 'invoke', no_replay)
    with pytest.raises(StateConflict, match='private commit retained; task consumer handoff remains pending'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    record = engine.store.get(rid, key + '/git')
    assert record['phase'] == 'committed' and data['status'] == 'COMMITTED'
    assert data['commit'] == record['commit']
    assert git(tmp_path, 'rev-parse', record['intent']['ref']) == record['commit']
    assert git(tmp_path, 'rev-parse', record['commit'] + '^{tree}') == record['intent']['tree']
    assert git(tmp_path, 'show', record['commit'] + ':package-lock.json') == (Path(original.source) / 'package-lock.json').read_text().strip()
    assert git(tmp_path, 'rev-parse', 'HEAD') == head
    assert (index.read_bytes() if index.exists() else None) == index_before
    assert data['ref']['source'] == original.source and data['ref']['directory_identity'] == original.directory_identity
    assert data['spec'] == record['before']['spec'] and data['writer'] == record['before']['writer']
    assert data['author_seal'] == record['before']['author_seal']
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.store.task_origin_state(rid) == counts
    episode = engine.store.get(rid, key)
    assert engine.store.get(rid, episode['permit_key']) == episode['permit']
    assert not engine.store.get(rid, 'develop/done')
    assert len(ref_writes) == 1
    if fault:
        assert record['intent'] == journal['intent']
    async def forbidden(*args, **kwargs):
        pytest.fail('Private commit replay must not run a command or invoke a provider')
    def no_commit(*args, **kwargs):
        pytest.fail('Completed private commit must reconcile without committing again')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    monkeypatch.setattr(engine.workspaces, 'accept_candidate', no_commit)
    with pytest.raises(StateConflict, match='private commit retained; task consumer handoff remains pending'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert engine.store.get(rid, key + '/git') == record


@pytest.mark.parametrize('drift', ['source', 'permit', 'budget', 'third_ref'])
async def test_private_commit_refuses_changed_controls_or_third_git_postimage(tmp_path, monkeypatch, drift):
    import json

    from auto_agents_2.state_codec import put_wire_db
    from auto_agents_2.workspace import CandidateGit
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False, before_commit=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    original_commit = engine.workspaces.accept_candidate
    native = CandidateGit.commit
    changed = {}
    if drift == 'third_ref':
        def replaced(controller, intent):
            result = native(controller, intent)
            controller.run('update-ref', intent['ref'], base, result)
            changed['ref'] = intent['ref']
            return result
        monkeypatch.setattr(CandidateGit, 'commit', replaced)
    else:
        def intercepted(candidates, ref, acceptance, message, **kwargs):
            guard = kwargs['before_commit']
            def raced(current_ref, data):
                key = data['generator_recheck']
                episode = engine.store.get(rid, key)
                if drift == 'source':
                    (Path(ref.source) / 'calc.py').write_text('preserve concurrent user source\n')
                    changed['source'] = True
                else:
                    name = episode['permit_key'] if drift == 'permit' else 'rounds/unrelated'
                    value = {**engine.store.get(rid, name, {}), 'concurrent': True}
                    with engine.store.connect() as db:
                        put_wire_db(db, rid, name, json.dumps(value))
                    changed[name] = value
                return guard(current_ref, data)
            return original_commit(candidates, ref, acceptance, message, **{**kwargs, 'before_commit': raced})
        monkeypatch.setattr(engine.workspaces, 'accept_candidate', intercepted)
        def forbidden_commit(*args, **kwargs):
            pytest.fail('Changed source/control must be rejected before native Git commit')
        monkeypatch.setattr(CandidateGit, 'commit', forbidden_commit)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    journal = engine.store.get(rid, key + '/git')
    assert changed and journal['phase'] == 'intent' and data['status'] == 'ACCEPTED'
    assert not data.get('commit') and engine.store.get(rid, 'develop/task/T1') == saved
    if drift == 'third_ref':
        assert git(tmp_path, 'rev-parse', changed['ref']) == base
        monkeypatch.setattr(CandidateGit, 'commit', native)
        async def no_replay(*args, **kwargs):
            pytest.fail('Unknown Git postimage must not repeat provider or formal commands')
        monkeypatch.setattr(engine.agent, 'invoke', no_replay)
        monkeypatch.setattr(engine.sandbox, 'spawn', no_replay)
        with pytest.raises(StateConflict):
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        assert git(tmp_path, 'rev-parse', changed['ref']) == base
    else:
        assert git(tmp_path, 'for-each-ref', '--format=%(objectname)', journal['intent']['ref']) == ''
        if drift == 'source':
            assert (Path(original.source) / 'calc.py').read_text() == 'preserve concurrent user source\n'
        else:
            assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('replacement', ['tree', 'message', 'date', 'identity', 'intent_date'])
async def test_completed_private_commit_rejects_coherent_object_replacement_without_writes(tmp_path, monkeypatch, replacement):
    from datetime import datetime, timedelta

    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.workspace import CandidateGit, git_environment
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False, before_commit=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    with pytest.raises(StateConflict, match='private commit retained'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    candidates = engine.authoring.candidates
    data = engine.store.get(rid, candidates._key(original.id))
    ref = CandidateRef.model_validate(data['ref'])
    key = data['generator_recheck']
    record = engine.store.get(rid, key + '/git')
    frozen_intent = engine.store.get(rid, key + '/git-intent')
    controller = CandidateGit(tmp_path, Path(ref.source), engine.store.root / 'candidate-control' / rid / ref.id)
    tree = record['intent']['tree']
    if replacement == 'tree':
        controller.run('read-tree', tree)
        blob = controller.run('hash-object', '-w', '--stdin', raw=b'not in the sealed candidate\n').decode().strip()
        controller.run('update-index', '--add', '--cacheinfo', '100644', blob, 'unowned.txt')
        tree = controller.run('write-tree').decode().strip()
        with pytest.raises(StateConflict, match='complete sealed and inherited membership'):
            controller.require_tree(tree, data['baseline'], candidates.verify_seal(ref, ref.seal), engine.artifacts)
    date = record['intent']['date']
    if replacement in {'date', 'intent_date'}:
        date = (datetime.fromisoformat(date) + timedelta(seconds=60)).isoformat()
    message = 'unreviewed commit message\n' if replacement == 'message' else record['intent']['message']
    author = 'other-controller' if replacement == 'identity' else 'aa2'
    argv = ['-c', 'user.name=' + author, '-c', 'user.email=aa2@localhost', 'commit-tree', tree]
    for parent in record['intent']['parents']:
        argv += ['-p', parent]
    changed_commit = controller.run(*argv, raw=message.encode(), env={**git_environment(),
        'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date}).decode().strip()
    assert changed_commit != record['commit']
    controller.run('update-ref', record['intent']['ref'], changed_commit, record['commit'])
    record['commit'] = data['commit'] = changed_commit
    if replacement == 'tree':
        record['intent']['tree'] = data['commit_intent']['tree'] = tree
    if replacement == 'intent_date':
        record['intent']['date'] = data['commit_intent']['date'] = date
    engine.store.checkpoints(rid, {key + '/git': record, candidates._key(ref.id): data})
    head = git(tmp_path, 'rev-parse', 'HEAD')
    index = Path(git(tmp_path, 'rev-parse', '--path-format=absolute', '--git-path', 'index'))
    index_before = index.read_bytes()
    def no_git_writes(*args, **kwargs):
        pytest.fail('Completed commit verification must not build a tree or commit again')
    async def no_execution(*args, **kwargs):
        pytest.fail('Completed commit evidence replacement must not rerun provider/checks')
    monkeypatch.setattr(CandidateGit, 'build_tree', no_git_writes)
    monkeypatch.setattr(CandidateGit, 'commit', no_git_writes)
    monkeypatch.setattr(engine.agent, 'invoke', no_execution)
    monkeypatch.setattr(engine.sandbox, 'spawn', no_execution)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert engine.store.get(rid, key + '/git') == record
    assert engine.store.get(rid, candidates._key(ref.id)) == data
    assert engine.store.get(rid, key + '/git-intent') == frozen_intent
    assert git(tmp_path, 'rev-parse', record['intent']['ref']) == changed_commit
    assert git(tmp_path, 'rev-parse', 'HEAD') == head and index.read_bytes() == index_before
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
