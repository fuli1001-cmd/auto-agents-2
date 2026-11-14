"""Finite browser prerequisite observations for a generator inspection."""
from pathlib import Path

from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .util import digest


class BrowserCacheMissing(StateConflict):
    """A verified absence, not permission to bypass another rejected gate."""


def require_not_required(candidates, rid, key, node, receipt):
    ref = CandidateRef.model_validate(node['candidate'])
    directory = Path(node['directory'])
    relative = (directory / 'node_modules').as_posix()
    mount = next((row for row in candidates.record(ref)['runtime_mounts'] if row['path'] == relative), None)
    if not mount or mount.get('role') != 'dependency':
        raise StateConflict('Browser prerequisite lost its owned dependency material')
    cli = Path(mount['backing']) / 'playwright/cli.js'
    expected = {'version': 1, 'kind': 'browser_not_required', 'candidate': ref.model_dump(),
                'node_receipt': digest(node), 'cli': str(cli), 'config': node['config']}
    if receipt != expected or cli.exists() or cli.is_symlink():
        raise StateConflict('Browser-not-required receipt no longer matches the actual installed material')
    return receipt


def prepare(engine, rid, key):
    """Observe absence only; this never grants cache, installation or acceptance."""
    from .candidate_generator_recheck import require
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        node = store.checkpoint_get_db(db, rid, key + '/node-ci', {})
        if node.get('phase') != 'completed':
            raise StateConflict('Browser prerequisite requires the completed exact npm-ci receipt')
        ref = CandidateRef.model_validate(node['candidate'])
        relative = (Path(node['directory']) / 'node_modules').as_posix()
        mount = next(row for row in candidates.record(ref)['runtime_mounts'] if row['path'] == relative)
        cli = Path(mount['backing']) / 'playwright/cli.js'
        if cli.exists() or cli.is_symlink():
            cached_node = node
        else:
            cached_node = None
        if cached_node is None:
            expected = {'version': 1, 'kind': 'browser_not_required', 'candidate': ref.model_dump(),
                        'node_receipt': digest(node), 'cli': str(cli), 'config': node['config']}
            old = store.checkpoint_get_db(db, rid, key + '/browser')
            if old not in (None, expected):
                raise StateConflict('Browser prerequisite already has another retained observation')
            require_not_required(candidates, rid, key, node, expected)
            if old is None:
                store._put(db, rid, key + '/browser', expected)
            return expected
    return prepare_cached(engine, rid, key, cached_node)


def cache_layout(candidates, ref, node):
    relative = (Path(node['directory']) / 'node_modules').as_posix()
    mount = next(row for row in candidates.record(ref)['runtime_mounts'] if row['path'] == relative)
    modules = Path(mount['backing'])
    work = Path(ref.source) if node['directory'] == '.' else Path(ref.source) / node['directory']
    return modules, work, modules / 'playwright-core/.local-browsers'


def outside_hash(modules, alias):
    from .environment import RUNTIME_CACHES
    from .workspace import input_entry
    return digest(input_entry(modules, modules, excluded=RUNTIME_CACHES,
                              omitted={alias}))


def directory_identity(path):
    import os
    import stat
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise StateConflict('Browser material parent is not an owned real directory')
    return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]


def lookup_index(cache, spec):
    from .shared_cache import read_json
    return {name: value for name, value in read_json(
        cache.root / 'index' / ('browser-' + digest(spec) + '.json')).items() if name != 'touched'}


def require_publication(store, rid, key, publication, obj):
    current = store.get(rid, key + '/browser-publication')
    if current != publication:
        raise StateConflict('Browser alias publication owner changed')
    if publication is not None:
        from .candidate_browser_commands import require_dependencies
        with store.connect() as db:
            require_dependencies(store, db, rid, publication)
        dependencies = publication.get('dependencies', {})
        probe = dependencies.get(key + '/browser-probe', {})
        observation = dependencies.get(key + '/browser-probe/observation')
        inputs = publication.get('input', {})
        if (publication.get('phase') != 'published' or publication.get('object') != obj
                or inputs.get('manifest') != obj.get('files') or probe.get('phase') != 'completed'
                or inputs.get('probe') != digest(probe) or inputs.get('manifest') != probe.get('result', {}).get('manifest')
                or probe.get('result', {}).get('observation') != observation
                or inputs.get('candidate') != probe.get('input', {}).get('candidate')):
            raise StateConflict('Browser alias cannot substitute another object or dependency for the exact probed publication')


def validate_cache_transition(candidates, rid, key, node, browser):
    from .browser_cache import driver_identity
    from .candidate_generator_environment import runtime
    from .config import ConfigStore
    from .shared_cache import SharedCache, read_json
    ref = CandidateRef.model_validate(node['candidate'])
    modules, work, alias = cache_layout(candidates, ref, node)
    config = ConfigStore(candidates.store.root.parent)
    spec = driver_identity(modules / 'playwright-core', config.load().environment.playwright_browsers,
                           runtime(node).variables(candidates.store.root / 'tmp/browser-cache-inspection'))
    if (browser.get('spec') != spec or browser.get('kind') != 'shared_browser_cache' or browser.get('ci_receipt') != digest(node)
            or browser.get('candidate') != ref.model_dump() or browser.get('config') != node['config']
            or browser.get('alias') != str(alias) or browser.get('outside_hash') != node['material']['integrity']
            or outside_hash(modules, alias) != node['material']['integrity']
            or browser.get('modules_identity') != directory_identity(modules)
            or browser.get('parent_identity') != directory_identity(alias.parent)
            or browser.get('phase') not in {'binding', 'completed'}):
        raise StateConflict('Browser cache transition changed its frozen CI material or output scope')
    cache = SharedCache(config)
    record = cache.object(browser['object']['object_id'])
    index = lookup_index(cache, spec)
    require_publication(candidates.store, rid, key, browser.get('publication'), record)
    if (record != browser.get('object') or not cache.matches(spec, record)
            or index != browser.get('lookup_index') or not cache._index_matches(index, spec, record)
            or browser.get('lookup', {}).get('requested_spec_key') != digest(spec)
            or browser['lookup'].get('object_id') != record['object_id']):
        raise StateConflict('Browser cache lost its original driver/source-alias lookup proof')
    if browser['phase'] == 'completed':
        binding = read_json(candidates.store.root / 'browser-bindings' / (digest(str(work)) + '.json'))
        if (not alias.is_symlink() or str(alias.resolve()) != record['path']
                or record != browser['object'] or binding != browser['binding']
                or binding.get('workspace') != str(work)
                or any(binding.get(name) != record[name] for name in ('path', 'object_id', 'content_hash', 'spec_key'))):
            raise StateConflict('Completed browser cache binding lost its exact immutable object')
    return node['material']


def prepare_cached(engine, rid, key, node):
    """Reuse an already verified cache object; a miss never starts an installer."""
    import json
    import os

    from .browser_cache import driver_identity
    from .candidate_generator_environment import runtime
    from .candidate_generator_recheck import require
    from .safe_files import directory_fd, regular_file
    from .shared_cache import SharedCache
    store, candidates = engine.store, engine.authoring.candidates
    ref = CandidateRef.model_validate(node['candidate'])
    modules, work, alias = cache_layout(candidates, ref, node)
    cache = SharedCache(engine.config)
    if not cache.enabled:
        raise StateConflict('Local Playwright preparation needs its finite command episode; nothing was launched')
    environment = runtime(node)
    spec = driver_identity(modules / 'playwright-core', engine.config.load().environment.playwright_browsers,
                           environment.variables(store.root / 'tmp/browser-cache-inspection'))
    # lookup verifies the complete immutable cache object and registers a pending
    # reference. No dry-run, install, probe or provider call occurs on this route.
    publication = store.get(rid, key + '/browser-publication')
    selected = cache.lookup(spec, alias, rid)
    if selected is None:
        raise BrowserCacheMissing('Matching browser cache is absent; finite dry-run/install/probe stages remain pending')
    obj = cache.object(selected['object_id'])
    require_publication(store, rid, key, publication, obj)
    binding = cache.binding(work, selected)
    path = store.root / 'browser-bindings' / (digest(str(work)) + '.json')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        require_publication(store, rid, key, publication, obj)
        old = store.checkpoint_get_db(db, rid, key + '/browser')
        expected = {'version': 1, 'kind': 'shared_browser_cache', 'phase': 'binding',
            'candidate': ref.model_dump(), 'ci_receipt': digest(node), 'config': node['config'],
            'alias': str(alias), 'outside_hash': node['material']['integrity'],
            'modules_identity': directory_identity(modules), 'parent_identity': directory_identity(alias.parent),
            'spec': spec, 'object': obj, 'binding': binding, 'lookup': selected, 'lookup_index': lookup_index(cache, spec),
            'publication': publication}
        if old is not None:
            if {**old, 'phase': 'binding'} != expected:
                raise StateConflict('Browser cache preparation cannot refresh its original selected object')
            if old['phase'] == 'completed':
                return old
        else:
            if alias.exists() or alias.is_symlink() or path.exists() or path.is_symlink():
                raise StateConflict('Browser cache output already has an unowned binding; preserve it')
            if outside_hash(modules, alias) != node['material']['integrity']:
                raise StateConflict('Browser output exclusion cannot redefine the completed CI preimage')
            store._put(db, rid, key + '/browser', expected)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        require_publication(store, rid, key, publication, obj)
        if store.checkpoint_get_db(db, rid, key + '/browser') != expected:
            raise StateConflict('Browser cache binding reservation changed')
        with directory_fd(modules) as module_fd, directory_fd(alias.parent) as parent:
            import stat
            def actual(fd):
                info = os.fstat(fd)
                return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
            if (actual(module_fd) != expected['modules_identity'] or actual(parent) != expected['parent_identity']
                    or directory_identity(modules) != expected['modules_identity']
                    or directory_identity(alias.parent) != expected['parent_identity']):
                raise StateConflict('Actual browser binding directory descriptors changed before publication')
            try:
                os.symlink(obj['path'], alias.name, dir_fd=parent, target_is_directory=True)
                os.fsync(parent)
            except FileExistsError:
                if not alias.is_symlink() or str(alias.resolve()) != obj['path']:
                    raise StateConflict('Browser alias has a different postimage; nothing was overwritten') from None
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(binding, ensure_ascii=False, sort_keys=True).encode()
        with directory_fd(path.parent) as parent:
            try:
                fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            except FileExistsError:
                with regular_file(parent, path.name) as stream:
                    if json.loads(stream.read()) != binding:
                        raise StateConflict('Browser binding has another retained postimage')
            else:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(parent)
        cache.activate(selected, alias, rid)
        completed = {**expected, 'phase': 'completed'}
        validate_cache_transition(candidates, rid, key, node, completed)
        store._put(db, rid, key + '/browser', completed)
        return completed
