"""Freeze the normal resolver recipe for the exact sealed initial repair task."""
from pathlib import Path

from . import candidate_initial_repair as repair
from . import candidate_initial_task as task_consumer
from .candidate_workspace import CandidateRef, source_identity_scope
from .environment import dependency_source_inputs
from .faults import StateConflict
from .models import parse_plan
from .profiles import ProjectProfile
from .util import digest


def _dependency_inputs(cfg, ref, sensitive_paths, data, plan, seal):
    source = Path(ref.source)
    selector = plan.environment_file or cfg.environment.environment_file or 'environment.yml'
    manifest = source / selector
    if (seal.entries.get(selector, {}).get('kind') != 'file'
            or manifest.is_symlink() or manifest.absolute() != manifest.resolve()):
        raise StateConflict('Initial repair environment selector is not part of the exact sealed source')
    for directory in (source, *(source / name for name in ('backend', 'frontend', 'api', 'web'))):
        manifest_path = directory / 'package.json'
        name = manifest_path.relative_to(source).as_posix()
        if manifest_path.is_file() and (seal.entries.get(name, {}).get('kind') != 'file'
                or manifest_path.absolute() != manifest_path.resolve()):
            raise StateConflict('Initial repair environment profile has a manifest outside its exact sealed source')
    with source_identity_scope(ref, sensitive_paths, data['placeholders']):
        profile = ProjectProfile.detect(source, cfg.project_profile)
        conda, recipe, additions, pip = dependency_source_inputs(source, cfg.environment,
            plan.environment_file, plan.requirements_file, protected=sensitive_paths)
    if conda != manifest:
        raise StateConflict('Initial repair environment selected a different resolver input')
    # The controller supplies the destination with -p; changing the YAML
    # display name/prefix or only formatting is not a changed solver recipe.
    solver = {key: value for key, value in recipe.items() if key not in {'name', 'prefix'}}
    return {'profile': {'name': profile.name, 'node_roots': [p.relative_to(source).as_posix() for p in profile.node_roots],
                         'has_frontend': profile.has_frontend},
        'conda_file': conda.relative_to(source).as_posix(), 'conda_solver': digest(solver),
        'preparation': digest([recipe, additions, pip.manifests, pip.requirements, pip.constraints,
                               pip.local, pip.local_roots, pip.local_paths, pip.source_paths])}


def _value(engine, db, rid, record, expected):
    store, candidates = engine.store, engine.authoring.candidates
    try:
        key = record['consumer']['initial_resolution_repair']
        old = record['inputs']['source']
        repair.require_author_response(engine, rid, record, expected, db=db)
        handoff = store.checkpoint_get_db(db, rid, key + '/task-consumer')
        if not handoff:
            raise StateConflict('Initial repair environment needs its exact normal sealed task consumer')
        new = CandidateRef.model_validate(handoff['after']['candidate'])
        data = candidates.record(new)
        if (task_consumer.consumer_image(store, db, rid, record, data) != handoff['after']
                or store.checkpoint_get_db(db, rid, old['task_key']) != handoff['after']
                or data['status'] != 'EXECUTION_AUTHORIZED'):
            raise StateConflict('Initial repair environment task, gate or evidence changed')
        before = CandidateRef.model_validate(old['candidate'])
        old_data = candidates.record(before)
        source_before, source_after = (candidates.verify_seal(ref, ref.seal) for ref in (before, new))
        if (before.id == new.id or before.source == new.source
                or source_after.predecessor != data['input_seal'] or source_after.origin != 'author'
                or data['author_seal'] != new.seal or data.get('derivations') or data.get('pending_derivation')
                or data.get('pending_runtime') or data.get('runtime_mounts')):
            raise StateConflict('Initial repair environment requires a distinct frozen author seal before any runtime derivation')
        cfg = engine.config.load()
        plan = parse_plan(store.checkpoint_get_db(db, rid, 'plan'))
        configuration = digest(cfg.model_dump(mode='json'))
        archived_controls = old['capture_record']['input']['input']['controls']
        if (digest(plan.model_dump()) != record['inputs']['plan_hash']
                or cfg.sensitive_paths != data['spec']['sensitive_paths']
                or configuration != archived_controls['config']):
            raise StateConflict('Initial repair environment plan, configuration or privacy scope changed')
        historical = _dependency_inputs(cfg, before, cfg.sensitive_paths, old_data, plan, source_before)
        current = _dependency_inputs(cfg, new, cfg.sensitive_paths, data, plan, source_after)
        for source in (before, new):
            candidates.verify_seal(source, source.seal)
        if historical['conda_solver'] == current['conda_solver']:
            raise StateConflict('Initial repair would repeat the unchanged Conda resolver inputs; preserve the original failure')
        return {'version': 1, 'owner': digest(record), 'consumer': digest(handoff), 'candidate': new.model_dump(),
            'execution_gate': data['execution_gate'], 'original_failed_candidate': before.model_dump(),
            'original_resolver_observation': digest(old['observation']),
            'configuration': configuration, 'plan': record['inputs']['plan_hash'],
            'selectors': {'environment_file': plan.environment_file, 'requirements_file': plan.requirements_file},
            'resolver_before': historical, 'resolver_after': current,
            'author_seal': new.seal, 'validation_input_seal': new.seal}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair environment input or original source is missing or corrupt') from exc


def reserve(engine, rid, record):
    """Reserve verified environment input only. No runtime path or process opens."""
    store = engine.store
    expected = repair.author_response_inputs(engine, record)
    base = record['consumer']['initial_resolution_repair']
    key = base + '/environment-input'
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING':
            raise StateConflict('Initial repair environment input needs the current running controller')
        frozen = _value(engine, db, rid, record, expected)
        saved = store.checkpoint_get_db(db, rid, key)
        if saved is not None:
            if saved != frozen:
                raise StateConflict('Initial repair environment input differs from its original reservation')
            return saved
        if store.checkpoint_get_db(db, rid, 'candidate-environment/' + frozen['candidate']['id']) is not None:
            raise StateConflict('Initial repair environment has unknown work without its original recipe')
        store._put(db, rid, key, frozen)
        return frozen
