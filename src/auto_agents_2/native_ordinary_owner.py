"""Read the normal controller owner before considering a native-provider launch."""

from pathlib import Path

from .candidate_workspace import CandidateWorkspace
from .errors import PolicyViolation
from .models import ImplementationMetadata, ReviewResult, strict_schema
from .provider_permissions import invocation_role
from .review_evidence import consumer_key
from .util import digest


def ordinary_owner(router, stage, context, schema, workspace, run, operation, fresh, access, policy_ref):
    """Bind existing task, writer or independent review; issue no authority."""
    if access is None or access.candidate is None:
        return None
    role = {('implement', 'implementation'): 'author',
            ('review', 'implementation_review'): 'read_only'}.get((stage, access.purpose))
    if role is None:
        return None
    if not fresh or schema is not (ImplementationMetadata if role == 'author' else ReviewResult):
        raise PolicyViolation('Ordinary native owner requires its exact schema and a fresh session')
    store = router.store
    ref = access.candidate
    if workspace != Path(ref.source) or ref.run != run:
        raise PolicyViolation('Ordinary native owner changed the candidate workspace')
    candidates = CandidateWorkspace(store, None)
    data = candidates.record(ref)
    spec = data['spec']
    if (spec['stage'] != 'implement' or spec['purpose'] != 'implementation'
            or spec['run'] != run or data.get('skill_policy_ref') != policy_ref
            or data.get('parent') or data.get('initialization') or data.get('inspection_owner')):
        raise PolicyViolation('Ordinary native owner cannot borrow a special candidate purpose')
    task = context.get('task', {})
    task_key = 'develop/task/' + spec['task']
    if task.get('id') != spec['task'] or spec['operation'] != task_key:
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
            from types import SimpleNamespace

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
        return {'version': 1, 'run': run, 'stage': stage, 'role': role, 'operation': operation,
                'attempt': attempt, 'provider': selection, 'kind': selected.kind, 'level': level,
                'policy': policy_ref, 'access': digest(access.model_dump()), 'source_seal': access.input_seal,
                'request': digest([context, strict_schema(schema)]), 'candidate': digest(data),
                'task': digest(saved), 'state': digest(state), 'producer': key, 'producer_hash': digest(record)}
