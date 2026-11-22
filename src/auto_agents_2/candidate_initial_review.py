"""One ordinary, independent readonly review of the exact repaired task."""
from contextvars import ContextVar
from pathlib import Path

from .candidate_initial_checks import ChecksFrame
from .candidate_initial_environment import reserve as reserve_environment
from .candidate_initial_protection import _objects
from .candidate_workspace import WorkspaceAccess, source_identity_scope
from .delivery_design_reentry import DeliveryDesignReentry
from .faults import StateConflict
from .models import CheckResult, ReviewResult, parse_plan
from .providers import ProviderRouter
from .skill_origin import observe_git
from .util import digest

_scope = ContextVar('initial_repair_implementation_review', default=None)


class ReviewFrame:
    def __init__(self, engine, rid, record, environment, context, checks):
        self.engine, self.rid, self.store = engine, rid, engine.store
        self.record, self.environment, self.context, self.checks = record, environment, context, checks
        self.check_frame = ChecksFrame(engine, rid, record, reserve_environment(engine, rid, record), environment)
        self.ref = self.check_frame.ref
        self.work = Path(self.ref.source)
        self.plan = parse_plan(self.store.get(rid, 'plan'))
        self.task = self.check_frame.task
        self.task_key = record['inputs']['source']['task_key']
        self.key = record['consumer']['initial_resolution_repair'] + '/independent-review'
        self.access = WorkspaceAccess(mode='read_only', purpose='implementation_review',
                                      candidate=self.ref, input_seal=self.ref.seal)
        self.claimed = False

    def evidence(self, db):
        found = self.store.checkpoint_get_db(db, self.rid, self.check_frame.key + '/result')
        if not found or found != self.checks or found != self.check_frame.result(db) or not found['passed']:
            raise StateConflict('Initial repair independent review needs its actual successful formal checks')
        saved = self.store.checkpoint_get_db(db, self.rid, self.task_key)
        if saved.get('phase') != 'sealed' or saved.get('candidate') != self.ref.model_dump():
            raise StateConflict('Initial repair independent review lost its exact sealed task consumer')
        results = [CheckResult.model_validate(row) for row in found['checks']]
        production = {}
        problem = self.engine._verification_problem(self.rid, self.check_frame.checks, results, self.work,
            self.environment, phase='task', task=self.task, expected_source=saved['source_hash'],
            production_out=production, publish=False)
        if problem is not None:
            raise StateConflict('Initial repair independent review needs current complete task evidence')
        return saved, self.engine._verification_observation(self.check_frame.checks, results, self.environment, production)

    def operation(self, saved):
        return self.task_key + '/candidate-review/' + digest([
            self.ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])

    def validate(self, db, value):
        saved, observed = self.evidence(db)
        operation = self.operation(saved)
        history = value['history']
        normalized, schema = self.engine._prepare_invocation_context('review', value['request'], ReviewResult,
            self.work, self.rid, operation, self.access)
        if (value['version'] != 1 or value['consumer'] != saved or value['checks'] != self.checks
                or value['context'] != digest(self.context) or value['operation'] != operation
                or value['access'] != self.access.model_dump() or value['normalized'] != normalized
                or value['schema'] != schema.model_json_schema()
                or value['request']['verification_observation'] != observed
                or value['request']['source_history'] != history['record']
                or self.store.checkpoint_get_db(db, self.rid, history['producer']) != history['record']
                or self.engine.artifacts.json(history['record']['artifact']) != history['manifest']
                or history['inputs'] != DeliveryDesignReentry(self.engine).final_history_inputs(self.rid)
                or history['manifest']['source_hash'] != saved['source_hash']
                or history['manifest']['scope'] != self.task.allowed_paths):
            raise StateConflict('Initial repair independent review changed request, scope, source history or evidence')
        for ref in [*_objects(value['request']), *_objects(history['manifest'])]:
            self.engine.artifacts.bytes(ref)
        for label, commit in history['record']['anchors'].items():
            selected = history['inputs']['baseline'] if label == 'baseline' else label
            if observe_git(self.engine.project, 'rev-parse', '--verify', selected + '^{commit}') != commit:
                raise StateConflict('Initial repair review history anchor changed')
        return schema

    def guard(self, db):
        if self.store.checkpoint_get_db(db, self.rid, self.key + '/input') != self.value:
            raise StateConflict('Initial repair review lost its immutable input')
        return self.validate(db, self.value)

    def prepare(self):
        existing = self.store.get(self.rid, self.key + '/input')
        if existing is not None:
            self.value = existing
            with self.store.connect() as db:
                db.execute('BEGIN')
                return self.guard(db)
        with self.store.connect() as db:
            db.execute('BEGIN')
            saved, observed = self.evidence(db)
        history_out = {}
        inputs = DeliveryDesignReentry(self.engine).final_history_inputs(self.rid)
        request = self.engine._implementation_review_context(self.rid, self.task,
            {**saved, 'phase': 'tested', 'checks': self.checks['checks']}, self.plan, self.context,
            saved['implementation'], self.ref, observed, self.environment, record_outcome=False,
            history_out=history_out)
        operation = self.operation(saved)
        normalized, schema = self.engine._prepare_invocation_context('review', request, ReviewResult, self.work,
            self.rid, operation, self.access)
        history = request['source_history']
        self.value = {'version': 1, 'consumer': saved, 'checks': self.checks, 'context': digest(self.context),
            'request': request, 'normalized': normalized, 'schema': schema.model_json_schema(), 'operation': operation,
            'access': self.access.model_dump(), 'history': {'inputs': inputs, 'producer': history_out['key'],
                'record': history, 'manifest': self.engine.artifacts.json(history['artifact'])}}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if any(self.store.checkpoint_get_db(db, self.rid, key) is not None for key in (
                    self.key + '/input', self.key + '/launch', self.key + '/result', 'invocation/' + operation)):
                raise StateConflict('Initial repair independent review already has another producer')
            self.validate(db, self.value)
            self.store._put(db, self.rid, self.key + '/input', self.value)
        return schema

    def launch(self):
        return {'version': 1, 'input': digest(self.value), 'operation': self.value['operation'],
                'request': digest(self.value['normalized']), 'access': self.access.model_dump()}


def require_dispatch(store, stage, context, schema, work, rid, operation, access, *, boundary):
    frame = _scope.get()
    if frame is None:
        return False
    value = frame.value
    if (store.root != frame.store.root or stage != 'review' or rid != frame.rid or operation != value['operation']
            or schema is None or schema.model_json_schema() != value['schema'] or access != frame.access
            or Path(work) != frame.work or context != value['normalized']):
        raise StateConflict('Initial repair implementation review cannot borrow another dispatch scope')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        frame.guard(db)
        launch = store.checkpoint_get_db(db, rid, frame.key + '/launch')
        if boundary == 'agent':
            if launch is not None or frame.claimed:
                raise StateConflict('Initial repair implementation review already reserved; do not repeat')
            store._put(db, rid, frame.key + '/launch', frame.launch())
            frame.claimed = True
        elif boundary == 'native' and (not frame.claimed or launch != frame.launch()):
            raise StateConflict('Initial repair native review has no exact original controller launch')
    return True


async def observe(engine, rid, record, environment, context, checks):
    """A bound independent review, never review acceptance or release."""
    frame = ReviewFrame(engine, rid, record, environment, context, checks)
    native = isinstance(engine.agent, ProviderRouter)
    if native and engine.store.get(rid, 'skills/policy') is None:
        raise StateConflict('Initial repair native review requires its qualified original invocation policy')
    candidates = engine.authoring.candidates
    data = candidates.record(frame.ref)
    store = frame.store
    with source_identity_scope(frame.ref, data['spec']['sensitive_paths'], data['placeholders']):
        schema = frame.prepare()
        value = frame.value
        operation = value['operation']
        reader = DeliveryDesignReentry(engine)
        known = store.get(rid, frame.key + '/result')
        launch = store.get(rid, frame.key + '/launch')

        def invocation():
            return reader.invocation_receipt(rid, 'review', operation, frame.ref, frame.access, value['normalized'], schema)

        cached = invocation()
        if cached is None:
            if known is not None or launch is not None:
                raise StateConflict('Initial repair review has no actual completed invocation; do not repeat it')
            if native:
                engine.agent._require_skill_dispatch('review', rid, operation, frame.access)
            token = _scope.set(frame)
            try:
                response = await engine._invoke('review', value['request'], ReviewResult, frame.work, rid,
                    operation, fresh=True, interactive_retry=False, workspace_access=frame.access)
            finally:
                _scope.reset(token)
            cached = invocation()
            if not cached or cached['result'] != response.model_dump():
                raise StateConflict('Initial repair independent review did not retain its actual result')
        elif launch != frame.launch():
            raise StateConflict('Initial repair independent review lost its original launch')
        review = cached['result']
        authority = engine.authority.receipt(rid, review)
        retain = {'version': 1, 'input': digest(value), 'invocation': cached, 'authority': authority, 'review': review}
        with store.connect() as db:
            db.execute('BEGIN' if known is not None else 'BEGIN IMMEDIATE')
            frame.guard(db)
            if (store.checkpoint_get_db(db, rid, frame.key + '/launch') != frame.launch()
                    or store.checkpoint_get_db(db, rid, 'invocation/' + operation) != cached
                    or store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(review)) != authority
                    or store.checkpoint_get_db(db, rid, frame.key + '/result') != known):
                raise StateConflict('Initial repair independent review changed during publication')
            if known is not None:
                if known != retain:
                    raise StateConflict('Initial repair independent review result is changed; do not repeat it')
                return known
            store._put(db, rid, frame.key + '/result', retain)
            return retain
