"""Formal checks for one completed same-source environment; no acceptance grant."""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import execution_scope
from .faults import StateConflict
from .util import digest

_scope = ContextVar('generator_task_checks', default=None)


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
        if (record.get('phase') not in {'reserved', 'started', 'completed'}
                or record.get('environment') != environment or environment.get('phase') != 'completed'
                or record.get('candidate') != ref.model_dump() or record.get('candidate_record') != data):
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
    from .candidate_generator_completion import complete
    from .candidate_generator_recheck import require
    ref, environment = await complete(engine, rid, key)
    store, candidates = engine.store, engine.authoring.candidates
    engine._task_approval_context(rid, Path(ref.source), context or {})
    engine._task_design_context(rid, Path(ref.source))
    commands = engine._task_commands(rid, task, Path(ref.source), plan)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if task.model_dump() != value['task'] or plan.model_dump() != value['plan']:
            raise StateConflict('Formal check contract differs from the authorized task')
        inputs = {'version': 1, 'candidate': ref.model_dump(), 'candidate_record': candidates.record(ref),
                  'environment': store.checkpoint_get_db(db, rid, key + '/environment'),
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
