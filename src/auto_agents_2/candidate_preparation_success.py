"""One atomic normal task/progress publication from the original proved source."""
from copy import deepcopy
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX
from .candidate_preparation_review import ReviewCall
from .candidate_workspace import CandidateRef, source_identity_scope
from .convergence import Convergence
from .faults import StateConflict
from .models import CheckResult, parse_plan
from .replanning import check_criteria
from .review_evidence import ReviewEvidence, consumer_key
from .util import digest


def entry(engine, rid, task, plan, saved, context):
    """Discover retained initial owners independently of a deletable task slot."""
    from .candidate_environment_prerequisite import require
    with engine.store.connect() as db:
        db.execute('BEGIN')
        owners = []
        for name, body in engine.store.checkpoint_rows_db(db, rid, prefix=PREFIX):
            if not name.endswith('/input'):
                continue
            spec = body.get('input', {}).get('candidate_record', {}).get('spec', {})
            if spec.get('task') == task.id and spec.get('purpose') == 'implementation':
                owners.append((name.removesuffix('/input'), body))
        if not owners:
            return None
        if len(owners) != 1:
            raise StateConflict('Task has multiple unresolved initial preparation owners')
        key, body = owners[0]
        ref = CandidateRef.model_validate(body['input']['candidate'])
        if key != PREFIX + ref.id or ref.run != rid or require(engine, ref, key, db=db) != body:
            raise StateConflict('Task lost its independent original preparation input')
        current = engine.store.checkpoint_get_db(db, rid, 'develop/task/' + task.id)
        if current != saved or saved.get('candidate') != ref.model_dump():
            raise StateConflict('Original preparation task consumer was lost or replaced; do not author again')
        completed = engine.store.checkpoint_get_db(db, rid, key + '/task-success') is not None
        if saved.get('commit') and not completed:
            raise StateConflict('Accepted preparation consumer lost its immutable terminal producer')
    if completed:
        return require_completed(engine, rid, task, plan, saved, context)
    return None


def expected(engine, db, ref):
    """Reconstruct only original inputs and the normal comparable observation."""
    from .candidate_preparation_task import task_projection
    store, key, candidates = engine.store, PREFIX + ref.id, engine.authoring.candidates
    failure = store.checkpoint_get_db(db, ref.run, key + '/input')
    reservation = store.checkpoint_get_db(db, ref.run, key + '/revalidation-input')
    original = failure['input']['candidate_record']
    plan = parse_plan(failure['input']['controls']['plan'])
    tasks = [task for task in plan.tasks if task.id == original['spec']['task']]
    if len(tasks) != 1:
        raise StateConflict('Preparation success lost its original task')
    task = tasks[0]
    operation, owner = 'develop/task/' + task.id, task.origin_id or task.id
    before = task_projection(candidates, db, ref, failure)[operation]
    commit_input = store.checkpoint_get_db(db, ref.run, key + '/candidate-commit-input')
    from .candidate_preparation_commit import expected as committed_image
    candidate = committed_image(candidates, db, ref, commit_input['before'])
    checked = store.checkpoint_get_db(db, ref.run, key + '/task-checks')
    inputs = store.checkpoint_get_db(db, ref.run, key + '/task-checks-input')
    if (before.get('recovery_permit') or candidate['status'] != 'COMMITTED'
            or candidate['spec']['purpose'] != 'implementation'
            or candidate.get('initialization') or candidate.get('parent')
            or before['candidate'] != ref.model_dump() or before['checks'] != checked['checks']
            or before['review'].get('approved') is not True):
        raise StateConflict('Preparation success needs its original privately committed normal task')
    budget = reservation['controls']['rounds/' + owner]
    prior_checkpoint = reservation['controls'].get('automation/progress/' + owner)
    prior = prior_checkpoint if prior_checkpoint is not None else (
        {'stalled': budget['stalled']} if budget.get('stalled') else {})
    token = before.get('observation_id', ['implementation', owner, budget['round']])
    receipt_key = 'automation/observations/' + owner + '/' + digest(token)
    if receipt_key in reservation['controls']:
        raise StateConflict('Original preparation round already has a different progress observation')
    from .builds import verification_commands
    commands = verification_commands(task.checks, Path(ref.source), plan.runtime_prepare)
    checks = [CheckResult.model_validate(row) for row in checked['checks']]
    environment = inputs['environment']['environment']
    with source_identity_scope(ref, original['spec']['sensitive_paths'], original['placeholders']):
        observation = {'criteria': check_criteria(commands, checks, inputs['source_hash'], environment['fingerprint']),
            'progress_criteria': check_criteria(commands, checks, inputs['source_hash'], environment['fingerprint'], process_exit=True),
            'source_hash': inputs['source_hash'], 'environment_hash': environment['fingerprint'], 'comparable': True}
    value = {'version': 1, 'candidate': ref.model_dump(), 'candidate_record': candidate,
        'task': task.model_dump(), 'plan': digest(plan.model_dump()), 'consumer': before,
        'state': reservation['controls']['task_state/' + task.id], 'budget': budget,
        'prior': prior_checkpoint, 'token': token, 'observation': observation,
        'checks': checked, 'review': store.checkpoint_get_db(db, ref.run, key + '/task-review')}
    measured, decision = Convergence.comparable_state(prior, observation, True, canonical=True, legacy_missing=True)
    state = {**measured, 'observations': prior.get('observations', 0) + 1, 'last': decision}
    after_budget = {**budget, 'stalled': state.get('stalled', 0)}
    progress = {'token': token, 'valid': True, 'decision': decision, 'state': state,
        'budget_before': budget, 'budget_after': after_budget, 'approved': True, 'phase': 'checks',
        'context': {'candidate_preparation_success': key, 'input': digest(value)}, 'observation': observation}
    consumer = {**before, 'phase': 'accepted', 'commit': candidate['commit']}
    after_state = {**value['state'], 'implementation': 'accepted', 'evidence': 'valid'}
    result = {'version': 1, 'input': digest(value), 'consumer': consumer, 'state': after_state, 'progress': progress}
    pairs = {operation: (before, consumer), 'task_state/' + task.id: (value['state'], after_state),
        'rounds/' + owner: (budget, after_budget), 'automation/progress/' + owner: (prior_checkpoint, state),
        receipt_key: (None, progress)}
    return value, result, pairs


def projection(engine, db, ref):
    """Exact own postimages only; no current budgets can become new preimages."""
    key, store = PREFIX + ref.id, engine.store
    result = store.checkpoint_get_db(db, ref.run, key + '/task-success')
    if result is None:
        return {}
    value, expected_result, pairs = expected(engine, db, ref)
    task = parse_plan(store.checkpoint_get_db(db, ref.run, 'plan')).tasks
    selected = [row for row in task if row.id == value['task']['id']]
    if (len(selected) != 1 or selected[0].model_dump() != value['task']
            or store.checkpoint_get_db(db, ref.run, key + '/task-success-input') != value
            or result != expected_result
            or any(store.checkpoint_get_db(db, ref.run, name) != after for name, (_, after) in pairs.items())
            or store.checkpoint_get_db(db, ref.run, consumer_key(selected[0])) != {
                'phase': 'consumed', 'observation': digest(value['consumer']['checks'])}):
        raise StateConflict('Completed preparation lost its exact task/progress publication')
    return pairs


def _call(engine, rid, task, plan, saved, context):
    from .environment import Environment
    ref = CandidateRef.model_validate(saved['candidate'])
    raw = engine.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    return ReviewCall(engine, rid, task, plan, saved, environment, context,
                      engine.store.get(rid, PREFIX + ref.id + '/task-review-input'))


def require_completed(engine, rid, task, plan, saved, context):
    with engine.store.connect() as db:
        db.execute('BEGIN')
        return require_completed_db(engine, db, rid, task, plan, saved, context)


def require_completed_db(engine, db, rid, task, plan, saved, context):
    """Consume the same complete proof inside a caller's final transaction."""
    from .candidate_preparation_acceptance import require_protection
    call = _call(engine, rid, task, plan, saved, context)
    call.guard(db)
    pairs = projection(engine, db, call.ref)
    if pairs.get('develop/task/' + task.id, (None, None))[1] != saved:
        raise StateConflict('Preparation success lost its original accepted consumer')
    require_protection(engine, db, call.ref, engine.authoring.candidates.record(call.ref))
    return saved['commit']


def complete(engine, rid, task, plan, saved, context):
    from .candidate_preparation_acceptance import require_protection
    call = _call(engine, rid, task, plan, saved, context)
    store, key = engine.store, call.frame.key
    if store.get(rid, key + '/task-success') is not None:
        return require_completed(engine, rid, task, plan, saved, context)
    with store.connect() as db:
        db.execute('BEGIN')
        call.guard(db)
        value, result, pairs = expected(engine, db, call.ref)
        if saved != value['consumer']:
            raise StateConflict('Preparation success cannot replace the tested/reviewed consumer')
    input_key = key + '/task-success-input'
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        call.guard(db)
        if expected(engine, db, call.ref)[0] != value:
            raise StateConflict('Preparation success input changed')
        existing = store.checkpoint_get_db(db, rid, input_key)
        if existing not in (None, value):
            raise StateConflict('Preparation success cannot refresh its original input')
        if existing is None:
            store._put(db, rid, input_key, value)
    operation, state_key = 'develop/task/' + task.id, 'task_state/' + task.id
    updates = {operation: result['consumer'], state_key: result['state']}
    def publish(db, actual):
        call.guard(db)
        require_protection(engine, db, call.ref, engine.authoring.candidates.record(call.ref))
        if (expected(engine, db, call.ref) != (value, result, pairs) or actual != updates
                or store.checkpoint_get_db(db, rid, input_key) != value
                or store.checkpoint_get_db(db, rid, key + '/task-success') is not None
                or any(store.checkpoint_get_db(db, rid, name) != before for name, (before, _) in pairs.items())
                or store.checkpoint_get_db(db, rid, consumer_key(task)) != {
                    'phase': 'pending', 'observation': digest(saved['checks']), 'checks': saved['checks']}
                or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'):
            raise StateConflict('Preparation success changed before atomic task/progress publication')
        store._event(db, rid, 'automation.progress', {'owner': task.origin_id or task.id,
            'stalled': result['progress']['state'].get('stalled', 0), 'missing': 0,
            'improved': result['progress']['decision'].get('improved', False)})
        return {key + '/task-success': result, **{name: deepcopy(after)
            for name, (_, after) in pairs.items() if name not in updates}}
    ReviewEvidence(store).complete(rid, consumer_key(task), saved['checks'], updates=updates, publication=publish)
    return result['consumer']['commit']
