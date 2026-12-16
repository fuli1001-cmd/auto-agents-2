"""A new clause-level strategy trial requires a distinct observed form input."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from browser_fixtures import PNG
from prototype_review_fixtures import prototype_verdict
from test_ui_comparison import block, rows

from auto_agents_2 import prototype_trials, repair_history
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.errors import RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.prompts import PromptCompiler
from auto_agents_2.prototype_review import PrototypeFinding, review_basis
from auto_agents_2.recovery import FailureRecord
from auto_agents_2.recovery_notices import repair_notes
from auto_agents_2.store import Store
from auto_agents_2.ui_comparison import observed_reference
from auto_agents_2.util import digest
from auto_agents_2.workflow_authority import WorkflowAuthority

CLAUSE = {"requirement_id": "R1", "key": "edit", "acceptance_index": 0, "source_ref": "input",
          "quote": "Check the form", "behavior": "Edit", "owner": "prototype", "due": "prototype",
          "evidence": "interaction"}
CID = "clause:" + digest(["R1", "edit"])
TOPIC = digest(["gates", "prototype", "prototype", CID])
TARGET = "criterion/" + CID
OWNER = "recovery/permits/" + digest("original")


def rejected(engine, run, name, value, *, both=True, extra=None, refs=None, summary=None, expected="Ready",
             evidence="Inspect the form", coverage=None, page=None, location="index.html"):
    spec = {"requirements": [{"id": "R1", "description": "Check", "acceptance": ["Check the form"]}],
            "acceptance_schedule": [CLAUSE]}
    actions, declarations, views = [], [], []
    for label, content in [(name, value), (name + "-other", extra)]:
        if content is None:
            continue
        route = "/index.html?case=" + label
        sequence = [dict(route=route, action="fill", selector="#input-" + label, value=content),
                    dict(route=route, action="expect_text", selector="#result", value=expected)]
        actions.extend(sequence)
        views.extend(rows(route, sequence))
        declarations.append({"id": label, "route": route, "requirements": ["R1"],
                             "fixture": "Form", "fixture_actions": [len(actions) - 1]})
    text = block("aa2-ui-scenarios", declarations)
    document = {"document_refs": [engine.artifacts.put(text)], "browser_actions": actions}
    for view in views:
        view["image_artifact"] = engine.artifacts.put(PNG, "screenshot")
    identity = digest([digest(name), digest(actions)])
    source = {"status": "available", "raw_requirements": "Check the form"}
    basis = review_basis(source, spec, {"identity": identity}, views)
    issue = PrototypeFinding(criterion_id=CID, kind="defect", owner="prototype",
        requested_capability="none", severity="major", location=location, evidence=evidence,
        description="Field accepts a placeholder", resolution="Validate visible content",
        observation=refs or "image:0:0" + (" image:1:0" if both else "") + " checked the form",
        evidence_refs=["candidate", "browser"])
    findings = [issue]
    if summary:
        findings.append(issue.model_copy(update={"criterion_id": "stage:prototype", "observation": summary,
                                                  "evidence": "Check the stage"}))
    review = prototype_verdict({"prototype_review_basis": basis}, approved=False, findings=findings).model_dump()
    if coverage:
        next(row for row in review["coverage"] if row["criterion_id"] == CID)["rationale"] = coverage
    proof = {"basis": basis, "source": source, "source_identity": {}, "review": review}
    engine.store.checkpoint(run, "authority/prototype-reviews/" + digest(review), proof)
    candidate = {"id": name, "seal": digest(name)}
    if page is not None:
        raw = engine.artifacts.put(page, "candidate_file")
        source = str(engine.store.root / "candidates" / run / name / "source")
        seal = engine.artifacts.put({"version": 2, "origin": "author", "candidate": name, "source": source,
            "directory_identity": [1, 2], "root_mode": 493, "delta": [], "author_delta": [], "cleanup": {"status": "cleaned"},
            "entries": {"design/prototypes/index.html": {"kind": "file", "hash": raw["hash"], "object": raw}}},
            "source_seal")
        candidate = {"id": name, "source": source, "seal": seal}
        engine.store.checkpoint(run, "workspace-candidate/" + name, {"version": 1, "protocol": "workspace-files-v1",
            "ref": candidate, "spec": {"run": run}, "seals": [seal], "author_seal": seal, "cleanup": {"status": "cleaned"}})
        engine.config = SimpleNamespace(load=lambda: SimpleNamespace(sensitive_paths=[]))
        reader = WorkflowAuthority(engine)
        engine.authority.document_text = lambda ref: reader.document_text(ref) if "seal" in ref else engine.artifacts.read(ref)
    binding = {"candidate": candidate, "seal": candidate["seal"]}
    report = {"source_hash": digest(name), "candidate": candidate, "actions_hash": digest(actions),
              "execution_binding": digest(binding), "results": views, "error": "", "version": 14}
    return {"review": review, "fingerprint": digest(name), "authority_sources": {}, "phase": "sealed",
            "browser_version": 14, "browser_started": binding, "candidate": candidate, "document": document,
            "ui_reference": observed_reference(text, actions, views, ["R1"], identity), "visuals": views,
            "report": engine.artifacts.put(report, "prototype-browser")}


def case(tmp_path, value="new input", *, old_extra=None, old_refs=None, **kwargs):
    store = Store(tmp_path)
    run = store.admit("Fixture", {})["id"]
    artifacts = ArtifactStore(store.root, store=store)
    engine = SimpleNamespace(store=store, artifacts=artifacts,
                             authority=SimpleNamespace(document_text=artifacts.read, identity=lambda _: {}))
    old = rejected(engine, run, "old", "old input", extra=old_extra, refs=old_refs,
                   summary="image:0:0 image:1:0" if kwargs.get("summary") else None)
    current = rejected(engine, run, "renamed", value, **kwargs)
    pending = {"stage": "prototype", "generation": 1, "controller_owned": True,
               "repair_review": digest(current["review"])}
    failure = FailureRecord.create(kind="contract", component="controller", origin_id="gates",
                                  step="upstream", obligations=["form"], evidence={"pending": pending})
    observed = repair_history.observations(engine, run, failure, SimpleNamespace(action="prototype"))
    fact, = observed[TOPIC]
    prior = {TOPIC: {"observations": [{"id": "prior", "review": digest(old["review"]),
                                      "observation": "earlier case"}], "methods_tried": [
        {"permit": OWNER, "strategy": "change_rule", "target": TARGET, "method": "join lines"}]}}
    comparison = digest({"previous": prior, "current": observed})
    result = repair_history.MethodAssessment(comparison_hash=comparison, action="prototype", prerequisite="in_scope",
        comparisons=[dict(current_id=fact["id"], previous_id="prior", relationship="distinct_cause",
            cause="new invalid case", location=fact["location"], previous_method="join lines", next_method="check content",
            original_case="placeholder", sibling_case="new form", counterexample="real scene",
            expected="show a correction", strategy="change_rule", previous_strategy="change_rule",
            target=TARGET, previous_target=TARGET, change_supported=True, current_fact=fact["observation"],
            previous_fact="earlier case")])
    context = {"current": observed, "previous": prior, "comparison_hash": comparison,
               "allowed_actions": ["prototype"], "method_targets": {TOPIC: {TARGET: "form"}}}
    coarse, = repair_history.trial_keys(result, observed, prior)
    previous = {"stage": "prototype", "generation": 0, "repair_review": digest(old["review"])}
    method = {"comparisons": [{"target": TARGET, "strategy": "change_rule", "next_method": "join lines",
                               "current_id": digest([previous["repair_review"], 0]),
                               "current_fact": old["review"]["findings"][0]["observation"]}]}
    if kwargs.get("summary"):
        topic = digest(["gates", "prototype", "prototype", "stage:prototype"])
        target = "criterion/stage:prototype"
        stage, = observed[topic]
        prior[topic] = deepcopy(prior[TOPIC])
        prior[topic]["methods_tried"][0]["target"] = target
        context["method_targets"][topic] = {target: "stage"}
        result.comparisons.insert(0, result.comparisons[0].model_copy(update={
            "current_id": stage["id"], "current_fact": stage["observation"], "target": target, "previous_target": target}))
        context["comparison_hash"] = result.comparison_hash = digest({"previous": prior, "current": observed})
        method["comparisons"].append({"target": target, "strategy": "change_rule", "next_method": "join lines",
                                      "current_id": digest([previous["repair_review"], 1]),
                                      "current_fact": old["review"]["findings"][1]["observation"]})
    keys = repair_history.trial_keys(result, observed, prior)
    store.checkpoints(run, {"prototype/pending": current, "prototype_browser_report": current["report"],
        **dict.fromkeys(keys, OWNER), "repair/method/" + OWNER: method, OWNER: {
            "method_trial": {"version": 2, "keys": keys, "method": digest(method)}, "phase": "completed",
            "outcome": {"status": "gate_reset", "stage": "prototype"},
            "authority_failure": {"evidence": {"pending": previous}}},
        "recovery/gate-history/0": {"version": 1, "pending": {**previous, "permit": OWNER, "granted": True},
                                    "checkpoints": {"prototype/pending": old}}})
    return engine, run, failure, result, context, coarse


@pytest.mark.parametrize("value,both", [("old input", True), (" old   input ", True), ("new", False)])
def test_renamed_scenario_or_unverified_comparison_cannot_fund_another_attempt(tmp_path, value, both):
    engine, rid, failure, result, ctx, coarse = case(tmp_path, value, both=both)
    separate = prototype_trials.distinctions(engine, rid, failure, result, ctx["current"], ctx["previous"], {})
    assert not separate
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(result, ctx, separate=separate)
    assert engine.store.get(rid, coarse) == OWNER


def test_different_verified_input_preserves_the_old_permit_and_is_stable_across_rewording(tmp_path):
    engine, rid, failure, result, ctx, coarse = case(tmp_path)
    guards = {}
    observed, prior = ctx["current"], ctx["previous"]
    separate = prototype_trials.distinctions(engine, rid, failure, result, observed, prior, guards)
    repair_history.validate(result, ctx, separate=separate)
    trial, = repair_history.trial_keys(result, observed, prior, separate=separate)
    assert trial != coarse and guards[coarse] == OWNER
    notes = "\n".join(repair_notes(failure, observed, prior, result, guards))
    assert all(text in notes for text in ("Field accepts a placeholder", "join lines", "check content"))
    engine.store.checkpoint(rid, trial, "second")
    renamed = deepcopy(result)
    renamed.comparisons[0].next_method = "different words"
    again = prototype_trials.distinctions(engine, rid, failure, renamed, observed, prior, {})
    assert repair_history.trial_keys(renamed, observed, prior, separate=again) == [trial]
    assert engine.store.get(rid, trial) == "second" and engine.store.get(rid, coarse) == OWNER
    renamed.comparisons[0].next_method = "join lines"
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(renamed, ctx, separate=again)


def test_changed_scenario_evidence_is_not_a_new_method(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path)
    pending = engine.store.get(rid, "prototype/pending")
    pending["visuals"][1]["errors"] = ["incomplete"]
    engine.store.checkpoint(rid, "prototype/pending", pending)
    with pytest.raises(StateConflict):
        prototype_trials.distinctions(engine, rid, failure, result, ctx["current"], ctx["previous"], {})


def compare(engine, rid, failure, result, context):
    return prototype_trials.distinctions(engine, rid, failure, result, context["current"], context["previous"], {})


def test_reviewed_image_range_binds_both_cases_and_only_shared_stage_evidence(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path, extra="second edit",
        refs="image:0:0 至 image:3:0", summary="image:2:0 和 image:3:0")
    stage, clause = result.comparisons
    separate = compare(engine, rid, failure, result, ctx)
    repair_history.validate(result, ctx, separate=separate)
    assert len(separate[clause.current_id]) == 2 and len(separate[stage.current_id]) == 1
    assert not separate[stage.current_id] & separate[clause.current_id]
    result.comparisons.reverse()
    assert compare(engine, rid, failure, result, ctx) == separate


@pytest.mark.parametrize("refs", ["image:0:0 和 image:3:0", "image:3:0 至 image:0:0",
                                 "image:0:0 至 image:999999999:0", "image:0:0 至 image:3:1"])
def test_unpaired_or_invalid_image_endpoints_do_not_expand(tmp_path, refs):
    engine, rid, failure, result, ctx, _ = case(tmp_path, extra="second edit", refs=refs)
    assert not compare(engine, rid, failure, result, ctx)


def test_stage_summary_cannot_borrow_an_unrelated_clause_or_a_different_route(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path, extra="new input", summary="image:2:0 和 image:3:0")
    stage, clause = result.comparisons
    separate = compare(engine, rid, failure, result, ctx)
    assert clause.current_id in separate and stage.current_id not in separate
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(result, ctx, separate=separate)


def test_preexisting_control_is_not_a_trial_of_an_unrelated_defect(tmp_path):
    engine, rid, failure, result, ctx, coarse = case(tmp_path, old_extra="new input")
    separate = compare(engine, rid, failure, result, ctx)
    repair_history.validate(result, ctx, separate=separate)
    key, = repair_history.trial_keys(result, ctx["current"], ctx["previous"], separate=separate)
    assert key != coarse and engine.store.get(rid, coarse) == OWNER
    engine.store.checkpoint(rid, key, "spent")
    result.comparisons[0].next_method = "reword the new method"
    assert compare(engine, rid, failure, result, ctx) == separate
    assert engine.store.get(rid, key) == "spent"
    result.comparisons[0].relationship = "shared_cause"
    assert not compare(engine, rid, failure, result, ctx)


@pytest.mark.parametrize("old_refs", ["image:0:0 至 image:3:0", "image:0:0 至 image:2:0",
                                      "image:0:0", "no paired case"])
def test_unresolved_or_already_cited_old_input_remains_blocked(tmp_path, old_refs):
    engine, rid, failure, result, ctx, _ = case(tmp_path, old_extra="new input", old_refs=old_refs)
    assert not compare(engine, rid, failure, result, ctx)


def test_excerpt_cannot_hide_the_repeated_input_of_a_mixed_observation(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path, extra="old input",
        refs="image:0:0 至 image:1:0 和 image:2:0 至 image:3:0")
    assert not compare(engine, rid, failure, result, ctx)
    result.comparisons[0].current_fact = "image:0:0 至 image:1:0"
    assert not compare(engine, rid, failure, result, ctx)


def test_changed_assertion_cannot_repurpose_an_old_control(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path, old_extra="new input", expected="Different expectation")
    assert not compare(engine, rid, failure, result, ctx)


PAIR = "image:0:0 和 image:1:0"
SOURCE = {"refs": "The reported input was inferred from source.", "coverage": PAIR,
          "location": "design/prototypes/index.html:2–3，validate",
          "page": '<script>\nfunction validate() {\n  return "Ready";\n}\n</script>'}


def test_observation_evidence_and_sealed_source_resolve_the_same_trial(tmp_path):
    keys = []
    for i, fields in enumerate(({"refs": PAIR}, {"refs": "Source trace", "evidence": PAIR}, SOURCE)):
        engine, rid, failure, result, ctx, coarse = case(tmp_path / str(i), **fields)
        guards = {}
        separated = prototype_trials.distinctions(engine, rid, failure, result, ctx["current"], ctx["previous"], guards)
        repair_history.validate(result, ctx, separate=separated)
        trial, = repair_history.trial_keys(result, ctx["current"], ctx["previous"], separate=separated)
        assert trial != coarse
        if fields is SOURCE:
            assert guards["workspace-candidate/renamed"]["ref"] == engine.store.get(rid, "prototype/pending")["candidate"]
        keys.append(trial)
    assert len(set(keys)) == 1


def test_source_summary_shares_only_verified_clause_routes(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path, summary="Review the same source", **SOURCE)
    stage, clause = result.comparisons
    stage.location = "Inspect design/prototypes/index.html:2–3 in the sealed candidate"
    separate = compare(engine, rid, failure, result, ctx)
    assert set(separate) == {stage.current_id, clause.current_id}
    repair_history.validate(result, ctx, separate=separate)
    clause.location = "design/prototypes/index.html:2–30"
    assert not compare(engine, rid, failure, result, ctx)


@pytest.mark.parametrize("change", [
    {"coverage": "image:0:0"}, {"coverage": "no views"}, {"coverage": "image:0:0 至 image:5:0"},
    {"refs": "image:0:0"}, {"evidence": "image:1:0"}, {"evidence": "image:0:0 image:1:0 image:999:0"},
    {"location": "design/prototypes/other.html:2–3"}, {"location": "design/prototypes/index.html:1–2"},
    {"location": "design/prototypes/index.html:2–30"}, {"page": SOURCE["page"].replace("Ready", "Ready now")},
    {"extra": "unrelated edit", "coverage": "image:0:0 至 image:3:0"}, {"value": "old input"},
])
def test_coverage_cannot_bypass_a_missing_or_conflicting_binding(tmp_path, change):
    engine, rid, failure, result, ctx, _ = case(tmp_path, **{**SOURCE, **change})
    assert not compare(engine, rid, failure, result, ctx)
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(result, ctx)


def test_archived_source_requires_the_actual_candidate_seal(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path, **SOURCE)
    key = "workspace-candidate/renamed"
    engine.store.checkpoint(rid, key, {**engine.store.get(rid, key), "author_seal": {}})
    with pytest.raises(StateConflict):
        compare(engine, rid, failure, result, ctx)


def test_a_mixed_finding_cannot_hide_a_repeated_input_in_evidence(tmp_path):
    engine, rid, failure, result, ctx, _ = case(tmp_path, refs=PAIR, extra="old input", evidence="image:2:0 至 image:3:0")
    assert not compare(engine, rid, failure, result, ctx)


def test_repair_notes_pair_each_issue_and_disclose_any_omissions(tmp_path):
    _, _, failure, result, ctx, _ = case(tmp_path)
    fact = ctx["current"][TOPIC][0]
    previous = ctx["previous"][TOPIC]
    previous["method"] = {"comparisons": []}
    result.comparisons.clear()
    for i in range(10):
        identity = f"case-{i}"
        previous["method"]["comparisons"].append({"current_id": identity, "next_method": f"old-{i}"})
        result.comparisons.append(SimpleNamespace(current_id=identity, previous_id=identity,
            strategy="change_rule", target=TARGET, next_method=f"new-{i}"))
    rows = [{**fact, "id": f"case-{i}", "observation": f"issue-{i}"} for i in range(10)]
    shown = repair_notes(failure, {TOPIC: rows[:4]}, ctx["previous"], result, {})
    assert shown == [line for i in range(4) for line in (f"问题　issue-{i}", f"旧修法　old-{i}", f"拟用修法　new-{i}")]
    assert "另有 1 项" in repair_notes(failure, {TOPIC: rows}, ctx["previous"], result, {})[-1]


def test_prototype_review_distinguishes_executed_controls_from_source_only_examples():
    compiler = PromptCompiler()
    for detail in ({}, {"prototype_review_slots": {"version": 1}}, {"prototype_review_completion": {"round": 1}}):
        prompt, _ = compiler.compile("review", {"review_kind": "prototype", **detail})
        assert "exact desktop and mobile image IDs" in prompt
        assert "unexecuted counterexample inferred from source" in prompt
        assert "Use image IDs only in visual_assessment.image_refs" not in prompt
    other, _ = compiler.compile("review", {"review_kind": "implementation"})
    assert "exact desktop and mobile image IDs" not in other
    author, _ = compiler.compile("prototype", {})
    assert "preserve working cases and exercise the reported counterexamples" in author
