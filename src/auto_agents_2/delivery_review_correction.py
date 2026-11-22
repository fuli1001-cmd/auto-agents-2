"""Exact existing bounded correction of a source-bound delivery final review."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from .evidence import invocation_identity
from .faults import StateConflict
from .util import digest
from .workspace import tree_hash

_scope = ContextVar('delivery_final_review_response_correction', default=None)


def review_operation(stage, operation, access):
    return (stage == 'verify' and operation.startswith('delivery/design-reentry/')
        and operation.endswith('/final-review') and access is not None
        and access.mode == 'read_only' and access.purpose == 'final_review'
        and access.candidate is not None and not access.lease)


def state_key(engine, rid, stage, operation, request, schema, work, access):
    return 'proposal-recovery/requests/' + digest([stage, operation, request, schema.model_json_schema(),
        str(work), tree_hash(work), engine.store.run(rid)['data'].get('replans', 0), access.model_dump()])


def retry_request(context, schema, state, attempt):
    return {**context, 'validation_feedback': {
        'code': 'invalid_structured_response', 'schema': schema.__name__, 'attempt': attempt,
        'instruction': 'Return one complete result satisfying the supplied schema. Preserve the original task, '
                       'constraints and evidence; this retry does not approve any gate.',
        'previous_feedback': context.get('validation_feedback'),
        **({'authority_validation': state['authority_validation']} if state.get('authority_validation') else {}),
    }}


def _state(engine, rid, stage, operation, request, schema, work, access, key, state):
    store = engine.store
    if (not review_operation(stage, operation, access) or str(work) != access.candidate.source
            or access.candidate.run != rid or access.input_seal != access.candidate.seal
            or key != state_key(engine, rid, stage, operation, request, schema, work, access)
            or store.get(rid, key) != state or state.get('authority_rejections') != 1
            or state.get('authority_validation', {}).get('contract') != 'review_authority'):
        raise StateConflict('Final review correction lost its exact prior authority response or task source')
    return store


def _permit(engine, store, rid, operation, key, state, *, require_completed=False):
    if state.get('phase') not in {'authorized', 'completed'} or state.get('attempt') != 1:
        raise StateConflict('Final review correction requires the existing single authorized response retry')
    failure = state['active']['failure']
    owner = 'proposal/' + digest(['verify', operation])
    if (state['active']['attempt'] != 1 or state['permit_active'] != state['active']
            or failure['origin_id'] != owner or failure['component'] != 'provider_response'
            or failure['evidence_refs'] != [key]
            or failure['evidence']['response_contract']['operation'] != operation):
        raise StateConflict('Final review correction failure belongs to another authority response')
    permit = engine.recovery_policy.validate_consumption(rid, state['permit'], expected={'recheck'})
    if (not permit or permit['action']['failure_id'] != failure['id'] or permit['action']['budget_owner'] != owner
            or permit.get('authority_failure') != failure or permit['phase'] not in {'started', 'completed'}):
        raise StateConflict('Final review correction lost its exact same-source recheck permit')
    cycle = store.get(rid, 'recovery/cycles/' + permit['cycle_id'])
    if (not cycle or cycle['id'] != permit['cycle_id'] or cycle['id'] != digest([owner, failure['id'], 1])
            or cycle['owner'] != owner or cycle['failure_id'] != failure['id'] or cycle['observation'] != 1
            or state['permit'] not in cycle['permits'] or (require_completed and permit['phase'] != 'completed')):
        raise StateConflict('Final review correction lost its exact bounded cycle')
    return permit, cycle


@contextmanager
def dispatch_scope(engine, rid, stage, operation, request, schema, work, access, key, state, route):
    if not review_operation(stage, operation, access) or not state.get('authority_rejections'):
        yield
        return
    value = (engine, rid, stage, operation, deepcopy(request), schema, work, access, key, deepcopy(state), route, {})
    token = _scope.set(value)
    try:
        yield
    finally:
        _scope.reset(token)


def _require_decision(engine, store, rid, stage, operation, context, schema, work, access, parent, state):
    from .decisions import DecisionResult
    from .recovery_policy import _decision_source
    expected = parent.model_copy(update={'purpose': 'decision'})
    request_key, slash, count = operation.rpartition('/')
    source = _decision_source.get()
    row = store.get(rid, request_key)
    if (stage != 'decision' or schema is not DecisionResult or access != expected
            or source is None or source[1:] != (rid, str(work), access)
            or not slash or not request_key.startswith('decisions/requests/')
            or count not in {'1', '2'} or not row or row.get('pending') is not True
            or str(row.get('attempts')) != count or row.get('result') or state.get('phase') != 'rejected'):
        raise StateConflict('Final review correction cannot borrow another recovery decision')
    source[0]()
    request = row['request']
    failure = state['active']['failure']
    if (request.get('kind') != 'recovery_action' or request.get('owner') != failure['origin_id']
            or request.get('evidence', {}).get('failure') != failure
            or set(request.get('scope', {}).get('candidates', {})) != {'recheck'}
            or request['scope']['candidates']['recheck']['failure_id'] != failure['id']
            or not request['scope'].get('one_action') or request['scope'].get('tasks')
            or request['scope'].get('allowed_paths')):
        raise StateConflict('Final review correction decision changed its original action and same source')
    raw = {'decision_request': request, **row['attempt_context']}
    normalized, normalized_schema = engine._prepare_invocation_context('decision', raw, DecisionResult, work, rid, operation, access)
    frozen = store.get(rid, 'recovery/invocation-inputs/' + digest(['decision', operation]))
    if (context != normalized or normalized_schema is not schema or not frozen or frozen['context'] != context
            or frozen['source_hash'] != tree_hash(work)):
        raise StateConflict('Final review correction decision changed its exact outgoing request or schema')


def require_dispatch(stage, work, rid, operation, access, context, schema, parent_run, ref, parent_access,
                     parent_operation, parent_request, parent_schema):
    selected = _scope.get()
    if selected is None:
        return False
    engine, run, role, original, initial, original_schema, source, binding, key, state, route, claim = selected
    if (rid != run or run != parent_run or source != work or str(source) != ref.source or original != parent_operation
            or parent_access != binding or ref != binding.candidate
            or initial != parent_request or original_schema.model_json_schema() != parent_schema):
        raise StateConflict('Final review correction crossed its original source-bound owner')
    store = _state(engine, rid, role, original, initial, original_schema, source, binding, key, state)
    if route == 'decision':
        _require_decision(engine, store, rid, stage, operation, context, schema, work, access, binding, state)
    elif route == 'retry':
        permit, _ = _permit(engine, store, rid, original, key, state)
        if (stage != role or operation != original + '/response-retry/1' or access != binding
                or permit['phase'] != 'started' or state['phase'] != 'authorized'
                or context != retry_request(initial, original_schema, state, 1)
                or schema is None or schema.model_json_schema() != parent_schema):
            raise StateConflict('Final review correction changed its exact one-shot review call')
        _record_retry_launch(engine, rid, original, context, schema, access, key, state, claim)
    else:
        raise StateConflict('Unknown final review correction authority')
    return True


def _launch_value(operation, request, schema, access, start):
    return {'version': 1, 'start': digest(start), 'operation': operation + '/response-retry/1',
            'request': digest(request), 'schema': digest(schema.model_json_schema()), 'access': access.model_dump()}


def _record_retry_launch(engine, rid, operation, request, schema, access, key, state, claim):
    store, prefix = engine.store, operation + '/correction/'
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if store.checkpoint_get_db(db, rid, key) != state:
            raise StateConflict('Final review correction changed before dispatch')
        start = store.checkpoint_get_db(db, rid, prefix + 'start')
        if not start:
            raise StateConflict('Final review correction dispatch lost its exact action start')
        value = _launch_value(operation, request, schema, access, start)
        known = store.checkpoint_get_db(db, rid, prefix + 'launch')
        if claim.get('actual'):
            if known != value:
                raise StateConflict('Final review correction launch proof changed at its native boundary')
            return
        if known is not None:
            raise StateConflict('Final review correction launched without exact completed response; do not replay')
        store._put(db, rid, prefix + 'launch', value)
        claim['actual'] = True


def corrected_receipt(engine, rid, stage, operation, request, schema, work, access, logical, *, require_completed=True):
    """Bind the logical acceptance consumer to the actual single corrected call."""
    from .providers import ProviderRouter
    key = state_key(engine, rid, stage, operation, request, schema, work, access)
    state = engine.store.get(rid, key, {})
    store = _state(engine, rid, stage, operation, request, schema, work, access, key, state)
    permit, cycle = _permit(engine, store, rid, operation, key, state, require_completed=require_completed)
    physical_op = operation + '/response-retry/1'
    physical = store.get(rid, 'invocation/' + physical_op)
    physical_request = retry_request(request, schema, state, 1)
    execution = engine.agent.execution_identity(stage) if isinstance(engine.agent, ProviderRouter) else None
    cfg, source = engine.config.load(), tree_hash(work)
    try:
        start = store.get(rid, operation + '/correction/start')
        launch = store.get(rid, operation + '/correction/launch')
        if (not start or launch != _launch_value(operation, physical_request, schema, access, start)
                or not physical or store.get(rid, 'provider-result/' + operation) is not None
                or 'recovered_from' in physical or logical != {**physical, 'recovered_from': physical_op,
                    'identity': invocation_identity(stage, request, schema, work, cfg, source, execution)}
                or physical['identity'] != invocation_identity(stage, physical_request, schema, work, cfg, source, execution)
                or engine.artifacts.json(physical['artifact']) != logical['result']):
            raise StateConflict('Final review correction lost its exact physical invocation or logical alias')
        outcome = {'status': 'response_validated', 'response_hash': digest(logical['result'])}
        if permit['phase'] == 'completed':
            if (permit['outcome'] != outcome or permit['outcome_hash'] != digest(outcome)
                    or cycle['phase'] != 'completed' or cycle['outcomes'] != outcome):
                raise StateConflict('Final review correction lost its exact completed action and cycle')
        if state['phase'] == 'completed':
            if permit['phase'] != 'completed' or engine.artifacts.json(state['result']) != logical['result']:
                raise StateConflict('Final review correction lost its completed proposal response')
        elif require_completed:
            raise StateConflict('Final review correction may not become a final gate before its original action completes')
        return physical_op, physical_request, key, state
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Final review correction invocation evidence is missing or corrupt') from exc

def reconcile(engine, rid, current, logical, key, state, access):
    """No dispatch: finish an exact physical response already verified by the caller."""
    if state['phase'] == 'completed':
        return
    store = engine.store
    outcome = {'status': 'response_validated', 'response_hash': digest(logical['result'])}
    operation = state['active']['failure']['evidence']['response_contract']['operation']
    if not finish_attempt(engine, rid, 'verify', operation, access, state, outcome):
        raise StateConflict('Final review correction cannot reconcile outside its exact owner')
    result = engine.artifacts.put(logical['result'], 'recovered_proposal')
    physical = store.get(rid, 'invocation/' + logical['recovered_from'])

    def publication(db, updates):
        current(db)
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        if (get(key) != state or get('invocation/' + operation) != logical
                or get('invocation/' + logical['recovered_from']) != physical
                or engine.artifacts.json(result) != logical['result']):
            raise StateConflict('Final review correction changed before exact response reconciliation')
        return {}

    store.checkpoints(rid, {key: {**state, 'phase': 'completed', 'result': result}}, publication=publication)


def _owner(engine, rid, stage, operation, access):
    if not review_operation(stage, operation, access):
        return None
    from .delivery_design_reentry import _final_review_dispatch
    selected = _final_review_dispatch.get()
    if selected is None:
        return None
    guard, run, ref, parent_access, parent_operation = selected
    if (run != rid or ref != access.candidate or parent_access != access or parent_operation != operation):
        raise StateConflict('Final correction control belongs to a different original owner')
    return guard


def authorization_publication(engine, rid, stage, operation, context, schema, work, access, key, state):
    guard = _owner(engine, rid, stage, operation, access)
    if guard is None or not state.get('authority_rejections'):
        return None
    store, prefix = engine.store, operation + '/correction/'
    failure = state['active']['failure']
    cycle_id = digest([failure['origin_id'], failure['id'], 1])
    permit_key = 'recovery/permits/' + digest([cycle_id, 'proposal-response'])
    cycle_key = 'recovery/cycles/' + cycle_id

    def publication(db, updates, receipt, receipt_value):
        guard(db)
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        if (get(key) != state or get(prefix + 'authorization') is not None
                or get(permit_key) is not None or get(cycle_key) is not None
                or not updates.get(permit_key) or not updates.get(cycle_key)):
            raise StateConflict('Final review cannot replace another correction authorization')
        value = {'version': 1, 'original_input': get(operation + '/input'), 'request': digest(context),
            'schema': digest(schema.model_json_schema()), 'candidate': access.candidate.model_dump(),
            'response_owner': key, 'failure': failure, 'before': {permit_key: None, cycle_key: None},
            'reserved': {permit_key: updates[permit_key], cycle_key: updates[cycle_key]},
            'decision': receipt, 'applied': receipt_value}
        _authorization_controls(operation, value)
        return {prefix + 'authorization': value}
    return publication


def _authorization_controls(operation, value):
    failure = value['failure']
    owner = 'proposal/' + digest(['verify', operation])
    cid = digest([owner, failure['id'], 1])
    permit_key = 'recovery/permits/' + digest([cid, 'proposal-response'])
    cycle_key = 'recovery/cycles/' + cid
    reserved = value['reserved']
    permit, cycle = reserved[permit_key], reserved[cycle_key]
    applied = value['applied']
    request = applied['request']
    selected = request.get('scope', {}).get('candidates', {})
    if (value['version'] != 1 or value['before'] != {permit_key: None, cycle_key: None}
            or set(reserved) != set(value['before']) or failure['origin_id'] != owner
            or failure['evidence_refs'] != [value['response_owner']]
            or failure['evidence']['response_contract']['operation'] != operation
            or failure['evidence']['response_contract']['failed_responses'] != 1
            or permit.get('owner') != owner or permit.get('cycle_id') != cid or permit.get('phase') != 'reserved'
            or permit.get('authority_failure') != failure or permit.get('task_scopes')
            or permit.get('action') != selected.get('recheck') or set(selected) != {'recheck'}
            or cycle.get('owner') != owner or cycle.get('id') != cid or cycle.get('phase') != 'reserved'
            or cycle.get('observation') != 1 or cycle.get('failure_id') != failure['id']
            or cycle.get('permits') != [permit_key] or cycle.get('outcomes')
            or applied.get('applied') is not True or applied.get('actor') != permit.get('actor')
            or request.get('owner') != owner or request.get('evidence', {}).get('failure') != failure
            or request['scope'].get('cycle_id') != cid or not request['scope'].get('one_action')
            or applied.get('result', {}).get('action') != 'approve'
            or applied.get('result', {}).get('selected_action') != 'recheck'
            or value['decision'] != 'decisions/applied/' + digest([permit_key, request])):
        raise StateConflict('Final review correction has no exact original readonly authorization')
    return permit_key, cycle_key


def start_publication(engine, rid, stage, operation, access, key, state):
    guard = _owner(engine, rid, stage, operation, access)
    if guard is None or not state.get('attempt'):
        return None
    store, prefix = engine.store, operation + '/correction/'
    authorization = store.get(rid, prefix + 'authorization')
    if not authorization:
        raise StateConflict('Final review correction lost its independent authorization before start')
    permit_key, cycle_key = _authorization_controls(operation, authorization)
    if (authorization['response_owner'] != key or state['permit'] != permit_key
            or state['permit_active']['failure'] != authorization['failure']):
        raise StateConflict('Final review correction cannot borrow an earlier action')
    def publication(db, updates):
        guard(db)
        expected = {permit_key: {**authorization['reserved'][permit_key], 'phase': 'started'}}
        if (store.checkpoint_get_db(db, rid, prefix + 'authorization') != authorization
                or store.checkpoint_get_db(db, rid, prefix + 'start') is not None
                or store.checkpoint_get_db(db, rid, key) != state or updates != expected
                or any(store.checkpoint_get_db(db, rid, name) != authorization['reserved'][name]
                       for name in (permit_key, cycle_key))):
            raise StateConflict('Final review correction changed before its exact action start')
        return {prefix + 'start': {'version': 1, 'authorization': digest(authorization), 'started': expected}}
    return publication


def _finish_value(operation, authorization, start, outcome):
    permit_key, cycle_key = _authorization_controls(operation, authorization)
    begun = {**authorization['reserved'][permit_key], 'phase': 'started'}
    if start != {'version': 1, 'authorization': digest(authorization), 'started': {permit_key: begun}}:
        raise StateConflict('Final review correction lost its exact started action')
    if outcome == {'status': 'invalid_structured_response'} or (
            set(outcome) == {'status', 'response_hash'} and outcome['status'] == 'response_validated'):
        return {'version': 1, 'start': digest(start), 'outcome': outcome,
            'completed': {permit_key: {**begun, 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)},
                          cycle_key: {**authorization['reserved'][cycle_key], 'phase': 'completed', 'outcomes': outcome}}}
    raise StateConflict('Unknown final review correction outcome')


def _require_outcome(engine, db, rid, operation, authorization, outcome):
    store = engine.store
    def get(name):
        return store.checkpoint_get_db(db, rid, name)
    state = get(authorization['response_owner'])
    prefix = operation + '/correction/'
    launch = get(prefix + 'launch')
    if (not launch or launch['start'] != digest(get(prefix + 'start'))
            or launch['operation'] != operation + '/response-retry/1'
            or launch['access']['candidate'] != authorization['candidate']
            or launch['schema'] != authorization['schema']):
        raise StateConflict('Final correction outcome has no exact registered dispatch')
    if outcome['status'] == 'invalid_structured_response':
        if (not state or state.get('phase') != 'rejected' or state.get('authority_rejections') != 2
                or state.get('active', {}).get('attempt') != 2
                or state.get('permit_active', {}).get('failure') != authorization['failure']
                or state['active']['failure']['evidence']['response_contract']['operation'] != operation
                or get('invocation/' + operation) is not None):
            raise StateConflict('Final correction refusal has no exact second rejected authority response')
    else:
        logical = get('invocation/' + operation)
        actual = operation + '/response-retry/1'
        physical = get('invocation/' + actual)
        if (not logical or logical.get('recovered_from') != actual or not physical
                or state.get('permit_active', {}).get('failure') != authorization['failure']
                or physical['result'] != logical['result'] or digest(physical['result']) != outcome['response_hash']):
            raise StateConflict('Final correction completion has no exact retained actual response')


def finish_attempt(engine, rid, stage, operation, access, state, outcome):
    guard = _owner(engine, rid, stage, operation, access)
    if guard is None:
        return False
    store, prefix = engine.store, operation + '/correction/'
    authorization = store.get(rid, prefix + 'authorization')
    start = store.get(rid, prefix + 'start')
    if not authorization or not start:
        raise StateConflict('Final review correction lost authorized control inputs before outcome')
    value = _finish_value(operation, authorization, start, outcome)
    installed = store.get(rid, prefix + 'finish')
    if installed is not None:
        if installed != value or any(store.get(rid, name) != after for name, after in value['completed'].items()):
            raise StateConflict('Final review correction cannot replace its completed action')
        return True
    finished = engine.recovery_policy.completion_updates(rid, state['permit'], outcome)
    def publication(db, updates):
        guard(db)
        if (updates != finished or finished != value['completed']
                or store.checkpoint_get_db(db, rid, prefix + 'authorization') != authorization
                or store.checkpoint_get_db(db, rid, prefix + 'start') != start
                or store.checkpoint_get_db(db, rid, prefix + 'finish') is not None):
            raise StateConflict('Final review correction lost its atomic action/cycle publication')
        _require_outcome(engine, db, rid, operation, authorization, outcome)
        return {prefix + 'finish': value}
    store.checkpoints(rid, finished, publication=publication)
    return True


def project_controls(engine, db, rid, key, expected, extra):
    """Derive exactly the two independent return-control rows, never other budgets."""
    operation, store = key + '/final-review', engine.store
    prefix = operation + '/correction/'
    def get(name):
        return store.checkpoint_get_db(db, rid, name)
    authorization, start, finish = (get(prefix + suffix) for suffix in ('authorization', 'start', 'finish'))
    if authorization is None:
        if start is not None or finish is not None:
            raise StateConflict('Final correction control lost its independent authorization')
        return
    try:
        permit_key, cycle_key = _authorization_controls(operation, authorization)
        pointer = authorization['original_input']
        frozen = engine.artifacts.json(pointer)
        if (pointer != get(operation + '/input') or frozen['operation'] != operation
                or frozen['candidate'] != authorization['candidate'] or digest(frozen['request']) != authorization['request']
                or get(authorization['decision']) != authorization['applied']
                or any(name in expected and expected[name] is not None for name in (permit_key, cycle_key))):
            raise StateConflict('Final review correction cannot change the original activation controls')
        expected.update(authorization['reserved'])
        if start is not None:
            started = {permit_key: {**authorization['reserved'][permit_key], 'phase': 'started'}}
            if start != {'version': 1, 'authorization': digest(authorization), 'started': started}:
                raise StateConflict('Final review correction action start changed')
            expected.update(started)
        if finish is not None:
            if finish != _finish_value(operation, authorization, start, finish['outcome']):
                raise StateConflict('Final review correction action outcome changed')
            _require_outcome(engine, db, rid, operation, authorization, finish['outcome'])
            expected.update(finish['completed'])
        extra.extend([permit_key, cycle_key])
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Final review correction controls are missing or corrupt') from exc
