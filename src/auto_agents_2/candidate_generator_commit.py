"""Bind an accepted inspection to the ordinary private-index commit journal."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from .candidate_workspace import CandidateRef, WorkspaceAccess, directory_identity
from .faults import StateConflict
from .util import digest
from .workspace import CandidateGit


def controller(candidates, ref):
    return CandidateGit(candidates.store.root.parent, Path(ref.source),
                        candidates.store.root / 'candidate-control' / ref.run / ref.id)


def expected_candidate(candidates, rid, key, before, *, record=None, intent_receipt=None):
    record = record if record is not None else candidates.store.get(rid, key + '/git')
    if record is None:
        return before
    ref = CandidateRef.model_validate(before['ref'])
    git = controller(candidates, ref)
    if (record.get('version') != 1 or record.get('before') != before
            or record.get('acceptance') != candidates.store.get(rid, key + '/acceptance')
            or record.get('repository') != {'path': str(git.git_dir), 'identity': directory_identity(git.git_dir)}
            or record.get('control') != {'path': str(git.control), 'identity': directory_identity(git.control),
                                         'index': str(git.index)}
            or record.get('message') != 'aa2: ' + candidates.store.get(rid, key)['task']['title']):
        raise StateConflict('Inspection commit lost its accepted source or controller repository')
    result = deepcopy(before)
    if record.get('phase') == 'reserved':
        return result
    if record.get('phase') not in {'intent', 'committed'}:
        raise StateConflict('Inspection commit journal has an unknown phase')
    intent = record.get('intent', {})
    reserved = {name: value for name, value in record.items() if name not in {'intent', 'intent_receipt', 'commit'}}
    reserved['phase'] = 'reserved'
    if (record.get('intent_receipt') != (candidates.store.get(rid, key + '/git-intent') if intent_receipt is None else intent_receipt)
            or candidates.artifacts.json(record.get('intent_receipt', {})) != {
                'version': 1, 'input': digest(reserved), 'intent': intent}):
        raise StateConflict('Inspection commit intent changed from its original producer receipt')
    if (set(intent) != {'version', 'seal', 'acceptance', 'tree', 'parents', 'message', 'date', 'ref', 'before'}
            or intent['version'] != 1 or intent['seal'] != ref.seal or intent['acceptance'] != before['acceptance']
            or intent['parents'] != [before['baseline']['commit']] or intent['before'] != ''
            or intent['message'] != record['message'].rstrip('\n') + '\n'
            or intent['ref'] != f'refs/aa2/{rid}/candidates/{ref.id}'):
        raise StateConflict('Inspection commit intent changed its fixed source, parent or private ref')
    try:
        if datetime.fromisoformat(intent['date']).utcoffset().total_seconds() != 0:
            raise ValueError('Commit date must retain the controller UTC timestamp')
    except (ValueError, AttributeError, TypeError):
        raise StateConflict('Inspection commit intent has no fixed controller timestamp') from None
    result['commit_intent'] = intent
    git.require_tree(intent['tree'], before['baseline'], candidates.verify_seal(ref, ref.seal), candidates.artifacts)
    if record['phase'] == 'committed':
        commit = record.get('commit')
        if (not isinstance(commit, str) or not commit or any(c not in '0123456789abcdef' for c in commit)
                or git.tree(commit) != intent['tree']
                or git.run('rev-list', '--parents', '-n', '1', commit).decode().split()[1:] != intent['parents']
                or git.run('for-each-ref', '--format=%(objectname)', intent['ref']).decode().strip() != commit):
            raise StateConflict('Inspection private commit has an unknown Git postimage')
        result.update(status='COMMITTED', commit=commit)
        git.require_commit(intent, commit)
    from .candidate_generator_success import expected_candidate as successful_candidate
    return successful_candidate(candidates, rid, key, result)


def require_inputs(engine, db, rid, key, acceptance, task, plan, context):
    from .candidate_generator_checks import inspection_scope, validate_completed
    from .candidate_generator_recheck import require
    from .candidate_generator_review import require_invocation, require_materials
    store = engine.store
    value = store.checkpoint_get_db(db, rid, key)
    require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
    if (value['task'] != task.model_dump() or value['plan'] != plan.model_dump()
            or store.checkpoint_get_db(db, rid, key + '/acceptance') != acceptance or acceptance['phase'] != 'accepted'
            or store.checkpoint_get_db(db, rid, key + '/review') != acceptance['review']):
        raise StateConflict('Inspection commit inputs changed from their accepted consumers')
    ref, _, checked = validate_completed(engine, rid, key, db=db)
    if checked != acceptance['checks']:
        raise StateConflict('Inspection commit replaced its formal checks')
    with inspection_scope(engine, rid, key):
        engine._task_approval_context(rid, Path(ref.source), context)
        engine._task_design_context(rid, Path(ref.source))
        require_materials(engine, db, rid, key, acceptance['review']['input'], task)
        invocation, authority = require_invocation(engine, rid, acceptance['review'], WorkspaceAccess(
            mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal))
        if invocation != acceptance['review']['invocation'] or authority != acceptance['review']['authority']:
            raise StateConflict('Independent approval changed before private Git consumption')
    return ref


def commit(engine, rid, key, task, plan, context):
    store, candidates = engine.store, engine.authoring.candidates
    acceptance = store.get(rid, key + '/acceptance', {})
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        ref = require_inputs(engine, db, rid, key, acceptance, task, plan, context)
        existing = store.checkpoint_get_db(db, rid, key + '/git')
        if existing is None:
            before = candidates.record(ref)
            git = controller(candidates, ref)
            existing = {'version': 1, 'phase': 'reserved', 'before': before, 'acceptance': acceptance,
                        'repository': {'path': str(git.git_dir), 'identity': directory_identity(git.git_dir)},
                        'control': {'path': str(git.control), 'identity': directory_identity(git.control), 'index': str(git.index)},
                        'message': 'aa2: ' + task.title}
            store._put(db, rid, key + '/git', existing)
        elif existing['phase'] == 'committed':
            if candidates.record(ref) != expected_candidate(candidates, rid, key, existing['before']):
                raise StateConflict('Committed inspection candidate changed')
            return existing['commit']
    def publish(current_ref, after):
        original = store.get(rid, key + '/git')
        intent_receipt = (engine.artifacts.put({'version': 1, 'input': digest(original),
            'intent': after.get('commit_intent')}, 'candidate_commit_intent') if original['phase'] == 'reserved' else None)
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if require_inputs(engine, db, rid, key, acceptance, task, plan, context) != current_ref:
                raise StateConflict('Private commit attempted another candidate')
            old = store.checkpoint_get_db(db, rid, key + '/git')
            if old != original:
                raise StateConflict('Private commit journal changed before its producer publication')
            if old['phase'] == 'reserved':
                if store.checkpoint_get_db(db, rid, key + '/git-intent') is not None:
                    raise StateConflict('Private commit already has another fixed-intent producer')
                updated = {**old, 'phase': 'intent', 'intent': after.get('commit_intent'), 'intent_receipt': intent_receipt}
                # expected_candidate reads the independently published intent;
                # expose it only within this transaction until all checks pass.
                store._put(db, rid, key + '/git-intent', intent_receipt)
            elif old['phase'] == 'intent':
                updated = {**old, 'phase': 'committed', 'commit': after.get('commit')}
            else:
                raise StateConflict('Private commit cannot replace its durable result')
            if after != expected_candidate(candidates, rid, key, old['before'], record=updated,
                                           intent_receipt=intent_receipt if old['phase'] == 'reserved' else old['intent_receipt']):
                raise StateConflict('Private commit attempted an unrelated candidate postimage')
            store._put(db, rid, key + '/git', updated)
            store._put(db, rid, candidates._key(ref.id), after)
    def before_commit(current_ref, data):
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if require_inputs(engine, db, rid, key, acceptance, task, plan, context) != current_ref:
                raise StateConflict('Private commit execution candidate changed')
            record = store.checkpoint_get_db(db, rid, key + '/git')
            if record['phase'] != 'intent' or data != expected_candidate(candidates, rid, key, record['before']):
                raise StateConflict('Private commit execution lost its fixed intent')
    def before_tree(current_ref, data, git):
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if require_inputs(engine, db, rid, key, acceptance, task, plan, context) != current_ref:
                raise StateConflict('Private tree construction candidate changed')
            record = store.checkpoint_get_db(db, rid, key + '/git')
            if (record['control'] != {'path': str(git.control), 'identity': directory_identity(git.control), 'index': str(git.index)}
                    or data != expected_candidate(candidates, rid, key, record['before'])):
                raise StateConflict('Private tree construction lost its original control/index boundary')
    return engine.workspaces.accept_candidate(candidates, ref, acceptance['receipt'], existing['message'],
        publication=publish, before_commit=before_commit, before_tree=before_tree)
