"""Complete design-impact proposals use normal materialization, never approval."""
import copy

import pytest
from test_plan_proposals import sample

from auto_agents_2.errors import AA2Error
from auto_agents_2.models import strict_schema
from auto_agents_2.plan_proposals import (
    PROTOCOL_KEY,
    DesignPlanMetadata,
    EvidencePlanMetadata,
    current_protocol,
    design_impact_catalog,
    materialize,
    protocol,
)
from auto_agents_2.util import digest


def proposal():
    previous, ctx, original = sample()
    catalog = design_impact_catalog(previous)
    transition = {"version": 1, "reentry": "controlled-fixture-only", "publication": "EXAMPLE_NOT_AN_APPROVAL",
                  "plan_hash": digest(previous.model_dump()), **catalog}
    transition["binding"] = digest(transition)
    ctx.update({PROTOCOL_KEY: protocol("workspace-files-v1", design_impact=True),
                "delivery_design_transition": transition})
    impact = {"input_hash": transition["binding"], **{name: [
        {**row, "disposition": "retain", "reason": "Synthetic unchanged contract proposal"} for row in catalog[name]]
        for name in ("tasks", "globals")}}
    raw = original.model_dump(exclude={"document"})
    raw["design_impact"] = impact
    return previous, ctx, DesignPlanMetadata.model_validate(raw)


def test_complete_impact_is_kept_in_author_proposal_without_changing_normative_plan_contract():
    previous, ctx, value = proposal()
    full = materialize(value, previous, ctx)
    base = EvidencePlanMetadata.model_validate(value.model_dump(exclude={"design_impact"}))
    normal_context = {**ctx, PROTOCOL_KEY: protocol("workspace-files-v1")}
    assert full == materialize(base, previous, normal_context)
    assert value.design_impact.input_hash == ctx["delivery_design_transition"]["binding"]
    assert "design_impact" in value.model_dump() and "design_impact" not in full.model_dump()
    assert full.evidence_contract == previous.evidence_contract
    assert "document" not in strict_schema(DesignPlanMetadata)["properties"]
    assert "design_impact" not in strict_schema(EvidencePlanMetadata)["properties"]


@pytest.mark.parametrize("damage", ["missing_task", "duplicate_task", "unknown_task", "task_hash",
                                  "missing_global", "duplicate_global", "global_hash", "input", "catalog"])
def test_impact_cannot_omit_duplicate_or_rebind_any_old_contract(damage):
    previous, ctx, value = proposal()
    raw = value.model_dump()
    impact = raw["design_impact"]
    if damage == "missing_task":
        impact["tasks"].pop()
    elif damage == "duplicate_task":
        impact["tasks"].append(copy.deepcopy(impact["tasks"][0]))
    elif damage == "unknown_task":
        impact["tasks"][0]["id"] = "unrelated-task"
    elif damage == "task_hash":
        impact["tasks"][0]["before_hash"] = "different-task"
    elif damage == "missing_global":
        impact["globals"].pop()
    elif damage == "duplicate_global":
        impact["globals"].append(copy.deepcopy(impact["globals"][0]))
    elif damage == "global_hash":
        impact["globals"][0]["before_hash"] = "different-global"
    elif damage == "input":
        impact["input_hash"] = "another-input"
    else:
        ctx["delivery_design_transition"]["globals"].pop()
    with pytest.raises(AA2Error):
        materialize(DesignPlanMetadata.model_validate(raw), previous, ctx)


def test_design_protocol_cannot_be_used_as_a_legacy_file_body_or_without_impact():
    previous, ctx, value = proposal()
    with pytest.raises(AA2Error):
        protocol(None, design_impact=True)
    assert not current_protocol({"version": 3})
    base = EvidencePlanMetadata.model_validate(value.model_dump(exclude={"design_impact"}))
    with pytest.raises(AA2Error):
        materialize(base, previous, ctx)
