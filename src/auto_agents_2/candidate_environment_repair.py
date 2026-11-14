"""Prepare a new repair input without accepting an unsuccessful generator output."""
from pathlib import Path

from .candidate_environment_failure import require_diagnosis_source, require_owner
from .candidate_workspace import SourceSeal
from .faults import StateConflict
from .models import parse_plan
from .private_merge import public_tree
from .util import digest
from .workspace import CandidateGit


def _inputs(engine, rid, task, base, plan, saved):
    store = engine.store
    binding = saved.get('candidate_environment_failure')
    if (not binding or saved.get('phase') != 'rejected' or saved.get('output_protocol') != 'workspace-files-v1'
            or saved.get('commit') or saved.get('base') != base or store.get(rid, 'develop/task/' + task.id) != saved
            or parse_plan(store.get(rid, 'plan')) != plan or next((row for row in plan.tasks if row.id == task.id), None) != task):
        raise StateConflict('Failed generator repair requires its exact current task and unchanged accepted baseline')
    permit = engine.recovery_policy.validate_consumption(rid, saved.get('recovery_permit'), expected={'repair'})
    if (not permit or permit.get('phase') != 'started' or permit.get('outcome') != {'expected_tasks': [task.id], 'tasks': {}}
            or permit.get('source_hash') != binding['source_hash'] or permit.get('plan_hash') != digest(plan.model_dump())
            or permit.get('task_scopes', {}).get(task.id) != task.allowed_paths
            or permit.get('authority_failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding):
        raise StateConflict('Failed generator repair lost its unused scoped permission')
    ref = require_diagnosis_source(engine.authoring.candidates, binding)
    data = engine.authoring.candidates.record(ref)
    if saved.get('candidate') != ref.model_dump() or data['baseline']['commit'] != base:
        raise StateConflict('Failed generator repair needs separate reconciliation for another candidate or baseline')
    for path in engine.resources.process_paths():
        source = Path(ref.source)
        if path == source or path.is_relative_to(source) or source.is_relative_to(path):
            raise StateConflict('Failed source repair awaits explicit managed-process cleanup reconciliation')
    return {'version': 1, 'run': rid, 'task': task.model_dump(), 'base': base,
            'plan_hash': digest(plan.model_dump()), 'consumer': saved,
            'state': store.get(rid, 'task_state/' + task.id), 'origin_state': store.task_origin_state(rid),
            'permit_key': saved['recovery_permit'], 'permit': permit, 'source': binding}, ref, data


def prepare(engine, rid, task, base, plan, saved):
    inputs, ref, data = _inputs(engine, rid, task, base, plan, saved)
    candidates, store = engine.authoring.candidates, engine.store
    failure = candidates.artifacts.json(data['failed_derivation']['receipt'])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    failed = SourceSeal.model_validate(candidates.artifacts.json(failure['source']))
    outputs = failure['input']['intent']['outputs']
    if (failure['unexpected_paths'] or failure['input']['intent']['generator'] != 'npm-package-lock-only'
            or any(path in before.entries for path in outputs)
            or any(row['path'] not in outputs or row['before'] is not None for row in failure['delta'])
            or any(failed.entries.get(path, {}).get('kind') != 'file' for path in outputs)):
        raise StateConflict('Failed output restoration needs exact absent preimages and only the reserved lock delta')
    key = 'candidate-failed-repair-input/' + digest([inputs['permit_key'], inputs['source']['observation'], task.id, base])
    old = store.get(rid, key)
    if old is not None:
        if old.get('phase') != 'completed' or old.get('inputs') != inputs:
            raise StateConflict('Failed repair input preparation is unknown or changed; do not rebuild it')
        value = candidates.artifacts.json(old['receipt'])
        if value.get('inputs') != inputs or value.get('entries') != before.entries:
            raise StateConflict('Failed repair input receipt lost its exact preserved author source')
        controller = CandidateGit(engine.project, Path(ref.source), Path(old['control']))
        controller.require_checkout_bytes(value['tree'], before)
        return {**value, 'receipt': old['receipt']}
    control = store.root / 'candidate-control' / rid / ('failed_repair_' + key.rsplit('/', 1)[-1])
    if control.exists() or control != control.resolve():
        raise StateConflict('Failed repair private index has an unowned preimage')
    resource = engine.resources.register(control, 'candidate_control', rid)
    hold = engine.resources.hold(control, 'failed generator repair input', rid)
    started = {'version': 1, 'phase': 'started', 'inputs': inputs, 'control': str(control),
               'resource': resource, 'hold': hold}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_owner(store, db, rid, inputs['source'])
        if store.checkpoint_get_db(db, rid, key) is not None:
            raise StateConflict('Failed repair input already has an owner')
        store._put(db, rid, key, started)
    control.mkdir(parents=True)
    controller = CandidateGit(engine.project, Path(ref.source), control)
    public = data['baseline']['public']
    tree = controller.build_tree({'tree': public_tree(controller, public), 'public': public, 'inherited': {}},
                                 before, candidates.artifacts)
    value = {'version': 1, 'kind': 'failed_generator_repair_input', 'run': rid, 'incoming': base,
        'tree': tree, 'inherited': data['baseline']['inherited'], 'entries': before.entries, 'root_mode': before.root_mode,
        'inputs': inputs, 'failed_source': failure['source'],
        'restored_output_preimages': {path: before.entries.get(path) for path in outputs},
        'retained_failed_outputs': {path: failed.entries[path] for path in outputs}}
    receipt = candidates.artifacts.put(value, 'failed_generator_repair_input')
    if _inputs(engine, rid, task, base, plan, saved)[0] != inputs:
        raise StateConflict('Failed repair source or authorization changed while building the private tree')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_owner(store, db, rid, inputs['source'])
        if (store.checkpoint_get_db(db, rid, key) != started
                or store.checkpoint_get_db(db, rid, inputs['permit_key']) != inputs['permit']
                or store.checkpoint_get_db(db, rid, 'develop/task/' + task.id) != saved):
            raise StateConflict('Failed repair inputs changed before private-tree publication')
        store._put(db, rid, key, {**started, 'phase': 'completed', 'receipt': receipt})
    return {**value, 'receipt': receipt}


def require_initialization(candidates, spec, commit, initialization, *, writing=False):
    """Validate the prepared input independently of Git's directory omissions."""
    inputs = initialization.get('inputs', {})
    task = inputs.get('task', {})
    origin = task.get('origin_id') or task.get('id')
    counter = inputs.get('origin_state', {}).get('budgets', {}).get(origin, {})
    key = 'candidate-failed-repair-input/' + digest([
        inputs.get('permit_key'), inputs.get('source', {}).get('observation'), task.get('id'), commit])
    owned = candidates.store.get(spec.run, key, {})
    if (writing or initialization.get('version') != 1 or initialization.get('kind') != 'failed_generator_repair_input'
            or initialization.get('run') != spec.run or initialization.get('incoming') != commit
            or inputs.get('base') != commit or spec.stage != 'implement' or spec.purpose != 'task_repair'
            or spec.operation != 'develop/task/' + task.get('id', '') or spec.task != task.get('id')
            or spec.origin != origin or spec.allowed_paths != task.get('allowed_paths')
            or spec.revision != str(inputs.get('state', {}).get('revision', 1))
            or spec.generation != counter.get('round', 0) + 1 or spec.permits != [inputs.get('permit_key')]
            or spec.contracts != inputs.get('consumer', {}).get('contracts')
            or owned.get('phase') != 'completed' or owned.get('inputs') != inputs
            or owned.get('receipt') != initialization.get('receipt')
            or candidates.artifacts.json(initialization['receipt']) != {k: v for k, v in initialization.items() if k != 'receipt'}):
        raise StateConflict('Failed generator input lacks its exact scope/receipt or durable author reservation')
    binding = inputs['source']
    ref = require_diagnosis_source(candidates, binding)
    data = candidates.record(ref)
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    if (spec.sensitive_paths != data['spec']['sensitive_paths']
            or spec.generated_paths != data['spec']['generated_paths']
            or initialization.get('entries') != before.entries
            or initialization.get('root_mode') != before.root_mode
            or initialization.get('inherited') != data['baseline']['inherited']):
        raise StateConflict('Failed generator input no longer preserves the complete original source boundary')
    with candidates.store.connect() as db:
        require_owner(candidates.store, db, spec.run, binding)
        if (candidates.store.checkpoint_get_db(db, spec.run, inputs['permit_key']) != inputs['permit']
                or candidates.store.checkpoint_get_db(db, spec.run, binding['task_key']) != inputs['consumer']):
            raise StateConflict('Failed generator input consumer or permission changed')
    controller = CandidateGit(candidates.store.root.parent, Path(ref.source), Path(owned['control']))
    controller.require_checkout_bytes(initialization['tree'], before)
    return initialization['tree']
