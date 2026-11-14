"""Complete one supported same-source environment episode without accepting a task."""
from contextlib import nullcontext
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import CandidateRef, execution_scope, generation_outputs
from .environment import Environment
from .environment_evidence import PYTHON_METADATA
from .faults import StateConflict
from .util import digest

_scope = ContextVar('candidate_environment_metadata', default=None)


def require_binding(candidates, ref, data):
    active = _scope.get()
    if not active or active[:2] != (str(candidates.store.root), ref.run):
        return False
    _, rid, key = active
    record = candidates.store.get(rid, key + '/environment', {})
    node = candidates.store.get(rid, key + '/node-ci', {})
    from .candidate_generator_acceptance import expected_candidate
    if (record.get('phase') not in {'reserved', 'launch_reserved', 'completed'} or record['input']['candidate'] != ref.model_dump()
            or data != expected_candidate(candidates, rid, key, node.get('candidate_authorized'))):
        raise StateConflict('Environment metadata probe lost its exact candidate scope')
    return True


def require_inputs(store, db, rid, key, record):
    inputs = record['input']
    if (store.checkpoint_get_db(db, rid, key + '/node-ci') != inputs['node']
            or store.checkpoint_get_db(db, rid, key + '/browser') != inputs['browser']
            or store.checkpoint_get_db(db, rid, 'candidate-environment/' + inputs['candidate']['id']) != inputs['original_environment']
            or digest(store.checkpoint_get_db(db, rid, 'plan')) != inputs['plan_hash']):
        raise StateConflict('Environment episode dependencies changed from their frozen originals')


def before_command(store, argv, work, binding):
    active = _scope.get()
    if not active or active[:2] != (str(store.root), binding.candidate.run):
        return False
    from .candidate_generator_recheck import require
    _, rid, key = active
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        record = store.checkpoint_get_db(db, rid, key + '/environment')
        require_inputs(store, db, rid, key, record)
        if (record['phase'] != 'reserved' or list(argv) != record['input']['argv']
                or str(work) != record['input']['candidate']['source'] or binding.model_dump() != record['execution']
                or generation_outputs()):
            raise StateConflict('Environment permits only its fixed installed-metadata query')
        store._put(db, rid, key + '/environment', {**record, 'phase': 'launch_reserved'})
    return True


async def complete(engine, rid, key):
    from .candidate_generator_browser import prepare
    from .candidate_generator_environment import runtime
    from .candidate_generator_recheck import require
    from .models import parse_plan
    from .profiles import ProjectProfile
    browser = prepare(engine, rid, key)
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        node = store.checkpoint_get_db(db, rid, key + '/node-ci')
        ref = CandidateRef.model_validate(node['candidate'])
        work = Path(ref.source)
        profile = ProjectProfile.detect(work, engine.config.load().project_profile)
        roots = [path.relative_to(work).as_posix() for path in profile.node_roots]
        if roots != [node['directory']]:
            raise StateConflict('Additional environment roots require their own completed finite preparation steps')
        modules = Path(node['material']['mount']['backing'])
        if (work / node['directory'] / 'tsconfig.json').is_file() and (modules / 'next/package.json').is_file():
            raise StateConflict('Generated type source still needs its finite derivation and protection continuation')
        environment = runtime(node)
        plan = parse_plan(value['plan'])
        inputs = {'candidate': ref.model_dump(), 'node': node, 'browser': browser,
                  'plan_hash': digest(plan.model_dump()), 'original_environment': value['binding']['environment'],
                  'argv': [str(environment.prefix / 'bin/python'), '-I', '-c', PYTHON_METADATA]}
        saved = store.checkpoint_get_db(db, rid, key + '/environment')
        if saved:
            if saved['input'] != inputs:
                raise StateConflict('Environment completion cannot refresh its original episode inputs')
            if not store.checkpoint_get_db(db, rid, key + '/environment-observation'):
                raise StateConflict('Environment metadata query is unfinished; do not repeat it')
        else:
            saved = None
    if saved is not None:
        return finish(engine, rid, key, inputs)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if store.checkpoint_get_db(db, rid, key + '/environment') is not None:
            raise StateConflict('Environment completion already has a reservation')
        saved = {'version': 1, 'phase': 'reserved', 'input': inputs}
        store._put(db, rid, key + '/environment', saved)
    token = _scope.set((str(store.root), rid, key))
    completion = {}
    retained_raw = None
    retained_result = None
    try:
        binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if store.checkpoint_get_db(db, rid, key + '/environment') != saved:
                raise StateConflict('Environment metadata reservation changed')
            saved = {**saved, 'execution': binding.model_dump()}
            store._put(db, rid, key + '/environment', saved)
        def retain_raw(raw, cleanup):
            nonlocal retained_raw
            from .util import scrub_text
            safe = scrub_text(raw)
            observation = {'producer': digest(saved), 'cleanup': deepcopy(cleanup),
                'stdout': engine.artifacts.put(safe, 'dependency_log'),
                'raw_stdout_hash': digest(raw.encode()), 'redacted': safe != raw}
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if (store.checkpoint_get_db(db, rid, key + '/environment') != {**saved, 'phase': 'launch_reserved'}
                        or store.checkpoint_get_db(db, rid, key + '/environment-raw') is not None):
                    raise StateConflict('Environment raw observation producer changed')
                store._put(db, rid, key + '/environment-raw', observation)
            retained_raw = deepcopy(observation)
        def retain_result(resolution):
            nonlocal retained_result
            if retained_raw is None:
                raise StateConflict('Resolution producer has no actual raw metadata observation')
            record = {'version': 1, 'producer': digest(saved), 'native': deepcopy(retained_raw), 'resolution': deepcopy(resolution)}
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if (store.checkpoint_get_db(db, rid, key + '/environment') != {**saved, 'phase': 'launch_reserved'}
                        or store.checkpoint_get_db(db, rid, key + '/environment-raw') != retained_raw
                        or store.checkpoint_get_db(db, rid, key + '/environment-result') is not None):
                    raise StateConflict('Resolution producer changed its exact returned raw observation')
                store._put(db, rid, key + '/environment-result', record)
            retained_result = deepcopy(record)
        with execution_scope(binding, candidates):
            environment = await engine.environments.with_resolution(work, environment, completion=completion, observation=retain_raw, result_observation=retain_result)
        if (completion.get('status') != 'cleaned' or completion.get('returncode') != 0
                or Path(completion.get('identity', '')).parent != store.root / 'processes'
                or engine.artifacts.json(environment.resolution).get('environment_hash') != environment.fingerprint):
            raise StateConflict('Environment metadata lacks its exact completed native observation')
        raw = {'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
               'resolution': environment.resolution, 'candidate_source': environment.candidate_source}
        if retained_result is None or environment.resolution != retained_result['resolution']:
            raise StateConflict('Environment returned another resolution artifact than its exact producer')
        observation = {'producer': digest(saved), 'cleanup': completion, 'environment': raw,
                       'native': retained_raw, 'result_producer': retained_result}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if (store.checkpoint_get_db(db, rid, key + '/environment') != {**saved, 'phase': 'launch_reserved'}
                    or store.checkpoint_get_db(db, rid, key + '/environment-raw') != retained_raw
                    or store.checkpoint_get_db(db, rid, key + '/environment-result') != retained_result):
                raise StateConflict('Environment observation producer changed')
            store._put(db, rid, key + '/environment-observation', observation)
        return finish(engine, rid, key, inputs)
    finally:
        _scope.reset(token)


def finish(engine, rid, key, inputs, *, receipt_out=None, verify_only_db=None):
    from .candidate_generator_environment import runtime
    from .candidate_generator_recheck import require
    store, candidates = engine.store, engine.authoring.candidates
    with (store.connect() if verify_only_db is None else nullcontext(verify_only_db)) as db:
        if verify_only_db is None:
            db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        saved = store.checkpoint_get_db(db, rid, key + '/environment')
        require_inputs(store, db, rid, key, saved)
        observation = store.checkpoint_get_db(db, rid, key + '/environment-observation', {})
        native = store.checkpoint_get_db(db, rid, key + '/environment-raw', {})
        result_producer = store.checkpoint_get_db(db, rid, key + '/environment-result', {})
        producer = {name: item for name, item in saved.items() if name not in {'environment', 'observation', 'final_seal'}}
        producer['phase'] = 'reserved'
        if (saved['input'] != inputs or saved['phase'] not in {'launch_reserved', 'completed'}
                or store.checkpoint_get_db(db, rid, key + '/node-ci') != inputs['node']
                or store.checkpoint_get_db(db, rid, key + '/browser') != inputs['browser']
                or observation.get('producer') != digest(producer) or observation.get('native') != native
                or native.get('producer') != digest(producer) or native.get('cleanup') != observation.get('cleanup')
                or observation.get('result_producer') != result_producer
                or result_producer.get('producer') != digest(producer) or result_producer.get('native') != native
                or observation.get('environment', {}).get('resolution') != result_producer.get('resolution')):
            raise StateConflict('Environment completion lost its exact source/producer dependencies')
        cleanup = observation['cleanup']
        if (cleanup.get('status') != 'cleaned' or cleanup.get('returncode') != 0
                or Path(cleanup.get('identity', '')).parent != store.root / 'processes'):
            raise StateConflict('Environment metadata cleanup is unknown')
        engine.artifacts.bytes(native['stdout'])
        ref = CandidateRef.model_validate(inputs['candidate'])
        original = runtime(inputs['node'])
        token = _scope.set((str(store.root), rid, key))
        try:
            binding = candidates.execution_binding(ref, [], environment=original.execution_binding())
        finally:
            _scope.reset(token)
        raw = observation['environment']
        result = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
        evidence = engine.artifacts.json(result.resolution)
        if (saved['execution'] != binding.model_dump() or result.prefix != original.prefix
                or result.fingerprint != original.fingerprint or result.candidate_source != original.candidate_source
                or evidence.get('environment_hash') != original.fingerprint):
            raise StateConflict('Environment metadata belongs to another runtime or execution')
        completed = {**producer, 'phase': 'completed', 'environment': raw, 'observation': observation, 'final_seal': ref.seal}
        if saved['phase'] == 'completed' and saved != completed:
            raise StateConflict('Completed environment consumer was replaced')
        if verify_only_db is not None:
            if saved != completed:
                raise StateConflict('Read-only environment verification requires its exact completed postimage')
        else:
            store._put(db, rid, key + '/environment', completed)
        if receipt_out is not None:
            receipt_out.update(deepcopy(completed))
        return ref, result
