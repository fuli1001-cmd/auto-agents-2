"""Publish one inspected task through the ordinary task/permit success contract."""
from contextlib import nullcontext
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import CandidateRef, source_identity_scope
from .faults import StateConflict
from .models import CheckResult, Command
from .util import digest
from .workspace import tree_hash

_publication = ContextVar('generator_inspection_success', default=None)


def postimages(value, key, inputs, progress):
    task = value['task']['id']
    consumer = {name: deepcopy(item) for name, item in value['consumer'].items()
                if name not in {'candidate_environment_failure', 'environment_error', 'environment_failure'}}
    consumer.update(phase='accepted', candidate=inputs['candidate']['ref'], workspace=inputs['candidate']['ref']['source'],
        source_hash=inputs['source_hash'], commit=inputs['git']['commit'], checks=inputs['acceptance']['checks']['checks'],
        review=inputs['acceptance']['review']['review'], generator_inspection_success=key)
    outcome = {'expected_tasks': [task], 'tasks': {task: {'status': 'verified', 'commit': consumer['commit'],
        'source_hash': consumer['source_hash'], 'evidence': value['binding']['task_key']}}}
    candidate = deepcopy(inputs['candidate'])
    if candidate.pop('generator_recheck', None) != key:
        raise StateConflict('Successful inspection lost its active candidate owner')
    candidate['generator_inspection_completed'] = key
    from .candidate_generator_recheck import input_hash
    return {'version': 1, 'input': digest(value), 'inputs': inputs, 'consumer': consumer,
        'state': {**value['state'], 'implementation': 'accepted', 'evidence': 'valid'}, 'candidate': candidate,
        'permit': {**value['permit'], 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)},
        'cycle': {**value['cycle'], 'phase': 'completed', 'outcomes': outcome},
        'owner': {**value['previous_owner'], 'phase': 'completed', 'inspection': key,
                  'inspection_input': input_hash(value), 'success': key + '/success'}, 'progress': progress}


def expected_candidate(candidates, rid, key, before):
    result = candidates.store.get(rid, key + '/success')
    if result is None:
        return before
    value = candidates.store.get(rid, key)
    if (result.get('inputs', {}).get('candidate') != before or result != postimages(value, key, result['inputs'], result['progress'])
            or result['inputs']['acceptance'] != candidates.store.get(rid, key + '/acceptance')
            or result['inputs']['git'] != candidates.store.get(rid, key + '/git')):
        raise StateConflict('Historical inspection acceptance lost its exact successful postimage')
    return result['candidate']


def control_preimages(store, db, rid, key, value, owner):
    result = store.checkpoint_get_db(db, rid, key + '/success')
    if result is None:
        return {}, owner
    origin = value['task'].get('origin_id') or value['task']['id']
    token = ['generator-inspection-success', key]
    progress = store.checkpoint_get_db(db, rid, 'automation/observations/' + origin + '/' + digest(token), {})
    before = value['origin_state']['budgets'][origin]
    after = {**before, 'stalled': progress.get('state', {}).get('stalled', 0)}
    if (progress != result.get('progress') or progress.get('token') != token or progress.get('approved') is not True
            or progress.get('phase') != 'checks' or progress.get('budget_before') != before
            or progress.get('budget_after') != after or progress.get('context') != {
                'generator_inspection_success': key, 'input': digest(result['inputs'])}
            or store.checkpoint_get_db(db, rid, 'rounds/' + origin) != after
            or store.checkpoint_get_db(db, rid, 'automation/progress/' + origin) != progress.get('state')
            or result != postimages(value, key, result['inputs'], progress) or owner != result['owner']):
        raise StateConflict('Successful inspection lost its exact progress/budget/owner postimage')
    pairs = {value['binding']['task_key']: (result['consumer'], value['consumer']),
             value['binding']['state_key']: (result['state'], value['state']),
             value['permit_key']: (result['permit'], value['permit']), value['cycle_key']: (result['cycle'], value['cycle'])}
    if any(store.checkpoint_get_db(db, rid, name) != pair[0] for name, pair in pairs.items()):
        raise StateConflict('Successful inspection consumer or permit/cycle changed')
    from .candidate_generator_recheck import input_hash
    original_owner = {**value['previous_owner'], 'phase': 'generator_recheck', 'inspection': key,
                      'inspection_input': input_hash(value)}
    return {**{name: pair[1] for name, pair in pairs.items()}, 'rounds/' + origin: before}, original_owner


def publication_updates(store, db, rid, context, progress):
    active = _publication.get()
    if active is None or active[:2] != (str(store.root), rid):
        raise StateConflict('Inspection success has no owned publication')
    _, _, engine, key, task, plan, presentation, inputs = active
    from .candidate_generator_commit import require_inputs
    value = store.checkpoint_get_db(db, rid, key)
    if (context != {'generator_inspection_success': key, 'input': digest(inputs)}
            or progress.get('token') != ['generator-inspection-success', key] or progress.get('approved') is not True
            or progress.get('phase') != 'checks' or progress.get('context') != context
            or progress.get('budget_before') != value['origin_state']['budgets'][task.origin_id or task.id]
            or progress.get('budget_after') != {**progress['budget_before'], 'stalled': progress['state'].get('stalled', 0)}):
        raise StateConflict('Inspection success progress changed its reserved origin or observation')
    ref = require_inputs(engine, db, rid, key, inputs['acceptance'], task, plan, presentation)
    candidates = engine.authoring.candidates
    if (store.checkpoint_get_db(db, rid, key + '/git') != inputs['git'] or candidates.record(ref) != inputs['candidate']
            or store.checkpoint_get_db(db, rid, key + '/success') is not None):
        raise StateConflict('Inspection commit changed before task/permit publication')
    with source_identity_scope(ref, inputs['candidate']['spec']['sensitive_paths'], inputs['candidate']['placeholders']):
        if tree_hash(Path(ref.source)) != inputs['source_hash']:
            raise StateConflict('Inspection source changed before successful task publication')
    result = postimages(value, key, inputs, progress)
    return {key + '/success': result, value['binding']['task_key']: result['consumer'],
            value['binding']['state_key']: result['state'], value['permit_key']: result['permit'],
            value['cycle_key']: result['cycle'], value['binding']['owner']: result['owner'],
            candidates._key(ref.id): result['candidate']}


def require_completed(engine, rid, task, saved, *, transaction=None):
    key = saved.get('generator_inspection_success')
    record = engine.store.get(rid, key + '/success', {}) if key else {}
    value = engine.store.get(rid, key, {}) if key else {}
    if (not record or record != postimages(value, key, record['inputs'], record['progress'])
            or record['consumer'] != saved or value['task'] != task.model_dump()
            or record['state'] != engine.store.get(rid, value['binding']['state_key'])
            or record['permit'] != engine.store.get(rid, value['permit_key'])
            or record['cycle'] != engine.store.get(rid, value['cycle_key'])
            or record['owner'] != engine.store.get(rid, value['binding']['owner'])
            or value['binding']['authority_sources'] != engine.authority.identity(rid)):
        raise StateConflict('Completed inspected task lost its exact consumer/permit/authority result')
    from .candidate_generator_acceptance import expected_candidate as accepted_candidate
    from .candidate_generator_commit import require_inputs
    from .models import parse_plan
    with (engine.store.connect() if transaction is None else nullcontext(transaction)) as db:
        if transaction is None:
            db.execute('BEGIN IMMEDIATE')
        require_inputs(engine, db, rid, key, record['inputs']['acceptance'], task, parse_plan(value['plan']), saved['request'])
        if engine.store.checkpoint_get_db(db, rid, key + '/success') != record:
            raise StateConflict('Successful inspection receipt changed while validating its producers')
    ref = CandidateRef.model_validate(saved['candidate'])
    candidates = engine.authoring.candidates
    data = candidates.record(ref)
    if data != accepted_candidate(candidates, rid, key, record['inputs']['acceptance']['before']):
        raise StateConflict('Completed inspected task source acceptance changed')
    candidates.verify_seal(ref, ref.seal)
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        if tree_hash(Path(ref.source)) != saved['source_hash']:
            raise StateConflict('Completed inspected source changed')
    return saved['commit']


def finish(engine, rid, key, task, plan, presentation):
    from .candidate_generator_checks import inspection_scope
    from .candidate_generator_commit import require_inputs
    store = engine.store
    previous = store.get(rid, key + '/success')
    if previous is not None:
        return require_completed(engine, rid, task, store.get(rid, 'develop/task/' + task.id))
    acceptance = store.get(rid, key + '/acceptance', {})
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        ref = require_inputs(engine, db, rid, key, acceptance, task, plan, presentation)
        data = engine.authoring.candidates.record(ref)
        git = store.checkpoint_get_db(db, rid, key + '/git')
        if not git or git['phase'] != 'committed' or data.get('commit') != git['commit']:
            raise StateConflict('Task success needs the exact privately committed candidate')
        with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
            inputs = {'acceptance': acceptance, 'git': git, 'candidate': data, 'source_hash': tree_hash(Path(ref.source))}
    value = store.get(rid, key)
    origin = task.origin_id or task.id
    checked = acceptance['checks']
    raw = checked['environment']['environment']
    from .environment import Environment
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    with inspection_scope(engine, rid, key):
        engine._replan_checks(rid, 'task/' + origin, [Command.model_validate(row) for row in checked['commands']],
            [CheckResult.model_validate(row) for row in checked['checks']], Path(ref.source), environment, defer_task_states=True)
    token = _publication.set((str(store.root), rid, engine, key, task, plan, presentation, inputs))
    try:
        engine.convergence.observe(rid, origin, ['generator-inspection-success', key],
            store.get(rid, 'replanning/evidence/task/' + origin), approved=True, phase='checks',
            budget=value['origin_state']['budgets'][origin],
            receipt_context={'generator_inspection_success': key, 'input': digest(inputs)})
    finally:
        _publication.reset(token)
    return require_completed(engine, rid, task, store.get(rid, value['binding']['task_key']))
