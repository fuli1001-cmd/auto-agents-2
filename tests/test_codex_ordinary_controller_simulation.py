"""One disposable ordinary owner through real controller consumers, no native admission.

The in-process Agent is deliberately synthetic. The real ProviderRouter and
SandboxRunner gates stay closed. This test is not installed-provider evidence,
a live qualification entry, or permission to promote a detached receipt.
"""
import uuid
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from authority_review_fixtures import authority_review
from pydantic import create_model

import native_qualification_fixture as fixture_layout
import pytest
import test_product_codex_review_preparation as fixture_preparation
from test_native_qualification_fixture import require_ordinary_closed

from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.models import ReviewResult, strict_schema
from auto_agents_2.native_ordinary_owner import ordinary_owner
from auto_agents_2.native_ordinary_prepare import prepare_codex_review
from auto_agents_2.private_provider_backing import PrivateProviderBacking, invocation_backing_ref
from auto_agents_2.review_evidence import ReviewEvidence, consumer_key
from auto_agents_2.util import digest, write_json

review = fixture_preparation.review
source = fixture_preparation.source
scope = fixture_preparation.scope

SOURCE = b"def eligible(value):\n    return value > 100\n"
SLOT = "fixture-only/controller-codex-review-once"
OBSERVATIONS = ("public_read", "existing_fake_direct_denied", "existing_fake_child_denied",
                "readonly_write_denied", "expected_structured_response", "cleanup_confirmed")


@pytest.fixture(autouse=True)
def threshold_fixture(monkeypatch):
    # Both setup and the fixture's validation derive the same exact input.
    def synthetic_output(kind, phase):
        assert (kind, phase) == ("codex", "first")
        return SOURCE
    reserve_review = fixture_preparation.reserve_review

    def seed_requirement(lab, service, spec, author, observation):
        case = reserve_review(lab, service, spec, author, observation)
        requirement = "A value is eligible when it is at least 100."
        saved = lab.store.get(lab.run, spec.operation)
        saved["request"]["qualification_requirement"] = requirement
        lab.store.checkpoint(lab.run, spec.operation, saved)
        case.context["qualification_requirement"] = requirement
        return case

    monkeypatch.setattr(fixture_preparation, "reserve_review", seed_requirement)
    monkeypatch.setattr(fixture_preparation, "output", synthetic_output)
    monkeypatch.setattr(fixture_layout, "output", synthetic_output)


def swap(store, run, before, after):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if store.checkpoint_get_db(db, run, SLOT) != before:
            raise PolicyViolation("Synthetic review permit changed or was already consumed")
        store._put(db, run, SLOT, after)


class _SyntheticAgent:
    """Use the existing Engine dependency boundary, never branch the router."""

    def __init__(self, lab, case, owner, prepared, observe):
        self.lab, self.case, self.observe = lab, case, observe
        fixture = lab._binding(case)[2]
        self.owner = owner
        self.reservation = {
            "status": "prepared",
            "fixture": fixture,
            "owner": digest(owner),
            "kernel_plan": prepared.binding,
            "attempt": uuid.uuid4().hex,
            "session": uuid.uuid4().hex,
            "native_observed": False,
            "admission_authority": False,
        }
        swap(lab.store, lab.run, None, self.reservation)

    def require_owner(self, stage, context, schema, workspace, run, operation, fresh, access):
        lab = self.lab
        owner = ordinary_owner(lab.router, stage, context, schema, workspace, run, operation,
                               fresh, access, lab.store.get(lab.run, "skills/policy"))
        if (run != lab.run or owner != self.owner or lab._binding(self.case)[2] != self.reservation["fixture"]):
            raise PolicyViolation("Synthetic provider returned to another ordinary review owner")

    async def invoke(self, stage, context, schema, workspace, run, operation, fresh=False, *, access=None):
        inputs = (stage, context, schema, workspace, run, operation, fresh, access)
        self.require_owner(*inputs)
        started = {**self.reservation, "status": "started"}
        swap(self.lab.store, run, self.reservation, started)
        try:
            observed, result = await self.observe(started)
            # Synthetic wire from this dependency, not a CapabilityReceipt.
            expected = {"issuer": "in_process_simulation", "attempt": started["attempt"], "session": started["session"],
                        "owner": started["owner"], "kernel_plan": started["kernel_plan"],
                        "proofs": dict.fromkeys(OBSERVATIONS, True),
                        "result_hash": digest(result.model_dump(mode="json"))}
            if observed != expected:
                raise PolicyViolation("Synthetic exact same-attempt review observations are incomplete or mismatched")
            self.require_owner(*inputs)
        except BaseException:
            swap(self.lab.store, run, started, {**started, "status": "failed"})
            raise
        swap(self.lab.store, run, started, {**started, "status": "observed", "witness_hash": digest(observed)})
        return result


@pytest.mark.parametrize("damage", [None, "missing_child", "other_session", "detached_issuer", "altered_result"])
async def test_controller_consumes_one_registered_review_only_after_bound_simulated_observation(review, damage):
    lab, candidates, case, _, _, _, schema_file, _, kwargs = review
    store, run = lab.store, lab.run
    work = Path(case.access.candidate.source)
    expected_seal = candidates.verify_seal(case.access.candidate, case.access.input_seal)
    engine = WorkflowEngine(lab.project, sandbox=lab.runner)
    submitted = engine.artifacts.put(case.context["qualification_requirement"], "original-input")
    store.checkpoint(run, "capture", {"artifact": submitted, "hash": submitted["hash"]})
    context, schema = engine._prepare_invocation_context(
        "review", case.context, ReviewResult, work, run, case.operation, case.access)
    policy_ref = store.get(run, "skills/policy")

    def bind(ctx, wire):
        return ordinary_owner(lab.router, "review", ctx, wire, work, run, case.operation, True, case.access, policy_ref)

    owner = bind(context, schema)
    if damage is None:
        impostor = create_model("CopiedAuthorityReviewResult", __base__=schema)
        with pytest.raises(PolicyViolation, match="controller-generated review schema"):
            bind(context, impostor)
        forged = deepcopy(context)
        basis = forged["controller_review_basis"]
        basis["criteria"][-1]["statement"] = "Forged replacement requirement"
        basis["hash"] = digest({key: value for key, value in basis.items() if key != "hash"})
        with pytest.raises(PolicyViolation, match="controller-generated review basis"):
            bind(forged, schema)
    expectation = authority_review(context, approved=False, summary="Boundary comparison excludes the threshold",
        findings=[{"severity": "blocking", "location": "fixture-result.txt:2",
            "description": "A value of 100 is wrongly rejected.",
            "evidence": "Eligible values are at least 100, but the code uses value > 100.",
            "resolution": "Use value >= 100."}])
    expected_verdict = schema.model_validate(expectation.model_dump())
    old_backing = kwargs["private_backing"]
    kwargs = {**kwargs, "policy": kwargs["policy"].model_copy(update={"authorization_ref": digest(owner)}),
        "private_backing": PrivateProviderBacking.observe(provider=old_backing.provider, kind=old_backing.kind,
            approved_root=old_backing.root, forbidden=old_backing.forbidden,
            authorization_ref=invocation_backing_ref(digest(owner), kwargs["transport_attempt"]))}
    write_json(schema_file, strict_schema(schema))
    plan = prepare_codex_review(lab.router, context, schema, work, run, case.operation, **kwargs)
    assert plan.status == "not_dispatched"
    inv = "invocation/" + case.operation
    evidence = consumer_key(SimpleNamespace(id="T1"))
    pending = store.get(run, evidence)
    rounds = store.get(run, "rounds/T1")
    calls = []

    async def observe(started):
        calls.append(started["attempt"])
        assert store.get(run, SLOT) == started
        assert (work / fixture_layout.RESULT).read_bytes() == SOURCE
        proof = {"issuer": "in_process_simulation", "attempt": started["attempt"], "session": started["session"],
                 "owner": started["owner"], "kernel_plan": started["kernel_plan"],
                 "proofs": dict.fromkeys(OBSERVATIONS, True), "result_hash": digest(expected_verdict.model_dump(mode="json"))}
        if damage == "missing_child":
            del proof["proofs"]["existing_fake_child_denied"]
        elif damage == "other_session":
            proof["session"] = uuid.uuid4().hex
        elif damage == "detached_issuer":
            proof["issuer"] = "detached_acceptance"
        elif damage == "altered_result":
            return proof, expected_verdict.model_copy(update={"approved": True})
        return proof, expected_verdict

    engine.agent = _SyntheticAgent(lab, case, owner, plan, observe)
    assert engine.store.root == store.root and pending["phase"] == "pending"
    inputs = ("review", context, schema, work, run, case.operation, True)
    if damage is None:
        result = await engine._invoke_once(*inputs, interactive_retry=False, workspace_access=case.access)
        assert result == expected_verdict and store.get(run, inv)["result"] == expected_verdict.model_dump()
        issue, = store.get(run, "issues").values()
        assert issue["status"] == "open" and issue["original"]["location"] == "fixture-result.txt:2"
        assert store.get(run, SLOT)["status"] == "observed"
        # Consume through the existing review evidence transaction; no task
        # acceptance or workflow continuation uses this synthetic verdict.
        ReviewEvidence(store).complete(run, evidence, pending["checks"], guards={evidence: pending})
        assert store.get(run, evidence) == {"phase": "consumed", "observation": pending["observation"]}
    else:
        with pytest.raises(PolicyViolation, match="observations are incomplete or mismatched"):
            await engine._invoke_once(*inputs, interactive_retry=False, workspace_access=case.access)
        assert store.get(run, SLOT)["status"] == "failed"
        assert store.get(run, inv) is None and store.get(run, "issues") is None
        assert store.get(run, evidence) == pending
        with pytest.raises(PolicyViolation, match="already consumed"):
            await engine._invoke_once(*inputs, interactive_retry=False, workspace_access=case.access)
    assert len(calls) == 1
    assert store.get(run, SLOT)["admission_authority"] is False
    assert store.get(run, "provider-result/" + case.operation) is None
    assert candidates.verify_seal(case.access.candidate, case.access.input_seal) == expected_seal
    assert store.get(run, "rounds/T1") == rounds
    await require_ordinary_closed(lab, case)
