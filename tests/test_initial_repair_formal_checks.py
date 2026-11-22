"""Normal verifier and checks consume only the exact repaired runtime."""
from pathlib import Path

import pytest
from test_initial_repair_environment_runtime import managed_runtime_fixture

from auto_agents_2 import candidate_initial_checks as checks
from auto_agents_2 import candidate_initial_environment_runtime as runtime
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('drift', [False, True])
async def test_initial_repair_formal_checks_use_actual_verifier_and_owned_managed_process(tmp_path, monkeypatch, drift):
    workflow, rid, _, _, failed_ref, failed_candidate, log, _, saved, owner, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch))
    store = workflow.store
    candidate, environment = await runtime.acquire(workflow, rid, record)
    assert candidate == ref and log.read_text().splitlines() == ['old', 'new']
    key = owner + '/formal-checks'
    origin = store.task_origin_state(rid)
    if drift:
        compile_command = workflow.sandbox.command

        def dirty_budget(*args, **kwargs):
            command = compile_command(*args, **kwargs)
            store.checkpoint(rid, 'rounds/foreign-formal-budget', {'round': 9, 'stalled': 2})
            return command

        monkeypatch.setattr(workflow.sandbox, 'command', dirty_budget)
        with pytest.raises(StateConflict, match='round afterimage'):
            await checks.run(workflow, rid, record, environment)
        assert store.get(rid, key)['status'] == 'started' and store.get(rid, key + '/result') is None
        with store.connect() as db:
            assert not store.checkpoint_rows_db(db, rid, prefix=key + '/commands/')
        assert not list((store.root / 'processes').glob('*.json'))
    else:
        outcome = await checks.run(workflow, rid, record, environment)
        assert outcome['passed'] is True and len(outcome['checks']) >= 1
        assert any(row['tests'] >= 1 and row['report_status'] == 'valid' for row in outcome['checks'])
        assert all(row['process_exit_code'] == 0 and row['environment_hash'] == environment.fingerprint
                   for row in outcome['checks'])
        assert outcome == store.get(rid, key + '/result')
        with store.connect() as db:
            rows = dict(store.checkpoint_rows_db(db, rid, prefix=key + '/commands/'))
        assert len(rows) == 2 * len(outcome['checks'])
        assert all(rows[slot + '/cleanup']['exit_code'] == 0 and not Path(row['process']).exists()
                   for slot, row in rows.items() if not slot.endswith('/cleanup'))

        async def forbidden(*args, **kwargs):
            pytest.fail('Completed verification cannot dispatch again')

        monkeypatch.setattr(workflow, '_run_checks', forbidden)
        monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
        assert await checks.run(workflow, rid, record, environment) == outcome
        assert store.task_origin_state(rid) == origin
    assert workflow.authoring.candidates.record(failed_ref) == failed_candidate
    assert store.get(rid, 'develop/task/T1') == saved and not saved.get('commit')
    assert log.read_text().splitlines() == ['old', 'new']
