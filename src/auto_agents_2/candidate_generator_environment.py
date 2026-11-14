"""One protected npm-ci step on the original successful generator candidate."""
from contextvars import ContextVar
from pathlib import Path

from .candidate_workspace import CandidateRef, generation_outputs
from .environment import RUNTIME_CACHES, Environment, EnvironmentManager
from .faults import StateConflict
from .util import digest
from .workspace import input_entry

_scope = ContextVar('generator_node_installation', default=None)


def runtime(value):
    raw = value['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    if not EnvironmentManager.valid(environment.prefix, environment.fingerprint):
        raise StateConflict('Generator inspection runtime changed before node installation')
    return environment


def node_material(candidates, ref, directory, producer):
    work = Path(ref.source) if directory == '.' else Path(ref.source) / directory
    relative = (work.relative_to(ref.source) / 'node_modules').as_posix()
    mount = next((m for m in candidates.record(ref)['runtime_mounts'] if m['path'] == relative), None)
    if not mount or mount['role'] != 'dependency':
        raise StateConflict('Node installation lost its controller-owned dependency backing')
    modules = Path(mount['backing'])
    integrity = digest(input_entry(modules, modules, excluded=RUNTIME_CACHES))
    if (producer.get('kind') != 'candidate_npm_ci' or producer.get('workspace') != str(work)
            or producer.get('browser_preparation') != 'pending' or not producer.get('fingerprint')
            or producer.get('integrity') != integrity):
        raise StateConflict('Node CI material differs from its exact bounded producer receipt')
    return {'record': producer, 'mount': mount, 'integrity': integrity}


def expected_candidate(candidates, rid, key, value, protected, record):
    from .config import ConfigStore
    ref = CandidateRef.model_validate(protected['ref'])
    command = candidates.store.get(rid, key + '/command', {})
    protection = candidates.store.get(rid, key + '/protection', {})
    directory = Path(next(iter(value['output_preimages']))).parent.as_posix()
    work = Path(ref.source) if directory == '.' else Path(ref.source) / directory
    env = runtime(record)
    expected = {**protected, 'status': 'EXECUTION_AUTHORIZED', 'execution_gate': protection.get('receipt')}
    if (record.get('version') != 1 or record.get('input') != protected or record.get('candidate') != ref.model_dump()
            or protection.get('phase') != 'approved' or record.get('environment') != command.get('environment')
            or record.get('directory') != directory or record.get('argv') != [str(env.prefix / 'bin/npm'), 'ci']
            or record.get('cwd') != str(work) or record.get('candidate_authorized') != expected
            or record.get('config') != digest(ConfigStore(candidates.store.root.parent).load().model_dump(mode='json'))
            or record.get('phase') not in {'reserved', 'launch_reserved', 'completed'}):
        raise StateConflict('Generator node installation lost its exact approved source/operation/configuration')
    if record['phase'] == 'completed':
        observation = candidates.store.get(rid, key + '/node-ci-observation', {})
        original = {name: item for name, item in record.items() if name not in {'observation', 'material'}}
        original['phase'] = 'reserved'
        completion = observation.get('completion', {})
        browser = candidates.store.get(rid, key + '/browser')
        if browser and browser.get('kind') == 'shared_browser_cache':
            from .candidate_generator_browser import validate_cache_transition
            material = validate_cache_transition(candidates, rid, key, record, browser)
        else:
            material = node_material(candidates, ref, directory, completion.get('node_installation', {}))
        if (record.get('observation') != observation or observation.get('input') != digest(original)
                or completion.get('status') != 'cleaned' or completion.get('returncode') != 0
                or Path(completion.get('identity', '')).parent != candidates.store.root / 'processes'
                or completion.get('node_installation') != material['record']
                or material != record.get('material')):
            raise StateConflict('Completed generator installation lost its producer or material receipt')
    return expected


def require_execution(candidates, ref, data):
    from .candidate_generator_checks import require_binding as checks_binding
    if checks_binding(candidates, ref, data):
        return
    from .candidate_generator_completion import require_binding as metadata_binding
    if metadata_binding(candidates, ref, data):
        return
    from .candidate_browser_commands import require_binding
    if require_binding(candidates, ref, data):
        return
    key = data['generator_recheck']
    record = candidates.store.get(ref.run, key + '/node-ci', {})
    if (_scope.get() != (str(candidates.store.root), ref.run, key)
            or record.get('phase') not in {'reserved', 'launch_reserved'}
            or data != record.get('candidate_authorized')):
        raise StateConflict('Generator node installation has no current exact execution episode')


def before_command(store, argv, work, binding):
    from .candidate_generator_recheck import require
    key = binding.candidate and store.get(binding.candidate.run, 'workspace-candidate/' + binding.candidate.id, {}).get('generator_recheck')
    if _scope.get() != (str(store.root), binding.candidate.run, key):
        return False
    rid = binding.candidate.run
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        record = store.checkpoint_get_db(db, rid, key + '/node-ci')
        if (record['phase'] != 'reserved' or record['argv'] != list(argv) or record['cwd'] != str(work)
                or record['execution'] != binding.model_dump() or generation_outputs()):
            raise StateConflict('Generator environment permits only its one reserved npm-ci command')
        store._put(db, rid, key + '/node-ci', {**record, 'phase': 'launch_reserved'})
    return True


async def install(engine, rid, key):
    from .candidate_generator_recheck import require
    from .config import ConfigStore
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        existing = store.checkpoint_get_db(db, rid, key + '/node-ci')
        if existing:
            if existing['phase'] == 'completed':
                return existing
            if existing['phase'] == 'launch_reserved' and store.checkpoint_get_db(db, rid, key + '/node-ci-observation'):
                resume = True
            else:
                raise StateConflict('Generator npm-ci outcome is unfinished or failed; do not repeat installation')
        else:
            resume = False
        if resume:
            # Finish below, outside this transaction, from the exact producer receipt.
            protection = None
        else:
            protection = store.checkpoint_get_db(db, rid, key + '/protection', {})
        if resume:
            pass
        elif protection.get('phase') != 'approved':
            raise StateConflict('Generator npm-ci needs its independent approved protection receipt')
        command = store.checkpoint_get_db(db, rid, key + '/command')
        ref = CandidateRef.model_validate(command['candidate'])
        before = candidates.record(ref)
    if resume:
        return finish_installation(engine, rid, key)
    directory = Path(next(iter(value['output_preimages']))).parent.as_posix()
    work = Path(ref.source) if directory == '.' else Path(ref.source) / directory
    environment = runtime(command)
    record = {'version': 1, 'phase': 'reserved', 'candidate': ref.model_dump(), 'input': before,
        'environment': command['environment'], 'directory': directory, 'cwd': str(work),
        'argv': [str(environment.prefix / 'bin/npm'), 'ci'],
        'config': digest(ConfigStore(store.root.parent).load().model_dump(mode='json'))}
    def authorize(current, postimage, receipt):
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if (current != ref or candidates.record(ref) != before or receipt != protection['receipt']
                    or store.checkpoint_get_db(db, rid, key + '/node-ci') is not None
                    or postimage != {**before, 'status': 'EXECUTION_AUTHORIZED', 'execution_gate': receipt}):
                raise StateConflict('Generator installation authorization changed before reservation')
            record['candidate_authorized'] = postimage
            store._put(db, rid, key + '/node-ci', record)
            store._put(db, rid, candidates._key(ref.id), postimage)
    candidates.authorize_execution(ref, publication=authorize)
    token = _scope.set((str(store.root), rid, key))
    completion = {}
    try:
        binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if store.checkpoint_get_db(db, rid, key + '/node-ci') != record:
                raise StateConflict('Generator node installation reservation changed')
            record = {**record, 'execution': binding.model_dump()}
            store._put(db, rid, key + '/node-ci', record)
        try:
            await engine.environments.install_candidate_node(binding, environment, directory, completion=completion, prepare_browsers=False)
        except BaseException as exc:
            if completion.get('status') == 'cleaned':
                retain_observation(store, rid, key, record, completion, {
                    'type': type(exc).__name__, 'code': getattr(exc, 'code', ''),
                    'evidence': getattr(exc, 'evidence', {})})
            raise
        retain_observation(store, rid, key, record, completion)
        return finish_installation(engine, rid, key)
    finally:
        _scope.reset(token)


def retain_observation(store, rid, key, record, completion, failure=None):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, rid, key + '/node-ci') != {**record, 'phase': 'launch_reserved'}
                or store.checkpoint_get_db(db, rid, key + '/node-ci-observation') is not None):
            raise StateConflict('Generator npm-ci observation producer changed; retain command logs')
        store._put(db, rid, key + '/node-ci-observation', {
            'version': 1, 'input': digest(record), 'completion': completion, 'failure': failure})


def finish_installation(engine, rid, key):
    from .candidate_generator_recheck import require
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        record = store.checkpoint_get_db(db, rid, key + '/node-ci')
        observation = store.checkpoint_get_db(db, rid, key + '/node-ci-observation', {})
        completion = observation.get('completion', {})
        expected = {**record, 'phase': 'reserved'}
        if (record['phase'] != 'launch_reserved' or observation.get('input') != digest(expected)
                or completion.get('status') != 'cleaned' or completion.get('returncode') != 0
                or Path(completion.get('identity', '')).parent != store.root / 'processes'
                or not completion.get('node_installation')):
            raise StateConflict('Generator node installation has no exact completed producer/cleanup receipt')
        ref = CandidateRef.model_validate(record['candidate'])
        material = node_material(candidates, ref, record['directory'], completion['node_installation'])
        if completion['node_installation'] != material['record']:
            raise StateConflict('Generator node material changed after the actual installation producer')
        complete = {**record, 'phase': 'completed', 'observation': observation, 'material': material}
        store._put(db, rid, key + '/node-ci', complete)
    return complete
