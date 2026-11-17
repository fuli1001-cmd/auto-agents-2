"""Entry routing must not derive owner identity from a replaceable task slot."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from auto_agents_2 import candidate_environment_prerequisite as prerequisite
from auto_agents_2 import candidate_preparation_success as success
from auto_agents_2.candidate_environment_prerequisite import PREFIX
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('damage', ['missing', 'empty', 'other_candidate', 'missing_result', 'completed', 'pending'])
def test_immutable_initial_owner_precedes_consumer_fallback(monkeypatch, damage):
    ref = CandidateRef(run='r', id='original', source='/tmp/original', baseline={},
                       directory_identity=[1, 2], directory_mode=0o755,
                       seal={'hash': 'f' * 64, 'kind': 'candidate_source', 'bytes': 1})
    body = {'input': {'candidate': ref.model_dump(),
                     'candidate_record': {'spec': {'task': 'T1', 'purpose': 'implementation'}}}}
    original = {'candidate': ref.model_dump(), 'phase': 'accepted', 'commit': 'c' * 40}
    current = None if damage == 'missing' else {} if damage == 'empty' else {
        **original, 'candidate': {**ref.model_dump(), 'id': 'substitute'}} if damage == 'other_candidate' else {
        'candidate': ref.model_dump(), 'phase': 'tested'} if damage == 'pending' else original
    @contextmanager
    def connect():
        yield SimpleNamespace(execute=lambda query: None)
    def get_db(db, rid, key):
        if key == 'develop/task/T1':
            return current
        if key == PREFIX + ref.id + '/task-success':
            return None if damage in {'pending', 'missing_result'} else {'terminal': True}
        pytest.fail('Unexpected entry read: ' + key)
    store = SimpleNamespace(connect=connect, checkpoint_rows_db=lambda *a, **kw: [(PREFIX + ref.id + '/input', body)],
                            checkpoint_get_db=get_db)
    engine, task = SimpleNamespace(store=store), SimpleNamespace(id='T1')
    checked, consumed = [], []
    def require(*args, **kwargs):
        checked.append(args[1:3])
        return body
    def completed(*args):
        consumed.append(args)
        return original['commit']
    monkeypatch.setattr(prerequisite, 'require', require)
    monkeypatch.setattr(success, 'require_completed', completed)
    if damage in {'missing', 'empty', 'other_candidate', 'missing_result'}:
        with pytest.raises(StateConflict):
            success.entry(engine, 'r', task, object(), current or {}, {})
        assert consumed == []
    else:
        value = success.entry(engine, 'r', task, object(), current, {})
        assert value == (original['commit'] if damage == 'completed' else None)
        assert len(consumed) == (1 if damage == 'completed' else 0)
    assert checked == [(ref, PREFIX + ref.id)]
