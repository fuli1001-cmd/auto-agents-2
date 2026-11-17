"""Bind a known failed initial preparation; this module grants no retry."""
import json
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import CandidateRef
from .errors import EnvironmentCommandError
from .faults import HumanIntervention, StateConflict, known_exception
from .installation_failure import CommandFailureObservation
from .models import parse_plan
from .util import digest

PREFIX = 'candidate-environment-prerequisite/'
KEYS = ('clarify', 'provider_research', 'prototype', 'prototype_approval', 'design', 'plan',
        'authority/protocol', 'authority/accepted/design', 'authority/accepted/plan', 'plan_revision/current',
        'task_origins', 'develop/done', 'recovery/active', 'control/cancel')
PREFIXES = ('develop/task/', 'task_state/', 'rounds/', 'budget_grants/', 'recovery/permits/',
            'recovery/cycles/', 'recovery/count/', 'recovery/budgets/', 'recovery/diagnosis_grants/',
            'automation/', 'invocation/', 'provider-result/', 'authority/reviews/', 'prerequisite/')


def task_boundary(error, task, plan, base, saved, state):
    """The ordinary task annotation, shared with its original failure producer."""
    boundary = known_exception(error, 'develop')
    binding = {'task_id': task.id, 'origin_id': task.origin_id or task.id,
        'plan_hash': digest(plan.model_dump()), 'task_hash': digest(task.model_dump()),
        'base': base, 'source_hash': saved.get('source_hash'), 'workspace': saved.get('workspace'),
        'task_revision': state.get('revision')}
    requirement = boundary.requirement.model_copy(update={
        'reason': f'Task {task.id}: {boundary.requirement.reason}',
        'evidence': {**boundary.requirement.evidence, 'controller_task': binding}})
    return HumanIntervention(requirement, reason_code=boundary.reason_code, phase=boundary.phase)


def _boundary(frozen, error):
    spec = frozen['candidate_record']['spec']
    plan = parse_plan(frozen['controls']['plan'])
    tasks = [task for task in plan.tasks if task.id == spec['task']]
    saved = frozen['controls'].get('develop/task/' + spec['task']) or {}
    state = frozen['controls'].get('task_state/' + spec['task']) or {}
    if (len(tasks) != 1 or saved.get('contracts') != spec['contracts'] or saved.get('generation') != spec['generation']
            or saved.get('candidate') != frozen['candidate'] or spec['operation'] != 'develop/task/' + spec['task']
            or spec['contracts'].get('plan') != digest(plan.model_dump())
            or spec['contracts'].get('task') != digest(tasks[0].model_dump())
            or spec['allowed_paths'] != tasks[0].allowed_paths or spec['origin'] != (tasks[0].origin_id or tasks[0].id)
            or type(state.get('revision')) is not int or state['revision'] < 1 or str(state['revision']) != spec['revision']
            or spec['permits'] != ([saved['recovery_permit']] if saved.get('recovery_permit') else [])
            or saved.get('base') != frozen['candidate_record']['baseline']['commit']):
        raise StateConflict('Preparation prerequisite lost its exact original task/plan/source binding')
    return task_boundary(error, tasks[0], plan, saved['base'], saved, state)


def controls(engine, db, rid):
    store = engine.store
    values = {name: store.checkpoint_get_db(db, rid, name) for name in KEYS}
    for prefix in PREFIXES:
        values.update(store.checkpoint_rows_db(db, rid, prefix=prefix))
    values['answers'] = store._submitted_answers(db, rid)
    values['replans'] = json.loads(db.execute('SELECT data FROM runs WHERE id=?', (rid,)).fetchone()[0]).get('replans', 0)
    values['config'] = digest(engine.config.load().model_dump(mode='json'))
    return values


def begin(engine, ref, binding, started):
    """Freeze the actual pre-await image, only for ordinary initial task input."""
    candidates, store = engine.authoring.candidates, engine.store
    data = candidates.record(ref)
    if (data['spec']['purpose'] != 'implementation' or data.get('inspection_owner')
            or data.get('initialization') or data.get('parent')):
        return None
    if engine.config.load().sensitive_paths != data['spec']['sensitive_paths']:
        raise StateConflict('Preparation privacy policy changed before observing source')
    candidates.verify_seal(ref, ref.seal)
    if (data['status'] != 'EXECUTION_AUTHORIZED' or data.get('writer', {}).get('status') != 'cleaned'
            or binding.candidate != ref or binding.seal != ref.seal or data.get('pending_derivation')
            or data.get('failed_installation') or data.get('failed_preparation')):
        raise StateConflict('Initial preparation lost its cleaned source/execution input')
    with store.connect() as db:
        db.execute('BEGIN')
        if (store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data
                or store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != started):
            raise StateConflict('Initial preparation changed before input observation')
        return {'version': 1, 'candidate': ref.model_dump(), 'candidate_record': data,
                'execution': binding.model_dump(), 'environment': started, 'controls': controls(engine, db, ref.run)}


def _current(engine, db, frozen, *, marked):
    candidates, store = engine.authoring.candidates, engine.store
    ref = CandidateRef.model_validate(frozen['candidate'])
    if controls(engine, db, ref.run) != frozen['controls']:
        raise StateConflict('Failed preparation authority/answers/budgets/consumer changed')
    if engine.config.load().sensitive_paths != frozen['candidate_record']['spec']['sensitive_paths']:
        raise StateConflict('Failed preparation privacy policy changed')
    candidates.verify_seal(ref, ref.seal)
    expected = frozen['candidate_record']
    if marked:
        expected = {**expected, 'failed_preparation': marked}
    if store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != expected:
        raise StateConflict('Failed preparation changed its exact candidate postimage')
    return ref, expected


def _evidence(engine, body):
    try:
        return _evidence_input(engine, body)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Failed preparation original evidence is missing or corrupt') from exc


def _evidence_input(engine, body):
    ref = CandidateRef.model_validate(body['input']['candidate'])
    observation = CommandFailureObservation.model_validate(body['failure']).model_dump()
    completion = body['completion']
    if (body['version'] != 1 or completion != {'version': 1, 'observation': observation,
            'cleanup_record': completion['cleanup_record'], 'cleanup_confirmed': True,
            'returncode': observation['exit_code']}
            or observation['classification'] != 'unknown' or observation['outcome'] != 'nonzero_exit'
            or observation['capture_status'] != 'complete' or type(observation['exit_code']) is not int
            or observation['exit_code'] == 0 or observation['cwd'] != ref.source
            or Path(completion['cleanup_record']).parent != engine.store.root / 'processes'):
        raise StateConflict('Failed preparation command/cleanup evidence changed')
    for item in observation['logs']:
        engine.artifacts.bytes(item)
    engine.sandbox.confirm_record(completion['cleanup_record'])
    boundary = _boundary(body['input'], EnvironmentCommandError(body['message'], evidence=observation))
    pending = {'version': 1, 'reason_code': boundary.reason_code, 'phase': boundary.phase,
               'requirement': boundary.requirement.model_dump()}
    pending['identity'] = digest([pending['reason_code'], pending['phase'], pending['requirement']])
    if body['wait'] != pending:
        raise StateConflict('Failed preparation lost its original prerequisite question identity')


def _registered(engine, db, rid, receipt, body):
    kinds = {row[0] for row in db.execute('SELECT kind FROM artifact_kinds WHERE hash=?', (receipt['hash'],))}
    owners = {row[0] for row in db.execute('SELECT run_id FROM artifact_owners WHERE hash=?', (receipt['hash'],))}
    if (kinds or owners) and (receipt['kind'] not in kinds or rid not in owners):
        raise StateConflict('Preparation receipt registration is incomplete or foreign')
    registered = bool(kinds or owners)
    if registered:
        try:
            if engine.artifacts.json(receipt) != body:
                raise StateConflict('Registered preparation receipt changed')
        except (KeyError, ValueError, TypeError, OSError) as exc:
            raise StateConflict('Registered preparation receipt is missing or corrupt; do not regenerate it') from exc
    return registered


def retain(engine, frozen, error):
    """Publish only a complete nonzero observation whose actual cleanup finished."""
    if frozen is None or type(error) is not EnvironmentCommandError:
        return None
    completion = getattr(error, 'command_completion', None)
    if completion is None:
        return None  # No proof: preserve the original unfinished environment.
    try:
        observation = CommandFailureObservation.model_validate(completion['observation']).model_dump()
        ref = CandidateRef.model_validate(frozen['candidate'])
        if (completion != {'version': 1, 'observation': observation,
                'cleanup_record': completion['cleanup_record'], 'cleanup_confirmed': True,
                'returncode': observation['exit_code']}
                or observation != error.evidence or observation['classification'] != 'unknown'
                or observation['outcome'] != 'nonzero_exit' or observation['capture_status'] != 'complete'
                or type(observation['exit_code']) is not int or observation['exit_code'] == 0
                or observation['cwd'] != ref.source
                or Path(completion['cleanup_record']).parent != engine.store.root / 'processes'):
            raise StateConflict('Unknown preparation lacks exact completed command/owned cleanup facts')
    except (KeyError, TypeError, ValueError) as exc:
        raise StateConflict('Failed preparation command completion is incomplete') from exc
    boundary = _boundary(frozen, error)
    wait = {'version': 1, 'reason_code': boundary.reason_code, 'phase': boundary.phase,
            'requirement': boundary.requirement.model_dump()}
    wait['identity'] = digest([wait['reason_code'], wait['phase'], wait['requirement']])
    body = {'version': 1, 'input': frozen, 'failure': deepcopy(observation), 'completion': deepcopy(completion),
            'message': str(error), 'wait': wait}
    key = PREFIX + ref.id
    store = engine.store
    marker = {'key': key, 'input': digest(body)}
    existing = store.get(ref.run, key)
    if existing is not None:
        if store.get(ref.run, key + '/input') != body:
            raise StateConflict('Failed preparation cannot replace its original observation')
        return finish(engine, ref, key)
    started = {'version': 1, 'phase': 'capturing', 'input': digest(body)}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _, data = _current(engine, db, frozen, marked=None)
        _evidence(engine, body)
        if (store.checkpoint_get_db(db, ref.run, key) is not None
                or store.checkpoint_get_db(db, ref.run, key + '/input') is not None
                or store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != frozen['environment']):
            raise StateConflict('Failed preparation changed before its one capture reservation')
        store._put(db, ref.run, key + '/input', body)
        store._put(db, ref.run, key, started)
        store._put(db, ref.run, engine.authoring.candidates._key(ref.id), {**data, 'failed_preparation': marker})
    return finish(engine, ref, key)


def finish(engine, ref, key):
    """Reconcile only the frozen controller record, never rerun preparation."""
    store, artifacts = engine.store, engine.artifacts
    with store.connect() as db:
        db.execute('BEGIN')
        record = store.checkpoint_get_db(db, ref.run, key)
        if record and record.get('phase') == 'failed':
            body = None
        else:
            body = store.checkpoint_get_db(db, ref.run, key + '/input')
            if (key != PREFIX + ref.id or not body or body['input']['candidate'] != ref.model_dump()
                    or record != {'version': 1, 'phase': 'capturing', 'input': digest(body)}):
                raise StateConflict('Failed preparation lost its fixed record-production input')
            marker = {'key': key, 'input': digest(body)}
            _current(engine, db, body['input'], marked=marker)
            _evidence(engine, body)
            if store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != body['input']['environment']:
                raise StateConflict('Failed preparation lost its original started environment')
            receipt = artifacts.reference(body, 'candidate_environment_prerequisite')
            registered = _registered(engine, db, ref.run, receipt, body)
    if body is None:
        require(engine, ref, key)
        return {'key': key, 'receipt': record['receipt']}
    if not registered and artifacts.put(body, 'candidate_environment_prerequisite') != receipt:
        raise StateConflict('Preparation receipt changed its fixed output bytes')
    frozen = body['input']
    started = {'version': 1, 'phase': 'capturing', 'input': digest(body)}
    failed_environment = {**frozen['environment'], 'status': 'failed', 'prerequisite': marker}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _current(engine, db, frozen, marked=marker)
        _evidence(engine, body)
        if (store.checkpoint_get_db(db, ref.run, key) != started
                or store.checkpoint_get_db(db, ref.run, key + '/input') != body
                or store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != frozen['environment']
                or artifacts.reference(body, 'candidate_environment_prerequisite') != receipt
                or not _registered(engine, db, ref.run, receipt, body)):
            raise StateConflict('Failed preparation changed before receipt publication')
        store._put(db, ref.run, 'candidate-environment/' + ref.id, failed_environment)
        store._put(db, ref.run, key, {'version': 1, 'phase': 'failed', 'input': digest(body), 'receipt': receipt})
    require(engine, ref, key)
    return {'key': key, 'receipt': receipt}


def require(engine, ref, key, *, db=None):
    """Read original proof and live source; never recapture or rebuild it."""
    store, artifacts = engine.store, engine.artifacts
    owned = db is None
    with (store.connect() if owned else nullcontext(db)) as db:
        if owned:
            db.execute('BEGIN')
        record = store.checkpoint_get_db(db, ref.run, key)
        body = store.checkpoint_get_db(db, ref.run, key + '/input')
        try:
            if (key != PREFIX + ref.id or not body or body['input']['candidate'] != ref.model_dump()
                    or record != {'version': 1, 'phase': 'failed', 'input': digest(body), 'receipt': record['receipt']}
                    or artifacts.reference(body, 'candidate_environment_prerequisite') != record['receipt']
                    or not _registered(engine, db, ref.run, record['receipt'], body)):
                raise StateConflict('Failed preparation lost its independent completed input/receipt')
            marker = {'key': key, 'input': digest(body)}
            _current(engine, db, body['input'], marked=marker)
            if store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != {
                    **body['input']['environment'], 'status': 'failed', 'prerequisite': marker}:
                raise StateConflict('Failed preparation lost its exact environment postimage')
            _evidence(engine, body)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict('Failed preparation evidence is missing or corrupt') from exc
    return body


def _question_source(engine, rid, pending):
    task = pending.get('requirement', {}).get('evidence', {}).get('controller_task') or {}
    saved = engine.store.get(rid, 'develop/task/' + task.get('task_id', '')) or {}
    if saved.get('output_protocol') != 'workspace-files-v1' or not saved.get('candidate'):
        if task.get('workspace') and Path(task['workspace']).is_relative_to(engine.store.root / 'candidates'):
            raise StateConflict('Preparation question lost its actual candidate consumer')
        return None
    try:
        ref = CandidateRef.model_validate(saved['candidate'])
    except (TypeError, ValueError) as exc:
        raise StateConflict('Preparation question lost its typed source reference') from exc
    key = PREFIX + ref.id
    data = engine.authoring.candidates.record(ref)
    environment = engine.store.get(rid, 'candidate-environment/' + ref.id) or {}
    if (not data.get('failed_preparation') and engine.store.get(rid, key) is None
            and engine.store.get(rid, key + '/input') is None and not environment.get('prerequisite')):
        return None
    if ref.run != rid or task.get('workspace') != ref.source:
        raise StateConflict('Preparation question changed its candidate/source owner')
    return ref, key


def question_value(engine, rid, ref, key, *, db):
    from .interaction import choice_spec, question_text
    body = require(engine, ref, key, db=db)
    pending = body['wait']
    counter_key = 'prerequisite/' + pending['identity']
    counter = engine.store.checkpoint_get_db(db, rid, counter_key)
    attempt = 0 if counter is None else counter
    if type(attempt) is not int or attempt < 0:
        raise StateConflict('Preparation question lost its cumulative prerequisite counter')
    interaction = choice_spec(['已处理，重新核对', '暂停，稍后续跑'], ['retry', 'pause'], yes_no=True)
    interaction['pause_on'] = 'n'
    return {'version': 1, 'failure': engine.store.checkpoint_get_db(db, rid, key)['receipt'],
        'wait': pending, 'counter_before': counter, 'question_key': f'{counter_key}/{attempt}',
        'artifact_hash': pending['identity'],
        'prompt': question_text(engine._environment_boundary(pending).requirement.prompt()), 'interaction': interaction}


def bind_question(engine, rid, pending, question_key, prompt, interaction):
    """Record only the ordinary source-bound question; no answer or retry grant."""
    from .interaction import question_text
    source = _question_source(engine, rid, pending)
    if source is None:
        return None
    ref, key = source
    with engine.store.connect() as db:
        db.execute('BEGIN')
        value = question_value(engine, rid, ref, key, db=db)
        pointer = engine.artifacts.reference(value, 'candidate_environment_question')
        registered = _registered(engine, db, rid, pointer, value)
    if (value['wait'] != pending or value['question_key'] != question_key
            or value['prompt'] != question_text(prompt) or value['interaction'] != interaction):
        raise StateConflict('Preparation question differs from its original source/ordinary choices')
    name = key + '/question'
    previous = engine.store.get(rid, name)
    if previous is not None:
        with engine.store.connect() as db:
            db.execute('BEGIN')
            return require_question(engine, rid, ref, key, value, db=db)
    if not registered and engine.artifacts.put(value, 'candidate_environment_question') != pointer:
        raise StateConflict('Preparation question changed its fixed output identity')
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (engine.store.checkpoint_get_db(db, rid, name) is not None
                or engine.store.checkpoint_get_db(db, rid, 'environment/prerequisite-wait') != pending
                or question_value(engine, rid, ref, key, db=db) != value
                or engine.artifacts.reference(value, 'candidate_environment_question') != pointer
                or not _registered(engine, db, rid, pointer, value)):
            raise StateConflict('Preparation question changed before its original binding publication')
        engine.store._put(db, rid, name, pointer)
    return pointer


def require_question(engine, rid, ref, key, value, *, db):
    pointer = engine.store.checkpoint_get_db(db, rid, key + '/question')
    if (value != question_value(engine, rid, ref, key, db=db)
            or engine.store.checkpoint_get_db(db, rid, 'environment/prerequisite-wait') != value['wait']
            or engine.artifacts.reference(value, 'candidate_environment_question') != pointer
            or not _registered(engine, db, rid, pointer, value)):
        raise StateConflict('Preparation question lost its original independent input/receipt')
    return pointer


def replay(engine, ref):
    key = PREFIX + ref.id
    if engine.store.get(ref.run, key) is None and engine.store.get(ref.run, key + '/input') is None:
        return
    finish(engine, ref, key)
    body = require(engine, ref, key)
    raise engine._environment_boundary(body['wait'])


def require_no_failure(candidates, ref, data):
    key = PREFIX + ref.id
    with candidates.store.connect() as db:
        environment = candidates.store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) or {}
        if (data.get('failed_preparation') or candidates.store.checkpoint_get_db(db, ref.run, key) is not None
                or candidates.store.checkpoint_get_db(db, ref.run, key + '/input') is not None
                or environment.get('prerequisite')):
            raise StateConflict('Failed preparation needs its exact independently authorized revalidation episode')
