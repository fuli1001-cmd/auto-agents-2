"""Same-source prototype authoring, observation, consent and stage publication."""
from pathlib import Path

from . import design_choices, prototype_actions, prototype_research, prototype_schedule
from . import prototype_versions as versions
from .approvals import prototype_identity
from .candidate_workspace import (
    CandidateRef,
    CandidateSpec,
    WorkspaceAccess,
    execution_scope,
    source_identity_scope,
)
from .design import DesignCatalog
from .design_availability import load_catalog
from .design_direction import selected_documents
from .design_references import selected_proxy
from .errors import PROTOTYPE_BROWSER_INTERRUPTED, AA2Error, ProviderError
from .faults import StateConflict
from .models import DocumentMetadata, ReviewResult
from .prototype_contract import design_selection_feedback
from .prototype_recovery import PENDING as KEY
from .prototype_recovery import (
    REPORT,
    browser_failure,
    declaration_failure,
    declarations,
    require_observation,
    terminal_failure,
)
from .prototype_review import review_valid
from .ui_comparison import PROTOTYPE_WIRE, REFERENCE, ScenarioDeclarationError, bind_scenario_views, enabled
from .util import digest
from .visual_design import UIDesign
from .visual_study import prepare_study
from .workspace import git, tree_hash

MISSING_PAGE_SCOPE = (
    "The prototype source has no HTML pages and prototype_paths grants no paths under design/prototypes/. "
    "Amend the specification to include the affected HTML entry points and required local assets, "
    "then review the revised scope through the requirements coverage gate."
)


def missing_page_scope(paths, source):
    if any(path.rstrip("/") == "design/prototypes" or path.startswith("design/prototypes/") for path in paths):
        return False
    return not any(page.is_file() for page in (source / "design/prototypes").rglob("*.html"))


class CandidatePrototype:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.candidates = engine.authoring.candidates

    @staticmethod
    def browser_report_matches(report, pending, ref, document):
        return (report.get("candidate") == ref.model_dump()
                and report.get("execution_binding") == digest(pending["browser_started"])
                and report.get("source_hash") == pending["fingerprint"]
                and report.get("actions_hash") == digest(document.model_dump()["browser_actions"]))

    def reconcile_version(self, ref, base):
        preserved = self.engine.workspaces.snapshot_candidate(self.candidates, ref)
        merged = self.engine.workspaces.merge_candidate_trees(self.candidates, ref, preserved, base)
        if merged.get("conflicts"):
            raise StateConflict("旧版原型与当前项目基线存在合并冲突，已保留两版")
        return merged

    def accepted_source(self, rid, work, prototype):
        """Resolve original accepted bytes for cached observation and consent."""
        import os

        from .candidate_workspace import SourceSeal
        from .safe_files import directory_fd, regular_file
        from .source_permissions import observed_mode
        refs = prototype.get("document_refs", [])
        if len(refs) != 1 or refs[0].get("path") != REPORT:
            raise StateConflict("Accepted prototype lacks its exact explanation document")
        self.engine.authority.document_text(refs[0])
        seal = SourceSeal.model_validate(self.engine.artifacts.json(refs[0]["seal"]))
        owner = Path(seal.source).parent.parent.name
        data = self.store.get(owner, "workspace-candidate/" + seal.candidate, {})
        ref = CandidateRef.model_validate(data.get("ref", {}))
        self.candidates.verify_seal(ref, ref.seal)
        if (ref.seal != refs[0]["seal"] or data.get("status") not in {"COMMITTED", "INTEGRATED"}
                or data.get("spec", {}).get("stage") != "prototype"
                or self.store.get(owner, "prototype") != prototype
                or owner != rid and self.store.run(owner)["status"] != "SUCCEEDED"):
            raise StateConflict("Prototype reuse lacks its original accepted stage publication")
        receipt = self.engine.artifacts.json(data["acceptance"])
        if self.engine.artifacts.json(receipt["metadata"]) != prototype:
            raise StateConflict("Prototype metadata differs from its private source acceptance")
        for name, entry in seal.entries.items():
            if entry["kind"] != "file" or not (name in {REPORT, "DESIGN.md"} or name.startswith("design/prototypes/")):
                continue
            path = work / name
            with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
                if observed_mode(path, os.fstat(stream.fileno()), seal.version, self.store.root) != entry["mode"] or digest(stream.read()) != entry["hash"]:
                    raise StateConflict("Current prototype bytes or mode differ from their sealed acceptance")
        if prototype_identity(work, prototype.get("browser_actions", [])) != prototype_identity(Path(ref.source), prototype.get("browser_actions", [])):
            raise StateConflict("Current prototype membership differs from its sealed acceptance")
        return ref

    def require_inputs(self, rid, integration, pending):
        if pending.get("visual_study"):
            from . import design_dialogue
            study = pending["visual_study"]
            if study["hash"] != pending["spec"]["contracts"].get("visual_study"):
                raise StateConflict("Prototype design study binding changed")
            design_dialogue.verify(self.store, rid, self.engine.artifacts.json(study))
        variant = pending.get("variant")
        variant_hash = pending["spec"]["contracts"].get("prototype_version")
        if variant_hash or variant:
            if not variant or digest(variant) != variant_hash:
                raise StateConflict("Prototype version no longer matches its candidate contract")
            if variant.get("design_choice"):
                design_choices.require(self.engine, rid, variant)
            elif variant.get("feedback_question"):
                question = self.store.question(variant["feedback_question"])
                if (not question or question["run_id"] != rid or question["superseded"]
                        or question["key"] != f"prototype-version/{variant['question']}/feedback"
                        or question["answer"] != variant["feedback"]):
                    raise StateConflict("Prototype version lost the original feedback for this revision")
        expected = pending["authority_sources"]
        if pending.get("phase") == "awaiting_answers":
            previous = {row["id"]: row for row in pending["question_answers_before"]}
            current = self.store.submitted_answers(rid)
            now = {row["id"]: row for row in current}
            if (any(now.get(key) != row for key, row in previous.items())
                    or any(row["artifact_hash"] != digest(pending["document"])
                           or row["prompt"] != pending["question_prompts"].get(row["key"])
                           for key, row in now.items() if key not in previous)):
                raise StateConflict("Unrelated submitted answers changed while the prototype awaited its exact questions")
            expected = {**expected, "authority/submitted-answers": digest(current)}
        if (self.engine.authority.identity(rid) != expected
                or digest(self.store.get(rid, "provider_research")) != pending["research"]
                or digest(self.store.get(rid, "ui_design/brief")) != pending["brief"]):
            raise StateConflict("Prototype specification, answers, research or authority changed; preserve the candidate")
        ref = CandidateRef.model_validate(pending["candidate"]) if pending.get("candidate") else None
        if ref:
            self.candidates.verify_seal(ref, ref.seal)
            handoff = self.candidates.record(ref).get("handoff_receipt")
            if handoff and handoff.get("status") == "completed":
                self.engine.workspaces.handoff_candidate(self.candidates, ref, integration)
                return
        if (git(integration, "rev-parse", "HEAD") != pending["base"]
                or tree_hash(integration) != pending["baseline_hash"]):
            raise StateConflict("Prototype integration baseline changed; retain both source versions")

    async def sources(self, rid, document, pending):
        from .engine import Replan
        visual = UIDesign(self.store, self.engine.artifacts)
        prior = {row["url"]: row for row in (visual.sources(rid) or {}).get("sources", [])}
        choices = {row["url"] for row in pending["design_candidates"]}
        selected = [row for row in document.sources if row.url in choices | set(prior)]
        study = self.engine.artifacts.json(pending["visual_study"]) if pending.get("visual_study") else {}
        if study.get("selection"):
            expected = set(selected_documents(study))
            if choices != expected:
                raise StateConflict("Prototype references differ from the frozen direction")
            if not expected <= {row.url for row in selected}:
                raise Replan("prototype", "Cite all primary and supporting DESIGN.md sources in the chosen direction.")
        if choices and (not selected or ("visual_study" in pending and not choices.intersection(r.url for r in selected))):
            raise Replan("prototype", "Cite the chosen pinned DESIGN.md candidate URL before producing a new design")
        selections = [row.model_dump() for row in document.design_selection]
        if (selected or "visual_study" in pending) and (len({row["url"] for row in selections}) != len(selections)
                         or {row["url"] for row in selections} != {row.url for row in selected}):
            raise Replan("prototype", design_selection_feedback({row.url for row in selected}, selections, choices))
        if "visual_study" in pending:
            prior.update({row["url"]: row for row in study["materials"]["sources"]})
        fresh = [row for row in selected if row.url not in prior]
        acquired = await self.engine._research_service(rid).verify(fresh) if fresh else []
        available = {**prior, **{row["url"]: row for row in acquired}}
        retrieved = ([{**available[row.url], **row.model_dump()} for row in selected]
                     if selected else list((visual.sources(rid) or {}).get("sources", [])))
        if retrieved:
            roles = {item["url"]: item["role"] for item in study.get("selection", {}).get("references", [])}
            for row in retrieved:
                if row["url"] in roles:
                    row["design_role"] = roles[row["url"]]
            retrieved = visual.retain(rid, retrieved, selections=selections,
                origin={"prototype_candidate": digest(document.model_dump()),
                        **({"selection": study["selection"]} if study.get("selection") else {}),
                        "brief": self.store.get(rid, "ui_design/brief")})["sources"]
        return retrieved

    async def prepare(self, rid, integration, specification, assessment, context, original, *,
                      defer_human=False, frozen_design_candidates=None):
        with versions.PrototypeGallery(self.engine) as gallery:
            while True:
                try:
                    return await self._prepare(rid, integration, specification, assessment, context, original,
                        defer_human=defer_human, frozen_design_candidates=frozen_design_candidates, gallery=gallery)
                except versions.VersionChanged:
                    continue

    async def _prepare(self, rid, integration, specification, assessment, context, original, *,
                       defer_human, frozen_design_candidates, gallery):
        from .engine import Replan, is_prototype_approval
        engine, candidates = self.engine, self.candidates
        pending = self.store.get(rid, KEY, {})
        if pending and pending.get("output_protocol") != "workspace-files-v1":
            raise StateConflict("New prototype entry cannot consume a historical JSON operation")
        if not pending:
            paths = specification.prototype_paths
            prior = git(integration, "ls-tree", "-r", "--name-only", self.store.get(rid, "baseline"),
                        "--", "design/prototypes")
            if not paths and prior:
                raise Replan("clarify", "Existing prototypes require explicit prototype_paths")
            if any(not (p == "DESIGN.md" or p.startswith("design/prototypes/")) for p in paths):
                raise Replan("clarify", "prototype_paths must refer only to prototype pages or DESIGN.md")
            paths = paths or ["design/prototypes", "DESIGN.md"]
            if specification.visual_brief and specification.visual_brief.design_update == "required" and "DESIGN.md" not in paths:
                raise Replan("clarify", "Required DESIGN.md synchronization needs formal prototype_paths revision")
            request = dict(context)
            request.pop("controller_prototype_repair", None)
            cfg = engine.config.load()
            if enabled(self.store, rid):
                request["controller_ui_scenarios"] = PROTOTYPE_WIRE
            base = engine.workspaces.checkpoint(integration, f"refs/aa2/{rid}/stage-input/prototype",
                                                "aa2: accepted prototype inputs")
            parent, parent_sync, scenario_repair = None, None, None
            generation = self.store.run(rid)["data"].get("replans", 0) - 1
            history_key = f"recovery/gate-history/{generation}"
            history = self.store.get(rid, history_key, {})
            previous = history.get("checkpoints", {}).get(KEY, {})
            catalog = versions.current(self.store, rid)
            variant = catalog.get("intent")
            if catalog["active"] in catalog["versions"]:
                # A formal stage return revises the last displayed version.
                # Keep that exact reviewed version available in the catalog.
                ancestor = catalog["active"]
                name = versions.next_version(catalog["versions"], ancestor)
                variant = {"name": name, "parent": ancestor, "feedback": "", "replans": generation}
                catalog = {**catalog, "active": name, "intent": variant}
            initialization = None
            starting = variant and variant["replans"] == generation + 1
            if variant:
                request["prototype_version"] = variant
            if starting:
                if variant.get("design_choice"):
                    design_choices.require(engine, rid, variant)
                for field in ("feedback", "controller_feedback", "controller_prototype_reentry",
                              "previous_prototype", "controller_browser_report"):
                    request.pop(field, None)
                request["controller_feedback"] = (
                    "Revise the specified parent according to prototype_version.feedback. Preserve unrelated behaviour."
                    if variant["parent"] else
                    "Independently design a complete prototype from the accepted requirements and project baseline. "
                    "Use the requested direction in prototype_version.feedback when supplied. "
                    "Explain the new layout or workflow and the reason for the chosen design reference in the summary.")
                previous = {}
                if variant["parent"]:
                    snapshot = engine.artifacts.json(catalog["versions"][variant["parent"]]["snapshot"])
                    previous = snapshot["pending"]
                    ref = CandidateRef.model_validate(previous["candidate"])
                    candidates.verify_seal(ref, ref.seal)
                    if previous["base"] != base:
                        initialization = self.reconcile_version(ref, base)
                    parent, parent_sync = previous["candidate"], previous.get("design_application")
                    request["previous_prototype"] = previous["document"]
            elif previous.get("output_protocol") == "workspace-files-v1":
                from .prototype_reentry import PrototypeReentry
                reentry = PrototypeReentry(engine)
                feedback = self.store.get(rid, "replan_feedback", {})
                if not reentry._transition(rid, integration, history, generation, feedback):
                    raise StateConflict("Prototype inheritance requires its exact completed gate-reset authorization")
                inherited = reentry._candidate(history_key, history, [])
                previous_ref = CandidateRef.model_validate(inherited["candidate"])
                from .prototype_scope_reassessment import restore
                if restore(self, rid, integration, generation, history, inherited, previous, assessment):
                    return await self.prepare(rid, integration, specification, assessment, context, original,
                                              defer_human=defer_human, frozen_design_candidates=frozen_design_candidates)
                if candidates.record(previous_ref)["baseline"]["commit"] == base:
                    parent, parent_sync = previous_ref.model_dump(), previous.get("design_application")
                    returned = history["pending"]
                    issue = returned.get("prototype_failure", {})
                    if issue.get("document_only"):
                        if previous.get("authority_sources") != engine.authority.identity(rid):
                            raise StateConflict("Prototype scenario repair lost its original authority sources")
                        require_observation(engine, rid, returned, previous, assessment)
                        scenario_repair = {key: digest(previous["document"].get(key))
                                           for key in ("browser_actions", "sources", "design_selection")}
                        request["controller_feedback"] = (issue["detail"] + " Repair the declaration in " + REPORT
                            + " only. Preserve the parent pages, styles, assets, source selections and all browser actions.")
                elif (not previous.get("integrated") and feedback["stage"] in {"clarify", "provider_research"}
                      and any(row["candidate"] == previous_ref.id for row in catalog["versions"].values())):
                    initialization = self.reconcile_version(previous_ref, base)
                    parent, parent_sync = previous_ref.model_dump(), previous.get("design_application")
                elif not previous.get("integrated") and not (
                        feedback["stage"] == "clarify" and feedback["reason"] == MISSING_PAGE_SCOPE
                        and missing_page_scope(previous["spec"]["allowed_paths"], Path(previous_ref.source))):
                    raise StateConflict("Retained prototype needs explicit baseline reconciliation before inheritance")
            if not starting and (self.store.get(rid, "replan_feedback") or {}).get("stage") == "prototype":
                from .clause_migration import ensure_at_boundary
                await ensure_at_boundary(engine, rid, assessment, "prototype", archive_checked=True)
            if missing_page_scope(paths, Path(parent["source"]) if parent else integration):
                engine._replan_contract(rid, "prototype_scope", False)
                raise Replan("clarify", MISSING_PAGE_SCOPE)
            if (starting and parent and previous["authority_sources"] == engine.authority.identity(rid)
                    and previous["brief"] == digest(self.store.get(rid, "ui_design/brief"))
                    and previous["base"] == base):
                for field in ("design_baseline", "design_candidates"):
                    if field in previous["request"]:
                        request[field] = previous["request"][field]
            elif (integration / "DESIGN.md").is_file() and not (starting and not parent and
                    specification.visual_brief and specification.visual_brief.design_update == "required"):
                request["design_baseline"] = (integration / "DESIGN.md").read_text()
            else:
                if frozen_design_candidates is not None:
                    request["design_candidates"] = frozen_design_candidates
                elif specification.visual_brief:
                    rows = await load_catalog(
                        engine, rid, original, [base, assessment, engine.authority.identity(rid), variant, original])
                    request["design_candidates"] = rows or []
                    if rows is None:
                        request["design_catalog_unavailable"] = True
                else:
                    request["design_candidates"] = await DesignCatalog.project_candidates(
                        engine.environments.shared, engine.resources, engine.sandbox, rid, original, proxy=selected_proxy(cfg))
            user_revision = (starting and parent and not initialization and variant.get("question")
                             and variant.get("feedback_question") and (previous.get("review") or {}).get("approved") is True)
            study_ref = None
            if specification.frontend and specification.ui_changes and specification.visual_brief:
                # A full-page correction inherits the already selected direction when its
                # authorized parent, brief and requirements still have the same identity.
                prior_study = previous.get("visual_study") if parent else None
                same_inputs = (previous.get("authority_sources") == engine.authority.identity(rid)
                               and previous.get("research") == digest(self.store.get(rid, "provider_research"))
                               and previous["request"].get("design_baseline") == request.get("design_baseline")
                               and previous.get("brief") == digest(self.store.get(rid, "ui_design/brief"))
                               and previous.get("spec", {}).get("contracts", {}).get("specification") == digest(assessment))
                if scenario_repair and prior_study and not same_inputs:
                    raise StateConflict("Prototype scenario repair lost its original visual inputs")
                selected_option = variant.get("design_choice") if starting else None
                if selected_option and (prior_study != selected_option["study"] or not same_inputs):
                    raise StateConflict("原版本的设计方案或需求已变化，不能套用旧选择。")
                if prior_study and same_inputs:
                    if previous["spec"]["contracts"].get("visual_study") != prior_study["hash"]:
                        raise StateConflict("Inherited visual direction lost its candidate binding")
                    study_ref = prior_study
                    study = engine.artifacts.json(study_ref)
                    analysis_gaps = [f for f in (previous.get("review") or {}).get("findings", [])
                                     if f["kind"] == "evidence_gap" and f["owner"] == "prototype"
                                     and (f["criterion_id"] == "stage:interaction_scope" or
                                          (f["criterion_id"].startswith("interaction:")
                                           and f["requested_capability"] == "source_inspection"))]
                    if selected_option:
                        study = design_choices.apply(study, selected_option["selection"])
                        study_ref = engine.artifacts.put(study, "design-study")
                        if "direction_candidates" in study:
                            request["design_candidates"] = study["direction_candidates"]
                    elif (starting and variant.get("feedback") or analysis_gaps) and not scenario_repair:
                        revision_parent = None
                        if user_revision and not analysis_gaps:
                            prior = previous.get("variant") or {}
                            revision_parent = {"name": variant["parent"], "study_hash": prior_study["hash"],
                                               "feedback": prior.get("feedback", ""),
                                               "feedback_question": prior.get("feedback_question")}
                        study = await prepare_study(engine, rid, integration, base, assessment, request,
                                                    cfg, inherited=study, analysis_gaps=analysis_gaps,
                                                    revision_parent=revision_parent)
                        study_ref = engine.artifacts.put(study, "design-study")
                else:
                    study = await prepare_study(engine, rid, integration, base, assessment, request,
                                                engine.config.load(), compare=defer_human)
                    study_ref = engine.artifacts.put(study, "design-study")
                choices = [row for url in selected_documents(study)
                           for row in request.get("design_candidates", []) if row["url"] == url]
                request["design_candidates"] = choices
            sequence = self.store.get(rid, "author-sequence/prototype", 0) + 1
            # A selected version is a different authority from an automatic gate return.
            # The ordinary ticket rechecks the snapshot, both answers and inherited seal.
            action_parent = {}
            if (user_revision and previous["document"].get("browser_actions")
                    and previous["document"].get("document_refs")):
                action_parent["prototype_action_parent"] = digest(previous["document"])
            if parent and not starting and not scenario_repair and history["pending"]["stage"] == "prototype":
                focus = prototype_actions.repair_focus(previous, history["pending"]["reason"], engine.artifacts)
                if focus:
                    request["controller_prototype_repair"] = focus
            spec = CandidateSpec.for_run(self.store, run=rid, operation="prototype", stage="prototype", purpose="prototype",
                generation=sequence, allowed_paths=[*paths, REPORT], sensitive_paths=engine.config.load().sensitive_paths,
                contracts={"specification": digest(assessment), "authority": digest(engine.authority.identity(rid)),
                           **action_parent,
                           **({"prototype_version": digest(variant)} if variant else {}),
                           **({"prototype_scenario_repair": digest(scenario_repair)} if scenario_repair else {}),
                           **({"visual_study": study_ref["hash"]} if study_ref else {})})
            pending = {"output_protocol": "workspace-files-v1", "identity": digest([
                assessment, self.store.get(rid, "baseline"), self.store.get(rid, "replan_feedback")]),
                "spec": spec.model_dump(), "base": base, "baseline_hash": tree_hash(integration),
                "integration": str(integration), "request": request, "authority_sources": engine.authority.identity(rid),
                "research": digest(self.store.get(rid, "provider_research")),
                "brief": digest(self.store.get(rid, "ui_design/brief")),
                **({"visual_study": study_ref} if study_ref else {}),
                "design_candidates": request.get("design_candidates", []), "followup": 0,
                "parent": parent, "parent_design_application": parent_sync,
                **({"variant": variant} if variant else {}),
                **({"version_initialization": initialization} if initialization else {}),
                **({"scenario_repair": scenario_repair} if scenario_repair is not None else {}),
                "refreshed_question_hash": self.store.get(rid, "prototype/legacy-successor", {}).get("refresh_hash")}
            if parent:
                pending["browser_baseline"] = prototype_schedule.route_digests(previous["document"]["browser_actions"])
            self.store.checkpoints(rid, {KEY: pending, "author-sequence/prototype": sequence,
                                         **({versions.CATALOG: catalog} if variant else {})})
        if change := versions.answered_requirement_change(self.store, rid, pending):
            stage, note, answers_hash = change
            expected = {**pending["authority_sources"], "authority/submitted-answers": answers_hash}
            self.require_inputs(rid, integration, {**pending, "authority_sources": expected})
            raise Replan(stage, note, diagnostic="prototype_user_feedback")
        self.require_inputs(rid, integration, pending)
        input_candidate = pending.get("candidate") or pending.get("parent")
        source = Path(input_candidate["source"]) if input_candidate else integration
        if missing_page_scope(pending["spec"]["allowed_paths"], source):
            if input_candidate and not pending.get("candidate"):
                ref = CandidateRef.model_validate(input_candidate)
                candidates.verify_seal(ref, ref.seal)
            engine._replan_contract(rid, "prototype_scope", False)
            raise Replan("clarify", MISSING_PAGE_SCOPE)
        if pending.get("phase") == "answered":
            if pending["followup"] >= 2:
                raise StateConflict("Prototype still has unresolved questions; retain its candidates and answers")
            old = dict(pending)
            sequence = self.store.get(rid, "author-sequence/prototype", 0) + 1
            pending = {**pending, "spec": {**pending["spec"], "generation": sequence,
                "contracts": {**pending["spec"]["contracts"], "authority": digest(pending["authority_sources"])}},
                "parent": pending["candidate"], "request": pending["followup_context"],
                "followup": pending["followup"] + 1, "phase": "prepared"}
            for name in ("candidate", "document", "followup_context", "version_initialization", "timeout_retry"):
                pending.pop(name, None)
            self.store.checkpoints(rid, {"candidate/prototype-history/" + digest(old): old,
                KEY: pending, "author-sequence/prototype": sequence})
        if not pending.get("document"):
            from .prototype_interruption import recover, require_successor

            pending = await recover(self, rid, pending)
            while True:
                require_successor(engine, rid, pending)
                try:
                    outcome = await engine.authoring.generate(CandidateSpec.model_validate(pending["spec"]), pending["base"],
                        pending["request"], parent=CandidateRef.model_validate(pending["parent"]) if pending.get("parent") else None,
                        initialization=pending.get("version_initialization"))
                    break
                except ProviderError:
                    successor = await recover(self, rid, pending)
                    if successor is pending:
                        raise
                    pending = successor
            ref = outcome.candidate_ref
            seal = candidates.verify_seal(ref, ref.seal)
            document = outcome.metadata.model_copy(update={"output_protocol": "workspace-files-v1",
                "document_refs": [candidates.document(ref, REPORT).model_dump()] if REPORT in seal.entries else []})
            pending.update(candidate=ref.model_dump(), document=document.model_dump(), phase="sealed")
            self.store.checkpoint(rid, KEY, pending)
        self.require_inputs(rid, integration, pending)
        ref = CandidateRef.model_validate(pending["candidate"])
        document = DocumentMetadata.model_validate(pending["document"])
        if pending.get("refreshed_question_hash") and not pending.get("questions_refreshed"):
            for question in self.store.pending(rid):
                if (question["key"].startswith("prototype-clarification/")
                        and question["artifact_hash"] == pending["refreshed_question_hash"]):
                    self.store.supersede_questions(rid, question["key"])
            pending["questions_refreshed"] = True
            self.store.checkpoint(rid, KEY, pending)
        work, data = Path(ref.source), candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            scenario_repair = pending.get("scenario_repair")
            repair_contract = data["spec"]["contracts"].get("prototype_scenario_repair")
            if repair_contract or scenario_repair:
                seal = candidates.verify_seal(ref, ref.seal)
                if (not scenario_repair or repair_contract != digest(scenario_repair) or data.get("parent") != pending["parent"]
                        or any(row["path"] != REPORT for row in seal.author_delta)
                        or any(digest(pending["document"].get(key)) != expected
                               for key, expected in scenario_repair.items())):
                    raise StateConflict("Prototype scenario repair changed files or metadata outside its declaration")
            if data["status"] == "AUTHOR_SEALED":
                candidates.precheck(ref)
            if candidates.record(ref)["status"] == "PRECHECKED":
                await engine.authoring.review_protection(ref, pending["request"])
            genuine = [q for q in document.questions if not is_prototype_approval(q)]
            if genuine or document.questions and not document.document_refs:
                if pending.get("phase") != "awaiting_answers":
                    from .interaction import question_text
                    pending.update(phase="awaiting_answers", question_answers_before=self.store.submitted_answers(rid),
                        question_prompts={f"prototype-clarification/{i}": question_text(q if isinstance(q, str) else q.prompt)
                                          for i, q in enumerate(genuine)})
                    self.store.checkpoint(rid, KEY, pending)
                answers = await engine._questions(rid, "prototype-clarification", genuine, digest(document.model_dump()), work=work)
                self.require_inputs(rid, integration, pending)
                # Genuine answers are the only permitted input change at this boundary.
                current = engine.authority.identity(rid)
                if any(v != current[k] for k, v in pending["authority_sources"].items() if k != "authority/submitted-answers"):
                    raise StateConflict("Prototype authority changed while answering its questions")
                pending.update(phase="answered", authority_sources=current,
                    followup_context={**pending["request"], "prototype_answer": answers,
                        "previous_prototype": document.model_dump(),
                        "controller_feedback": (pending["request"]["controller_feedback"] if scenario_repair else
                            "Write the complete prototype files. Only the controller requests human approval.")})
                self.store.checkpoint(rid, KEY, pending)
                return await self.prepare(rid, integration, specification, assessment, context, original,
                    defer_human=defer_human, frozen_design_candidates=frozen_design_candidates)
            if not document.document_refs:
                raise Replan("prototype", "Write the complete prototype explanation document in its candidate")
            if "retrieved" not in pending:
                pending["retrieved"] = await self.sources(rid, document, pending)
                self.store.checkpoint(rid, KEY, pending)
            self.require_inputs(rid, integration, pending)
            from .prototype_design import PrototypeDesign
            PrototypeDesign(engine).record_candidate(rid, work, assessment, pending)
            if specification.visual_brief and specification.visual_brief.design_update == "required":
                if not pending.get("design_application"):
                    raise Replan("prototype", "Synchronize DESIGN.md with the accepted visual brief in this candidate")
            pending["fingerprint"] = engine._prototype_hash(work)
            self.store.checkpoint(rid, KEY, pending)
            engine._replan_contract(rid, "prototype_scope", True)
            if pending.get("report") and pending.get("browser_version") != engine.browser_check_version():
                old = engine.artifacts.json(pending["report"])
                if (not self.browser_report_matches(old, pending, ref, document)
                        or old.get("version") != pending.get("browser_version")):
                    raise StateConflict("Cannot refresh a browser report belonging to another prototype")
                pending["version_reassessment"] = digest([pending["report"], engine.browser_check_version()])
                retained = engine.artifacts.put(pending, "prototype-observation-history")
                for field in ("browser_started", "report", "visuals", "review", "ui_reference", "research_reassessment"):
                    pending.pop(field, None)
                self.store.checkpoints(rid, {KEY: pending, "prototype_browser_report": None,
                    "recovery/prototype-observation/" + retained["hash"]: retained})
            scenarios = None
            if "report" not in pending and not pending.get("browser_started"):
                if "controller_ui_scenarios" in pending["request"]:
                    scenarios = self._scenario_declarations(pending, specification)
                if issue := terminal_failure(pending):
                    engine._replan_evidence(rid, "prototype-browser", {}, comparable=False,
                                            source_hash=pending["fingerprint"])
                    raise Replan("prototype", issue["detail"], diagnostic=issue["code"], prototype_failure=issue)
            if "report" not in pending:
                report = None
                if pending.get("browser_started"):
                    retained = self.store.get(rid, "prototype_browser_report")
                    report = engine.artifacts.json(retained) if retained else {}
                    if (not self.browser_report_matches(report, pending, ref, document)
                            or (report.get("failure_kind") not in PROTOTYPE_BROWSER_INTERRUPTED
                                and report.get("version") != engine.browser_check_version())):
                        raise StateConflict("Prototype browser observation was interrupted without its exact receipt; reconcile before retry")
                if report is None or report.get("failure_kind") in PROTOTYPE_BROWSER_INTERRUPTED:
                    binding = candidates.execution_binding(ref, [])
                    def start_observation():
                        pending["browser_started"] = binding.model_dump()
                        if report and report.get("failure_kind") != "browser_startup":
                            # A previously acknowledged failure is not a completion receipt for this retry.
                            self.store.checkpoints(rid, {KEY: pending, "prototype_browser_report": None})
                        else:
                            self.store.checkpoint(rid, KEY, pending)
                    delta = engine.artifacts.json(ref.seal)["author_delta"]
                    with execution_scope(binding, candidates), prototype_schedule.for_candidate(pending, delta):
                        report = await engine._prototype_browser_report(rid, work, document, before_observation=start_observation)
                self.require_inputs(rid, integration, pending)
                pending.update(report=engine.artifacts.put(report, "prototype-browser"),
                    visuals=report["results"], browser_version=report["version"])
                self.store.checkpoint(rid, KEY, pending)
            report = engine.artifacts.json(pending["report"])
            if not self.browser_report_matches(report, pending, ref, document):
                raise StateConflict("Browser observation belongs to a different prototype candidate")
            issue = browser_failure(pending, report)
            if issue:
                raise Replan("prototype", report["error"], diagnostic=issue["code"], prototype_failure=issue)
            engine._require_prototype_browser_result(report)
            actions = document.model_dump()["browser_actions"]
            binding = prototype_identity(work, actions)
            if not engine.approvals.browser_report_current(report, binding, actions, engine.browser_check_version(),
                    expected_routes=engine.approvals.routes(work, actions)):
                raise StateConflict("Prototype browser evidence is stale or incomplete")
            reference = None
            if "controller_ui_scenarios" in pending["request"]:
                if scenarios is None:
                    scenarios = self._scenario_declarations(pending, specification)
                try:
                    reference = bind_scenario_views(scenarios, pending["visuals"], binding["identity"])
                except StateConflict:
                    raise
                except AA2Error as error:
                    raise Replan("prototype", str(error)) from error
                if pending.get("ui_reference") not in (None, reference):
                    raise StateConflict("The reviewed UI comparison scenarios changed")
                pending["ui_reference"] = reference
                self.store.checkpoint(rid, KEY, pending)
            if pending.get("scope_reassessment"):
                from .clause_migration import ensure
                await ensure(engine, rid, assessment)
            basis, source = engine.approvals.review_inputs(rid, work, actions, pending["visuals"])
            pending, previous = prototype_research.resume(engine, rid, pending, basis, source)
            if "review" not in pending:
                from .ordinary_provider_ticket import prototype_review_source
                from .prototype_rereview import operation_for
                review_context = {"specification": assessment, "prototype": document.model_dump(),
                    "review_kind": "prototype", "design_evidence": pending["retrieved"],
                    "browser_evidence": pending["visuals"], "controller_browser_report": report,
                    "project": engine.contexts.build(work)}
                if previous:
                    review_context["feedback"] = {"previous_rejection": previous,
                        "instruction": "Reassess the previous concerns against the accepted documentary research "
                                       "and the current prototype. Preserve all outstanding requirements."}
                if reference:
                    review_context["ui_reference"] = reference
                    review_context["controller_ui_scenarios"] = (
                        "Check that scenarios cover material affected UI states and that actual browser assertions "
                        "support the declared synthetic fixture. Report deficiencies against accepted requirements.")
                access = WorkspaceAccess(mode="read_only", purpose="prototype_review", candidate=ref, input_seal=ref.seal)
                operation = await operation_for(self, pending, review_context, access)
                with prototype_review_source(self.store, ref, pending, review_context, operation=operation):
                    review = await engine._invoke("review", review_context, ReviewResult, work, rid, operation, fresh=True,
                                                  interactive_retry=False, workspace_access=access)
                pending["review"] = review.model_dump()
                self.store.checkpoint(rid, KEY, pending)
            self.require_inputs(rid, integration, pending)
            if not review_valid(pending["review"], basis, source):
                raise StateConflict("Prototype independent review lost its exact source and observation binding")
            if not pending["review"]["approved"]:
                from .prototype_review import PrototypeReview
                engine._prototype_rejection(PrototypeReview.model_validate(pending["review"]))
            if defer_human:
                await engine._record_prototype_approval(rid, work, document, pending["review"], pending["visuals"], defer_human=True)
                return document, pending["retrieved"]
            human = engine.approvals.human(rid, work, actions, search_history=False)
            if human is None or human["run_id"] != rid:
                await versions.choose(engine, rid, pending, binding["identity"], gallery)
                human = engine.approvals.human(rid, work, actions, search_history=False)
            self.require_inputs(rid, integration, pending)
            updates = engine.approvals.publication(rid, work, actions, human, pending["review"], pending["visuals"],
                                                  engine.browser_check_version())
            stage_data = {**document.model_dump(), "verified_sources": [
                {k: v for k, v in row.items() if k != "excerpt"} for row in pending["retrieved"]]}
            if not candidates.record(ref).get("acceptance"):
                for name, value in (("prototype_review", pending["review"]), ("browser_checks", report),
                                    ("human_approval", human)):
                    candidates.retain_gate(ref, name, [engine.artifacts.put(value, name)], passed=True)
                candidates.accept(ref, stage_data)
            engine.workspaces.accept_candidate(candidates, ref, candidates.record(ref)["acceptance"], "aa2: accepted prototype")
            self.require_inputs(rid, integration, pending)
            engine.workspaces.handoff_candidate(candidates, ref, integration)
            updates.update({"prototype": stage_data, KEY: {**pending, "integrated": True}})
            if reference is not None:
                updates[REFERENCE] = reference
            self.store.publish_candidate_stage(rid, "prototype", pending, candidates.record(ref),
                                               pending["authority_sources"], updates,
                                               publication=versions.publication(self.store, rid, pending))
            context["prototype_approval"] = engine.approvals.context(updates["prototype_approval"], actions=actions)
            return document, pending["retrieved"]

    def _scenario_declarations(self, pending, specification):
        from .engine import Replan

        try:
            return declarations(self.engine, pending, [row.id for row in specification.requirements])
        except ScenarioDeclarationError as error:
            if "report" not in pending:
                self.engine._replan_evidence(pending["spec"]["run"], "prototype-browser", {},
                                             comparable=False, source_hash=pending["fingerprint"])
            raise Replan("prototype", str(error), diagnostic="prototype_scenario_declaration",
                         prototype_failure=declaration_failure(pending, error)) from error
