"""Exercise the rendered request together with its actual model-facing schema."""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from authority_review_fixtures import authority_review
from jsonschema import Draft202012Validator
from response_fields_fixtures import native_answers
from test_context_plan import planner  # noqa: F401

from auto_agents_2 import intake_contract, intake_edits
from auto_agents_2.authoring import author_context, author_instructions
from auto_agents_2.execution_stages import stage_contract
from auto_agents_2.models import ReviewResult
from auto_agents_2.prompts import COVERAGE_VERIFICATION, PromptCompiler, response_instructions
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import make_basis, review_schema, validate_review
from auto_agents_2.review_reading import reading_contract
from auto_agents_2.util import digest
from auto_agents_2.visual_design import VISUAL_FOCUS


def delivered(prompt):
    return json.loads(prompt.split("<context>\n", 1)[1].split("\n</context>", 1)[0])


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.3-astra", "gemini-fixture", "claude-fixture", ""])
def test_large_protection_review_uses_wire_format_without_rewriting_the_basis(planner, tmp_path, model):  # noqa: F811
    ctx = {"review_kind": "test_changes", "candidate_protocol": "workspace-files-v1",
           "specification": {"frontend": False}, "candidate_changes": {"delta": ["tests/test_add.py"]}}
    basis = make_basis("test_changes", ctx, original="Preserve the original integer tests. " * 1250,
                       specification=ctx["specification"])
    ctx.update(controller_review_basis=basis, controller_review_reading=reading_contract(basis))
    assert ctx["controller_review_reading"]
    schema = review_schema(ReviewResult)
    fields = frozen_fields(schema, ctx, 1)
    view = planner.prepare("review", ctx, tmp_path).payload
    original = deepcopy(view)
    legacy = PromptCompiler().compile("review", view, model)[0]
    prompt = PromptCompiler().compile("review", {**view, "controller_answer_positions": fields.guide}, model)[0]
    assert view == original
    assert "copy those exact identities into authority" in legacy
    assert "maps every top-level finding" in legacy
    assert "copy those exact identities into authority" not in prompt
    assert "maps every top-level finding" not in prompt
    assert "Return authority bound to" not in prompt
    assert "PRE-EXECUTION" in prompt and "BEFORE application" not in prompt
    assert "Multiple replace changes" not in prompt and VISUAL_FOCUS not in prompt
    rendered = delivered(prompt)
    assert rendered["controller_review_basis"]["hash"] == basis["hash"]
    assert rendered["controller_review_basis"]["criteria"] == original["controller_review_basis"]["criteria"]
    answer = native_answers(authority_review(ctx, approved=False).model_dump(), fields.guide, fields.schema)
    check = Draft202012Validator(fields.schema)
    check.validate(answer)
    assert not check.is_valid({**answer, "authority": {**answer["authority"], "basis_hash": basis["hash"]}})
    result = fields.restore(answer)
    assert not result["approved"] and result["findings"]
    validate_review(result, basis)


@pytest.mark.parametrize("purpose", ["visual_nomination", "visual_direction", "visual_compositions",
                                     "visual_alternatives", "prototype"])
def test_only_sample_and_prototype_writers_receive_edit_directions(purpose):
    text = author_instructions("prototype", purpose)
    if purpose in {"visual_nomination", "visual_direction"}:
        assert "Do not edit files" in text
        assert "Edit the supplied" not in text and "edit batch" not in text
    else:
        assert "Edit the supplied" in text and "allowed_paths" in text
    assert "Stop a denied operation" in text and "Return ONLY metadata" in text


@pytest.mark.parametrize("stage", ["decision", "recovery_diagnosis"])
def test_only_exact_timing_record_can_replace_repeated_guidance(stage):
    record = stage_contract()
    evidence = {"controller_stage_contract": record}
    ctx = {"decision_request": {"evidence": evidence}} if stage == "decision" else evidence
    text = PromptCompiler().compile(stage, ctx)[0]
    assert text.count("The controller owns this fixed task lifecycle") == 1
    assert delivered(text) == ctx
    record["content"] = "different"
    assert "The controller owns this fixed task lifecycle" in PromptCompiler().compile(stage, ctx)[0]


@pytest.mark.parametrize("extra,visual", [
    ({}, True), ({"specification": {"frontend": True}}, True), ({"specification": {"frontend": False}}, False),
    ({"specification": {"frontend": False}, "preview_contracts": {"routes": ["/"]}}, True),
    ({"specification": {"frontend": False}, "ui_design": {"brief": "Retain the UI"}}, True),
])
def test_review_preserves_uncertain_and_explicit_ui_obligations(extra, visual):
    ctx = {"review_kind": "implementation", **extra}
    text = PromptCompiler().compile("review", ctx)[0]
    assert (VISUAL_FOCUS in text) == visual
    assert "Multiple replace changes" not in text
    assert "Missing required evidence prevents approval" in text
    assert "do not add unrequested features" in text
    assert "evidence_assessment.check_production" not in text
    assert delivered(text) == ctx


@pytest.mark.parametrize("edit", [True, False])
def test_clarification_keeps_one_complete_instruction_and_preserves_local_edits(edit):
    ctx = {intake_edits.BASE: {"prior": "draft"}} if edit else {}
    contracts = {"intake_evidence": intake_contract.VERSION}
    if edit:
        contracts[intake_edits.KEY] = digest(ctx[intake_edits.BASE])
    spec = SimpleNamespace(stage="clarify", purpose="specification", protocol="workspace-files-v1",
                           allowed_paths=["docs/requirements/r.md"], generated_paths=[], contracts=contracts)
    ctx = author_context(spec, ctx)
    text = PromptCompiler().compile_author("clarify", spec.purpose, ctx, "gemini-fixture")[0]
    assert text.count(intake_contract.AUTHOR) == 1
    assert delivered(text) == ctx
    assert (intake_edits.INSTRUCTIONS in text) == edit


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.3-astra"])
def test_future_tests_are_preserved_for_planning_by_both_intake_roles(model):
    from manual_prompt_comparison import REQUEST, SOURCE

    ctx = {"raw_requirements": REQUEST, "project": {"files": [{"path": "calc.py", "content": SOURCE}]},
           "workspace_authoring": {"contracts": {"intake_evidence": intake_contract.VERSION}}}
    compiler = PromptCompiler()
    author, _ = compiler.compile_author("clarify", "specification", ctx, model)
    review, _ = compiler.compile("coverage_review", {"raw_requirements": REQUEST}, model)
    for prompt in (author, review):
        assert prompt.count(COVERAGE_VERIFICATION) == 1
        assert "Test discovery must already collect" in prompt and "verification=[]" in prompt
        assert "Satisfied coverage still needs executable evidence" in prompt
        assert delivered(prompt)["raw_requirements"] == REQUEST


def test_response_hints_follow_actual_positions_including_empty_verdict_supplements():
    for guide in ({}, {"submitted_rows": {"a1": "AC-1"}}, {"reviewed_requirements": {"r1": "R1"}}):
        assert "open_concern" not in response_instructions(guide)
        assert "witnesses" not in response_instructions(guide)
    assert "open_concern" in response_instructions({"criteria": {}})
    assert "open_concern" in response_instructions(None, prototype=True)
    assert "proof" not in response_instructions(None, prototype=True)


def test_author_style_preserves_explicit_selection_and_permission_boundaries():
    compiler = PromptCompiler()
    ctx = {"specification": {"frontend": False}, "workspace_authoring": {"contracts": {}}}
    for model, override, expected in (("gpt-6.3-astra", "auto", "openai"), ("", "auto", "generic"),
                                      ("gpt-6.2-sol", "gemini", "gemini")):
        writer, family = compiler.compile_author("implement", "task_repair", ctx, model, override)
        assert family == expected and delivered(writer) == ctx
        assert "other than denials" in writer and "Stop a denied operation" in writer
        assert "recovery_request" in writer and "preserve" in writer.lower()
        assert "Only the controller authorizes formal" in writer
    plan, _ = compiler.compile_author("plan", "initial_plan", ctx)
    assert "expect_motion" not in plan
    docs, _ = compiler.compile_author("readme", "documentation", ctx)
    assert "fresh clone" in docs and "users and maintainers" in docs


def test_plan_completion_has_no_unwritable_legacy_fields():
    from auto_agents_2.plan_review_completion import PlanReviewPart

    basis = make_basis("plan", {}, original="Keep the API", specification={})
    ctx = {"review_kind": "plan", "controller_review_basis": basis,
           "plan_review_completion": {"pending_criterion_ids": []}}
    fields = frozen_fields(PlanReviewPart, ctx, 1)
    rendered, _ = PromptCompiler().compile("review", {**ctx, "controller_answer_positions": fields.guide})
    assert fields.guide["criteria"] == {}
    assert "criteria={}" in rendered and "criteria=[]" not in rendered
    assert "A retained blocking finding prevents approval" in rendered
    assert "criteria=[]" in PromptCompiler().compile("review", ctx)[0]


def test_only_controlled_coverage_uses_quotation_lines_and_preserves_source_text():
    raw = "Preserve the exact original basis and candidate hashes."
    basis = make_basis("coverage_review", {}, original=raw, specification={})
    ctx = {"raw_requirements": raw, "controller_review_basis": basis}
    for version in (1, 2):
        fields = frozen_fields(review_schema(ReviewResult), ctx, version)
        text, _ = PromptCompiler().compile("coverage_review", {**ctx, "controller_answer_positions": fields.guide})
        assert ("Select source_lines" in text) == (version == 2)
        assert ("nonempty method_quote" in text) == (version == 1)
        assert delivered(text)["raw_requirements"] == raw


def test_legacy_protection_with_new_design_still_reviews_unapplied_proposal():
    ctx = {"review_kind": "test_changes", "design": {"output_protocol": "workspace-files-v1"}}
    text = PromptCompiler().compile("review", ctx)[0]
    assert "PRE-APPLICATION" in text and "BEFORE application" in text
    assert "Multiple replace changes" in PromptCompiler().compile("implement", {})[0]
