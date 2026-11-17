"""Run the original plan checks after a proved, unchanged preparation handover."""
from contextlib import nullcontext
from pathlib import Path

from .builds import VerificationPreparationError, verification_commands
from .candidate_environment_metadata import MetadataFrame
from .candidate_environment_prerequisite import PREFIX
from .candidate_workspace import CandidateRef, execution_scope
from .faults import StateConflict
from .models import CheckResult, parse_plan
from .util import digest
from .workspace import tree_hash


class ChecksFrame(MetadataFrame):
    mode = 'checks'

    def __init__(self, engine, ref, task, plan, environment):
        super().__init__(engine, ref)
        self.value = engine.store.get(ref.run, self.key + '/metadata-input')
        self.published = True
        self.task, self.plan, self.checked_environment = task, plan, environment
        self.check_input = None
        self.launching = False
        original = parse_plan(self.input['controls']['plan'])
        if (plan.model_dump() != original.model_dump()
                or [t.model_dump() for t in original.tasks if t.id == task.id] != [task.model_dump()]
                or self.input['candidate_record']['spec']['task'] != task.id):
            raise StateConflict('Preparation checks differ from the original accepted task/plan')
        try:
            self.commands = verification_commands(task.checks, Path(ref.source), plan.runtime_prepare)
        except VerificationPreparationError as exc:
            raise StateConflict('Original preparation check contract cannot be resolved') from exc
        self.binding = self.binding.model_copy(update={'commands': [c.model_dump() for c in self.commands],
                                                       'environment': environment.execution_binding()})

    def guard(self, db=None):
        super().guard(db)
        store, rid, key = self.engine.store, self.ref.run, self.key
        with (store.connect() if db is None else nullcontext(db)) as connection:
            if db is None:
                connection.execute('BEGIN')
            receipt = store.checkpoint_get_db(connection, rid, 'candidate-environment/' + self.ref.id)
            if (store.checkpoint_get_db(connection, rid, key + '/task-handoff') is None
                    or receipt['environment'] != {'prefix': str(self.checked_environment.prefix),
                        'fingerprint': self.checked_environment.fingerprint,
                        'resolution': self.checked_environment.resolution,
                        'candidate_source': self.checked_environment.candidate_source}
                    or self.check_input is not None and store.checkpoint_get_db(connection, rid, key + '/task-checks-input') != self.check_input):
                raise StateConflict('Formal checks lost the exact task handover/environment input')
            if self.launching and connection.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING':
                raise StateConflict('Preparation checks require the normal running controller')


def evidence(frame, db, checks):
    store, inputs, rid = frame.engine.store, frame.check_input, frame.ref.run
    frame.guard(db)
    producer = store.checkpoint_get_db(db, rid, inputs['producer'])
    batch = store.checkpoint_get_db(db, rid, inputs['batch'])
    canonical = {'version': 1, 'status': 'completed', 'binding': frame.binding.model_dump(), 'checks': checks}
    expected_batch = {'phase': 'completed', 'source_hash': inputs['source_hash'],
        'environment_hash': frame.checked_environment.fingerprint,
        'commands': frame.binding.commands, 'checks': checks}
    if producer != canonical or batch != expected_batch:
        raise StateConflict('Preparation task checks lost their exact immutable verifier batch')
    production = {}
    problem = frame.engine._verification_problem(rid, frame.commands,
        [CheckResult.model_validate(row) for row in checks], Path(frame.ref.source), frame.checked_environment,
        phase='task', task=frame.task, expected_source=inputs['source_hash'], production_out=production, publish=False)
    return {'version': 1, 'input': digest(inputs), 'checks': checks, 'producer': producer, 'batch': batch,
            'production': production, 'problem': problem.model_dump() if problem else None}


async def run(engine, rid, task, plan, saved, environment):
    if not saved.get('candidate'):
        return None
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    if engine.store.get(rid, key + '/task-handoff') is None:
        return None
    frame = ChecksFrame(engine, ref, task, plan, environment)
    store, candidates = engine.store, engine.authoring.candidates
    with frame.active(), execution_scope(frame.binding, candidates):
        binding = candidates.execution_binding(ref, frame.commands, environment=environment.execution_binding())
        if binding != frame.binding:
            raise StateConflict('Preparation checks changed their original runtime binding')
        # This matches the ordinary _candidate_task call: task supplied, default
        # final phase and no additional operation. It does not create a retry ID.
        identity = engine._verification_operation(rid, frame.commands, Path(ref.source), environment, task)
        producer_key = 'candidate-verification/' + digest([binding.model_dump(), identity])
        inputs = {'version': 1, 'candidate': ref.model_dump(), 'task': task.model_dump(), 'plan': plan.model_dump(),
            'handoff': store.get(rid, key + '/task-handoff'), 'environment': store.get(rid, 'candidate-environment/' + ref.id),
            'execution': binding.model_dump(), 'source_hash': tree_hash(Path(ref.source)),
            'producer': producer_key, 'batch': 'verification/batches/' + producer_key}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            frame.guard(db)
            existing = store.checkpoint_get_db(db, rid, key + '/task-checks-input')
            if existing is None:
                if store.checkpoint_get_db(db, rid, key + '/task-checks') is not None:
                    raise StateConflict('Completed preparation checks lost their input')
                store._put(db, rid, key + '/task-checks-input', inputs)
            elif existing != inputs:
                raise StateConflict('Preparation checks cannot refresh their original input')
            frame.check_input = inputs
            completed = store.checkpoint_get_db(db, rid, key + '/task-checks')
            if completed is not None:
                if evidence(frame, db, completed['checks']) != completed:
                    raise StateConflict('Completed preparation checks changed their original evidence')
                return completed
            retained = store.checkpoint_get_db(db, rid, inputs['producer'])
            if (retained is None
                    and store.checkpoint_get_db(db, rid, inputs['batch']) is not None):
                raise StateConflict('Preparation verifier lost its original wrapper; do not replay commands')
            cached_checks = None
            if retained is not None:
                if retained.get('status') != 'completed':
                    raise StateConflict('Preparation verifier has an unknown/incomplete result; do not repeat')
                cached_checks = retained.get('checks')
                evidence(frame, db, cached_checks)
            else:
                frame.launching = True
                frame.guard(db)
        if cached_checks is None:
            results = await engine._checks(rid, frame.commands, Path(ref.source), environment, task)
            checks = [row.model_dump() for row in results]
        else:
            checks = cached_checks
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            result = evidence(frame, db, checks)
            if store.checkpoint_get_db(db, rid, key + '/task-checks') is not None:
                raise StateConflict('Preparation checks already have a completed observation')
            store._put(db, rid, key + '/task-checks', result)
        return result
