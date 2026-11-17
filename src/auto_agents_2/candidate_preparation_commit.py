"""Use the ordinary fixed-intent private Git publication for accepted preparation."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_preparation_review import ReviewCall
from .candidate_workspace import CandidateRef, directory_identity
from .faults import StateConflict
from .models import parse_plan
from .util import digest
from .workspace import CandidateGit


def controller(candidates, ref, *, readonly=False):
    return CandidateGit(candidates.store.root.parent, Path(ref.source),
                        candidates.store.root / 'candidate-control' / ref.run / ref.id, readonly=readonly)


def expected(candidates, db, ref, before):
    store, key = candidates.store, PREFIX + ref.id
    inputs = store.checkpoint_get_db(db, ref.run, key + '/candidate-commit-input')
    pointer = store.checkpoint_get_db(db, ref.run, key + '/candidate-commit-intent')
    completed = store.checkpoint_get_db(db, ref.run, key + '/candidate-commit')
    if inputs is None:
        if pointer is not None or completed is not None:
            raise StateConflict('Preparation commit lost its original input')
        return before
    git = controller(candidates, ref, readonly=True)
    failure = store.checkpoint_get_db(db, ref.run, key + '/input')
    plan = parse_plan(failure['input']['controls']['plan'])
    tasks = [task for task in plan.tasks if task.id == before['spec']['task']]
    if len(tasks) != 1 or inputs != {'version': 1, 'candidate': ref.model_dump(), 'before': before,
            'acceptance': before['acceptance'], 'message': 'aa2: ' + tasks[0].title,
            'repository': {'path': str(git.git_dir), 'identity': directory_identity(git.git_dir)},
            'control': {'path': str(git.control), 'identity': directory_identity(git.control), 'index': str(git.index)}}:
        raise StateConflict('Preparation commit repository/control/accepted input changed')
    if pointer is None:
        if completed is not None:
            raise StateConflict('Completed preparation commit lost its fixed intent')
        return before
    proof = candidates.artifacts.json(pointer)
    intent = proof['intent']
    if (proof != {'version': 1, 'input': digest(inputs), 'intent': intent}
            or set(intent) != {'version', 'seal', 'acceptance', 'tree', 'parents', 'message', 'date', 'ref', 'before'}
            or intent['version'] != 1 or intent['seal'] != ref.seal or intent['acceptance'] != before['acceptance']
            or intent['parents'] != [before['baseline']['commit']] or intent['before'] != ''
            or intent['message'] != inputs['message'].rstrip('\n') + '\n'
            or intent['ref'] != f'refs/aa2/{ref.run}/candidates/{ref.id}'):
        raise StateConflict('Preparation commit changed its exact fixed intent')
    try:
        if datetime.fromisoformat(intent['date']).utcoffset().total_seconds() != 0:
            raise ValueError('Expected fixed UTC date')
    except (ValueError, TypeError, AttributeError):
        raise StateConflict('Preparation commit has no fixed controller date') from None
    seal = candidates.verify_seal(ref, ref.seal)
    git.require_tree(intent['tree'], before['baseline'], seal, candidates.artifacts)
    git.require_checkout_bytes(intent['tree'], seal)
    result = {**deepcopy(before), 'commit_intent': intent}
    if completed is not None:
        commit = completed['commit']
        if completed != {'version': 1, 'input': digest(inputs), 'intent': pointer, 'commit': commit}:
            raise StateConflict('Completed preparation commit changed its original producer')
        if git.run('for-each-ref', '--format=%(objectname)', intent['ref']).decode().strip() != commit:
            raise StateConflict('Preparation private ref was deleted or replaced')
        git.require_commit(intent, commit)
        result.update(status='COMMITTED', commit=commit)
    return result


def commit(engine, rid, task, plan, saved, environment, context):
    from .candidate_preparation_gates import candidate_postimage
    ref = CandidateRef.model_validate(saved['candidate'])
    key, store, candidates = PREFIX + ref.id, engine.store, engine.authoring.candidates
    call = ReviewCall(engine, rid, task, plan, saved, environment, context, store.get(rid, key + '/task-review-input'))
    git = controller(candidates, ref)
    message = 'aa2: ' + task.title
    with store.connect() as db:
        db.execute('BEGIN')
        call.guard(db)
        gated = candidate_postimage(candidates, db, ref, call.frame.input['candidate_record'], acceptance=False)
        from .candidate_preparation_acceptance import accepted_postimage
        accepted = accepted_postimage(candidates, db, ref, gated, commit=False)
        original_plan = parse_plan(call.frame.input['controls']['plan'])
        if plan != original_plan or [t.model_dump() for t in original_plan.tasks if t.id == task.id] != [task.model_dump()]:
            raise StateConflict('Preparation commit changed its original task/plan')
        inputs = {'version': 1, 'candidate': ref.model_dump(), 'before': accepted,
            'acceptance': accepted['acceptance'], 'message': message,
            'repository': {'path': str(git.git_dir), 'identity': directory_identity(git.git_dir)},
            'control': {'path': str(git.control), 'identity': directory_identity(git.control), 'index': str(git.index)}}
        existing = store.checkpoint_get_db(db, rid, key + '/candidate-commit-input')
        if existing is not None and existing != inputs:
            raise StateConflict('Preparation commit cannot refresh its accepted input')
        if store.checkpoint_get_db(db, rid, key + '/candidate-commit') is not None:
            after = expected(candidates, db, ref, accepted)
            if store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != after:
                raise StateConflict('Completed preparation commit lost its actual candidate postimage')
            return after['commit']
    if existing is None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            call.guard(db)
            if store.checkpoint_get_db(db, rid, key + '/candidate-commit-input') is not None:
                raise StateConflict('Preparation commit already has an original input')
            store._put(db, rid, key + '/candidate-commit-input', inputs)
    def before_tree(current_ref, data, actual_git):
        with store.connect() as db:
            db.execute('BEGIN')
            call.guard(db)
            if (current_ref != ref or data != expected(candidates, db, ref, accepted)
                    or directory_identity(actual_git.control) != inputs['control']['identity']
                    or directory_identity(actual_git.git_dir) != inputs['repository']['identity']):
                raise StateConflict('Preparation private-index tree build lost its original boundary')
    def before_commit(current_ref, data):
        before_tree(current_ref, data, git)
    def publish(current_ref, after):
        before = candidates.record(ref)
        intent_pointer = store.get(rid, key + '/candidate-commit-intent')
        if intent_pointer is None:
            body = {'version': 1, 'input': digest(inputs), 'intent': after.get('commit_intent')}
            intent_pointer = engine.artifacts.reference(body, 'candidate_commit_intent')
            with store.connect() as db:
                db.execute('BEGIN')
                registered = _registered(engine, db, rid, intent_pointer, body)
            if not registered and engine.artifacts.put(body, 'candidate_commit_intent') != intent_pointer:
                raise StateConflict('Preparation fixed intent changed its bytes')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            call.guard(db)
            if (current_ref != ref or store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != before
                    or store.checkpoint_get_db(db, rid, key + '/candidate-commit-input') != inputs):
                raise StateConflict('Preparation commit changed before journal publication')
            known_intent = store.checkpoint_get_db(db, rid, key + '/candidate-commit-intent')
            if known_intent is None:
                store._put(db, rid, key + '/candidate-commit-intent', intent_pointer)
            elif known_intent != intent_pointer:
                raise StateConflict('Preparation commit replaced its original intent')
            if after.get('commit'):
                result = {'version': 1, 'input': digest(inputs), 'intent': intent_pointer, 'commit': after['commit']}
                store._put(db, rid, key + '/candidate-commit', result)
            if after != expected(candidates, db, ref, accepted):
                raise StateConflict('Preparation Git attempted an unrelated candidate postimage')
            store._put(db, rid, candidates._key(ref.id), after)
    intent_pointer = store.get(rid, key + '/candidate-commit-intent')
    if intent_pointer is not None:
        intent = engine.artifacts.json(intent_pointer)['intent']
        actual = git.run('for-each-ref', '--format=%(objectname)', intent['ref']).decode().strip()
        if actual:
            git.require_commit(intent, actual)
            publish(ref, {**candidates.record(ref), 'status': 'COMMITTED', 'commit': actual})
            return actual
    return engine.workspaces.accept_candidate(candidates, ref, accepted['acceptance'], message,
        publication=publish, before_tree=before_tree, before_commit=before_commit)


def resume(engine, rid, task, plan, saved, context):
    """Route accepted/intent-bearing reentry before the ordinary commit shortcut."""
    from .candidate_environment_metadata import completed_environment
    from .environment import Environment
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    with engine.store.connect() as db:
        db.execute('BEGIN')
        failure = engine.store.checkpoint_get_db(db, rid, key + '/input')
        completion = completed_environment(engine.authoring.candidates, db, ref, failure)
        if completion is None or engine.store.checkpoint_get_db(db, rid, 'candidate-environment/' + ref.id) != completion:
            raise StateConflict('Accepted preparation lost its exact completed environment; do not reinstall')
        raw = completion['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    return commit(engine, rid, task, plan, saved, environment, context)
