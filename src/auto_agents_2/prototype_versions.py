"""User-visible prototype revisions and their checked, immutable preview inputs."""
from contextlib import ExitStack
from html import escape
from pathlib import Path
from threading import Lock
from urllib.parse import quote

from . import design_choices, design_gallery
from .candidate_workspace import CandidateRef, execution_scope
from .design import PreviewServer
from .faults import StateConflict
from .interaction import choice_spec
from .prototype_recovery import PENDING
from .review_authority import source_identity
from .util import atomic_write, digest

CATALOG = "prototype-versions"
APPROVAL = "prototype-approval"


class VersionChanged(Exception):
    """Resume preparation outside the previous candidate's execution scope."""


def next_version(versions, parent=None):
    if parent:
        family = parent.rstrip("0123456789")
        number = max(int(v[len(family):]) for v in versions if v.rstrip("0123456789") == family)
        return family + str(number + 1)
    number = len({v.rstrip("0123456789") for v in versions}) + 1
    family = ""
    while number:
        number, digit = divmod(number - 1, 26)
        family = chr(65 + digit) + family
    return family + "1"


def current(store, rid):
    catalog = store.get(rid, CATALOG)
    if catalog and not catalog.get("selected"):
        return catalog
    return {"active": "A1", "versions": {}}


def archive(engine, rid, pending, binding):
    catalog = current(engine.store, rid)
    label = catalog["active"]
    snapshot = engine.artifacts.put({
        "pending": pending, "sources": engine.store.get(rid, "ui_design/sources"),
        "source_inheritance": engine.store.get(rid, "ui_design/source-inheritance"),
    }, "prototype-version")
    row = {"snapshot": snapshot, "identity": binding, "candidate": pending["candidate"]["id"],
           "parent": (pending.get("variant") or {}).get("parent"),
           "summary": pending["document"]["summary"]}
    if pending.get("variant", {}).get("question"):
        row["requested_by"] = pending["variant"]["question"]
    if catalog["versions"].get(label) != row:
        catalog = {**catalog, "versions": {**catalog["versions"], label: row}}
        engine.store.checkpoint(rid, CATALOG, catalog)
    return catalog


def answered_requirement_change(store, rid, pending):
    """Recover the exact global feedback saved before the controller returned to clarify."""
    expected = pending["authority_sources"]["authority/submitted-answers"]
    answers = store.submitted_answers(rid)
    if not answers or digest(answers) == expected or not pending.get("review", {}).get("approved"):
        return None
    feedback = answers[-1]
    if digest(answers[:-1]) != expected:
        return None
    identity = digest([pending["fingerprint"], digest(pending["document"]["browser_actions"])])
    if identity != feedback["artifact_hash"]:
        return None
    with store.connect() as db:
        row = db.execute("SELECT * FROM questions WHERE run_id=? AND key=? AND artifact_hash=? "
                         "AND superseded=0 AND answer IS NOT NULL", (rid, APPROVAL, identity)).fetchone()
    if row:
        question = store._question(row)
        if feedback["key"] not in {"prototype-feedback", "prototype-requirements/" + question["id"]}:
            return None
        for option in question["interaction"].get("options", []):
            if option["key"] == question["answer"] and option["value"] in {"requirements", "reject"}:
                return ("clarify" if option["value"] == "requirements" else "prototype"), feedback["answer"], digest(answers)
    return None


class PrototypeGallery(ExitStack):
    """Keep previews usable between decisions. Start each isolated origin on first visit."""

    def __init__(self, engine):
        super().__init__()
        self.engine = engine
        self.root = None
        self.index = None
        self.links = {}
        self.servers = {}
        self.sections = {}
        self.lock = Lock()
        self.closed = False

    def __exit__(self, *exc):
        with self.lock:
            self.closed = True
        return super().__exit__(*exc)

    def open_page(self, link):
        with self.lock:
            if self.closed or link not in self.links:
                return None
            ref, relative = self.links[link]
            if ref.id not in self.servers:
                candidates = self.engine.authoring.candidates
                with execution_scope(candidates.execution_binding(ref, []), candidates):
                    server = self.enter_context(PreviewServer(Path(ref.source) / "design/prototypes"))
                self.servers[ref.id] = server
            return self.servers[ref.id].url + quote(relative)

    def reference_details(self, pending):
        """Render only the archived study of this version. Never fetch remote gallery content."""
        from .design_availability import gap_message, label
        from .visual_design import UIDesign

        ref = pending.get("visual_study")
        if not ref:
            return "<p>此版本没有封存的视觉选型记录。</p>"
        if ref["hash"] != pending["spec"]["contracts"].get("visual_study"):
            raise StateConflict("Prototype gallery lost its frozen visual study")
        artifacts = self.engine.artifacts
        study = artifacts.json(ref)
        materials = study["materials"]
        docs = {r["url"]: r for r in materials["sources"]}
        images = {r.get("catalog_url", r["source_url"]): r for r in materials["images"]}
        selection = study.get("selection", {})
        chosen = selection.get("references", [])
        if not chosen and study["primary"] != "project":
            chosen = [{"role": "primary", "url": study["primary"],
                       "adaptation": study.get("nomination", {}).get("reason", "")}]
        checks = {item["source"]: item for row in (pending.get("review", {}).get("visual_assessment") or [])
                  for item in row.get("reference_checks", [])}
        lines = [design_gallery.decisions(self, study), "<h3>设计依据</h3>"]
        if not chosen:
            lines.append("<p><strong>项目自身设计</strong> · " + escape(study.get("reason") or
                         "此版本未采用外部主参考。") + "</p>")
        for item in chosen:
            url = item["url"]
            role = "主要参考" if item["role"] == "primary" else "辅助参考"
            links = []
            if url in docs:
                source = UIDesign(self.engine.store, artifacts)._source(docs[url])
                body = source["retrieval"]["artifact"]
                name = body["hash"] + ".txt"
                atomic_write(self.root / name, artifacts.bytes(body))
                links.append(f'<a href="{name}">设计文档 · {escape(source["pinned_revision"][:10])}</a>')
            if url in images:
                picture = images[url]["image_artifact"]
                name = picture["hash"] + ".png"
                atomic_write(self.root / name, artifacts.bytes(picture))
                links.append(f'<a href="{name}">静态参考截图</a>')
            lines.append(f'<p><strong>{role} · {escape(label(url))}</strong>　' + " · ".join(links)
                         + "<br>" + escape(item["adaptation"]) + "</p>")
            check = checks.get(item.get("id"))
            if check:
                lines.append("<p>独立审查 · " + escape(check["inherited"]) + " " + escape(check["adaptation"]) + "</p>")
        if plan := selection.get("plan"):
            lines.append("<details><summary>视觉方案与取舍</summary><ul>")
            for field in ("palette_type", "layout_spacing", "components", "responsive_language"):
                lines.append("<li>" + escape(plan[field]) + "</li>")
            for comparison in study["decision"]["comparisons"]:
                lines.append("<li>" + escape(label(comparison["url"])) + " · " + escape(comparison["fit"])
                             + " " + escape(comparison["limitation"]) + "</li>")
            if (choice := study.get("composition_choice")) and not study.get("unresolved"):
                lines.append("<li>样稿比较 · " + escape(choice["observations"]) + " " + escape(choice["tradeoff"]) + "</li>")
            lines.append("</ul></details>")
        if study.get("unresolved"):
            lines.append(self.study_concerns(study))
        if study.get("catalog_description_gap"):
            lines.append("<p>未取得目录简介 · " + escape(study["catalog_description_gap"]) + "</p>")
        if materials["gaps"]:
            lines.append("<p>采集和核对记录 · " + escape("、".join(map(gap_message, materials["gaps"]))) + "</p>")
        if "interaction_scope" in study:
            lines.append(self.interaction_details(study, pending))
        return "".join(lines)

    @staticmethod
    def study_concerns(sample):
        lines = ["<p>样稿比较未定，保留初选方案供完整原型验证。</p><ol>"]
        for concern in sample["unresolved"]:
            detail = concern.get("problem") or (concern["observations"] + " " + concern["tradeoff"])
            if concern.get("correction"):
                detail += " " + concern["correction"]["change"]
            lines.append("<li>" + escape(detail) + "</li>")
        return "".join([*lines, "</ol>"])

    def interaction_details(self, study, pending):
        from .design_availability import gap_message, label
        from .interaction_design import observed

        lines = ["<h3>关键交互</h3><p>" + escape(study["interaction_scope"]) + "</p>"]
        for revision in study.get("presentation_revisions", []):
            lines.append("<h4>" + escape(revision["name"]) + " 局部修订</h4><p>" + escape(revision["reason"]) + "</p>")
            for key, change in revision["affected"].items():
                lines.append("<p><strong>" + escape(study["interactions"][key]["scenario"]) + "</strong><br>"
                             "桌面端 " + escape(change["desktop"]) + "　手机端 " + escape(change["mobile"])
                             + "<br>" + escape(change["tradeoff"]) + "　核对 " + escape(change["verification"]) + "</p>")
        catalog = study.get("interaction_lookup", {}).get("candidates", {})
        if catalog:
            lines.append("<details><summary>交互参考目录 · 本版检索结果</summary><ul>")
            for source_id, guide in catalog.items():
                source = study["interaction_sources"].get(source_id)
                title = escape(guide["category"] + " · " + guide["title"])
                if source:
                    body = source["document"]
                    name = body["hash"] + ".txt"
                    atomic_write(self.root / name, self.engine.artifacts.bytes(body))
                    title = f'<a href="{name}">{title}</a>'
                else:
                    title += "（未取得正文）"
                scenarios = [study["interactions"][task]["scenario"] for task in guide["tasks"]]
                if scenarios:
                    title += "　匹配场景 · " + escape("、".join(scenarios))
                lines.append("<li>" + title + "　" + escape(guide["url"]) + "</li>")
            lines.append("</ul></details>")
        review = pending.get("review") or {}
        checks = {row["criterion_id"]: row for row in review.get("coverage", [])}
        for key, item in study.get("interactions", {}).items():
            lines.append("<details><summary>" + escape(item["scenario"]) + "</summary>")
            lines.append("<p>约束 · " + escape(item["origin"]) + "　" + escape(item["constraint"]) + "</p>")
            if item.get("decisions"):
                for decision in item["decisions"]:
                    fixed = decision["quote"]
                    text = "已指定 · " + fixed if fixed else "自主设计"
                    lines.append("<p>" + escape(decision["name"] + "　" + text)
                                 + "　<small>" + escape(decision["origin"]) + "</small></p>")
            elif item["prescribed_quote"]:
                lines.append("<blockquote>" + escape(item["prescribed_quote"]) + "</blockquote>")
            for index, option in enumerate(item["options"]):
                status = "采用" if index == item["selected"] else "备选"
                lines.append(f"<p><strong>{status}</strong>　桌面端 " + escape(option["desktop"])
                             + "　手机端 " + escape(option["mobile"]) + "<br>" + escape(option["tradeoff"]) + "</p>")
            lines.append("<p>初选依据 · " + escape(item["rationale"]) + "</p>")
            trial = study.get("interaction_trial", {})
            if trial.get("id") == key:
                if trial.get("unresolved"):
                    lines.append(self.study_concerns(trial))
                else:
                    choice = trial["composition_choice"]
                    lines.append("<p>样稿实测 · " + escape(choice["observations"]) + " " + escape(choice["tradeoff"]) + "</p>")
                states = {str(i): row["state"] for i, row in enumerate(trial.get("cases", []), 1)}
                for view in trial["comparison_views"]:
                    picture = view["image_artifact"]
                    name = picture["hash"] + ".png"
                    atomic_write(self.root / name, self.engine.artifacts.bytes(picture))
                    suffix = view.get("route", "").partition("?aa2-case=")[2]
                    state = escape(states.get(suffix, "打开后"))
                    lines.append(f'<a href="{name}">{escape(view["page"])} · {state} · {view["viewport"]}px</a> ')
            for citation in item["evidence"]:
                source = study["interaction_sources"][citation["source"]]
                body = source["document"]
                name = body["hash"] + ".txt"
                atomic_write(self.root / name, self.engine.artifacts.bytes(body))
                title = catalog.get(citation["source"], {}).get("title") or label(source["url"])
                lines.append(f'<p>文档依据 · <a href="{name}">{escape(title)}</a>　'
                             + escape(citation["quote"]) + "<br>" + escape(citation["applicability"]) + "</p>")
            if item["gap"]:
                lines.append("<p>依据局限 · " + escape(item["gap"]) + "</p>")
            lines.append("<p>验证重点 · " + escape("、".join(item["verification"])) + "</p>")
            check = checks.get("interaction:" + key, {})
            if observation := check.get("interaction"):
                lines.append("<p>独立审查 · " + escape(check["rationale"]) + "</p><ul>")
                for field, title in (("continuity", "上下文"), ("predictability", "可预期性"), ("effort", "操作成本"),
                                     ("feedback", "状态反馈"), ("exit_recovery", "退出与恢复"), ("cross_device", "双端")):
                    lines.append("<li>" + title + " · " + escape(observation[field]) + "</li>")
                lines.append("</ul>")
                for index, view in enumerate(pending.get("visuals", [])):
                    if f"image:{index}:0" not in observation["image_refs"]:
                        continue
                    if not observed(view) or view["actions"][0]["value"] != "interaction:" + key:
                        continue
                    picture = view["image_artifact"]
                    name = picture["hash"] + ".png"
                    atomic_write(self.root / name, self.engine.artifacts.bytes(picture))
                    positions = []
                    for sample in view["interaction_trace"]:
                        bounds = sample.get("bounds")
                        positions.append(f"{bounds[1]:.0f}" if bounds else "未知")
                    lines.append(f'<p><a href="{name}">{view["viewport"]}px · {escape(view["route"])}</a>'
                                 "　参照元素距视口顶部（px） " + " → ".join(positions) + "</p>")
            lines.append("</details>")
        if study.get("interaction_gaps"):
            lines.append("<p>未取得的交互参考 · " + escape("、".join(map(gap_message, study["interaction_gaps"]))) + "</p>")
        return "".join(lines)

    def section(self, name, row):
        key = row["snapshot"]["hash"]
        if key in self.sections:
            return self.sections[key]
        pending = self.engine.artifacts.json(row["snapshot"])["pending"]
        ref = CandidateRef.model_validate(pending["candidate"])
        seal = self.engine.authoring.candidates.verify_seal(ref, ref.seal)
        links = []
        for path, entry in sorted(seal.entries.items()):
            if entry["kind"] != "file" or not path.startswith("design/prototypes/") or not path.endswith(".html"):
                continue
            relative = path.removeprefix("design/prototypes/")
            link = "/open/" + ref.id + "/" + quote(relative)
            with self.lock:
                self.links[link] = ref, relative
            links.append(f'<a href="{link}">{escape(relative)}</a>')
        pictures = []
        widths = set()
        for view in pending["visuals"]:
            width = view["viewport"]
            image = view.get("image_artifact")
            if width in widths or not image:
                continue
            widths.add(width)
            filename = f'{image["hash"]}.png'
            if not (self.root / filename).exists():
                atomic_write(self.root / filename, self.engine.artifacts.bytes(image))
            pictures.append(f'<a href="{filename}"><img width="300" src="{filename}" alt="{width}px 预览"></a>')
        origin = "基于 " + row["parent"] if row["parent"] else "独立设计"
        section = (f'<section><h2>{name} · {origin}</h2><p>{escape(row["summary"])}</p>'
                   + " · ".join(links) + "<p>" + " ".join(pictures) + "</p>"
                   + '<div class="references">' + self.reference_details(pending) + "</div></section>")
        self.sections[key] = section
        return section

    def show(self, catalog):
        if self.root is None:
            self.root = self.enter_context(self.engine.resources.temporary("prototype-gallery"))
            self.index = self.enter_context(PreviewServer(self.root, preview_link=self.open_page))
        rows = sorted(catalog["versions"].items(), key=lambda pair: pair[0] != catalog["active"])
        sections = [self.section(name, row) for name, row in rows]
        atomic_write(self.root / "index.html", '<!doctype html><html lang="zh"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>原型版本</title>'
            '<style>body{font:16px/1.65 system-ui;max-width:70rem;margin:2rem auto;padding:0 1rem;color:#192c30}'
            'img{max-width:100%;vertical-align:top}section{border-top:1px solid #bbc7c9;padding:1rem 0}'
            '.references{padding:1rem 1.25rem;border-radius:12px;background:#f2f6f6;overflow-wrap:anywhere}'
            '.references h3{margin:0}.references p,li{margin:.6rem 0}summary{cursor:pointer;font-weight:600}'
            'a,summary{color:#09615e}a{text-underline-offset:3px}' + design_gallery.STYLE + '</style>'
            f'<h1>原型版本</h1><p>当前答复目标 {escape(catalog["active"])}</p>' + "".join(sections), 0o600)
        return self.index.url


def _version_menu(label, versions, pending, study):
    labels = [f"采用 {label} 并继续开发", f"修改 {label}", "按现有需求重新设计", "按指定方向重新设计"]
    values = ["approve", "modify", "redesign", "directed"]
    if len(versions) > 1:
        labels.append("切换到历史版本")
        values.append("switch")
    labels.append("变更所有版本适用的产品需求")
    values.append("requirements")
    study_ref = pending.get("visual_study")
    options = design_choices.alternatives(study)
    if options:
        labels.append(f"为 {label} 改选设计方案并生成修订")
        values.append("design")
    return {**choice_spec(labels, values), "prototype_version": label,
            **({"design_study": study_ref["hash"]} if options else {}),
            "candidate": pending["candidate"]["id"], "review_basis": pending["review"]["basis_hash"]}


def revision_parent(store, db, rid, catalog, pending, replans):
    """Resolve a user-requested fork from the menu and answers in this transaction."""
    from .artifacts import ArtifactStore

    variant = pending.get("variant") or {}
    parent = variant.get("parent")
    versions = catalog.get("versions", {})
    if (not parent or parent not in versions or catalog.get("selected")
            or catalog.get("intent") != variant or variant.get("replans") != replans
            or catalog.get("active") != variant.get("name") or variant["name"] != next_version(versions, parent)
            or pending["spec"]["contracts"].get("prototype_version") != digest(variant)
            or pending["request"].get("prototype_version") != variant):
        return None
    entry = versions[parent]
    artifacts = ArtifactStore(store.root, store=store)
    snapshot = entry["snapshot"]
    if snapshot["kind"] != "prototype-version":
        return None
    archived = artifacts.json(snapshot)["pending"]
    identity = digest([archived["fingerprint"], digest(archived["document"]["browser_actions"])])
    if (entry["identity"] != identity or entry["candidate"] != archived["candidate"]["id"]
            or archived["review"]["approved"] is not True or archived["review"]["candidate_hash"] != identity
            or pending["request"].get("previous_prototype") != archived["document"]
            or any(archived[k] != pending[k] for k in ("integration", "baseline_hash", "authority_sources",
                                                       "brief", "research"))
            or any(archived["spec"][k] != pending["spec"][k] for k in ("allowed_paths", "sensitive_paths"))):
        return None

    def answer(qid):
        row = db.execute("SELECT * FROM questions WHERE id=? AND run_id=? AND artifact_hash=? "
                         "AND superseded=0 AND answer IS NOT NULL", (qid, rid, identity)).fetchone()
        return store._question(row) if row else None

    main, feedback = answer(variant["question"]), answer(variant["feedback_question"])
    study_ref = archived.get("visual_study")
    study = artifacts.json(study_ref) if study_ref else {}
    menu = _version_menu(parent, versions, archived, study)
    if (not main or not feedback or main["key"] != f"{APPROVAL}/history/{main['id']}"
            or main["interaction"] != menu):
        return None
    action = next((o["value"] for o in menu["options"] if o["key"] == main["answer"]), None)
    if action == "modify" and "design_choice" not in variant:
        if (feedback["key"] != f"prototype-version/{main['id']}/feedback"
                or feedback["interaction"] != {"kind": "text"} or not feedback["answer"].strip()
                or feedback["answer"] != variant["feedback"]):
            return None
    elif action == "design" and variant["design_choice"]["study"] == study_ref:
        design_choices.require_answers(rid, variant, study, main, feedback)
    else:
        return None
    return archived


async def choose(engine, rid, pending, identity, gallery):
    store = engine.store
    catalog = archive(engine, rid, pending, identity)
    label, versions = catalog["active"], catalog["versions"]
    study_ref = pending.get("visual_study")
    study = engine.artifacts.json(study_ref) if study_ref else {}
    receipt = {}
    url = gallery.show(catalog)
    action = await engine._ask(rid, APPROVAL, f"等待用户审核原型 · 操作目标 {label}\n版本目录与预览 {url}",
                               identity, _version_menu(label, versions, pending, study), _receipt_out=receipt)
    if action == "approve":
        return
    question = receipt["question"]
    key = "prototype-version/" + question["id"]
    if action in {"requirements", "reject"}:
        from .engine import Replan
        feedback_key = ("prototype-requirements/" + question["id"] if action == "requirements"
                        else "prototype-feedback")
        note = await engine._ask(rid, feedback_key, "请填写需求或原型修改意见", identity)
        raise Replan("clarify" if action == "requirements" else "prototype", note,
                     diagnostic="prototype_user_feedback")
    note = ""
    feedback = {}
    design_choice = None
    if action == "design":
        selection = await engine._ask(rid, key + "/design", f"请选择 {label} 的一个备选方案，修订后仍需验收\n对照与依据 {url}",
                                      identity, design_choices.menu(study, study_ref, label), _receipt_out=feedback)
        if selection == "back":
            action, updates = "switch_back", {}
        else:
            design_choice = {"study": study_ref, "selection": selection}
            note = design_choices.feedback(study, selection)
    if action in {"modify", "directed"}:
        prompt = f"请填写对 {label} 的修改意见" if action == "modify" else "请填写新原型的设计方向"
        note = await engine._ask(rid, key + "/feedback", prompt, identity, _receipt_out=feedback)
    if action == "switch":
        choices = [name for name in versions if name != label]
        target = await engine._ask(rid, key + "/switch", "请选择要操作的版本", identity,
                                   choice_spec(choices))
        snapshot = engine.artifacts.json(versions[target]["snapshot"])
        chosen = snapshot["pending"]
        # A different Git base or a changed scope needs a newly scoped
        # revision. Never install an obsolete pending as the active gate.
        current_scope = (pending["spec"]["allowed_paths"], pending["spec"]["sensitive_paths"])
        old_scope = (chosen["spec"]["allowed_paths"], chosen["spec"]["sensitive_paths"])
        revise = chosen["base"] != pending["base"] or old_scope != current_scope
        if revise:
            result = await engine._ask(rid, key + "/reconcile",
                f"{target} 的项目基线或授权范围已变化，是否基于它制作适用于当前需求的修订？", identity,
                choice_spec(["按当前需求修订", f"返回 {label}"], ["modify", "back"]))
            if result == "modify":
                action, parent = "reconcile", target
                note = "依据当前已接受的产品需求和路径范围修订此历史版本。"
            else:
                target = label
                snapshot = engine.artifacts.json(versions[label]["snapshot"])
                chosen = snapshot["pending"]
        elif any(chosen[k] != pending[k] for k in ("authority_sources", "brief", "research")):
            # The same sealed files can be reviewed against new requirements.
            # Preserve the old receipt and let the normal reviewer make a new decision.
            chosen = {**chosen, **{k: pending[k] for k in ("authority_sources", "brief", "research")},
                      "version_reassessment": digest([versions[target]["snapshot"], pending["authority_sources"],
                                                     pending["brief"], pending["research"]])}
            chosen.pop("review", None)
            chosen.pop("design_application", None)
        updates = {PENDING: chosen, "ui_design/sources": snapshot["sources"],
                   "prototype_browser_report": snapshot["pending"]["report"],
                   "ui_design/source-inheritance": snapshot.get("source_inheritance")}
        catalog = {**catalog, "active": target}
        catalog.pop("intent", None)
    if action not in {"switch", "switch_back"}:
        if action != "reconcile":
            parent = label if action in {"modify", "design"} else None
        target = next_version(versions, parent)
        intent = {"name": target, "parent": parent, "feedback": note, "question": question["id"],
                  "replans": store.run(rid)["data"].get("replans", 0)}
        if feedback:
            intent["feedback_question"] = feedback["question"]["id"]
        if design_choice:
            intent["design_choice"] = design_choice
        catalog = {**catalog, "active": target, "intent": intent}
        updates = {PENDING: {}, "prototype_browser_report": None}
        parent_snapshot = engine.artifacts.json(versions[parent]["snapshot"]) if parent else {}
        updates["ui_design/sources"] = parent_snapshot.get("sources")
        updates["ui_design/source-inheritance"] = parent_snapshot.get("source_inheritance")

    def transition(db, _):
        def get(key):
            if key == "authority/submitted-answers":
                return store._submitted_answers(db, rid)
            return store.checkpoint_get_db(db, rid, key)
        if (source_identity(get) != pending["authority_sources"] or digest(get("provider_research")) != pending["research"]
                or digest(get("ui_design/brief")) != pending["brief"]):
            raise StateConflict("Prototype inputs changed while waiting for the version choice")
        original = store.checkpoint_get_db(db, rid, CATALOG)
        if (not original or original["active"] != label or original["versions"] != versions
                or store.checkpoint_get_db(db, rid, PENDING) != pending):
            raise StateConflict("Prototype changed before version choice")
        if design_choice:
            answer = feedback["question"]
            row = db.execute("SELECT * FROM questions WHERE id=?", (answer["id"],)).fetchone()
            if not row or store._question(row) != answer or answer["superseded"]:
                raise StateConflict("设计选项在创建修订前发生变化。")
        changed = db.execute("UPDATE questions SET key=key||'/history/'||id WHERE id=? AND run_id=? "
                             "AND key=? AND artifact_hash=? AND answer=? AND superseded=0",
                             (question["id"], rid, APPROVAL, identity, question["answer"]))
        if changed.rowcount != 1:
            raise StateConflict("Prototype version choice is stale")
        return {}
    store.checkpoints(rid, {**updates, CATALOG: catalog}, publication=transition)
    raise VersionChanged()


def publication(store, rid, pending):
    """Commit selection and drop preview roots in the same stage publication."""
    def finish(db, _):
        catalog = store.checkpoint_get_db(db, rid, CATALOG)
        if not catalog or catalog.get("selected"):
            return {}
        active = catalog["active"]
        versions = catalog["versions"]
        if versions[active]["candidate"] != pending["candidate"]["id"]:
            raise StateConflict("Selected prototype differs from the publication candidate")
        history = {name: {k: v for k, v in row.items() if k != "snapshot"} for name, row in versions.items()}
        from .resources import retire_prototype_versions
        retire_prototype_versions(store, db, rid, history, active)
        selection = {"active": active, "selected": active, "versions": history}
        return {CATALOG: selection, CATALOG + "/selection/" + pending["candidate"]["id"]: selection}
    return finish
