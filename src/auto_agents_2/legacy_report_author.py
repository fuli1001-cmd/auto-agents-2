"""Bind an already reserved historical report-recovery round to direct authoring."""
from pathlib import Path

from .faults import StateConflict
from .util import digest


def controlled_preimages(engine, rid, input_key, input_record, db):
    store = engine.store
    initialization = store.checkpoint_get_db(db, rid, input_key + '/initialization', {})
    receipt = initialization.get('receipt')
    if not receipt:
        return {}
    key = 'legacy-report-author/' + receipt['hash']
    record = store.checkpoint_get_db(db, rid, key)
    if record is None:
        return {}
    body = engine.artifacts.json(record['intent'])
    inputs = input_record['inputs']
    task_key = 'develop/task/' + inputs['task']['id']
    state_key = 'task_state/' + inputs['task']['id']
    if (record != {**body, 'intent': record['intent']} or body.get('input_key') != input_key
            or body.get('input') != input_record or body.get('initialization') != receipt
            or body.get('previous') != inputs['guards'][task_key]
            or body.get('previous_state') != inputs['guards'][state_key]
            or body.get('origin_state') != inputs['origins']
            or store.checkpoint_get_db(db, rid, task_key) != body['consumer']
            or store.checkpoint_get_db(db, rid, state_key) != body['state']):
        raise StateConflict('Historical report author reservation lost its exact controlled postimage')
    return {task_key: body['previous'], state_key: body['previous_state']}


def reserve(engine, rid, task, base, plan, saved, context):
    from .candidate_workspace import CandidateSpec
    from .legacy_report_reassessment import prepare_initialization, require
    from .task_feedback import author_input, selected_feedback
    store = engine.store
    value = prepare_initialization(engine, rid, task, base, plan, saved)
    input_key = value['input_owner']
    captured = store.get(rid, input_key)
    inputs = captured['inputs']
    origin = task.origin_id or task.id
    counter = inputs['origins']['budgets'].get(origin, {})
    state_key = 'task_state/' + task.id
    previous_state = inputs['guards'][state_key]
    state = {**(previous_state or {'version': 1, 'revision': 1}), 'implementation': 'in_progress', 'evidence': 'absent'}
    contracts = {'task': digest(task.model_dump()), 'plan': digest(plan.model_dump()), 'authority': digest(inputs['authority'])}
    if policy := inputs['guards'].get('skills/policy'):
        contracts['task_skill_policy'] = policy['hash']
    spec = CandidateSpec.for_run(store, run=rid, operation='develop/task/' + task.id, stage='implement', purpose='implementation',
        task=task.id, origin=origin, generation=counter.get('round', 0), revision=str(state['revision']),
        allowed_paths=task.allowed_paths, generated_paths=[p for p in task.allowed_paths if p.endswith('package-lock.json')],
        sensitive_paths=inputs['sensitive_paths'], contracts=contracts)
    key = 'legacy-report-author/' + value['receipt']['hash']
    existing = store.get(rid, key)
    if existing is not None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(engine, rid, input_key, captured, db)
        if existing['spec'] != spec.model_dump():
            raise StateConflict('Historical report reserved author scope changed')
        return existing['consumer']
    feedback = selected_feedback(saved)
    request = engine._candidate_task_request(rid, task, Path(inputs['workspace']), plan, context, state, feedback, saved)
    consumer = {'output_protocol': 'workspace-files-v1', 'phase': 'authoring', 'base': base, 'contracts': contracts,
        'authority_sources': inputs['authority'], 'generation': counter['round'], 'request': request,
        'source_hash': inputs['source_hash'], 'observation_id': ['implementation', origin, counter['round']],
        'previous_evidence': saved, 'feedback': feedback, 'baseline_initialization': value, 'legacy_report_author': key}
    consumer['author_input'] = author_input(engine, rid, task, consumer, feedback, capture='author_invocation')
    body = {'version': 1, 'phase': 'reserved', 'input_key': input_key, 'input': captured,
        'initialization': value['receipt'], 'spec': spec.model_dump(), 'previous': saved, 'previous_state': previous_state,
        'consumer': consumer, 'state': state, 'origin_state': inputs['origins']}
    intent = engine.artifacts.put(body, 'legacy_report_author_reservation')
    record = {**body, 'intent': intent}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(engine, rid, input_key, captured, db)
        if store.checkpoint_get_db(db, rid, key) is not None:
            raise StateConflict('Historical report author was concurrently reserved')
        store._put(db, rid, key, record)
        store._put(db, rid, 'develop/task/' + task.id, consumer)
        store._put(db, rid, state_key, state)
        require(engine, rid, input_key, captured, db)
    return consumer
