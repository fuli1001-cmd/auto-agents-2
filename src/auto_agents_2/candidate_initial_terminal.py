"""Atomic publication of the normal task outcome for a proved initial repair."""
from copy import deepcopy

from .candidate_initial_acceptance import candidate_image, reviewed_scope
from .candidate_workspace import CandidateRef
from .convergence import Convergence
from .faults import StateConflict
from .issues import IssueLedger
from .models import CheckResult
from .replanning import check_criteria
from .review_evidence import ReviewEvidence, consumer_key
from .util import digest


def _root(record):
    return record['consumer']['initial_resolution_repair']


def _task_updates(engine, rid, task, record, current, checks, reviewed, commit):
    controls = record['inputs']
    task_key, state_key = controls['source']['task_key'], controls['source']['state_key']
    after = {**current, 'checks': checks['checks'], 'review': reviewed['review'],
             'phase': 'accepted', 'commit': commit}
    state = {**record['state'], 'implementation': 'accepted', 'evidence': 'valid'}
    outcome = {'status': 'verified', 'commit': commit, 'source_hash': current['source_hash'], 'evidence': task_key}
    permits = engine.recovery_policy.task_outcome_updates(rid, after, task.id, outcome,
        permit_snapshot=(controls['permit_key'], controls['permit']),
        cycle_snapshot=(controls['cycle_key'], controls['cycle']))
    if (set(permits) != {controls['permit_key'], controls['cycle_key']}
            or permits[controls['permit_key']]['phase'] != 'completed'
            or permits[controls['cycle_key']]['phase'] != 'completed'):
        raise StateConflict('Initial repair terminal needs the normal exact task permit and cycle outcome')
    return {task_key: after, state_key: state, **permits}


def _progress(engine, db, rid, record, frame, checked, environment):
    store = engine.store
    owner = record['spec']['origin']
    origin_state = record['origin_state']
    round_key, progress_key = 'rounds/' + owner, 'automation/progress/' + owner
    task_key = record['inputs']['source']['task_key']
    saved = store.checkpoint_get_db(db, rid, task_key)
    token = saved['observation_id']
    receipt_key = 'automation/observations/' + owner + '/' + digest(token)
    budget = origin_state['budgets'][owner]
    if (store.checkpoint_get_db(db, rid, round_key) != budget
            or store.checkpoint_get_db(db, rid, receipt_key) is not None):
        raise StateConflict('Initial repair cannot reuse an existing progress receipt or change its round')
    prior = store.checkpoint_get_db(db, rid, progress_key)
    baseline = prior if prior is not None else ({'stalled': budget['stalled']} if budget.get('stalled') else {})
    results = [CheckResult.model_validate(row) for row in checked['checks']]
    checks = frame.check_frame.checks
    issues = IssueLedger(store, engine.artifacts).check_updates(rid, owner, checks, results, frame.work, environment,
        previous=deepcopy(store.checkpoint_get_db(db, rid, 'issues') or {}))
    rows = issues['recovery/observations/' + owner]
    if not rows or any(not row['valid'] or not row['passed'] for row in rows):
        raise StateConflict('Initial repair success cannot publish unpassed or incomplete verification')
    source = saved['source_hash']
    evidence = {'criteria': check_criteria(checks, results, source, environment.fingerprint),
                'progress_criteria': check_criteria(checks, results, source, environment.fingerprint, process_exit=True),
                'source_hash': source, 'environment_hash': environment.fingerprint, 'comparable': True}
    measured, decision = Convergence.comparable_state(baseline, evidence, True, canonical=True)
    state = {**measured, 'observations': baseline.get('observations', 0) + 1, 'last': decision}
    after_budget = {**budget, 'stalled': state.get('stalled', 0)}
    receipt = {'token': token, 'valid': True, 'decision': decision, 'state': state,
        'budget_before': budget, 'budget_after': after_budget, 'approved': True, 'phase': 'checks',
        'context': {'initial_resolution_repair': _root(record)}, 'observation': evidence}
    store._event(db, rid, 'automation.progress', {'owner': owner, 'stalled': after_budget['stalled'],
        'missing': state['missing'], 'improved': decision.get('improved', False)})
    return receipt, {**issues, round_key: after_budget, progress_key: state, receipt_key: receipt,
                     'replanning/evidence/task/' + owner: evidence}


def _identity(record, context, after, checks, reviewed, committed):
    return {'version': 1, 'owner': digest(record), 'context': digest(context),
        'updates': after, 'checks': digest(checks), 'review': digest(reviewed), 'commit': digest(committed)}


def success(engine, rid, task, record, environment, context, checked, reviewed, commit):
    store = engine.store
    key = _root(record)
    task_key = record['inputs']['source']['task_key']
    current = store.get(rid, task_key)
    updates = _task_updates(engine, rid, task, record, current, checked, reviewed, commit)
    review_key = consumer_key(task)
    observation = digest(checked['checks'])
    with reviewed_scope(engine, rid, record, environment, context, checked, reviewed) as (frame, guard):
        def publication(db, proposed):
            data = guard(db)
            committed = store.checkpoint_get_db(db, rid, key + '/private-commit/complete')
            if (frame.task != task or data.get('status') != 'COMMITTED' or data.get('commit') != commit
                    or not committed or committed['commit'] != commit
                    or store.checkpoint_get_db(db, rid, task_key) != current
                    or proposed != updates or store.checkpoint_get_db(db, rid, key + '/terminal-success') is not None
                    or store.checkpoint_get_db(db, rid, review_key) != {
                        'phase': 'pending', 'observation': observation, 'checks': checked['checks']}):
                raise StateConflict('Initial repair task, private Git or review evidence changed before terminal publication')
            progress, extra = _progress(engine, db, rid, record, frame, checked, environment)
            result = {**_identity(record, context, proposed, checked, reviewed, committed), 'progress': digest(progress)}
            return {**extra, key + '/terminal-success': result}

        ReviewEvidence(store).complete(rid, review_key, checked['checks'], updates=updates,
            source_candidate=current['candidate'], publication=publication)
    return commit


def reenter(engine, rid, task, base, plan, context, saved):
    """Check the durable result before any repaired task can attempt another call."""
    store = engine.store
    root = saved.get('initial_resolution_repair')
    task_key = 'develop/task/' + task.id
    with store.connect() as db:
        db.execute('BEGIN')
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        if not root:
            if not saved and any(name.count('/') == 1 and isinstance(record, dict)
                    and record.get('inputs', {}).get('source', {}).get('task_key') == task_key
                    and record.get('inputs', {}).get('plan_hash') == digest(plan.model_dump())
                    for name, record in store.checkpoint_rows_db(db, rid, prefix='candidate-initial-repair-author/')):
                raise StateConflict('Initial repair lost its original task consumer; do not author again')
            return None
        terminal = get(root + '/terminal-success')
        if terminal is None and saved.get('phase') != 'accepted' and not saved.get('commit'):
            return None
        try:
            record = get(root)
            if (not terminal or _root(record) != root or record['inputs']['task'] != task.model_dump()
                    or record['inputs']['plan_hash'] != digest(plan.model_dump())
                    or record['inputs']['source']['task_key'] != task_key
                    or terminal['updates'][task_key] != saved or get(task_key) != saved):
                raise StateConflict('Accepted initial repair lost the exact terminal producer')
            checked, reviewed, committed = (get(root + suffix) for suffix in (
                '/formal-checks/result', '/independent-review/result', '/private-commit/complete'))
            original = get(root + '/task-consumer')['after']
            data = candidate_image(engine.authoring.candidates, db, rid, record, get(root + '/execution-authorization')['after'])
            ref = CandidateRef.model_validate(saved['candidate'])
            original_base = record['inputs']['base']
            if (checked['passed'] is not True or reviewed['review']['approved'] is not True
                    or saved['commit'] != committed['commit'] or data['commit'] != saved['commit']
                    or data != engine.authoring.candidates.record(ref)
                    or (base != original_base and not engine.workspaces.is_ancestor(saved['commit'], base))):
                raise StateConflict('Accepted initial repair changed its exact verified source, private ref or base')
            after = _task_updates(engine, rid, task, record, original, checked, reviewed, saved['commit'])
            receipt = get('automation/observations/' + record['spec']['origin'] + '/' + digest(saved['observation_id']))
            if (not receipt or terminal != {**_identity(record, context, after, checked, reviewed, committed),
                    'progress': digest(receipt)} or any(get(name) != after[name] for name in (
                        record['inputs']['permit_key'], record['inputs']['cycle_key']))
                    or get(consumer_key(task)) != {'phase': 'consumed', 'observation': digest(checked['checks'])}):
                raise StateConflict('Accepted initial repair lost its original action, progress or evidence handoff')
            return saved['commit']
        except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict('Accepted initial repair terminal evidence is missing or corrupt') from exc
