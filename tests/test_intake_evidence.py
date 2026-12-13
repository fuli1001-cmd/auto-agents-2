"""Coverage evidence belongs to the reviewed draft, including on a retry."""

import json

import pytest
from authority_review_fixtures import authority_review
from test_candidate_workspace import sealed
from test_ordinary_dispatch import fixture_runtime
from test_ordinary_provider_ticket import make_spec, product, source  # noqa: F401, F811

from auto_agents_2 import intake_evidence as evidence
from auto_agents_2 import intake_repair, ordinary_managed_launch, repair_history, review_completion
from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
from auto_agents_2.contract_reentry import catalogue
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.ordinary_provider_ticket import coverage_source
from auto_agents_2.review_authority import InvalidAuthorityReview, make_basis, review_schema, validate_review
from auto_agents_2.util import digest


def fixture_basis(*, revision=False):
    clause = dict(key="confirm", requirement_id="R", acceptance_index=0, behavior="Check submission",
                  source_ref="answer:form", quote="Valid confirmation starts work", due="verify",
                  evidence="execution", owner="checks")
    draft = dict(requirements=[dict(id="R", description="Form", acceptance=["Version binding"])],
                 acceptance_schedule=[clause])
    entries = catalogue("clarify", draft)
    changes = (dict(owner="clarify", binding="bound", previous={}, old={}, new=entries, changed=[],
                    added=list(entries)) if revision else None)
    answers = [dict(id="form", prompt="Form?", artifact_hash="a",
                    answer="Valid confirmation starts work。Edits invalidate confirmation。")]
    basis = make_basis("coverage_review", {"assessment": draft}, original="No duration questions.",
                       specification={}, revision=changes, submitted_answers=answers)
    cid = next(key for key, entry in entries.items() if entry["field"] == "acceptance_clause")
    previous = {"basis": basis, "owned_candidate": draft, "review_hash": "parent",
                "review": {"authority": {"coverage": [{"criterion_id": "revision:new:" + cid,
                                                         "status": "satisfied", "reason": "Checks dispatch"}]}}}
    return evidence.extend_basis(basis, draft, previous)


def test_unchanged_coverage_reversal_requires_bound_counterexample():
    basis = fixture_basis()
    policy = basis["intake_evidence"]
    assert policy["targets"]["r1"]["state"] == "satisfied"
    proof = dict(finding_index=0, criterion_id="answer:form", kind="defect", owner="clarify",
                 observation_refs=["assessment"], source_quote="Edits invalidate confirmation",
                 rationale="Checks stop too late", method_source="", method_quote="")
    raw = {"approved": False, "summary": "Gap", "findings": [dict(severity="major", location="form",
           description="Stale confirmation", evidence="Only dispatch checked", resolution="Check authorization")],
           "authority": dict(basis_hash=basis["hash"], candidate_hash=basis["candidate_hash"],
                             choices_complete=True, requirements_preserved=True, explanation="Check before dispatch",
                             findings=[proof], coverage=[dict(criterion_id=c["id"], reason="review",
                                 status="violated" if c["id"]=="answer:form" else "satisfied")
                                 for c in basis["criteria"]])}
    with pytest.raises(InvalidAuthorityReview):
        validate_review(raw, basis)
    link = dict(target="r1", trigger="u3", expected="u3", gap="Only dispatch checked",
                counterexample="Edit title and authorize old version without dispatch", verification="Check events")
    proof["obligations"] = [link]
    validate_review(raw, basis)
    for key, bad in (("target", "r2"), ("expected", "u1"), ("trigger", "unknown"), ("counterexample", "")):
        proof["obligations"] = [{**link, key: bad}]
        with pytest.raises(InvalidAuthorityReview):
            validate_review(raw, basis)
    assert "obligations" not in review_schema(ReviewResult).model_json_schema()["$defs"]["FindingAuthority"]["properties"]


@pytest.mark.parametrize("case", ["same", "different_source", "explicit_mismatch", "missing", "ambiguous", "owner"])
def test_revision_dispute_can_cite_one_exact_shared_source(case):
    from auto_agents_2.authority_completion import _items

    basis = fixture_basis(revision=True)
    cid = basis["intake_evidence"]["targets"]["r1"]["criterion"]
    raw = authority_review({"controller_review_basis": basis}, approved=False).model_dump()
    proof, = raw["authority"]["findings"]
    proof.update(criterion_id=cid, kind="source_dispute", method_source=cid, source_quote="",
                 method_quote="Check submission", obligations=[dict(target="r1", trigger="u3", expected="u3",
                     gap="Dispatch only", counterexample="Stale grant", verification="Count grants")])
    for row in raw["authority"]["coverage"]:
        row["status"] = "unverified" if row["criterion_id"] == cid else "satisfied"
    if case == "different_source":
        proof["method_source"] = "candidate"
    elif case == "explicit_mismatch":
        proof["source_quote"] = "Unknown requirement"
    elif case == "missing":
        proof["method_quote"] = ""
    elif case == "ambiguous":
        proof["method_quote"] = "on"
    elif case == "owner":
        proof["owner"] = "design"
    original = digest(raw)
    model = review_schema(ReviewResult, revision=True, intake=True)
    items = _items(model.model_validate(raw), basis, basis["response_contract"]["criterion_ids"])
    if case == "same":
        assert cid in items
        assert validate_review(raw, basis).findings[0].method_quote == "Check submission"
        assert not raw["approved"] and digest(raw) == original
    else:
        assert cid not in items
        with pytest.raises(InvalidAuthorityReview):
            validate_review(raw, basis)


def test_trial_identity_ignores_renames_rewording_and_order():
    policy = fixture_basis()["intake_evidence"]
    valid = evidence.Obligation(target="r1", trigger="u2", expected="u2", gap="missing", counterexample="example",
                                verification="verify")
    stale = valid.model_copy(update={"trigger": "u3", "expected": "u3"})
    assert intake_repair._identity(policy, valid) != intake_repair._identity(policy, stale)
    old = intake_repair._trial(policy, stale, "change_verification", "execution", "check invalidation")
    policy["targets"]["r1"]["key"] = "renamed"
    policy["units"]["u3"]["line"] = 30
    stale = stale.model_copy(update={"gap": "reworded"})
    assert intake_repair._trial(policy, stale, "change_verification", "execution", "rewrite")["trial"] == old["trial"]


def test_method_change_requires_new_path_and_keeps_all_bound_conditions():
    basis = fixture_basis()
    link = evidence.Obligation(target="r1", trigger="u3", expected="u3", gap="Missing assertion",
                               counterexample="Stale authorization", verification="Check events")
    previous = intake_repair._trial(basis["intake_evidence"], link, "change_verification",
                                   "execution", "Check stale dispatch")
    issue = dict(fixed=[link.model_dump()], proof=dict(
        finding_index=0, criterion_id="answer:form", kind="defect", owner="clarify",
        observation_refs=["candidate"], source_quote="Edits invalidate confirmation", rationale="gap"))
    correction = intake_repair.Correction(slot="f1", classification="repeated_failure", obligations=[link],
        strategy="change_verification", verification_path="event_trace", cause="Wrong signal",
        next_method="Count authorization before dispatch", difference="Previously only final output was checked")
    history = {previous["obligation"]: [previous]}
    assert isinstance(intake_repair._check_correction(correction, issue, basis, history), list)
    for invalid in ({"verification_path": "execution"}, {"next_method": "CHECK  STALE DISPATCH"},
                    {"classification": "new_obligation"}, {"difference": ""},
                    {"obligations": [link.model_copy(update={"trigger": "u2"})]}):
        assert isinstance(intake_repair._check_correction(correction.model_copy(update=invalid),
                                                           issue, basis, history), str)


async def test_merged_finding_keeps_new_sibling_out_of_method_retry(tmp_path, monkeypatch):
    from test_candidate_intake import setup

    engine, run, *_ = setup(tmp_path)
    basis = fixture_basis()
    basis["intake_evidence"]["parent_review"] = None
    valid = evidence.Obligation(target="r1", trigger="u2", expected="u2", gap="Check start",
                                counterexample="No start", verification="Check once")
    stale = valid.model_copy(update={"trigger": "u3", "expected": "u3"})
    old = intake_repair._trial(basis["intake_evidence"], valid, "change_verification", "execution", "Old check")
    engine.store.checkpoint(run, intake_repair.LEDGER, {old["obligation"]: [old]})
    review = {"approved": False, "findings": [{"resolution": "Check version"}], "authority": {
        "findings": [{"finding_index": 0, "kind": "defect", "obligations": [valid.model_dump(), stale.model_dump()]}]}}
    pending = dict(review=review, phase="review_rejected", authority_sources=engine.authority.identity(run), metadata={})
    receipt = dict(basis=basis, owned_candidate={}, review_hash=digest(review))
    monkeypatch.setattr(engine.authority, "receipt", lambda *_: receipt)

    async def supplement(engine, run, pending, basis, gaps, guards, history):
        assert gaps["f1"]["fixed"] == [valid.model_dump()]
        assert gaps["f1"]["retained"] == [stale.model_dump()]
        corrected = intake_repair._trial(basis["intake_evidence"], valid, "change_verification",
                                         "event_trace", "Check timestamp")
        return {"f1": {"trials": [corrected]}}

    monkeypatch.setattr(intake_repair, "_complete", supplement)
    result, updates = await intake_repair.prepare(engine, run, pending, {})
    assert len(result["items"]["f1"]["trials"]) == 2
    assert sorted(map(len, updates[intake_repair.LEDGER].values())) == [1, 2]


def test_legacy_answer_lines_need_matching_slot_and_verified_correction(tmp_path, monkeypatch):
    from test_candidate_intake import setup

    engine, run, *_ = setup(tmp_path)
    source_id = "answer:form"
    first = "Confirming the current version starts work."
    second = "Editing invalidates the version."
    receipts = {}
    monkeypatch.setattr(engine.authority, "receipt", lambda rid, review: receipts[digest(review)])

    def draft(number, quote, behavior, *, approved=True, index=0):
        seal = {"hash": str(number)}
        edited = dict(key="edit", requirement_id="R", acceptance_index=index, source_ref=source_id,
                      quote=quote, behavior="Check edit")
        confirm = dict(key="confirm", requirement_id="R", acceptance_index=0, source_ref="input",
                       quote="Check permissions", behavior=behavior)
        metadata = dict(document_refs=[{"seal": seal}], acceptance_schedule=[edited, confirm])
        proof = dict(finding_index=0, criterion_id=source_id, owner="clarify", kind="defect", source_quote=quote)
        revision = "revision:new:" + next(k for k, v in catalogue("clarify", metadata).items() if v["value"] == confirm)
        review = dict(approved=False, summary=str(number), findings=[dict(location="confirm", evidence=quote)],
                      authority=dict(findings=[proof], coverage=[dict(criterion_id=revision,
                          status="satisfied" if approved else "unverified")]))
        basis = dict(scope="coverage_review", sources={
            source_id: dict(kind="submitted_answer", text=first + "\n" + second),
            revision: dict(value=confirm)})
        key = digest(review)
        receipts[key] = dict(review_hash=key, owned_candidate=metadata, basis=basis)
        return dict(candidate=dict(id=str(number), seal=seal), metadata=metadata, review=review)

    original = draft(1, first, "Check dispatch")
    engine.store.checkpoint(run, "candidate/clarify-history/" + digest(original), original)

    def changes(quote, behavior="Check authorization", **kwargs):
        candidate = draft(2, quote, behavior, **kwargs)
        candidate["parent"] = original["candidate"]
        return repair_history._changed_obligations(engine, run, candidate, {})

    assert len(changes(second)) == 1
    assert not changes(first)
    assert not changes(second, "Check dispatch")
    assert not changes(second, approved=False)
    assert not changes(second, index=1)
    assert not changes(second[:-1])


def test_prior_blockers_are_reviewed_again_without_carrying_an_approval():
    basis = fixture_basis()
    draft = dict(requirements=[], acceptance_schedule=[])
    previous = dict(basis=basis, owned_candidate=draft, review_hash="prior",
                    review=dict(authority={"coverage": []}, findings=[
                        {"severity": "blocking", "description": "Check stale confirmation"},
                        {"severity": "minor", "description": "Style"}]))
    current = evidence.extend_basis(basis, draft, previous)
    assert len(current["criteria"]) == len(basis["criteria"]) + 1
    last = current["criteria"][-1]
    assert last["previous_finding"] == previous["review"]["findings"][0]
    assert current["response_contract"]["criterion_ids"][-1] == last["id"]


async def test_legacy_completion_requests_only_unresolved_and_honors_racing_answer(tmp_path, monkeypatch):
    from test_candidate_intake import setup

    engine, run, *_ = setup(tmp_path)
    store = engine.store
    review = {"approved": False, "summary": "Incomplete assertions"}
    parent = {"id": "parent"}
    candidate = {"id": "draft", "seal": {"hash": "sealed"}}
    pending = dict(phase="review_rejected", review=review, candidate=candidate, parent=parent,
                   metadata={"requirements": [{"id": "R"}]}, authority_sources=engine.authority.identity(run),
                   spec={"contracts": {"acceptance_schedule": repair_history.VERSION}})
    previous = {"topic": {"candidate": parent, "observations": [
        {"id": "old", "subject": "prior observation", "lineage": "first"}]}}
    observed = {"topic": [{"id": name, "subject": "current " + name} for name in ("one", "two")]}
    comparison = {"previous": previous, "current": observed}
    store.checkpoints(run, {"candidate/clarify": pending, "repair/intake/topic": previous["topic"]})
    key = repair_history.intake_question_key(pending, review)
    question = store.request(run, key, "Existing question", digest([key, observed, previous]))
    operation = "repair/diagnosis/" + digest([repair_history.INTAKE_METHOD_PROTOCOL, digest(candidate), comparison])
    result = repair_history.MethodAssessment(comparison_hash=digest(comparison), action="clarify",
        prerequisite="in_scope", comparisons=[repair_history.MethodComparison(
            current_id=name, previous_id="old", relationship="shared_cause", cause="Missing check",
            location="form", previous_method="Check display", next_method="Check events",
            original_case="valid", sibling_case="expired", counterexample="stale", expected="rejected",
            strategy="change_verification", previous_strategy="change_source", previous_target="form",
            target="form", current_fact="current one", previous_fact="prior observation", change_supported=True)
            for name in ("one", "two")])
    receipt = {"result": result.model_dump(), "candidate_seal": candidate["seal"],
               "artifact": engine.artifacts.put(result.model_dump())}
    store.checkpoint(run, "invocation/" + operation, receipt)
    monkeypatch.setattr(repair_history, "observations", lambda *args: observed)
    monkeypatch.setattr(repair_history, "_changed_obligations", lambda *args: {})
    monkeypatch.setattr(repair_history, "_intake_review_rows", lambda *args: {
        key: ("topic", set()) for key in ("one", "two")})
    monkeypatch.setattr(repair_history, "method_targets", lambda *args: {"topic": {"form": "target"}})

    async def diagnosis(engine, run, failure, obs, prior, permit, actions, guards, changed):
        guards["invocation/" + operation] = receipt
        repair_history.validate(result, {**comparison, "comparison_hash": digest(comparison),
            "allowed_actions": actions, "method_targets": {"topic": {"form": "target"}}})

    async def supplement(engine, rid, pending, guards, *, unresolved):
        assert list(unresolved) == ["two"]
        store.answer(question["id"], "A concurrent product answer")
        return {"version": evidence.VERSION}, {}

    monkeypatch.setattr(repair_history, "diagnose", diagnosis)
    monkeypatch.setattr(intake_repair, "prepare", supplement)
    with pytest.raises(StateConflict, match="answer changed|回答|question changed"):
        await repair_history.resume_intake_feedback(engine, run, {})
    assert store.question(question["id"])["answer"] == "A concurrent product answer"
    assert store.get(run, "repair/intake/topic") == previous["topic"]
    assert store.get(run, "invocation/" + operation) == receipt


@pytest.mark.parametrize("unresolved", [False, True])
async def test_real_review_slots_bind_handoff_and_protect_replay(product, monkeypatch, unresolved):  # noqa: F811
    from pathlib import Path

    engine, fixture, alias, kind, _ = product
    store, run = engine.store, fixture.run
    candidates = engine.authoring.candidates
    spec = make_spec(fixture)
    spec.contracts.update(intake_evidence=evidence.VERSION, acceptance_schedule=repair_history.VERSION)
    ref = sealed(candidates, candidates.create(spec, fixture.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    metadata = dict(requirements=[dict(id="R", description="README", acceptance=["Review actual behavior"])],
                    acceptance_schedule=[dict(key="runtime", requirement_id="R", acceptance_index=0,
                        behavior="Check runtime behavior", source_ref="input", quote="Fixture input",
                        due="verify", evidence="execution", owner="checks")])
    pending = dict(spec=spec.model_dump(), candidate=ref.model_dump(), metadata=metadata, phase="sealed",
                   authority_sources=engine.authority.identity(run))
    store.checkpoint(run, "candidate/clarify", pending)
    raw = {"assessment": metadata, "candidate_seal": ref.seal}
    operation = "coverage-review/0"
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    data = candidates.record(ref)
    work = Path(ref.source)
    with (ordinary_managed_launch.controller_lock(store.root), coverage_source(store, ref, operation),
          source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"])):
        context, schema = engine._prepare_invocation_context("coverage_review", raw, ReviewResult, work, run,
                                                              operation, access)
        review = authority_review(context, approved=False).model_dump()
        review["authority"]["findings"][0]["obligations"] = [
            dict(target="r1", trigger="u1", expected="u1", gap="Missing control",
                 counterexample="Return constant", verification="Compare two inputs")]
        if unresolved:
            from auto_agents_2.provider_failure import ProviderFailureFacts

            record = ProviderFailureFacts.record

            def uncertain(self, **kwargs):
                for i in range(5):
                    self.event({"type": "error", "message": f"EXAMPLE_UNVERIFIED_ERROR_{i}"})
                self.stream("stderr", b"EXAMPLE_UNVERIFIED_DIAGNOSTIC\n")
                return record(self, **kwargs)

            monkeypatch.setattr(ProviderFailureFacts, "record", uncertain)
            review["authority"]["findings"][0]["obligations"] = []
            fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(review), case="binding")
            for _ in range(2):
                reason = "验收.*5.*错误" if kind == "codex" else "验收.*标准错误"
                with pytest.raises(review_completion.ReviewCompletionStopped, match=reason) as stopped:
                    await engine._invoke("coverage_review", raw, ReviewResult, work, run, operation, fresh=True,
                                         workspace_access=access)
                assert "EXAMPLE_" not in str(stopped.value)
            assert not store.pending(run) and not store.get(run, "invocation/" + operation)
            assert store.get(run, "candidate/clarify") == pending
            assert sum(e["kind"] == "agent.started" for e in store.events(run)) == 1
            return
        fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(review), case="binding")
        result = await engine._invoke("coverage_review", raw, ReviewResult, work, run, operation, fresh=True,
                                      interactive_retry=False, workspace_access=access)
    assert isinstance(result, schema)
    pending.update(phase="review_rejected", review=result.model_dump())
    store.checkpoint(run, "candidate/clarify", pending)
    context = {}
    await repair_history.resume_intake_feedback(engine, run, context)
    assert context["repair_assessment"]["version"] == evidence.VERSION
    ledger = store.get(run, intake_repair.LEDGER)
    assert len(ledger) == 1
    await repair_history.resume_intake_feedback(engine, run, context)
    assert store.get(run, intake_repair.LEDGER) == ledger
    assert not store.pending(run)


@pytest.mark.parametrize("progress", [True, False])
async def test_managed_supplement_resumes_without_new_calls(product, monkeypatch, progress):  # noqa: F811
    engine, fixture, alias, kind, _ = product
    store, run = engine.store, fixture.run
    candidates = engine.authoring.candidates
    ref = sealed(candidates, candidates.create(make_spec(fixture), fixture.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    basis = fixture_basis()
    pending = {"candidate": ref.model_dump(), "review": {"summary": "fixture"},
               "authority_sources": engine.authority.identity(run)}
    store.checkpoint(run, "candidate/clarify", pending)
    proof = dict(finding_index=0, criterion_id="answer:form", kind="defect", owner="clarify",
                 source_quote="Edits invalidate confirmation", observation_refs=["assessment"], rationale="gap")
    links = [dict(target="r1", trigger="u3", expected="u3", gap="Only checks dispatch",
                  counterexample="Authorization without dispatch", verification="Check events")]
    gaps = {"f2": {"proof": proof, "fixed": links}}
    response = dict(prerequisite="in_scope", user_question="", corrections={"d1": dict(
        classification="earlier_omission", obligations=links, strategy="change_verification",
        verification_path="event_trace", cause="Incomplete", next_method="Check events",
        difference="Observe authorization") if progress else None})
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(response), case="binding")
    with ordinary_managed_launch.controller_lock(store.root):
        for _ in range(2):
            guards = {"candidate/clarify": pending}
            call = intake_repair._complete(engine, run, pending, basis, gaps, guards, {})
            if progress:
                assert (await call)["f2"]["trials"][0]["path"] == "event_trace"
            else:
                with pytest.raises(review_completion.ReviewCompletionStopped, match="连续两轮"):
                    await call
    assert not store.pending(run)
    assert sum(e["kind"] == "agent.started" for e in store.events(run)) == (1 if progress else 2)
    with pytest.raises(StateConflict):
        await intake_repair._complete(engine, run, pending, basis, {"f3": gaps["f2"]},
                                      {"candidate/clarify": pending}, {})
