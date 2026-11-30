"""Finite native browser commands, each with its own launch/result reservation."""
from contextvars import ContextVar
from pathlib import Path

from .candidate_workspace import CandidateRef, execution_scope, generation_outputs
from .faults import StateConflict
from .util import digest, scrub_text

_scope = ContextVar('candidate_browser_command', default=None)


def require_binding(candidates, ref, data):
    selected = _scope.get()
    if not selected or selected[:2] != (str(candidates.store.root), ref.run):
        return False
    key, command_key = selected[2:4]
    node = candidates.store.get(ref.run, key + '/node-ci', {})
    command = candidates.store.get(ref.run, command_key, {})
    if (data.get('generator_recheck') != key or data != node.get('candidate_authorized')
            or command.get('phase') not in {'reserved', 'launch_reserved', 'completed'}
            or command.get('input', {}).get('candidate') != ref.model_dump()):
        raise StateConflict('Browser command lost its exact candidate execution scope')
    return True


def before_command(store, argv, work, binding, env):
    selected = _scope.get()
    if not selected or selected[:2] != (str(store.root), binding.candidate.run):
        return False
    from .candidate_generator_recheck import require
    _, rid, key, command_key, producer_hash = selected
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        command = store.checkpoint_get_db(db, rid, command_key)
        from .browser_sources import download_configuration
        require_directories(command)
        require_dependencies(store, db, rid, command)
        if 'output_preimage' in command:
            from .shared_cache import manifest_tree
            if manifest_tree(Path(command['install'])) != command['output_preimage']:
                raise StateConflict('Browser command output/input material changed before native launch')
        if (producer_hash != digest(command) or command.get('phase') != 'reserved' or command['input']['argv'] != list(argv)
                or command['input']['cwd'] != str(work) or command.get('execution') != binding.model_dump()
                or generation_outputs() or digest(download_configuration(env)) != command['input']['spec']['download_configuration_hash']
                or env.get('PLAYWRIGHT_BROWSERS_PATH') != command['install'] or env.get('TMPDIR') != command['scratch']):
            raise StateConflict('Browser command is not this exact reserved dry-run')
        store._put(db, rid, command_key, {**command, 'phase': 'launch_reserved'})
    return True


def require_dependencies(store, db, rid, command):
    for name, expected in command.get('dependencies', {}).items():
        if store.checkpoint_get_db(db, rid, name) != expected:
            raise StateConflict('Browser command dependency or independent producer changed')



def require_directories(command):
    import os
    import stat

    from .candidate_generator_browser import directory_identity
    from .safe_files import directory_fd
    scratch, install = Path(command['scratch']), Path(command['install'])
    if install != scratch / 'browser':
        raise StateConflict('Browser output path changed its reserved parent')
    with directory_fd(scratch) as root, directory_fd(install) as target:
        def identity(fd):
            info = os.fstat(fd)
            return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        if (identity(root) != command['scratch_identity'] or identity(target) != command['install_identity']
                or directory_identity(scratch) != identity(root) or directory_identity(install) != identity(target)):
            raise StateConflict('Browser scratch/install directory identities changed')


def finish_dry_run(engine, rid, key, command_key, inputs):
    from .browser_cache import expected_directories
    from .browser_sources import official_plan
    from .candidate_generator_environment import runtime
    from .candidate_generator_recheck import require
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        node = store.checkpoint_get_db(db, rid, key + '/node-ci')
        saved = store.checkpoint_get_db(db, rid, command_key)
        observation = store.checkpoint_get_db(db, rid, command_key + '/observation', {})
        producer = {name: item for name, item in saved.items() if name != 'result'}
        producer['phase'] = 'reserved'
        if (saved['input'] != inputs or saved['phase'] not in {'launch_reserved', 'completed'}
                or observation.get('input') != digest(producer)):
            raise StateConflict('Browser dry-run lost its original launch/observation producer')
        require_directories(saved)
        ref = CandidateRef.model_validate(inputs['candidate'])
        token = _scope.set((str(store.root), rid, key, command_key, digest(producer)))
        try:
            expected_execution = candidates.execution_binding(ref, [], environment=runtime(node).execution_binding()).model_dump()
        finally:
            _scope.reset(token)
        cleanup = observation.get('cleanup', {})
        if (saved.get('execution') != expected_execution or cleanup.get('status') != 'cleaned'
                or cleanup.get('returncode') != 0 or Path(cleanup.get('identity', '')).parent != store.root / 'processes'):
            raise StateConflict('Browser dry-run execution or cleanup differs from its exact source/material binding')
        raw = engine.artifacts.read(observation['stdout'])
        result = {'cleanup': cleanup, 'stdout': observation['stdout'], 'raw_stdout_hash': observation['raw_stdout_hash'],
                  'redacted': observation['redacted'], 'expected': expected_directories(raw, Path(saved['install'])),
                  'official_plan': official_plan(raw, Path(saved['install']))}
        if saved['phase'] == 'completed':
            if saved.get('result') != result:
                raise StateConflict('Completed browser dry-run result changed')
            return saved
        completed = {**saved, 'phase': 'completed', 'result': result}
        store._put(db, rid, command_key, completed)
        return completed


async def dry_run(engine, rid, key):
    from .browser_cache import driver_identity
    from .candidate_generator_browser import cache_layout, directory_identity
    from .candidate_generator_environment import runtime
    from .candidate_generator_recheck import require
    store, candidates = engine.store, engine.authoring.candidates
    command_key = key + '/browser-dry-run'
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        node = store.checkpoint_get_db(db, rid, key + '/node-ci', {})
        if node.get('phase') != 'completed' or not engine.environments.shared.enabled:
            raise StateConflict('Browser dry-run needs completed CI and the configured shared-cache protocol')
        ref = CandidateRef.model_validate(node['candidate'])
        modules, work, alias = cache_layout(candidates, ref, node)
        environment = runtime(node)
        families = engine.config.load().environment.playwright_browsers
        cli, package = modules / 'playwright/cli.js', modules / 'playwright-core'
        if not cli.is_file() or not (environment.prefix / 'bin/node').is_file():
            raise StateConflict('Browser dry-run requires the installed exact CLI and Node runtime')
        spec = driver_identity(package, families, environment.variables(store.root / 'tmp/browser-cache-inspection'))
        inputs = {'candidate': ref.model_dump(), 'ci_receipt': digest(node), 'config': node['config'],
                  'spec': spec, 'argv': [str(environment.prefix / 'bin/node'), str(cli), 'install', '--dry-run', *families],
                  'cwd': str(work)}
        saved = store.checkpoint_get_db(db, rid, command_key)
        if saved is not None:
            if saved.get('input') != inputs:
                raise StateConflict('Browser dry-run cannot refresh its frozen native inputs')
            if saved.get('phase') == 'reserved' or not store.checkpoint_get_db(db, rid, command_key + '/observation'):
                raise StateConflict('Browser dry-run outcome is unknown; do not repeat the command')
    if saved is not None:
        return finish_dry_run(engine, rid, key, command_key, inputs)
    with engine.resources.temporary('candidate-browser-install') as scratch:
        install = scratch / 'browser'
        install.mkdir()
        hold = engine.resources.hold(scratch, 'candidate finite browser preparation ' + key, rid)
        saved = {'version': 1, 'phase': 'reserved', 'input': inputs, 'scratch': str(scratch),
                 'scratch_identity': directory_identity(scratch), 'install': str(install),
                 'install_identity': directory_identity(install), 'hold': hold}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if store.checkpoint_get_db(db, rid, command_key) is not None:
                raise StateConflict('Browser dry-run already has a reservation')
            store._put(db, rid, command_key, saved)
        token = _scope.set((str(store.root), rid, key, command_key, None))
        completion = {}
        try:
            binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
                if store.checkpoint_get_db(db, rid, command_key) != saved:
                    raise StateConflict('Browser dry-run reservation changed before its execution binding')
                saved = {**saved, 'execution': binding.model_dump()}
                store._put(db, rid, command_key, saved)
            _scope.set((str(store.root), rid, key, command_key, digest(saved)))
            variables = {**environment.variables(scratch), 'PLAYWRIGHT_BROWSERS_PATH': str(install)}
            with execution_scope(binding, candidates):
                output = await engine.environments._command(inputs['argv'], work, variables, [scratch],
                    [environment.prefix, package], timeout=60, machine=True, completion=completion)
            # Preserve the actual returned observation before parsing or any
            # source/authority publication CAS. Redaction never becomes a claim
            # that the diagnostic artifact equals the original native bytes.
            safe = scrub_text(output)
            observation = {'input': digest(saved), 'cleanup': completion,
                'stdout': engine.artifacts.put(safe, 'dependency_log'),
                'raw_stdout_hash': digest(output.encode()), 'redacted': safe != output}
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if (store.checkpoint_get_db(db, rid, command_key) != {**saved, 'phase': 'launch_reserved'}
                        or store.checkpoint_get_db(db, rid, command_key + '/observation') is not None):
                    raise StateConflict('Browser dry-run observation producer changed; retain native logs')
                store._put(db, rid, command_key + '/observation', observation)
            return finish_dry_run(engine, rid, key, command_key, inputs)
        finally:
            _scope.reset(token)


def verified_dry_dependency(store, db, rid, key, dry):
    producer = {name: item for name, item in dry.items() if name != 'result'}
    producer['phase'] = 'reserved'
    expected = {'input': digest(producer), **{name: dry['result'][name]
        for name in ('cleanup', 'stdout', 'raw_stdout_hash', 'redacted')}}
    if (dry.get('phase') != 'completed' or store.checkpoint_get_db(db, rid, key + '/browser-dry-run') != dry
            or store.checkpoint_get_db(db, rid, key + '/browser-dry-run/observation') != expected):
        raise StateConflict('Browser reservation lost the already verified dry-run/observation pair')
    return expected


def canonical_install_result(store, db, rid, command_key, observation):
    raw = observation['material']
    canonical = [row for row in raw if row[0] != '.links' and not row[0].startswith('.links/')]
    normalization = {'version': 1, 'observation': digest(observation), 'before': raw, 'after': canonical}
    if store.checkpoint_get_db(db, rid, command_key + '/normalization') != normalization:
        raise StateConflict('Completed browser install lost its exact normalization producer')
    return {'observation': observation, 'manifest': canonical, 'probe': 'pending'}


async def install_browser(engine, rid, key):
    """One exact installation, consuming its completed dry-run and retained root."""
    from .browser_cache import validate_installation
    from .browser_proxy import browser_install, browser_install_timeout
    from .candidate_generator_environment import runtime
    from .candidate_generator_recheck import require
    from .shared_cache import manifest_tree
    dry = await dry_run(engine, rid, key)
    store, candidates = engine.store, engine.authoring.candidates
    command_key = key + '/browser-install'
    command = dry['input']['argv'][:2]
    families = dry['input']['argv'][4:]
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        dry_observation = verified_dry_dependency(store, db, rid, key, dry)
        environment = runtime(store.checkpoint_get_db(db, rid, key + '/node-ci'))
        variables = {**environment.variables(Path(dry['scratch'])), 'PLAYWRIGHT_BROWSERS_PATH': dry['install']}
        config = engine.config.load()
        argv, variables, proxy_secrets = browser_install(config, command, families, variables)
        inputs = {**dry['input'], 'dry_run': digest(dry), 'argv': argv}
        saved = store.checkpoint_get_db(db, rid, command_key)
        if saved is not None:
            if saved.get('input') != inputs:
                raise StateConflict('Browser install cannot replace its original dry-run inputs')
            if not store.checkpoint_get_db(db, rid, command_key + '/observation'):
                raise StateConflict('Browser install outcome is unknown; do not repeat installation')
        else:
            require_directories(dry)
            if manifest_tree(Path(dry['install'])):
                raise StateConflict('Browser install output is not its original empty dry-run directory')
            saved = {name: dry[name] for name in ('scratch', 'scratch_identity', 'install', 'install_identity', 'hold', 'execution')}
            saved.update(version=1, phase='reserved', input=inputs, output_preimage=[],
                dependencies={key + '/browser-dry-run': dry, key + '/browser-dry-run/observation':
                              dry_observation})
            store._put(db, rid, command_key, saved)
    if not store.get(rid, command_key + '/observation'):
        ref = CandidateRef.model_validate(inputs['candidate'])
        scratch, install = Path(saved['scratch']), Path(saved['install'])
        token = _scope.set((str(store.root), rid, key, command_key, digest(saved)))
        completion = {}
        try:
            binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
            if binding.model_dump() != saved['execution']:
                raise StateConflict('Browser install execution binding changed before dispatch')
            with execution_scope(binding, candidates):
                output = await engine.environments._command(inputs['argv'], Path(inputs['cwd']), variables,
                    [scratch], [environment.prefix, Path(command[1]).parent.parent / 'playwright-core'],
                    timeout=browser_install_timeout(config, families), machine=True, completion=completion,
                    log_secrets=proxy_secrets)
            safe = scrub_text(output, proxy_secrets)
            observation = {'input': digest(saved), 'cleanup': completion,
                'stdout': engine.artifacts.put(safe, 'dependency_log'),
                'raw_stdout_hash': digest(output.encode()), 'redacted': safe != output,
                'material': manifest_tree(install)}
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if (store.checkpoint_get_db(db, rid, command_key) != {**saved, 'phase': 'launch_reserved'}
                        or store.checkpoint_get_db(db, rid, command_key + '/observation') is not None):
                    raise StateConflict('Browser install observation producer changed')
                store._put(db, rid, command_key + '/observation', observation)
        finally:
            _scope.reset(token)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        current = store.checkpoint_get_db(db, rid, command_key)
        observation = store.checkpoint_get_db(db, rid, command_key + '/observation')
        producer = {name: item for name, item in current.items() if name != 'result'}
        producer['phase'] = 'reserved'
        cleanup = observation['cleanup']
        require_dependencies(store, db, rid, current)
        if (current['phase'] not in {'launch_reserved', 'completed'} or current['input'] != inputs or current['execution'] != dry['execution']
                or observation['input'] != digest(producer) or cleanup.get('status') != 'cleaned'
                or cleanup.get('returncode') != 0 or Path(cleanup.get('identity', '')).parent != store.root / 'processes'):
            raise StateConflict('Browser install lost its exact execution and completed cleanup')
        require_directories(current)
        if current['phase'] == 'completed':
            expected_result = canonical_install_result(store, db, rid, command_key, observation)
            if current.get('result') != expected_result or expected_result['manifest'] != manifest_tree(Path(current['install'])):
                raise StateConflict('Completed browser install material or observation changed')
            return current
        raw_manifest = observation['material']
        canonical = [row for row in raw_manifest if row[0] != '.links' and not row[0].startswith('.links/')]
        normalization = {'version': 1, 'observation': digest(observation), 'before': raw_manifest, 'after': canonical}
        prior = store.checkpoint_get_db(db, rid, command_key + '/normalization')
        actual = manifest_tree(Path(current['install']))
        if prior is None:
            if actual != raw_manifest:
                raise StateConflict('Browser installation changed after its actual producer snapshot')
            store._put(db, rid, command_key + '/normalization', normalization)
        elif prior != normalization or actual not in (raw_manifest, canonical):
            raise StateConflict('Browser normalization lost its exact retained before/after images')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        require_dependencies(store, db, rid, current)
        if (store.checkpoint_get_db(db, rid, command_key) != current
                or store.checkpoint_get_db(db, rid, command_key + '/observation') != observation
                or store.checkpoint_get_db(db, rid, command_key + '/normalization') != normalization
                or manifest_tree(Path(current['install'])) not in (raw_manifest, canonical)):
            raise StateConflict('Browser installation publication inputs changed')
        require_directories(current)
        validate_installation(Path(current['install']), dry['result']['expected'])
        if manifest_tree(Path(current['install'])) != canonical:
            raise StateConflict('Browser normalization produced an unowned material image')
        result = {'observation': observation, 'manifest': canonical, 'probe': 'pending'}
        current = {**current, 'phase': 'completed', 'result': result}
        store._put(db, rid, command_key, current)
        return current


BROWSER_PROBE = ("const p=require(process.argv[1]); console.log(JSON.stringify("
                 "process.argv.slice(2).map(n=>p[n].executablePath())))")


async def probe_browser(engine, rid, key):
    """Resolve only the configured families through the already installed driver."""
    import json

    from .candidate_generator_environment import runtime
    from .candidate_generator_recheck import require
    from .shared_cache import manifest_tree
    installed = await install_browser(engine, rid, key)
    store, candidates = engine.store, engine.authoring.candidates
    command_key = key + '/browser-probe'
    families = engine.config.load().environment.playwright_browsers
    dry_dependency = installed['dependencies'][key + '/browser-dry-run']
    package = Path(dry_dependency['input']['argv'][1]).parent.parent / 'playwright-core'
    inputs = {**installed['input'], 'installation': digest(installed),
              'argv': [installed['input']['argv'][0], '-e', BROWSER_PROBE, str(package), *families]}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        install_key = key + '/browser-install'
        install_observation = installed['result']['observation']
        producer = {name: item for name, item in installed.items() if name != 'result'}
        producer['phase'] = 'reserved'
        dry_observation = verified_dry_dependency(store, db, rid, key, dry_dependency)
        if (store.checkpoint_get_db(db, rid, install_key) != installed
                or store.checkpoint_get_db(db, rid, install_key + '/observation') != install_observation
                or install_observation['input'] != digest(producer)
                or installed['result'] != canonical_install_result(store, db, rid, install_key, install_observation)):
            raise StateConflict('Browser probe reservation lost the verified installation producer')
        saved = store.checkpoint_get_db(db, rid, command_key)
        if saved is None:
            saved = {name: installed[name] for name in ('scratch', 'scratch_identity', 'install', 'install_identity', 'hold', 'execution')}
            saved.update(version=1, phase='reserved', input=inputs, output_preimage=installed['result']['manifest'],
                dependencies={key + '/browser-install': installed, key + '/browser-install/observation':
                    install_observation,
                    key + '/browser-install/normalization': store.checkpoint_get_db(db, rid, key + '/browser-install/normalization'),
                    key + '/browser-dry-run': dry_dependency,
                    key + '/browser-dry-run/observation': dry_observation})
            store._put(db, rid, command_key, saved)
        elif saved['input'] != inputs or not store.checkpoint_get_db(db, rid, command_key + '/observation'):
            raise StateConflict('Browser probe input changed or outcome is unknown; do not repeat it')
    if not store.get(rid, command_key + '/observation'):
        ref = CandidateRef.model_validate(inputs['candidate'])
        environment = runtime(store.get(rid, key + '/node-ci'))
        token = _scope.set((str(store.root), rid, key, command_key, digest(saved)))
        completion = {}
        try:
            binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
            if binding.model_dump() != saved['execution']:
                raise StateConflict('Browser probe execution binding changed')
            variables = {**environment.variables(Path(saved['scratch'])), 'PLAYWRIGHT_BROWSERS_PATH': saved['install']}
            with execution_scope(binding, candidates):
                output = await engine.environments._command(inputs['argv'], Path(inputs['cwd']), variables,
                    [Path(saved['scratch'])], [environment.prefix, package], timeout=60, machine=True, completion=completion)
            safe = scrub_text(output)
            observation = {'input': digest(saved), 'cleanup': completion, 'stdout': engine.artifacts.put(safe, 'dependency_log'),
                           'raw_stdout_hash': digest(output.encode()), 'redacted': safe != output,
                           'material': manifest_tree(Path(saved['install']))}
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if (store.checkpoint_get_db(db, rid, command_key) != {**saved, 'phase': 'launch_reserved'}
                        or store.checkpoint_get_db(db, rid, command_key + '/observation') is not None):
                    raise StateConflict('Browser probe observation producer changed')
                store._put(db, rid, command_key + '/observation', observation)
        finally:
            _scope.reset(token)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        current = store.checkpoint_get_db(db, rid, command_key)
        observation = store.checkpoint_get_db(db, rid, command_key + '/observation')
        producer = {name: item for name, item in current.items() if name != 'result'}
        producer['phase'] = 'reserved'
        cleanup = observation['cleanup']
        require_dependencies(store, db, rid, current)
        if (current['phase'] not in {'launch_reserved', 'completed'} or current['input'] != inputs or current['execution'] != installed['execution']
                or observation['input'] != digest(producer) or cleanup.get('status') != 'cleaned'
                or cleanup.get('returncode') != 0 or Path(cleanup.get('identity', '')).parent != store.root / 'processes'):
            raise StateConflict('Browser probe lost its original input/execution/cleanup')
        require_directories(current)
        root = Path(current['install'])
        executables = json.loads(engine.artifacts.read(observation['stdout']))
        expected = installed['input']['dry_run']
        dry = store.checkpoint_get_db(db, rid, key + '/browser-dry-run')
        if digest(dry) != expected or not isinstance(executables, list) or len(executables) != len(families):
            raise StateConflict('Browser probe differs from the exact driver families and dry-run')
        for executable in executables:
            file = Path(executable)
            if (not file.is_file() or not file.resolve().is_relative_to(root.resolve())
                    or file.relative_to(root).parts[0] not in dry['result']['expected']):
                raise StateConflict('Browser probe executable escaped its installed components')
        manifest = manifest_tree(root)
        if manifest != installed['result']['manifest'] or manifest != observation['material']:
            raise StateConflict('Browser probe changed the previously verified installation material')
        result = {'observation': observation, 'executables': executables, 'manifest': manifest, 'publication': 'pending'}
        if current['phase'] == 'completed' and current.get('result') != result:
            raise StateConflict('Completed browser probe result changed')
        current = {**current, 'phase': 'completed', 'result': result}
        store._put(db, rid, command_key, current)
        return current


async def publish_browser(engine, rid, key):
    """Publish exactly the probed staged tree; reconcile Git-independent cache IO."""
    from .candidate_generator_browser import cache_layout, prepare
    from .candidate_generator_recheck import require
    from .shared_cache import SharedCache, manifest_tree
    store, candidates = engine.store, engine.authoring.candidates
    publication_key = key + '/browser-publication'
    existing = store.get(rid, publication_key)
    if existing and existing.get('phase') == 'published':
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            value = store.checkpoint_get_db(db, rid, key)
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            require_dependencies(store, db, rid, existing)
            probe = existing['dependencies'][key + '/browser-probe']
            obj = SharedCache(engine.config).object(existing['object']['object_id'])
            if (store.checkpoint_get_db(db, rid, publication_key) != existing
                    or existing['input']['probe'] != digest(probe)
                    or existing['input']['manifest'] != probe['result']['manifest']
                    or obj != existing['object'] or obj['files'] != probe['result']['manifest']
                    or not SharedCache(engine.config).matches(existing['input']['spec'], obj)):
                raise StateConflict('Published browser consumer lost its exact probe/object proof')
        return prepare(engine, rid, key)
    probe = await probe_browser(engine, rid, key)
    ref = CandidateRef.model_validate(probe['input']['candidate'])
    node = store.get(rid, key + '/node-ci')
    _, _, alias = cache_layout(candidates, ref, node)
    dry = probe['dependencies'][key + '/browser-dry-run']
    spec = dry['input']['spec']
    provenance = {'version': 2, 'spec_key': digest(spec),
        'download_configuration_hash': spec['download_configuration_hash'], 'official_plan': dry['result']['official_plan']}
    dependencies = {**probe['dependencies'], key + '/browser-probe': probe,
                    key + '/browser-probe/observation': probe['result']['observation']}
    inputs = {'probe': digest(probe), 'candidate': ref.model_dump(), 'spec': spec,
              'provenance': provenance, 'manifest': probe['result']['manifest'], 'consumer': str(alias)}
    cache = SharedCache(engine.config)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        require_dependencies(store, db, rid, {'dependencies': dependencies})
        previous = store.checkpoint_get_db(db, rid, publication_key)
        fresh = previous is None
        if previous:
            if previous['input'] != inputs or previous['dependencies'] != dependencies:
                raise StateConflict('Browser publication cannot refresh its original staged material')
        else:
            previous = {'version': 1, 'phase': 'publishing', 'input': inputs, 'dependencies': dependencies}
            store._put(db, rid, publication_key, previous)
    if previous['phase'] == 'published':
        obj = cache.object(previous['object']['object_id'])
        if obj != previous['object'] or obj['files'] != inputs['manifest'] or not cache.matches(spec, obj):
            raise StateConflict('Published browser object changed')
    else:
        selected = cache.lookup(spec, alias, rid)
        if selected is None:
            if not fresh:
                raise StateConflict('Browser cache publication outcome is unknown; preserve staging without republishing')
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
                require_dependencies(store, db, rid, previous)
                if store.checkpoint_get_db(db, rid, publication_key) != previous:
                    raise StateConflict('Browser publication intent changed')
                require_directories(probe)
                selected = cache.publish(spec, Path(probe['install']), alias, rid,
                    provenance=provenance, expected_manifest=inputs['manifest'])
        obj = cache.object(selected['object_id'])
        if obj['files'] != inputs['manifest'] or not cache.matches(spec, obj):
            raise StateConflict('Browser cache result differs from its exact verified installation')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            require_dependencies(store, db, rid, previous)
            if (store.checkpoint_get_db(db, rid, publication_key) != previous
                    or manifest_tree(Path(probe['install'])) != inputs['manifest']):
                raise StateConflict('Browser source/producer changed before cache consumer publication')
            previous = {**previous, 'phase': 'published', 'object': obj}
            store._put(db, rid, publication_key, previous)
    return prepare(engine, rid, key)
