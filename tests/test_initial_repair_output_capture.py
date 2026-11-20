"""Stopped authors may produce one complete observation, without sealing source."""
from copy import deepcopy
from pathlib import Path

import pytest
from test_initial_repair_response import written

from auto_agents_2 import candidate_initial_repair
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('damage', [None, 'archive_loss', 'interrupted', 'origin', 'observation_replacement'])
async def test_initial_output_capture_keeps_complete_members_and_cannot_refresh(tmp_path, monkeypatch, damage):
    workflow, rid, consumer, record, ref = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    source = Path(ref.source)
    (source / 'empty/nested').mkdir(parents=True, mode=0o750)
    (source / 'calc.py').chmod(0o600)
    key = consumer['initial_resolution_repair'] + '/output-capture'
    candidate_initial_repair.quiesce_author(workflow, rid, record)
    before = deepcopy(candidates.record(ref))
    origins, calls = store.task_origin_state(rid), list(workflow.agent.calls)
    collect = candidate_initial_repair.collect
    if damage in {'interrupted', 'origin'}:
        def capture(*args, **kwargs):
            if len(args) > 1:
                if damage == 'interrupted':
                    raise OSError('Interrupted after durable capture reservation')
                value = collect(*args, **kwargs)
                store.checkpoint(rid, 'rounds/foreign-output', {'round': 8, 'stalled': 3})
                return value
            return collect(*args, **kwargs)

        monkeypatch.setattr(candidate_initial_repair, 'collect', capture)
        with pytest.raises(OSError if damage == 'interrupted' else StateConflict):
            candidate_initial_repair.capture_author_output(workflow, rid, record)
        assert store.get(rid, key + '/input') is not None
        assert store.get(rid, key + '/observation') is None
        (source / 'calc.py').write_text('# concurrent user postimage\n')
        with pytest.raises(StateConflict):
            candidate_initial_repair.capture_author_output(workflow, rid, record)
        assert (source / 'calc.py').read_text() == '# concurrent user postimage\n'
        if damage == 'origin':
            assert store.get(rid, 'rounds/foreign-output') == {'round': 8, 'stalled': 3}
    else:
        value = candidate_initial_repair.capture_author_output(workflow, rid, record)
        assert value['entries']['empty/nested'] == {'kind': 'directory', 'mode': 0o750}
        assert value['entries']['calc.py']['mode'] == 0o600
        if damage == 'archive_loss':
            sha = value['entries']['calc.py']['object']['hash']
            (workflow.artifacts.root / sha[:2] / sha).unlink()
        elif damage == 'observation_replacement':
            import json

            from auto_agents_2.state_codec import put_wire_db
            value = {**value, 'entries': None}
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                put_wire_db(db, rid, key + '/observation', json.dumps(value))

        def forbidden(*args, **kwargs):
            pytest.fail('A completed output observation cannot archive, publish, dispatch or seal again')

        for component, method in ((store, '_put'), (workflow.artifacts, 'put_stream'),
                (workflow.artifacts, 'put'), (workflow.agent, 'invoke'), (candidates, 'seal_author')):
            monkeypatch.setattr(component, method, forbidden)
        if damage:
            with pytest.raises(StateConflict):
                candidate_initial_repair.capture_author_output(workflow, rid, record)
        else:
            assert candidate_initial_repair.capture_author_output(workflow, rid, record) == value
        assert store.get(rid, key + '/observation') == value
        assert store.task_origin_state(rid) == origins
    assert candidates.record(ref) == before and before['status'] == 'QUIESCENT'
    assert store.get(rid, 'develop/task/T1') == consumer and workflow.agent.calls == calls
