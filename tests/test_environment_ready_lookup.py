"""The normal input/cache protocol may be read without an installer fallback."""
import json
import shutil

import pytest
from test_installation_provenance import fake_installer

from auto_agents_2.faults import StateConflict
from auto_agents_2.installation_evidence import REPORT, has_installation_record
from auto_agents_2.util import digest, write_json


async def test_ready_lookup_missing_cache_never_starts_prepare_or_creates_prefix(tmp_path, monkeypatch):
    manager, _, calls = fake_installer(tmp_path, monkeypatch)
    (tmp_path / 'requirements.txt').write_text('app==1.0\n')
    before = list((manager.root / 'environments').glob('*'))
    async def no_prepare(*args, **kwargs):
        pytest.fail('Ready-only lookup must not enter an installer')
    monkeypatch.setattr(manager, '_prepare', no_prepare)
    with pytest.raises(StateConflict, match='no installer was started'):
        await manager.ensure(tmp_path, 'python', ready_only=True)
    assert calls == [] and list((manager.root / 'environments').glob('*')) == before


async def test_ready_lookup_reuses_exact_normal_recipe_and_complete_installation_record(tmp_path, monkeypatch):
    manager, _, calls = fake_installer(tmp_path, monkeypatch)
    (tmp_path / 'requirements.txt').write_text('app==1.0\n')
    original = await manager.ensure(tmp_path, 'python')
    assert has_installation_record(original.prefix)
    before_calls = list(calls)
    before_ready = (original.prefix / 'aa2-ready.json').read_bytes()
    before_integrity = manager.integrity(original.prefix)
    async def no_command(*args, **kwargs):
        pytest.fail('Ready cache consumption cannot dispatch a command or recreate installation evidence')
    monkeypatch.setattr(manager, '_command', no_command)
    monkeypatch.setattr(manager, '_prepare', no_command)
    assert await manager.ensure(tmp_path, 'python', ready_only=True) == original
    assert calls == before_calls and (original.prefix / 'aa2-ready.json').read_bytes() == before_ready
    assert manager.integrity(original.prefix) == before_integrity


@pytest.mark.parametrize('damage', ['source_input', 'installation_record'])
async def test_ready_lookup_preserves_changed_inputs_or_incomplete_evidence_without_reinstall(tmp_path, monkeypatch, damage):
    manager, _, calls = fake_installer(tmp_path, monkeypatch)
    (tmp_path / 'requirements.txt').write_text('app==1.0\n')
    original = await manager.ensure(tmp_path, 'python')
    if damage == 'source_input':
        (tmp_path / 'requirements.txt').write_text('app==2.0\n')
    else:
        (original.prefix / REPORT).unlink()
        ready = json.loads((original.prefix / 'aa2-ready.json').read_text())
        ready['integrity'] = manager.integrity(original.prefix)
        write_json(original.prefix / 'aa2-ready.json', ready)
        assert manager.valid(original.prefix, manager.installed_identity(original.prefix))
        assert not has_installation_record(original.prefix)
    before_calls = list(calls)
    before_ready = (original.prefix / 'aa2-ready.json').read_bytes()
    before_prefixes = sorted(path.name for path in (manager.root / 'environments').iterdir())
    async def no_command(*args, **kwargs):
        pytest.fail('Changed/incomplete readiness cannot authorize a new installation')
    monkeypatch.setattr(manager, '_command', no_command)
    monkeypatch.setattr(manager, '_prepare', no_command)
    with pytest.raises(StateConflict, match='no installer was started'):
        await manager.ensure(tmp_path, 'python', ready_only=True)
    assert calls == before_calls and (original.prefix / 'aa2-ready.json').read_bytes() == before_ready
    assert sorted(path.name for path in (manager.root / 'environments').iterdir()) == before_prefixes
    if damage == 'source_input':
        assert (tmp_path / 'requirements.txt').read_text() == 'app==2.0\n'
    else:
        assert not (original.prefix / REPORT).exists()


@pytest.mark.parametrize('damage', ['root_identity', 'recipe', 'ready_file'])
async def test_ready_lookup_return_boundary_cannot_adopt_coherent_replacement(tmp_path, monkeypatch, damage):
    manager, _, calls = fake_installer(tmp_path, monkeypatch)
    (tmp_path / 'requirements.txt').write_text('app==1.0\n')
    original = await manager.ensure(tmp_path, 'python')
    before_calls = list(calls)
    selected = original.prefix
    changed = []
    if damage == 'root_identity':
        valid = manager.valid
        def replace_after_first_check(prefix, fingerprint):
            result = valid(prefix, fingerprint)
            if prefix == selected and result and not changed:
                retained = selected.with_name(selected.name + '-retained-original')
                selected.rename(retained)
                shutil.copytree(retained, selected)
                changed.append(retained)
            return result
        monkeypatch.setattr(manager, 'valid', replace_after_first_check)
    else:
        identity = manager.installed_identity
        def change_after_identity(prefix):
            result = identity(prefix)
            if prefix == selected and not changed:
                ready_path = selected / 'aa2-ready.json'
                if damage == 'recipe':
                    ready = json.loads(ready_path.read_text())
                    ready['fingerprint'] = digest('different synthetic ready-input recipe')
                    write_json(ready_path, ready)
                else:
                    ready_path.unlink()
                changed.append(ready_path)
            return result
        monkeypatch.setattr(manager, 'installed_identity', change_after_identity)
    async def no_command(*args, **kwargs):
        pytest.fail('Readiness drift cannot authorize command execution or fallback installation')
    monkeypatch.setattr(manager, '_command', no_command)
    monkeypatch.setattr(manager, '_prepare', no_command)
    with pytest.raises(StateConflict, match='Ready environment'):
        await manager.ensure(tmp_path, 'python', ready_only=True)
    assert len(changed) == 1 and calls == before_calls
    if damage == 'root_identity':
        assert selected.stat().st_ino != changed[0].stat().st_ino
        assert (selected / 'aa2-ready.json').read_bytes() == (changed[0] / 'aa2-ready.json').read_bytes()
    elif damage == 'recipe':
        assert json.loads(changed[0].read_text())['fingerprint'] == digest('different synthetic ready-input recipe')
    else:
        assert not changed[0].exists()
