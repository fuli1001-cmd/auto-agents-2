"""Formal checks for one completed same-source environment; no acceptance grant."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import ExecutionBinding, execution_scope
from .faults import StateConflict
from .util import digest

_scope = ContextVar('generator_task_checks', default=None)


def validate_completed(engine, rid, key, *, db=None):
    """Reconstruct the complete consumer from its verifier; never execute checks."""
    from .candidate_generator_completion import finish
    from .candidate_generator_recheck import require
    from .models import TaskSpec, parse_plan
    store, candidates = engine.store, engine.authoring.candidates
    with (store.connect() if db is None else nullcontext(db)) as connection:
        if db is None:
            connection.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(connection, rid, key)
        require(store, connection, rid, value['binding'], store.checkpoint_get_db(connection, rid, value['binding']['owner']))
        saved = store.checkpoint_get_db(connection, rid, key + '/checks', {})
        if saved.get('phase') != 'completed':
            raise StateConflict('Formal checks have no completed consumer')
        environment_record = saved['environment']
        verified_environment = {}
        ref, environment = finish(engine, rid, key, environment_record['input'],
            receipt_out=verified_environment, verify_only_db=connection)
        if verified_environment != environment_record:
            raise StateConflict('Completed checks refer to another environment producer')
        task, plan = TaskSpec.model_validate(value['task']), parse_plan(value['plan'])
        commands = engine._task_commands(rid, task, Path(ref.source), plan)
        with inspection_scope(engine, rid, key):
            binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
            operation = key + '/checks'
            identity = engine._verification_operation(rid, commands, Path(ref.source), environment, task,
                phase='task', operation=operation)
            producer_key = 'candidate-verification/' + digest([binding.model_dump(), identity])
            producer = store.checkpoint_get_db(connection, rid, producer_key, {})
            canonical = {'version': 1, 'status': 'completed', 'binding': binding.model_dump(), 'checks': saved.get('checks')}
            expected = {'version': 1, 'candidate': ref.model_dump(),
                'candidate_record': verified_environment['input']['node']['candidate_authorized'],
                'environment': verified_environment, 'commands': [command.model_dump() for command in commands],
                'operation': operation, 'phase': 'completed', 'execution': binding.model_dump(),
                'producer': producer_key, 'checks': producer.get('checks'), 'observation': producer}
            if producer != canonical or saved != expected:
                raise StateConflict('Completed formal checks differ from their exact independent verifier envelope')
        return ref, environment, deepcopy(saved)


@contextmanager
def inspection_scope(engine, rid, key):
    """Use the frozen formal runtime for evidence reads, never a new command grant."""
    candidates = engine.authoring.candidates
    record = engine.store.get(rid, key + '/checks', {})
    if record.get('phase') != 'completed':
        raise StateConflict('Inspection requires this episode completed formal checks')
    binding = ExecutionBinding.model_validate(record['execution'])
    token = _scope.set((str(engine.store.root), rid, key))
    try:
        expected = candidates.execution_binding(binding.candidate, binding.commands, environment=binding.environment)
        if expected != binding:
            raise StateConflict('Reviewed formal execution inputs changed')
        with execution_scope(binding, candidates):
            yield
    finally:
        _scope.reset(token)


def require_binding(candidates, ref, data):
    active = _scope.get()
    if not active or active[:2] != (str(candidates.store.root), ref.run):
        return False
    store, rid, key = candidates.store, ref.run, active[2]
    from .candidate_generator_completion import require_inputs
    from .candidate_generator_recheck import require
    with store.connect() as db:
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        record = store.checkpoint_get_db(db, rid, key + '/checks', {})
        environment = store.checkpoint_get_db(db, rid, key + '/environment')
        from .candidate_generator_acceptance import expected_candidate
        if (record.get('phase') not in {'reserved', 'started', 'completed'}
                or record.get('environment') != environment or environment.get('phase') != 'completed'
                or record.get('candidate') != ref.model_dump()
                or expected_candidate(candidates, rid, key, record.get('candidate_record')) != data):
            raise StateConflict('Formal checks lost their exact candidate/environment reservation')
        require_inputs(store, db, rid, key, environment)
        observation = environment['observation']
        for suffix, expected in (('observation', observation), ('raw', observation['native']),
                                 ('result', observation['result_producer'])):
            if store.checkpoint_get_db(db, rid, key + '/environment-' + suffix) != expected:
                raise StateConflict('Formal checks lost an independent environment producer')
    return True


def before_check(candidates, binding):
    """Recheck the full episode immediately before the existing verifier spawns."""
    if not _scope.get():
        return
    if not require_binding(candidates, binding.candidate, candidates.record(binding.candidate)):
        raise StateConflict('Formal checks have no matching episode')
    key = _scope.get()[2]
    record = candidates.store.get(binding.candidate.run, key + '/checks')
    if record['phase'] != 'started' or record.get('execution') != binding.model_dump():
        raise StateConflict('Formal check launch differs from its frozen execution')
    expected = candidates.execution_binding(binding.candidate, binding.commands, environment=binding.environment)
    if expected != binding:
        raise StateConflict('Formal check source/runtime changed before launch')


async def run(engine, rid, key, task, plan, context=None):
    from .candidate_generator_completion import complete, finish
    from .candidate_generator_recheck import require
    ref, environment = await complete(engine, rid, key)
    store, candidates = engine.store, engine.authoring.candidates
    # complete() is an await boundary. A reread is not proof of its postimage:
    # reconstruct the whole consumer from the independent producers and retain
    # the exact value verified in that transaction.
    verified_environment = {}
    retained = store.get(rid, key + '/environment', {})
    verified_ref, verified_runtime = finish(engine, rid, key, retained.get('input'), receipt_out=verified_environment)
    if (verified_ref, verified_runtime) != (ref, environment):
        raise StateConflict('Formal checks received another environment than its verified producer')
    engine._task_approval_context(rid, Path(ref.source), context or {})
    engine._task_design_context(rid, Path(ref.source))
    commands = engine._task_commands(rid, task, Path(ref.source), plan)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if store.checkpoint_get_db(db, rid, key + '/environment') != verified_environment:
            raise StateConflict('Verified environment postimage changed before formal check reservation')
        if task.model_dump() != value['task'] or plan.model_dump() != value['plan']:
            raise StateConflict('Formal check contract differs from the authorized task')
        inputs = {'version': 1, 'candidate': ref.model_dump(), 'candidate_record': candidates.record(ref),
                  'environment': verified_environment,
                  'commands': [command.model_dump() for command in commands], 'operation': key + '/checks'}
        saved = store.checkpoint_get_db(db, rid, key + '/checks')
        if saved is not None:
            if any(saved.get(name) != item for name, item in inputs.items()):
                raise StateConflict('Formal checks cannot refresh their frozen inputs')
        else:
            saved = {**inputs, 'phase': 'reserved'}
            store._put(db, rid, key + '/checks', saved)
    token = _scope.set((str(store.root), rid, key))
    try:
        binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
        with execution_scope(binding, candidates):
            identity = engine._verification_operation(rid, commands, Path(ref.source), environment, task,
                                                       phase='task', operation=inputs['operation'])
            producer_key = 'candidate-verification/' + digest([binding.model_dump(), identity])
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require_binding(candidates, ref, candidates.record(ref))
                if store.checkpoint_get_db(db, rid, key + '/checks') != saved:
                    raise StateConflict('Formal check reservation changed')
                started = {**inputs, 'phase': 'started', 'execution': binding.model_dump(), 'producer': producer_key}
                if saved['phase'] != 'reserved':
                    producer = store.checkpoint_get_db(db, rid, producer_key, {})
                    if (producer.get('status') != 'completed' or producer.get('binding') != binding.model_dump()
                            or any(saved.get(name) != item for name, item in started.items() if name != 'phase')):
                        raise StateConflict('Formal checks have an unknown outcome; never replay commands')
                else:
                    store._put(db, rid, key + '/checks', started)
            checks = await engine._checks(rid, commands, Path(ref.source), environment, task,
                                          phase='task', operation=inputs['operation'])
            producer = deepcopy(store.get(rid, producer_key))
            rows = [check.model_dump() for check in checks]
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require_binding(candidates, ref, candidates.record(ref))
                current = store.checkpoint_get_db(db, rid, key + '/checks')
                if (current not in (started, saved) or producer != store.checkpoint_get_db(db, rid, producer_key)
                        or producer.get('status') != 'completed' or producer.get('binding') != binding.model_dump()
                        or producer.get('checks') != rows):
                    raise StateConflict('Formal checks lack their exact completed verifier evidence')
                completed = {**started, 'phase': 'completed', 'checks': rows, 'observation': producer}
                if saved['phase'] == 'completed' and saved != completed:
                    raise StateConflict('Completed formal check evidence changed')
                store._put(db, rid, key + '/checks', completed)
            return checks
    finally:
        _scope.reset(token)
