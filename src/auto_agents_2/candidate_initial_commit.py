"""Exact private Git handoff of one approved initial-resolver repair."""
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from .candidate_initial_acceptance import reviewed_scope
from .candidate_initial_repair import ANCHOR
from .candidate_workspace import CandidateRef, directory_identity
from .faults import StateConflict
from .util import digest
from .workspace import CandidateGit

_scope = ContextVar('initial_repair_private_commit', default=None)


def _key(record):
    return record['consumer']['initial_resolution_repair'] + '/private-commit'


def _controller(candidates, ref, *, readonly=False):
    return CandidateGit(candidates.store.root.parent, Path(ref.source),
        candidates.store.root / 'candidate-control' / ref.run / ref.id, readonly=readonly)


def _input(git, record, before):
    return {'version': 1, 'owner': digest(record), 'candidate': before['ref'], 'before': before,
            'message': 'aa2: ' + record['inputs']['task']['title'],
            'repository': {'path': str(git.git_dir), 'identity': directory_identity(git.git_dir)},
            'control': {'path': str(git.control), 'identity': directory_identity(git.control), 'index': str(git.index)}}


def _intent(git, candidates, ref, inputs, intent):
    if (set(intent) != {'version', 'seal', 'acceptance', 'tree', 'parents', 'message', 'date', 'ref', 'before'}
            or intent['version'] != 1 or intent['seal'] != ref.seal
            or intent['acceptance'] != inputs['before']['acceptance']
            or intent['parents'] != [inputs['before']['baseline']['commit']]
            or intent['message'] != inputs['message'].rstrip('\n') + '\n'
            or intent['ref'] != f'refs/aa2/{ref.run}/candidates/{ref.id}' or intent['before'] != ''
            or datetime.fromisoformat(intent['date']).utcoffset().total_seconds() != 0):
        raise StateConflict('Initial repair private Git intent differs from its exact approved source')
    seal = candidates.verify_seal(ref, ref.seal)
    git.require_tree(intent['tree'], inputs['before']['baseline'], seal, candidates.artifacts)
    git.require_checkout_bytes(intent['tree'], seal)
    return {'version': 1, 'input': digest(inputs), 'intent': intent}


def _ref(git, intent):
    return git.run('for-each-ref', '--format=%(objectname)', intent['ref']).decode().strip()


def candidate_image(candidates, db, rid, record, before):
    store, key = candidates.store, _key(record)
    inputs = store.checkpoint_get_db(db, rid, key + '/input')
    journal = store.checkpoint_get_db(db, rid, key + '/intent')
    completed = store.checkpoint_get_db(db, rid, key + '/complete')
    if inputs is None:
        if journal is not None or completed is not None:
            raise StateConflict('Initial repair private Git lost its exact accepted input')
        return before
    try:
        ref = CandidateRef.model_validate(before['ref'])
        git = _controller(candidates, ref, readonly=True)
        if before['status'] != 'ACCEPTED' or inputs != _input(git, record, before):
            raise StateConflict('Initial repair private Git lost its accepted task or repository')
        if journal is None:
            if completed is not None:
                raise StateConflict('Initial repair completed private Git lost its fixed intent')
            return before
        intent = journal['intent']
        if journal != _intent(git, candidates, ref, inputs, intent):
            raise StateConflict('Initial repair private Git lost its original fixed intent')
        result = {**before, 'commit_intent': intent}
        if completed is not None:
            commit = completed['commit']
            if (completed != {'version': 1, 'intent': digest(journal), 'commit': commit}
                    or _ref(git, intent) != commit):
                raise StateConflict('Initial repair committed private ref changed')
            git.require_commit(intent, commit)
            result.update(status='COMMITTED', commit=commit)
        return result
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair private Git evidence is missing or corrupt') from exc


def require_own_close(candidates, ref, *, publication, before_tree, before_commit):
    baseline = candidates.artifacts.json(ref.baseline)
    if not (baseline.get('contracts', {}).get(ANCHOR)
            or candidates.store.get(ref.run, 'candidate-initial-repair-candidate/' + ref.id) is not None):
        return
    owned = _scope.get()
    if (owned is None or owned != (candidates.store.root, ref, publication, before_tree, before_commit)
            or any(callback is None for callback in (publication, before_tree, before_commit))):
        raise StateConflict('Initial repair requires its exact owned private Git handoff')


def commit(engine, rid, record, environment, context, checks, reviewed, acceptance):
    """Use the normal private index/ref once and reconcile exact interrupted Git."""
    from .candidate_initial_acceptance import candidate_image as acceptance_image
    with reviewed_scope(engine, rid, record, environment, context, checks, reviewed) as (frame, guard):
        ref, candidates, store = frame.ref, engine.authoring.candidates, engine.store
        key, candidate_key = _key(record), candidates._key(ref.id)
        git = _controller(candidates, ref)
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = guard(db)
            execution = store.checkpoint_get_db(db, rid, record['consumer']['initial_resolution_repair']
                                               + '/execution-authorization')['after']
            accepted = acceptance_image(candidates, db, rid, record, execution, include_git=False)
            if accepted['status'] != 'ACCEPTED' or accepted['acceptance'] != acceptance:
                raise StateConflict('Initial repair private Git needs the exact successful acceptance')
            inputs = _input(git, record, accepted)
            former = store.checkpoint_get_db(db, rid, key + '/input')
            if former is None:
                if current != accepted:
                    raise StateConflict('Initial repair private Git already has unknown work')
                store._put(db, rid, key + '/input', inputs)
            elif former != inputs:
                raise StateConflict('Initial repair cannot replace its original private Git inputs')
            if current['status'] == 'COMMITTED':
                return current['commit']

        def before_tree(current_ref, data, controller):
            with store.connect() as db:
                db.execute('BEGIN')
                if (current_ref != ref or guard(db) != data
                        or store.checkpoint_get_db(db, rid, key + '/input') != inputs
                        or _input(controller, record, accepted) != inputs):
                    raise StateConflict('Initial repair private Git ownership changed before tree/ref update')

        def before_commit(current_ref, data):
            before_tree(current_ref, data, git)

        def publish(current_ref, after):
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                before = guard(db)
                if (current_ref != ref or store.checkpoint_get_db(db, rid, key + '/input') != inputs
                        or before['status'] != 'ACCEPTED'):
                    raise StateConflict('Initial repair private Git lost its publication owner')
                journal = store.checkpoint_get_db(db, rid, key + '/intent')
                if journal is None:
                    if before != accepted or 'commit' in after:
                        raise StateConflict('Initial repair private Git cannot publish unreserved work')
                    journal = _intent(git, candidates, ref, inputs, after['commit_intent'])
                    if _ref(git, journal['intent']):
                        raise StateConflict('Initial repair private ref unexpectedly exists before intent')
                    store._put(db, rid, key + '/intent', journal)
                elif after.get('commit_intent') != journal['intent'] or not after.get('commit'):
                    raise StateConflict('Initial repair private Git cannot replace its existing intent')
                if after.get('commit'):
                    if store.checkpoint_get_db(db, rid, key + '/complete') is not None:
                        raise StateConflict('Initial repair private Git completion already exists')
                    store._put(db, rid, key + '/complete', {'version': 1, 'intent': digest(journal),
                        'commit': after['commit']})
                if candidate_image(candidates, db, rid, record, accepted) != after:
                    raise StateConflict('Initial repair normal private Git attempted a different candidate postimage')
                store._put(db, rid, candidate_key, after)

        journal = store.get(rid, key + '/intent')
        if journal is not None:
            observed = _ref(git, journal['intent'])
            if observed:
                git.require_commit(journal['intent'], observed)
                publish(ref, {**candidates.record(ref), 'status': 'COMMITTED', 'commit': observed})
                return observed
        token = _scope.set((store.root, ref, publish, before_tree, before_commit))
        try:
            return engine.workspaces.accept_candidate(candidates, ref, acceptance, inputs['message'],
                publication=publish, before_tree=before_tree, before_commit=before_commit)
        finally:
            _scope.reset(token)
