"""Existing immutable browser cache reuse never starts an installer."""
from pathlib import Path

import pytest
from test_candidate_generator_protection import successful
from test_shared_cache import browser_source

from auto_agents_2.browser_cache import driver_identity
from auto_agents_2.candidate_generator_browser import cache_layout, prepare
from auto_agents_2.candidate_generator_environment import install, runtime
from auto_agents_2.candidate_generator_protection import protect
from auto_agents_2.faults import StateConflict
from auto_agents_2.shared_cache import SharedCache


@pytest.mark.parametrize('available', [True, False])
async def test_browser_cache_reuse_or_miss_never_dispatches_commands(tmp_path, monkeypatch, available):
    # Keep sibling cache inputs inside the original case-owned tmp_path.
    tmp_path = tmp_path / 'project'
    tmp_path.mkdir()
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared)
    await protect(engine, rid, key)
    node = await install(engine, rid, key)
    modules, work, alias = cache_layout(engine.authoring.candidates, ref, node)
    env = runtime(node)
    spec = driver_identity(modules / 'playwright-core', engine.config.load().environment.playwright_browsers,
                           env.variables(engine.store.root / 'tmp/browser-cache-inspection'))
    cache = SharedCache(engine.config)
    if available:
        payload = browser_source(tmp_path.parent / (tmp_path.name + '-synthetic-browser-payload'))
        cached = cache.publish(spec, payload, alias, rid)
    async def forbidden(*args, **kwargs):
        pytest.fail('Cache-only stage must never run dry-run/install/probe or another npm command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    if available:
        result = prepare(engine, rid, key)
        assert result['phase'] == 'completed' and result['kind'] == 'shared_browser_cache'
        assert result['object']['object_id'] == cached['object_id']
        assert alias.is_symlink() and alias.resolve() == Path(cached['path'])
        assert prepare(engine, rid, key) == result
        assert engine.store.get(rid, key + '/node-ci') == node
    else:
        with pytest.raises(StateConflict, match='finite dry-run/install/probe stages remain pending'):
            prepare(engine, rid, key)
        assert not alias.exists() and not alias.is_symlink()
        assert engine.store.get(rid, key + '/browser') is None
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1
    assert not engine.authoring.candidates.record(ref).get('acceptance')
    with pytest.raises(StateConflict):
        engine.authoring.candidates.execution_binding(ref, [])


@pytest.mark.parametrize('boundary', ['binding_interruption', 'permit', 'outside_material', 'occupied_alias', 'temporary_path',
                                      'same_parent_copy', 'same_modules_copy', 'spec', 'index_proof'])
async def test_cache_binding_preserves_unknown_or_changed_inputs(tmp_path, monkeypatch, boundary):
    import asyncio

    from auto_agents_2.candidate_generator_browser import prepare_cached
    # Keep sibling cache inputs inside the original case-owned tmp_path.
    tmp_path = tmp_path / 'project'
    tmp_path.mkdir()
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared)
    await protect(engine, rid, key)
    node = await install(engine, rid, key)
    modules, work, alias = cache_layout(engine.authoring.candidates, ref, node)
    spec = driver_identity(modules / 'playwright-core', engine.config.load().environment.playwright_browsers,
                           runtime(node).variables(engine.store.root / 'tmp/browser-cache-inspection'))
    cache = SharedCache(engine.config)
    payload = browser_source(tmp_path.parent / (tmp_path.name + '-synthetic-browser-payload'))
    cached = cache.publish(spec, payload, alias, rid)
    async def forbidden(*args, **kwargs):
        pytest.fail('Cache binding cannot run any command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    if boundary == 'binding_interruption':
        activate = SharedCache.activate
        def interrupted(self, *args, **kwargs):
            activate(self, *args, **kwargs)
            raise asyncio.CancelledError('Alias and binding file completed before consumer publication')
        with monkeypatch.context() as patch:
            patch.setattr(SharedCache, 'activate', interrupted)
            with pytest.raises(asyncio.CancelledError):
                prepare(engine, rid, key)
        assert engine.store.get(rid, key + '/browser')['phase'] == 'binding'
        result = prepare(engine, rid, key)
        assert result['phase'] == 'completed' and alias.resolve() == Path(cached['path'])
    else:
        put = engine.store._put
        def reserved(db, run, name, value):
            result = put(db, run, name, value)
            if name == key + '/browser' and value.get('phase') == 'binding':
                if boundary == 'permit':
                    reservation = engine.store.checkpoint_get_db(db, rid, key)
                    permit = engine.store.checkpoint_get_db(db, rid, reservation['permit_key'])
                    put(db, rid, reservation['permit_key'], {**permit, 'concurrent': True})
                elif boundary == 'outside_material':
                    (modules / 'playwright/cli.js').write_text('preserve changed driver')
                elif boundary == 'occupied_alias':
                    alias.mkdir()
                    (alias / 'user.txt').write_text('preserve user browser material')
                elif boundary == 'temporary_path':
                    alias.with_name('.aa2-browser-link').write_text('not an authorized output')
                elif boundary in {'same_parent_copy', 'same_modules_copy'}:
                    import shutil
                    target = alias.parent if boundary == 'same_parent_copy' else modules
                    retained = tmp_path.parent / (tmp_path.name + '-retained-original-directory')
                    target.rename(retained)
                    shutil.copytree(retained, target, symlinks=True)
                elif boundary == 'spec':
                    from copy import deepcopy
                    changed = deepcopy(value)
                    changed['spec']['driver_version'] = 'another-driver'
                    put(db, run, name, changed)
                else:
                    import json

                    from auto_agents_2.util import digest, write_json
                    index = cache.root / 'index' / ('browser-' + digest(spec) + '.json')
                    changed = json.loads(index.read_text())
                    changed['proof'] = {'concurrent_source_proof': True}
                    write_json(index, changed)
            return result
        with monkeypatch.context() as patch:
            patch.setattr(engine.store, '_put', reserved)
            with pytest.raises(StateConflict):
                prepare_cached(engine, rid, key, node)
        assert engine.store.get(rid, key + '/browser')['phase'] == 'binding'
        if boundary == 'outside_material':
            assert (modules / 'playwright/cli.js').read_text() == 'preserve changed driver'
        elif boundary == 'occupied_alias':
            assert (alias / 'user.txt').read_text() == 'preserve user browser material' and not alias.is_symlink()
        elif boundary == 'permit':
            reservation = engine.store.get(rid, key)
            assert engine.store.get(rid, reservation['permit_key'])['concurrent']
        elif boundary == 'temporary_path':
            assert alias.with_name('.aa2-browser-link').read_text() == 'not an authorized output'
        elif boundary in {'same_parent_copy', 'same_modules_copy'}:
            assert not alias.exists() and not alias.is_symlink()
            assert (modules / 'playwright-core/package.json').is_file()
        elif boundary == 'spec':
            assert engine.store.get(rid, key + '/browser')['spec']['driver_version'] == 'another-driver'
        else:
            import json

            from auto_agents_2.util import digest
            assert json.loads((cache.root / 'index' / ('browser-' + digest(spec) + '.json')).read_text())['proof']['concurrent_source_proof']
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


async def test_cache_alias_write_checks_actual_parent_descriptor(tmp_path, monkeypatch):
    import shutil
    from contextlib import contextmanager

    from auto_agents_2 import safe_files
    # Keep sibling cache inputs inside the original case-owned tmp_path.
    tmp_path = tmp_path / 'project'
    tmp_path.mkdir()
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared)
    await protect(engine, rid, key)
    node = await install(engine, rid, key)
    modules, work, alias = cache_layout(engine.authoring.candidates, ref, node)
    spec = driver_identity(modules / 'playwright-core', engine.config.load().environment.playwright_browsers,
                           runtime(node).variables(engine.store.root / 'tmp/browser-cache-inspection'))
    cache = SharedCache(engine.config)
    payload = browser_source(tmp_path.parent / (tmp_path.name + '-synthetic-browser-payload'))
    cache.publish(spec, payload, alias, rid)
    wrong = tmp_path.parent / (tmp_path.name + '-same-bytes-other-parent')
    shutil.copytree(alias.parent, wrong)
    armed = []
    put = engine.store._put
    def arm(db, run, name, value):
        result = put(db, run, name, value)
        if name == key + '/browser' and value.get('phase') == 'binding':
            armed.append(True)
        return result
    original_fd = safe_files.directory_fd
    @contextmanager
    def swapped(path):
        with original_fd(wrong if armed and Path(path) == alias.parent else path) as fd:
            yield fd
    monkeypatch.setattr(engine.store, '_put', arm)
    monkeypatch.setattr(safe_files, 'directory_fd', swapped)
    with pytest.raises(StateConflict, match='descriptors changed'):
        prepare(engine, rid, key)
    assert armed and not alias.exists() and not alias.is_symlink()
    assert not (wrong / alias.name).exists() and not (wrong / alias.name).is_symlink()
    assert engine.store.get(rid, key + '/browser')['phase'] == 'binding'
    assert engine.store.get(rid, 'develop/task/T1') == saved
