"""Bind a known failed initial preparation; this module grants no retry."""
import json
import os
import platform
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import CandidateRef, ExecutionBinding
from .errors import EnvironmentCommandError
from .faults import HumanIntervention, StateConflict, known_exception
from .installation_failure import CommandFailureObservation
from .models import parse_plan
from .util import digest

PREFIX = 'candidate-environment-prerequisite/'
_readiness_scope = ContextVar('initial_preparation_readiness_scope', default=None)
_controller_input_scope = ContextVar('preparation_controller_input_read', default=None)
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
    expected_controls = {**frozen['controls']}
    key = PREFIX + ref.id
    if (store.checkpoint_get_db(db, ref.run, key + '/answer') is not None
            or store.checkpoint_get_db(db, ref.run, key + '/answer-input') is not None):
        body = store.checkpoint_get_db(db, ref.run, key + '/input')
        if not body or body['input'] != frozen:
            raise StateConflict('Answered preparation lost its original failure input')
        image = answer_projection(engine, db, ref, key, body)
        expected_controls.update(image['control_updates'])
    if store.checkpoint_get_db(db, ref.run, key + '/task-handoff') is not None:
        from .candidate_preparation_task import task_projection
        expected_controls.update(task_projection(candidates, db, ref,
            store.checkpoint_get_db(db, ref.run, key + '/input')))
    if store.checkpoint_get_db(db, ref.run, key + '/task-review-input') is not None:
        from .candidate_preparation_review import controlled_updates
        expected_controls.update(controlled_updates(engine, db, ref,
            store.checkpoint_get_db(db, ref.run, key + '/input')))
    from .candidate_preparation_success import projection as success_projection
    expected_controls.update({name: after for name, (_, after) in success_projection(engine, db, ref).items()})
    from .candidate_preparation_handoff import control_projection as handoff_projection
    expected_controls.update({name: after for name, (_, after) in handoff_projection(engine, db, ref).items()})
    if controls(engine, db, ref.run) != expected_controls:
        raise StateConflict('Failed preparation authority/answers/budgets/consumer changed')
    if engine.config.load().sensitive_paths != frozen['candidate_record']['spec']['sensitive_paths']:
        raise StateConflict('Failed preparation privacy policy changed')
    candidates.verify_seal(ref, ref.seal)
    expected = frozen['candidate_record']
    if marked:
        expected = {**expected, 'failed_preparation': marked}
    from .candidate_preparation_gates import candidate_postimage
    expected = candidate_postimage(candidates, db, ref, expected)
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
            from .candidate_environment_metadata import completed_environment
            expected_environment = completed_environment(engine.authoring.candidates, db, ref, body) or {
                **body['input']['environment'], 'status': 'failed', 'prerequisite': marker}
            if store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != expected_environment:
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


def _question_definition(engine, body, failure, counter):
    from .interaction import choice_spec, question_text
    pending = body['wait']
    counter_key = 'prerequisite/' + pending['identity']
    attempt = 0 if counter is None else counter
    if type(attempt) is not int or attempt < 0:
        raise StateConflict('Preparation question lost its cumulative prerequisite counter')
    interaction = choice_spec(['已处理，重新核对', '暂停，稍后续跑'], ['retry', 'pause'], yes_no=True)
    interaction['pause_on'] = 'n'
    return {'version': 1, 'failure': failure,
        'wait': pending, 'counter_before': counter, 'question_key': f'{counter_key}/{attempt}',
        'artifact_hash': pending['identity'],
        'prompt': question_text(engine._environment_boundary(pending).requirement.prompt()), 'interaction': interaction}


def question_value(engine, rid, ref, key, *, db):
    body = require(engine, ref, key, db=db)
    counter_key = 'prerequisite/' + body['wait']['identity']
    counter = body['input']['controls'].get(counter_key)
    if engine.store.checkpoint_get_db(db, rid, counter_key) != counter:
        raise StateConflict('Preparation question cannot refresh its original counter')
    return _question_definition(engine, body, engine.store.checkpoint_get_db(db, rid, key)['receipt'], counter)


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


def _queue_image(engine, snapshot, pending):
    if (not isinstance(snapshot, dict) or set(snapshot) != {'present', 'value'}
            or type(snapshot['present']) is not bool
            or (snapshot['present'] and not isinstance(snapshot['value'], dict))
            or (not snapshot['present'] and snapshot['value'] is not None)):
        raise StateConflict('Answered preparation lost its exact original queue observation')
    queue = deepcopy(snapshot['value']) if snapshot['present'] else {}
    for identity, item in queue.items():
        engine._environment_boundary(item)
        if identity != item['identity']:
            raise StateConflict('Answered preparation queue identity changed')
    if pending['identity'] in queue and queue[pending['identity']] != pending:
        raise StateConflict('Answered preparation cannot consume another queued observation')
    queue.pop(pending['identity'], None)
    return queue


def _queue_snapshot(store, db, rid):
    missing = object()
    value = store.checkpoint_get_db(db, rid, 'environment/prerequisite-queue', missing)
    return {'present': value is not missing, 'value': None if value is missing else value}


def _answer_values(engine, db, ref, key, body, pointer, answered, queue_before):
    store = engine.store
    failure = store.checkpoint_get_db(db, ref.run, key)
    if (not isinstance(failure, dict)
            or failure != {'version': 1, 'phase': 'failed', 'input': digest(body), 'receipt': failure.get('receipt')}):
        raise StateConflict('Answered preparation lost its original completed failure')
    if (engine.artifacts.reference(body, 'candidate_environment_prerequisite') != failure['receipt']
            or not _registered(engine, db, ref.run, failure['receipt'], body)):
        raise StateConflict('Answered preparation lost its original failure artifact')
    counter_key = 'prerequisite/' + body['wait']['identity']
    counter = body['input']['controls'].get(counter_key)
    question = _question_definition(engine, body, failure['receipt'], counter)
    if (store.checkpoint_get_db(db, ref.run, key + '/question') != pointer
            or engine.artifacts.reference(question, 'candidate_environment_question') != pointer
            or not _registered(engine, db, ref.run, pointer, question)):
        raise StateConflict('Answered preparation changed its original question binding')
    if not isinstance(answered, dict):
        raise StateConflict('Original answered prerequisite receipt is missing')
    row = db.execute('SELECT * FROM questions WHERE id=? AND run_id=?', (answered.get('id'), ref.run)).fetchone()
    if (row is None or store._question(row) != answered or answered.get('superseded')
            or answered.get('key') != question['question_key'] or answered.get('answer') != 'y'
            or any(answered.get(name) != question[name] for name in ('prompt', 'interaction', 'artifact_hash'))):
        raise StateConflict('Preparation answer is not the exact active source-bound retry choice')
    updates = {counter_key: (0 if counter is None else counter) + 1,
        'environment/prerequisite-wait': None,
        'environment/prerequisite-queue': _queue_image(engine, queue_before, body['wait'])}
    value = {'version': 1, 'failure': failure['receipt'], 'question': pointer,
        'question_row': deepcopy(answered), 'queue_before': deepcopy(queue_before)}
    result = {'version': 1, 'input': digest(value), 'updates': updates}
    return value, result, updates, {counter_key: updates[counter_key]}


def answer_projection(engine, db, ref, key, body):
    """Only this normal question consumption can advance the frozen counter."""
    try:
        value = engine.store.checkpoint_get_db(db, ref.run, key + '/answer-input')
        result = engine.store.checkpoint_get_db(db, ref.run, key + '/answer')
        if not value or not result:
            raise StateConflict('Answered preparation lost its complete consumption producers')
        expected, outcome, updates, control_updates = _answer_values(engine, db, ref, key, body,
            value['question'], value['question_row'], value['queue_before'])
        if (value != expected or result != outcome
                or any(engine.store.checkpoint_get_db(db, ref.run, name) != after for name, after in updates.items())):
            raise StateConflict('Answered preparation changed its exact consumed postimage')
        return {'input': value, 'result': result, 'control_updates': control_updates}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Answered preparation proof is missing or corrupt') from exc


def answer_publication(engine, rid, pending, pointer, answered, queue_before, proposed):
    """Join the ordinary counter/wait/queue transaction; no command starts here."""
    try:
        question = engine.artifacts.json(pointer)
        body = engine.artifacts.json(question['failure'])
        ref = CandidateRef.model_validate(body['input']['candidate'])
        key = PREFIX + ref.id
        if ref.run != rid or pending != body['wait']:
            raise StateConflict('Preparation answer belongs to another original failure')
        with engine.store.connect() as db:
            db.execute('BEGIN')
            if require(engine, ref, key, db=db) != body:
                raise StateConflict('Preparation answer lost its original failure source')
            require_question(engine, rid, ref, key, question, db=db)
            value, outcome, updates, _ = _answer_values(engine, db, ref, key, body, pointer, answered, queue_before)
            if proposed != updates or _queue_snapshot(engine.store, db, rid) != queue_before:
                raise StateConflict('Preparation answer changed its actual queue/counter update input')
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Preparation answer input is missing or corrupt') from exc
    def publish(db, actual):
        if (actual != updates or require(engine, ref, key, db=db) != body
                or require_question(engine, rid, ref, key, question, db=db) != pointer
                or _queue_snapshot(engine.store, db, rid) != queue_before
                or engine.store.checkpoint_get_db(db, rid, key + '/answer-input') is not None
                or engine.store.checkpoint_get_db(db, rid, key + '/answer') is not None
                or _answer_values(engine, db, ref, key, body, pointer, answered, queue_before)[:3] != (value, outcome, updates)
                or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'):
            raise StateConflict('Preparation answer changed before its exact normal consumption transaction')
        return {key + '/answer-input': value, key + '/answer': outcome}
    return publish


def revalidation_value(engine, db, ref, key):
    """A distinct current request, never a relabeling of the failed attempt."""
    from .profiles import ProjectProfile
    body = require(engine, ref, key, db=db)
    answer = answer_projection(engine, db, ref, key, body)
    profile = ProjectProfile.detect(Path(ref.source), engine.config.load().project_profile)
    plan = parse_plan(engine.store.checkpoint_get_db(db, ref.run, 'plan'))
    value = {'version': 1, 'run': ref.run, 'candidate': ref.model_dump(),
        'failure': engine.store.checkpoint_get_db(db, ref.run, key)['receipt'],
        'question': engine.store.checkpoint_get_db(db, ref.run, key + '/question'),
        'answer_input': digest(answer['input']), 'answer_result': digest(answer['result']),
        'candidate_record': engine.store.checkpoint_get_db(db, ref.run, engine.authoring.candidates._key(ref.id)),
        'environment': engine.store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id),
        'controls': controls(engine, db, ref.run),
        'profile': {'name': profile.name, 'has_frontend': profile.has_frontend,
                    'node_roots': [path.relative_to(Path(ref.source)).as_posix() for path in profile.node_roots]},
        'selectors': {'environment_file': plan.environment_file, 'requirements_file': plan.requirements_file},
        'resolver_environment': digest({name: value for name, value in os.environ.items()
                                        if name.startswith(('PIP_', 'CONDA_'))})}
    if require(engine, ref, key, db=db) != body:
        raise StateConflict('Revalidation request changed while observing its exact source input')
    return value


def require_revalidation_reservation(engine, db, ref, key):
    value = engine.store.checkpoint_get_db(db, ref.run, key + '/revalidation-input')
    result = engine.store.checkpoint_get_db(db, ref.run, key + '/revalidation')
    choice = engine.store.checkpoint_get_db(db, ref.run, key + '/revalidation-choice')
    current = revalidation_value(engine, db, ref, key)
    from .candidate_preparation_handoff import control_projection as handoff_projection
    handoff = handoff_projection(engine, db, ref)
    if handoff:
        old_controls = {**current['controls']}
        for name, (before, after) in handoff.items():
            if old_controls.get(name) != after:
                raise StateConflict('Integrated preparation lost its exact done postimage')
            old_controls[name] = before
        current = {**current, 'controls': old_controls}
    from .candidate_preparation_success import projection as success_projection
    success = success_projection(engine, db, ref)
    if success:
        old_controls = {**current['controls']}
        for name, (before, after) in success.items():
            if old_controls.get(name) != after:
                raise StateConflict('Successful preparation lost its exact control postimage')
            if before is None:
                old_controls.pop(name, None)
            else:
                old_controls[name] = before
        current = {**current, 'controls': old_controls}
    if engine.store.checkpoint_get_db(db, ref.run, key + '/candidate-gates-input') is not None:
        from .candidate_preparation_gates import candidate_postimage
        if not value or current['candidate_record'] != candidate_postimage(engine.authoring.candidates, db, ref, value['candidate_record']):
            raise StateConflict('Revalidation candidate differs from its controlled gate postimage')
        current = {**current, 'candidate_record': value['candidate_record']}
    if engine.store.checkpoint_get_db(db, ref.run, key + '/completion') is not None:
        from .candidate_environment_metadata import completed_environment
        body = engine.store.checkpoint_get_db(db, ref.run, key + '/input')
        after = completed_environment(engine.authoring.candidates, db, ref, body)
        producer = engine.store.checkpoint_get_db(db, ref.run, key + '/completion-input')
        if (not producer or current['environment'] != after or not value
                or value['environment'] != producer['before']):
            raise StateConflict('Revalidation completion differs from its original environment handover')
        current = {**current, 'environment': producer['before']}
    if engine.store.checkpoint_get_db(db, ref.run, key + '/task-handoff') is not None:
        from .candidate_preparation_task import task_projection
        projection = task_projection(engine.authoring.candidates, db, ref,
            engine.store.checkpoint_get_db(db, ref.run, key + '/input'))
        old_controls = {**current['controls']}
        for name, after in projection.items():
            if not value or old_controls.get(name) != after:
                raise StateConflict('Task handover changed its exact current consumer')
            old_controls[name] = value['controls'][name]
        current = {**current, 'controls': old_controls}
    if engine.store.checkpoint_get_db(db, ref.run, key + '/task-review-input') is not None:
        from .candidate_preparation_review import controlled_updates
        projection = controlled_updates(engine, db, ref, engine.store.checkpoint_get_db(db, ref.run, key + '/input'))
        old_controls = {**current['controls']}
        for name, after in projection.items():
            if not value or old_controls.get(name) != after:
                raise StateConflict('Review postimage differs from its actual current receipt')
            if name in value['controls']:
                old_controls[name] = value['controls'][name]
            else:
                old_controls.pop(name, None)
        current = {**current, 'controls': old_controls}
    if (not value or result != {'version': 1, 'phase': 'reserved', 'input': digest(value), 'native_status': 'not_started'}
            or choice != {'version': 1, 'key': key + '/revalidation', 'input': digest(value)}
            or current != value):
        raise StateConflict('Revalidation reservation lost its one exact source/answer input')
    return result


def reserve_revalidation(engine, ref):
    """Reserve one same-directory readiness attempt; start no native operation."""
    store = engine.store
    key = PREFIX + ref.id
    names = [key + '/revalidation-input', key + '/revalidation-choice', key + '/revalidation']
    with store.connect() as db:
        db.execute('BEGIN')
        if any(store.checkpoint_get_db(db, ref.run, name) is not None for name in names):
            return require_revalidation_reservation(engine, db, ref, key)
        value = revalidation_value(engine, db, ref, key)
    result = {'version': 1, 'phase': 'reserved', 'input': digest(value), 'native_status': 'not_started'}
    choice = {'version': 1, 'key': key + '/revalidation', 'input': digest(value)}
    def publish(db, updates):
        if (updates or any(store.checkpoint_get_db(db, ref.run, name) is not None for name in names)
                or revalidation_value(engine, db, ref, key) != value
                or db.execute('SELECT status FROM runs WHERE id=?', (ref.run,)).fetchone()[0] != 'RUNNING'):
            raise StateConflict('Revalidation request changed before its unique reservation transaction')
        return {names[0]: value, names[1]: choice, names[2]: result}
    store.checkpoints(ref.run, {}, publication=publish)
    with store.connect() as db:
        db.execute('BEGIN')
        return require_revalidation_reservation(engine, db, ref, key)


class ReadinessFrame:
    mode = 'lookup'

    def __init__(self, engine, ref):
        self.engine, self.ref = engine, ref
        self.key = PREFIX + ref.id
        self.platform = platform.platform()  # Observe host input before any publishing transaction.
        with engine.store.connect() as db:
            db.execute('BEGIN')
            self.reservation = require_revalidation_reservation(engine, db, ref, self.key)
            self.input = engine.store.checkpoint_get_db(db, ref.run, self.key + '/revalidation-input')
            body = require(engine, ref, self.key, db=db)
        if self.input['profile']['has_frontend'] or self.input['profile']['node_roots']:
            raise StateConflict('Readiness-only initial revalidation awaits its separate browser/node continuation')
        self.binding = ExecutionBinding.model_validate(body['input']['execution'])
        if self.binding.commands or self.binding.environment:
            raise StateConflict('Readiness lookup needs its original empty environment-preparation binding')

    def guard(self, db=None):
        owned = db is None
        with (self.engine.store.connect() if owned else nullcontext(db)) as db:
            if owned:
                db.execute('BEGIN')
            if (require_revalidation_reservation(self.engine, db, self.ref, self.key) != self.reservation
                    or self.engine.store.checkpoint_get_db(db, self.ref.run, self.key + '/revalidation-input') != self.input):
                raise StateConflict('Readiness scope changed its actual source/answer reservation')

    @contextmanager
    def active(self):
        if _readiness_scope.get() is not None:
            raise StateConflict('Readiness scopes cannot be nested or borrowed')
        ReadinessFrame.guard(self)
        token = _readiness_scope.set(self)
        try:
            self.guard()
            yield self
        finally:
            _readiness_scope.reset(token)

    def receiver(self, candidates, ref, data):
        ReadinessFrame.guard(self)
        from .candidate_preparation_gates import candidate_postimage
        with self.engine.store.connect() as db:
            expected = candidate_postimage(candidates, db, ref, self.input['candidate_record'])
        if (candidates.store.root != self.engine.store.root or ref != self.ref
                or data != expected):
            raise StateConflict('Readiness receiver differs from its exact failed candidate')

    def observe(self, environment):
        from .candidate_workspace import execution_scope
        ReadinessFrame.guard(self)
        with execution_scope(self.binding, self.engine.authoring.candidates):
            _, _, conda, _, inputs = self.engine.environments._preparation_input(Path(self.ref.source),
                self.input['profile']['name'], **self.input['selectors'], _platform=self.platform)
            sealed = self.engine.authoring.candidates.verify_seal(self.ref, self.ref.seal).entries
            paths = set(inputs.manifests) | set(inputs.source_paths)
            if conda is not None:
                paths.add(conda.relative_to(Path(self.ref.source)).as_posix())
            if inputs.local or any(path not in sealed or sealed[path]['kind'] != 'file' for path in paths):
                raise StateConflict('Readiness lookup needs its separately bound local/generated dependency inputs')
        result = self.engine.environments.ready_observation(self.binding, self.input['profile']['name'], environment,
            **self.input['selectors'], _platform=self.platform)
        ReadinessFrame.guard(self)
        return result


def require_readiness_binding(candidates, binding):
    frame = _readiness_scope.get()
    if frame is not None:
        frame.receiver(candidates, binding.candidate, candidates.record(binding.candidate))
        if binding != frame.binding:
            raise StateConflict('Readiness cannot borrow a formal command or another environment binding')


def forbid_readiness_mutation():
    if _readiness_scope.get() is not None:
        raise StateConflict('Readiness-only scope cannot create or mutate an author candidate or gate')


def forbid_readiness_command():
    frame = _readiness_scope.get()
    if frame is not None and frame.mode != 'metadata':
        raise StateConflict('Readiness-only scope cannot dispatch installation or metadata commands')


def readiness_command(manager, argv, workspace, env, writes, reads, options):
    """Only the fixed metadata episode can cross this otherwise readonly scope."""
    frame = _readiness_scope.get()
    if frame is None:
        return None
    from .candidate_environment_metadata import MetadataFrame
    if not isinstance(frame, MetadataFrame):
        raise StateConflict('Readiness lookup cannot run a command')
    return frame.command(manager, argv, workspace, env, writes, reads, options)


def forbid_readiness_provider():
    if _readiness_scope.get() is not None:
        raise StateConflict('Readiness-only scope cannot dispatch a model/provider')


def require_readiness_dispatch():
    frame = _readiness_scope.get()
    if frame is not None:
        frame.guard()


def require_controller_git_read(controller):
    frame = _readiness_scope.get()
    if frame is not None:
        extra = _controller_input_scope.get()
        owned = extra == (frame.engine.project, frame.ref.model_dump(), controller.source)
        if (not controller.readonly or controller.project != frame.engine.project
                or controller.source != Path(frame.ref.source) and not owned):
            raise StateConflict('Readiness cannot borrow another controller Git source or a writer')


@contextmanager
def controller_input_read(engine, ref, before):
    """Observe only this exact managed handoff input, retaining provider denial."""
    import stat

    from .safe_files import directory_fd
    path = Path(before['path'])
    if path != engine.store.root / 'worktrees' / ref.run / 'integration':
        raise StateConflict('Controller input read requires the original managed integration')
    with directory_fd(path) as fd:
        info = os.fstat(fd)
        if [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != before['root']:
            raise StateConflict('Controller input read lost its frozen integration root')
        token = _controller_input_scope.set((engine.project, ref.model_dump(), path))
        try:
            yield
        finally:
            _controller_input_scope.reset(token)


def _ready_value(frame, observation):
    return {'version': 1, 'candidate': frame.ref.model_dump(), 'reservation': frame.reservation,
        'reservation_input': digest(frame.input), 'platform': frame.platform, 'observation': observation}


def _ready_check(frame, value, *, db=None):
    try:
        return _ready_check_value(frame, value, db=db)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Readiness output evidence is missing or corrupt') from exc


def _ready_check_value(frame, value, *, db=None):
    from .environment import Environment
    ReadinessFrame.guard(frame, db)
    if value != _ready_value(frame, value['observation']):
        raise StateConflict('Readiness observation changed its original source/reservation producer')
    raw = value['observation']['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    if frame.observe(environment) != value['observation']:
        raise StateConflict('Readiness observation lost its exact current installed-cache facts')
    return environment


def finish_ready(engine, ref):
    frame = ReadinessFrame(engine, ref)
    key, store, artifacts = frame.key, engine.store, engine.artifacts
    with frame.active():
        with store.connect() as db:
            db.execute('BEGIN')
            value = store.checkpoint_get_db(db, ref.run, key + '/ready-input')
            choice = store.checkpoint_get_db(db, ref.run, key + '/ready-choice')
            pointer = store.checkpoint_get_db(db, ref.run, key + '/ready')
            if not value:
                raise StateConflict('Readiness output lost its independent original producer')
            _ready_check(frame, value, db=db)
            expected = artifacts.reference(value, 'candidate_environment_ready_lookup')
            if choice != {'version': 1, 'input': digest(value), 'output': expected}:
                raise StateConflict('Readiness output lost its one fixed observation choice')
            registered = _registered(engine, db, ref.run, expected, value)
            if pointer is not None:
                if pointer != expected or not registered:
                    raise StateConflict('Completed readiness output lost its actual receipt')
                return value
        if not registered and artifacts.put(value, 'candidate_environment_ready_lookup') != expected:
            raise StateConflict('Readiness receipt changed its original deterministic bytes')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if (store.checkpoint_get_db(db, ref.run, key + '/ready-input') != value
                    or store.checkpoint_get_db(db, ref.run, key + '/ready-choice') != choice
                    or store.checkpoint_get_db(db, ref.run, key + '/ready') is not None
                    or not _registered(engine, db, ref.run, expected, value)):
                raise StateConflict('Readiness receipt changed before its exact final publication')
            _ready_check(frame, value, db=db)
            store._put(db, ref.run, key + '/ready', expected)
    return value


async def lookup_ready(engine, ref):
    """Only observe a ready cache; leave failure, execution and native status intact."""
    reserve_revalidation(engine, ref)
    key = PREFIX + ref.id
    if any(engine.store.get(ref.run, key + '/' + name) is not None for name in ('ready-input', 'ready-choice', 'ready')):
        return finish_ready(engine, ref)
    frame = ReadinessFrame(engine, ref)
    with frame.active():
        environment = await engine.environments.ready_candidate(frame.binding, frame.input['profile']['name'],
            **frame.input['selectors'])
        frame.guard()
        value = _ready_value(frame, frame.observe(environment))
        expected = engine.artifacts.reference(value, 'candidate_environment_ready_lookup')
        with engine.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            _ready_check(frame, value, db=db)
            if any(engine.store.checkpoint_get_db(db, ref.run, key + '/' + name) is not None
                   for name in ('ready-input', 'ready-choice', 'ready')):
                raise StateConflict('Readiness cannot replace another observed cache input')
            engine.store._put(db, ref.run, key + '/ready-input', value)
            engine.store._put(db, ref.run, key + '/ready-choice', {'version': 1, 'input': digest(value), 'output': expected})
    return finish_ready(engine, ref)


async def replay(engine, ref):
    key = PREFIX + ref.id
    if engine.store.get(ref.run, key) is None and engine.store.get(ref.run, key + '/input') is None:
        return
    finish(engine, ref, key)
    body = require(engine, ref, key)
    if engine.store.get(ref.run, key + '/answer') is not None:
        await lookup_ready(engine, ref)
        from .candidate_environment_metadata import complete
        return await complete(engine, ref)
    raise engine._environment_boundary(body['wait'])


def require_no_failure(candidates, ref, data, *, execution=False, publication=None):
    from .candidate_initial_checks import require_execution as require_initial_checks
    from .candidate_initial_environment_runtime import require_execution as require_initial_runtime
    from .candidate_initial_repair import refuse_unadmitted
    if not execution or not (require_initial_runtime(candidates, ref, data)
                             or require_initial_checks(candidates, ref, data)):
        refuse_unadmitted(candidates, ref, data, publication=publication)
    frame = _readiness_scope.get()
    if frame is not None and not execution:
        raise StateConflict('Readiness-only scope cannot authorize or accept a candidate')
    key = PREFIX + ref.id
    with candidates.store.connect() as db:
        environment = candidates.store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) or {}
        if (data.get('failed_preparation') or candidates.store.checkpoint_get_db(db, ref.run, key) is not None
                or candidates.store.checkpoint_get_db(db, ref.run, key + '/input') is not None
                or environment.get('prerequisite')):
            if frame is not None and execution:
                frame.receiver(candidates, ref, data)
                return
            from .candidate_preparation_acceptance import permit
            if permit(candidates, ref, data, execution=execution):
                return
            raise StateConflict('Failed preparation needs its exact independently authorized revalidation episode')
