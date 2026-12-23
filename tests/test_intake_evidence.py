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
@pytest.mark.parametrize("reselect", [False, True])
async def test_managed_supplement_resumes_without_new_calls(product, monkeypatch, progress, reselect):  # noqa: F811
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
        for replay in range(2):
            if replay and reselect:
                from auto_agents_2.util import write_json

                cfg = engine.config.load()
                cfg.efforts["recovery_diagnosis"] = "balanced"
                cfg.providers[alias].extra_args = ["-m", "new-diagnosis-model"]
                write_json(engine.config.path, cfg.model_dump(mode="json"))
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


def relink_fixture():
    """A new counterexample for the same submitted obligation and scheduled row."""
    from copy import deepcopy

    basis = fixture_basis(revision=True)
    draft = {"requirements": [dict(id="R", description="Form", acceptance=["Version binding"])],
             "acceptance_schedule": [{k: v for k, v in basis["intake_evidence"]["targets"]["r1"].items()
                                      if k not in {"criterion", "state", "previous_reason"}}]}
    schema = review_schema(ReviewResult, revision=True, intake=True)
    prior = authority_review({"controller_review_basis": basis}, approved=False).model_dump()
    first = prior["authority"]["findings"][0]
    first.update(criterion_id="answer:form", source_quote="Edits invalidate confirmation", obligations=[
        dict(target="r1", trigger="u3", expected="u3", gap="Grant validity", counterexample="Edited form",
             verification="Verify grant is invalidated")])
    for row in prior["authority"]["coverage"]:
        row["status"] = "violated" if row["criterion_id"] == "answer:form" else "satisfied"
    validate_review(prior, basis)
    previous = {"basis": basis, "review_hash": digest(prior), "review": prior, "owned_candidate": draft}
    current = evidence.extend_basis(basis, draft, previous)
    original = deepcopy(prior)
    original["authority"]["basis_hash"] = current["hash"]
    original["authority"]["findings"][0]["obligations"] = []
    original["findings"][0].update(evidence="Edits invalidate confirmation", resolution="Check late submission")
    recheck = current["criteria"][-1]["id"]
    original["authority"]["coverage"].append({"criterion_id": recheck, "status": "unverified", "reason": "Gap"})
    original["findings"].append(dict(severity="blocking", location="form", description="Unchecked edit",
        evidence="Dispatch only", resolution="Try old grant after changing form"))
    original["authority"]["findings"].append(dict(finding_index=1, criterion_id=recheck, kind="source_dispute",
        method_source=current["intake_evidence"]["targets"]["r1"]["criterion"], method_quote="Check submission",
        owner="clarify", source_quote="", observation_refs=["candidate"], rationale="Old grant works",
        obligations=[]))
    return schema, current, {"response": schema.model_validate(original).model_dump()}, previous


def test_local_relink_preserves_every_finding_and_only_fills_omissions():
    from auto_agents_2.intake_relink import recover
    schema, basis, retained, previous = relink_fixture()
    original = digest(retained)
    with pytest.raises(InvalidAuthorityReview) as exc:
        validate_review(retained["response"], basis)
    assert exc.value.details["code"] == "missing_intake_obligations"
    result = recover(schema, basis, retained, previous)
    assert not result.approved and result == recover(schema, basis, retained, previous)
    validate_review(result, basis)
    restored = result.model_dump()
    for proof in restored["authority"]["findings"]:
        link, = proof["obligations"]
        assert (link["target"], link["trigger"], link["expected"]) == ("r1", "u3", "u3")
        assert link["verification"] == restored["findings"][proof["finding_index"]]["resolution"]
        assert link["counterexample"] == proof["rationale"]
        proof["obligations"] = []
    assert restored == retained["response"] and digest(retained) == original


@pytest.mark.parametrize("damage", ["disjoint_quote", "missing_recheck", "approval", "duplicate_row",
                                     "invalid_method", "partial_coverage", "parent", "invalid_selection",
                                     "changed_unit", "extra_link", "mixed_source"])
def test_local_relink_refuses_ambiguous_or_changed_evidence(damage):
    from auto_agents_2.intake_relink import recover
    schema, basis, retained, previous = relink_fixture()
    raw = retained["response"]
    policy = basis["intake_evidence"]
    proofs = raw["authority"]["findings"]
    if damage == "disjoint_quote":
        raw["findings"][0]["evidence"] = "Something unrelated"
    elif damage == "missing_recheck":
        proofs[1]["criterion_id"] = "stage:coverage_review"
    elif damage == "approval":
        raw["approved"] = True
    elif damage == "duplicate_row":
        policy["targets"]["r2"] = policy["targets"]["r1"]
    elif damage == "invalid_method":
        proofs[1]["method_quote"] = "different method"
    elif damage == "partial_coverage":
        raw["authority"]["coverage"].pop()
    elif damage == "parent":
        previous["review"]["summary"] = "changed parent"
    elif damage == "invalid_selection":
        retained["invalid_selections"] = {"answer:form": ["bad source"]}
    elif damage == "changed_unit":
        policy["units"]["u3"]["text"] = "different clause"
    elif damage == "extra_link":
        proofs[1]["obligations"] = previous["review"]["authority"]["findings"][0]["obligations"]
    elif damage == "mixed_source":
        proofs[0]["source_quote"] = raw["findings"][0]["evidence"] = (
            "Valid confirmation starts work。Edits invalidate confirmation")
    raw["authority"]["basis_hash"] = basis["hash"] = digest({k: v for k, v in basis.items() if k != "hash"})
    assert recover(schema, basis, retained, previous) is None


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_relink_managed_review_recovers_without_child_and_replays(product, monkeypatch):  # noqa: F811
    from pathlib import Path

    from auto_agents_2.display import ProgressDisplay
    from auto_agents_2.proposal_recovery import ProposalRecovery
    from auto_agents_2.provider_failure import ProviderFailureFacts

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
        def prepare():
            return engine._prepare_invocation_context("coverage_review", raw, ReviewResult, work, run, operation, access)

        context, schema = prepare()
        review = authority_review(context, approved=False).model_dump()
        review["authority"]["findings"][0]["obligations"] = [dict(target="r1", trigger="u1", expected="u1",
            gap="Only example", counterexample="Returns constant", verification="Compare inputs")]
        prior = schema.model_validate(review)
        engine.authority.record(run, prior, context, "prior-review")
        previous = engine.authority.receipt(run, prior.model_dump())
        monkeypatch.setattr(evidence, "previous_receipt", lambda *_: previous)
        context, schema = prepare()
        basis = context["controller_review_basis"]
        review = authority_review(context, approved=False).model_dump()
        review["findings"][0]["evidence"] = basis["intake_evidence"]["units"]["u1"]["text"]
        review["findings"].append(dict(severity="blocking", location="runtime", description="Missing comparison",
            evidence="Only one run", resolution="Check a second input"))
        recheck, = [c["id"] for c in basis["criteria"] if "previous_finding" in c]
        next(c for c in review["authority"]["coverage"] if c["criterion_id"] == recheck)["status"] = "unverified"
        review["authority"]["findings"].append(dict(finding_index=1, criterion_id=recheck, kind="source_dispute",
            method_source="candidate", method_quote="Check runtime behavior", owner="clarify", source_quote="",
            observation_refs=["candidate"], rationale="Constant response passes"))
        record = ProviderFailureFacts.record

        def diagnostic(self, **kwargs):
            for n in (2, 3, 4, 5, 1):
                self.event({"type": "error", "message": f"Reconnecting... {n}/5 (workspace routing discovery failed)"})
            for _ in range(6):
                self.stream("stderr", b"ERROR EXAMPLE timed out\n")
            fact = record(self, **kwargs)
            for err in fact["errors"]:
                del err["workspace_routing_retry"]
            return {k: v for k, v in fact.items() if not k.startswith("stderr_lines")}

        monkeypatch.setattr(ProviderFailureFacts, "record", diagnostic)
        fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(review), case="binding")

        async def invoke():
            return await ProposalRecovery(engine).invoke("coverage_review", context, schema, work, run,
                                                         operation, fresh=True, workspace_access=access)

        save = review_completion.Session.save

        def interrupted(session, before, after):
            save(session, before, after)
            assert after["local_relink"] and after["unresolved_diagnostic"]
            raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(review_completion.Session, "save", interrupted)
            with pytest.raises(InterruptedError):
                await invoke()
        result = await invoke()
        assert result == await invoke() and not result.approved
        assert [f.model_dump() for f in result.findings] == review["findings"]
        assert all(len(p.obligations) == 1 for p in result.authority.findings)
        event, = [e for e in store.events(run) if e["kind"] == "review.completion"]
        assert event["data"]["linked_findings"] == 2
        display = ProgressDisplay(None, False)
        messages = []
        display.message = messages.append
        display.event(event)
        assert "补齐 2 条" in messages[0] and "保留原退回结论" in messages[0]
        correction, _ = engine.authority.source_correction_request(run, result.model_dump())
        assert correction["owner"] == "clarify"
        assert sum(e["kind"] == "agent.started" for e in store.events(run)) == 1
        assert store.get(run, "provider-result/" + operation) is None
        store.checkpoint(run, "authority/reviews/" + previous["review_hash"], {})
        with pytest.raises(StateConflict):
            await invoke()
