"""Browser journal fault tests; controlled observations are not live browser evidence."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_final import CandidateFinal
from auto_agents_2.candidate_workspace import current_execution, execution_scope
from auto_agents_2.environment import Environment
from auto_agents_2.errors import PrototypeBrowserError
from auto_agents_2.faults import StateConflict

candidate = candidate_fixture


@pytest.mark.parametrize("fault", [None, "cancelled", "recording", "source", "refused", "changed_actions"])
async def test_final_browser_unknown_outcomes_never_repeat(candidate, monkeypatch, fault):
    candidates, ref, _ = candidate
    ref = sealed(candidates, ref, lambda work: (work / "app.py").write_text("value = 2\n"))
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    engine = SimpleNamespace(store=candidates.store, authoring=SimpleNamespace(candidates=candidates),
        artifacts=candidates.artifacts, sandbox=object(), _archive_visuals=lambda rows: rows,
        delivery=SimpleNamespace(application_browser_version=lambda: "controlled-browser-version"))
    service = CandidateFinal(engine)
    calls = []
    results = [{"fixture": "controlled observation only"}]
    async def observe(preview, work, output, environment, sandbox, state_root):
        assert current_execution().candidate == ref and work == Path(ref.source)
        calls.append(work)
        if fault == "cancelled":
            raise asyncio.CancelledError()
        if fault == "source":
            (work / "operator.txt").write_text("Preserve concurrent source\n")
        if fault == "refused":
            raise PrototypeBrowserError("Controlled refused browser observation", results)
        return results
    monkeypatch.setattr("auto_agents_2.engine.inspect_application", observe)
    checkpoint = engine.store.checkpoint
    def recording_gap(run, key, value):
        if key.startswith("candidate-final-browser/") and value.get("phase") == "completed":
            raise OSError("Controlled report persistence gap")
        return checkpoint(run, key, value)
    if fault == "recording":
        monkeypatch.setattr(engine.store, "checkpoint", recording_gap)
    environment = Environment(Path(sys.prefix), "controlled-environment")
    preview = SimpleNamespace(model_dump=lambda: {"actions": ["original"]})
    binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
    with execution_scope(binding, candidates):
        if fault in {"cancelled", "recording", "source", "refused"}:
            expected = {"cancelled": asyncio.CancelledError, "recording": OSError,
                        "source": StateConflict, "refused": PrototypeBrowserError}[fault]
            with pytest.raises(expected):
                await service.browser(ref.run, ref, preview, environment)
        else:
            assert await service.browser(ref.run, ref, preview, environment) == results
        monkeypatch.setattr(engine.store, "checkpoint", checkpoint)
        if fault == "changed_actions":
            preview = SimpleNamespace(model_dump=lambda: {"actions": ["replacement"]})
        if fault is None:
            assert await service.browser(ref.run, ref, preview, environment) == results
        else:
            with pytest.raises(PrototypeBrowserError if fault == "refused" else StateConflict):
                await service.browser(ref.run, ref, preview, environment)
    assert calls == [Path(ref.source)]
    saved = engine.store.get(ref.run, "candidate-final-browser/" + ref.id)
    assert saved["phase"] == ("started" if fault in {"cancelled", "recording", "source"} else "completed")
    assert not candidates.record(ref).get("acceptance")


@pytest.mark.parametrize("fault", [None, "refused", "unknown"])
async def test_recheck_browser_has_separate_evidence_and_does_not_repeat_its_outcome(candidate, monkeypatch, fault):
    candidates, ref, _ = candidate
    ref = sealed(candidates, ref, lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    engine = SimpleNamespace(store=candidates.store, authoring=SimpleNamespace(candidates=candidates),
        artifacts=candidates.artifacts, sandbox=object(), _archive_visuals=lambda rows: rows,
        delivery=SimpleNamespace(application_browser_version=lambda: "controlled-browser-version"))
    service = CandidateFinal(engine)
    environment = Environment(Path(sys.prefix), "controlled-environment")
    preview = SimpleNamespace(model_dump=lambda: {"actions": ["original"]})
    outputs = []
    async def observe(preview, work, output, *args):
        assert current_execution().candidate == ref and work == Path(ref.source)
        outputs.append(output)
        if len(outputs) == 2 and fault == "unknown":
            raise asyncio.CancelledError()
        if len(outputs) == 2 and fault == "refused":
            raise PrototypeBrowserError("Controlled completed browser refusal", [{"fixture": "failed"}])
        return [{"fixture": "controlled browser", "observation": len(outputs)}]
    monkeypatch.setattr("auto_agents_2.engine.inspect_application", observe)
    binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
    with execution_scope(binding, candidates):
        original = await service.browser(ref.run, ref, preview, environment)
        original_record = engine.store.get(ref.run, "candidate-final-browser/" + ref.id)
        if fault:
            with pytest.raises(PrototypeBrowserError if fault == "refused" else asyncio.CancelledError):
                await service.browser(ref.run, ref, preview, environment, operation="controlled-recheck")
            with pytest.raises(PrototypeBrowserError if fault == "refused" else StateConflict):
                await service.browser(ref.run, ref, preview, environment, operation="controlled-recheck")
        else:
            checked = await service.browser(ref.run, ref, preview, environment, operation="controlled-recheck")
            assert checked != original
            assert await service.browser(ref.run, ref, preview, environment, operation="controlled-recheck") == checked
        assert await service.browser(ref.run, ref, preview, environment) == original
    assert len(outputs) == 2 and outputs[0] != outputs[1]
    assert engine.store.get(ref.run, "candidate-final-browser/" + ref.id) == original_record
