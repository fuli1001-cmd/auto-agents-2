"""Synthetic role, restart, isolation and denial coverage; no native providers."""

from dataclasses import replace
from pathlib import Path

import pytest
from native_qualification_fixture import (
    FOCUS,
    PREFIX,
    RESULT,
    FixtureCase,
    OfflineQualification,
    content,
    output,
    reference,
)
from pydantic import ValidationError
from test_skill_candidate_anchors import candidate
from test_skill_policy import source as source_fixture

from auto_agents_2.authoring import AuthoringService
from auto_agents_2.candidate_workspace import WorkspaceAccess
from auto_agents_2.config import ConfigStore
from auto_agents_2.errors import AA2Error
from auto_agents_2.models import ImplementationMetadata
from auto_agents_2.provider_permissions import CapabilityReceipt
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.store import Store
from auto_agents_2.util import digest, write_json

source = source_fixture


def setup_lab(source, kind):
    source.bindings = {name: {"kind": name, "status": "unqualified"} for name in ("codex", "antigravity")}
    refs = source.package / "references"
    refs.mkdir()
    for role, phase in FOCUS:
        (source.package / reference(kind, role, phase)).write_bytes(content(kind, role, phase))
    service, spec, _ = candidate(source)
    config = ConfigStore(source.project)
    raw = config.load().model_dump(mode="json")
    raw["active_provider"] = kind
    write_json(config.path, raw)
    return service, spec, OfflineQualification(source.store, source.project, source.run)


def worktree(case):
    return Path(case.access.candidate.source)


async def require_ordinary_closed(lab, case):
    with pytest.raises(AA2Error, match="normal_native_policy_dispatch_unqualified"):
        await lab.router.invoke(case.stage, case.context, case.schema, worktree(case), lab.run, case.operation,
                                fresh=True, access=case.access)


async def reserve_author(lab, service, spec, base, phase):
    task = "T1" if phase == "first" else "T2"
    spec = spec.model_copy(update={"operation": "develop/task/" + task, "task": task, "origin": task,
                                   "revision": "1", "allowed_paths": [RESULT]})
    request = {"task": {"id": task}}
    saved = {"output_protocol": spec.protocol, "phase": "authoring", "generation": spec.generation,
             "contracts": spec.contracts, "request": request}
    lab.store.checkpoints(lab.run, {spec.operation: saved,
        "task_state/" + task: {"revision": 1, "implementation": "in_progress"}})
    authority = AuthoringService(lab.store, service.resources, lab.router)
    with pytest.raises(AA2Error, match="normal_native_policy_dispatch_unqualified"):
        await authority.generate(spec, base, request)
    record = lab.store.get(lab.run, "authoring/" + digest([spec.operation, spec.generation]))
    return spec, FixtureCase("implement", "author", phase, spec.operation + "/workspace/" + str(spec.generation),
                             WorkspaceAccess.model_validate(record["access"]), record["context"])


def reserve_review(lab, service, spec, author, author_observation):
    ref = author.access.candidate
    service.quiesce(author.access, {"version": 1, "status": "cleaned", "attempt": author_observation["binding"]["attempt"],
        "supervisor": author_observation["supervisor"], "lease": author.access.lease, "authority": "synthetic_fixture_only"})
    ref = service.seal_author(ref)
    seal = service.verify_seal(ref, ref.seal)
    assert {row["path"] for row in seal.author_delta} == {RESULT}
    service.precheck(ref)
    service.authorize_execution(ref)
    saved = lab.store.get(lab.run, spec.operation)
    checks = [{"exit_code": 0, "argv": ["controlled-fixture-check"]}]
    source_identity = digest(seal.model_dump())
    metadata = ImplementationMetadata(summary="synthetic fixture author").model_dump()
    saved.update(phase="tested", checks=checks, candidate=ref.model_dump(), source_hash=source_identity,
                 observation_id=["implementation", spec.task, 1], implementation=metadata)
    assert ReviewEvidence(lab.store).retain(lab.run, "develop/review-evidence/" + spec.task, checks,
                                            updates={spec.operation: saved})
    context = {**saved["request"], "checks": checks, "review_kind": "implementation", "source_hash": source_identity,
               "candidate_seal": ref.seal, "implementation": metadata,
               "verification_observation": {"checks_hash": digest(checks), "source_hash": source_identity}}
    operation = spec.operation + "/candidate-review/" + digest([ref.seal, saved["observation_id"], None])
    access = WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)
    return FixtureCase("review", "read_only", author.phase, operation, access, context)


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
async def test_fixture_qualification_uses_reopened_journals_and_distinct_roles_without_grant(source, kind):
    service, spec, lab = setup_lab(source, kind)
    observations = []
    frozen_policy = source.store.get(source.run, "skills/policy")
    for phase in ("first", "reopened"):
        phase_spec, author = await reserve_author(lab, service, spec, source.base, phase)
        binding = lab.reserve(author)
        if phase == "reopened":
            lab = OfflineQualification(Store(source.project), source.project, source.run)
        result = await lab.observe(author, binding)
        assert (worktree(author) / RESULT).read_bytes() == output(kind, phase)
        assert not (source.project / RESULT).exists()
        with pytest.raises(ValidationError):
            CapabilityReceipt.model_validate(result)
        observations.append((binding, result))
        review = reserve_review(lab, service, phase_spec, author, result)
        assert not review.access.lease
        review_binding = lab.reserve(review)
        if phase == "reopened":
            lab = OfflineQualification(Store(source.project), source.project, source.run)
        with pytest.raises(AA2Error, match="stale, misplaced or consumed"):
            await lab.observe(review, binding)
        review_result = await lab.observe(review, review_binding)
        assert review_result["read"]["source_denied"] is True
        assert service.verify_seal(review.access.candidate, review.access.input_seal)
        observations.append((review_binding, review_result))
        await require_ordinary_closed(lab, review)
        # Restart from durable data; retained observations are read without spawning.
        lab = OfflineQualification(Store(source.project), source.project, source.run)
        for old_binding, old_result in observations:
            assert lab.retained(old_binding) == old_result
        with pytest.raises(AA2Error, match="already reserved"):
            lab.reserve(review)
        with pytest.raises(AA2Error, match="stale, misplaced or consumed"):
            await lab.observe(review, review_binding)
        if phase == "first":
            for role in ("author", "read_only"):
                (source.package / reference(kind, role, "reopened")).write_text("unfrozen decoy\n")
    assert {row["read"]["target"] for _, row in observations} == {reference(kind, *pair) for pair in FOCUS}
    assert len({row["read"]["sha256"] for _, row in observations}) == 4
    assert len({row["physical_attempt"] for _, row in observations}) == 4
    assert all(not row["native_observed"] and row["cleanup"] == "cleaned" for _, row in observations)
    assert source.store.get(source.run, "skills/policy") == frozen_policy
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    with source.store.connect() as db:
        rows = source.store.checkpoint_rows_db(db, source.run, prefix=PREFIX)
        assert len(rows) == 4 and all(row["state"] == "completed" for _, row in rows)
        for prefix in ("provider-result/", "candidate-dispatch/", "candidate-cleanup/", "infra/", "invocation/"):
            assert not source.store.checkpoint_rows_db(db, source.run, prefix=prefix)
    assert not list((source.store.root / "processes").glob("*.json"))


@pytest.mark.parametrize("damage", ["business", "role", "stale", "started", "wrong_provider", "other_executable"])
async def test_fixture_qualification_fails_before_any_spawn(source, monkeypatch, damage):
    service, spec, lab = setup_lab(source, "codex")
    _, author = await reserve_author(lab, service, spec, source.base, "first")
    binding = lab.reserve(author)

    async def forbidden(*args, **kwargs):
        pytest.fail("fixture refusal reached a process start")

    monkeypatch.setattr("native_qualification_fixture.spawn_managed", forbidden)
    monkeypatch.setattr(lab.runner, "spawn_provider", forbidden)
    key = PREFIX + "codex/author/first"
    if damage == "business":
        (source.project / "unrelated-product-code.txt").write_text("not qualification data\n")
        match = "only its isolated synthetic fixture"
    elif damage == "role":
        author = replace(author, role="read_only")
        match = "role or phase mismatch"
    elif damage == "stale":
        source.store.checkpoint(source.run, "task_state/T1", {"revision": 2, "implementation": "in_progress"})
        match = "lost the normal task consumer"
    elif damage == "started":
        source.store.checkpoint(source.run, key, {"state": "started", "binding": binding})
        lab = OfflineQualification(Store(source.project), source.project, source.run)
        match = "stale, misplaced or consumed"
    elif damage == "wrong_provider":
        binding = {**binding, "provider": "antigravity"}
        match = "stale, misplaced or consumed"
    else:
        base = lab.router.effective("implement", "codex")
        monkeypatch.setattr(lab.router, "effective", lambda *a: {**base, "binary": "/usr/bin/git"})
        match = "Selected native executable observation is missing or changed"
    with pytest.raises(AA2Error, match=match):
        await lab.observe(author, binding)
    assert not list((source.store.root / "processes").glob("*.json"))
    assert not (worktree(author) / RESULT).exists()


async def test_nonfixture_frozen_package_is_not_admitted(source, monkeypatch):
    (source.package / "unrelated.txt").write_text("not a synthetic reference")
    service, spec, lab = setup_lab(source, "antigravity")
    _, author = await reserve_author(lab, service, spec, source.base, "first")

    async def forbidden(*args, **kwargs):
        pytest.fail("nonfixture frozen data reached a process start")

    monkeypatch.setattr("native_qualification_fixture.spawn_managed", forbidden)
    with pytest.raises(AA2Error, match="exact frozen synthetic fixture package"):
        lab.reserve(author)
    assert source.store.get(lab.run, PREFIX + "antigravity/author/first") is None
    assert not list((source.store.root / "processes").glob("*.json"))
