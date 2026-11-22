"""Readonly protection observations for one original initial-repair source.

An observation publishes no protection gate or execution authorization.
"""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from . import candidate_initial_repair as repair
from .authoring import protection_context, protection_request
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .diagnostics import references
from .faults import StateConflict
from .models import ReviewResult, TaskSpec
from .source_history import SourceHistory
from .util import digest
from .workspace import tree_hash

_dispatch = ContextVar('initial_repair_protection_dispatch', default=None)


def _objects(value):
    # Basis/content fingerprints are not ArtifactRef objects. Every actual
    # archived object in this new typed input carries its full reference.
    return sorted({digest(item): item for item in references(value)
        if {'hash', 'kind', 'bytes'} <= item.keys()}.values(), key=digest)


def _launch(value):
    return {'version': 1, 'input_hash': digest(value), 'operation': value['operation'],
        'request': digest(value['normalized']), 'schema': digest(value['schema']), 'access': value['access']}


def _guard(engine, db, rid, record, expected):
    return repair.require_author_response(engine, rid, record, expected, db=db)


def require_input(engine, db, rid, record, expected, value):
    try:
        _guard(engine, db, rid, record, expected)
        key = record['consumer']['initial_resolution_repair'] + '/precheck'
        precheck = engine.store.checkpoint_get_db(db, rid, key)
        ref = CandidateRef.model_validate(precheck['after']['ref'])
        if value['candidate'] != ref.model_dump():
            raise StateConflict('Initial repair protection input selected another source')
        with source_identity_scope(ref, record['spec']['sensitive_paths'], precheck['after']['placeholders']):
            return _require_input(engine, db, rid, record, expected, value)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair protection materials are missing or corrupt') from exc


def _require_input(engine, db, rid, record, expected, value):
    from .delivery_design_reentry import DeliveryDesignReentry
    from .skill_origin import observe_git
    store, candidates = engine.store, engine.authoring.candidates
    key = record['consumer']['initial_resolution_repair'] + '/protection'
    _guard(engine, db, rid, record, expected)
    precheck = store.checkpoint_get_db(db, rid, record['consumer']['initial_resolution_repair'] + '/precheck')
    ref = CandidateRef.model_validate(value['candidate'])
    access = WorkspaceAccess(mode='read_only', purpose='protection_review', candidate=ref, input_seal=ref.seal)
    history = value['history']
    from .candidate_initial_execution import candidate_image as execution_image
    data = candidates.record(ref)
    before = precheck['after']
    protected = candidate_image(candidates, db, rid, record, before)
    request = protection_context(ref, {**record['consumer']['request'], 'source_history': history['record']},
        candidates.verify_seal(ref, ref.seal), before['precheck'])
    normalized, schema = engine._prepare_invocation_context('review', request, ReviewResult,
        Path(ref.source), rid, value['operation'], access)
    if (value['version'] != 1 or value['input_hash'] != digest(record)
            or value['precheck'] != precheck or data != execution_image(candidates, db, rid, record, before, protected)
            or ref.model_dump() != precheck['after']['ref']
            or value['operation'] != 'candidate-protection/' + ref.id + '/' + ref.seal['hash']
            or value['request'] != request or value['normalized'] != normalized
            or value['schema'] != schema.model_json_schema() or value['access'] != access.model_dump()
            or store.checkpoint_get_db(db, rid, history['producer']) != history['record']
            or history['inputs'] != DeliveryDesignReentry(engine).final_history_inputs(rid)
            or engine.artifacts.json(history['record']['artifact']) != history['manifest']
            or history['manifest']['source_hash'] != tree_hash(Path(ref.source))
            or history['record']['source_hash'] != history['manifest']['source_hash']
            or history['manifest']['scope'] != record['inputs']['task']['allowed_paths']
            or history['objects'] != _objects(history['manifest'])):
        raise StateConflict('Initial repair protection input/history/source changed')
    for pointer in [*_objects(request), *history['objects']]:
        engine.artifacts.bytes(pointer)
    for label, commit in history['record']['anchors'].items():
        selected = history['inputs']['baseline'] if label == 'baseline' else label
        if observe_git(engine.project, 'rev-parse', '--verify', selected + '^{commit}') != commit:
            raise StateConflict('Initial repair protection history anchor changed')
    _guard(engine, db, rid, record, expected)
    return key, ref, access, schema


def prepare(engine, rid, record):
    from .delivery_design_reentry import DeliveryDesignReentry
    repair.precheck_author_output(engine, rid, record)
    expected = repair.author_response_inputs(engine, record)
    store, candidates = engine.store, engine.authoring.candidates
    from .models import ImplementationMetadata
    from .recording_recovery import task_record
    from .recovery import request_from
    author = store.get(rid, record['authoring_key'])
    if request_from(ImplementationMetadata.model_validate(author['metadata'])):
        raise StateConflict('Initial repair author requested recovery; protection dispatch requires its normal recovery handover')
    if task_record(engine, rid, record['consumer'], TaskSpec.model_validate(record['inputs']['task'])) is not None:
        raise StateConflict('initial_repair_recording_protection_not_connected: require the normal RecordingReview preservation contract')
    key = record['consumer']['initial_resolution_repair'] + '/protection'
    existing = store.get(rid, key + '/input')
    if existing is not None:
        with store.connect() as db:
            db.execute('BEGIN')
            require_input(engine, db, rid, record, expected, existing)
        return expected, existing
    precheck = store.get(rid, record['consumer']['initial_resolution_repair'] + '/precheck')
    ref = CandidateRef.model_validate(precheck['after']['ref'])
    operation = 'candidate-protection/' + ref.id + '/' + ref.seal['hash']
    if any(store.get(rid, name) is not None for name in (key + '/launch', key + '/result', 'invocation/' + operation)):
        raise StateConflict('Initial repair protection lost its original input; do not rebuild or reissue')
    history_inputs = DeliveryDesignReentry(engine).final_history_inputs(rid)
    producer = {}
    task = TaskSpec.model_validate(record['inputs']['task'])
    with source_identity_scope(ref, record['spec']['sensitive_paths'], precheck['after']['placeholders']):
        history = SourceHistory(engine).collect_task(rid, Path(ref.source), task, producer_out=producer)
        manifest = engine.artifacts.json(history['artifact'])
        _, _, request = protection_request(candidates, ref,
            {**record['consumer']['request'], 'source_history': history})
        access = WorkspaceAccess(mode='read_only', purpose='protection_review', candidate=ref, input_seal=ref.seal)
        normalized, schema = engine._prepare_invocation_context('review', request, ReviewResult,
            Path(ref.source), rid, operation, access)
        value = {'version': 1, 'input_hash': digest(record), 'precheck': precheck,
            'candidate': ref.model_dump(), 'operation': operation, 'access': access.model_dump(),
            'request': request, 'normalized': normalized, 'schema': schema.model_json_schema(),
            'history': {'inputs': history_inputs, 'producer': producer['key'], 'record': history,
                'manifest': manifest, 'objects': _objects(manifest)}}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require_input(engine, db, rid, record, expected, value)
            if store.checkpoint_get_db(db, rid, key + '/input') is not None:
                raise StateConflict('Initial repair protection input already has an owner')
            store._put(db, rid, key + '/input', value)
    return expected, value


class ProtectionCall:
    def __init__(self, engine, rid, record, expected, value):
        self.engine, self.rid, self.record = engine, rid, record
        self.expected, self.value, self.claimed = expected, value, False

    def guard(self, db):
        key, ref, access, schema = require_input(self.engine, db, self.rid, self.record, self.expected, self.value)
        if self.engine.store.checkpoint_get_db(db, self.rid, key + '/input') != self.value:
            raise StateConflict('Initial repair protection input producer changed')
        return key, ref, access, schema


def require_dispatch(store, stage, context, schema, work, rid, operation, access, *, boundary):
    active = _dispatch.get()
    if active is None:
        from .candidate_initial_review import require_dispatch as require_implementation_review
        if require_implementation_review(store, stage, context, schema, work, rid, operation, access, boundary=boundary):
            return
        if access is not None and access.mode == 'read_only' and access.candidate is not None:
            from .artifacts import ArtifactStore
            if ArtifactStore(store.root).json(access.candidate.baseline).get('contracts', {}).get(repair.ANCHOR):
                raise StateConflict('Initial repair readonly dispatch has no exact protection owner')
        return
    value = active.value
    if (store.root != active.engine.store.root or rid != active.rid or stage != 'review'
            or operation != value['operation'] or str(work) != value['candidate']['source']
            or access is None or access.model_dump() != value['access']
            or context != value['normalized'] or schema is None or schema.model_json_schema() != value['schema']):
        raise StateConflict('Initial repair protection outgoing request/schema/source/access changed')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        key, _, _, _ = active.guard(db)
        if db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING':
            raise StateConflict('Initial repair protection dispatch requires the normal running controller')
        launch = _launch(value)
        current = store.checkpoint_get_db(db, rid, key + '/launch')
        if boundary == 'agent':
            if current is not None or active.claimed:
                raise StateConflict('Initial repair protection already started; do not repeat')
            store._put(db, rid, key + '/launch', launch)
            active.claimed = True
        elif boundary == 'native' and (not active.claimed or current != launch):
            raise StateConflict('Initial repair protection has no original controlled engine launch')


async def observe(engine, rid, record):
    from .delivery_design_reentry import DeliveryDesignReentry
    from .providers import ProviderRouter
    native = isinstance(engine.agent, ProviderRouter)
    if native and engine.store.get(rid, 'skills/policy') is None:
        raise StateConflict('initial_repair_native_protection_unqualified: normal invocation policy is missing; no legacy review fallback')
    expected, value = prepare(engine, rid, record)
    store = engine.store
    call = ProtectionCall(engine, rid, record, expected, value)
    ref = CandidateRef.model_validate(value['candidate'])
    access = WorkspaceAccess.model_validate(value['access'])
    if native:
        # Existing enabled skills/plugins are preserved. The normal Router gate
        # must admit the actual v2 invocation before this owner records a start.
        engine.agent._require_skill_dispatch('review', rid, value['operation'], access)
    key = record['consumer']['initial_resolution_repair'] + '/protection'
    with source_identity_scope(ref, record['spec']['sensitive_paths'], value['precheck']['after']['placeholders']):
        with store.connect() as db:
            db.execute('BEGIN')
            _, _, _, schema = call.guard(db)
        reader = DeliveryDesignReentry(engine)
        cached = reader.invocation_receipt(rid, 'review', value['operation'], ref, access, value['normalized'], schema)
        known = store.get(rid, key + '/result')
        launch = store.get(rid, key + '/launch')
        if launch is not None and launch != _launch(value):
            raise StateConflict('Initial repair protection launch producer changed')
        if cached is None:
            if known is not None or launch is not None:
                raise StateConflict('Initial repair protection has no complete result; do not repeat')
            token = _dispatch.set(call)
            try:
                result = await engine._invoke('review', value['request'], ReviewResult, Path(ref.source), rid,
                    value['operation'], fresh=True, interactive_retry=False, workspace_access=access)
            finally:
                _dispatch.reset(token)
        else:
            if launch is None:
                raise StateConflict('Initial repair protection invocation has no original launch producer')
            result = schema.model_validate(cached['result'])
        verified = reader.invocation_receipt(rid, 'review', value['operation'], ref, access, value['normalized'], schema)
        if (verified is None or verified['result'] != result.model_dump()
                or store.get(rid, key + '/launch') != _launch(value)):
            raise StateConflict('Initial repair protection changed its actual completed invocation')
        engine.authoring.agent.require_protection_invocation(ref, value['request'], ReviewResult, verified)
        authority = engine.authority.receipt(rid, verified['result'])
        response = store.get(rid, 'provider-result/' + value['operation'])
        observed = {'version': 1, 'input_hash': digest(value), 'invocation': deepcopy(verified),
            'authority': authority, 'provider_result': response, 'review': result.model_dump()}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE' if known is None else 'BEGIN')
            call.guard(db)
            if (reader.invocation_receipt(rid, 'review', value['operation'], ref, access, value['normalized'], schema) != verified
                    or store.checkpoint_get_db(db, rid, 'invocation/' + value['operation']) != verified
                    or store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(result.model_dump())) != authority
                    or store.checkpoint_get_db(db, rid, 'provider-result/' + value['operation']) != response
                    or store.checkpoint_get_db(db, rid, key + '/launch') != _launch(value)
                    or store.checkpoint_get_db(db, rid, key + '/result') != known):
                raise StateConflict('Initial repair protection evidence changed before observation publication')
            if known is None:
                store._put(db, rid, key + '/result', observed)
            elif known != observed:
                raise StateConflict('Completed initial repair protection observation changed')
    return observed


def publication_value(candidates, db, rid, record, before):
    try:
        return _publication_value(candidates, db, rid, record, before)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial protection publication evidence is missing or corrupt') from exc


def _publication_value(candidates, db, rid, record, before):
    """Derive only the ordinary protection observation/gate afterimage."""
    store = candidates.store
    key = record['consumer']['initial_resolution_repair'] + '/protection'
    value, observed = (store.checkpoint_get_db(db, rid, key + suffix) for suffix in ('/input', '/result'))
    if (not value or not observed or value['precheck']['after'] != before
            or observed['input_hash'] != digest(value) or observed['invocation']['result'] != observed['review']
            or type(observed['review']['approved']) is not bool
            or store.checkpoint_get_db(db, rid, key + '/launch') != _launch(value)
            or store.checkpoint_get_db(db, rid, 'invocation/' + value['operation']) != observed['invocation']
            or store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(observed['review'])) != observed['authority']
            or store.checkpoint_get_db(db, rid, 'provider-result/' + value['operation']) != observed['provider_result']
            or candidates.artifacts.json(observed['invocation']['artifact']) != observed['review']
            or observed['authority']['operation'] != value['operation']
            or observed['authority']['basis'] != value['normalized']['controller_review_basis']):
        raise StateConflict('Initial repair protection publication lost its real operation/result/authority')
    history = value['history']
    if (store.checkpoint_get_db(db, rid, history['producer']) != history['record']
            or candidates.artifacts.json(history['record']['artifact']) != history['manifest']):
        raise StateConflict('Initial repair protection publication lost its original history')
    for pointer in [*_objects(value['request']), *history['objects']]:
        candidates.artifacts.bytes(pointer)
    ref = CandidateRef.model_validate(before['ref'])
    body = {'version': 1, 'candidate': ref.id, 'seal': ref.seal, 'request': digest(value['request']),
        'operation': value['operation'], 'invocation': observed['invocation'], 'approved': observed['review']['approved']}
    pointer = candidates.artifacts.reference(body, 'candidate_protection_review')
    frozen = {'version': 1, 'input_hash': digest(record), 'preparation_hash': digest(value),
        'observation_hash': digest(observed), 'before': before, 'body': body, 'artifact': pointer}
    after = {**before, 'protection_request': body['request'], 'protection_observation': pointer}
    if body['approved']:
        after['gates'] = {**before.get('gates', {}), 'protection': pointer}
    return frozen, {**frozen, 'after': after}


def candidate_image(candidates, db, rid, record, before):
    """Project a known publication; this is not execution authorization."""
    key = record['consumer']['initial_resolution_repair'] + '/protection/publication'
    completed = candidates.store.checkpoint_get_db(db, rid, key)
    if completed is None:
        return before
    try:
        frozen, value = publication_value(candidates, db, rid, record, before)
        if (completed != value or candidates.store.checkpoint_get_db(db, rid, key + '/input') != frozen
                or not repair._registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])):
            raise StateConflict('Initial repair protection publication changed its original candidate image')
        return value['after']
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair protection publication evidence is missing or corrupt') from exc


async def publish(engine, rid, record):
    """Retain an actual verdict atomically; no execution or task acceptance."""
    await observe(engine, rid, record)
    expected, value = prepare(engine, rid, record)
    store, candidates = engine.store, engine.authoring.candidates
    key = record['consumer']['initial_resolution_repair'] + '/protection/publication'
    with store.connect() as db:
        db.execute('BEGIN')
        require_input(engine, db, rid, record, expected, value)
        frozen, published = publication_value(candidates, db, rid, record, value['precheck']['after'])
        started, completed = (store.checkpoint_get_db(db, rid, key + suffix) for suffix in ('/input', ''))
        if completed is not None:
            from .candidate_initial_execution import candidate_image as execution_image
            current = execution_image(candidates, db, rid, record, value['precheck']['after'], published['after'])
            if (started != frozen or completed != published
                    or candidates.record(CandidateRef.model_validate(value['candidate'])) != current):
                raise StateConflict('Completed initial protection publication changed')
            return published
        if started is not None and started != frozen:
            raise StateConflict('Initial protection publication input changed')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_input(engine, db, rid, record, expected, value)
        if (store.checkpoint_get_db(db, rid, key + '/input') != started
                or store.checkpoint_get_db(db, rid, key) is not None
                or publication_value(candidates, db, rid, record, value['precheck']['after']) != (frozen, published)):
            raise StateConflict('Initial protection publication changed before reservation')
        if started is None:
            store._put(db, rid, key + '/input', frozen)
        registered = repair._registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])
    if not registered and candidates.artifacts.put(frozen['body'], 'candidate_protection_review') != frozen['artifact']:
        raise StateConflict('Initial protection artifact differs from its frozen verdict')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_input(engine, db, rid, record, expected, value)
        if (db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'
                or store.checkpoint_get_db(db, rid, key + '/input') != frozen
                or store.checkpoint_get_db(db, rid, key) is not None
                or publication_value(candidates, db, rid, record, value['precheck']['after']) != (frozen, published)
                or not repair._registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])):
            raise StateConflict('Initial protection verdict changed before atomic publication')
        store._put(db, rid, candidates._key(value['candidate']['id']), published['after'])
        store._put(db, rid, key, published)
    return published
