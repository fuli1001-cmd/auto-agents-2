"""Only an actual persisted historical document may take the old apply path."""
import copy

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.faults import HumanIntervention
from auto_agents_2.models import Change, DocumentResult
from auto_agents_2.state_codec import checkpoint_wire_bytes_db


@pytest.mark.parametrize("damage", [None, "unknown_protocol", "lost_protocol"])
async def test_persisted_legacy_readme_never_dispatches_a_new_json_author(tmp_path, monkeypatch, damage):
    historical = DocumentResult(summary="Retained historical documentation", document="# Historical response",
        files=[Change(path="README.md", content="# Historical user guide\nRun pytest tests.\n")]).model_dump()
    wire = []
    class Agent(CodingAgent):
        async def _respond(self, stage, context, schema, workspace, rid, operation, fresh=False):
            assert stage != "readme", "A persisted legacy README cannot request another JSON author"
            response = await super()._respond(stage, context, schema, workspace, rid, operation, fresh)
            if stage == "implement":
                record = {"identity": "historical-readme-response-fixture", "result": copy.deepcopy(historical)}
                workflow.store.checkpoint(rid, "invocation/readme", record)
                pending = {"document": copy.deepcopy(historical)}
                if damage == "unknown_protocol":
                    pending["output_protocol"] = "workspace-files-unknown"
                elif damage == "lost_protocol":
                    pending["candidate"] = {"id": "retained-new-candidate-marker"}
                workflow.store.checkpoint(rid, "candidate/readme", pending)
                with workflow.store.connect() as db:
                    wire.append(checkpoint_wire_bytes_db(db, rid, "invocation/readme"))
            return response
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, Agent())
    retirement = workflow.resources.finish_delivery
    preserved = []
    def verify_before_retirement(rid):
        # The normal completed-run collector may retire redundant invocation
        # journals. Compare original bytes at that boundary, before it runs.
        assert workflow.store.get(rid, "delivery/journal")["identity_version"] == 2
        with workflow.store.connect() as db:
            assert checkpoint_wire_bytes_db(db, rid, "invocation/readme") == wire[0]
        preserved.append(rid)
        return retirement(rid)
    monkeypatch.setattr(workflow.resources, "finish_delivery", verify_before_retirement)
    async def retain_boundary(rid, boundary):
        raise boundary
    monkeypatch.setattr(workflow, "_wait_prerequisite", retain_boundary)
    from auto_agents_2 import engine as engine_module
    apply = engine_module.apply_prepared
    applied = []
    def historical_only(work, patch):
        assert {item["path"] for item in patch} == {"README.md"}
        applied.append(patch)
        return apply(work, patch)
    monkeypatch.setattr(engine_module, "apply_prepared", historical_only)
    requirements = tmp_path / "requirements.md"
    requirements.write_text("Add two numbers")
    # A real older admission already has its committed baseline and no run skill
    # policy. Do not manufacture legacy delivery inside a newly frozen v3 run,
    # or delete that new run's policy to make it look historical.
    rid = workflow.store.admit(str(requirements), workflow.config.load().model_dump(mode="json"),
                              original_project=project)["id"]
    base = workflow.workspaces.committed_baseline(rid, "main")
    workflow.store.checkpoint(rid, "baseline", base)
    workflow.store.update(rid, target_branch="main")
    assert workflow.store.get(rid, "skills/policy") is None
    if damage:
        with pytest.raises(HumanIntervention):
            await workflow.start(run_id=rid)
        assert not applied and not (project / "README.md").exists()
    else:
        result = await workflow.start(run_id=rid)
        assert result["status"] == "SUCCEEDED" and len(applied) == 1
        assert (project / "README.md").read_text().startswith("# Historical user guide\n")
        assert preserved == [result["id"]]
        assert workflow.store.get(result["id"], "delivery/receipt")["evidence"]["readme"] == historical
    rid = workflow.store.current()["id"]
    if damage:
        with workflow.store.connect() as db:
            assert checkpoint_wire_bytes_db(db, rid, "invocation/readme") == wire[0]
    assert workflow.store.get(rid, "rounds/T1")["round"] == 1
