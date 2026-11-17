"""One fixed, managed metadata query of an already verified ready prefix.

This records an observation. It neither completes preparation nor releases the
failed candidate's execution, authoring or acceptance gates.
"""
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

from .candidate_environment_prerequisite import (
    ReadinessFrame,
    _ready_check,
    _registered,
    finish_ready,
)
from .candidate_workspace import execution_scope
from .environment_evidence import PYTHON_METADATA
from .errors import AA2Error
from .faults import StateConflict
from .safe_files import directory_fd
from .util import digest, scrub_text


def directory_identity(path):
    import os
    with directory_fd(path) as fd:
        info = os.fstat(fd)
    return [info.st_dev, info.st_ino, info.st_mode]


class MetadataFrame(ReadinessFrame):
    mode = 'metadata'

    def __init__(self, engine, ref):
        self.ready = finish_ready(engine, ref)
        super().__init__(engine, ref)
        if self.ready['platform'] != self.platform:
            raise StateConflict('Metadata query changed its original readiness platform')
        self.value = None
        self.published = False

    def guard(self, db=None):
        owned = db is None
        with (self.engine.store.connect() if owned else nullcontext(db)) as db:
            if owned:
                db.execute('BEGIN')
            self.environment = _ready_check(self, self.ready, db=db)
            store = self.engine.store
            pointer = self.engine.artifacts.reference(self.ready, 'candidate_environment_ready_lookup')
            if (store.checkpoint_get_db(db, self.ref.run, self.key + '/ready-input') != self.ready
                    or store.checkpoint_get_db(db, self.ref.run, self.key + '/ready-choice') != {
                        'version': 1, 'input': digest(self.ready), 'output': pointer}
                    or store.checkpoint_get_db(db, self.ref.run, self.key + '/ready') != pointer
                    or not _registered(self.engine, db, self.ref.run, pointer, self.ready)):
                raise StateConflict('Metadata query lost its exact original readiness receipt')
            if (self.value is not None and store.checkpoint_get_db(db, self.ref.run, self.key + '/metadata-input')
                    != (self.value if self.published else None)):
                raise StateConflict('Metadata query lost its fixed command input')

    def command(self, manager, argv, workspace, env, writes, reads, options):
        self.guard()
        value = self.value
        if (value is None or manager is not self.engine.environments
                or list(argv) != value['argv'] or str(workspace) != self.ref.source
                or digest(env) != value['environment']
                or [str(p) for p in writes] != [value['scratch']]
                or [str(p) for p in reads] != [str(self.environment.prefix)]
                or options != {'timeout': 60, 'machine': True, 'conda_manifest': False,
                               'npm_resolution': False, 'cache_writes': []}
                or directory_identity(Path(value['scratch'])) != value['scratch_identity']):
            raise StateConflict('Metadata scope cannot borrow another command or write target')
        return MetadataLaunch(self, deepcopy(env))


class MetadataLaunch:
    def __init__(self, frame, env):
        self.frame, self.env, self.claimed = frame, env, None

    def claim(self, command, cwd, child_env, process_record):
        frame, value = self.frame, self.frame.value
        sandbox = frame.engine.environments.sandbox
        expected = sandbox.command(value['argv'], Path(frame.ref.source), [Path(value['scratch'])],
                                   [frame.environment.prefix])
        if (self.claimed is not None or command != expected or str(cwd) != frame.ref.source
                or child_env != {**self.env, 'GIT_OPTIONAL_LOCKS': '0'}
                or Path(process_record).parent != frame.engine.store.root / 'processes'
                or directory_identity(Path(value['scratch'])) != value['scratch_identity']):
            raise StateConflict('Metadata managed launch differs from its fixed command')
        launch = {'version': 1, 'input': digest(value), 'command': digest(command),
                  'environment': digest(child_env), 'process_record': str(process_record)}
        with frame.engine.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            frame.guard(db)
            if any(frame.engine.store.checkpoint_get_db(db, frame.ref.run, frame.key + '/' + name) is not None
                   for name in ('metadata-input', 'metadata-launch', 'metadata-observation', 'metadata')):
                raise StateConflict('Metadata command already crossed its unique launch boundary; do not repeat')
            frame.engine.store._put(db, frame.ref.run, frame.key + '/metadata-input', value)
            frame.engine.store._put(db, frame.ref.run, frame.key + '/metadata-launch', launch)
        frame.published = True
        self.claimed = launch

    def observe(self, process, stdout, stderr, secrets):
        frame = self.frame
        if (self.claimed is None or str(process.record) != self.claimed['process_record']
                or not process.cleanup_confirmed or stdout is None or stderr is None
                or type(process.returncode) is not int):
            raise StateConflict('Metadata command result or cleanup is unknown; do not repeat')
        def stream(raw):
            text = raw.decode('utf-8', errors='replace')
            public = scrub_text(text, secrets)
            return {'text': public, 'hash': digest(raw), 'bytes': len(raw),
                    'redacted': public != text, 'encoding': 'utf-8-replace'}
        observation = {'version': 1, 'input': digest(frame.value), 'launch': self.claimed,
                       'stdout': stream(stdout), 'stderr': stream(stderr),
                       'exit_code': process.returncode, 'cleanup_confirmed': True}
        # Persist the actual completed result before parsing or testing current
        # authority. A later drift must not erase known command/cleanup evidence.
        with frame.engine.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if (frame.engine.store.checkpoint_get_db(db, frame.ref.run, frame.key + '/metadata-input') != frame.value
                    or frame.engine.store.checkpoint_get_db(db, frame.ref.run, frame.key + '/metadata-launch') != self.claimed
                    or frame.engine.store.checkpoint_get_db(db, frame.ref.run, frame.key + '/metadata-observation') is not None):
                raise StateConflict('Metadata result lost its original launch producer')
            frame.engine.store._put(db, frame.ref.run, frame.key + '/metadata-observation', observation)


def finish(frame):
    store, artifacts, ref, key = frame.engine.store, frame.engine.artifacts, frame.ref, frame.key
    with store.connect() as db:
        db.execute('BEGIN')
        frame.guard(db)
        launch = store.checkpoint_get_db(db, ref.run, key + '/metadata-launch')
        observation = store.checkpoint_get_db(db, ref.run, key + '/metadata-observation')
        if (not launch or not observation or launch.get('input') != digest(frame.value)
                or observation.get('input') != digest(frame.value) or observation.get('launch') != launch
                or not observation.get('cleanup_confirmed') or type(observation.get('exit_code')) is not int):
            raise StateConflict('Metadata launch has no complete original result; do not repeat')
        frame.engine.environments.sandbox.confirm_record(launch['process_record'])
        expected = artifacts.reference(observation, 'candidate_environment_metadata')
        pointer = store.checkpoint_get_db(db, ref.run, key + '/metadata')
        registered = _registered(frame.engine, db, ref.run, expected, observation)
        if pointer is not None:
            if pointer != expected or not registered:
                raise StateConflict('Completed metadata lost its exact observation artifact')
            return observation
    if not registered and artifacts.put(observation, 'candidate_environment_metadata') != expected:
        raise StateConflict('Metadata observation changed during record production')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        frame.guard(db)
        if (store.checkpoint_get_db(db, ref.run, key + '/metadata-launch') != launch
                or store.checkpoint_get_db(db, ref.run, key + '/metadata-observation') != observation
                or store.checkpoint_get_db(db, ref.run, key + '/metadata') is not None
                or not _registered(frame.engine, db, ref.run, expected, observation)):
            raise StateConflict('Metadata observation changed before publication')
        store._put(db, ref.run, key + '/metadata', expected)
    return observation


async def probe(engine, ref):
    """Observe one fixed query; no resolution, completion or candidate mutation."""
    frame = MetadataFrame(engine, ref)
    with frame.active():
        frame.value = engine.store.get(ref.run, frame.key + '/metadata-input')
        if frame.value is not None:
            frame.published = True
            if (frame.value.get('ready') != frame.ready or frame.value.get('candidate') != ref.model_dump()
                    or frame.value.get('argv') != [str(frame.environment.prefix / 'bin/python'), '-I', '-c', PYTHON_METADATA]):
                raise StateConflict('Metadata input differs from its original fixed ready interpreter')
            return finish(frame)
        with engine.environments.resources.temporary('environment-evidence') as scratch:
            env = frame.environment.variables(scratch)
            frame.value = {'version': 1, 'candidate': ref.model_dump(), 'ready': frame.ready,
                           'argv': [str(frame.environment.prefix / 'bin/python'), '-I', '-c', PYTHON_METADATA],
                           'scratch': str(scratch), 'scratch_identity': directory_identity(scratch),
                           'environment': digest(env)}
            # Preparation is repeatable until the existing managed launcher
            # atomically publishes this input and its one launch claim.
            with execution_scope(frame.binding, engine.authoring.candidates):
                await engine.environments._command(frame.value['argv'], Path(ref.source), env, [scratch],
                                                   [frame.environment.prefix], timeout=60, machine=True)
        return finish(frame)


def resolution_facts(frame, observation):
    from .environment_evidence import resolution_document
    try:
        raw = observation['stdout']
        if (observation['exit_code'] != 0 or not observation['cleanup_confirmed'] or raw['redacted']
                or raw['bytes'] != len(raw['text'].encode()) or raw['hash'] != digest(raw['text'])):
            raise StateConflict('Resolution needs the exact successful UTF-8 metadata result')
        return resolution_document(frame.engine.environments, Path(frame.ref.source), frame.environment, raw['text'])
    except (AA2Error, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Original metadata or installed resolution evidence is unavailable; do not query again') from exc


def require_resolution(frame, db, value):
    """Consume the original command and reconstruct its facts without execution."""
    frame.guard(db)
    store, rid, key = frame.engine.store, frame.ref.run, frame.key
    if (value.get('version') != 1 or value.get('candidate') != frame.ref.model_dump()
            or value.get('ready') != frame.ready or set(value.get('metadata', {})) != {
                'metadata-input', 'metadata-launch', 'metadata-observation', 'metadata'}):
        raise StateConflict('Resolution lost its original ready candidate')
    for name, expected in value['metadata'].items():
        if store.checkpoint_get_db(db, rid, key + '/' + name) != expected:
            raise StateConflict('Resolution lost its exact metadata producer')
    observation = value['metadata']['metadata-observation']
    if (observation.get('input') != digest(frame.value)
            or observation.get('launch') != value['metadata']['metadata-launch']
            or observation.get('exit_code') != 0 or not observation.get('cleanup_confirmed')
            or observation['stdout']['redacted']
            or not _registered(frame.engine, db, rid, value['metadata']['metadata'], observation)):
        raise StateConflict('Resolution needs the original successful complete metadata observation')
    document = resolution_facts(frame, observation)
    if document != value['document']:
        raise StateConflict('Resolution changed from its original metadata, installation or locks')
    return frame.engine.artifacts.reference(document, 'environment_resolution')


async def resolve(engine, ref):
    """Publish normal resolution facts from the known query, never query again."""
    observation = await probe(engine, ref)
    frame = MetadataFrame(engine, ref)
    frame.value = engine.store.get(ref.run, frame.key + '/metadata-input')
    frame.published = True
    store, key = engine.store, frame.key
    with frame.active():
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            frame.guard(db)
            value = store.checkpoint_get_db(db, ref.run, key + '/resolution-input')
            if value is None:
                if observation['exit_code'] != 0 or observation['stdout']['redacted']:
                    raise StateConflict('Unsuccessful or redacted metadata cannot complete resolution')
                value = {'version': 1, 'candidate': ref.model_dump(), 'ready': frame.ready,
                    'metadata': {name: store.checkpoint_get_db(db, ref.run, key + '/' + name)
                        for name in ('metadata-input', 'metadata-launch', 'metadata-observation', 'metadata')},
                    'document': resolution_facts(frame, observation)}
                if value['metadata']['metadata-observation'] != observation:
                    raise StateConflict('Resolution replaced the verified original query')
                require_resolution(frame, db, value)
                if store.checkpoint_get_db(db, ref.run, key + '/resolution') is not None:
                    raise StateConflict('Resolution consumer lost its immutable input')
                store._put(db, ref.run, key + '/resolution-input', value)
            expected = require_resolution(frame, db, value)
            pointer = store.checkpoint_get_db(db, ref.run, key + '/resolution')
            registered = _registered(engine, db, ref.run, expected, value['document'])
            if pointer is not None:
                if pointer != expected or not registered:
                    raise StateConflict('Completed resolution lost its original artifact')
                return pointer
        if not registered and engine.artifacts.put(value['document'], 'environment_resolution') != expected:
            raise StateConflict('Resolution changed during fixed record production')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if (store.checkpoint_get_db(db, ref.run, key + '/resolution-input') != value
                    or store.checkpoint_get_db(db, ref.run, key + '/resolution') is not None
                    or require_resolution(frame, db, value) != expected
                    or not _registered(engine, db, ref.run, expected, value['document'])):
                raise StateConflict('Resolution producer changed before publication')
            store._put(db, ref.run, key + '/resolution', expected)
        return expected


def completion_value(frame, db):
    store, rid, key = frame.engine.store, frame.ref.run, frame.key
    resolution = store.checkpoint_get_db(db, rid, key + '/resolution')
    inputs = store.checkpoint_get_db(db, rid, key + '/resolution-input')
    if not inputs or require_resolution(frame, db, inputs) != resolution:
        raise StateConflict('Preparation completion lost its exact resolution producer')
    if not _registered(frame.engine, db, rid, resolution, inputs['document']):
        raise StateConflict('Preparation completion lost its actual resolution artifact')
    failure = store.checkpoint_get_db(db, rid, key + '/input')
    marker = {'key': key, 'input': digest(failure)}
    raw = frame.ready['observation']['environment']
    after = {'version': 1, 'status': 'completed', 'final_seal': frame.ref.seal,
             'plan_hash': failure['input']['environment']['plan_hash'],
             'environment': {**raw, 'resolution': resolution}}
    return {'version': 1, 'candidate': frame.ref.model_dump(), 'failure': digest(failure),
            'before': {**failure['input']['environment'], 'status': 'failed', 'prerequisite': marker},
            'resolution_input': inputs, 'resolution': resolution, 'after': after}


def completed_environment(candidates, db, ref, failure):
    """Read the exact controlled environment postimage; never release a gate."""
    from .environment import EnvironmentManager
    store, key = candidates.store, 'candidate-environment-prerequisite/' + ref.id
    value = store.checkpoint_get_db(db, ref.run, key + '/completion-input')
    pointer = store.checkpoint_get_db(db, ref.run, key + '/completion')
    if pointer is None:
        return None
    try:
        inputs = value['resolution_input']
        raw = inputs['ready']['observation']['environment']
        resolution = inputs['metadata']['metadata-observation']
        expected = {'version': 1, 'status': 'completed', 'final_seal': ref.seal,
            'plan_hash': failure['input']['environment']['plan_hash'],
            'environment': {**raw, 'resolution': value['resolution']}}
        if (value != {'version': 1, 'candidate': ref.model_dump(), 'failure': digest(failure),
                    'before': {**failure['input']['environment'], 'status': 'failed',
                        'prerequisite': {'key': key, 'input': digest(failure)}},
                    'resolution_input': inputs, 'resolution': value['resolution'], 'after': expected}
                or inputs['candidate'] != ref.model_dump()
                or candidates.artifacts.reference(value, 'candidate_environment_revalidated') != pointer
                or candidates.artifacts.json(pointer) != value
                or candidates.artifacts.json(value['resolution']) != inputs['document']
                or store.checkpoint_get_db(db, ref.run, key + '/resolution-input') != inputs
                or store.checkpoint_get_db(db, ref.run, key + '/resolution') != value['resolution']
                or any(store.checkpoint_get_db(db, ref.run, key + '/' + name) != body
                    for name, body in inputs['metadata'].items())
                or candidates.artifacts.json(inputs['metadata']['metadata']) != resolution
                or directory_identity(Path(raw['prefix'])) != inputs['ready']['observation']['directory_identity']
                or not EnvironmentManager.valid(Path(raw['prefix']), raw['fingerprint'])):
            raise StateConflict('Completed preparation lost its immutable controlled postimage')
        return expected
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Completed preparation evidence is missing or corrupt') from exc


async def complete(engine, ref):
    """Publish the normal environment envelope; retain the failed-source gates."""
    await resolve(engine, ref)
    frame = MetadataFrame(engine, ref)
    frame.value = engine.store.get(ref.run, frame.key + '/metadata-input')
    frame.published = True
    store, key = engine.store, frame.key
    with frame.active():
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            value = completion_value(frame, db)
            saved = store.checkpoint_get_db(db, ref.run, key + '/completion-input')
            if saved is None:
                store._put(db, ref.run, key + '/completion-input', value)
            elif saved != value:
                raise StateConflict('Preparation completion changed its original publication input')
            expected = engine.artifacts.reference(value, 'candidate_environment_revalidated')
            pointer = store.checkpoint_get_db(db, ref.run, key + '/completion')
            registered = _registered(engine, db, ref.run, expected, value)
            if pointer is not None:
                if (pointer != expected or not registered
                        or completed_environment(engine.authoring.candidates, db, ref,
                            store.checkpoint_get_db(db, ref.run, key + '/input')) != value['after']):
                    raise StateConflict('Completed preparation lost its original publication')
                return value['after']
        if not registered and engine.artifacts.put(value, 'candidate_environment_revalidated') != expected:
            raise StateConflict('Preparation completion changed its fixed artifact')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            frame.guard(db)
            if (store.checkpoint_get_db(db, ref.run, key + '/completion-input') != value
                    or store.checkpoint_get_db(db, ref.run, key + '/completion') is not None
                    or store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != value['before']
                    or completion_value(frame, db) != value
                    or not _registered(engine, db, ref.run, expected, value)):
                raise StateConflict('Preparation completion changed before its normal consumer transaction')
            store._put(db, ref.run, key + '/completion', expected)
            store._put(db, ref.run, 'candidate-environment/' + ref.id, value['after'])
        return value['after']
