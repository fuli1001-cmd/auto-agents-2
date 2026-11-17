"""Freeze normal implementation-review materials without dispatch or acceptance."""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX
from .candidate_preparation_checks import ChecksFrame, evidence
from .candidate_workspace import CandidateRef, WorkspaceAccess, execution_scope, source_identity_scope
from .diagnostics import references
from .errors import AA2Error
from .faults import StateConflict
from .models import CheckResult, ReviewResult
from .review_authority import review_schema, source_identity
from .util import digest

_dispatch = ContextVar('preparation_implementation_review_dispatch', default=None)


def require_input(frame, db, value):
    from .delivery_design_reentry import DeliveryDesignReentry
    from .skill_origin import observe_git
    store, rid, key = frame.engine.store, frame.ref.run, frame.key
    frame.guard(db)
    try:
        saved = store.checkpoint_get_db(db, rid, 'develop/task/' + frame.task.id)
        tested = store.checkpoint_get_db(db, rid, key + '/task-tested')
        tested_consumer = frame.engine.artifacts.json(tested)['after']
        checked = store.checkpoint_get_db(db, rid, key + '/task-checks')
        operation = 'develop/task/' + frame.task.id + '/candidate-review/' + digest([
            frame.ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])
        access = WorkspaceAccess(mode='read_only', purpose='implementation_review',
                                 candidate=frame.ref, input_seal=frame.ref.seal)
        history = value['history']
        normalized, schema = frame.engine._prepare_invocation_context('review', value['request'], ReviewResult,
            Path(frame.ref.source), rid, operation, access)
        if (value['version'] != 1 or value['candidate'] != frame.ref.model_dump()
                or value['context'] != frame.review_context
                or value['consumer'] != tested_consumer or saved.get('candidate') != frame.ref.model_dump()
                or value['checks'] != evidence(frame, db, checked['checks'])
                or value['operation'] != operation or value['access'] != access.model_dump()
                or value['schema'] != review_schema(ReviewResult).model_json_schema()
                or normalized != value['normalized'] or schema.model_json_schema() != value['schema']
                or value['authority'] != source_identity(lambda name: store._submitted_answers(db, rid)
                    if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name))
                or value['history']['record'] != value['request']['source_history']
                or store.checkpoint_get_db(db, rid, history['producer']) != history['record']
                or frame.engine.artifacts.json(history['record']['artifact']) != history['manifest']
                or history['objects'] != sorted({digest(ref): ref for ref in references(history['manifest'])}.values(), key=digest)
                or history['manifest']['source_hash'] != frame.check_input['source_hash']
                or history['inputs'] != DeliveryDesignReentry(frame.engine).final_history_inputs(rid)
                or history['manifest']['scope'] != frame.task.allowed_paths):
            raise StateConflict('Preparation review lost its original normal request/history/checks input')
        for pointer in [*references(value['request']), *history['objects']]:
            frame.engine.artifacts.bytes(pointer)
        for label, commit in history['record']['anchors'].items():
            selected = history['inputs']['baseline'] if label == 'baseline' else label
            if observe_git(frame.engine.project, 'rev-parse', '--verify', selected + '^{commit}') != commit:
                raise StateConflict('Implementation review history Git anchor changed')
        frame.guard(db)
    except (AA2Error, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Original implementation-review materials are missing or corrupt') from exc
    return value


def prepare(engine, rid, task, plan, saved, environment, context):
    from .delivery_design_reentry import DeliveryDesignReentry
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    frame = ChecksFrame(engine, ref, task, plan, environment)
    frame.review_context = deepcopy(context)
    frame.check_input = engine.store.get(rid, key + '/task-checks-input')
    with frame.active(), execution_scope(frame.binding, engine.authoring.candidates):
        existing = engine.store.get(rid, key + '/task-review-input')
        if existing is not None:
            with engine.store.connect() as db:
                db.execute('BEGIN')
                return require_input(frame, db, existing)
        checked = engine.store.get(rid, key + '/task-checks')
        with engine.store.connect() as db:
            db.execute('BEGIN')
            if checked != evidence(frame, db, checked['checks']) or checked['problem'] is not None:
                raise StateConflict('Review input needs the original successful task checks')
        observation = engine._verification_observation(frame.commands,
            [CheckResult.model_validate(row) for row in checked['checks']], environment, checked['production'])
        producer = {}
        history_inputs = DeliveryDesignReentry(engine).final_history_inputs(rid)
        # Normal history/context construction stays outside every writer TX.
        request = engine._implementation_review_context(rid, task, saved, plan, context,
            saved['implementation'], ref, observation, environment, record_outcome=False, history_out=producer)
        operation = 'develop/task/' + task.id + '/candidate-review/' + digest([
            ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])
        access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
        normalized, schema = engine._prepare_invocation_context('review', request, ReviewResult,
            Path(ref.source), rid, operation, access)
        if not issubclass(schema, ReviewResult) or schema.model_json_schema() != review_schema(ReviewResult).model_json_schema():
            raise StateConflict('Preparation review requires the normal implementation-review schema')
        history = request['source_history']
        manifest = engine.artifacts.json(history['artifact'])
        value = {'version': 1, 'candidate': ref.model_dump(), 'consumer': saved, 'checks': checked,
            'context': frame.review_context,
            'operation': operation, 'access': access.model_dump(), 'request': request,
            'normalized': normalized, 'schema': schema.model_json_schema(), 'authority': engine.authority.identity(rid),
            'history': {'inputs': history_inputs, 'producer': producer['key'], 'record': history, 'manifest': manifest,
                'objects': sorted({digest(ref): ref for ref in references(manifest)}.values(), key=digest)}}
        name = key + '/task-review-input'
        def publish(db, actual):
            require_input(frame, db, value)
            if actual != {name: value} or engine.store.checkpoint_get_db(db, rid, name) is not None:
                raise StateConflict('Implementation-review input already has an original producer')
            return {}
        engine.store.checkpoints(rid, {name: value}, publication=publish)
        return value


def controlled_updates(engine, db, ref, failure):
    """Only this frozen operation's genuine complete receipts are postimages."""
    from .candidate_preparation_task import task_projection
    from .delivery_design_reentry import DeliveryDesignReentry
    store, key = engine.store, PREFIX + ref.id
    value = store.checkpoint_get_db(db, ref.run, key + '/task-review-input')
    result = store.checkpoint_get_db(db, ref.run, key + '/task-review')
    if value is None:
        if result is not None:
            raise StateConflict('Completed preparation review lost its original input')
        return {}
    projection = task_projection(engine.authoring.candidates, db, ref, failure)
    if len(projection) != 1:
        raise StateConflict('Preparation review lost its unique task source')
    tested = store.checkpoint_get_db(db, ref.run, key + '/task-tested')
    before = engine.artifacts.json(tested)['after']
    operation = 'develop/task/' + failure['input']['candidate_record']['spec']['task'] + '/candidate-review/' + digest([
        ref.seal, before.get('observation_id'), before.get('recovery_permit')])
    access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
    if (value['candidate'] != ref.model_dump() or value['consumer'] != before or value['operation'] != operation
            or value['access'] != access.model_dump() or value['schema'] != review_schema(ReviewResult).model_json_schema()):
        raise StateConflict('Preparation review receipt changed its original task/source/operation')
    invocation_key = 'invocation/' + operation
    invocation = store.checkpoint_get_db(db, ref.run, invocation_key)
    if invocation is None:
        if result is not None:
            raise StateConflict('Completed preparation review lost its actual invocation; do not replay')
        return {}
    launch = {'version': 1, 'input': digest(value), 'operation': operation,
              'request': digest(value['normalized']), 'schema': digest(value['schema']), 'access': value['access']}
    if store.checkpoint_get_db(db, ref.run, key + '/task-review-launch') != launch:
        raise StateConflict('Completed preparation review lost its original dispatch producer')
    data = failure['input']['candidate_record']
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        normalized, schema = engine._prepare_invocation_context('review', value['request'], ReviewResult,
            Path(ref.source), ref.run, operation, access)
        if normalized != value['normalized'] or schema.model_json_schema() != value['schema']:
            raise StateConflict('Preparation review changed its exact normalized input')
        verified = DeliveryDesignReentry(engine).invocation_receipt(ref.run, 'review', operation, ref, access, normalized, schema)
    authority = engine.authority.receipt(ref.run, invocation['result'])
    authority_key = 'authority/reviews/' + digest(invocation['result'])
    response_key = 'provider-result/' + operation
    response = store.checkpoint_get_db(db, ref.run, response_key)
    if verified != invocation or store.checkpoint_get_db(db, ref.run, authority_key) != authority:
        raise StateConflict('Preparation review changed its actual invocation/authority postimage')
    if result is not None and result != {'version': 1, 'input': digest(value), 'candidate': ref.model_dump(),
            'invocation': invocation, 'authority': authority, 'provider_result': response, 'review': invocation['result']}:
        raise StateConflict('Completed preparation review changed its original result producer')
    updates = {invocation_key: invocation, authority_key: authority}
    if response is not None:
        updates[response_key] = response
    return updates


class ReviewCall:
    def __init__(self, engine, rid, task, plan, saved, environment, context, value):
        self.engine, self.rid, self.value = engine, rid, value
        self.ref = CandidateRef.model_validate(value['candidate'])
        self.frame = ChecksFrame(engine, self.ref, task, plan, environment)
        self.frame.review_context = deepcopy(context)
        self.frame.check_input = engine.store.get(rid, self.frame.key + '/task-checks-input')
        self.claimed = False

    def guard(self, db=None):
        with self.frame.active(), execution_scope(self.frame.binding, self.engine.authoring.candidates):
            if db is not None:
                if self.engine.store.checkpoint_get_db(db, self.rid, self.frame.key + '/task-review-input') != self.value:
                    raise StateConflict('Implementation review lost its original input producer')
                return require_input(self.frame, db, self.value)
            with self.engine.store.connect() as connection:
                connection.execute('BEGIN')
                return self.guard_db(connection)

    def guard_db(self, db):
        if self.engine.store.checkpoint_get_db(db, self.rid, self.frame.key + '/task-review-input') != self.value:
            raise StateConflict('Implementation review lost its original input producer')
        return require_input(self.frame, db, self.value)


def require_dispatch(stage, work, rid, operation, access, *, context, schema, boundary):
    active = _dispatch.get()
    if active is None:
        return
    value, store = active.value, active.engine.store
    if (stage != 'review' or rid != active.rid or str(work) != active.ref.source or operation != value['operation']
            or access is None or access.model_dump() != value['access']
            or context != value['normalized'] or schema is None or schema.model_json_schema() != value['schema']):
        raise StateConflict('Preparation review actual outgoing operation/request/schema/access changed')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        active.guard(db)
        if db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING':
            raise StateConflict('Implementation review dispatch requires the normal running controller')
        launch = {'version': 1, 'input': digest(value), 'operation': operation,
                  'request': digest(value['normalized']), 'schema': digest(value['schema']), 'access': value['access']}
        name = active.frame.key + '/task-review-launch'
        current = store.checkpoint_get_db(db, rid, name)
        if boundary == 'engine':
            if current is not None or active.claimed:
                raise StateConflict('Preparation review already crossed its call boundary; do not repeat')
            store._put(db, rid, name, launch)
            active.claimed = True
        elif boundary != 'native' or not active.claimed or current != launch:
            raise StateConflict('Native review lacks its original controlled engine dispatch')


async def review(engine, rid, task, plan, saved, environment, context):
    from .delivery_design_reentry import DeliveryDesignReentry
    value = prepare(engine, rid, task, plan, saved, environment, context)
    call = ReviewCall(engine, rid, task, plan, saved, environment, context, value)
    key, store = call.frame.key, engine.store
    call.guard()
    receipt_reader = DeliveryDesignReentry(engine)
    access = WorkspaceAccess.model_validate(value['access'])
    data = engine.authoring.candidates.record(call.ref)
    with source_identity_scope(call.ref, data['spec']['sensitive_paths'], data['placeholders']):
        _, schema = engine._prepare_invocation_context('review', value['request'], ReviewResult,
            Path(call.ref.source), rid, value['operation'], access)
        cached = receipt_reader.invocation_receipt(rid, 'review', value['operation'], call.ref, access, value['normalized'], schema)
        known = store.get(rid, key + '/task-review')
        if cached is None:
            if known is not None or store.get(rid, key + '/task-review-launch') is not None:
                raise StateConflict('Preparation reviewer has no complete result; do not repeat its call')
            token = _dispatch.set(call)
            try:
                result = await engine._invoke('review', value['request'], ReviewResult, Path(call.ref.source), rid,
                    value['operation'], fresh=True, interactive_retry=False, workspace_access=access)
            finally:
                _dispatch.reset(token)
        else:
            result = schema.model_validate(cached['result'])
        verified = receipt_reader.invocation_receipt(rid, 'review', value['operation'], call.ref, access, value['normalized'], schema)
        if verified is None or verified['result'] != result.model_dump():
            raise StateConflict('Preparation reviewer changed its complete returned receipt')
    authority = engine.authority.receipt(rid, verified['result'])
    response = store.get(rid, 'provider-result/' + value['operation'])
    observed = {'version': 1, 'input': digest(value), 'candidate': call.ref.model_dump(),
        'invocation': verified, 'authority': authority, 'provider_result': response, 'review': verified['result']}
    def current_result(db):
        call.guard(db)
        expected_updates = controlled_updates(engine, db, call.ref, store.checkpoint_get_db(db, rid, key + '/input'))
        if (store.checkpoint_get_db(db, rid, 'invocation/' + value['operation']) != verified
                or store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(verified['result'])) != authority
                or store.checkpoint_get_db(db, rid, 'provider-result/' + value['operation']) != response
                or not expected_updates):
            raise StateConflict('Preparation review changed before its result publication')
        return store.checkpoint_get_db(db, rid, key + '/task-review')
    if known is not None:
        with store.connect() as db:
            db.execute('BEGIN')
            if current_result(db) != known or known != observed:
                raise StateConflict('Completed review changed before read-only consumption')
        return known
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = current_result(db)
        if current not in (None, observed):
            raise StateConflict('Preparation review already has another completed result')
        if current is None:
            store._put(db, rid, key + '/task-review', observed)
    return observed
