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


@pytest.mark.parametrize("seed", ["structural", "production", "semantic", "source", "unknown_inputs", "repair", "global_repair"])
def test_controller_union_keeps_dependency_inspections_distinct_from_writers(seed):
    from types import SimpleNamespace

    from auto_agents_2.models import Command
    from auto_agents_2.plan_proposals import DesignImpactRow, DesignPlanImpact, design_impact_sets
    previous, _, _ = sample()
    template = previous.tasks[0]
    tasks = [template.model_copy(update={"id": name, "origin_id": name, "depends_on": depends,
             "allowed_paths": [name.lower() + ".py"],
             "checks": [Command(argv=["EXAMPLE_CHECK"], cwd="checks", inputs=[name.lower() + ".py"])]})
             for name, depends in (("P", []), ("C", ["P"]), ("U", []))]
    old = previous.model_copy(update={"tasks": tasks})
    # Old dependency obligations remain even when the proposed graph removes one.
    new = old.model_copy(update={"tasks": [t.model_copy(update={"depends_on": []}) if t.id == "C" else t for t in tasks]})
    rows = [DesignImpactRow(id=t.id, before_hash=digest(t.model_dump()), disposition="retain", reason="proposal") for t in tasks]
    globals_ = []
    args = {}
    if seed in {"structural", "production"}:
        args[seed] = ["P"]
    elif seed == "semantic":
        rows[0] = rows[0].model_copy(update={"disposition": "recheck"})
    elif seed == "repair":
        rows[0] = rows[0].model_copy(update={"disposition": "repair"})
    elif seed == "source":
        args["changed_paths"] = ["p.py"]  # Inputs are root-relative, despite cwd=checks.
    elif seed == "unknown_inputs":
        old.tasks[0].checks[0].inputs = []
        args["changed_paths"] = ["docs/aa2/design.md"]
    else:
        globals_ = [DesignImpactRow(id="global:final_checks", before_hash="old", disposition="repair", reason="needs owner")]
    review = SimpleNamespace(approved=True, design_impact=DesignPlanImpact(input_hash="fixture", tasks=rows, globals=globals_))
    result = design_impact_sets(old, new, review, **args)
    if seed == "global_repair":
        assert result["repair"] == [] and result["recheck"] == ["C", "P", "U"]
        assert result["unassigned_repair_obligations"] == ["global:final_checks"]
    else:
        assert result["affected"] == ["C", "P"] and result["retain"] == ["U"]
        assert result["repair"] == (["P"] if seed == "repair" else [])
        assert result["recheck"] == (["C"] if seed == "repair" else ["C", "P"])


@pytest.mark.parametrize("disposition", ["recheck", "repair"])
def test_nonretain_task_always_seeds_itself_even_with_an_explicit_other_target(disposition):
    from types import SimpleNamespace

    from auto_agents_2.plan_proposals import DesignPlanImpact, design_impact_sets
    previous, _, _ = sample()
    task = previous.tasks[0]
    tasks = [task.model_copy(update={"id": name, "origin_id": name, "depends_on": depends})
             for name, depends in (("P", []), ("C", ["P"]), ("U", []))]
    plan = previous.model_copy(update={"tasks": tasks})
    impact = DesignPlanImpact(input_hash="fixture", globals=[], tasks=[
        {"id": t.id, "before_hash": digest(t.model_dump()), "disposition": disposition if t.id == "P" else "retain",
         "task_ids": ["U"] if t.id == "P" else [], "reason": "Explicit impact fixture"} for t in tasks])
    result = design_impact_sets(plan, plan, SimpleNamespace(approved=True, design_impact=impact))
    assert result["affected"] == ["C", "P", "U"] and result["retain"] == []
    assert result["repair"] == (["P", "U"] if disposition == "repair" else [])
    assert result["recheck"] == (["C"] if disposition == "repair" else ["C", "P", "U"])


@pytest.mark.parametrize("input_path", ["shared/*.py", "./shared", "shared//", "shared//nested", "shared\\x.py", "/shared", "shared/../elsewhere"])
def test_input_glob_or_noncanonical_alias_requires_only_task_and_descendant_recheck(input_path):
    from types import SimpleNamespace

    from auto_agents_2.models import Command
    from auto_agents_2.plan_proposals import DesignPlanImpact, design_impact_sets
    previous, _, _ = sample()
    task = previous.tasks[0]
    tasks = [task.model_copy(update={"id": name, "origin_id": name, "depends_on": depends,
        "allowed_paths": [name.lower() + ".py"],
        "checks": [Command(argv=["EXAMPLE_CHECK"], inputs=[input_path if name == "P" else name.lower() + ".py"])]})
        for name, depends in (("P", []), ("C", ["P"]), ("U", []))]
    plan = previous.model_copy(update={"tasks": tasks})
    impact = DesignPlanImpact(input_hash="fixture", globals=[], tasks=[
        {"id": t.id, "before_hash": digest(t.model_dump()), "disposition": "retain", "reason": "Authored claim only"}
        for t in tasks])
    result = design_impact_sets(plan, plan, SimpleNamespace(approved=True, design_impact=impact), changed_paths=["shared/x.py"])
    assert result["affected"] == result["recheck"] == ["C", "P"]
    assert result["retain"] == ["U"] and result["repair"] == []
