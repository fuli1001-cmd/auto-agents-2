"""Presentation optimizations never grant a browser or approval shortcut."""
import base64
import json
from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator, ValidationError, validate
from test_context_plan import planner as planner
from test_prototype_review_reading import large_prototype_context, restore

from auto_agents_2 import prototype_actions as author
from auto_agents_2 import prototype_review_slots as slots
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata, strict_schema
from auto_agents_2.prototype_contract import prototype_output_contract
from auto_agents_2.prototype_media import reading_view
from auto_agents_2.prototype_review import PrototypeReview, review_basis
from auto_agents_2.prototype_review_completion import PrototypePart
from auto_agents_2.util import digest


def author_context(planner):
    actions = [
        dict(route="/open", action="click", selector="#open", value=""),
        dict(route="/open", action="expect_text", selector="p", value="Ready."),
        dict(route="/other", action="expect_visible", selector=".card", value="interaction:i1"),
    ]
    document = {"browser_actions": actions, "summary": "Complete previous candidate"}
    ref = planner.artifacts.put(document, "prototype-reentry-proposal")
    failed = json.dumps({"route": "/open", "failed_action": actions[1]})
    binding = {"checkpoint": "recovery/gate-history/2", "history_hash": "exact"}
    return {
        "workspace_authoring": {"purpose": "prototype", "contracts": {}},
        "controller_prototype_output": prototype_output_contract("workspace-files-v1"),
        "controller_prototype_reentry": {
            "status": "historical_reentry",
            "transition": {"checkpoint": binding["checkpoint"], "hash": "exact", "permit": "permit"},
            "candidates": [{**binding, "roles": ["previous"], "candidate": {"seal": "fixture"},
                            "proposal_hash": digest(document), "proposal": {"artifact": ref},
                            "reason": "Prototype browser checks failed: " + failed}]}}


def test_action_roundtrip_and_first_pass_rules(planner):
    context = author_context(planner)
    frozen = {}
    author.present(context, frozen, planner.artifacts)
    guide = frozen[author.KEY]
    assert guide["patch"]["suggested_indexes_to_inspect"] == [1]
    assert "actually handled" in guide["state_paths"] and "cancel from that form" in guide["state_paths"]
    schema = strict_schema(DocumentMetadata)
    base = author.wire_schema(schema, context, guide, planner.artifacts)
    assert "WHOLE" in schema["$defs"]["BrowserAction"]["properties"]["value"]["description"]
    original = deepcopy(base)
    response = DocumentMetadata(summary="Correct and extend").model_dump()
    response["browser_actions"] = {"mode": "patch", "edits": [
        {"index": 1, "selector": "p", "value": "Ready. Continue."}],
        "append": [dict(route="/new", selector=".restored", action="expect_visible", value="")]}
    validate(response, schema)
    complete = author.expand(response, base)
    canonical = DocumentMetadata.model_validate(complete).model_dump()
    assert canonical["browser_actions"] == [
        base[0], {**base[1], "value": "Ready. Continue."}, base[2], *response["browser_actions"]["append"]]
    assert base == original
    validate(canonical, strict_schema(DocumentMetadata))
    assert author.expand(canonical, base) == canonical
    assert author.expand({"browser_actions": []}, base)["browser_actions"] == []
    for index in (True, 0, 3, -1):
        changed = deepcopy(response)
        changed["browser_actions"]["edits"][0]["index"] = index
        with pytest.raises(ValueError):
            author.expand(changed, base)
    for edit, append in (([], []), (response["browser_actions"]["edits"] * 2, []), ([], [base[1]])):
        with pytest.raises(ValueError):
            author.expand({"browser_actions": {"mode": "patch", "edits": edit, "append": append}}, base)
    with pytest.raises(ValidationError):
        validate({**response, "browser_actions": {"mode": "patch", "append": []}}, schema)
    changed = deepcopy(guide)
    changed["patch"]["actions_hash"] = "wrong"
    with pytest.raises(StateConflict):
        author.wire_schema(strict_schema(DocumentMetadata), context, changed, planner.artifacts)
    context["controller_prototype_reentry"]["candidates"][0]["proposal_hash"] = "wrong"
    with pytest.raises(StateConflict):
        author.guide(context, planner.artifacts)


@pytest.mark.parametrize("kind", ["initial", "unverified", "older", "consent", "scenario", "followup"])
def test_no_implicit_action_base(planner, kind):
    context = author_context(planner)
    history = context["controller_prototype_reentry"]
    if kind == "initial":
        del context["controller_prototype_reentry"]
    elif kind == "unverified":
        history["status"] = "unverified_transition"
    elif kind == "older":
        history["transition"]["hash"] = "other"
    elif kind == "consent":
        history["candidates"][0]["consent"] = {"prior": True}
    elif kind == "scenario":
        context["workspace_authoring"]["contracts"]["prototype_scenario_repair"] = "document-only"
    else:
        context["prototype_answer"] = ["More details"]
    guide, actions = author.guide(context, planner.artifacts)
    assert actions is None and "patch" not in guide
    schema = strict_schema(DocumentMetadata)
    author.wire_schema(schema, context, guide, planner.artifacts)
    assert schema["properties"]["browser_actions"]["type"] == "array"


def scheduled_context():
    clauses = [dict(key=key, requirement_id="R", acceptance_index=i, behavior=key, quote=key,
                    source_ref="answer:old", owner=stage, due=stage, evidence="source")
               for i, (key, stage) in enumerate([("show form", "prototype"), ("save", "verify")])]
    source = {"status": "available", "raw_requirements": "show form", "submitted_answers": [
        {"id": "old", "answer": "show form and save"}, {"id": "new", "answer": "Change title"}]}
    spec = {"document": "show form", "requirements": [
        {"id": "R", "description": "Form", "acceptance": ["show form", "save"]}], "acceptance_schedule": clauses}
    return {"prototype_review_basis": review_basis(source, spec, {"identity": "fixture"}, []),
            "prototype_requirement_source": source}


def test_scheduled_wire_preserves_source_conflicts_and_forbids_duplicate_parent_defects():
    ctx = scheduled_context()
    contract = slots.contract(ctx)
    ids = {cid: key for key, cid in contract["criteria"].items()}
    due, = [cid for cid in ids if cid.startswith("clause:")]
    assert len(contract["deferred"]) == 1
    assert contract["due_by_requirement"][ids["requirement:0:R"]] == [ids[due]]
    assert contract["rules"][ids["answer:new"]] == "current"
    schema = slots.provider_schema(strict_schema(PrototypeReview), contract)
    slots.verdict_schema(schema, ctx)
    Draft202012Validator.check_schema(schema)
    finding = dict(severity="major", location="form", description="No button", evidence="Empty",
                   resolution="Add button", kind="defect", observation="Empty", evidence_refs=["candidate"],
                   owner="prototype", requested_capability="none", source_quote="")
    def allowed(cid, status, issue):
        row = schema["properties"]["answers"]["properties"][ids[cid]]
        validator = Draft202012Validator({**row, "$defs": schema["$defs"]})
        return validator.is_valid(dict(status=status, rationale="Checked", evidence_refs=["candidate"],
                                       findings=[issue] if issue else []))

    gap = {**finding, "kind": "evidence_gap", "requested_capability": "supported_browser_actions"}
    for cid in ("requirement:0:R", "user:original", "specification:document", "answer:old"):
        assert not allowed(cid, "violated", finding)
        assert not allowed(cid, "unverified", gap)
        assert allowed(cid, "unverified", {**gap, "owner": "clarify", "source_quote": "show form",
                                            "requested_capability": "none"})
        assert allowed(cid, "satisfied", {**finding, "kind": "advisory", "severity": "minor"})
    assert allowed(due, "violated", finding) and allowed("answer:new", "violated", finding)
    assert not allowed(due, "later_stage", None)
    assert not allowed(due, "violated", {**finding, "owner": "controller"})
    assert not allowed("stage:prototype", "unverified", {**gap, "owner": "controller",
                                                        "requested_capability": "unavailable"})
    ctx["prototype_review_completion"] = {"prior_findings": {"old": {"criterion_id": "requirement:0:R"}},
                                          "pending_criterion_ids": ["requirement:0:R"]}
    restricted = slots.contract(ctx)
    assert restricted["eligible_targets"] == {"f1": [ids["requirement:0:R"], ids[due]]}
    wire = slots.provider_schema(strict_schema(PrototypePart), restricted)
    prop = wire["properties"]["dispositions"]["properties"]["f1"]["anyOf"][0]
    assert prop["properties"]["criterion_slot"]["enum"] == ["", ids["requirement:0:R"], ids[due]]
    assert "rules" not in slots.contract(ctx, version=1)


def test_large_supplement_prioritizes_links_and_keeps_original_evidence(planner, tmp_path):
    ctx, _, history = large_prototype_context(planner, distinct_images=True)
    current = "requirement:0:R1"
    issue = {"criterion_id": current, "observation": "See image:8:0", "location": "/index.html?case=12"}
    ctx["prototype_review_completion"] = {
        "pending_criterion_ids": [current], "pending_dimensions": [], "prior_findings": {"abc": issue},
        "retained_items": {"stage:prototype": {"coverage": {"status": "unverified"}, "findings": [issue]}}}
    ctx["ui_reference"] = {"scenarios": [{"route": "/index.html?case=2", "requirements": ["R1"]}]}
    original = deepcopy(ctx)
    view = planner.prepare("review", ctx, tmp_path).payload
    focused = view["prototype_review_completion"]
    rows = restore(planner, focused["related_browser_rows"])
    assert set(rows) == {"4", "5", "8", "9", "24", "25"}
    assert all(row == original["browser_evidence"][int(i)] for i, row in rows.items())
    assert focused["retained_findings"] == [issue]
    assert focused["related_browser_rows"]["required_read"]
    assert not view["browser_evidence"]["required_read"]
    assert restore(planner, view["browser_evidence"]) == original["browser_evidence"]
    assert history in view["controller_prototype_reentry"]["nested_materials"]
    assert restore(planner, view["prototype_review_basis"]["criteria"]) == original["prototype_review_basis"]["criteria"]
    assert ctx == original
    ctx["prototype_review_completion"]["pending_dimensions"] = ["consistency"]
    assert planner.prepare("review", ctx, tmp_path).payload["browser_evidence"]["required_read"]


def test_public_media_reading_copies_preserve_code_and_originals(planner, tmp_path):
    directory = tmp_path / "design/prototypes"
    directory.mkdir(parents=True)
    blob = base64.b64encode(b"a" * 105000).decode()
    source = '<script type="application/octet-stream">\n' + blob + '\n</script>\n<script>show()</script>'
    (directory / "index.html").write_text(source)
    (directory / "private.html").write_text(source)
    (directory / "link.html").symlink_to("private.html")
    css = 'body { background: url("data:image/png;base64,' + blob[:6000] + '") }'
    (directory / "style.css").write_text(css)
    view = ContextPlanner(planner.artifacts, ["design/prototypes/private.html"]).prepare(
        "prototype", {"workspace_authoring": {"purpose": "prototype"}, "project": {}}, tmp_path).payload["project"]
    entries = {row["path"]: row for row in view["files"] + view["read_on_demand"]}
    assert set(entries) == {"design/prototypes/index.html", "design/prototypes/style.css"}
    for path, original in (("design/prototypes/index.html", source), ("design/prototypes/style.css", css)):
        row = entries[path]
        text = planner.artifacts.read(row["reading_copy"]["artifact"])
        assert "embedded media 1" in text and blob[:500] not in text
        assert text.count("\n") == original.count("\n")
        assert (tmp_path / path).read_text() == original
        assert row["source_hash"] == digest(original)
    assert "show()" in reading_view(source)[0]
    assert not reading_view("<script>" + blob + "</script>")
    assert not reading_view("data:image/png;base64," + blob[:40])
