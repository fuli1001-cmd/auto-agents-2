"""Routing-only probes: completed handoff must consume its full validator first."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_agents_2 import candidate_preparation_handoff as handoff
from auto_agents_2 import candidate_task_handoff
from auto_agents_2.candidate_environment_prerequisite import PREFIX
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('scene', ['completed', 'invalid_completed', 'prepared', 'lost_input'])
def test_completed_handoff_route_cannot_write_or_skip_original_proof(monkeypatch, scene):
    key = PREFIX + 'candidate'
    ref = CandidateRef(run='run', id='candidate', source='/tmp/candidate', baseline={},
                       directory_identity=[1, 2], directory_mode=0o755)
    saved = {'candidate': ref.model_dump()}
    value = {'commit': 'original', 'before': {'head': 'before'}, 'success': {'original': True}}
    record = {'phase': 'prepared' if scene == 'prepared' else 'completed', 'after': {'head': 'after'}}
    values = {key + '/task-integration-input': None if scene == 'lost_input' else {'original': True},
              key + '/task-integration': record, key + '/task-integration-done': {'original': True}}
    @contextmanager
    def connect():
        yield SimpleNamespace(execute=lambda query: None)
    store = SimpleNamespace(get=lambda rid, name: values.get(name), connect=connect,
                            checkpoint_get_db=lambda db, rid, name: values.get(name))
    engine, task, plan, context, work = SimpleNamespace(store=store), object(), object(), {}, Path('/tmp/integration')
    validated, merged, done_checked = [], [], []
    def require(*args):
        assert args[0] is engine and args[2:] == ('run', task, plan, saved, context, work)
        validated.append(True)
        if scene == 'invalid_completed':
            raise StateConflict('Actual original source/evidence validator refuses this scene')
        return value
    def normal(*args, **kwargs):
        assert scene == 'prepared'
        assert kwargs['_owner']['key'] == key + '/task-integration'
        assert kwargs['_owner']['success'] == value['success']
        merged.append(True)
        return {'head': 'normal-protocol-after'}
    def forbidden(*args, **kwargs):
        pytest.fail('Existing completed/missing input cannot reserve a replacement')
    monkeypatch.setattr(handoff, 'require_reserved', require)
    def done_proof(*args):
        assert args[-1] == ref
        done_checked.append(True)
        return {'develop/done': (None, ['T1'])}
    monkeypatch.setattr(handoff, 'control_projection', done_proof)
    monkeypatch.setattr(handoff, 'reserve', forbidden)
    monkeypatch.setattr(candidate_task_handoff, 'integrate', normal)
    if scene in {'invalid_completed', 'lost_input'}:
        with pytest.raises(StateConflict):
            handoff.integrate(engine, 'run', task, plan, saved, context, work)
    else:
        result = handoff.integrate(engine, 'run', task, plan, saved, context, work)
        assert result == (record['after'] if scene == 'completed' else {'head': 'normal-protocol-after'})
    assert validated == ([] if scene == 'lost_input' else [True])
    assert merged == ([True] if scene == 'prepared' else [])
    assert done_checked == ([True] if scene == 'completed' else [])
