"""Ordinary verifier evidence for an exact initial-resolver repair owner."""
from contextvars import ContextVar
from pathlib import Path

from .candidate_initial_environment import reserve as reserve_environment
from .candidate_initial_environment_runtime import _Frame as RuntimeFrame
from .candidate_initial_environment_runtime import _Launch as ManagedLaunch
from .candidate_workspace import ExecutionBinding, current_execution, execution_scope, source_identity_scope
from .evidence import assess_observation
from .faults import StateConflict
from .models import CheckResult, TaskSpec, parse_plan
from .util import digest

_scope = ContextVar('initial_repair_formal_checks', default=None)


class ChecksFrame:
    stop_after_failed = False

    def __init__(self, engine, rid, record, frozen, environment):
        self.engine, self.rid, self.store = engine, rid, engine.store
        self.runtime = RuntimeFrame(engine, rid, record, frozen)
        self.ref, self.environment = self.runtime.ref, environment
        self.task = TaskSpec.model_validate(record['inputs']['task'])
        self.key = record['consumer']['initial_resolution_repair'] + '/formal-checks'
        self.command_prefix = self.key + '/commands/'
        candidates = engine.authoring.candidates
        body = candidates.record(self.ref)
        work = Path(self.ref.source)
        plan = parse_plan(self.store.get(rid, 'plan'))
        with source_identity_scope(self.ref, body['spec']['sensitive_paths'], body['placeholders']):
            self.checks = engine._task_commands(rid, self.task, work, plan)
            operation = engine._verification_operation(rid, self.checks, work, environment, self.task, operation=self.key)
        self.binding = ExecutionBinding(candidate=self.ref, seal=self.ref.seal, gate=frozen['execution_gate'],
            commands=[cmd.model_dump() for cmd in self.checks], mounts=[], derivations=[],
            environment=environment.execution_binding(), input_identities=candidates.execution_inputs(self.ref, []))
        self.producer = 'candidate-verification/' + digest([self.binding.model_dump(), operation])
        with self.store.connect() as db:
            db.execute('BEGIN')
            self.runtime_result = self.runtime.require_completed(db, environment)
        self.reserved = {'version': 1, 'status': 'started', 'runtime': digest(self.runtime_result),
            'binding': self.binding.model_dump(), 'producer': self.producer}

    def in_scope(self):
        return _scope.get() is self

    def require_prep(self, db):
        self.runtime._require_recipe(db)
        if (self.runtime.require_completed(db, self.environment) != self.runtime_result
                or db.execute('SELECT status FROM runs WHERE id=?', (self.rid,)).fetchone()[0] != 'RUNNING'):
            raise StateConflict('Initial repair checks lost their exact runtime or running controller')

    def require_active(self, db):
        self.require_prep(db)
        if (self.store.checkpoint_get_db(db, self.rid, self.key) != self.reserved
                or self.store.checkpoint_get_db(db, self.rid, self.key + '/result') is not None):
            raise StateConflict('Initial repair check reservation changed at managed execution')

    def commands(self, db):
        return self.runtime.checked_commands(db, self.command_prefix, self.reserved)

    def result(self, db):
        self.require_prep(db)
        producer = self.store.checkpoint_get_db(db, self.rid, self.producer)
        batch = self.store.checkpoint_get_db(db, self.rid, 'verification/batches/' + self.producer)
        if not producer or not batch:
            raise StateConflict('Initial repair has no original ordinary-verifier result')
        checks = [CheckResult.model_validate(row) for row in producer.get('checks', [])]
        if (producer != {'version': 1, 'status': 'completed', 'binding': self.binding.model_dump(),
                         'checks': [row.model_dump() for row in checks]}
                or batch.get('phase') != 'completed' or batch.get('checks') != producer['checks']
                or batch.get('commands') != self.binding.commands
                or len(checks) != len(self.checks)
                or batch.get('environment_hash') != self.environment.fingerprint):
            raise StateConflict('Initial repair check proof differs from its actual ordinary verifier producers')
        managed = [row for _, row in self.commands(db)]
        executed = [row for row in checks if row.process_exit_code is not None]
        if (len(managed) != len(executed) or any(
                row['started'].get('subject') != result.command_hash or row['completion']['exit_code'] != result.process_exit_code
                for row, result in zip(managed, executed))):
            raise StateConflict('Initial repair check results lost their actual managed launch and cleanup')
        data = self.engine.authoring.candidates.record(self.ref)
        work = Path(self.ref.source)
        with source_identity_scope(self.ref, data['spec']['sensitive_paths'], data['placeholders']):
            assessed = [assess_observation(cmd, row, work, self.environment, self.engine.artifacts)
                        for cmd, row in zip(self.checks, checks)]
        return {'version': 1, 'reservation': digest(self.reserved), 'producer': digest(producer), 'batch': digest(batch),
                'managed': digest(managed), 'checks': producer['checks'],
                'passed': bool(assessed) and all(row.valid and row.passed for row in assessed)}


def require_execution(candidates, ref, data):
    frame = _scope.get()
    if frame is None:
        return False
    if (candidates.store.root != frame.store.root or ref != frame.ref or data['execution_gate'] != frame.binding.gate
            or data.get('runtime_mounts') or data.get('derivations')):
        raise StateConflict('Initial repair formal checks cannot borrow another candidate or runtime')
    with frame.store.connect() as db:
        db.execute('BEGIN')
        frame.require_active(db)
    return True


def require_binding(binding):
    frame = _scope.get()
    if frame is not None and binding != frame.binding:
        raise StateConflict('Initial repair formal checks cannot borrow another execution binding')


def before_command(verifier, command, argv, cwd):
    frame = _scope.get()
    if frame is None:
        return None
    binding = current_execution()
    require_binding(binding)
    raw = command.model_dump()
    if (verifier is not frame.engine.verifier or raw not in frame.binding.commands
            or not cwd.is_relative_to(Path(frame.ref.source))):
        raise StateConflict('Initial repair verification command differs from its exact task scope')
    return ManagedLaunch(frame, binding, argv, cwd, subject=digest(raw))


async def run(engine, rid, record, environment):
    """Observe formal checks; this does not authorize review or task acceptance."""
    frozen = reserve_environment(engine, rid, record)
    frame = ChecksFrame(engine, rid, record, frozen, environment)
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        frame.require_prep(db)
        start = store.checkpoint_get_db(db, rid, frame.key)
        done = store.checkpoint_get_db(db, rid, frame.key + '/result')
        if start is not None or done is not None:
            if start != frame.reserved or done is None:
                raise StateConflict('Initial repair check operation has no exact result; do not replay it')
            if done != frame.result(db):
                raise StateConflict('Initial repair completed check evidence changed; do not replay it')
            return done
        if (_scope.get() is not None or store.checkpoint_get_db(db, rid, frame.producer) is not None
                or store.checkpoint_rows_db(db, rid, prefix=frame.command_prefix)):
            raise StateConflict('Initial repair check operation already has another producer')
        store._put(db, rid, frame.key, frame.reserved)
    token = _scope.set(frame)
    try:
        with execution_scope(frame.binding, candidates):
            actual = await engine._checks(rid, frame.checks, Path(frame.ref.source), environment, frame.task, operation=frame.key)
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            frame.require_active(db)
            result = frame.result(db)
            if result['checks'] != [row.model_dump() for row in actual]:
                raise StateConflict('Initial repair check publication differs from actual verifier return')
            store._put(db, rid, frame.key + '/result', result)
            return result
    finally:
        _scope.reset(token)
