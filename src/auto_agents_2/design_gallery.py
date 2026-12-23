"""Display the archived alternatives separately from evidence for the complete prototype."""
from html import escape

from .design_choices import alternatives, groups
from .reference_options import layout_details, sections
from .reference_plan import EXTRA_LABELS
from .util import atomic_write
from .visual_parameters import LABELS

STYLE = """
.decisions{background:white;border:1px solid #d2e3e1;border-radius:10px;margin:1rem 0;padding:1.2rem}
.decisions details{border-top:1px solid #e0e9e8;padding:.8rem 0}
.decisions summary{display:flex;flex-wrap:wrap;gap:.4rem 1rem;align-items:baseline}
.decisions summary:before{content:"＋"}.decisions details[open]>summary:before{content:"−"}
.decisions summary b{margin-left:auto;font-size:.9rem}.decisions small{color:#4c6767}
.decision-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,14rem),1fr));gap:1rem}
.decision-grid figure{margin:0;padding:.5rem;background:#f3f6f7;border-radius:.6rem}
.decision-grid img{width:100%;max-height:26rem;object-fit:contain;object-position:top}
.decision-grid figcaption{font-weight:600;margin:.2rem 0 .5rem}
"""


def pictures(gallery, views):
    if not views:
        return ""
    output = ['<div class="decision-grid">']
    for caption, row in views:
        picture = row["image_artifact"]
        filename = picture["hash"] + ".png"
        target = gallery.root / filename
        if not target.exists():
            atomic_write(target, gallery.engine.artifacts.bytes(picture))
        title = escape(caption)
        output.append(f'<figure><figcaption>{title}</figcaption><a href="{filename}" target="_blank" rel="noopener">'
                      f'<img loading="lazy" src="{filename}" alt="{title}"></a></figure>')
    return "".join([*output, "</div>"])


def design_input(study):
    user = study.get("design_input")
    if not user:
        return ""
    lines = ["<h3>制作原型前的选型</h3>"]
    if user.get("delegated"):
        lines.append("<p>已交给 AA2 决定。</p>")
    if user.get("sample"):
        lines.append("<p>用户选择样稿 " + escape(user["sample"].upper()) + "</p>")
    for ref, aspect in user.get("use", {}).items():
        lines.append("<p>" + escape(ref + " · " + aspect) + "</p>")
    if user.get("confirmation"):
        lines.append("<h4>已确认的适配方案</h4>")
        for field, heading in sections(user["summary"]):
            lines.append(f"<p><strong>{heading}</strong>　{escape(user['summary'][field])}</p>")
    plan = study.get("selection", {}).get("plan") or study.get("original_plan") or {}
    if review := plan.get("layout_review"):
        lines.append("<details><summary>布局推荐依据</summary>" + layout_details(review) + "</details>")
    for note in [user.get("idea"), *user.get("changes", [])]:
        if note:
            lines.append("<p>" + escape(note) + "</p>")
    for row in [*user.get("prior_preferences", []), *user.get("preferences", [])]:
        value = row.get("value", "")
        lines.append("<p>" + escape(row["question"] + "　" + row["answer"] + (" · " + value if value else "")) + "</p>")
    return "".join(lines)


def decisions(gallery, study):
    if not study.get("decision_protocol"):
        return design_input(study)
    lines = [design_input(study), '<div class="decisions"><h3>关键设计决策</h3>']
    if study.get("sample_sources") and "direction_candidates" not in study:
        lines.append("<details><summary>关键页样稿</summary>")
        if choice := study.get("composition_choice"):
            lines.append("<p>原始评审 · " + escape(choice["observations"] + " " + choice["tradeoff"]) + "</p>")
        lines.append(pictures(gallery, [(f'{v["page"][0].upper()} · {v["viewport"]}px', v)
                                       for v in study.get("comparison_views", [])]))
        lines.append("</details>")
    if scope := study.get("visual_scope"):
        lines.append("<p>" + escape(scope) + "</p>")
    for fixed in study.get("fixed_parameters", []):
        heading = EXTRA_LABELS.get(fixed["kind"]) or LABELS[fixed["kind"]]
        lines.append(f'<p>{heading} · 需求指定　{escape(fixed["quote"])}'
                     f'　<small>{escape(fixed["origin"])}</small></p>')
    if study.get("parameter_gap"):
        lines.append("<p>" + escape(study["parameter_gap"]) + "</p>")
    if alternatives(study):
        lines.append("<p>在验收菜单选择「改选设计方案」可生成新修订。对照截图来自选型阶段，"
                     "本版实际效果请打开上方原型查看。</p>")
    trial = study.get("interaction_trial", {})
    params = study.get("parameters", {})
    for key, title, selected, labels in groups(study):
        factor = params.get("factors", {}).get(key)
        item = study.get("interactions", {}).get(key)
        owner = trial if key == trial.get("id") else study if key == "direction" else {}
        status = "采用"
        if key in study.get("user_choices", {}):
            status = "用户选择"
        elif owner.get("unresolved") or factor and factor["status"] == "provisional":
            status = "暂选"
        elif len(labels) == 1:
            status = "直接适配" if item and not item.get("prescribed_quote") else "需求指定"
        value = " · " + escape(factor["options"][selected]["label"]) if factor else ""
        lines.append(f'<details><summary>{escape(title)}<b>{status} {chr(65 + selected)}{value}</b></summary>')
        if factor:
            lines.append(f'<p>{escape(factor["rationale"])}　<small>{escape(factor["origin"])}</small></p>')
        if item:
            lines.append("<p>" + escape(item["rationale"]) + "</p>")
            if not owner:
                lines.append("<small>依据方案分析选型，未单独制作交互对照样稿。</small>")
        for index, text in enumerate(labels):
            prefix = "✓ " if index == selected else ""
            lines.append(f"<p><strong>{prefix}{chr(65 + index)}</strong>　{escape(text)}")
            if factor or item:
                cost = (factor or item)["options"][index]["tradeoff"]
                lines.append(f"<br><small>{escape(cost)}</small>")
            lines.append("</p>")
        if factor:
            for judgment in factor["reviews"]:
                preferred = judgment["preferred"]
                recommendation = "未定" if preferred == "undecided" else preferred.upper()
                detail = escape(judgment["observations"] + " " + judgment["tradeoff"])
                lines.append(f"<p>原始评审 · {recommendation}　{detail}</p>")
            if factor["gap"]:
                lines.append(f'<p>局限 · {escape(factor["gap"])}</p>')
            if params["views"]:
                lines.append("<small>只切换本项，其他参数固定为各自的 A 方案。</small>")
            for name, scene in params["scenes"].items():
                if key not in scene["factors"]:
                    continue
                weight = "主要" if scene["importance"] == "primary" else "辅助"
                lines.append(f'<p><strong>{weight}场景 · {escape(scene["name"])}</strong>　{escape(scene["state"])}</p>')
                for width in dict.fromkeys(v["viewport"] for v in params["views"]):
                    lines.append(pictures(gallery, [
                        (f'{v["option"].upper()} · {width}px', v) for v in params["views"]
                        if v["scene"] == name and v["kind"] in ("base", key) and v["viewport"] == width]))
        if owner:
            if choice := owner.get("composition_choice"):
                lines.append("<p>原始评审 · " + escape(choice["observations"] + " " + choice["tradeoff"]) + "</p>")
            views = owner.get("comparison_views", [])
            for width in dict.fromkeys(v["viewport"] for v in views):
                lines.append(pictures(gallery, [(f'{v["page"][0].upper()} · {width}px', v)
                    for v in views if v["viewport"] == width and "?aa2-case=" not in v.get("route", "")]))
        if item:
            lines.append("<small>查看「关键交互」中的需求原文、退出路径和本版实测记录。</small>")
        lines.append("</details>")
    return "".join([*lines, "</div>"])
