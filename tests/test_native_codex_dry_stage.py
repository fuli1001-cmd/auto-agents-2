"""One controller-only dry Codex attempt; no CLI or model process."""

from pathlib import Path

import pytest
from native_codex_dry_stage import FAKE, OBSERVATIONS, claim_first_readonly_codex_dry
from native_qualification_fixture import PREFIX, RESULT, OfflineQualification, output
from pydantic import ValidationError
from test_native_qualification_fixture import require_ordinary_closed, reserve_author, reserve_review, setup_lab
from test_skill_policy import source as fixture_source

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.provider_permissions import CapabilityReceipt
from auto_agents_2.store import Store
from auto_agents_2.util import digest

source = fixture_source


async def test_only_first_readonly_codex_dry_plan_is_claimable_and_never_dispatches(source, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("dry staging reached a process start")

    monkeypatch.setattr("auto_agents_2.managed_process.spawn_managed", forbidden)
    monkeypatch.setattr("native_qualification_fixture.spawn_managed", forbidden)
    service, spec, lab = setup_lab(source, "codex")
    spec, author = await reserve_author(lab, service, spec, source.base, "first")
    (Path(author.access.candidate.source) / RESULT).write_bytes(output("codex", "first"))
    reviewer = reserve_review(lab, service, spec, author, {
        "binding": {"attempt": service.record(author.access.candidate)["writer"]["attempt"]},
        "supervisor": "dry-source-only-no-author-process",
    })
    reservation = lab.reserve(reviewer)
    with pytest.raises(PolicyViolation, match="unused first synthetic reviewer"):
        await claim_first_readonly_codex_dry(lab, reviewer, {**reservation, "owner": "other"})
    root = lab.store.root / "codex-dry"
    assert not root.exists()
    initial = service.verify_seal(reviewer.access.candidate, reviewer.access.input_seal)
    proof = await claim_first_readonly_codex_dry(lab, reviewer, reservation)
    leaf = root / digest(reservation) / "empty-native-home" / "auth.json"
    assert leaf.read_bytes() == FAKE and leaf.stat().st_mode & 0o777 == 0o600
    assert proof["state"] == "dry_claimed" and proof["admission_authority"] is False
    assert proof["observations"] == dict.fromkeys(OBSERVATIONS, "not_run")
    assert service.verify_seal(reviewer.access.candidate, reviewer.access.input_seal) == initial
    with pytest.raises(ValidationError):
        CapabilityReceipt.model_validate(proof)
    reopened = OfflineQualification(Store(source.project), source.project, source.run)
    assert reopened.store.get(reopened.run, PREFIX + "codex/read_only/first") == proof
    with pytest.raises(PolicyViolation, match="unused first synthetic reviewer"):
        await claim_first_readonly_codex_dry(reopened, reviewer, reservation)
    with pytest.raises(PolicyViolation, match="No exact completed offline fixture observation"):
        reopened.retained(reservation)
    await require_ordinary_closed(reopened, reviewer)
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    assert not list((source.store.root / "processes").glob("*.json"))
