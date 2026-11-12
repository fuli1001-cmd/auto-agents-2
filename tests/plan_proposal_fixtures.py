"""Test authors explicitly translate scenario full contracts to the new proposal shape.

This is fixture construction only. Production has no old-response fallback.
The helper never repairs/deletes a scenario delta; exact old/new rows are compared.
"""
from auto_agents_2.models import parse_plan
from auto_agents_2.plan_proposals import PROTOCOL_KEY, EvidencePlanPatch, materialize, protocol
from auto_agents_2.plan_revision import PlanPatch
from auto_agents_2.util import digest


def proposal_response(patch, context, schema):
    if schema is PlanPatch:
        return patch
    assert schema is EvidencePlanPatch
    assert patch.evidence_contract is not None, "Use a frozen legacy fixture to test an omitted legacy contract"
    before = parse_plan(context["plan"]).evidence_contract
    after = patch.evidence_contract
    assert after.catalog_hash == context["controller_evidence_capabilities"]["hash"]
    assert after.source_binding == context["evidence_requirement_source"]["hash"]
    old = {row.id: row for row in before.obligations} if before else {}
    new = {row.id: row for row in after.obligations}
    assert len(new) == len(after.obligations)
    changes = []
    for identity, row in old.items():
        if identity not in new:
            changes.append(dict(operation="remove", obligation_id=identity, previous_hash=digest(row.model_dump())))
        elif row != new[identity]:
            changes.append(dict(operation="replace", obligation_id=identity, previous_hash=digest(row.model_dump()),
                                replacement=new[identity].model_dump()))
    changes.extend(dict(operation="add", obligation=row.model_dump()) for identity, row in new.items() if identity not in old)
    update = dict(mode="amend", base_contract_hash=digest(before.model_dump() if before else None), changes=changes)
    if before == after:
        update = dict(mode="preserve", base_contract_hash=digest(before.model_dump()))
    return EvidencePlanPatch(**patch.model_dump(exclude={"evidence_contract"}), proposal_version=1,
                             base_plan_hash=digest(context["plan"]), evidence_update=update)


def full_response(response, context):
    # Scenario data uses a literal document before CodingAgent writes it. This
    # temporary fixture contract is never sent to a production author or stored.
    if isinstance(response, EvidencePlanPatch) and context.get(PROTOCOL_KEY, {}).get('output_protocol') == 'workspace-files-v1':
        context = {**context, PROTOCOL_KEY: protocol()}
    return (materialize(response, parse_plan(context["plan"]), context)
            if isinstance(response, EvidencePlanPatch) else response)


async def freeze_legacy_author(workflow, rid, record, *, transform=None, frozen_transform=None):
    """Seed an actually persisted historical response, never a new legacy call.

    Stop before allocating a new-protocol candidate, then use the test author's
    scenario method to construct old bytes at the normalized historical boundary.
    All subsequent production invocations must consume those exact saved bytes.
    """
    import asyncio

    from auto_agents_2.evidence import invocation_identity
    from auto_agents_2.plan_candidates import PlanCandidates
    from auto_agents_2.plan_proposals import PROTOCOL_KEY
    from auto_agents_2.workspace import tree_hash

    author = PlanCandidates.author
    async def before_author(*args, **kwargs):
        raise asyncio.CancelledError()
    PlanCandidates.author = before_author
    try:
        try:
            await workflow.recovery.resume(rid)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Author boundary was not reached")
    finally:
        PlanCandidates.author = author
    identity = f"{record.id}/1"
    key = "recovery/patch-context/" + identity
    frozen = workflow.store.get(rid, key)
    assert frozen.pop(PROTOCOL_KEY)
    if frozen_transform:
        frozen_transform(frozen)
    workflow.store.checkpoint(rid, key, frozen)
    workflow.store.checkpoint(rid, "recovery/patch-progress-basis/" + identity, None)
    assert workflow.store.get(rid, "candidate/plan-amendment/" + identity) is None

    invoke_once = workflow._invoke_once
    async def persist_old(stage, context, schema, workspace, run, operation, fresh=False, **kwargs):
        if stage == "plan" and schema is PlanPatch:
            assert kwargs.get("_persisted_only"), "Production may only consume this persisted legacy operation"
            response = await workflow.agent._respond(stage, context, schema, workspace, run, operation, fresh)
            if transform:
                response = transform(response)
            raw = response.model_dump()
            value = {"identity": invocation_identity(stage, context, schema, workspace,
                        workflow.config.load(), tree_hash(workspace), None),
                     "result": raw, "artifact": workflow.artifacts.put(raw, "plan")}
            workflow.store.checkpoint(rid, "invocation/" + operation, value)
            raise asyncio.CancelledError()
        return await invoke_once(stage, context, schema, workspace, run, operation, fresh, **kwargs)
    workflow._invoke_once = persist_old
    try:
        try:
            await workflow.recovery.resume(rid)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Historical persistence boundary was not reached")
    finally:
        workflow._invoke_once = invoke_once
    saved = workflow.store.get(rid, "invocation/recovery/patch/" + identity)
    assert saved["result"].get("document") and "output_protocol" not in saved["result"]
    return saved
