"""Post-acquisition decisions, explicit recovery, and one final prototype per request."""
import asyncio
import json
import subprocess
from urllib.request import ProxyHandler, build_opener

import pytest
from test_candidate_prototype import setup
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from visual_design_fixtures import acquired_source, visual_brief

from auto_agents_2.candidate_prototype import CandidatePrototype
from auto_agents_2.design import CatalogUnavailable, DesignCatalog
from auto_agents_2.design_availability import available_materials, load_catalog, required_urls
from auto_agents_2.design_direction import CHOOSE, PAIR, Decision, PairedPages, bind_decision
from auto_agents_2.design_index import RAW, checked_document
from auto_agents_2.design_references import DesignAcquisition
from auto_agents_2.engine import Replan
from auto_agents_2.errors import (
    DocumentAcquisitionTimeout,
    InvalidStructuredResponse,
    ResearchDestinationRejected,
)
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DesignSelection, SourceEvidence
from auto_agents_2.prototype_contract import source_context
from auto_agents_2.prototype_review import InvalidPrototypeReview, ReferenceCheck, validate_review
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.util import digest, write_json
from auto_agents_2.visual_design import UIDesign
from auto_agents_2.visual_study import COMPARE, SELECT, Comparison, Nomination

BASE = RAW + "d" * 40 + "/design-md/"
URLS = [BASE + name + "/DESIGN.md" for name in ("first", "second", "third", "fourth", "fifth")]
ROWS = [{"url": url, "path": "design-md/" + url.split("/")[-2] + "/DESIGN.md"} for url in URLS]
QUOTE = "Restrained controls for a task workspace."


@pytest.mark.parametrize("purpose", [CHOOSE, PAIR])
async def test_visual_operations_use_bound_ordinary_provider(product, monkeypatch, purpose):
    from test_ordinary_dispatch import fixture_runtime

    from auto_agents_2.ordinary_managed_launch import controller_lock
    from auto_agents_2.visual_study import _author

    engine, project, alias, kind, _ = product
    result = decision() if purpose == CHOOSE else PairedPages(fixture="Gallery", difference="Grid and list")
    fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(result.model_dump()), case="visual-study")
    request = {"instruction": "Compare the supplied reference",
               "references": {"r1": {"document": engine.artifacts.put(QUOTE, "research_extracted")}}}
    with controller_lock(engine.store.root):
        outcome = await _author(engine, project.run, project.base, "ui_design/study/fixture/" + purpose,
                                purpose, ["design/prototypes/aa2-study/fixture.html"], request)
    assert outcome.metadata.model_dump() == result.model_dump()


def nomination(**kwargs):
    return Nomination.model_validate({"explore": True, "reason": "Compare grid and list.", "key_page": "Index",
        "catalog_urls": URLS[:3], "public_examples": [], "search_terms": "", **kwargs})


def decision(pair=False, n=3):
    plan = {"palette_type": "Muted palette with sans serif headings", "layout_spacing": "16px gutters",
            "components": "Rounded cards", "responsive_language": "Keep Chinese labels legible",
            "primary": "r2", "reason": "Large previews fit the task <script>bad()</script>",
            "supporting": [{"source": "r1", "adaptation": "Use its inline actions."}]}
    plans = [{**plan, "primary": "r3", "reason": "Compact list", "supporting": []}, plan] if pair else [plan]
    return Decision(comparisons=[{"source": f"r{i+1}", "quote": QUOTE, "fit": "Readable",
                                  "limitation": "Icon-only actions"} for i in range(n)], directions=plans)


async def test_pinned_git_profiles_cache_and_verified_document(tmp_path, monkeypatch):
    engine, rid, *_ = setup(tmp_path, monkeypatch)
    root = engine.store.root / "cache/design"
    repo = root / "repository"
    repo.mkdir(parents=True)
    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    git("init")
    (repo / "README.md").write_text("### Media\n- [**Studio**](https://getdesign.md/studio/design-md) - Editor")
    path = repo / "design-md/studio/DESIGN.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Editorial\nA video editor with a compact grid. Sans-serif #abcdef.")
    git("add", "README.md", "design-md")
    git("-c", "user.email=test@example.test", "-c", "user.name=Fixture", "commit", "-m", "fixture")
    catalog = DesignCatalog(root, SandboxRunner(engine.store.root, _test_unconfined=True))
    [row] = await catalog.candidates("video")
    assert row["profile"]["product"] == ["editor", "video"]
    assert row["profile"]["layout"] == ["grid"] and row["profile"]["colors"] == ["#abcdef"]
    assert row["title"] == "Studio" and row["category"] == "Media"
    original = path.read_bytes()
    path.write_text("Not committed")
    assert checked_document(root, row) == original
    assert await catalog.candidates("video") == [row]
    acquired = await DesignAcquisition(engine, rid, engine.config.load()).pinned(row)
    source = UIDesign(engine.store, engine.artifacts)._source(acquired)
    assert source["raw_sha256"] == digest(original)
    assert "compact grid" in engine.artifacts.read(source["retrieval"]["artifact"])
    (root / "documents" / digest(original)).write_bytes(b"changed")
    with pytest.raises(StateConflict):
        await DesignAcquisition(engine, rid, engine.config.load()).pinned(row)


async def test_direction_requires_evidence_per_candidate_and_distinct_roles(tmp_path, monkeypatch):
    engine, *_ = setup(tmp_path, monkeypatch)
    table = {f"r{i+1}": {"url": url, "document": engine.artifacts.put(QUOTE, "research_extracted")}
             for i, url in enumerate(URLS)}
    result = bind_decision(engine.artifacts, table, decision(n=5), [URLS[1]], True)
    assert result["directions"][0]["references"][0]["url"] == URLS[1]
    for bad in ("unknown", "repeat", "missing", "unverified", "required", "not_exploring"):
        proposal = decision(n=5, pair=bad == "not_exploring")
        if bad == "unknown":
            proposal.directions[0].primary = "r6"
        if bad == "repeat":
            proposal.directions[0].primary = "r1"
        if bad == "missing":
            proposal.comparisons.pop()
        if bad == "unverified":
            proposal.comparisons[0].quote = "invented reference quotation"
        with pytest.raises(InvalidStructuredResponse):
            bind_decision(engine.artifacts, table, proposal, [URLS[3]] if bad == "required" else [], False)


@pytest.mark.parametrize("paired,correct", [(False, False), (False, True), (True, False)])
async def test_full_selection_review_gallery_and_only_one_final_author(tmp_path, monkeypatch, paired, correct):
    engine, rid, work, spec, author, seen = setup(tmp_path, monkeypatch)
    spec.visual_brief = visual_brief()
    engine.store.checkpoints(rid, {"clarify": spec.model_dump(),
        "capture": {"artifact": engine.artifacts.put("Build a Chinese editor", "requirements")}})
    UIDesign(engine.store, engine.artifacts).bind_brief(rid, spec.model_dump(),
        source_context(engine.store, engine.artifacts, rid)["prototype_requirement_source"])
    events, evidence = [], {}
    original = author.invoke

    async def fetch(self, url):
        return url, "text/plain", b""

    async def pinned(self, row):
        events.append(row["url"])
        return acquired_source(engine.artifacts, url=row["url"])

    async def render(source, output, actions):
        return [{"page": next(source.rglob(name)).relative_to(source).as_posix(), "viewport": width,
                 "status": 200, "errors": [],
                 "image_artifact": engine.artifacts.put(name + str(width), "screenshot")}
                for name in ("a.html", "b.html") for width in (1440, 390)]

    async def invoke(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        purpose = access.purpose
        events.append(purpose)
        if purpose in {SELECT, CHOOSE, PAIR}:
            writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
            engine.store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                                    "attempt": writer, "supervisor": "fixture", "lease": access.lease})
            if purpose == SELECT:
                return nomination()
            if purpose == CHOOSE:
                assert schema is Decision
                assert all(QUOTE in engine.artifacts.read(i["document"]) for i in context["references"].values())
                if correct and events.count(CHOOSE) == 1:
                    invalid = decision()
                    invalid.comparisons.pop()
                    return invalid
                if correct:
                    assert "every available design reference" in context["correction"]
                return decision(paired)
            assert schema is PairedPages and set(context["page_directions"]) == {"a", "b"}
            for path in context["workspace_authoring"]["allowed_paths"]:
                target = source / path
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_text("<h1>" + target.stem + "</h1>")
            return PairedPages(fixture="Shared content", difference="List versus grid")
        if purpose == COMPARE:
            assert access.mode == "read_only" and len(context["study_views"]) == 4
            assert context["page_directions"]["b"]["references"][0]["id"] == "r2"
            return Comparison(winner="b", observations="Grid is clearer on both screens.", tradeoff="Fewer rows")
        proposal = await original(stage, context, schema, source, run_id, operation, fresh, access=access)
        study = context["ui_design"]["study"]
        assert study["primary"] == URLS[1]
        if purpose == "prototype":
            urls = [r["url"] for r in context["design_candidates"]]
            assert urls == [URLS[1], URLS[0]]
            proposal.sources = [SourceEvidence(url=u, claim="Verified material") for u in urls]
            proposal.design_selection = [DesignSelection(url=u, rationale="Fit", adaptations=["Labels"]) for u in urls]
            evidence["proposal"] = proposal
        elif purpose == "prototype_review":
            basis = context["prototype_review_basis"]
            assert basis["reference_ids"] == ["r2", "r1"]
            def validate():
                validate_review(proposal, basis, context["prototype_requirement_source"])
            with pytest.raises(InvalidPrototypeReview, match="incomplete_design_reference_checks"):
                validate()
            consistency = next(r for r in proposal.visual_assessment if r.dimension == "consistency")
            consistency.reference_checks = [ReferenceCheck(source=k, inherited="Visible card controls",
                adaptation="Translated labels") for k in basis["reference_ids"]]
            with pytest.raises(InvalidPrototypeReview, match="missing_viewport"):
                validate()
            consistency.image_refs = list(basis["visual_evidence"])
            validate()
        return proposal

    async def answer(q):
        assert q["key"] == "prototype-approval"
        url = q["prompt"].split()[-1]
        direct = build_opener(ProxyHandler({}))
        with direct.open(url, timeout=3) as stream:
            html = stream.read().decode()
        assert "主要参考 · second" in html and "辅助参考 · first" in html
        assert "Translated labels" in html and "<script>bad()" not in html and "&lt;script&gt;" in html
        assert "设计文档" in html and ("样稿比较" in html) == paired
        return "1"

    engine.question_handler = answer
    monkeypatch.setattr(author, "invoke", invoke)
    monkeypatch.setattr(DesignAcquisition, "pinned", pinned)
    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr("auto_agents_2.visual_study.inspect_prototype", render)
    await engine._prepare_prototype(rid, work, spec, spec.model_dump(), {}, "Fixture UI", frozen_design_candidates=ROWS)
    assert events == [SELECT, *URLS[:3], CHOOSE, *([CHOOSE] if correct else []),
                      *([PAIR, COMPARE] if paired else []), "prototype", "prototype_review"]
    assert {r["url"]: r["design_role"] for r in UIDesign(engine.store, engine.artifacts).sources(rid)["sources"]} == {
        URLS[1]: "primary", URLS[0]: "supporting"}
    assert len(seen["browser"]) == 1
    pending = engine.store.get(rid, "prototype/pending")
    proposal = evidence["proposal"]
    proposal.sources.pop()
    with pytest.raises(Replan, match="supporting"):
        await CandidatePrototype(engine).sources(rid, proposal, pending)


async def test_explicit_retry_uses_new_proxy_preserves_success_and_replays_pending_question(tmp_path, monkeypatch):
    engine, rid, work, *_ = setup(tmp_path, monkeypatch)
    chosen = nomination(required=[{"url": URLS[1], "quote": "Use second"}])
    required = required_urls(chosen, ["Use second in this design"])
    with pytest.raises(InvalidStructuredResponse):
        required_urls(chosen, ["No such request"])
    seen, questions = [], []
    saved = {"catalog": ROWS}
    async def pinned(self, row):
        url = row["url"]
        seen.append(url)
        if url == URLS[1] and seen.count(url) == 1:
            raise DocumentAcquisitionTimeout("fixture", 1, source_url=url)
        if url == URLS[1]:
            assert self.settings.proxies
        if url == URLS[2]:
            raise ResearchDestinationRejected("example.test")
        return acquired_source(engine.artifacts, url=url)
    async def answer(q):
        questions.append(q["id"])
        options = q["interaction"]["options"]
        assert [o["value"] for o in options] == ["retry", "pause"]
        if len(questions) == 1:
            raise asyncio.CancelledError()
        write_json(engine.config.path, {**engine.config.load().model_dump(), "design_reference_use_proxy": True,
                                       "download_proxy_url": "http://chosen.example.test:8080"})
        return "1"
    engine.question_handler = answer
    monkeypatch.setattr(DesignAcquisition, "pinned", pinned)
    key = "ui_design/study/test-recovery"
    with pytest.raises(asyncio.CancelledError):
        await available_materials(engine, rid, key, saved, chosen, required, "", work, engine.config.load())
    result = await available_materials(engine, rid, key, engine.store.get(rid, key), chosen, required, "",
                                       work, engine.config.load())
    assert questions[0] == questions[1] and seen == [*URLS[:3], URLS[1]]
    assert result["source_ids"] == URLS[:2] and result["gaps"][0]["source"] == URLS[2]


async def test_all_missing_needs_explicit_original_and_catalog_retry(tmp_path, monkeypatch):
    engine, rid, work, *_ = setup(tmp_path, monkeypatch)
    calls = []
    async def catalog(*args, **kwargs):
        calls.append("catalog")
        if len(calls) == 1:
            raise CatalogUnavailable("offline")
        return ROWS
    async def pinned(self, row):
        raise DocumentAcquisitionTimeout("fixture", 1, source_url=row["url"])
    async def answer(q):
        options = q["interaction"]["options"]
        assert [o["value"] for o in options] == ["retry", "original", "pause"]
        return "1" if len(calls) == 1 else "2"
    monkeypatch.setattr(DesignCatalog, "project_candidates", catalog)
    monkeypatch.setattr(DesignAcquisition, "pinned", pinned)
    engine.question_handler = answer
    assert await load_catalog(engine, rid, "UI", "fixture") == ROWS
    saved = {"catalog": ROWS}
    result = await available_materials(engine, rid, "study", saved, nomination(), [], "", work, engine.config.load())
    assert result["source_ids"] == ["project"] and result["original_requested"] and len(result["gaps"]) == 3
    assert engine.store.submitted_answers(rid) == []


def test_bound_review_wire_preserves_missing_reference_and_rejects_unrelated_answers():
    from jsonschema import ValidationError, validate

    from auto_agents_2 import prototype_review_slots as slots
    from auto_agents_2.models import strict_schema
    from auto_agents_2.prototype_review import PrototypeReview, review_basis

    source = {"status": "unavailable"}
    refs = [{"id": "r2"}, {"id": "r1"}]
    visual = {"study_hash": "chosen", "study": {"selection": {"references": refs}}}
    screenshots = [{"viewport": w, "image_artifact": {"kind": "screenshot"}} for w in (390, 1440)]
    basis = review_basis(source, {}, {"identity": "sample"}, screenshots, visual)
    context = {"prototype_review_basis": basis}
    contract = slots.contract(context)
    schema = slots.provider_schema(strict_schema(PrototypeReview), contract)
    slots.verdict_schema(schema, context)
    answer = {"judgment": "advisory", "observation": "Different spacing", "criterion_slots": [],
              "image_refs": list(basis["visual_evidence"])}
    wire = {"answers": {key: {"status": "satisfied", "rationale": "Fits task", "evidence_refs": ["browser"],
                               "findings": []} for key in contract["answers"]},
            "open_concern": "", "summary": "Reviewed",
            "visual_assessment": {dim: dict(answer) for dim in slots.visual_dimensions(context)}}
    note = {"inherited": "Grid visible", "adaptation": "Mobile changes"}
    checks = wire["visual_assessment"]["consistency"]["reference_checks"] = {"r1": note}

    def review():
        emitted = slots.complete_missing(wire, contract)
        validate(emitted, schema)
        canonical = slots.canonical_response(slots.verdict(emitted, context), contract, basis)
        return validate_review(canonical, basis, source)

    with pytest.raises(InvalidPrototypeReview, match="incomplete_design_reference_checks"):
        review()
    checks["r2"] = note
    assert review().approved
    checks["r3"] = note
    with pytest.raises(ValidationError):
        review()


def test_selected_design_needs_actual_images_for_approval():
    from prototype_review_fixtures import prototype_verdict

    from auto_agents_2.prototype_review import review_basis

    inputs = {"status": "unavailable"}
    visual = {"study_hash": "selected", "study": {"selection": {"references": [{"id": "r1"}]}}}
    basis = review_basis(inputs, {}, {"identity": "sample"}, [], visual)
    review = prototype_verdict({"prototype_review_basis": basis})
    with pytest.raises(InvalidPrototypeReview, match="available_images_require_visual_assessment"):
        validate_review(review, basis, inputs)


async def test_shared_preview_imports_only_catalog_frame_and_rechecks_bytes(tmp_path, monkeypatch):
    from auto_agents_2.design_references import StaticPage
    from auto_agents_2.shared_cache import SharedCache

    entry = "https://getdesign.md/first/design-md"
    row = {**ROWS[0], "entry": entry, "pinned_document": {"sha256": "a" * 64}}
    frame = '<iframe src="/design-md/first/preview.html"><button>Unsafe</button></iframe>'
    for address in (entry, "https://unrelated.example.test/first/design-md"):
        page = StaticPage(address)
        page.feed(frame)
        assert "Unsafe" not in "".join(page.parts)
        assert bool(page.catalog_preview) == (address == entry)
    seen = []
    image = b"\x89PNG\r\n\x1a\nfixture"
    async def fetch(self, url):
        seen.append(url)
        return entry, "text/html", frame.encode()

    async def capture(self, url):
        seen.append(url)
        ref = self.engine.artifacts.put(image, "design-reference-image")
        return {"source_url": url, "final_url": url, "image_artifact": ref, "screenshot": "private-path"}

    async def ensure(*args):
        pass

    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr(DesignAcquisition, "capture", capture)
    for number in (1, 2):
        project = tmp_path / str(number)
        project.mkdir()
        engine, rid, work, *_ = setup(project, monkeypatch)
        monkeypatch.setattr(engine, "_ensure_browser", ensure)
        config = engine.config.load()
        config.shared_cache.enabled = True
        config.shared_cache.root = str(tmp_path / "shared")
        write_json(engine.config.path, config.project_file())
        engine.environments.shared = SharedCache(engine.config)
        acquisition = DesignAcquisition(engine, rid, config)
        result = await acquisition.catalog_preview(row, work)
        assert engine.artifacts.bytes(result["image_artifact"]) == image
        if number == 2:
            assert result["cached"] and str(project) in result["screenshot"]
    assert seen == [entry, "https://getdesign.md/design-md/first/preview.html"]
    folder = tmp_path / "shared/catalogs/awesome-design-md/previews"
    assert all(b"private-path" not in path.read_bytes() for path in folder.iterdir())
    (folder / digest(image)).write_bytes(b"changed")
    with pytest.raises(StateConflict):
        await acquisition.catalog_preview(row, work)


async def test_partial_success_and_missing_preview_do_not_discard_document(tmp_path, monkeypatch):
    engine, rid, work, *_ = setup(tmp_path, monkeypatch)
    async def pinned(self, row):
        if row["url"] != URLS[1]:
            raise DocumentAcquisitionTimeout("fixture", 1, source_url=row["url"])
        return acquired_source(engine.artifacts, url=row["url"])

    async def preview(*args):
        raise TimeoutError()

    monkeypatch.setattr(DesignAcquisition, "pinned", pinned)
    monkeypatch.setattr(DesignAcquisition, "catalog_preview", preview)
    saved = {"catalog": [{**r, "entry": "https://getdesign.md/site/design-md"} for r in ROWS]}
    result = await available_materials(engine, rid, "study", saved, nomination(), [], "", work, engine.config.load())
    assert result["source_ids"] == [URLS[1]] and not result["images"] and len(result["gaps"]) == 3
    assert not engine.store.pending(rid)


async def test_nonretryable_named_source_preserves_refusal_and_routes_requirement_change(tmp_path, monkeypatch):
    engine, rid, work, *_ = setup(tmp_path, monkeypatch)
    chosen = nomination(catalog_urls=URLS[:1], required=[{"url": URLS[0], "quote": "Use first"}])
    seen = []

    async def deny(self, row):
        seen.append(row["url"])
        raise ResearchDestinationRejected("example.test")

    async def respond(question):
        if question["interaction"]["kind"] == "choice":
            assert [x["value"] for x in question["interaction"]["options"]] == ["requirements", "pause"]
            return "1"
        return "Use a different catalog source."

    monkeypatch.setattr(DesignAcquisition, "pinned", deny)
    engine.question_handler = respond
    with pytest.raises(Replan) as change:
        await available_materials(engine, rid, "study-refused", {"catalog": ROWS}, chosen,
                                  URLS[:1], "", work, engine.config.load())
    assert change.value.stage == "clarify" and seen == URLS[:1]
    assert [item["answer"] for item in engine.store.submitted_answers(rid)] == ["Use a different catalog source."]


def test_chinese_query_uses_document_facets_without_an_english_path_match():
    from auto_agents_2.design_index import description, profile, search_order

    raw = b"---\nname: Example\ndescription: A video editor\n---\n# Product\nCompact grid for playback."
    hints = {"alpha": {"description": "News"}, "beta": {"description": description(raw), "profile": profile(raw)}}
    assert sorted(hints, key=search_order(hints, "用紧凑网格播放视频")) == ["beta", "alpha"]
    assert hints["beta"]["description"] == "A video editor"


def test_gallery_discloses_previous_original_without_turning_nominations_into_references(tmp_path, monkeypatch):
    from auto_agents_2.prototype_versions import PrototypeGallery

    engine, *_ = setup(tmp_path, monkeypatch)
    study = {"version": 2, "primary": "project", "nomination": nomination().model_dump(),
             "materials": {"images": [], "sources": [], "gaps": [
                 {"source": url, "status": "DocumentAcquisitionTimeout"} for url in URLS[:3]]}}
    ref = engine.artifacts.put(study, "design-study")
    gallery = PrototypeGallery(engine)
    pending = {"visual_study": ref, "spec": {"contracts": {"visual_study": ref["hash"]}}}
    html = gallery.reference_details(pending)
    assert "项目自身设计" in html and "主要参考" not in html and html.count("获取超时") == 3
    pending["spec"]["contracts"]["visual_study"] = "wrong"
    with pytest.raises(StateConflict):
        gallery.reference_details(pending)
