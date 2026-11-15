"""One explicitly permitted inspection episode on the original failed directory."""
from contextvars import ContextVar

from .candidate_environment_failure import require_diagnosis_source
from .candidate_workspace import CandidateRef, SourceSeal, _shape, collect
from .faults import StateConflict
from .models import parse_plan
from .review_authority import source_identity
from .util import digest

INPUT_FIELDS = ('version', 'binding', 'previous_owner', 'consumer', 'state', 'task', 'plan', 'base',
                'candidate', 'candidate_record', 'permit_key', 'permit', 'cycle_key', 'cycle',
                'origin_state', 'output_preimages')
_command_scope = ContextVar('owned_generator_recheck_command', default=None)


def input_hash(value):
    if any(name not in value for name in INPUT_FIELDS):
        raise StateConflict('Generator inspection reservation is incomplete')
    return digest({name: value[name] for name in INPUT_FIELDS})


def reserve(engine, rid, task, base, plan, saved):
    from .candidate_environment_failure import require_owner
    binding = saved.get('candidate_environment_failure')
    if (not binding or binding.get('failure_kind') or saved.get('phase') != 'reverify'
            or saved.get('output_protocol') != 'workspace-files-v1' or saved.get('base') != base
            or engine.store.get(rid, 'develop/task/' + task.id) != saved or parse_plan(engine.store.get(rid, 'plan')) != plan
            or next((row for row in plan.tasks if row.id == task.id), None) != task
            or engine.store.get(rid, 'recovery/active') is not None):
        raise StateConflict('Generator recheck needs its exact dispatched unchanged-plan source and task')
    permit_key = saved.get('recovery_permit')
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={'recheck'})
    if (not permit or permit.get('phase') != 'started'
            or permit.get('outcome') != {'expected_tasks': [task.id], 'tasks': {}}
            or permit.get('source_hash') != binding['source_hash'] or permit.get('plan_hash') != digest(plan.model_dump())
            or permit.get('task_scopes', {}).get(task.id) != task.allowed_paths
            or permit.get('authority_failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding):
        raise StateConflict('Generator recheck lost its exact unused readonly permit')
    candidates, store = engine.authoring.candidates, engine.store
    key = 'candidate-generator-recheck/' + digest([permit_key, binding['observation'], task.id])
    old = store.get(rid, key)
    if old is not None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, binding, store.checkpoint_get_db(db, rid, binding['owner']))
        return key, old
    ref = require_diagnosis_source(candidates, binding)
    data = candidates.record(ref)
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    receipt = candidates.artifacts.json(binding['observation']['receipt'])
    intent = receipt['input']['intent']
    if (data['spec']['contracts']['task'] != digest(task.model_dump())
            or data['spec']['contracts']['plan'] != digest(plan.model_dump())
            or intent['generator'] != 'npm-package-lock-only' or len(intent['outputs']) != 1
            or any(name in before.entries for name in intent['outputs']) or receipt['unexpected_paths']
            or data.get('writer', {}).get('status') != 'cleaned' or data.get('acceptance')
            or engine.resources.process_paths()):
        raise StateConflict('Generator recheck lacks exact output preimages or confirmed source cleanup')
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    owner = store.get(rid, binding['owner'])
    value = {'version': 1, 'phase': 'reserved', 'binding': binding, 'previous_owner': owner,
        'consumer': saved, 'state': store.get(rid, binding['state_key']), 'task': task.model_dump(),
        'plan': plan.model_dump(), 'base': base, 'candidate': ref.model_dump(), 'candidate_record': data,
        'permit_key': permit_key, 'permit': permit, 'cycle_key': cycle_key, 'cycle': store.get(rid, cycle_key),
        'origin_state': store.task_origin_state(rid), 'output_preimages': {name: None for name in intent['outputs']}}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = require_owner(store, db, rid, binding)
        if (current != owner or owner.get('phase') != 'dispatched'
                or store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, permit_key) != permit
                or store.checkpoint_get_db(db, rid, cycle_key) != value['cycle']
                or store.checkpoint_get_db(db, rid, binding['task_key']) != saved
                or store.checkpoint_get_db(db, rid, binding['state_key']) != value['state']):
            raise StateConflict('Generator inspection owner changed before reservation')
        store._put(db, rid, key, value)
        store._put(db, rid, binding['owner'], {**owner, 'phase': 'generator_recheck', 'inspection': key,
                                            'inspection_input': input_hash(value)})
        store._put(db, rid, candidates._key(ref.id), {**data, 'generator_recheck': key})
    return key, value


def _require_controls(store, db, rid, binding, owner):
    if not isinstance(owner, dict):
        raise StateConflict('Generator recheck owner is missing')
    key = owner.get('inspection', '')
    value = store.checkpoint_get_db(db, rid, key, {})
    from .candidate_generator_failure import terminal_preimages
    preimages, owner = terminal_preimages(store, db, rid, key, value, owner)
    from .candidate_generator_success import control_preimages
    successful, owner = control_preimages(store, db, rid, key, value, owner)
    if preimages and successful:
        raise StateConflict('Inspection cannot own both failure and success terminal outcomes')
    preimages = {**preimages, **successful}
    def get(name):
        if name in preimages:
            return preimages[name]
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): get(name) for name, data in store.checkpoint_rows_db(db, rid, prefix='rounds/')
        if name != 'rounds/delivery'}}
    from .candidate_generator_handoff import pending_consumer
    from .candidate_workspace import CandidateWorkspace
    consumer = pending_consumer(CandidateWorkspace(store, None), rid, key, value) if value else None
    if (value.get('version') != 1 or value.get('phase') != 'reserved' or value.get('binding') != binding
            or key != 'candidate-generator-recheck/' + digest([value.get('permit_key'), binding['observation'], value.get('task', {}).get('id')])
            or owner != {**value.get('previous_owner', {}), 'phase': 'generator_recheck', 'inspection': key,
                         'inspection_input': input_hash(value)}
            or any(get(name) != data for name, data in value.get('previous_owner', {}).get('controls', {}).items())
            or get(binding['task_key']) != consumer or get(binding['state_key']) != value.get('state')
            or get(value.get('permit_key', '')) != value.get('permit') or get(value.get('cycle_key', '')) != value.get('cycle')
            or get('plan') != value.get('plan') or get('recovery/active') is not None
            or source_identity(get) != binding['authority_sources'] or origins != value.get('origin_state')):
        raise StateConflict('Generator recheck lost its frozen task/source/permit/cycle/budget inputs')
    return value


def require(store, db, rid, binding, owner):
    from .candidate_workspace import CandidateWorkspace
    value = _require_controls(store, db, rid, binding, owner)
    require_scene(CandidateWorkspace(store, None), rid, owner["inspection"], value)
    return value


def require_scene(candidates, rid, key, value):
    from pathlib import Path

    from .candidate_environment_failure import failure_archive
    binding = value['binding']
    ref = CandidateRef.model_validate(value['candidate'])
    if (value['candidate'] != binding['candidate'] or value['candidate_record'] != binding['candidate_record']
            or value['base'] != binding['candidate_record']['baseline']['commit']
            or value['consumer'] != value['previous_owner']['consumer']
            or value['state'] != value['previous_owner']['task_state']
            or value['origin_state'] != binding['origin_state']
            or value['permit_key'] != value['previous_owner']['permit']
            or value['candidate_record']['spec']['contracts']['task'] != digest(value['task'])
            or value['candidate_record']['spec']['contracts']['plan'] != digest(value['plan'])
            or candidates.store.get(rid, binding['observation']['key']) != binding['capture_record']
            or candidates.store.get(rid, 'candidate-environment/' + ref.id) != binding['environment']):
        raise StateConflict('Generator inspection changed its candidate or original failure/environment history')
    receipt, failed = failure_archive(candidates, ref, binding['capture_record'])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    outputs = receipt['input']['intent']['outputs']
    if (receipt['source'] != binding['source'] or receipt['unexpected_paths']
            or receipt['input']['intent']['generator'] != 'npm-package-lock-only' or len(outputs) != 1
            or any(name in before.entries for name in outputs)
            or value['output_preimages'] != {name: None for name in outputs}):
        raise StateConflict('Generator inspection original archive changed')
    command = candidates.store.get(rid, key + '/command')
    if command:
        return command_scene(candidates, rid, key, value, command, before)
    if candidates.record(ref) != {**value['candidate_record'], 'generator_recheck': key}:
        raise StateConflict('Generator inspection candidate changed before its command reservation')
    restoration = candidates.store.get(rid, key + '/restore')
    if restoration:
        return restoration_scene(candidates, rid, key, value, restoration, before, failed)
    expected = failed
    actual = collect(Path(ref.source), sensitive_paths=value['candidate_record']['spec']['sensitive_paths'],
        placeholders=value['candidate_record']['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    if _shape(actual) != _shape(expected.entries):
        raise StateConflict('Generator inspection source changed outside its exact restoration receipt')


def require_execution(candidates, ref, data):
    key = data['generator_recheck']
    if candidates.store.get(ref.run, key + '/node-ci') is not None:
        from .candidate_generator_environment import require_execution as require_node_execution
        return require_node_execution(candidates, ref, data)
    if _command_scope.get() != (str(candidates.store.root), ref.run, key):
        raise StateConflict('Generator inspection has no single-command execution reservation in this scope')
    command = candidates.store.get(ref.run, key + '/command', {})
    if command.get('phase') not in {'preparing', 'reserved', 'launch_reserved'} or data != command.get('candidate_ready'):
        raise StateConflict('Generator inspection command source or lifecycle changed')


def command_scene(candidates, rid, key, value, command, before):
    from pathlib import Path

    ref = CandidateRef.model_validate(value['candidate'])
    original = value['binding']['capture_record']['input']
    intent = {**original['intent'], 'inspection_episode': key}
    ready = {name: item for name, item in value['candidate_record'].items() if name not in {'pending_derivation', 'failed_derivation'}}
    ready.update(generator_recheck=key, pending_derivation=intent,
        derivation_intents=[*ready.get('derivation_intents', []), command.get('intent_ref')])
    if (command.get('version') != 1 or command.get('input') != input_hash(value)
            or command.get('intent') != intent or candidates.artifacts.json(command['intent_ref']) != intent
            or command.get('candidate_ready') != ready or command.get('environment') != original['environment']
            or command.get('argv') != original['failure']['argv'] or command.get('cwd') != original['failure']['cwd']
            or command.get('restoration') != candidates.store.get(rid, key + '/restore')
            or command['restoration'].get('phase') != 'completed'):
        raise StateConflict('Generator command differs from its one declared recheck operation')
    completed = candidates.store.get(rid, key + '/completion')
    if completed is not None:
        original_command = {name: item for name, item in command.items() if name not in {
            'cleanup', 'failure', 'candidate', 'candidate_after', 'receipt'}}
        original_command['phase'] = 'launch_reserved'
        validate_completion(candidates, rid, key, original_command, completed)
        return completed['phase']
    if command['phase'] in {'preparing', 'reserved', 'launch_reserved'}:
        if candidates.record(ref) != ready:
            raise StateConflict('Generator command candidate changed')
        actual = collect(Path(ref.source), sensitive_paths=ready['spec']['sensitive_paths'], placeholders=ready['placeholders'],
                         expected_root=[*ref.directory_identity, ref.directory_mode])
        output = next(iter(value['output_preimages']))
        source = {name: entry for name, entry in actual.items() if name != output}
        if _shape(source) != _shape(before.entries):
            raise StateConflict('Generator command source changed beyond its one output')
        if command['phase'] != 'preparing' and output not in actual:
            raise StateConflict('Generator command lost its owned output placeholder')
        return command['phase']
    raise StateConflict('Generator command result is unknown; never replay it')


def before_command(store, argv, work, *, env=None):
    import os
    from pathlib import Path

    from .candidate_workspace import CandidateWorkspace, current_execution, generation_outputs
    from .safe_files import directory_fd
    binding = current_execution()
    if binding is None:
        return
    candidates = CandidateWorkspace(store, None)
    data = candidates.record(binding.candidate)
    key = data.get('generator_recheck')
    if not key:
        return
    from .candidate_generator_completion import before_command as before_metadata_command
    if before_metadata_command(store, argv, work, binding):
        return
    from .candidate_browser_commands import before_command as before_browser_command
    if before_browser_command(store, argv, work, binding, env or {}):
        return
    from .candidate_generator_environment import before_command as before_node_command
    if before_node_command(store, argv, work, binding):
        return
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, binding.candidate.run, key)
        require(store, db, binding.candidate.run, value['binding'],
                store.checkpoint_get_db(db, binding.candidate.run, value['binding']['owner']))
        command = store.checkpoint_get_db(db, binding.candidate.run, key + '/command')
        if (_command_scope.get() != (str(store.root), binding.candidate.run, key)
                or command.get('phase') != 'reserved' or list(argv) != command['argv'] or str(work) != command['cwd']
                or binding.model_dump() != command['execution']
                or list(generation_outputs()) != [Path(binding.candidate.source) / name for name in command['intent']['outputs']]):
            raise StateConflict('Generator recheck may launch only its one exact reserved command')
        output = Path(binding.candidate.source) / command['intent']['outputs'][0]
        with directory_fd(output.parent) as parent:
            if _identity(os.stat(output.name, dir_fd=parent, follow_symlinks=False)) != command['placeholder']:
                raise StateConflict('Generator owned placeholder changed before native launch')
        store._put(db, binding.candidate.run, key + '/command', {**command, 'phase': 'launch_reserved'})


async def run_generator(engine, rid, task, base, plan, saved):
    import os
    from pathlib import Path

    from .candidate_environment_failure import retain_lock_failure
    from .candidate_workspace import derivation_scope
    from .environment import Environment
    from .errors import EnvironmentCommandError
    from .node_inputs import lock_inputs
    from .safe_files import directory_fd
    key, value = reserve(engine, rid, task, base, plan, saved)
    store, candidates = engine.store, engine.authoring.candidates
    existing = store.get(rid, key + '/command')
    if existing is not None:
        if store.get(rid, key + '/completion') is not None:
            return finish_command(engine, rid, key)
        raise StateConflict('Generator command launch/result is unknown; do not retry')
    key, restoration = restore_outputs(engine, rid, task, base, plan, saved)
    ref = CandidateRef.model_validate(value['candidate'])
    original = value['binding']['capture_record']['input']
    raw = original['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    if not engine.environments.valid(environment.prefix, environment.fingerprint):
        raise StateConflict('Generator recheck runtime changed before its new command')
    intent = {**original['intent'], 'inspection_episode': key}
    intent_ref = candidates.artifacts.put(intent, 'candidate_derivation_intent')
    ready = {name: item for name, item in value['candidate_record'].items() if name not in {'pending_derivation', 'failed_derivation'}}
    ready.update(generator_recheck=key, pending_derivation=intent,
                 derivation_intents=[*ready.get('derivation_intents', []), intent_ref])
    command = {'version': 1, 'phase': 'preparing', 'input': input_hash(value), 'restoration': restoration,
        'intent': intent, 'intent_ref': intent_ref, 'candidate_ready': ready, 'environment': raw,
        'argv': original['failure']['argv'], 'cwd': original['failure']['cwd']}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if store.checkpoint_get_db(db, rid, key + '/command') is not None:
            raise StateConflict('Generator command already has a reservation')
        store._put(db, rid, key + '/command', command)
        store._put(db, rid, candidates._key(ref.id), ready)
    token = _command_scope.set((str(store.root), rid, key))
    completion = {}
    try:
        binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
        output = Path(ref.source) / intent['outputs'][0]
        with directory_fd(output.parent) as parent:
            fd = os.open(output.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent)
            try:
                os.fchmod(fd, 0o644)
                os.fsync(fd)
                placeholder = _identity(os.fstat(fd))
            finally:
                os.close(fd)
            os.fsync(parent)
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
                if (store.checkpoint_get_db(db, rid, key + '/command') != command
                        or _identity(os.stat(output.name, dir_fd=parent, follow_symlinks=False)) != placeholder):
                    raise StateConflict('Generator placeholder changed before command reservation')
                command = {**command, 'phase': 'reserved', 'execution': binding.model_dump(), 'placeholder': placeholder}
                store._put(db, rid, key + '/command', command)
        try:
            with derivation_scope(binding, candidates, intent), engine.resources.temporary('candidate-recheck-lock') as scratch:
                await engine.environments._npm_command(command['argv'], Path(command['cwd']), environment.variables(scratch),
                    [output, scratch], [environment.prefix], environment, completion=completion)
        except EnvironmentCommandError as exc:
            if (exc.evidence.get('outcome') != 'nonzero_exit' or exc.evidence.get('capture_status') != 'complete'
                    or completion.get('status') != 'cleaned'):
                raise
            observation = {'phase': 'failed', 'cleanup': completion,
                'failure': {'code': exc.code, 'message': str(exc), 'evidence': exc.evidence}}
            retain_command_observation(candidates, rid, key, command, observation)
            retain_lock_failure(candidates, ref, intent, exc.evidence, completion, environment)
        else:
            retain_command_observation(candidates, rid, key, command,
                                       {'phase': 'succeeded', 'cleanup': completion})
            lock_inputs(Path(command['cwd']), output)
            updated, receipt = candidates.finish_derivation(ref, intent, cleanup=completion)
            # The typed publication below binds this exact receipt, not a new
            # source observation. Formal precheck/acceptance remain blocked.
            completed = store.get(rid, key + '/completion')
            if completed['candidate'] != updated.model_dump() or completed['receipt'] != receipt:
                raise StateConflict('Generator derivation returned another completion')
        return finish_command(engine, rid, key)
    finally:
        _command_scope.reset(token)


def retain_command_observation(candidates, rid, key, command, observation):
    """Retain actual command facts even if authority drift prevents publication."""
    store = candidates.store
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, rid, key + '/command') != {**command, 'phase': 'launch_reserved'}
                or store.checkpoint_get_db(db, rid, key + '/observation') is not None):
            raise StateConflict('Command observation producer changed; retain native logs')
        store._put(db, rid, key + '/observation', observation)


def publication_input(candidates, db, ref, before):
    store, rid = candidates.store, ref.run
    key = before['generator_recheck']
    value = store.checkpoint_get_db(db, rid, key)
    _require_controls(store, db, rid, value['binding'],
                      store.checkpoint_get_db(db, rid, value['binding']['owner']))
    command = store.checkpoint_get_db(db, rid, key + '/command')
    if (command.get('phase') != 'launch_reserved' or command.get('candidate_ready') != before
            or store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != before
            or store.checkpoint_get_db(db, rid, key + '/completion') is not None):
        raise StateConflict('Generator result lost its exact candidate/command preimage')
    command_scene(candidates, rid, key, value, command,
                  SourceSeal.model_validate(candidates.artifacts.json(ref.seal)))
    return key, command, store.checkpoint_get_db(db, rid, key + '/observation')


def completed_candidate(candidates, command, completed):
    """Only the owned capture or derivation can change the frozen candidate."""
    from copy import deepcopy

    from .candidate_workspace import DerivationReceipt
    ready = deepcopy(command['candidate_ready'])
    if completed['phase'] == 'failed':
        ready['failed_derivation'] = completed['failure']['evidence']['candidate_failed_generator']
        return ready
    receipt = DerivationReceipt.model_validate(candidates.artifacts.json(completed['receipt']))
    original = CandidateRef.model_validate(ready['ref'])
    updated = original.model_copy(update={'seal': receipt.output_seal})
    if (receipt.candidate != original.id or receipt.input_seal != original.seal
            or receipt.intent != command['intent_ref'] or receipt.cleanup != completed['cleanup']
            or receipt.generator != command['intent']['generator']
            or receipt.generator_version != command['intent']['generator_version']
            or receipt.outputs != command['intent']['outputs'] or receipt.runtime_artifacts
            or completed['candidate'] != updated.model_dump()):
        raise StateConflict('Generator completion has another derivation receipt')
    ready.update(ref=updated.model_dump(), seals=[*ready['seals'], receipt.output_seal],
                 derivations=[*ready['derivations'], completed['receipt']], status='AUTHOR_SEALED')
    ready.pop('pending_derivation')
    ready.pop('execution_gate', None)
    ready.pop('gates', None)
    if ready.get('protection_request') is not None:
        ready.setdefault('protection_history', []).append({
            'request': ready.pop('protection_request'), 'observation': ready.pop('protection_observation', None)})
    return ready


def validate_completion(candidates, rid, key, command, completed):
    from .candidate_environment_failure import require_failure
    observation = candidates.store.get(rid, key + '/observation')
    if (not isinstance(observation, dict) or completed.get('phase') not in {'failed', 'succeeded'}
            or completed.get('command') != digest({**command, 'phase': 'launch_reserved'})
            or completed.get('observation') != observation or completed.get('phase') != observation.get('phase')
            or completed.get('cleanup') != observation.get('cleanup')):
        raise StateConflict('Generator completion lost its returned command observation')
    expected = completed_candidate(candidates, command, completed)
    ref = CandidateRef.model_validate(expected['ref'])
    observed = expected
    precheck = candidates.store.get(rid, key + '/precheck')
    if precheck is not None:
        if completed['phase'] != 'succeeded':
            raise StateConflict('A failed generator command cannot own a successful precheck')
        observed = {**expected, 'status': 'PRECHECKED', 'precheck': precheck.get('receipt')}
        receipt = candidates.artifacts.json(precheck['receipt'])
        seal = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
        if (precheck != {'version': 1, 'command': digest(completed), 'input': expected,
                        'candidate': ref.model_dump(), 'receipt': precheck['receipt'], 'postimage': observed}
                or receipt.get('candidate') != ref.id or receipt.get('seal') != ref.seal
                or receipt.get('spec') != digest(expected['spec']) or receipt.get('delta') != seal.delta):
            raise StateConflict('Generator precheck lost its exact source/spec/command receipt')
    protection = candidates.store.get(rid, key + '/protection')
    if protection is not None:
        from .candidate_generator_protection import expected_candidate
        if precheck is None:
            raise StateConflict('Generator protection has no completed precheck')
        value = candidates.store.get(rid, key)
        observed = expected_candidate(candidates, rid, key, value, observed, protection)
    node = candidates.store.get(rid, key + '/node-ci')
    if node is not None:
        from .candidate_generator_environment import expected_candidate as node_candidate
        if protection is None:
            raise StateConflict('Generator node installation has no protection observation')
        observed = node_candidate(candidates, rid, key, value, observed, node)
    from .candidate_generator_acceptance import expected_candidate as accepted_candidate
    observed = accepted_candidate(candidates, rid, key, observed)
    if candidates.record(ref) != observed or completed.get('candidate_after') != expected:
        raise StateConflict('Generator completion changed spec/writer/source or another candidate field')
    if completed['phase'] == 'failed':
        marker = expected['failed_derivation']
        receipt = require_failure(candidates, ref, marker['key'])
        if (receipt['input']['candidate_record'] != command['candidate_ready']
                or receipt['input']['failure'] != observation['failure']['evidence']
                or receipt['input']['cleanup'] != completed['cleanup']):
            raise StateConflict('Generator failure completion substituted the command observation')
    else:
        seal = candidates.verify_seal(ref, ref.seal)
        old = SourceSeal.model_validate(candidates.artifacts.json(command['candidate_ready']['ref']['seal']))
        from .candidate_workspace import delta
        receipt = candidates.artifacts.json(completed['receipt'])
        if (seal.predecessor != command['intent']['input_seal'] or seal.author_delta != old.author_delta
                or seal.cleanup != completed['cleanup'] or seal.delta != delta(expected['baseline']['accepted_entries'], seal.entries)
                or receipt['delta'] != delta(old.entries, seal.entries)):
            raise StateConflict('Generator seal lost its exact source derivation')


def commit_completion(candidates, db, ref, before, after, *, receipt=None, marker=None):
    key, command, observation = publication_input(candidates, db, ref, before)
    phase = 'failed' if marker is not None else 'succeeded'
    if not observation or observation['phase'] != phase:
        raise StateConflict('Generator completion lacks its durable returned observation')
    completed = {'phase': phase, 'command': digest(command), 'observation': observation,
                 'cleanup': observation['cleanup'], 'candidate_after': after}
    if marker is not None:
        completed['failure'] = {**observation['failure'], 'evidence': {
            **observation['failure']['evidence'], 'candidate_failed_generator': marker}}
    else:
        completed.update(candidate=after['ref'], receipt=receipt)
    if after != completed_candidate(candidates, command, completed):
        raise StateConflict('Generator attempted an unowned candidate postimage')
    candidates.store._put(db, ref.run, key + '/completion', completed)


def publish_command(candidates, rid, key):
    store = candidates.store
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        command = store.checkpoint_get_db(db, rid, key + '/command')
        completed = store.checkpoint_get_db(db, rid, key + '/completion')
        original = {name: item for name, item in command.items() if name not in {
            'cleanup', 'failure', 'candidate', 'candidate_after', 'receipt'}}
        original['phase'] = 'launch_reserved'
        validate_completion(candidates, rid, key, original, completed)
        result = {**original, **{name: item for name, item in completed.items() if name not in {'command', 'observation'}}}
        if command not in (original, result):
            raise StateConflict('Generator result publication producer changed')
        store._put(db, rid, key + '/command', result)
    return key, result


def precheck_success(engine, rid, key):
    """The normal full precheck publishes only this episode's exact postimage."""
    candidates, store = engine.authoring.candidates, engine.store
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        completion = store.checkpoint_get_db(db, rid, key + '/completion')
        if completion.get('phase') != 'succeeded':
            raise StateConflict('Only a completed successful command may enter precheck')
        old = store.checkpoint_get_db(db, rid, key + '/precheck')
        if old is not None:
            return old['receipt']
    ref = CandidateRef.model_validate(completion['candidate'])
    def publish(current, postimage, receipt):
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if (store.checkpoint_get_db(db, rid, key + '/completion') != completion
                    or store.checkpoint_get_db(db, rid, key + '/precheck') is not None
                    or current != ref or postimage != {**completion['candidate_after'], 'status': 'PRECHECKED', 'precheck': receipt}):
                raise StateConflict('Generator precheck changed its frozen publication input')
            record = {'version': 1, 'command': digest(completion), 'input': completion['candidate_after'],
                      'candidate': ref.model_dump(), 'receipt': receipt, 'postimage': postimage}
            store._put(db, rid, key + '/precheck', record)
            store._put(db, rid, candidates._key(ref.id), postimage)
    return candidates.precheck(ref, publication=publish)


def finish_command(engine, rid, key):
    result = publish_command(engine.authoring.candidates, rid, key)
    if result[1]['phase'] == 'succeeded':
        precheck_success(engine, rid, key)
    return result


def _identity(info):
    import stat
    return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size, info.st_mtime_ns, info.st_nlink]


def _control(candidates, rid, key, value):
    return candidates.store.root / 'candidate-control' / rid / value['candidate']['id'] / ('recheck-' + digest(key)[:20])


def restoration_scene(candidates, rid, key, value, restoration, before, failed):
    import os
    import stat
    from pathlib import Path

    from .safe_files import directory_fd, regular_file
    ref = CandidateRef.model_validate(value['candidate'])
    output = next(iter(value['output_preimages']))
    control = _control(candidates, rid, key, value)
    if (restoration.get('version') != 1 or restoration.get('input') != input_hash(value)
            or restoration.get('output') != output or restoration.get('quarantine') != str(control / 'failed-output')
            or restoration.get('failed_entry') != failed.entries[output]
            or restoration.get('phase') not in {'prepared', 'completed'}
            or control != control.resolve()):
        raise StateConflict('Generator output restoration lost its exact declared input')
    with directory_fd(control) as folder:
        if [os.fstat(folder).st_dev, os.fstat(folder).st_ino] != restoration['control_identity']:
            raise StateConflict('Generator output quarantine directory was replaced')
        archived = (control / 'failed-output').exists()
        if archived:
            with regular_file(folder, 'failed-output') as stream:
                raw = stream.read()
                if (_identity(os.fstat(stream.fileno())) != restoration['leaf_identity']
                        or len(raw) != failed.entries[output]['size'] or digest(raw) != failed.entries[output]['hash']):
                    raise StateConflict('Generator output quarantine differs from the retained failure postimage')
    actual = collect(Path(ref.source), sensitive_paths=value['candidate_record']['spec']['sensitive_paths'],
        placeholders=value['candidate_record']['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    if archived and _shape(actual) == _shape(before.entries):
        return 'restored'
    if not archived and restoration['phase'] == 'prepared' and _shape(actual) == _shape(failed.entries):
        path = Path(ref.source) / output
        with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
            info = os.fstat(parent)
            parent_identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_ctime_ns]
            if parent_identity == restoration['parent_identity'] and _identity(os.fstat(stream.fileno())) == restoration['leaf_identity']:
                return 'not_moved'
    raise StateConflict('Generator output restoration has an unknown or changed filesystem outcome')


def _move(src, source, dst, target):
    import ctypes
    import os
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src, os.fsencode(source), dst, os.fsencode(target), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    os.fsync(src)
    os.fsync(dst)


def restore_outputs(engine, rid, task, base, plan, saved):
    import os
    import stat
    from pathlib import Path

    from .candidate_environment_failure import failure_archive
    from .safe_files import directory_fd, regular_file
    key, value = reserve(engine, rid, task, base, plan, saved)
    candidates, store = engine.authoring.candidates, engine.store
    ref = CandidateRef.model_validate(value['candidate'])
    _, failed = failure_archive(candidates, ref, value['binding']['capture_record'])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    output = next(iter(value['output_preimages']))
    path, control = Path(ref.source) / output, _control(candidates, rid, key, value)
    restore_key = key + '/restore'
    restoration = store.get(rid, restore_key)
    if restoration is None:
        if control.exists() or control != control.resolve():
            raise StateConflict('Generator restoration has an unowned quarantine preimage')
        control.mkdir(mode=0o700)
        resource = engine.resources.register(control, 'candidate_control', rid)
        hold = engine.resources.hold(control, 'retained failed generator output', rid)
        with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream, directory_fd(control) as folder:
            info = os.fstat(parent)
            raw = stream.read()
            leaf = os.fstat(stream.fileno())
            if leaf.st_nlink != 1 or len(raw) != failed.entries[output]['size'] or digest(raw) != failed.entries[output]['hash']:
                raise StateConflict('Generator output changed before its exact restoration intent')
            restoration = {'version': 1, 'phase': 'prepared', 'input': input_hash(value), 'output': output,
                'quarantine': str(control / 'failed-output'), 'failed_entry': failed.entries[output],
                'leaf_identity': _identity(leaf),
                'parent_identity': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_ctime_ns],
                'control_identity': [os.fstat(folder).st_dev, os.fstat(folder).st_ino], 'resource': resource, 'hold': hold}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if store.checkpoint_get_db(db, rid, restore_key) is not None:
                raise StateConflict('Generator output already has a restoration owner')
            store._put(db, rid, restore_key, restoration)
    scene = restoration_scene(candidates, rid, key, value, restoration, before, failed)
    if scene == 'not_moved':
        with directory_fd(path.parent) as parent, directory_fd(control) as folder:
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
                if (store.checkpoint_get_db(db, rid, restore_key) != restoration
                        or restoration_scene(candidates, rid, key, value, restoration, before, failed) != 'not_moved'):
                    raise StateConflict('Generator restoration owner or receipt changed before the move')
                parent_info, control_info = os.fstat(parent), os.fstat(folder)
                if ([parent_info.st_dev, parent_info.st_ino, stat.S_IMODE(parent_info.st_mode),
                     parent_info.st_mtime_ns, parent_info.st_ctime_ns] != restoration['parent_identity']
                        or [control_info.st_dev, control_info.st_ino] != restoration['control_identity']):
                    raise StateConflict('Actual restoration parent/control descriptors changed')
                with regular_file(parent, path.name) as stream:
                    if _identity(os.fstat(stream.fileno())) != restoration['leaf_identity']:
                        raise StateConflict('Generator output identity changed before restoration')
                    _move(parent, path.name, folder, 'failed-output')
                    try:
                        moved_info = os.stat('failed-output', dir_fd=folder, follow_symlinks=False)
                        if not stat.S_ISREG(moved_info.st_mode) or _identity(moved_info) != restoration['leaf_identity']:
                            raise StateConflict('Moved output is a concurrent replacement')
                        with regular_file(folder, 'failed-output') as moved:
                            if _identity(os.fstat(moved.fileno())) != restoration['leaf_identity']:
                                raise StateConflict('Moved output changed while opening')
                    except (OSError, ValueError, StateConflict) as exc:
                        try:
                            _move(folder, 'failed-output', parent, path.name)
                        except OSError:
                            # Atomic NOREPLACE itself checks the FD-relative name.
                            # Keep the quarantine and any new original-name entry.
                            pass
                        raise StateConflict('Concurrent output replacement was preserved; restoration cannot continue') from exc
    if restoration_scene(candidates, rid, key, value, restoration, before, failed) != 'restored':
        raise StateConflict('Generator output restoration has not reached its exact preimage')
    complete = {**restoration, 'phase': 'completed'}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if store.checkpoint_get_db(db, rid, restore_key) != restoration:
            raise StateConflict('Generator restoration producer changed before completion')
        if complete != restoration:
            store._put(db, rid, restore_key, complete)
    return key, complete
