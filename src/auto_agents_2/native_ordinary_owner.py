"""Read the normal controller owner before considering a native-provider launch."""

from pathlib import Path
from types import SimpleNamespace

from .candidate_workspace import CandidateRef, CandidateWorkspace, SourceSeal
from .errors import PolicyViolation
from .faults import StateConflict
from .models import ReviewResult, strict_schema
from .provider_permissions import invocation_role
from .recovery_identity import binding_matches_failure
from .review_evidence import consumer_key
from .util import digest
from .workspace import tree_hash


def ordinary_owner(router, stage, context, schema, workspace, run, operation, fresh, access, policy_ref, *, rows=None,
                   task_repair=False, generator_recheck=False):
    """Bind existing task, writer or independent review; issue no authority."""
    if access is None or access.candidate is None:
        return None
    purpose = 'task_plan_recheck' if generator_recheck else 'task_repair' if task_repair else 'implementation'
    role = {('implement', purpose): 'author',
            ('review', 'implementation_review'): 'read_only'}.get((stage, access.purpose))
    if role is None:
        return None
    if generator_recheck and role != 'read_only':
        raise PolicyViolation('Generator plan continuation only permits ordinary review')
    if not fresh:
        raise PolicyViolation('Ordinary native owner requires its exact schema and a fresh session')
    store = router.store
    authority_wire = role == 'read_only' and (schema is not ReviewResult or context.get('controller_review_basis') is not None)
    if authority_wire:
        from .review_authority import review_schema

        if schema is not review_schema(ReviewResult, False) or context.get('review_kind') != 'implementation':
            raise PolicyViolation('Ordinary native owner requires its exact controller-generated review schema')
    ref = access.candidate
    if workspace != Path(ref.source) or ref.run != run:
        raise PolicyViolation('Ordinary native owner changed the candidate workspace')
    candidates = CandidateWorkspace(store, None)
    data = candidates.record(ref)
    spec = data['spec']
    if role == 'author':
        from .authoring import registered_author_schema
        if schema is not registered_author_schema(stage, purpose, spec):
            raise PolicyViolation('Ordinary writer schema differs from its candidate reservation')
    if ((spec['stage'], spec['purpose']) != ('implement', purpose)
            or spec['run'] != run or data.get('skill_policy_ref') != policy_ref
            or bool(data.get('parent')) != (task_repair or generator_recheck)
            or bool(data.get('initialization')) != generator_recheck or data.get('inspection_owner')):
        raise PolicyViolation('Ordinary native owner cannot borrow a special candidate purpose')
    task = context.get('task', {})
    task_key = 'develop/task/' + spec['task']
    if task.get('id') != spec['task'] or not generator_recheck and spec['operation'] != task_key:
        raise PolicyViolation('Ordinary native owner lost the original task')
    cfg = router.config.load()
    selection = cfg.active_provider
    selected = cfg.providers[selection]
    level = cfg.efforts.get(stage, cfg.efforts.get('review', 'balanced'))
    if level not in selected.profile_map:
        raise PolicyViolation('Ordinary native owner has no selected stage profile')
    with store.connect() as db:
        db.execute('BEGIN')

        def get(name):
            return store.checkpoint_get_db(db, run, name)

        if (get('skills/policy') != policy_ref or get(candidates._key(ref.id)) != data
                or db.execute('SELECT status FROM runs WHERE id=?', (run,)).fetchone()[0] != 'RUNNING'):
            raise PolicyViolation('Ordinary native owner changed before admission')
        saved = get(task_key)
        state = get('task_state/' + spec['task'])
        if (not saved or not state or saved.get('output_protocol') != spec['protocol']
                or saved.get('generation') != spec['generation']
                or str(state.get('revision')) != spec['revision']
                or saved.get('contracts') != spec['contracts'] or saved.get('request', {}).get('task') != task):
            raise PolicyViolation('Ordinary native owner lost the normal task consumer')
        if role == 'author':
            key = 'authoring/' + digest([task_key, spec['generation']])
            record = get(key)
            if (not record or access.mode != 'candidate_write' or record.get('status') != 'dispatched'
                    or record.get('candidate') != ref.model_dump() or record.get('access') != access.model_dump()
                    or saved['phase'] != 'authoring' or state.get('implementation') != 'in_progress'
                    or any(context.get(name) != value for name, value in record['context'].items())):
                raise PolicyViolation('Ordinary native author lost its registered writer request')
            attempt = record['attempt']
        else:
            key = consumer_key(SimpleNamespace(id=spec['task']))
            record = get(key)
            operation_key = task_key + '/candidate-review/' + digest([
                ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])
            checks = saved.get('checks')
            observation = context.get('verification_observation') or {}
            if (access.mode != 'read_only' or data['status'] != 'EXECUTION_AUTHORIZED'
                    or saved.get('phase') != 'tested' or saved.get('candidate') != ref.model_dump()
                    or operation != operation_key or not record or record != {
                        'phase': 'pending', 'checks': checks, 'observation': digest(checks)}
                    or not isinstance(checks, list) or context.get('checks') != checks
                    or observation.get('checks_hash') != digest(checks)
                    or observation.get('source_hash') != saved.get('source_hash')
                    or context.get('source_hash') != saved.get('source_hash')
                    or context.get('review_kind') != 'implementation' or context.get('candidate_seal') != ref.seal
                    or context.get('implementation') != saved.get('implementation')):
                raise PolicyViolation('Ordinary native reviewer lost its exact independent verification consumer')
            attempt = digest([operation, record['observation']])
        if invocation_role(stage, access, candidates, run=run, operation=operation, attempt=attempt) != role:
            raise PolicyViolation('Ordinary native owner cannot use another role')
        if authority_wire:
            # Recompute after verifying the pending candidate and its seal.
            # A caller-rehashed approximation of the basis is no authority.
            from .artifacts import ArtifactStore
            from .workflow_authority import WorkflowAuthority

            authority = WorkflowAuthority(SimpleNamespace(store=store, config=router.config,
                                                           artifacts=ArtifactStore(store.root)))
            expected, expected_schema = authority.prepare(run, stage, context, ReviewResult, workspace, operation)
            if expected_schema is not schema or any(context.get(key) != expected.get(key)
                    for key in ('controller_review_basis', 'controller_review_reading')):
                raise PolicyViolation('Ordinary native owner requires its exact controller-generated review basis')
        if rows is not None:
            rows.update({candidates._key(ref.id): data, 'skills/policy': policy_ref,
                         task_key: saved, 'task_state/' + spec['task']: state, key: record})
        return {'version': 1, 'run': run, 'stage': stage, 'role': role, 'operation': operation,
                'attempt': attempt, 'provider': selection, 'kind': selected.kind, 'level': level,
                'policy': policy_ref, 'access': digest(access.model_dump()), 'source_seal': access.input_seal,
                'request': digest([context, strict_schema(schema)]), 'candidate': digest(data),
                'task': digest(saved), 'state': digest(state), 'producer': key, 'producer_hash': digest(record)}


def bind_task_repair(candidates, get, rows, ref, data, *, diagnosing=False):
    """Only a same-baseline successor with its own controller-issued repair permit."""
    spec = data["spec"]
    task_id = spec["task"]
    task_key = "develop/task/" + task_id
    task = get(task_key) or {}
    previous = task.get("previous_evidence") or {}
    parent_data = data.get("parent")
    if (not parent_data or parent_data != task.get("parent_candidate") or parent_data != previous.get("candidate")
            or task.get("generation") != spec["generation"] or task.get("contracts") != spec["contracts"]
            or spec["operation"] != task_key or task.get("output_protocol") != spec["protocol"]
            or task.get("base") != data.get("baseline_commit") or previous.get("base") != task.get("base")
            or previous.get("phase") != "rejected" or previous.get("scope_refusal")
            or task.get("baseline_initialization") or data.get("initialization")):
        raise StateConflict("Task repair lost its exact predecessor or normal task owner")
    parent = CandidateRef.model_validate(parent_data)
    parent_key = candidates._key(parent.id)
    predecessor = candidates.record(parent)
    input_seal = SourceSeal.model_validate(candidates.artifacts.json(data["input_seal"]))
    history_key = "candidate/task-history/" + task_id + "/" + digest(previous)
    if (parent.run != ref.run or get(parent_key) != predecessor or get(history_key) != previous
            or predecessor["baseline_commit"] != task["base"] or predecessor["spec"]["task"] != task_id
            or predecessor["spec"]["origin"] != spec["origin"] or input_seal.predecessor != parent.seal):
        raise StateConflict("Task repair ancestry or archived failure changed")
    candidates.verify_seal(parent, parent.seal)

    rechecking = bool(task.get("unfinished_recheck"))
    permit_key = spec["permits"][0] if rechecking and len(spec["permits"]) == 1 else task.get("recovery_permit")
    if not permit_key or spec["permits"] != [permit_key] or not permit_key.startswith("recovery/permits/"):
        raise StateConflict("Task repair lost its original permit")
    permit = get(permit_key) or {}
    binding_key = permit_key.replace("/permits/", "/authorization-inputs/", 1)
    binding = get(binding_key) or {}
    action = permit.get("action") or {}
    outcome = permit.get("outcome") or {}
    results = outcome.get("tasks", {})
    if diagnosing or rechecking:
        current_outcome = results.get(task_id, {}).get("status") == "failed"
    else:
        current_outcome = permit.get("phase") == "started" and task_id not in results
    failure = (previous.get("feedback") or {}).get("failure") or {}
    source = tree_hash(Path(parent.source))
    if (action.get("action") != "repair" or task_id not in action.get("task_ids", [])
            or task_id not in outcome.get("expected_tasks", []) or not current_outcome
            or action.get("failure_id") != failure.get("id") or not binding_matches_failure(binding, failure)
            or permit.get("source_hash") != source or binding.get("source_hash") != source
            or permit.get("plan_hash") != digest(get("plan")) or binding.get("plan_hash") != permit.get("plan_hash")
            or permit.get("task_scopes", {}).get(task_id) != spec["allowed_paths"]
            or permit.get("authority_sources") != task.get("authority_sources")):
        raise StateConflict("Task repair permit no longer matches its source, plan and task scope")
    rows.update({task_key: task, parent_key: predecessor, history_key: previous,
                 permit_key: permit, binding_key: binding})
    return permit["authority_sources"]
