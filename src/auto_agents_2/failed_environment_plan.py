"""Controlled activation postimages for an independently reviewed failed-source plan."""
from pathlib import Path

from .faults import StateConflict
from .review_authority import source_identity
from .util import digest


def snapshots(journal):
    return [row for row in journal.get('snapshots', {}).values() if row.get('failed_environment_source')]


def _origins(store, db, rid):
    return {'origins': store.checkpoint_get_db(db, rid, 'task_origins', {}), 'budgets': {
        key.removeprefix('rounds/'): value for key, value in store.checkpoint_rows_db(db, rid, prefix='rounds/')
        if key != 'rounds/delivery'}}


def _get(store, db, rid, key):
    return store._submitted_answers(db, rid) if key == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, key)


def journal_identity(journal):
    return digest({**{key: value for key, value in journal.items() if key != 'handoff_completed'}, 'phase': 'prepared'})


def validate_activation(store, db, rid, journal):
    from .candidate_environment_failure import require_owner
    for snapshot in snapshots(journal):
        binding = snapshot['failed_environment_source']
        owner = store.checkpoint_get_db(db, rid, binding['owner'])
        if journal['phase'] == 'activated':
            require_owner(store, db, rid, binding)
            continue
        active = store.checkpoint_get_db(db, rid, 'recovery/active')
        permit_key = snapshot.get('failed_environment_permit_key')
        permit = store.checkpoint_get_db(db, rid, permit_key or '')
        if (owner != snapshot.get('failed_environment_owner') or active != snapshot.get('failed_environment_active')
                or not active or active.get('permit') != permit_key
                or permit != snapshot.get('failed_environment_permit') or not permit
                or permit.get('phase') != 'started' or permit.get('action', {}).get('action') != 'plan_patch'
                or permit.get('authority_failure') != active['failure']
                or active['failure']['evidence'].get('candidate_environment_failure') != binding):
            raise StateConflict('Failed-source plan activation lost its exact reviewed owner/active/permit')
        require_owner(store, db, rid, binding)


def record_activation(store, db, rid, journal, journal_key, before_keys):
    for snapshot in snapshots(journal):
        binding = snapshot['failed_environment_source']
        owner = store.checkpoint_get_db(db, rid, binding['owner'])
        keys = set(before_keys) | set(owner.get('controls', {})) | {
            'plan', 'plan_revision/current', 'task_origins', 'develop/done', 'authority/accepted/plan',
            'authority/correction', 'recovery/active', snapshot['failed_environment_permit_key'],
            'replanning/pending', 'replanning/progress',
            'recovery/count/' + snapshot['failed_environment_active']['failure']['id'],
            'recovery/budgets/diagnosis/' + snapshot['failed_environment_active']['failure']['origin_id'],
            'recovery/diagnosis/' + snapshot['failed_environment_active']['failure']['id']}
        for task in journal['plan']['tasks']:
            keys.update(('develop/task/' + task['id'], 'task_state/' + task['id']))
        keys.discard(binding['owner'])
        keys.discard(journal_key)
        keys.discard('plan_revision/pending-handoff')
        value = {'version': 1, 'journal': journal_key, 'journal_hash': journal_identity(journal),
            'snapshot': snapshot, 'before_owner': owner,
            'postimages': {key: _get(store, db, rid, key) for key in keys},
            'authority_sources': source_identity(lambda key: _get(store, db, rid, key)),
            'origin_state': _origins(store, db, rid)}
        store._put(db, rid, binding['owner'], {**owner, 'phase': 'plan_activated', 'plan_activation': value, 'controls': {}})


def require_owner(store, db, rid, binding, owner):
    from .candidate_environment_failure import require_diagnosis_source
    from .candidate_workspace import CandidateWorkspace
    from .plan_candidates import validate_integrated_source
    value = owner.get('plan_activation', {})
    journal = store.checkpoint_get_db(db, rid, value.get('journal', ''), {})
    expected = {**value.get('postimages', {}), **owner.get('controls', {})}
    if (value.get('version') != 1 or value.get('snapshot', {}).get('failed_environment_source') != binding
            or value.get('before_owner') != value.get('snapshot', {}).get('failed_environment_owner')
            or {key: item for key, item in owner.items() if key not in {'phase', 'plan_activation', 'controls'}}
                != {key: item for key, item in value.get('before_owner', {}).items() if key not in {'phase', 'controls'}}
            or journal.get('phase') != 'activated' or journal_identity(journal) != value.get('journal_hash')
            or any(_get(store, db, rid, key) != item for key, item in expected.items())
            or source_identity(lambda key: _get(store, db, rid, key)) != value.get('authority_sources')
            or _origins(store, db, rid) != value.get('origin_state')):
        raise StateConflict('Failed-source plan continuation changed outside its exact activation postimages')
    require_diagnosis_source(CandidateWorkspace(store, None), binding)
    if journal.get('handoff_completed'):
        validate_integrated_source(store, rid, journal, Path(journal['integration']))
    elif store.checkpoint_get_db(db, rid, 'plan_revision/pending-handoff') != {
            'journal': value['journal'], 'candidate': journal['candidate'], 'commit': journal['candidate_commit']}:
        raise StateConflict('Activated failed-source plan lost its pending Git handoff')
    return owner


def validate_updates(store, db, rid, binding, owner, updates, dispatch):
    value = owner['plan_activation']
    journal = store.checkpoint_get_db(db, rid, value['journal'])
    if not journal.get('handoff_completed'):
        if not dispatch and all(store.checkpoint_get_db(db, rid, key) == after for key, after in updates.items()):
            return  # Exact no-op while ordinary resume reconciles the owned Git handoff.
        raise StateConflict('Failed-source plan action cannot complete or dispatch before exact Git handoff')
    snapshot = value['snapshot']
    old_key, old_permit = snapshot['failed_environment_permit_key'], snapshot['failed_environment_permit']
    active = snapshot['failed_environment_active']
    failure = active['failure']
    cycle_id = digest([failure['origin_id'], failure['id'], active['attempt']])
    cycle_key = 'recovery/cycles/' + cycle_id
    followup_key = 'recovery/permits/' + digest([cycle_id, 'patch-followup'])
    before_cycle = store.checkpoint_get_db(db, rid, cycle_key)
    before_followup = store.checkpoint_get_db(db, rid, followup_key)
    after_followup = updates.get(followup_key)
    old_completion = updates.get(old_key)
    if old_permit['cycle_id'] != cycle_id or old_permit['owner'] != failure['origin_id']:
        raise StateConflict('Failed-source plan cycle identity changed')
    if dispatch:
        task_keys = {'develop/task/' + task for task in journal['affected']}
        current_active = store.checkpoint_get_db(db, rid, 'recovery/active')
        completed_key = f"recovery/completed/{failure['id']}/{active['attempt']}"
        expected_completed = ({**current_active, 'phase': 'dispatched',
            'legacy_pending': store.checkpoint_get_db(db, rid, 'replanning/pending'),
            'previous_tasks': {key: store.checkpoint_get_db(db, rid, key) for key in task_keys}}
            if current_active else None)
        if (not current_active or current_active.get('permit') != followup_key
                or current_active.get('patch_permit') != old_key
                or {key for key in updates if key.startswith('develop/task/')} != task_keys
                or any(key.startswith('task_state/') for key in updates)
                or {key for key in updates if key.startswith('recovery/permits/')} != {followup_key}
                or not before_followup or updates.get(followup_key) != {**before_followup, 'phase': 'started',
                    'outcome': {'expected_tasks': sorted(journal['affected']), 'tasks': {}}}
                or updates.get(cycle_key) != {**before_cycle, 'phase': 'verifying'}
                or 'recovery/active' not in updates or updates['recovery/active'] is not None
                or updates.get(completed_key) != expected_completed
                or 'replanning/pending' not in updates or updates['replanning/pending'] is not None):
            raise StateConflict('Failed-source plan dispatch requires its complete exact consumer/permit/cycle/active write set')
    for key, after in updates.items():
        if key.startswith('recovery/permits/'):
            if key == old_key:
                ignored = {'phase', 'outcome', 'outcome_hash'}
                if ({k: v for k, v in after.items() if k not in ignored} != {k: v for k, v in old_permit.items() if k not in ignored}
                        or after.get('phase') != 'completed' or after.get('outcome') != {
                            'status': 'applied', 'plan_revision': journal['base_revision'] + 1}):
                    raise StateConflict('Failed-source plan completion changed its original permit')
            else:
                selected = set(after.get('action', {}).get('task_ids', []))
                transition = after.get('authority_transition', {})
                if (after.get('action', {}).get('action') != 'repair' or selected != set(journal['affected'])
                        or key != followup_key or after.get('cycle_id') != cycle_id or after.get('owner') != failure['origin_id']
                        or after.get('source_hash') != _integration_hash(journal)
                        or after.get('plan_hash') != digest(journal['plan'])
                        or after.get('authority_sources') != value['authority_sources']
                        or after.get('authority_failure') != snapshot['failed_environment_active']['failure']
                        or transition.get('journal') != value['journal']
                        or transition.get('before') != binding['authority_sources'] or transition.get('after') != value['authority_sources']
                        or after.get('task_scopes') != {task['id']: task['allowed_paths'] for task in journal['plan']['tasks'] if task['id'] in selected}):
                    raise StateConflict('Failed-source plan followup lost its independently reviewed transition')
                if before_followup is None:
                    if (after.get('phase') != 'reserved' or after.get('outcome') != {} or after.get('outcome_hash') != ''
                            or store.checkpoint_get_db(db, rid, old_key, {}).get('outcome') != {
                                'status': 'applied', 'plan_revision': journal['base_revision'] + 1}
                            or store.checkpoint_get_db(db, rid, old_key, {}).get('phase') != 'completed'):
                        raise StateConflict('Plan followup requires the completed original plan permit and one reservation')
                else:
                    expected_start = {**before_followup, 'phase': 'started'}
                    expected_dispatch = {**expected_start, 'outcome': {'expected_tasks': sorted(journal['affected']), 'tasks': {}}}
                    allowed = (expected_dispatch,) if dispatch else (before_followup, expected_start)
                    if after not in allowed or before_followup.get('phase') not in {'reserved', 'started'}:
                        raise StateConflict('Plan followup cannot consume another action or arbitrary outcome')
        if key == 'recovery/active' and after is not None:
            old = snapshot['failed_environment_active']
            if (after.get('failure') != old['failure'] or after.get('attempt') != old['attempt']
                    or after.get('patch_permit') not in (None, old_key)):
                raise StateConflict('Failed-source plan active responsibility changed')
        if key.startswith(('develop/task/', 'task_state/')):
            if not dispatch or key not in value['postimages']:
                raise StateConflict('Failed-source plan cannot refresh an unrelated consumer')
            before = value['postimages'][key]
            if key.startswith('task_state/'):
                expected = before
            else:
                permit_key = after.get('recovery_permit')
                permit = updates.get(permit_key, store.checkpoint_get_db(db, rid, permit_key or '', {}))
                if (permit_key != followup_key or key.removeprefix('develop/task/') not in journal['affected']
                        or permit.get('phase') != 'started' or permit.get('outcome') != {
                        'expected_tasks': sorted(journal['affected']), 'tasks': {}}):
                    raise StateConflict('Failed-source plan dispatch lacks its exact unused followup permit')
                expected = {**before, 'recovery_permit': permit_key}
            if after != expected:
                raise StateConflict('Failed-source plan dispatch changed its activated consumer')
        if key.startswith('recovery/cycles/'):
            if key != cycle_key or not before_cycle:
                raise StateConflict('Failed-source plan cannot mutate an unrelated recovery cycle')
            if old_completion:
                expected_cycle = {**before_cycle, 'phase': 'completed', 'outcomes': old_completion['outcome']}
            elif after_followup and before_followup is None:
                grant = _followup_grant(before_cycle, after_followup, journal, failure)
                expected_cycle = {**before_cycle, 'phase': 'reserved',
                    'permits': [*before_cycle['permits'], followup_key], 'human_grant': grant}
            elif dispatch and after_followup:
                expected_cycle = {**before_cycle, 'phase': 'verifying'}
            else:
                expected_cycle = before_cycle
            if after != expected_cycle:
                raise StateConflict('Failed-source plan cycle differs from its exact completion/reservation/dispatch step')
    if old_completion and updates.get(cycle_key) != {**before_cycle, 'phase': 'completed', 'outcomes': old_completion['outcome']}:
        raise StateConflict('Plan permit completion must publish its matching cycle atomically')
    if after_followup and before_followup is None and cycle_key not in updates:
        raise StateConflict('Plan followup reservation must retain its matching cycle')


def _integration_hash(journal):
    from .workspace import tree_hash
    return tree_hash(Path(journal['integration']))


def _followup_grant(cycle, permit, journal, failure):
    grant = dict(cycle.get('human_grant', {}))
    scoped = [task for task in journal['plan']['tasks'] if task['id'] in permit['action']['task_ids']]
    scope_hash = digest([scoped, failure.get('evidence', {}).get('allowed_paths', [])])
    if permit['actor'] == 'human':
        if grant.get('scope_hash') == scope_hash and grant.get('dispatch', 0) > 0:
            grant['dispatch'] -= 1
        else:
            grant = {'scope_hash': scope_hash, 'diagnosis': 2, 'dispatch': 0}
    return grant


def publish_controls(store, db, rid, binding, owner, updates):
    controls = {**owner.get('controls', {})}
    for key in updates:
        if key in {'recovery/active', 'replanning/pending'} or key.startswith(('recovery/permits/', 'recovery/cycles/', 'develop/task/', 'task_state/')):
            controls[key] = store.checkpoint_get_db(db, rid, key)
    store._put(db, rid, binding['owner'], {**owner, 'controls': controls})
