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


@pytest.mark.parametrize(
    ("enabled", "url", "expected"),
    [
        (False, "", ""),
        (False, "http://proxy.example.test", ""),
        (True, "", ""),
        (True, "http://proxy.example.test", "http://proxy.example.test"),
    ],
)
def test_explicit_design_proxy(monkeypatch, enabled, url, expected):
    monkeypatch.setenv("HTTPS_PROXY", "http://inherited.example.test")
    monkeypatch.setenv("NO_PROXY", "*")
    cfg = Config.model_validate(
        {**default_config().model_dump(), "design_reference_use_proxy": enabled, "download_proxy_url": url}
    )
    proxy = ProxySettings.explicit(selected_proxy(cfg)).for_origin(
        httpcore.URL("https://example.test").origin
    )
    assert (str(proxy.url) if proxy else "").rstrip("/") == expected
    assert (
        "design_reference_use_proxy" in cfg.model_dump()
        if enabled
        else "design_reference_use_proxy" not in cfg.model_dump()
    )


def test_catalog_and_static_capture_are_content_driven():
    candidates = [{"path": "design-md/example/DESIGN.md", "url": "test"}]
    (row,) = catalog_descriptions(
        "### Editorial\n- [**Journal**](https://getdesign.md/example/design-md) - Long-form reading",
        candidates,
    )
    assert row["category"] == "Editorial" and row["description"] == "Long-form reading"
    page = StaticPage("https://example.test/docs/")
    page.feed('<script>ignore()</script><a href="preview">Layout</a><img src="x.png">')
    assert page.links == ["https://example.test/docs/preview"]
    assert list(page.assets.values()) == [("https://example.test/docs/x.png", "img")]
    assert "ignore()" not in "".join(page.parts)


async def test_render_and_choose_in_normal_candidate_flow(tmp_path, monkeypatch):
    workflow, rid, work, spec, author, seen = setup(tmp_path, monkeypatch)
    spec.visual_brief = visual_brief()
    workflow.store.checkpoint(rid, "clarify", spec.model_dump())
    service = UIDesign(workflow.store, workflow.artifacts)
    capture = workflow.artifacts.put("Fixture UI", "requirements")
    workflow.store.checkpoint(rid, "capture", {"artifact": capture})
    service.bind_brief(
        rid,
        spec.model_dump(),
        source_context(workflow.store, workflow.artifacts, rid)["prototype_requirement_source"],
    )
    normal = author.invoke
    called = []

    async def invoke(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        purpose = access.purpose
        called.append(purpose)
        if purpose in {SELECT, DRAW}:
            if purpose == SELECT:
                response = Nomination(
                    explore=True,
                    reason="Broad style",
                    key_page="Index",
                    catalog_urls=[],
                    public_examples=[],
                    search_terms="",
                )
            else:
                for path in context["workspace_authoring"]["allowed_paths"]:
                    target = source / path
                    target.parent.mkdir(exist_ok=True, parents=True)
                    target.write_text("<h1>" + target.stem + "</h1>")
                response = Compositions(
                    primary="project", fixture="Shared content", difference="Grid or column"
                )
            writer = workflow.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            workflow.store.checkpoint(
                rid,
                "candidate-cleanup/" + writer,
                {
                    "version": 1,
                    "status": "cleaned",
                    "attempt": writer,
                    "supervisor": "fixture",
                    "lease": access.lease,
                },
            )
            return response
        if purpose == COMPARE:
            assert len(context["study_views"]) == 4 and access.mode == "read_only"
            return Comparison(
                winner="b", observations="Second composition reads clearly.", tradeoff="Lower density"
            )
        if purpose in {"prototype", "prototype_review"}:
            assert context["ui_design"]["study"]["composition_choice"]["winner"] == "b"
        return await normal(stage, context, schema, source, run_id, operation, fresh, access=access)

    async def render(source, output, actions):
        return [
            {
                "page": next(source.rglob(name)).relative_to(source).as_posix(),
                "viewport": width,
                "status": 200,
                "errors": [],
                "image_artifact": workflow.artifacts.put(
                    PNG + name.encode() + str(width).encode(), "screenshot"
                ),
            }
            for name in ("a.html", "b.html")
            for width in (1440, 390)
        ]

    monkeypatch.setattr(author, "invoke", invoke)
    monkeypatch.setattr("auto_agents_2.visual_study.inspect_prototype", render)
    await run((workflow, rid, work, spec, author, seen), defer_human=True)
    assert called == [SELECT, DRAW, COMPARE, "prototype", "prototype_review"]
    assert not (work / "design/prototypes/aa2-study").exists()


async def test_public_reference_redirect_and_cache_use_one_route(tmp_path, monkeypatch):
    import httpx

    from auto_agents_2.design_references import DesignAcquisition

    workflow, rid, *_ = setup(tmp_path, monkeypatch)
    cfg = workflow.config.load().model_copy(
        update={"download_proxy_url": "http://proxy.example.test", "design_reference_use_proxy": True}
    )
    acquisition = DesignAcquisition(workflow, rid, cfg)
    visited = []

    def transport(**kwargs):
        assert kwargs["proxy_settings"].for_origin(httpcore.URL("https://example.test").origin)

        def handler(request):
            visited.append(str(request.url))
            if request.url.path == "/start":
                return httpx.Response(302, headers={"location": "https://other.example.test/page"})
            return httpx.Response(
                200, headers={"content-type": "text/html"}, content=b"<main>Public example</main>"
            )

        return httpx.MockTransport(handler)

    monkeypatch.setattr("auto_agents_2.design_references.PublicHTTPTransport", transport)
    first = await acquisition.fetch("https://example.test/start")
    assert await acquisition.fetch("https://example.test/start") == first
    assert visited == ["https://example.test/start", "https://other.example.test/page"]


async def test_proxy_failure_is_not_retried_direct(tmp_path, monkeypatch):
    import httpx

    from auto_agents_2.design_references import DesignAcquisition

    workflow, rid, *_ = setup(tmp_path, monkeypatch)
    cfg = workflow.config.load().model_copy(
        update={"download_proxy_url": "http://proxy.example.test", "design_reference_use_proxy": True}
    )
    calls = []

    def transport(**kwargs):
        calls.append(kwargs["proxy_settings"].for_origin(httpcore.URL("https://example.test").origin))

        def fail(request):
            raise httpx.ProxyError("Synthetic proxy failure")

        return httpx.MockTransport(fail)

    monkeypatch.setattr("auto_agents_2.design_references.PublicHTTPTransport", transport)
    with pytest.raises(httpx.ProxyError):
        await DesignAcquisition(workflow, rid, cfg).fetch("https://example.test/style")
    assert len(calls) == 1 and calls[0] is not None


async def test_local_search_uses_configured_endpoint_and_keeps_result_public(tmp_path, monkeypatch):
    import asyncio
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from auto_agents_2.design_references import DesignAcquisition
    from auto_agents_2.errors import ResearchURLRejected

    received = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"results":[{"url":"http://localhost/private"}]}')

        def log_message(self, *args):
            pass

    workflow, rid, *_ = setup(tmp_path, monkeypatch)
    server = HTTPServer(("127.0.0.1", 0), Endpoint)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        monkeypatch.setenv("AA2_DESIGN_SEARCH_URL", f"http://127.0.0.1:{server.server_port}/search")
        cfg = workflow.config.load().model_copy(
            update={"design_reference_use_proxy": True, "download_proxy_url": "http://proxy.example.test"}
        )
        acquisition = DesignAcquisition(workflow, rid, cfg)
        links = await acquisition.search("editorial layout")
        assert len(received) == 1 and "format=json" in received[0]
        with pytest.raises(ResearchURLRejected):
            await acquisition.capture(links[0])
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        worker.join()


async def test_static_visual_reference_is_served_locally_and_archived(tmp_path, monkeypatch):
    from auto_agents_2.design_references import DesignAcquisition

    workflow, rid, *_ = setup(tmp_path, monkeypatch)
    acquisition = DesignAcquisition(workflow, rid, workflow.config.load())
    docs = {
        "https://example.test/style": (
            "text/html",
            b'<base href="http://localhost"><link rel="stylesheet" href="/app.css"><script>bad()</script><main>Text</main>',
        ),
        "https://example.test/app.css": ("text/css", b"main{color:#456}"),
    }

    async def fetch(url):
        return url, *docs[url]

    async def render(source, output):
        actual = (source / "index.html").read_text()
        assert "bad()" not in actual and "<base" not in actual and "Content-Security-Policy" in actual
        assert list(source.glob("*.css"))[0].read_bytes() == docs["https://example.test/app.css"][1]
        output.mkdir()
        path = output / "frame.png"
        path.write_bytes(PNG + b"synthetic-frame")
        return [{"screenshot": str(path)}]

    monkeypatch.setattr(acquisition, "fetch", fetch)
    monkeypatch.setattr("auto_agents_2.design_references.inspect_prototype", render)
    result = await acquisition.capture("https://example.test/style")
    assert Path(result["screenshot"]).read_bytes() == PNG + b"synthetic-frame"
    assert result["content_hash"] == digest(docs["https://example.test/style"][1])


def test_study_pages_resolve_identical_media_by_project_path_or_alias(tmp_path, monkeypatch):
    from auto_agents_2.visual_study import materialize_pages

    workflow, *_ = setup(tmp_path, monkeypatch)
    image = workflow.artifacts.put(b"fixture media", "source_file")
    markup = workflow.artifacts.put('<img src="../../../../media/work.jpg">', "source_file")
    paths = ["design/prototypes/aa2-study/key/" + name for name in ("a.html", "b.html")]
    entries = {name: {"object": markup} for name in paths}
    alias = "assets/" + image["hash"] + ".jpg"
    output = tmp_path / "render"
    materialize_pages(
        workflow.artifacts,
        output,
        paths,
        entries,
        {alias: {"original_path": "media/work.jpg", "object": image}},
    )
    parent = (output / paths[0]).parent
    assert (
        (parent / "../../../../media/work.jpg").read_bytes()
        == (parent / alias).read_bytes()
        == b"fixture media"
    )


async def test_unchanged_project_design_skips_discovery_and_study(tmp_path, monkeypatch):
    from auto_agents_2.visual_study import prepare_study

    workflow, rid, work, spec, author, _ = setup(tmp_path, monkeypatch)
    spec.visual_brief = visual_brief(update="unchanged")
    inputs = (
        workflow,
        rid,
        work,
        "frozen-base",
        spec.model_dump(),
        {"design_baseline": "# Approved project style"},
        workflow.config.load(),
    )
    result = await prepare_study(*inputs)
    assert result["primary"] == "project" and result["materials"]["images"] == []
    assert not author.calls and await prepare_study(*inputs) == result
