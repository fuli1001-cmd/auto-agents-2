"""Managed synthetic resolver tests, never native provider qualification."""
import sys
from copy import deepcopy
from pathlib import Path

import pytest
import test_candidate_initial_repair as fixture
from authority_review_fixtures import authority_review

from auto_agents_2 import candidate_initial_environment_runtime as runtime
from auto_agents_2 import candidate_initial_task as initial_task
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.errors import DependencyResolutionError
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, ImplementationResult

PYTHON = """import json,sys
from pathlib import Path
prefix = Path(__file__).parent.parent
args = sys.argv[1:]
if args[:2] == ["-m", "pip"]:
    if args[2:] == ["freeze"]:
        print("fixture==1.0")
    elif args[2:] != ["check"]:
        sys.exit(2)
elif args[:2] == ["-m", "pytest"]:
    import runpy
    sys.argv = ["pytest", *args[2:]]
    sys.path.insert(0, str(Path.cwd()))
    runpy.run_module("pytest", run_name="__main__")
elif args[:2] == ["-c", "import sys; print(sys.prefix)"]:
    print(prefix)
elif args[:2] == ["-I", "-c"]:
    print(json.dumps({"prefix": str(prefix), "runtime": {"python": "3.11.0"}, "packages": [
        {"name": "fixture", "version": "1.0", "requires_python": "", "requires_dist": [], "provides_extra": []}]}))
else:
    sys.exit(2)
"""

CONDA = """import json,os,sys
from pathlib import Path
args = sys.argv[1:]
if args == ["config", "--show", "proxy_servers", "--json"]:
    print(Path(os.environ["CONDARC"]).read_text() if os.environ.get("CONDARC") else '{"proxy_servers":{}}')
elif args[:2] == ["env", "create"]:
    manifest = Path(args[args.index("-f")+1]).read_text()
    with Path(LOG).open("a") as out:
        out.write(("old" if "python=3.12" in manifest else "new") + "\\n")
    if "python=3.12" in manifest or FAIL:
        print("PackagesNotFoundError: synthetic missing dependency")
        sys.exit(1)
    prefix = Path(args[args.index("-p")+1])
    (prefix/"bin").mkdir()
    python = prefix/"bin/python"
    python.write_text("#!" + sys.executable + "\\n" + SOURCE)
    python.chmod(0o755)
    (prefix/"conda-meta").mkdir()
    (prefix/"conda-meta/python.json").write_text(json.dumps(
        {"name": "python", "version": "3.11.0", "build": "fixture", "depends": [], "constrains": []}))
elif args[:2] == ["list", "--explicit"]:
    print("@EXPLICIT\\nhttps://packages.example.test/python-3.11.0-fixture.conda")
else:
    sys.exit(2)
"""


async def managed_runtime_fixture(tmp_path, monkeypatch, case='success'):
    log = tmp_path / 'fixture-conda-calls'
    original = fixture.prepared

    def choose_runtime(*args, **kwargs):
        workflow, rid, plan, base = original(*args, **kwargs)
        binary = Path(workflow.config.load().environment.conda)
        prefix = f'#!{sys.executable}\nLOG={str(log)!r}\nFAIL={case == "known_failure"!r}\nSOURCE={PYTHON!r}\n'
        binary.write_text(prefix + CONDA)
        return workflow, rid, plan, base

    monkeypatch.setattr(fixture, 'prepared', choose_runtime)
    workflow, rid, plan, base, failed = await fixture.dispatched(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    failed_ref = CandidateRef.model_validate(failed['candidate'])
    failed_candidate = deepcopy(candidates.record(failed_ref))
    assert log.read_text().splitlines() == ['old']
    task = plan.tasks[0]

    async def respond(stage, context, schema, *args, **kwargs):
        if stage == 'implement':
            changes = [Change(path='environment.yml', content='dependencies:\n  - python=3.11\n')]
            if case == 'formal_failure':
                changes.append(Change(path='calc.py', content='def add(a, b):\n    return 0\n'))
            return ImplementationResult(summary='Distinct source authorized by the existing scoped repair', changes=changes)
        return schema.model_validate(authority_review(context, approved=True).model_dump())

    monkeypatch.setattr(workflow.agent, '_respond', respond)
    saved = await initial_task.prepare(workflow, rid, task, base, plan, failed, {'specification': {}})
    key = saved['initial_resolution_repair']
    record = store.get(rid, key)
    ref = CandidateRef.model_validate(saved['candidate'])
    return workflow, rid, plan, base, failed_ref, failed_candidate, log, task, saved, key, record, ref


@pytest.mark.parametrize('case', ['success', 'known_failure', 'prespawn_budget'])
async def test_initial_repair_runtime_observes_ordinary_managed_launch_and_cleanup(tmp_path, monkeypatch, case):
    workflow, rid, plan, base, failed_ref, failed_candidate, log, task, saved, key, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch, case))
    store, candidates = workflow.store, workflow.authoring.candidates
    start = key + '/environment-runtime'
    if case == 'prespawn_budget':
        original_command = workflow.sandbox.command

        def drift(*args, **kwargs):
            compiled = original_command(*args, **kwargs)
            store.checkpoint(rid, 'rounds/budget-drift-before-real-spawn', {'round': 7, 'stalled': 4})
            return compiled

        monkeypatch.setattr(workflow.sandbox, 'command', drift)
        with pytest.raises(StateConflict, match='round afterimage'):
            await runtime.acquire(workflow, rid, record)
        assert log.read_text().splitlines() == ['old']
        assert store.get(rid, start)['status'] == 'started'
        with store.connect() as db:
            assert not store.checkpoint_rows_db(db, rid, prefix=start + '/commands/')
        assert not list((store.root / 'processes').glob('*.json'))
    else:
        if case == 'known_failure':
            with pytest.raises(DependencyResolutionError) as failure:
                await runtime.acquire(workflow, rid, record)
            result = store.get(rid, start + '/result')
            assert result['status'] == 'failed'
            assert result['failure'] == failure.value.command_completion
            assert result['failure']['returncode'] == 1
        else:
            from auto_agents_2 import candidate_initial_checks

            async def stop_before_checks(engine, run, owner, environment):
                assert engine is workflow and run == rid and owner == record
                assert environment.candidate_source['seal'] == ref.seal
                raise StateConflict('Fixture stops after runtime is ready, before formal task checks')

            with monkeypatch.context() as stop:
                stop.setattr(candidate_initial_checks, 'run', stop_before_checks)
                with pytest.raises(StateConflict, match='runtime is ready, before formal task checks'):
                    await workflow._task(rid, task, base, plan, {'specification': {}})
            result = store.get(rid, start + '/result')
            result_ref, environment = await runtime.acquire(workflow, rid, record)
            assert result_ref == ref and result['status'] == 'completed'
            assert result['result'] == store.get(rid, 'candidate-environment/' + ref.id)
            assert workflow.artifacts.json(environment.resolution)['environment_hash'] == environment.fingerprint
        with store.connect() as db:
            commands = store.checkpoint_rows_db(db, rid, prefix=start + '/commands/')
        receipts = dict(commands)
        starts = {name: row for name, row in commands if not name.endswith('/cleanup')}
        assert len(starts) == (3 if case == 'known_failure' else 8)
        assert len(receipts) == 2 * len(starts)
        assert all(receipts[name + '/cleanup']['status'] == 'cleaned' and not Path(row['process']).exists()
                   for name, row in starts.items())
        assert store.get(rid, start)['status'] == 'started'
        assert log.read_text().splitlines() == ['old', 'new']

        async def forbidden(*args, **kwargs):
            pytest.fail('Known or blocked runtime results must not relaunch or reauthor')

        monkeypatch.setattr(workflow.environments, '_command', forbidden)
        monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
        if case == 'known_failure':
            with pytest.raises(StateConflict, match='do not replay'):
                await runtime.acquire(workflow, rid, record)
        else:
            assert await runtime.acquire(workflow, rid, record) == (ref, environment)
        assert log.read_text().splitlines() == ['old', 'new']
    assert candidates.record(failed_ref) == failed_candidate
    assert store.get(rid, 'develop/task/T1') == saved and not saved.get('checks') and not saved.get('commit')
    with pytest.raises(StateConflict, match='writer admission is not yet connected'):
        candidates.execution_binding(ref, [])


@pytest.mark.parametrize('interruption', [False, True])
async def test_initial_repair_known_conda_failure_closes_exact_task_once(tmp_path, monkeypatch, interruption):
    """A managed nonzero exit is terminal evidence, not authority to retry."""
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.recovery import RecoveryNeeded
    from auto_agents_2.util import digest

    workflow, rid, plan, base, old_ref, old_data, log, task, saved, key, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch, 'known_failure'))
    store = workflow.store
    runtime_key, terminal_key = key + '/environment-runtime/result', key + '/terminal-failure'
    task_key = 'develop/task/T1'
    origin = store.task_origin_state(rid)

    async def no_call(*args, **kwargs):
        pytest.fail('Known failed resolver cannot dispatch any native provider or check')

    def resume():
        engine = WorkflowEngine(workflow.project, agent=workflow.agent, sandbox=workflow.sandbox)
        monkeypatch.setattr(engine.environments, '_command', no_call)
        monkeypatch.setattr(engine, '_run_checks', no_call)
        return engine

    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    monkeypatch.setattr(workflow, '_run_checks', no_call)
    if interruption:
        # The exact real process/cleanup completed but its normal task consumer
        # was not yet entered; rebuild the Engine from existing project state.
        with pytest.raises(DependencyResolutionError):
            await runtime.acquire(workflow, rid, record)
        assert store.get(rid, runtime_key)['status'] == 'failed'
        assert store.get(rid, terminal_key) is None and store.get(rid, task_key) == saved
        workflow = resume()

    context = {'specification': {}}
    with pytest.raises(RecoveryNeeded) as first:
        await workflow._task(rid, task, base, plan, context)
    result = store.get(rid, runtime_key)
    terminal, rejected = store.get(rid, terminal_key), store.get(rid, task_key)
    assert first.value.failure.kind == 'environment'
    assert result['status'] == 'failed' and result['failure']['returncode'] == 1
    assert result['failure']['observation']['classification'] == 'declared_resolution'
    assert terminal['failure'] == first.value.failure.model_dump()
    assert terminal['updates'][task_key] == rejected
    assert rejected['phase'] == 'rejected' and rejected['candidate'] == saved['candidate']
    assert rejected['environment_failure'] == result['failure']['observation']
    assert all(not rejected.get(k) for k in ('checks', 'review', 'commit'))
    permit, cycle = (store.get(rid, record['inputs'][k]) for k in ('permit_key', 'cycle_key'))
    assert permit['phase'] == cycle['phase'] == 'completed'
    assert permit['outcome']['tasks']['T1']['status'] == 'failed' and cycle['outcomes'] == permit['outcome']
    progress = store.get(rid, 'automation/observations/T1/' + digest(saved['observation_id']))
    assert progress['approved'] is False and progress['phase'] == 'environment' and not progress['valid']
    assert store.task_origin_state(rid) == origin
    assert store.get(rid, key + '/terminal-success') is None
    assert store.get(rid, key + '/formal-checks/result') is None
    assert not workflow.authoring.candidates.record(ref).get('acceptance')
    assert workflow.authoring.candidates.record(old_ref) == old_data
    assert log.read_text().splitlines() == ['old', 'new']

    restarted = resume()
    with pytest.raises(RecoveryNeeded) as repeated:
        await restarted._task(rid, task, base, plan, context)
    assert repeated.value.failure == first.value.failure
    assert store.get(rid, runtime_key) == result and store.get(rid, terminal_key) == terminal
    assert log.read_text().splitlines() == ['old', 'new']

    corrupt = {**result, 'commands': 'corrupt'}
    with pytest.raises(StateConflict, match='candidate ownership is immutable'):
        store.checkpoint(rid, runtime_key, corrupt)
    assert store.get(rid, runtime_key) == result

    # Model damaged storage at the consumer read boundary. Keep the real
    # durable terminal and its write protection intact.
    read = restarted.store.checkpoint_get_db

    def damaged(db, run_id, name, *args, **kwargs):
        if run_id == rid and name == runtime_key:
            return corrupt
        return read(db, run_id, name, *args, **kwargs)

    monkeypatch.setattr(restarted.store, 'checkpoint_get_db', damaged)
    with pytest.raises(StateConflict, match='exact declared Conda failure and cleanup'):
        await restarted._task(rid, task, base, plan, context)
    assert store.get(rid, terminal_key) == terminal and store.get(rid, task_key) == rejected
    assert log.read_text().splitlines() == ['old', 'new']
