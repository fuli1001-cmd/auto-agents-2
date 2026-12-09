"""Atomic publication of the normal task outcome for a proved initial repair."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from .candidate_initial_acceptance import candidate_image, reviewed_scope
from .candidate_initial_checks import ChecksFrame
from .candidate_initial_environment import reserve as reserve_environment
from .candidate_workspace import CandidateRef, source_identity_scope
from .convergence import Convergence
from .faults import StateConflict
from .issues import IssueLedger
from .models import CheckResult
from .recovery import FailureRecord, RecoveryNeeded
from .replanning import check_criteria
from .review_evidence import ReviewEvidence, consumer_key
from .util import digest


def _root(record):
    return record['consumer']['initial_resolution_repair']


def _finished_permit(engine, rid, task, record, after, outcome):
    controls = record['inputs']
    permits = engine.recovery_policy.task_outcome_updates(rid, after, task.id, outcome,
        permit_snapshot=(controls['permit_key'], controls['permit']),
        cycle_snapshot=(controls['cycle_key'], controls['cycle']))
    if (set(permits) != {controls['permit_key'], controls['cycle_key']}
            or permits[controls['permit_key']]['phase'] != 'completed'
            or permits[controls['cycle_key']]['phase'] != 'completed'):
        raise StateConflict('Initial repair terminal needs the normal exact task permit and cycle outcome')
    return permits


def _task_updates(engine, rid, task, record, current, checks, reviewed, commit):
    controls = record['inputs']
    task_key, state_key = controls['source']['task_key'], controls['source']['state_key']
    after = {**current, 'checks': checks['checks'], 'review': reviewed['review'],
             'phase': 'accepted', 'commit': commit}
    state = {**record['state'], 'implementation': 'accepted', 'evidence': 'valid'}
    outcome = {'status': 'verified', 'commit': commit, 'source_hash': current['source_hash'], 'evidence': task_key}
    return {task_key: after, state_key: state, **_finished_permit(engine, rid, task, record, after, outcome)}


def _progress(engine, db, rid, record, checks, work, checked, environment, *, approved):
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
    issues = IssueLedger(store, engine.artifacts).check_updates(rid, owner, checks, results, work, environment,
        previous=deepcopy(store.checkpoint_get_db(db, rid, 'issues') or {}))
    rows = issues['recovery/observations/' + owner]
    verdict = ('valid' if rows and all(row['valid'] and row['passed'] for row in rows) else
               'failed' if any(row['valid'] and not row['passed'] for row in rows) else 'stale')
    if approved and verdict != 'valid':
        raise StateConflict('Initial repair success cannot publish unpassed or incomplete verification')
    source = saved['source_hash']
    evidence = {'criteria': check_criteria(checks, results, source, environment.fingerprint),
                'progress_criteria': check_criteria(checks, results, source, environment.fingerprint, process_exit=True),
                'source_hash': source, 'environment_hash': environment.fingerprint,
                'comparable': bool(rows) and all(row['valid'] for row in rows)}
    comparable = bool(evidence['criteria'] and evidence['comparable'])
    if comparable:
        measured, decision = Convergence.comparable_state(baseline, evidence, approved, canonical=True, legacy_missing=True)
    else:
        measured = {**baseline, 'missing': baseline.get('missing', 0) + 1}
        if baseline.get('evaluations'):
            measured['stalled'] = baseline.get('stalled', 0) + 1
        decision = {'improved': False, 'deferred': True}
    state = {**measured, 'observations': baseline.get('observations', 0) + 1, 'last': decision}
    after_budget = {**budget, 'stalled': state.get('stalled', 0)}
    receipt = {'token': token, 'valid': comparable, 'decision': decision, 'state': state,
        'budget_before': budget, 'budget_after': after_budget, 'approved': approved, 'phase': 'checks',
        'context': {'initial_resolution_repair': _root(record)}, 'observation': evidence}
    store._event(db, rid, 'automation.progress', {'owner': owner, 'stalled': after_budget['stalled'],
        'missing': state['missing'], 'improved': decision.get('improved', False)})
    return receipt, {**issues, round_key: after_budget, progress_key: state, receipt_key: receipt,
                     'replanning/evidence/task/' + owner: evidence}, verdict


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
            progress, extra, _ = _progress(engine, db, rid, record, frame.check_frame.checks,
                frame.work, checked, environment, approved=True)
            result = {**_identity(record, context, proposed, checked, reviewed, committed), 'progress': digest(progress)}
            return {**extra, key + '/terminal-success': result}

        ReviewEvidence(store).complete(rid, review_key, checked['checks'], updates=updates,
            source_candidate=current['candidate'], publication=publication)
    return commit


@contextmanager
def _failed_scope(engine, rid, record, environment, context, checked, reviewed):
    candidates, store = engine.authoring.candidates, engine.store
    root = _root(record)
    if reviewed is not None:
        if checked['passed'] is not True or reviewed['review']['approved'] is not False:
            raise StateConflict('Initial repair rejection needs the original negative independent verdict')
        with reviewed_scope(engine, rid, record, environment, context, checked, reviewed) as (frame, guard):
            yield frame.ref, frame.task, frame.check_frame.checks, frame.work, guard
        return
    frame = ChecksFrame(engine, rid, record, reserve_environment(engine, rid, record), environment)
    if checked['passed'] is not False:
        raise StateConflict('Initial repair failed checks cannot consume a successful observation')
    data, work = candidates.record(frame.ref), Path(frame.ref.source)
    with source_identity_scope(frame.ref, data['spec']['sensitive_paths'], data['placeholders']):
        def guard(db):
            frame.require_prep(db)
            if (store.checkpoint_get_db(db, rid, frame.key) != frame.reserved
                    or store.checkpoint_get_db(db, rid, frame.key + '/result') != checked
                    or frame.result(db) != checked
                    or any(store.checkpoint_get_db(db, rid, root + '/independent-review/' + suffix) is not None
                           for suffix in ('input', 'launch', 'result'))):
                raise StateConflict('Initial repair failed verification lost its exact ordinary result')
            return store.checkpoint_get_db(db, rid, candidates._key(frame.ref.id))

        yield frame.ref, frame.task, frame.checks, work, guard


def failure(engine, rid, task, record, environment, context, checked, reviewed=None):
    """Record only the actual failed checks or rejected independent verdict."""
    from .recovery import check_failure
    from .task_feedback import failure_input
    store, root = engine.store, _root(record)
    controls = record['inputs']
    task_key, state_key = controls['source']['task_key'], controls['source']['state_key']
    current = store.get(rid, task_key)
    after = {**current, 'checks': checked['checks'], 'phase': 'rejected'}
    result_rows = [CheckResult.model_validate(row) for row in checked['checks']]
    with _failed_scope(engine, rid, record, environment, context, checked, reviewed) as (ref, bound, commands, work, guard):
        if reviewed is None:
            result = check_failure(commands, result_rows, task=task, evidence_ref=task_key)
            result = result.model_copy(update={'evidence': {**result.evidence, **failure_input(engine, rid, task, after)}})
        else:
            after['review'] = reviewed['review']
            result = engine._task_failure(rid, task, after, kind='review', step='review', record_outcome=False)
        outcome = {'status': 'failed', 'kind': result.kind, 'evidence': task_key, 'observation': digest(result.evidence)}
        permits = _finished_permit(engine, rid, task, record, after, outcome)
        candidate_key, review_key = engine.authoring.candidates._key(ref.id), consumer_key(task)
        observation = digest(checked['checks'])
        updates = {task_key: after, **permits}

        def publication(db, proposed):
            data = guard(db)
            if (task != bound or data.get('status') != 'EXECUTION_AUTHORIZED' or data.get('acceptance')
                    or data.get('commit') or data != store.checkpoint_get_db(db, rid, candidate_key)
                    or store.checkpoint_get_db(db, rid, task_key) != current or proposed != updates
                    or store.checkpoint_get_db(db, rid, root + '/terminal-success') is not None
                    or store.checkpoint_get_db(db, rid, root + '/terminal-failure') is not None
                    or store.checkpoint_get_db(db, rid, review_key) != {
                        'phase': 'pending', 'observation': observation, 'checks': checked['checks']}):
                raise StateConflict('Initial repair failed result lost its exact task or review evidence before publication')
            progress, extra, verdict = _progress(engine, db, rid, record, commands, work, checked, environment, approved=False)
            state = {**record['state'], 'evidence': verdict}
            terminal = {**_identity(record, context, {**proposed, state_key: state}, checked, reviewed, None),
                        'failure': result.model_dump(), 'progress': digest(progress)}
            return {**extra, state_key: state, root + '/terminal-failure': terminal}

        ReviewEvidence(store).complete(rid, review_key, checked['checks'], updates=updates,
            source_candidate=current['candidate'], publication=publication)
    return result


def _runtime_terminal_source(engine, db, rid, record, frame):
    store, candidates = engine.store, engine.authoring.candidates
    root = _root(record)
    ref = frame.ref
    execution = store.checkpoint_get_db(db, rid, root + '/execution-authorization')['after']
    handoff = store.checkpoint_get_db(db, rid, root + '/task-consumer')
    if (execution != candidate_image(candidates, db, rid, record, execution)
            or execution != candidates.record(ref) or execution.get('status') != 'EXECUTION_AUTHORIZED'
            or execution.get('acceptance') or execution.get('commit_intent')
            or handoff['after']['candidate'] != ref.model_dump() or digest(handoff) != frame.frozen['consumer']
            or execution['execution_gate'] != frame.frozen['execution_gate']
            or digest(engine.config.load().model_dump(mode='json')) != frame.frozen['configuration']
            or any(value is not None
                   for phase in ('formal-checks', 'independent-review', 'private-commit')
                   for _, value in store.checkpoint_rows_db(db, rid, prefix=root + '/' + phase))):
        raise StateConflict('Failed initial repair environment lost its author source or crossed a later gate')
    candidates.verify_seal(ref, ref.seal)
    return handoff['after']


def environment_failure(engine, rid, task, record, context, error=None):
    """Publish only an owned, classified runtime nonzero/cleanup, not a retry."""
    from .candidate_initial_environment_runtime import declared_failure

    store, root = engine.store, _root(record)
    controls = record['inputs']
    task_key, state_key = controls['source']['task_key'], controls['source']['state_key']
    with store.connect() as db:
        db.execute('BEGIN')
        observed = declared_failure(engine, rid, record, db, active=True)
        if observed is None:
            return None
        frame, runtime = observed
        current = _runtime_terminal_source(engine, db, rid, record, frame)
    if error is not None and getattr(error, 'command_completion', None) != runtime['failure']:
        raise StateConflict('Initial repair failure does not match the original managed command')
    observation = runtime['failure']['observation']
    after = {**current, 'phase': 'rejected',
             'environment_error': 'Managed Conda dependency resolution failed',
             'environment_failure': observation}
    result = engine._task_failure(rid, task, after, kind='environment', step='environment', record_outcome=False)
    result = result.model_copy(update={'evidence_refs': [task_key, frame.result_key]})
    outcome = {'status': 'failed', 'kind': result.kind, 'evidence': task_key, 'observation': digest(result.evidence)}
    permits = _finished_permit(engine, rid, task, record, after, outcome)
    updates = {task_key: after, state_key: record['state'], **permits}
    origin = record['spec']['origin']
    budget = record['origin_state']['budgets'][origin]
    token = current['observation_id']
    proof = {'initial_resolution_repair': root, 'environment_runtime': digest(runtime)}

    def publication(db, progress):
        again = declared_failure(engine, rid, record, db, active=True)
        frame_now, runtime_now = again or (None, None)
        def get(name):
            return store.checkpoint_get_db(db, rid, name)

        if (runtime_now != runtime or _runtime_terminal_source(engine, db, rid, record, frame_now) != current
                or get(task_key) != current or get(state_key) != record['state']
                or task.model_dump() != controls['task'] or progress['budget_before'] != budget
                or progress['budget_after'] != budget or get(root + '/terminal-success') is not None
                or get(root + '/terminal-failure') is not None):
            raise StateConflict('Initial repair environment failure changed before terminal publication')
        terminal = {**_identity(record, context, updates, None, None, None),
                    'runtime': digest(runtime), 'failure': result.model_dump(), 'progress': digest(progress)}
        return {**updates, root + '/terminal-failure': terminal}

    engine.convergence.observe(rid, origin, token, approved=False, phase='environment',
        budget=budget, receipt_context=proof, publication=publication)
    if not store.get(rid, root + '/terminal-failure'):
        raise StateConflict('Initial repair environment failure has no atomic terminal publication')
    return result


def _require_failed_environment(engine, db, rid, task, base, plan, context, saved, record, terminal):
    from .candidate_initial_environment_runtime import declared_failure

    store, root, controls = engine.store, _root(record), record['inputs']
    task_key, state_key = controls['source']['task_key'], controls['source']['state_key']

    def get(name):
        return store.checkpoint_get_db(db, rid, name)

    observed = declared_failure(engine, rid, record, db, active=False)
    if observed is None:
        raise StateConflict('Initial repair terminal environment failure lost its producer')
    frame, runtime = observed
    original = _runtime_terminal_source(engine, db, rid, record, frame)
    failure = FailureRecord.model_validate(terminal['failure'])
    observation = runtime['failure']['observation']
    after = {**original, 'phase': 'rejected', 'environment_error': 'Managed Conda dependency resolution failed',
             'environment_failure': observation}
    outcome = {'status': 'failed', 'kind': failure.kind, 'evidence': task_key, 'observation': digest(failure.evidence)}
    permits = _finished_permit(engine, rid, task, record, after, outcome)
    updates = {task_key: after, state_key: record['state'], **permits}
    progress = get('automation/observations/' + record['spec']['origin'] + '/' + digest(original['observation_id']))
    if (controls['task'] != task.model_dump() or controls['plan_hash'] != digest(plan.model_dump())
            or controls['base'] != base or saved != after
            or failure.kind != 'environment' or failure.step != 'environment' or failure.task_id != task.id
            or failure.origin_id != record['spec']['origin'] or failure.evidence_refs != [task_key, frame.result_key]
            or failure.evidence.get('environment_failure') != observation or not progress
            or progress['approved'] is not False or progress['phase'] != 'environment'
            or progress['context'] != {'initial_resolution_repair': root, 'environment_runtime': digest(runtime)}
            or any(get(name) != value for name, value in updates.items())
            or terminal != {**_identity(record, context, updates, None, None, None), 'runtime': digest(runtime),
                            'failure': failure.model_dump(), 'progress': digest(progress)}):
        raise StateConflict('Rejected initial repair changed its exact runtime failure or action outcome')
    return failure


def _require_failed(engine, db, rid, task, base, plan, context, saved, record, terminal):
    store, root = engine.store, _root(record)
    def get(name):
        return store.checkpoint_get_db(db, rid, name)
    controls, task_key = record['inputs'], record['inputs']['source']['task_key']
    checked = get(root + '/formal-checks/result')
    reviewed = get(root + '/independent-review/result')
    original = get(root + '/task-consumer')['after']
    ref = CandidateRef.model_validate(saved['candidate'])
    expected = {'phase': 'rejected', 'checks': checked['checks'], **({'review': reviewed['review']} if reviewed else {})}
    failure = FailureRecord.model_validate(terminal['failure'])
    outcome = {'status': 'failed', 'kind': failure.kind, 'evidence': task_key, 'observation': digest(failure.evidence)}
    permits = _finished_permit(engine, rid, task, record, saved, outcome)
    progress = get('automation/observations/' + record['spec']['origin'] + '/' + digest(saved['observation_id']))
    evidence = terminal['updates'][controls['source']['state_key']]['evidence']
    state = {**record['state'], 'evidence': evidence}
    after = {task_key: {**original, **expected}, controls['source']['state_key']: state, **permits}
    execution = get(root + '/execution-authorization')['after']
    if (record['inputs']['task'] != task.model_dump() or record['inputs']['plan_hash'] != digest(plan.model_dump())
            or base != record['inputs']['base'] or saved != after[task_key] or get(task_key) != saved
            or failure.task_id != task.id or failure.origin_id != record['spec']['origin']
            or ((checked['passed'] is not False) if reviewed is None else (
                checked['passed'] is not True or reviewed['review']['approved'] is not False))
            or not progress or progress['approved'] is not False
            or terminal != {**_identity(record, context, after, checked, reviewed, None),
                            'failure': failure.model_dump(), 'progress': digest(progress)}
            or any(get(name) != value for name, value in permits.items())
            or execution != candidate_image(engine.authoring.candidates, db, rid, record, execution)
            or execution != engine.authoring.candidates.record(ref)
            or get(consumer_key(task)) != {'phase': 'consumed', 'observation': digest(checked['checks'])}):
        raise StateConflict('Rejected initial repair changed its exact failure, source or done action')
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    return failure


def reenter(engine, rid, task, base, plan, context, saved):
    """Check the durable result before any repaired task can attempt another call."""
    store = engine.store
    root = saved.get('initial_resolution_repair')
    if not root and saved:
        return None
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
        rejected = get(root + '/terminal-failure')
        if terminal is None and rejected is None and saved.get('phase') not in {'accepted', 'rejected'} and not saved.get('commit'):
            return None
        try:
            record = get(root)
            if rejected is not None:
                if terminal is not None or _root(record) != root:
                    raise StateConflict('Initial repair cannot publish both terminal outcomes')
                require = _require_failed_environment if 'runtime' in rejected else _require_failed
                raise RecoveryNeeded(require(engine, db, rid, task, base, plan, context, saved, record, rejected))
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
