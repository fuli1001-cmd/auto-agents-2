"""Exact inputs for a dispatched historical successor inspection, never an author."""
import re
import stat
from pathlib import Path

from .candidate_workspace import CandidateRef, collect, directory_identity
from .faults import StateConflict
from .models import parse_plan
from .plan_revision import descendants
from .review_authority import source_identity
from .safe_files import read_regular
from .skill_origin import observe_git
from .util import digest
from .workspace import CandidateGit, path_allowed, source_manifest, source_manifest_hash


def inputs(engine, rid, task, base, plan, saved):
    store = engine.store
    old = saved.get('previous_evidence', {})
    old_commit = old.get('commit', '')
    if (saved.get('phase') != 'reverify' or any(saved.get(name) for name in
            ('output_protocol', 'candidate', 'workspace', 'source_hash', 'implementation', 'patch', 'commit'))
            or any(old.get(name) for name in ('output_protocol', 'candidate', 'workspace', 'patch'))
            or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', old_commit)
            or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', base)
            or store.get(rid, 'develop/task/' + task.id) != saved
            or parse_plan(store.get(rid, 'plan')) != plan
            or next((row for row in plan.tasks if row.id == task.id), None) != task):
        raise StateConflict('Historical successor inspection needs an exact commit-only retained acceptance')
    permit_key = saved.get('recovery_permit')
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={'repair'})
    if not permit:
        raise StateConflict('Historical successor inspection lacks its dispatched repair obligation')
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    cycle = store.get(rid, cycle_key, {})
    completed_key = f"recovery/completed/{cycle.get('failure_id')}/{cycle.get('observation')}"
    completed = store.get(rid, completed_key, {})
    selected = permit['action'].get('task_ids', [])
    task_key, state_key = 'develop/task/' + task.id, 'task_state/' + task.id
    state = store.get(rid, state_key, {})
    if (permit.get('phase') != 'started' or permit.get('plan_hash') != digest(plan.model_dump())
            or completed.get('phase') != 'dispatched' or completed.get('permit') != permit_key
            or completed.get('decision') != permit['action']
            or completed.get('previous_tasks', {}).get(task_key) != old
            or completed.get('failure') != permit.get('authority_failure')
            or saved.get('observation_id') != ['recheck', cycle.get('failure_id'), cycle.get('observation'), task.id]
            or task.id in selected or task.id not in descendants(plan, selected)
            or task.id not in permit.get('outcome', {}).get('expected_tasks', [])
            or task.id in permit.get('outcome', {}).get('tasks', {})
            or state.get('implementation') != 'accepted' or state.get('evidence') != 'stale'
            or saved.get('revision') != state.get('revision') or len(selected) != 1):
        raise StateConflict('Historical readonly obligation differs from its exact dependency invalidation receipt')
    target = selected[0]
    producer = store.get(rid, 'develop/task/' + target, {})
    result = permit.get('outcome', {}).get('tasks', {}).get(target, {})
    if (result.get('status') != 'verified' or result.get('commit') != producer.get('commit')
            or result.get('source_hash') != producer.get('source_hash')
            or producer.get('recovery_permit') != permit_key or producer.get('output_protocol') != 'workspace-files-v1'
            or producer.get('review', {}).get('approved') is not True or target not in store.get(rid, 'develop/done', [])):
        raise StateConflict('Historical inspection must follow the actual completed scoped repair')
    predecessor_ref = CandidateRef.model_validate(producer['candidate'])
    accepted = engine.authoring.candidates.execution_state(predecessor_ref)
    target_task = next(row for row in plan.tasks if row.id == target)
    target_state = store.get(rid, 'task_state/' + target, {})
    spec = accepted['spec']
    receipt = engine.authority.receipt(rid, producer['review'])
    review_key = 'develop/task/' + target + '/candidate-review/' + digest([
        predecessor_ref.seal, producer.get('observation_id'), permit_key])
    if (accepted.get('commit') != result['commit'] or not accepted.get('acceptance')
            or predecessor_ref.run != rid or accepted.get('ref') != predecessor_ref.model_dump()
            or target_state.get('implementation') != 'accepted' or target_state.get('evidence') != 'valid'
            or spec['run'] != rid or spec['task'] != target or spec['origin'] != (target_task.origin_id or target)
            or spec['allowed_paths'] != target_task.allowed_paths or permit['task_scopes'].get(target) != target_task.allowed_paths
            or spec['contracts'].get('task') != digest(target_task.model_dump())
            or spec['contracts'].get('plan') != digest(plan.model_dump()) or spec['contracts'] != producer.get('contracts')
            or not engine.authority.reusable(rid, producer['review']) or receipt.get('operation') != review_key
            or receipt.get('basis', {}).get('scope') != 'implementation'
            or receipt['basis'].get('source_hash') != producer['source_hash']
            or receipt['basis'].get('source_identity') != engine.authority.identity(rid)):
        raise StateConflict('Historical inspection predecessor lacks its real candidate acceptance')
    reviewed = engine.artifacts.json(engine.artifacts.json(accepted['gates']['implementation_review'])['evidence'][0])
    checked = engine.artifacts.json(engine.artifacts.json(accepted['gates']['formal_checks'])['evidence'][0])
    if (reviewed.get('result') != producer['review'] or checked.get('checks') != producer.get('checks')
            or checked.get('binding', {}).get('candidate') != producer['candidate']):
        raise StateConflict('Historical inspection predecessor evidence differs from its accepted gates')
    integration = store.root / 'worktrees' / rid / 'integration'
    if (integration != integration.resolve() or not integration.is_dir()
            or observe_git(integration, 'rev-parse', '--show-toplevel') != str(integration)):
        raise StateConflict('Historical inspection integration is not the exact clean controller baseline')
    controller = CandidateGit(engine.project, integration, store.root / 'candidate-control' / rid / 'legacy-inspection-observer')
    if (Path(observe_git(integration, 'rev-parse', '--path-format=absolute', '--git-common-dir')) != controller.git_dir
            or observe_git(integration, 'rev-parse', 'HEAD') != base
            or observe_git(integration, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching')
            or any(row[0] != 'H' for row in observe_git(integration, 'ls-files', '-v', '-z').split('\0') if row)):
        raise StateConflict('Historical integration Git identity, source or index flags changed')
    for ancestor in (old_commit, result['commit']):
        status, _ = controller.run('merge-base', '--is-ancestor', ancestor, base, return_status=True)
        if status != 0:
            raise StateConflict('Historical inspection lost accepted baseline ancestry')
    if controller.tree(base) != controller.tree(result['commit']):
        raise StateConflict('Historical inspection baseline contains changes beyond its single accepted repair')
    parents = controller.run('rev-list', '--parents', '-n', '1', base).decode().split()[1:]
    if base != result['commit'] and parents != [accepted['baseline']['commit'], result['commit']]:
        raise StateConflict('Historical inspection integration is not the accepted repair or its exact merge')
    old_entries, incoming = controller.entries(old_commit), controller.entries(base)
    if ({name: entry for name, entry in old_entries.items() if path_allowed(name, task.allowed_paths)}
            != {name: entry for name, entry in incoming.items() if path_allowed(name, task.allowed_paths)}):
        raise StateConflict('A historical readonly successor cannot adopt changes to its implementation scope')
    root = [*directory_identity(integration), stat.S_IMODE(integration.stat().st_mode)]
    marker = integration / '.git'
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise StateConflict('Historical integration Git marker changed type')
    marker_binding = {'identity': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
                      'hash': digest(read_regular(marker, 4096))}
    entries = collect(integration, sensitive_paths=engine.config.load().sensitive_paths,
                      expected_root=root, legacy_git_marker=marker_binding)
    if any(row['kind'] not in {'file', 'directory'} for row in entries.values()):
        raise StateConflict('Historical inspection input has an unsupported source entry')
    directories = {parent.as_posix() for name in incoming for parent in Path(name).parents if parent != Path('.')}
    if set(entries) != set(incoming) | directories:
        raise StateConflict('Historical inspection actual membership differs from the accepted Git tree')
    for name, entry in entries.items():
        if entry['kind'] == 'directory':
            if name not in directories or entry['mode'] != 0o755:
                raise StateConflict('Historical inspection directory mode differs from a Git materialized baseline')
        else:
            expected = incoming.get(name, {})
            if (expected.get('kind') != 'blob' or expected.get('mode') not in {'100644', '100755'}
                    or entry['mode'] != (0o755 if expected['mode'] == '100755' else 0o644)
                    or entry['hash'] != digest(controller.blob(expected['oid']))):
                raise StateConflict('Historical inspection actual bytes/modes differ from the accepted Git tree')
    if any((store.root / 'worktrees' / rid).glob(task.id + '-*')) or engine.resources.process_paths():
        raise StateConflict('Historical task has retained source or unresolved managed processes; do not reconstruct it')
    return {'version': 1, 'task': task.model_dump(), 'plan': plan.model_dump(), 'base': base,
        'consumer': saved, 'old_acceptance': old, 'state': state, 'permit_key': permit_key, 'permit': permit,
        'cycle_key': cycle_key, 'cycle': cycle, 'completed_key': completed_key, 'completed': completed,
        'predecessor_key': 'develop/task/' + target, 'predecessor': producer, 'predecessor_candidate': accepted,
        'predecessor_state_key': 'task_state/' + target, 'predecessor_state': target_state,
        'predecessor_review_key': 'authority/reviews/' + digest(producer['review']), 'predecessor_review': receipt,
        'done': store.get(rid, 'develop/done', []), 'authority_sources': engine.authority.identity(rid),
        'origin_state': store.task_origin_state(rid), 'integration': str(integration), 'root': root,
        'git_marker': marker_binding, 'entries': entries,
        'source_hash': source_manifest_hash(source_manifest(integration, git_observer=observe_git))}


def reserve(engine, rid, task, base, plan, saved):
    frozen = inputs(engine, rid, task, base, plan, saved)
    key = 'legacy-successor-inspection/' + digest([saved['recovery_permit'], task.id, saved['observation_id'], base])
    store = engine.store
    previous = store.get(rid, key)
    if previous is not None:
        if previous.get('phase') != 'reserved' or previous.get('input') != frozen:
            raise StateConflict('Historical successor inspection reservation changed')
        wire = engine.artifacts.bytes(previous['original_wire'])
        record = previous
    else:
        with store.connect() as db:
            wire = store.checkpoint_wire_bytes_db(db, rid, 'develop/task/' + task.id)
        original_wire = engine.artifacts.put(wire, 'legacy_successor_input_wire')
        record = {'version': 1, 'phase': 'reserved', 'input': frozen, 'original_wire': original_wire}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        def get(name):
            return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
        origins = {'origins': get('task_origins') or {}, 'budgets': {
            name.removeprefix('rounds/'): value for name, value in store.checkpoint_rows_db(db, rid, prefix='rounds/')
            if name != 'rounds/delivery'}}
        if (get(key) != previous or get('develop/task/' + task.id) != saved or get('task_state/' + task.id) != frozen['state']
                or get(frozen['permit_key']) != frozen['permit'] or get(frozen['cycle_key']) != frozen['cycle']
                or get(frozen['completed_key']) != frozen['completed']
                or get(frozen['predecessor_key']) != frozen['predecessor'] or get('develop/done') != frozen['done']
                or get(frozen['predecessor_state_key']) != frozen['predecessor_state']
                or get(frozen['predecessor_review_key']) != frozen['predecessor_review']
                or get('workspace-candidate/' + frozen['predecessor']['candidate']['id']) != frozen['predecessor_candidate']
                or source_identity(get) != frozen['authority_sources'] or origins != frozen['origin_state']
                or store.checkpoint_wire_bytes_db(db, rid, 'develop/task/' + task.id) != wire):
            raise StateConflict('Historical successor inspection inputs changed before reservation')
        if inputs(engine, rid, task, base, plan, saved) != frozen:
            raise StateConflict('Historical successor source changed before reservation')
        if previous is None:
            store._put(db, rid, key, record)
    return key, record
