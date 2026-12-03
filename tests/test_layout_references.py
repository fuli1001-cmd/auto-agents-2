from pathlib import Path

import httpcore
import pytest
from test_candidate_prototype import run, setup
from visual_design_fixtures import visual_brief

from auto_agents_2.config import Config, default_config
from auto_agents_2.design_references import StaticPage, catalog_descriptions, selected_proxy
from auto_agents_2.faults import StateConflict
from auto_agents_2.layout_references import IMAGE_KIND, PNG, layout_context
from auto_agents_2.network_proxy import ProxySettings
from auto_agents_2.prototype_contract import source_context
from auto_agents_2.util import digest
from auto_agents_2.visual_design import UIDesign
from auto_agents_2.visual_study import COMPARE, DRAW, SELECT, Comparison, Compositions, Nomination


def test_legacy_frozen_layout_survives_catalog_removal(tmp_path, monkeypatch):
    workflow, *_ = setup(tmp_path, monkeypatch)
    ref = workflow.artifacts.put(PNG + b"layout fixture", IMAGE_KIND)
    body = {"version": 1, "references": [{"image_artifact": ref, "sha256": ref["hash"]}]}
    frozen = {**body, "hash": digest(body)}
    row = layout_context(workflow.artifacts, frozen)["references"][0]
    Path(row["screenshot"]).write_bytes(b"modified")
    with pytest.raises(StateConflict, match="image changed"):
        layout_context(workflow.artifacts, frozen)


@pytest.mark.parametrize(("enabled","url","expected"), [(False,"",""), (False,"http://proxy.example.test",""),
                                                        (True,"",""), (True,"http://proxy.example.test","http://proxy.example.test")])
def test_explicit_design_proxy(monkeypatch, enabled, url, expected):
    monkeypatch.setenv("HTTPS_PROXY","http://inherited.example.test")
    monkeypatch.setenv("NO_PROXY","*")
    cfg = Config.model_validate({**default_config().model_dump(), "design_reference_use_proxy":enabled,
                                 "download_proxy_url":url})
    proxy = ProxySettings.explicit(selected_proxy(cfg)).for_origin(httpcore.URL("https://example.test").origin)
    assert (str(proxy.url) if proxy else "").rstrip("/") == expected
    assert "design_reference_use_proxy" in cfg.model_dump() if enabled else "design_reference_use_proxy" not in cfg.model_dump()


def test_catalog_and_static_capture_are_content_driven():
    candidates = [{"path":"design-md/example/DESIGN.md","url":"test"}]
    row, = catalog_descriptions("### Editorial\n- [**Journal**](https://getdesign.md/example/design-md) - Long-form reading", candidates)
    assert row["category"] == "Editorial" and row["description"] == "Long-form reading"
    page = StaticPage("https://example.test/docs/")
    page.feed('<script>ignore()</script><a href="preview">Layout</a><img src="x.png">')
    assert page.links == ["https://example.test/docs/preview"]
    assert list(page.assets.values()) == [("https://example.test/docs/x.png","img")]
    assert "ignore()" not in "".join(page.parts)


async def test_render_and_choose_in_normal_candidate_flow(tmp_path, monkeypatch):
    workflow,rid,work,spec,author,seen = setup(tmp_path,monkeypatch)
    spec.visual_brief = visual_brief()
    workflow.store.checkpoint(rid,"clarify",spec.model_dump())
    service = UIDesign(workflow.store, workflow.artifacts)
    capture = workflow.artifacts.put("Fixture UI","requirements")
    workflow.store.checkpoint(rid,"capture",{"artifact":capture})
    service.bind_brief(rid,spec.model_dump(),source_context(workflow.store,workflow.artifacts,rid)["prototype_requirement_source"])
    normal = author.invoke
    called = []

    async def invoke(stage,context,schema,source,run_id,operation,fresh=False,*,access=None):
        purpose = access.purpose
        called.append(purpose)
        if purpose in {SELECT,DRAW}:
            if purpose == SELECT:
                response = Nomination(explore=True,reason="Broad style",key_page="Index",catalog_urls=[],
                                      public_examples=[],search_terms="")
            else:
                for path in context["workspace_authoring"]["allowed_paths"]:
                    target=source/path
                    target.parent.mkdir(exist_ok=True,parents=True)
                    target.write_text("<h1>"+target.stem+"</h1>")
                response=Compositions(primary="project",fixture="Shared content",difference="Grid or column")
            writer=workflow.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            workflow.store.checkpoint(rid,"candidate-cleanup/"+writer,{"version":1,"status":"cleaned","attempt":writer,
                    "supervisor":"fixture","lease":access.lease})
            return response
        if purpose == COMPARE:
            assert len(context["study_views"])==4 and access.mode=="read_only"
            return Comparison(winner="b",observations="Second composition reads clearly.",tradeoff="Lower density")
        if purpose in {"prototype","prototype_review"}:
            assert context["ui_design"]["study"]["composition_choice"]["winner"]=="b"
        return await normal(stage,context,schema,source,run_id,operation,fresh,access=access)

    async def render(source,output,actions):
        return [{"page":name,"viewport":width,"status":200,"errors":[],
                 "image_artifact":workflow.artifacts.put(PNG+name.encode()+str(width).encode(),"screenshot")}
                for name in ("a.html","b.html") for width in (1440,390)]
    monkeypatch.setattr(author,"invoke",invoke)
    monkeypatch.setattr("auto_agents_2.visual_study.inspect_prototype",render)
    await run((workflow,rid,work,spec,author,seen),defer_human=True)
    assert called == [SELECT,DRAW,COMPARE,"prototype","prototype_review"]
    assert not (work/"design/prototypes/aa2-study").exists()
