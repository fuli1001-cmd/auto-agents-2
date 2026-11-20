"""Actual delivery author scope refusal precedes all formal execution."""
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.delivery import RuntimeVerificationError
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, ImplementationResult


async def refused(tmp_path, monkeypatch, *, stop_after_authorization=True, stop_after_reservation=True, conflict=False):
    class Agent(CodingAgent):
        repair_calls = 0
        advanced = False
        async def _respond(self, stage, context, schema, workspace, rid, operation, fresh=False):
            if conflict and operation == 'final-review' and not self.advanced:
                self.advanced = True
                (project / 'calc.py').write_text('# user comment\ndef add(a,b): return 0\n')
                commit(project)
            if operation.startswith('delivery-repair/'):
                self.repair_calls += 1
                if self.repair_calls == 1:
                    return ImplementationResult(summary='actual outside-scope fixture edit',
                        changes=[Change(path='outside.py', content='retained illegal delta\n')])
                return ImplementationResult(summary='valid scoped correction after independent new permission',
                    changes=[Change(path='calc.py', content=('# user comment\n' if conflict else '# runtime corrected\n')
                        + 'def add(a,b): return a + b\n')])
            return await super()._respond(stage, context, schema, workspace, rid, operation, fresh)
    project = tmp_path / 'project'
    project.mkdir()
    workflow = engine(project, Agent())
    runtime, calls = workflow.delivery.runtime, []
    async def fail_once(*args):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeVerificationError([{'failure': 'controlled completed published runtime observation'}])
        return await runtime(*args)
    if conflict:
        from test_delivery import commit
        (project / 'calc.py').write_text('def add(a,b): raise NotImplementedError\n')
        commit(project)
    else:
        monkeypatch.setattr(workflow.delivery, 'runtime', fail_once)
    async def boundary(rid, error):
        raise error
    monkeypatch.setattr(workflow, '_wait_prerequisite', boundary)
    with pytest.raises(StateConflict, match='Delivery candidate scope refused'):
        await workflow.start(requirements_text='Addition')
    rid = workflow.store.current()['id']
    with workflow.store.connect() as db:
        rows = workflow.store.checkpoint_rows_db(db, rid,
            prefix='candidate/delivery-recheck/' if conflict else 'candidate/delivery-runtime/')
    matches = [(key, value) for key, value in rows if value.get('phase') == 'rejected' and value.get('scope_refusal')]
    assert len(matches) == 1
    if stop_after_authorization:
        def boundary(*args, **kwargs):
            raise StateConflict('Delivery scope successor authorized; fixture checkpoint before writer reservation')
        monkeypatch.setattr('auto_agents_2.candidate_delivery_successor.reserve', boundary)
    elif stop_after_reservation:
        async def boundary(*args, **kwargs):
            raise StateConflict('Delivery scope successor reserved; fixture checkpoint before writer')
        monkeypatch.setattr('auto_agents_2.candidate_delivery_successor.execute', boundary)
    return workflow, rid, matches[0], calls


async def test_delivery_scope_refusal_atomically_closes_old_permit_without_formal_execution(tmp_path, monkeypatch):
    workflow, rid, (key, pending), runtime_calls = await refused(tmp_path, monkeypatch)
    ref = CandidateRef.model_validate(pending['candidate'])
    data = workflow.authoring.candidates.record(ref)
    assert data['status'] == 'AUTHOR_SEALED' and data['writer']['status'] == 'cleaned'
    assert Path(ref.source, 'outside.py').read_text() == 'retained illegal delta\n'
    assert not (workflow.project / 'outside.py').exists()
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) is None
    assert not data.get('precheck') and not data.get('acceptance') and not data.get('gates')
    permit = workflow.store.get(rid, pending['permit'])
    assert permit['phase'] == 'completed' and permit['outcome']['status'] == 'rejected'
    assert permit['outcome']['reason_code'] == 'candidate_scope'
    assert workflow.store.get(rid, 'recovery/cycles/' + permit['cycle_id'])['outcomes'] == permit['outcome']
    assert workflow.store.get(rid, 'rounds/delivery')['round'] == 1
    calls = list(workflow.agent.calls)
    from auto_agents_2.candidate_delivery_refusal import require_rejected
    require_rejected(workflow, rid, key, pending)
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 1 and runtime_calls == [True]
    assert workflow.store.get(rid, key) == pending


async def test_delivery_scope_successor_gets_new_normal_permission_before_any_writer(tmp_path, monkeypatch):
    workflow, rid, (key, pending), runtime_calls = await refused(tmp_path, monkeypatch)
    old_permit = workflow.store.get(rid, pending['permit'])
    old_rounds = workflow.store.get(rid, 'rounds/delivery')
    with pytest.raises(StateConflict, match='successor authorized'):
        await workflow.start()
    authorized = workflow.store.get(rid, key + '/scope-successor-authorization')
    assert authorized['permit'] != pending['permit']
    permit = workflow.store.get(rid, authorized['permit'])
    assert permit['phase'] == 'started' and permit['action']['action'] == 'repair'
    assert permit['authority_failure']['evidence']['candidate_scope_refusal']['candidate'] == pending['candidate']
    assert workflow.store.get(rid, pending['permit']) == old_permit
    assert workflow.store.get(rid, 'rounds/delivery') == old_rounds
    assert workflow.agent.repair_calls == 1 and runtime_calls == [True]
    assert workflow.store.get(rid, key) == pending
    calls = list(workflow.agent.calls)
    with pytest.raises(StateConflict, match='successor authorized'):
        await workflow.start()
    assert workflow.store.get(rid, key + '/scope-successor-authorization') == authorized
    assert workflow.agent.calls == calls


@pytest.mark.parametrize('damage', ['cycle_missing', 'cycle_changed', 'inputs_corrupt', 'inputs_replaced'])
async def test_authorized_delivery_scope_successor_rechecks_frozen_input_and_cycle(tmp_path, monkeypatch, damage):
    workflow, rid, (key, pending), runtime_calls = await refused(tmp_path, monkeypatch)
    with pytest.raises(StateConflict, match='successor authorized'):
        await workflow.start()
    slot = key + '/scope-successor-authorization'
    authorized = workflow.store.get(rid, slot)
    budget = workflow.store.get(rid, 'rounds/delivery')
    old_permit = workflow.store.get(rid, pending['permit'])
    if damage.startswith('cycle'):
        changed_key = authorized['cycle_key']
        changed = None if damage == 'cycle_missing' else {**authorized['cycle'], 'newer': True}
        workflow.store.checkpoint(rid, changed_key, changed)
    elif damage == 'inputs_corrupt':
        ref = authorized['inputs']
        (workflow.artifacts.root / ref['hash'][:2] / ref['hash']).write_bytes(b'corrupted frozen authorization input')
        changed_key, changed = slot, authorized
    else:
        replacement = workflow.artifacts.put({'newer': 'different input'}, 'delivery_scope_successor_input')
        changed_key, changed = slot, {**authorized, 'inputs': replacement}
        workflow.store.checkpoint(rid, changed_key, changed)
    calls = list(workflow.agent.calls)
    with pytest.raises(StateConflict):
        await workflow.start()
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 1
    assert workflow.store.get(rid, changed_key) == changed
    assert workflow.store.get(rid, pending['permit']) == old_permit
    assert workflow.store.get(rid, key) == pending
    assert workflow.store.get(rid, 'rounds/delivery') == budget and runtime_calls == [True]


@pytest.mark.parametrize('damage', [None, 'answers', 'budget'])
async def test_scope_successor_permit_issuance_rechecks_frozen_input_inside_transaction(tmp_path, monkeypatch, damage):
    import contextvars

    workflow, rid, (key, pending), _ = await refused(tmp_path, monkeypatch)
    apply = workflow.store.apply_decision
    attempts = []
    def before_transaction(run, receipt, request, result, actor, guards, updates, *args, **kwargs):
        candidates = [(name, row) for name, row in updates.items() if name.startswith('recovery/permits/')
                      and row.get('authority_failure', {}).get('step') == 'delivery_candidate_scope']
        if candidates:
            attempts.append(candidates[0][0])
            if damage == 'answers':
                def external():
                    question = workflow.store.request(rid, 'clarify/extra-scope-source/0', 'New requirement?', 'a' * 64)
                    workflow.store.answer(question['id'], 'Preserve this new requirement', question['artifact_hash'])
                    assert workflow.store.submitted_answers(rid)
                contextvars.Context().run(external)
            elif damage == 'budget':
                contextvars.Context().run(workflow.store.checkpoint, rid, 'rounds/new-origin', {'round': 1})
        return apply(run, receipt, request, result, actor, guards, updates, *args, **kwargs)
    monkeypatch.setattr(workflow.store, 'apply_decision', before_transaction)
    with pytest.raises(StateConflict, match='successor authorized' if damage is None else 'changed'):
        await workflow.start()
    assert len(attempts) == 1
    authorization_key = key + '/scope-successor-authorization'
    if damage:
        assert workflow.store.get(rid, attempts[0]) is None
        assert workflow.store.get(rid, authorization_key + '/issued') is None
        assert workflow.store.get(rid, authorization_key)['phase'] == 'authorizing'
        assert workflow.store.get(rid, 'recovery/delivery-action') == pending['permit']
        assert workflow.store.get(rid, 'rounds/delivery')['round'] == 1
    else:
        authorization = workflow.store.get(rid, authorization_key)
        issued = workflow.store.get(rid, authorization_key + '/issued')
        assert authorization['issued'] == issued
        assert authorization['permit_record'] == {**issued['permit_record'], 'phase': 'started'}
        assert authorization['cycle'] == issued['cycle']
    assert workflow.agent.repair_calls == 1 and workflow.store.get(rid, key) == pending



async def test_delivery_scope_successor_reserves_next_round_once_and_preserves_bad_source(tmp_path, monkeypatch):
    workflow, rid, (key, pending), runtime_calls = await refused(tmp_path, monkeypatch, stop_after_authorization=False)
    old_permit = workflow.store.get(rid, pending['permit'])
    bad = CandidateRef.model_validate(pending['candidate'])
    old_record = workflow.authoring.candidates.record(bad)
    with pytest.raises(StateConflict, match='successor reserved'):
        await workflow.start()
    authorization = workflow.store.get(rid, key + '/scope-successor-authorization')
    from auto_agents_2.util import digest
    successor_key = key + '/scope-successor/' + digest(authorization['permit'])
    successor = workflow.store.get(rid, successor_key)
    assert successor['spec']['generation'] == successor['reserved_budget']['round'] == 2
    assert successor['permit'] == authorization['permit'] != pending['permit']
    assert successor['parent'] == pending['parent'] and successor['spec']['allowed_paths'] == pending['spec']['allowed_paths']
    assert not successor.get('candidate') and workflow.agent.repair_calls == 1
    assert workflow.store.get(rid, 'rounds/delivery')['round'] == 2
    assert workflow.store.get(rid, pending['permit']) == old_permit
    assert workflow.store.get(rid, key) == pending and workflow.authoring.candidates.record(bad) == old_record
    assert Path(bad.source, 'outside.py').read_text() == 'retained illegal delta\n'
    assert not Path(successor['integration'], 'outside.py').exists()
    calls = list(workflow.agent.calls)
    with pytest.raises(StateConflict, match='successor reserved'):
        await workflow.start()
    assert workflow.agent.calls == calls and workflow.store.get(rid, successor_key) == successor
    assert workflow.store.get(rid, 'rounds/delivery')['round'] == 2 and runtime_calls == [True]



async def test_real_delivery_scope_refusal_then_scoped_successor_passes_all_gates(tmp_path, monkeypatch):
    workflow, rid, (old_key, pending), runtime_calls = await refused(tmp_path, monkeypatch,
        stop_after_authorization=False, stop_after_reservation=False)
    old_permit = workflow.store.get(rid, pending['permit'])
    old_candidate = workflow.authoring.candidates.record(CandidateRef.model_validate(pending['candidate']))
    result = await workflow.start()
    assert result['status'] == 'SUCCEEDED'
    assert workflow.agent.repair_calls == 2 and workflow.store.get(rid, 'rounds/delivery')['round'] == 2
    assert (workflow.project / 'calc.py').read_text().startswith('# runtime corrected')
    assert not (workflow.project / 'outside.py').exists()
    assert workflow.store.get(rid, pending['permit']) == old_permit
    assert workflow.authoring.candidates.record(CandidateRef.model_validate(pending['candidate'])) == old_candidate
    assert Path(pending['candidate']['source'], 'outside.py').read_text() == 'retained illegal delta\n'
    from auto_agents_2.util import digest
    authorization = workflow.store.get(rid, old_key + '/scope-successor-authorization')
    key = old_key + '/scope-successor/' + digest(authorization['permit'])
    successor = workflow.store.get(rid, key)
    assert successor['phase'] == 'published'
    data = workflow.authoring.candidates.record(CandidateRef.model_validate(successor['candidate']))
    assert data['status'] == 'INTEGRATED' and data['writer']['status'] == 'cleaned'
    assert set(data['gates']) >= {'formal_checks', 'final_review'}
    assert workflow.store.get(rid, authorization['permit'])['outcome']['status'] == 'verified'
    assert runtime_calls == [True, True]


@pytest.mark.parametrize('boundary', ['author', 'acceptance', 'handoff', 'publication'])
async def test_delivery_scope_successor_reconciles_exact_completed_boundary_without_new_author(tmp_path, monkeypatch, boundary):
    import asyncio

    from auto_agents_2.review_evidence import ReviewEvidence
    workflow, rid, (old_key, pending), _ = await refused(tmp_path, monkeypatch,
        stop_after_authorization=False, stop_after_reservation=False)
    interrupted = []
    if boundary == 'author':
        original = workflow.authoring.generate
        async def cut(spec, *args, **kwargs):
            value = await original(spec, *args, **kwargs)
            if spec.contracts.get('delivery_scope_successor'):
                interrupted.append(value)
                raise asyncio.CancelledError('known author before consumer')
            return value
        target, name = workflow.authoring, 'generate'
    elif boundary in {'acceptance', 'handoff'}:
        target = workflow.authoring.candidates if boundary == 'acceptance' else workflow.workspaces
        name = 'accept' if boundary == 'acceptance' else 'handoff_candidate'
        original = getattr(target, name)
        def cut(*args, **kwargs):
            value = original(*args, **kwargs)
            if workflow.agent.repair_calls == 2 and not interrupted:
                interrupted.append(value)
                raise asyncio.CancelledError('known ' + boundary)
            return value
    else:
        target, name = ReviewEvidence, 'complete'
        original = ReviewEvidence.complete
        def cut(self, run, consumer, checks, **kwargs):
            value = original(self, run, consumer, checks, **kwargs)
            if any(isinstance(row, dict) and row.get('scope_successor') and row.get('phase') == 'published'
                   for row in (kwargs.get('updates') or {}).values()):
                interrupted.append(value)
                raise asyncio.CancelledError('published successor before delivery consumer')
            return value
    monkeypatch.setattr(target, name, cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start()
    monkeypatch.setattr(target, name, original)
    budget = workflow.store.get(rid, 'rounds/delivery')
    assert budget['round'] == 2 and workflow.agent.repair_calls == 2
    assert (await workflow.start())['status'] == 'SUCCEEDED'
    assert workflow.agent.repair_calls == 2 and workflow.store.get(rid, 'rounds/delivery') == budget
    assert len(interrupted) == 1 and workflow.store.get(rid, old_key) == pending
    assert Path(pending['candidate']['source'], 'outside.py').read_text() == 'retained illegal delta\n'


@pytest.mark.parametrize('damage', ['answers', 'old_source', 'cycle'])
async def test_delivery_scope_successor_final_store_cas_preserves_newer_inputs(tmp_path, monkeypatch, damage):
    from auto_agents_2.review_evidence import ReviewEvidence
    workflow, rid, (old_key, pending), _ = await refused(tmp_path, monkeypatch,
        stop_after_authorization=False, stop_after_reservation=False)
    complete = ReviewEvidence.complete
    changed = []
    def before_transaction(self, run, key, checks, **kwargs):
        rows = [(name, row) for name, row in (kwargs.get('updates') or {}).items()
                if isinstance(row, dict) and row.get('scope_successor') and row.get('phase') == 'published']
        if rows:
            current_key, current = rows[0]
            if damage == 'answers':
                question = workflow.store.request(rid, 'clarify/successor-final-cas/0', 'Concurrent requirement?', 'b' * 64)
                workflow.store.answer(question['id'], 'Retain additional requirement', question['artifact_hash'])
                assert workflow.store.submitted_answers(rid)
            elif damage == 'old_source':
                Path(pending['candidate']['source'], 'operator.txt').write_text('preserve concurrent failed-source edit')
            else:
                cycle_key = 'recovery/cycles/' + workflow.store.get(rid, current['permit'])['cycle_id']
                cycle = workflow.store.get(rid, cycle_key)
                workflow.store.checkpoint(rid, cycle_key, {**cycle, 'newer': True})
            changed.append((current_key, workflow.store.get(rid, current_key)))
        return complete(self, run, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, 'complete', before_transaction)
    with pytest.raises(StateConflict):
        await workflow.start()
    assert changed and workflow.store.get(rid, changed[0][0]) == changed[0][1]
    assert changed[0][1]['phase'] != 'published' and workflow.agent.repair_calls == 2
    assert workflow.store.get(rid, 'rounds/delivery')['round'] == 2
    assert workflow.store.get(rid, old_key) == pending
    if damage == 'old_source':
        assert Path(pending['candidate']['source'], 'operator.txt').read_text() == 'preserve concurrent failed-source edit'


async def test_scope_successor_git_ff_before_integrated_save_recovers_without_repeat_git(tmp_path, monkeypatch):
    import asyncio

    import auto_agents_2.workspace as workspace_module
    workflow, rid, _, _ = await refused(tmp_path, monkeypatch,
        stop_after_authorization=False, stop_after_reservation=False)
    candidates = workflow.authoring.candidates
    save = candidates._save
    captured = []
    def cut(ref, data):
        if data.get('status') == 'INTEGRATED' and data['spec']['contracts'].get('delivery_scope_successor'):
            target = Path(data['handoff_receipt']['target'])
            assert workspace_module.git(target, 'rev-parse', 'HEAD') == data['commit']
            captured.append((ref, data))
            raise asyncio.CancelledError('actual FF done before INTEGRATED/completed receipt save')
        return save(ref, data)
    monkeypatch.setattr(candidates, '_save', cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start()
    monkeypatch.setattr(candidates, '_save', save)
    ref, after = captured[0]
    retained = candidates.record(ref)
    assert retained['status'] == 'COMMITTED' and retained.get('handoff_intent') and not retained.get('handoff_receipt')
    target = Path(after['handoff_receipt']['target'])
    git = workspace_module.git
    def no_repeat(work, *args, **kwargs):
        assert Path(work) != target or 'merge' not in args, 'known FF must not execute Git merge again'
        return git(work, *args, **kwargs)
    monkeypatch.setattr(workspace_module, 'git', no_repeat)
    calls = list(workflow.agent.calls)
    assert (await workflow.start())['status'] == 'SUCCEEDED'
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 2
    assert workflow.store.get(rid, 'rounds/delivery')['round'] == 2


@pytest.mark.parametrize('damage', ['report', 'log', 'environment', 'verifier_key', 'authority', 'metadata'])
async def test_accepted_scope_successor_revalidates_actual_evidence_without_execution(tmp_path, monkeypatch, damage):
    import asyncio

    from auto_agents_2.util import digest
    workflow, rid, (old_key, _), _ = await refused(tmp_path, monkeypatch,
        stop_after_authorization=False, stop_after_reservation=False)
    candidates = workflow.authoring.candidates
    accept = candidates.accept
    captured = []
    def cut(ref, *args, **kwargs):
        value = accept(ref, *args, **kwargs)
        if candidates.record(ref)['spec']['contracts'].get('delivery_scope_successor'):
            captured.append(ref)
            raise asyncio.CancelledError('accepted candidate before private commit')
        return value
    monkeypatch.setattr(candidates, 'accept', cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start()
    monkeypatch.setattr(candidates, 'accept', accept)
    authorization = workflow.store.get(rid, old_key + '/scope-successor-authorization')
    key = old_key + '/scope-successor/' + digest(authorization['permit'])
    pending = workflow.store.get(rid, key)
    ref = captured[0]
    data = candidates.record(ref)
    assert data['status'] == 'ACCEPTED' and not data.get('commit')
    final = pending['final']
    changed_key = None
    if damage in {'report', 'log'}:
        artifact = final['checks'][0]['report'] if damage == 'report' else final['checks'][0]['logs'][0]
        path = workflow.artifacts.root / artifact['hash'][:2] / artifact['hash']
        path.write_bytes(b'corrupted actual final evidence')
    elif damage == 'environment':
        changed_key = 'candidate-environment/' + ref.id
        completion = workflow.store.get(rid, changed_key)
        raw = completion['environment']
        resolution = workflow.artifacts.put({'version': 1, 'environment_hash': raw['fingerprint'],
            'packages': [{'name': 'EXAMPLE_SYNTHETIC_PACKAGE', 'version': 'different'}]}, 'environment_resolution')
        changed = {**completion, 'environment': {**raw, 'resolution': resolution}}
        workflow.store.checkpoint(rid, changed_key, changed)
        # Coherent wrapper replacement still cannot certify different runtime facts.
        workflow.store.checkpoint(rid, key, {**pending, 'environment_completion': changed})
    elif damage == 'verifier_key':
        from auto_agents_2.candidate_workspace import execution_scope
        from auto_agents_2.environment import Environment
        gate = workflow.artifacts.json(data['gates']['formal_checks'])
        checked = workflow.artifacts.json(gate['evidence'][0])
        raw = pending['environment_completion']['environment']
        environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
        from auto_agents_2.models import parse_plan
        plan = parse_plan(workflow.store.get(rid, 'plan'))
        commands = workflow._candidate_checks(plan, Path(ref.source))
        binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
        with execution_scope(binding, candidates):
            identity = workflow._verification_operation(rid, commands, Path(ref.source), environment)
        changed_key = 'candidate-verification/' + digest([checked['binding'], identity])
        original = workflow.store.get(rid, changed_key)
        assert original and original['checks'] == final['checks']
        workflow.store.checkpoint(rid, changed_key + '-moved', original)
        workflow.store.checkpoint(rid, changed_key, None)
    elif damage == 'authority':
        changed_key = 'authority/reviews/' + digest(final['review'])
        assert workflow.store.get(rid, changed_key)
        workflow.store.checkpoint(rid, changed_key, None)
    else:
        receipt = workflow.artifacts.json(data['acceptance'])
        different = workflow.artifacts.put({**pending['metadata'], 'summary': 'different accepted metadata'}, 'accepted_candidate_metadata')
        changed = {**data, 'acceptance': workflow.artifacts.put({**receipt, 'metadata': different}, 'candidate_acceptance')}
        changed_key = candidates._key(ref.id)
        workflow.store.checkpoint(rid, changed_key, changed)
    before = workflow.store.get(rid, changed_key) if changed_key else None
    calls, budget = list(workflow.agent.calls), workflow.store.get(rid, 'rounds/delivery')
    with pytest.raises(StateConflict):
        await workflow.start()
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 2
    assert workflow.store.get(rid, 'rounds/delivery') == budget
    assert workflow.store.get(rid, key)['phase'] == 'sealed'
    if changed_key:
        assert workflow.store.get(rid, changed_key) == before
