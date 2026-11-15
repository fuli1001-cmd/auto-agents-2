"""Freeze the actual unaccepted source of a completed historical report refresh.

The old JSON request and checker receipt are retained inputs, not a new JSON
author or acceptance. Unknown capture never refreshes the old workspace.
"""
import stat
from pathlib import Path

from .candidate_workspace import _shape, collect, directory_identity
from .faults import StateConflict
from .models import CheckResult, ImplementationResult, parse_plan
from .review_authority import source_identity
from .safe_files import read_regular
from .skill_origin import observe_git
from .util import digest
from .verification import passed
from .workspace import GENERATED_DIRECTORIES, tree_hash


def require_evidence(engine, work, task, recovered):
    """Read existing reports and runtime evidence; never prepare an environment."""
    from .environment import Environment
    from .evidence import reusable
    from .models import TaskSpec
    raw = recovered.get('environment')
    if not isinstance(raw, dict) or set(raw) != {'prefix', 'fingerprint', 'resolution', 'candidate_source'}:
        raise StateConflict('Historical report recovery lacks its exact completed environment evidence')
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    task = TaskSpec.model_validate(task)
    checks = [CheckResult.model_validate(row) for row in recovered.get('checks', [])]
    decision = reusable(task.checks, checks, work, environment, engine.artifacts)
    if not decision.allowed:
        raise StateConflict('Historical report recovery evidence is not currently reusable: ' + decision.reason)
    return environment


def scene(engine, work, base, *, expected=None, archive=False):
    if work != work.resolve() or not work.is_relative_to(engine.store.root / 'worktrees'):
        raise StateConflict('Historical report source is not its owned worktree')
    if any((engine.store.root / 'processes').glob('*.json')):
        raise StateConflict('Historical report source awaits explicit managed cleanup')
    if any(path.name in GENERATED_DIRECTORIES for path in work.rglob('*')):
        raise StateConflict('Historical report runtime material needs separate owned-input reconciliation')
    marker = work / '.git'
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise StateConflict('Historical report Git marker changed type')
    binding = {'identity': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
               'hash': digest(read_regular(marker, 4096))}
    root = [*directory_identity(work), stat.S_IMODE(work.stat().st_mode)]
    common = Path(observe_git(work, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
    owned = Path(observe_git(engine.project, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
    gitdir = Path(observe_git(work, 'rev-parse', '--path-format=absolute', '--git-dir'))
    if (common != owned or not gitdir.is_relative_to(owned / 'worktrees')
            or read_regular(gitdir / 'gitdir', 4096).decode().strip() != str(marker)
            or observe_git(work, 'rev-parse', 'HEAD') != base):
        raise StateConflict('Historical report source lost its original Git ownership/base')
    entries = collect(work, engine.artifacts if archive else None, sensitive_paths=engine.config.load().sensitive_paths,
                      expected_root=root, legacy_git_marker=binding)
    if any(entry['kind'] not in {'file', 'directory'} for entry in entries.values()):
        raise StateConflict('Historical report source contains an unsupported file type')
    result = {'workspace': str(work), 'root': root, 'git_marker': binding, 'head': base,
              'common': str(common), 'gitdir': str(gitdir), 'entries': entries}
    if expected is not None and {**result, 'entries': _shape(entries)} != {**expected, 'entries': _shape(expected['entries'])}:
        raise StateConflict('Historical report complete source changed')
    after_marker = marker.lstat()
    if (observe_git(work, 'rev-parse', 'HEAD') != base
            or [*directory_identity(work), stat.S_IMODE(work.stat().st_mode)] != root
            or [after_marker.st_dev, after_marker.st_ino, stat.S_IMODE(after_marker.st_mode), after_marker.st_size] != binding['identity']
            or digest(read_regular(marker, 4096)) != binding['hash']):
        raise StateConflict('Historical report root/marker/HEAD changed during capture')
    return result


def require(engine, rid, key, record, db):
    store = engine.store
    def get(name):
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    inputs = engine.artifacts.json(record['intent'])
    from .legacy_report_author import controlled_preimages, origin_state
    replacements = controlled_preimages(engine, rid, key, record, db)
    if (get(key) != record or get(key + '/intent') != record['intent'] or record['inputs'] != inputs
            or any((replacements[name] if name in replacements else get(name)) != value for name, value in inputs['guards'].items())
            or source_identity(get) != inputs['authority'] or store.task_origin_state(rid) != origin_state(engine, rid, record, db)
            or engine.config.load().sensitive_paths != inputs['sensitive_paths']):
        raise StateConflict('Historical report continuation inputs or cumulative budgets changed')
    for name, wire in inputs['wires'].items():
        raw = engine.artifacts.bytes(wire)
        if name in replacements:
            import json
            if json.loads(raw) != replacements[name]:
                raise StateConflict('Historical report original archived wire changed')
            continue
        if store.checkpoint_wire_bytes_db(db, rid, name) != raw:
            raise StateConflict('Historical report original checkpoint bytes changed')
    work = Path(inputs['workspace'])
    require_evidence(engine, work, inputs['task'], inputs['guards'][inputs['recovery']])
    if tree_hash(work) != inputs['source_hash']:
        raise StateConflict('Historical report source no longer matches its completed checks')
    if record['phase'] == 'captured':
        producer_ref = get(key + '/capture-producer')
        if producer_ref is None or record.get('capture_producer') != producer_ref:
            raise StateConflict('Historical report capture lost its independent producer')
        producer = engine.artifacts.json(producer_ref)
        if producer != {'version': 1, 'input': record['intent'], 'capture': record['capture']}:
            raise StateConflict('Historical report capture differs from its immutable producer')
        captured = engine.artifacts.json(record['capture'])
        scene(engine, work, inputs['base'], expected=captured)
        for entry in captured['entries'].values():
            if entry['kind'] == 'file':
                raw = engine.artifacts.bytes(entry['object'])
                if len(raw) != entry['size'] or digest(raw) != entry['hash']:
                    raise StateConflict('Historical report source archive changed')
        return captured
    return None


def prepare_input(engine, rid, task, base, plan, saved):
    from .builds import command_hashes
    from .evidence import CHECKER_VERSION
    store = engine.store
    generation = store.run(rid)['data'].get('replans', 0)
    recovery_key = f'candidate/verification-recovery/{task.id}/p{generation}'
    recovered = store.get(rid, recovery_key, {})
    previous, invocation = recovered.get('task', {}), recovered.get('invocation', {})
    proposal = invocation.get('result', {})
    expected = {**previous, 'feedback': {**previous.get('feedback', {}), 'checks': recovered.get('checks'),
        'controller_recheck': {'previous_request': proposal, 'checker_version': CHECKER_VERSION}}}
    work = store.root / 'worktrees' / rid / f'{task.id}-p{generation}'
    checks = [CheckResult.model_validate(row) for row in recovered.get('checks', [])]
    if (not recovered.get('recovered') or recovered.get('workspace') != str(work) or saved != expected
            or previous.get('phase') != 'implementing' or any(previous.get(k) for k in ('output_protocol', 'implementation', 'patch', 'commit'))
            or 'output_protocol' in proposal or proposal.get('changes') != [] or proposal.get('replan_stage') != 'plan'
            or proposal.get('replan_reason') != recovered.get('pending', {}).get('reason')
            or recovered.get('pending', {}).get('generation') != generation or not checks or not passed(checks)
            or len(checks) != len(task.checks)
            or any(c.checker_version != CHECKER_VERSION or c.argv != command.argv or c.cwd != command.cwd
                   or c.command_hash not in command_hashes(command) for c, command in zip(checks, task.checks))
            or parse_plan(store.get(rid, 'plan')) != plan or task not in plan.tasks
            or store.get(rid, 'replanning/pending') is not None
            or store.get(rid, 'invocation/develop/task/' + task.id) != invocation):
        raise StateConflict('Historical report continuation lacks its exact completed report recovery')
    ImplementationResult.model_validate(proposal)
    source = tree_hash(work)
    if any(c.source_hash != source for c in checks):
        raise StateConflict('Historical report checks do not describe the retained source')
    require_evidence(engine, work, task, recovered)
    key = 'legacy-report-input/' + digest([recovery_key, digest(recovered), base])
    record = store.get(rid, key)
    if record is not None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            captured = require(engine, rid, key, record, db)
        if captured is None:
            raise StateConflict('Historical report capture outcome unknown; no recapture')
        return key, record
    names = [recovery_key, 'develop/task/' + task.id, 'invocation/develop/task/' + task.id]
    with store.connect() as db:
        wires = {name: store.checkpoint_wire_bytes_db(db, rid, name) for name in names}
        guards = {name: store.checkpoint_get_db(db, rid, name) for name in [*names, 'plan', 'task_state/' + task.id,
            'replanning/pending', 'replanning/progress', 'recovery/active', 'skills/policy', 'provider_research']}
    if (guards[recovery_key] != recovered or guards['develop/task/' + task.id] != saved
            or guards['invocation/develop/task/' + task.id] != invocation or guards['plan'] != plan.model_dump()):
        raise StateConflict('Historical report operation changed before input reservation')
    if any(wire is None for wire in wires.values()):
        raise StateConflict('Historical report operation lost its original stored bytes')
    inputs = {'version': 1, 'recovery': recovery_key, 'workspace': str(work), 'base': base, 'source_hash': source,
        'task': task.model_dump(), 'plan': plan.model_dump(), 'guards': guards,
        'authority': engine.authority.identity(rid), 'origins': store.task_origin_state(rid),
        'sensitive_paths': engine.config.load().sensitive_paths,
        'wires': {name: engine.artifacts.put(wire, 'legacy_report_wire') for name, wire in wires.items()}}
    intent = engine.artifacts.put(inputs, 'legacy_report_input_intent')
    record = {'version': 1, 'phase': 'capturing', 'intent': intent, 'inputs': inputs}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if store.checkpoint_get_db(db, rid, key) is not None or store.checkpoint_get_db(db, rid, key + '/intent') is not None:
            raise StateConflict('Historical report input was concurrently reserved')
        store._put(db, rid, key, record)
        store._put(db, rid, key + '/intent', intent)
        require(engine, rid, key, record, db)
    captured = scene(engine, work, base, archive=True)
    capture = engine.artifacts.put(captured, 'legacy_report_source')
    producer = engine.artifacts.put({'version': 1, 'input': intent, 'capture': capture}, 'legacy_report_capture_producer')
    completed = {**record, 'phase': 'captured', 'capture': capture, 'capture_producer': producer}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(engine, rid, key, record, db)
        scene(engine, work, base, expected=captured)
        if store.checkpoint_get_db(db, rid, key + '/capture-producer') is not None:
            raise StateConflict('Historical report capture producer already exists; preserve its outcome')
        store._put(db, rid, key + '/capture-producer', producer)
        store._put(db, rid, key, completed)
    return key, completed


def prepare_initialization(engine, rid, task, base, plan, saved):
    from types import SimpleNamespace

    from .private_merge import public_tree
    from .readview import sensitive
    from .workspace import EXCLUDED, CandidateGit
    key, captured_record = prepare_input(engine, rid, task, base, plan, saved)
    store = engine.store
    capture = engine.artifacts.json(captured_record['capture'])
    if (capture['root'][2] != 0o755 or any(entry['mode'] not in ({0o755} if entry['kind'] == 'directory' else {0o644, 0o755})
            for entry in capture['entries'].values())):
        raise StateConflict('Historical report initialization cannot silently normalize retained modes')
    owner = key + '/initialization'
    previous = store.get(rid, owner)
    if previous is not None:
        if previous.get('phase') != 'completed' or previous.get('input') != captured_record:
            raise StateConflict('Historical report initialization outcome unknown; no repeated private build')
        value = engine.artifacts.json(previous['receipt'])
        return {**value, 'receipt': previous['receipt']}
    control = store.root / 'candidate-control' / rid / ('report_' + digest(key))
    if control.exists() or control != control.resolve():
        raise StateConflict('Historical report initialization private control has an unowned preimage')
    resource = engine.resources.register(control, 'candidate_control', rid)
    hold = engine.resources.hold(control, 'historical report initialization', rid)
    started = {'phase': 'building', 'input': captured_record, 'control': str(control), 'resource': resource, 'hold': hold}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(engine, rid, key, captured_record, db)
        if store.checkpoint_get_db(db, rid, owner) is not None:
            raise StateConflict('Historical report initialization was concurrently reserved')
        store._put(db, rid, owner, started)
    control.mkdir(parents=True)
    controller = CandidateGit(engine.project, Path(capture['workspace']), control)
    public, inherited = {}, {}
    for path, entry in controller.entries(base).items():
        if (sensitive(Path(path), engine.config.load().sensitive_paths) or set(Path(path).parts) & EXCLUDED
                or entry['mode'] not in {'100644', '100755'}):
            inherited[path] = entry
        else:
            public[path] = entry
    if any(path == hidden or path.startswith(hidden + '/') or hidden.startswith(path + '/')
           for path in capture['entries'] for hidden in inherited):
        raise StateConflict('Historical report source conflicts with inherited private entries')
    tree = controller.build_tree({'tree': public_tree(controller, public), 'public': public, 'inherited': {}},
                                 SimpleNamespace(entries=capture['entries']), engine.artifacts)
    value = {'version': 1, 'kind': 'legacy_report_initialization', 'run': rid, 'input_owner': key,
        'capture': captured_record['capture'], 'incoming': base, 'tree': tree, 'inherited': inherited,
        'entries': capture['entries'], 'root_mode': capture['root'][2]}
    receipt = engine.artifacts.put(value, 'legacy_report_initialization')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(engine, rid, key, captured_record, db)
        if store.checkpoint_get_db(db, rid, owner) != started:
            raise StateConflict('Historical report initialization changed before publication')
        store._put(db, rid, owner, {**started, 'phase': 'completed', 'receipt': receipt})
    return {**value, 'receipt': receipt}


def require_initialization(candidates, spec, base, initialization):
    from types import SimpleNamespace

    from .config import ConfigStore
    from .workspace import CandidateGit
    store = candidates.store
    key = initialization.get('input_owner', '')
    record = store.get(spec.run, key, {})
    owned = store.get(spec.run, key + '/initialization', {})
    inputs = record.get('inputs', {})
    task = inputs.get('task', {})
    origin = task.get('origin_id') or task.get('id')
    state = inputs.get('guards', {}).get('task_state/' + task.get('id', ''), {})
    contracts = {'task': digest(task), 'plan': digest(inputs.get('plan')), 'authority': digest(inputs.get('authority'))}
    if policy := inputs.get('guards', {}).get('skills/policy'):
        contracts['task_skill_policy'] = policy['hash']
    generated = [path for path in task.get('allowed_paths', []) if path.endswith(('package-lock.json', 'next-env.d.ts'))]
    if (initialization.get('version') != 1 or initialization.get('run') != spec.run
            or initialization.get('incoming') != base or inputs.get('base') != base
            or initialization.get('kind') != 'legacy_report_initialization' or owned.get('phase') != 'completed'
            or owned.get('input') != record or owned.get('receipt') != initialization.get('receipt')
            or candidates.artifacts.json(initialization['receipt']) != {k: v for k, v in initialization.items() if k != 'receipt'}
            or spec.operation != 'develop/task/' + task.get('id', '') or spec.stage != 'implement' or spec.purpose != 'implementation'
            or spec.task != task.get('id') or spec.origin != origin or spec.allowed_paths != task.get('allowed_paths')
            or spec.revision != str((state or {}).get('revision', 1)) or spec.permits
            or spec.generation != inputs.get('origins', {}).get('budgets', {}).get(origin, {}).get('round')
            or spec.generation < 1 or spec.contracts != contracts or spec.generated_paths != generated
            or spec.sensitive_paths != inputs.get('sensitive_paths')):
        raise StateConflict('Historical report initialization lost its exact reserved task contract')
    engine = SimpleNamespace(store=store, project=store.root.parent, config=ConfigStore(store.root.parent), artifacts=candidates.artifacts)
    with store.connect() as db:
        captured = require(engine, spec.run, key, record, db)
    if (captured is None or captured['entries'] != initialization['entries'] or captured['root'][2] != initialization['root_mode']
            or initialization['capture'] != record['capture']):
        raise StateConflict('Historical report initialization lost its complete source receipt')
    git = CandidateGit(store.root.parent, Path(inputs['workspace']), Path(owned['control']), readonly=True)
    git.require_tree(initialization['tree'], {'inherited': {}}, SimpleNamespace(entries=captured['entries']), candidates.artifacts)
    return initialization['tree']
