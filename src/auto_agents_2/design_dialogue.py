"""Version-local, restartable design choices. Only the normal approval can accept a prototype."""
from __future__ import annotations

from contextlib import contextmanager
from html import escape

import httpx

from . import reference_options, reference_plan
from .design import PreviewServer
from .design_availability import SCREEN_DIMENSIONS, gap_message, label
from .errors import AA2Error, PolicyViolation
from .faults import HumanIntervention, StateConflict
from .interaction import choice_spec, question_binding
from .util import atomic_write, digest


def _spec(options):
    if not options:
        return {"kind": "text"}
    items = [*options, ("保存进度，暂时退出", "pause")]
    spec = choice_spec([s for s, _ in items], [v for _, v in items])
    spec["pause_on"] = spec["options"][-1]["key"]
    return spec


def _screen_summary(gaps):
    conflicts = [gap for gap in gaps if gap["status"] == "ScreenConflict"]
    omitted = sum(gap["status"] == "ScreenNotSelected" for gap in gaps)
    missing = len(gaps) - len(conflicts) - omitted
    reasons = []
    if conflicts:
        fields = "、".join(name for key, name in SCREEN_DIMENSIONS.items()
                          if any(key in gap["dimensions"] for gap in conflicts))
        reasons.append(f"{len(conflicts)} 个来源的截图与需求冲突（{fields}）")
    if omitted:
        reasons.append(f"{omitted} 个来源已取得截图，核对后未推荐")
    if missing:
        reasons.append(f"{missing} 项材料或预览未取得")
    return "。".join(reasons) + "。详见预览页的采集和核对记录。" if reasons else ""


def _menu(table, notes, required, *, legacy, guided=False, gaps=None):
    mandatory = {key for key, row in table.items() if row["url"] in required}
    options = []
    for key, row in table.items():
        if len(mandatory | {key}) > 3:
            continue
        if row.get("required_only"):
            continue
        note = notes.get(row["url"], {})
        name = key + " · " + label(row["url"]) + " " + note.get("page", "")[:54]
        if not row.get("preview"):
            name += "（仅有文档）"
        if note.get("role") == "detail":
            name += ("（局部参考，信息密度需调整）" if gaps is not None and note.get("density") == "conflict"
                     else "（局部参考）")
        options.append((name, key))
    menu = list(options)
    if options:
        menu.append(("指定借鉴范围或组合多个参考", "mix"))
    menu.extend([("提供公开网址", "url"), ("提供本地截图", "image"), ("描述自己的设计方向", "idea"),
                 ("重新寻找一批参考", "refresh"), ("交给 AA2 决定", "auto")])
    prompt = "希望参考哪个界面？选择后直接制作一版原型。" if options else "暂未取得可用的设计参考。请选择下一步。"
    if guided and options:
        prompt = "请选择主参考。AA2 会先展示建议借鉴、舍弃和调整的内容，确认后再制作原型。"
    if not legacy and options and all(table[k].get("screen", {}).get("role") == "detail" for _, k in options):
        prompt = "本批只有局部参考，可指定借鉴部分、提供自己的截图或重新寻找整体方向。"
        if gaps is not None and not required:
            prompt += "选择「交给 AA2 决定」将直接按项目需求设计。"
    if gaps is not None:
        if not options:
            prompt = "本批没有可选的界面参考。请选择下一步。"
        if gaps:
            prompt += "\n" + _screen_summary(gaps)
    if required:
        prompt += " 需求已指定的参考会保留。"
    return prompt, menu, options, mandatory


def _nomination_notes(nomination):
    return {address: note.model_dump() for address, note in zip(
        [*nomination.catalog_urls, *nomination.public_examples], nomination.reference_notes, strict=True)}


def _answer(store, rid, receipt):
    q = store.question(receipt["question"])
    if (not q or q["run_id"] != rid or q["superseded"] or q["answer"] is None
            or q["key"] != "design-input/" + receipt["binding"] or q["artifact_hash"] != receipt["binding"]
            or digest([question_binding(q), q["answer"]]) != receipt["hash"]):
        raise StateConflict("原型选型答复或绑定的材料已变化，请核对原记录。")
    if q["interaction"]["kind"] == "choice":
        for option in q["interaction"]["options"]:
            if option["key"] == q["answer"]:
                return option["value"]
        raise StateConflict("原型选型答复未对应到已提供的选项。")
    return q["answer"]


def verify(store, rid, study):
    choice = study.get("design_input", {})
    receipts = choice.get("receipts", [])
    last = None
    for receipt in receipts:
        last = _answer(store, rid, receipt)
    if "confirmation" in choice:
        if last != "accept":
            raise StateConflict("缺少参考方案确认记录。")
        record = choice["confirmation"]
        selected = study.get("selection") or {"plan": study.get("original_plan"), "references": []}
        data = {k: v for k, v in choice.items() if k not in {"receipts", "confirmation"}}
        images = [image["image_artifact"] for image in study["materials"]["images"]]
        material = [selected, images, record["options_hash"], data]
        menu = store.question(receipts[-1]["question"])["interaction"]
        if receipts[-1]["binding"] != digest([record["key"], receipts[:-1], _summary(data), menu, material]):
            raise StateConflict("参考方案与用户确认的内容不一致。")


def _summary(choice):
    lines = ["参考适配方案" + ("　主参考 " + choice["primary"] if choice["use"] else "")]
    for key, heading in reference_options.sections(choice["summary"]):
        lines.append(heading + "　" + choice["summary"][key])
    for answer in [*choice.get("prior_preferences", []), *choice["preferences"]]:
        title = {"recommended": "推荐", "delegated": "交由 AA2 决定"}.get(answer["source"], "已选")
        lines.append(answer["question"] + "　" + title + " · " + answer["answer"])
    return "\n".join(lines)


def _option(issue, index, source):
    option = issue["options"][index]
    return {"target": issue["target"], "question": issue["question"], "answer": option["label"],
            "value": option["value"], "index": index, "source": source}


def _proposal(decision, choice, table, required, answers):
    issues = decision["preferences"]
    notes = {row["url"]: row["screen"] for row in table.values() if "screen" in row}
    _, _, options, mandatory = _menu(table, notes, required, legacy=False)
    extra = [(name, k) for name, k in options if k not in choice["use"]]
    images = [table[k]["preview"]["image_artifact"] for k in choice["use"] if table[k].get("preview")]
    menu = [("采用推荐方案" if all(a["source"] == "recommended" for a in answers) else "采用当前方案", "accept")]
    if issues:
        menu.append(("调整设计偏好", "adjust"))
    if extra and choice["use"] and len(choice["use"]) < 3:
        menu.append(("添加辅助参考", "add"))
    menu.extend([("补充自己的想法", "change"), ("重新选择参考", "reselect")])
    data = {**choice, "summary": decision["summary"], "preferences": answers}
    return menu, [decision["reference_plan"], images, digest(issues), data], extra, mandatory, notes


def selected_materials(table, materials, uses):
    chosen = {key: table[key] for key in uses}
    urls = [row["url"] for row in chosen.values()]
    filtered = {**materials, "source_ids": urls or ["project"],
                "sources": [doc for doc in materials["sources"] if doc["url"] in urls],
                "images": [row["preview"] for row in chosen.values() if "preview" in row]}
    if chosen:
        filtered.pop("original_requested", None)
    return chosen, filtered


class Dialogue:
    def __init__(self, engine, rid, key, receipts=()):
        self.engine, self.rid, self.key = engine, rid, key
        self.receipts = list(receipts)
        for receipt in self.receipts:
            _answer(engine.store, rid, receipt)

    async def ask(self, prompt, options=(), *, material=None, url=""):
        spec = _spec(options)
        binding = digest([self.key, self.receipts, prompt, spec, material])
        slot = self.key + "/answers/" + binding
        store = self.engine.store
        receipt = store.get(self.rid, slot)
        if receipt is None:
            record = {}
            display = prompt + ("\n预览与选型依据 " + url if url else "")
            await self.engine._ask(self.rid, "design-input/" + binding, display, binding, spec, _receipt_out=record)
            question = record["question"]
            if question["interaction"] != spec:
                raise StateConflict("选型菜单已变化。")
            receipt = {"binding": binding, "question": question["id"],
                       "hash": digest([question_binding(question), question["answer"]])}
            store.checkpoint(self.rid, slot, receipt)
        if receipt["binding"] != binding:
            raise StateConflict("选型材料与原答复不一致。")
        value = _answer(store, self.rid, receipt)
        self.receipts.append(receipt)
        return value

    async def preferences(self, questions):
        answers = []
        for issue in questions:
            options = [(text, str(i)) for i, text in enumerate(issue["options"])]
            options.extend([("由 AA2 决定", "auto"), ("输入自己的想法", "custom")])
            value = await self.ask(issue["question"], options, material=issue)
            if value == "auto":
                continue
            answer = (await self.ask("请填写你的想法") if value == "custom" else issue["options"][int(value)])
            answers.append({"target": issue["target"], "question": issue["question"], "answer": answer})
        return answers

    async def _supply(self, acquisition, work, kind, *, legacy=False):
        text = await self.ask("请输入公开网址，请勿包含凭据或私密信息" if kind == "url" else
                              "请输入本地截图路径（PNG、JPEG 或 WebP，最多 16 MiB，图片将提供给设计与审查模型）")
        slot = self.key + "/supplied/" + self.receipts[-1]["hash"]
        store = self.engine.store
        saved = store.get(self.rid, slot)
        if saved is None:
            try:
                if kind == "url":
                    await self.engine._ensure_browser(self.rid, work)
                    image = {**await acquisition.capture(text.strip()), "purpose": "public page"}
                else:
                    image = {**await acquisition.local_image(text.strip(), work), "purpose": "user image"}
                saved = {"image": image}
            except (PolicyViolation, HumanIntervention, StateConflict):
                raise
            except (ValueError, OSError, AA2Error, httpx.HTTPError, TimeoutError) as exc:
                saved = {"failure": type(exc).__name__}
            if kind == "url" and "image" in saved and not legacy:
                from .reference_previews import illustrations
                saved["illustrations"] = await illustrations(acquisition, work, saved["image"])
            store.checkpoint(self.rid, slot, saved)
        if saved.get("illustrations"):
            images = [*saved["illustrations"], saved["image"]]
            labels = [f"网页配图 {i+1}" for i in range(len(images)-1)] + ["网页首屏"]
            def gallery(root):
                cards = [picture(self.engine, root, row, label)
                         for row, label in zip(images, labels, strict=True)]
                return '<div class="options">' + "".join(cards) + "</div>"
            with preview(self.engine, "从网页中选择参考图", gallery) as url:
                value = await self.ask("希望借鉴哪张图？", [(name, str(i)) for i, name in enumerate(labels)],
                                       material=images, url=url)
            return {"image": images[int(value)]}
        return saved

    def _scope_menu(self, prompt, *, adding):
        suggest = reference_plan.SUGGEST_SCOPE
        aspects = ["配色和字体", "布局和信息层次", "内容展示方式", "操作与反馈"]
        if not adding:
            aspects.insert(0, "整体风格")
        manual = [(x, x) for x in aspects] + [("输入自己的想法", "custom")]
        # The old first option differed between initial selection and adding to a proposal.
        previous = [(suggest, suggest), *manual] if adding else manual
        if self._answered(prompt, previous, None):
            return previous
        return [(suggest + "（推荐）", suggest), *manual]

    async def _mix(self, options, url, mandatory, *, initial=None):
        uses = dict(initial or {})
        while options:
            options = [(text, k) for text, k in options if len(mandatory | uses.keys() | {k}) <= 3]
            if not options:
                break
            key = await self.ask("添加辅助参考，或完成选择" if uses else "选择主要参考",
                                 options + ([("完成选择", "done")] if uses else []), url=url)
            if key == "done":
                break
            prompt = f"希望借鉴 {key} 的哪些方面？"
            use = await self.ask(prompt, self._scope_menu(prompt, adding=bool(initial)))
            uses[key] = await self.ask("请说明借鉴范围和希望调整的地方") if use == "custom" else use
            options = [(name, k) for name, k in options if k != key]
        return uses

    def answered_shortlist(self, table, materials, nomination, required, *, legacy=True, guided=False):
        """Honor choices made on the old gallery. An unanswered menu may be replaced."""
        notes = _nomination_notes(nomination) if legacy else {
            row["url"]: row["screen"] for row in table.values() if "screen" in row}
        prompt, menu, _, _ = _menu(table, notes, required, legacy=legacy, guided=guided)
        return self._answered(prompt, menu, [table, notes, materials["gaps"]])

    def answered_plan(self, decision, choice, table, required):
        """An answer to the first menu also protects any subsequent preference dialogue."""
        answers = [_option(issue, 0, "recommended") for issue in decision["preferences"]]
        menu, material, *_ = _proposal(decision, choice, table, required, answers)
        return self._answered(_summary(material[-1]), menu, material)

    def _answered(self, prompt, menu, material):
        store = self.engine.store
        binding = digest([self.key, self.receipts, prompt, _spec(menu), material])
        if store.get(self.rid, self.key + "/answers/" + binding):
            return True
        for row in store.decision_questions(self.rid, ["design-input/" + binding]):
            if row["answer"] is not None:
                return True
            question = store.question(row["id"])
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                store.retire_unanswered_db(db, self.rid, question)
        return False

    async def choose_reference(self, acquisition, work, table, materials, nomination, required, *, legacy=False,
                               guided=False, explain=False):
        notes = _nomination_notes(nomination) if legacy else {
            row["url"]: row["screen"] for row in table.values() if "screen" in row}
        notice = ""
        while True:
            prompt, menu, options, mandatory = _menu(table, notes, required, legacy=legacy, guided=guided,
                                                    gaps=materials["gaps"] if explain else None)
            with preview(self.engine, "选择设计参考",
                         lambda root: references(self.engine, root, table, notes, materials["gaps"],
                                                 nomination.key_page)) as url:
                selected = await self.ask(notice + prompt, menu, material=[table, notes, materials["gaps"]], url=url)
                uses = await self._mix(options, url, mandatory) if selected == "mix" else {}
            if selected == "refresh":
                return None
            if selected in ("url", "image"):
                supplied = await self._supply(acquisition, work, selected, legacy=legacy)
                if "image" in supplied:
                    image = supplied["image"]
                    existing = next((key for key, row in table.items() if row["url"] == image["source_url"]), None)
                    if not existing:
                        table[f"r{len(table) + 1}"] = {"url": image["source_url"], "preview": image}
                    elif not legacy:
                        entry = table[existing]
                        entry.pop("screen", None)
                        entry.pop("required_only", None)
                        entry["preview"] = image
                        notes.pop(entry["url"], None)
                    notice = "已加入参考，请查看预览后再选择。\n"
                else:
                    notice = "未取得该参考，请检查地址、格式或权限（" + supplied["failure"] + "）。\n"
                continue
            idea = await self.ask("请描述整体方向、希望保留或避免的设计") if selected == "idea" else ""
            if selected in table:
                screen = table[selected].get("screen", {})
                uses[selected] = "仅借鉴图示局部" if screen.get("role") == "detail" else "整体风格"
                if explain and screen.get("density") == "conflict":
                    uses[selected] = "仅借鉴适用的局部设计，信息密度按项目需求调整"
            if selected == "auto":
                for _, key in options:
                    if table[key].get("screen", {}).get("role") != "detail":
                        uses[key] = "AA2 推荐的整体风格"
                        break
            for key, row in table.items():
                if row["url"] in required:
                    uses.setdefault(key, "遵循需求指定的范围")
            chosen, filtered = selected_materials(table, materials, uses)
            return chosen, filtered, {"mode": "reference", "delegated": selected == "auto", "idea": idea,
                                      "primary": next(iter(uses), "project"), "use": uses}

    async def _preference(self, issue, url):
        options = [(o["label"] + ("（推荐）" if i == 0 else ""), str(i))
                   for i, o in enumerate(issue["options"])]
        options += [("由 AA2 决定", "auto"), ("输入自己的想法", "custom")]
        value = await self.ask(issue["question"] + "\n推荐理由　" + issue["reason"], options,
                               material=issue, url=url)
        if value == "custom":
            answer = await self.ask("请填写你的想法", material=issue)
            return {"target": issue["target"], "question": issue["question"], "answer": answer,
                    "source": "custom"}
        return _option(issue, 0, "delegated") if value == "auto" else _option(issue, int(value), "selected")

    async def confirm_plan(self, decision, choice, table, required):
        """One confirmation covers the displayed defaults or explicit overrides."""
        issues = decision["preferences"]
        answers = [_option(issue, 0, "recommended") for issue in issues]

        def gallery(root):
            sources = []
            for key in choice["use"]:
                row = table[key]
                title = ("主参考" if key == choice["primary"] else "辅助参考") + " · " + key
                image = picture(self.engine, root, row["preview"], title) if row.get("preview") else ""
                name = row.get("screen", {}).get("page") or label(row["url"])
                sources.append(f'<figure>{image}<figcaption>{title}　{escape(name)}</figcaption></figure>')
            return reference_options.proposal(decision, answers, sources, choice)

        while True:
            menu, material, extra, mandatory, notes = _proposal(decision, choice, table, required, answers)
            data = material[-1]
            with preview(self.engine, "参考适配方案", gallery, guided=True) as url:
                action = await self.ask(_summary(data), menu, material=material, url=url)
                if action == "adjust":
                    answers = [await self._preference(issue, url) for issue in issues]
                    continue
            if action == "accept":
                data["confirmation"] = {"key": self.key, "options_hash": digest(issues)}
                return action, data
            if action == "reselect":
                return action, None
            if action == "add":
                with preview(self.engine, "添加辅助参考",
                             lambda root: references(self.engine, root, table, notes, [])) as url:
                    uses = await self._mix(extra, url, mandatory, initial=choice["use"])
                if uses == choice["use"]:
                    continue
                choice = {**choice, "use": uses}
            if action == "change":
                change = await self.ask("简短说明希望保留或改变的地方")
                choice = {**choice, "changes": [*choice.get("changes", []), change]}
            explicit = [a for a in answers if a["source"] in {"selected", "custom"}]
            if explicit:
                choice = {**choice, "prior_preferences": [*choice.get("prior_preferences", []), *explicit]}
            return action, choice

    async def choose_sample(self, study):
        valid = study.get("sample_sources")
        menu = [("采用方案 A", "a"), ("采用方案 B", "b")] if valid else []
        menu.extend([("调整、组合或重新制作样稿", "adjust"), ("交给 AA2 决定", "auto")])
        prompt = "选择整体方向，之后再制作完整原型。" if valid else "样稿未能完成双端验证，请选择下一步。"
        with preview(self.engine, "关键页面样稿", lambda root: samples(self.engine, root, study)) as url:
            return await self.ask(prompt, menu, material=study, url=url)


@contextmanager
def preview(engine, title, body, *, guided=False):
    with engine.resources.temporary("design-options") as root:
        page = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self'; style-src 'unsafe-inline'">
<style>
*{box-sizing:border-box}body{margin:auto;padding:clamp(16px,4vw,54px);
font:16px/1.6 system-ui,sans-serif;color:#183039;background:#f5f6f8;max-width:1320px}
h1{font-size:clamp(22px,4vw,34px);margin:0}a{color:#06655c}p{margin:.55rem 0}
.options{display:grid;gap:20px;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr))}
article{border:1px solid #d7dfe4;background:white;padding:18px;border-radius:14px;overflow-wrap:anywhere}
h2{font-size:20px;margin:0 0 12px}small{color:#496169}img{display:block;width:100%;height:auto}
.pair{display:flex;align-items:start;gap:10px}.pair a{flex:1}.pair a:last-child{flex:.3}
.target{margin:.35rem 0 1.4rem;color:#496169}.group{margin:1.7rem 0 .6rem}
.references article{padding:0;overflow:hidden;display:flex;flex-direction:column}
.references h3{font-size:18px;margin:14px 18px 0}.references h3 span{color:#067367;margin-right:.5rem}
.references article>a{display:block;position:relative;background:#e8edf1;order:-1}
.references img{max-height:clamp(320px,38vw,500px);object-fit:contain}
.references article>a small{display:none}.references p{margin:.4rem 18px;font-size:15px}
.references details{margin:6px 18px 14px}.references details p{margin:.4rem 0}
summary{cursor:pointer;color:#065f58}details.gaps{margin:1.5rem 0}
.references .byline{display:flex;gap:.8rem;align-items:center;flex-wrap:wrap;margin:6px 18px 14px}
.references .byline a{font-size:14px}.references article>a:focus{outline:3px solid #067367;outline-offset:-4px}
@media(max-width:550px){.references img{height:auto;max-height:65vh}}
</style>"""
        page += "<title>" + escape(title) + "</title>"
        if guided:
            page += '<body class="guide">'
        page += "<h1>" + escape(title) + "</h1>" + body(root) + "</html>"
        atomic_write(root / "index.html", page, 0o600)
        with PreviewServer(root) as server:
            yield server.url


def picture(engine, root, row, caption):
    ref = row["image_artifact"]
    image = engine.artifacts.bytes(ref)
    filename = ref["hash"] + ".png"
    atomic_write(root / filename, image, 0o600)
    return (f'<a target="_blank" rel="noopener" href="{filename}">'
            f'<img src="{filename}" alt="{escape(caption)}"><small>{escape(caption)}</small></a>')


def _reference_card(engine, root, key, entry, note):
    url = entry["url"]
    page = note.get("page") or label(url)
    parts = [f'<article><h3><span>{escape(key)}</span>{escape(page)}</h3>']
    links = []
    image = entry.get("preview")
    if entry.get("required_only"):
        parts.append("<p>需求指定的来源，已取得截图，核对后未列为可选界面。</p>" if image else
                     "<p>需求指定的来源，缺少可用的界面预览。</p>")
        if image and image["source_url"].startswith(("http://", "https://")):
            address = escape(image["source_url"])
            links.append(f'<a target="_blank" rel="noopener noreferrer" href="{address}">查看来源</a>')
    elif image:
        caption = {"style preview": "设计目录预览", "user image": "用户截图",
                   "page illustration": "原文配图"}.get(image["purpose"], "公开网页截图")
        parts.append(picture(engine, root, image, page))
        links.append(f'<small>{escape(label(url))} · {caption}</small>')
        if image["source_url"].startswith(("http://", "https://")):
            address = escape(image["source_url"])
            links.append(f'<a target="_blank" rel="noopener noreferrer" href="{address}">查看来源</a>')
    else:
        parts.append("<p>仅有设计文档，未取得预览图。</p>")
    if "document" in entry:
        filename = entry["document"]["hash"] + ".txt"
        atomic_write(root / filename, engine.artifacts.bytes(entry["document"]), 0o600)
        links.append(f'<a href="{filename}" target="_blank" rel="noopener">设计文档</a>'
                     f' · <a href="{escape(url)}" target="_blank" rel="noopener noreferrer">来源</a>')
    if note.get("features"):
        parts.append("<p>" + escape(note["features"]) + "</p>")
    if note.get("family"):
        labels = {"match": "吻合", "partial": "需调整", "unknown": "图中未明", "conflict": "不符"}
        matches = " · ".join(name + " " + labels[note[key]] for key, name in SCREEN_DIMENSIONS.items())
        parts.append(f'<p><small>{matches}</small></p>')
    if note.get("role") == "detail" and note.get("local_detail"):
        reason = {"other": "主要任务不同", "unknown": "无法判断主要任务"}.get(note["task"])
        reason = reason or {"fragment": "只展示部分界面", "unknown": "无法判断整页结构"}.get(note["coverage"])
        if reason:
            parts.append("<p>" + reason + "，仅供局部借鉴。</p>")
        parts.append("<p>可借鉴　" + escape(note["local_detail"]) + "</p>")
    if note.get("fit") or note.get("limits"):
        expand = " open" if note.get("density") == "conflict" else ""
        parts.append(f"<details{expand}><summary>适用场景与局限</summary>")
        for field in ("fit", "limits"):
            if note.get(field):
                parts.append("<p>" + escape(note[field]) + "</p>")
        parts.append("</details>")
    parts.append('<div class="byline">' + "".join(links) + "</div></article>")
    return "".join(parts)


def references(engine, root, table, notes, gaps, key_page=""):
    blocks = ['<p class="target">' + escape(key_page) + '</p>']
    groups = {"main": [], "detail": [], "required": []}
    for key, entry in table.items():
        note = notes.get(entry["url"], {})
        role = "required" if entry.get("required_only") or not entry.get("preview") else note.get("role", "main")
        groups[role].append(_reference_card(engine, root, key, entry, note))
    if groups["main"] or groups["detail"]:
        blocks.append("<p>点击图片查看大图，在终端按编号选择。可组合一个主参考和最多两个辅助参考。"
                      "每个参考的借鉴范围可由 AA2 建议，也可自行指定。</p>")
    if groups["detail"] and not groups["main"]:
        blocks.append("<p>本批仅供局部借鉴。请选择可沿用的部分，有冲突的地方按项目需求调整。</p>")
    elif not groups["main"] and any(g["status"] in ("ScreenConflict", "ScreenNotSelected") for g in gaps):
        blocks.append("<p>本批已取得截图，核对后没有可选的界面。请查看下方记录。</p>")
    elif not groups["main"]:
        blocks.append("<p>本批缺少能看清整体布局的界面。可在终端换一批或提供截图。</p>")
    for role, title in (("main", "整体界面"), ("detail", "局部参考"), ("required", "需求指定的资料")):
        if groups[role]:
            blocks.append(f'<h2 class="group">{title}</h2><div class="options references">')
            blocks.extend(groups[role])
            blocks.append("</div>")
    if gaps:
        expand = "" if groups["main"] else " open"
        blocks.append(f'<details class="gaps"{expand}><summary>采集和核对记录</summary><ul>'
                      + "".join(f"<li>{escape(gap_message(g))}</li>" for g in gaps) + "</ul></details>")
    return "".join(blocks)


def samples(engine, root, study):
    choice = study.get("composition_choice", {})
    title = "暂未分出优劣" if study.get("unresolved") else "AA2 推荐 " + choice["winner"].upper()
    blocks = [f'<p><b>{title}</b>　{escape(choice.get("observations", ""))}</p>',
              f'<p>{escape(choice.get("tradeoff", ""))}</p><div class=options>']
    directions = study.get("decision", {}).get("directions", [])
    for i, key in enumerate(("a", "b")):
        blocks.append(f'<article><h2>方案 {key.upper()}</h2><div class=pair>')
        for row in study["comparison_views"]:
            if row["page"] == key + ".html":
                blocks.append(picture(engine, root, row, f'{row["viewport"]}px'))
        blocks.append("</div>")
        if len(directions) == 2:
            plan = directions[i]["plan"]
            blocks.extend(f'<p>{escape(plan[field])}</p>' for field in ("reason", "layout_spacing", "components"))
        blocks.append("</article>")
    blocks.append("</div>")
    return "".join(blocks)
