"""Managed ordinary environment preparation on one exact repaired author seal."""
from contextvars import ContextVar
from pathlib import Path

from . import candidate_initial_environment as recipe
from . import candidate_initial_repair as repair
from .candidate_workspace import CandidateRef, current_execution
from .environment import Environment
from .errors import EnvironmentCommandError
from .faults import StateConflict
from .installation_evidence import has_installation_record
from .models import parse_plan
from .util import digest

_scope = ContextVar('initial_repair_environment_runtime', default=None)


class _Frame:
    stop_after_failed = True

    def __init__(self, engine, rid, record, frozen):
        self.engine, self.rid, self.record, self.frozen = engine, rid, record, frozen
        self.store = engine.store
        self.ref = CandidateRef.model_validate(frozen['candidate'])
        self.key = record['consumer']['initial_resolution_repair'] + '/environment-runtime'
        self.result_key = self.key + '/result'
        self.recipe_key = record['consumer']['initial_resolution_repair'] + '/environment-input'
        self.env_key = 'candidate-environment/' + self.ref.id
        self.command_prefix = self.key + '/commands/'
        self.env_started = {'version': 1, 'status': 'started', 'input_seal': self.ref.seal, 'plan_hash': frozen['plan']}
        self.reserved = {'version': 1, 'status': 'started', 'recipe': digest(frozen), 'environment': self.env_started}
        self.expected = repair.author_response_inputs(engine, record)
        self.attached = False

    def _require_recipe(self, db):
        if (self.store.checkpoint_get_db(db, self.rid, self.recipe_key) != self.frozen
                or recipe._value(self.engine, db, self.rid, self.record, self.expected) != self.frozen):
            raise StateConflict('Initial repair managed environment changed its exact resolver recipe')

    def require_active(self, db, *, started=True):
        self._require_recipe(db)
        actual = self.store.checkpoint_get_db(db, self.rid, self.env_key)
        if (self.store.checkpoint_get_db(db, self.rid, self.key) != self.reserved
                or self.store.checkpoint_get_db(db, self.rid, self.result_key) is not None
                or db.execute('SELECT status FROM runs WHERE id=?', (self.rid,)).fetchone()[0] != 'RUNNING'
                or (actual != self.env_started and (actual is not None or started or self.attached))):
            raise StateConflict('Initial repair managed environment lost its original running operation')
        self.attached |= actual == self.env_started

    def current(self):
        with self.store.connect() as db:
            db.execute('BEGIN')
            self.require_active(db, started=False)

    def in_scope(self):
        return _scope.get() is self

    def commands(self, db):
        return self.checked_commands(db, self.command_prefix, self.reserved)

    def checked_commands(self, db, command_prefix, reservation):
        records = dict(self.store.checkpoint_rows_db(db, self.rid, prefix=command_prefix))
        pairs = []
        for serial in range(1, len(records) // 2 + 1):
            key = command_prefix + f'{serial:06d}'
            started = records.get(key, {})
            finished = records.get(key + '/cleanup', {})
            if (started.get('version') != 1 or started.get('sequence') != serial
                    or started.get('operation') != digest(reservation) or finished.get('version') != 1
                    or finished.get('status') != 'cleaned' or finished.get('start') != digest(started)
                    or finished.get('process') != started.get('process') or type(finished.get('exit_code')) is not int):
                raise StateConflict('Initial repair environment has an unknown managed command; do not replay it')
            pairs.append((key, {'started': started, 'completion': finished}))
        if len(records) != 2 * len(pairs):
            raise StateConflict('Initial repair environment has an unknown managed command; do not replay it')
        return pairs

    def completion(self, ref, environment, receipt, *, cached):
        if cached or ref != self.ref or receipt.get('final_seal') != self.ref.seal:
            raise StateConflict('Initial repair environment returned a different runtime source')
        def publish(db, updates):
            self.require_active(db)
            rows = self.commands(db)
            if (updates != {self.env_key: receipt} or not rows
                    or any(row['completion']['exit_code'] for _, row in rows)):
                raise StateConflict('Initial repair environment lacks complete successful managed launch/cleanup')
            self.require_environment(environment, receipt)
            return {self.result_key: {'version': 1, 'status': 'completed', 'start': digest(self.reserved),
                                      'result': receipt, 'commands': digest(rows)}}
        return publish

    def require_environment(self, environment, receipt):
        value = {'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
                 'resolution': environment.resolution, 'candidate_source': environment.candidate_source}
        prefix = environment.prefix
        if (receipt != {'version': 1, 'status': 'completed', 'final_seal': self.ref.seal,
                        'plan_hash': self.frozen['plan'], 'environment': value}
                or not prefix.is_relative_to(self.store.root / 'environments') or prefix.absolute() != prefix.resolve()
                or environment.candidate_source.get('source') != self.ref.source
                or environment.candidate_source.get('seal') != self.ref.seal
                or not self.engine.environments.valid(prefix, environment.fingerprint) or not has_installation_record(prefix)
                or self.engine.artifacts.json(environment.resolution).get('environment_hash') != environment.fingerprint):
            raise StateConflict('Initial repair managed environment lost its actual owned material/resolution')

    def require_completed(self, db, environment=None):
        start = self.store.checkpoint_get_db(db, self.rid, self.key)
        existing = self.store.checkpoint_get_db(db, self.rid, self.result_key)
        if start != self.reserved or not existing or existing.get('status') != 'completed':
            raise StateConflict('Initial repair managed environment is incomplete or failed; do not replay it')
        rows = self.commands(db)
        receipt = self.store.checkpoint_get_db(db, self.rid, self.env_key)
        if (not receipt or not rows or any(row['completion']['exit_code'] for _, row in rows)
                or existing != {'version': 1, 'status': 'completed', 'start': digest(self.reserved),
                                'result': receipt, 'commands': digest(rows)}):
            raise StateConflict('Completed initial repair environment lost its exact result or command trace')
        if environment is None:
            environment = self.environment_from(receipt)
        self.require_environment(environment, receipt)
        return existing

    @staticmethod
    def environment_from(receipt):
        raw = receipt['environment']
        return Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])

    def known_failure(self, error):
        completion = getattr(error, 'command_completion', None)
        if not completion:
            return
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.require_active(db)
            rows = self.commands(db)
            if not rows:
                raise StateConflict('Initial repair environment failure lacks its actual launch proof')
            failed = rows[-1][1]['completion']
            if (failed['process'] != completion.get('cleanup_record') or failed['exit_code'] == 0
                    or completion.get('cleanup_confirmed') is not True
                    or failed['exit_code'] != completion.get('returncode')
                    or error.evidence != completion.get('observation')):
                raise StateConflict('Initial repair environment failure differs from the actual managed cleanup')
            self.store._put(db, self.rid, self.result_key, {'version': 1, 'status': 'failed',
                'start': digest(self.reserved), 'failure': completion, 'commands': digest(rows)})


    def require_declared_failure(self, db):
        """Read the immutable known nonzero evidence, never open a launch."""
        import os

        from .installation_failure import CommandFailureObservation

        def get(key):
            return self.store.checkpoint_get_db(db, self.rid, key)
        try:
            result = get(self.result_key)
            completion = result['failure']
            observation = CommandFailureObservation.model_validate(completion['observation']).model_dump()
            rows = self.commands(db)
            last = rows[-1][1]
            cleanup = completion['cleanup_record']
            if (get(self.key) != self.reserved or get(self.env_key) != self.env_started
                    or result != {'version': 1, 'status': 'failed', 'start': digest(self.reserved),
                                  'failure': completion, 'commands': digest(rows)}
                    or completion != {'version': 1, 'observation': observation, 'cleanup_record': cleanup,
                                      'cleanup_confirmed': True, 'returncode': observation['exit_code']}
                    or observation['classification'] != 'declared_resolution' or observation['outcome'] != 'nonzero_exit'
                    or observation['capture_status'] != 'complete' or not observation['exit_code']
                    or observation['argv'][1:3] != ['env', 'create'] or digest(observation['argv']) != last['started']['argv']
                    or observation['cwd'] != self.ref.source or last['started']['cwd'] != self.ref.source
                    or last['completion']['process'] != cleanup
                    or last['completion']['exit_code'] != observation['exit_code']
                    or any(row['completion']['exit_code'] for _, row in rows[:-1])
                    or Path(cleanup).parent != self.store.root / 'processes' or os.path.lexists(cleanup)
                    or not observation['logs']):
                raise StateConflict('Initial repair lost its exact declared Conda failure and cleanup')
            for pointer in observation['logs']:
                self.engine.artifacts.bytes(pointer)
            return result
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, OSError) as exc:
            raise StateConflict('Initial repair declared environment failure is missing or corrupt') from exc


def require_execution(candidates, ref, data):
    frame = _scope.get()
    if frame is None:
        return False
    if (candidates.store.root != frame.store.root or ref != frame.ref or data['execution_gate'] != frame.frozen['execution_gate']
            or data.get('derivations') or data.get('runtime_mounts')):
        raise StateConflict('Initial repair managed environment receiver changed')
    with frame.store.connect() as db:
        db.execute('BEGIN')
        frame.require_active(db)
    return True


def require_binding(binding):
    frame = _scope.get()
    if frame is not None and (binding.candidate != frame.ref or binding.commands or binding.mounts
            or binding.seal != frame.ref.seal or binding.gate != frame.frozen['execution_gate']):
        raise StateConflict('Initial repair environment cannot borrow a formal check or another source binding')


class _Launch:
    def __init__(self, frame, binding, argv, workspace, *, subject=None):
        self.frame, self.binding = frame, binding
        self.argv, self.workspace, self.subject = digest(list(argv)), str(workspace), subject
        self.key = self.start = None

    def claim(self, command, cwd, env, process):
        frame, store, rid = self.frame, self.frame.store, self.frame.rid
        if (self.key is not None or not frame.in_scope() or current_execution() != self.binding
                or str(cwd) != self.workspace or process.parent != store.root / 'processes'):
            raise StateConflict('Initial repair managed environment launch changed its exact scope')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            frame.require_active(db)
            previous = frame.commands(db)
            if frame.stop_after_failed and previous and previous[-1][1]['completion']['exit_code'] != 0:
                raise StateConflict('Initial repair environment cannot launch after a failed command')
            seq = len(previous) + 1
            key = frame.command_prefix + f'{seq:06d}'
            start = {'version': 1, 'sequence': seq, 'operation': digest(frame.reserved),
                'binding': digest(self.binding.model_dump()), 'argv': self.argv, 'compiled': digest(list(command)),
                'cwd': self.workspace, 'process': str(process)}
            if self.subject is not None:
                start['subject'] = self.subject
            if store.checkpoint_get_db(db, rid, key) is not None:
                raise StateConflict('Initial repair environment launch is already reserved')
            store._put(db, rid, key, start)
            self.key, self.start = key, start

    def observe(self, process):
        frame, store, rid = self.frame, self.frame.store, self.frame.rid
        if (not self.start or not process.cleanup_confirmed or str(process.record) != self.start['process']
                or type(process.returncode) is not int):
            raise StateConflict('Initial repair managed environment lacks actual owned cleanup')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            frame.require_active(db)
            if (store.checkpoint_get_db(db, rid, self.key) != self.start
                    or store.checkpoint_get_db(db, rid, self.key + '/cleanup') is not None):
                raise StateConflict('Initial repair environment cleanup lost its actual launch record')
            store._put(db, rid, self.key + '/cleanup', {'version': 1, 'status': 'cleaned',
                'start': digest(self.start), 'process': str(process.record), 'exit_code': process.returncode})


def before_command(manager, argv, workspace):
    frame = _scope.get()
    if frame is None:
        return None
    binding = current_execution()
    if manager is not frame.engine.environments or binding is None or str(workspace) != frame.ref.source:
        raise StateConflict('Initial repair environment command is outside its owned preparation scope')
    require_binding(binding)
    return _Launch(frame, binding, argv, workspace)


def declared_failure(engine, rid, record, db, *, active):
    """Only a classified, completely observed and cleaned command is terminal."""
    store = engine.store
    owner = record['consumer']['initial_resolution_repair']
    result = store.checkpoint_get_db(db, rid, owner + '/environment-runtime/result')
    try:
        if (not result or result.get('status') != 'failed'
                or result['failure']['observation']['classification'] != 'declared_resolution'):
            return None
        frozen = store.checkpoint_get_db(db, rid, owner + '/environment-input')
        if not frozen:
            raise StateConflict('Initial repair declared failure was not bound to its exact runtime recipe')
        frame = _Frame(engine, rid, record, frozen)
        if active:
            frame._require_recipe(db)
        return frame, frame.require_declared_failure(db)
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair declared failure has incomplete source or command evidence') from exc


async def acquire(engine, rid, record):
    """Run the ordinary environment path without expanding this source's scope."""
    frozen = recipe.reserve(engine, rid, record)
    frame = _Frame(engine, rid, record, frozen)
    store = engine.store
    plan = parse_plan(store.get(rid, 'plan'))
    profile = frozen['resolver_after']['profile']
    commands = [*plan.runtime_prepare, *plan.final_checks, *(cmd for task in plan.tasks for cmd in task.checks)]
    if profile['node_roots'] or profile['has_frontend'] or any(command.outputs for command in commands):
        raise StateConflict('Initial repair runtime placeholders/derivations need their own exact continuation')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        frame._require_recipe(db)
        start = store.checkpoint_get_db(db, rid, frame.key)
        existing = store.checkpoint_get_db(db, rid, frame.result_key)
        if start is not None or existing is not None:
            completed = frame.require_completed(db)
            return frame.ref, frame.environment_from(completed['result'])
        if (store.checkpoint_get_db(db, rid, frame.env_key) is not None or _scope.get() is not None
                or store.checkpoint_rows_db(db, rid, prefix=frame.command_prefix)):
            raise StateConflict('Initial repair environment has an unowned or nested preparation')
        store._put(db, rid, frame.key, frame.reserved)
    token = _scope.set(frame)
    try:
        try:
            return await engine._candidate_environment(frame.ref, rid, plan, record['consumer']['request'],
                require_current=frame.current, completion_publication=frame.completion)
        except EnvironmentCommandError as error:
            frame.known_failure(error)
            raise
    finally:
        _scope.reset(token)
