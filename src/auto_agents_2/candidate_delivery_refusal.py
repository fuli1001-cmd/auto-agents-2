"""Retain an actual delivery author scope refusal before any formal execution."""
from pathlib import Path

from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .review_authority import source_identity
from .util import digest
from .workspace import path_allowed


def require_source(service, rid, pending):
    candidates = service.candidates
    ref = CandidateRef.model_validate(pending['candidate'])
    data = candidates.record(ref)
    seal = candidates.verify_seal(ref, ref.seal)
    spec = pending['spec']
    author_key = 'authoring/' + digest([spec['operation'], spec['generation']])
    author = service.store.get(rid, author_key, {})
    outside = [row for row in seal.author_delta if not path_allowed(row['path'], spec['allowed_paths'])]
    if (ref.run != rid or spec.get('purpose') != 'delivery_repair' or data['spec'] != spec
            or pending.get('phase') not in {'sealed', 'rejected'} or not outside
            or data['status'] != 'AUTHOR_SEALED' or data.get('author_seal') != ref.seal
            or data.get('writer', {}).get('status') != 'cleaned' or data.get('cleanup', {}).get('status') != 'cleaned'
            or data.get('acceptance') or data.get('precheck') or data.get('execution_gate') or data.get('derivations')
            or service.store.get(rid, 'candidate-environment/' + ref.id) is not None
            or author.get('status') != 'sealed' or author.get('candidate') != ref.model_dump()
            or author.get('metadata') != pending.get('metadata')):
        raise StateConflict('Delivery scope refusal lost its actual cleaned unaccepted source')
    parent = CandidateRef.model_validate(pending['parent'])
    parent_data = candidates.execution_state(parent)
    candidates.verify_seal(parent, parent.seal)
    if not parent_data.get('acceptance') or data.get('parent') != parent.model_dump():
        raise StateConflict('Delivery scope refusal lost its accepted parent source')
    return ref, data, author_key, author, parent_data, outside


def retain(service, rid, integration, pending, error):
    store = service.store
    ref, data, author_key, author, parent, outside = require_source(service, rid, pending)
    service.require_inputs(rid, integration, pending)
    permit_key = pending['permit']
    permit = service.engine.recovery_policy.validate_consumption(rid, permit_key, expected={'repair'})
    if (not permit or permit.get('phase') != 'started' or permit != pending['permit_record']
            or spec_permits(pending) != [permit_key]):
        raise StateConflict('Delivery scope refusal lacks its exact unused repair permit')
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    cycle = store.get(rid, cycle_key)
    value = {'version': 1, 'kind': 'delivery_scope_refusal', 'run': rid, 'operation': service.key,
        'candidate': ref.model_dump(), 'candidate_record': data, 'pending': pending,
        'author_key': author_key, 'author': author, 'parent_record': parent,
        'outside_scope': outside, 'error': str(error), 'permit': permit_key, 'permit_record': permit,
        'cycle_key': cycle_key, 'cycle': cycle, 'guards': service.guards}
    archive = service.artifacts.put(value, 'delivery_scope_refusal')
    outcome = {'status': 'rejected', 'reason_code': 'candidate_scope', 'candidate': ref.model_dump(), 'evidence': archive}
    updates = service.engine.recovery_policy.completion_updates(rid, permit_key, outcome)
    if updates.get(permit_key) != {**permit, 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)}:
        raise StateConflict('Delivery scope refusal cannot replace a completed permit')
    if cycle is None or updates.get(cycle_key) != {**cycle, 'phase': 'completed', 'outcomes': outcome}:
        raise StateConflict('Delivery scope refusal lost its matching cycle')
    rejected = {**pending, 'phase': 'rejected', 'scope_refusal': archive}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        def get(key):
            return store._submitted_answers(db, rid) if key == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, key)
        if (get(service.key) != pending or get(permit_key) != permit or get(cycle_key) != cycle
                or get(author_key) != author or get(candidates_key(ref)) != data
                or any(get(key) != expected for key, expected in service.guards.items())
                or source_identity(get) != pending['authority_sources']
                or store.task_origin_state(rid) != pending['origin_state']):
            raise StateConflict('Delivery scope refusal inputs changed before terminal publication')
        service.require_inputs(rid, integration, pending)
        if require_source(service, rid, pending) != (ref, data, author_key, author, parent, outside):
            raise StateConflict('Delivery scope refusal scene changed before publication')
        if service.artifacts.json(archive) != value:
            raise StateConflict('Delivery scope refusal archive changed')
        store._put(db, rid, service.key, rejected)
        store._put(db, rid, service.key + '/scope-refusal', archive)
        for key, row in updates.items():
            store._put(db, rid, key, row)
    return rejected


def candidates_key(ref):
    return 'workspace-candidate/' + ref.id


def spec_permits(pending):
    return pending.get('spec', {}).get('permits')


def require_rejected(engine, rid, repair_key, repair, *, successor=None):
    """Read a refusal without reauthoring, rechecking or refreshing its outcome."""
    from .candidate_final import CandidateFinal
    archive = repair.get('scope_refusal')
    if not archive or engine.store.get(rid, repair_key + '/scope-refusal') != archive:
        raise StateConflict('Delivery scope refusal lost its independent archive producer')
    value = engine.artifacts.json(archive)
    service = CandidateFinal(engine, key=repair_key)
    service.guards = value['guards']
    pending = value['pending']
    if repair != {**pending, 'phase': 'rejected', 'scope_refusal': archive}:
        raise StateConflict('Delivery scope refusal consumer changed')
    ref, data, author_key, author, parent, outside = require_source(service, rid, repair)
    if (data != value['candidate_record'] or author != value['author'] or parent != value['parent_record']
            or outside != value['outside_scope'] or author_key != value['author_key']):
        raise StateConflict('Delivery scope refusal source or author evidence changed')
    outcome = {'status': 'rejected', 'reason_code': 'candidate_scope', 'candidate': ref.model_dump(), 'evidence': archive}
    terminal = {**value['permit_record'], 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)}
    cycle = {**value['cycle'], 'phase': 'completed', 'outcomes': outcome}
    service.guards = {**value['guards'], value['permit']: terminal, value['cycle_key']: cycle}
    if successor is not None:
        require_successor_permit(engine, rid, successor, value)
        service.guards['recovery/delivery-action'] = successor
    service.require_inputs(rid, Path(repair['integration']), repair)
    if engine.store.get(rid, value['permit']) != terminal or engine.store.get(rid, value['cycle_key']) != cycle:
        raise StateConflict('Delivery scope refusal permit/cycle changed')
    return value


def _successor_feedback(value, archive):
    return {'candidate_scope_refusal': {'candidate': value['candidate'], 'seal': value['candidate']['seal'],
        'outside_scope': value['outside_scope'], 'allowed_paths': value['pending']['spec']['allowed_paths'],
        'reason_code': 'candidate_scope', 'source_receipt': archive},
        'previous_repair_operation': value['operation']}


def require_successor_permit(engine, rid, key, value):
    from .candidate_workspace import source_identity_scope
    from .workspace import tree_hash
    permit = engine.recovery_policy.validate_consumption(rid, key, expected={'repair'})
    ref = CandidateRef.model_validate(value['candidate'])
    data = engine.authoring.candidates.record(ref)
    feedback = _successor_feedback(value, engine.store.get(rid, value['operation'] + '/scope-refusal'))
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        source_hash = tree_hash(Path(ref.source))
    evidence = (permit or {}).get('authority_failure', {}).get('evidence', {})
    if (not permit or permit.get('phase') != 'started'
            or permit.get('owner') != 'delivery' or permit.get('source_hash') != source_hash
            or permit.get('plan_hash') != digest(None) or permit.get('outcome')
            or evidence.get('allowed_paths') != value['pending']['spec']['allowed_paths']
            or any(evidence.get(name) != item for name, item in feedback.items())
            or engine.store.get(rid, 'recovery/delivery-action') != key or key == value['permit']):
        raise StateConflict('Delivery scope successor lacks its new exact unused source-bound repair permit')
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    cycle = engine.store.get(rid, cycle_key)
    if (not cycle or cycle.get('id') != permit['cycle_id'] or cycle.get('owner') != 'delivery'
            or cycle.get('failure_id') != permit['action']['failure_id'] or cycle.get('phase') != 'reserved'
            or key not in cycle.get('permits', []) or cycle.get('outcomes')):
        raise StateConflict('Delivery scope successor lost its exact active permit/cycle association')
    return permit, feedback


def require_authorized(service, rid, key, record, repair_key, repair, db):
    store, engine = service.store, service.engine
    value = require_rejected(engine, rid, repair_key, repair, successor=record['permit'])
    expected_input = {'refusal': repair['scope_refusal'], 'repair_key': repair_key, 'repair': repair,
        'authority': value['pending']['authority_sources'], 'origin_state': value['pending']['origin_state'],
        'budget': value['pending']['reserved_budget']}
    try:
        inputs = service.artifacts.json(record['inputs'])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict('Delivery scope successor input archive is unavailable') from exc
    permit, feedback = require_successor_permit(engine, rid, record['permit'], value)
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    if (store.checkpoint_get_db(db, rid, key) != record
            or store.checkpoint_get_db(db, rid, key + '/input') != record['inputs'] or inputs != expected_input
            or record.get('phase') != 'authorized' or record.get('refusal') != repair['scope_refusal']
            or record.get('permit_record') != permit or record.get('feedback') != feedback
            or record.get('cycle_key') != cycle_key or store.checkpoint_get_db(db, rid, cycle_key) != record.get('cycle')
            or source_identity(lambda name: store._submitted_answers(db, rid) if name == 'authority/submitted-answers'
                               else store.checkpoint_get_db(db, rid, name)) != inputs['authority']
            or store.task_origin_state(rid) != inputs['origin_state']
            or store.checkpoint_get_db(db, rid, 'rounds/delivery') != inputs['budget']):
        raise StateConflict('Delivery scope successor authorization input/permit/cycle changed')
    return value


async def authorize_successor(service, rid, repair_key, repair):
    """Use the ordinary decision owner; this step grants no writer or round."""
    from .candidate_final_recovery import scope
    engine, store = service.engine, service.store
    key = repair_key + '/scope-successor-authorization'
    record = store.get(rid, key)
    if record is not None and record.get('phase') != 'authorized':
        raise StateConflict('Delivery scope successor authorization outcome is unknown; preserve its reservation')
    value = require_rejected(engine, rid, repair_key, repair, successor=record['permit'] if record else None)
    if record is not None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require_authorized(service, rid, key, record, repair_key, repair, db)
        return key, record
    feedback = _successor_feedback(value, repair['scope_refusal'])
    # Freeze this authorization's actual input before any independent call.
    inputs = {'refusal': repair['scope_refusal'], 'repair_key': repair_key, 'repair': repair,
        'authority': engine.authority.identity(rid), 'origin_state': store.task_origin_state(rid),
        'budget': store.get(rid, 'rounds/delivery')}
    intent = service.artifacts.put(inputs, 'delivery_scope_successor_input')
    started_record = {'version': 1, 'phase': 'authorizing', 'inputs': intent}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_rejected(engine, rid, repair_key, repair)
        if store.checkpoint_get_db(db, rid, key) is not None:
            raise StateConflict('Delivery scope successor already has an authorization owner')
        if store.checkpoint_get_db(db, rid, key + '/input') is not None:
            raise StateConflict('Delivery scope successor input already has an owner')
        store._put(db, rid, key + '/input', intent)
        store._put(db, rid, key, started_record)
    ref = CandidateRef.model_validate(value['candidate'])
    with scope(engine, {'candidate': ref.model_dump()}):
        action = await engine.recovery.delivery_decision(rid, Path(ref.source), feedback,
            value['pending']['spec']['allowed_paths'], observation=digest([key, repair['scope_refusal']]))
    if action != 'repair':
        raise StateConflict('Delivery scope refusal needs a new scoped repair; recheck cannot accept its illegal delta')
    permit_key = store.get(rid, 'recovery/delivery-action')
    permit, feedback = require_successor_permit(engine, rid, permit_key, value)
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    cycle = store.get(rid, cycle_key)
    completed = {**started_record, 'phase': 'authorized', 'refusal': repair['scope_refusal'],
        'permit': permit_key, 'permit_record': permit, 'cycle_key': cycle_key, 'cycle': cycle, 'feedback': feedback}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        def get(name):
            return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
        if (get(key) != started_record or get(repair_key) != repair or get(permit_key) != permit or get(cycle_key) != cycle
                or source_identity(get) != inputs['authority'] or store.task_origin_state(rid) != inputs['origin_state']
                or get('rounds/delivery') != inputs['budget'] or service.artifacts.json(intent) != inputs):
            raise StateConflict('Delivery scope successor inputs changed before authorization publication')
        require_rejected(engine, rid, repair_key, repair, successor=permit_key)
        require_successor_permit(engine, rid, permit_key, value)
        store._put(db, rid, key, completed)
        require_authorized(service, rid, key, completed, repair_key, repair, db)
    return key, completed


def decision_basis(engine, rid, work, feedback, scopes):
    """A scope refusal is a different real stage from its preceding runtime fault."""
    key = feedback.get('previous_repair_operation')
    fact = feedback.get('candidate_scope_refusal')
    if not isinstance(key, str) or not isinstance(fact, dict):
        raise StateConflict('Delivery scope decision lacks its controller refusal receipt')
    repair = engine.store.get(rid, key, {})
    value = require_rejected(engine, rid, key, repair)
    if (feedback != _successor_feedback(value, repair['scope_refusal'])
            or scopes != repair['spec']['allowed_paths'] or Path(work) != Path(value['candidate']['source'])
            or engine.store.get(rid, 'rounds/delivery') != repair['reserved_budget']
            or repair['spec']['generation'] != repair['reserved_budget']['round']):
        raise StateConflict('Delivery scope decision source, scope or consumed author round changed')
    return {'step': 'delivery_candidate_scope', 'kind': 'proposal', 'attempt': repair['spec']['generation']}
