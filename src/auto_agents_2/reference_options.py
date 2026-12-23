"""Local illustrations of the options in one proposed design, independent of prototype evidence."""
from html import escape

from .reference_plan import preview_value

SECTIONS = {"borrow": "借鉴", "omit": "舍弃", "adjust": "针对本项目调整"}
DETAILS = {"palette_type": "色彩与文字", "layout_spacing": "布局与间距",
           "components": "组件和操作", "responsive_language": "多端适配"}


def sections(summary):
    yield from SECTIONS.items()
    if "desktop" in summary:
        yield "desktop", "桌面布局"
    if "reason" in summary:
        yield "reason", "推荐理由"


def layout_details(review):
    if not review:
        return ""
    parts = []
    if review["destinations"]:
        parts.append("<p>主要入口　" + escape("、".join(review["destinations"])) + "</p>")
    parts.append("<p>" + escape(review["usage"]) + "</p>")
    for key, title in (("desktop", "推荐布局"), ("alternative", "比较过的布局")):
        item = review[key]
        parts.append(f'<p><strong>{title}</strong>　{escape(item["composition"])}<br>{escape(item["space"])}</p>')
    parts.append("<p>窄屏适配　" + escape(review["mobile"]) + "</p>")
    parts.append("<small>以上为设计取舍，实际效果以原型检查为准。</small>")
    return "".join(parts)


STYLE = """
body.guide{max-width:1120px;margin-inline:auto;background:#f7f8fa;color:#182535;
  font-family:system-ui,"Microsoft YaHei","PingFang SC","Noto Sans CJK SC",sans-serif}
body.guide h2{margin-top:1.35em}body.guide h3{margin:0;font-size:15px}body.guide details{margin-top:12px}
body.guide figure,.proposal{margin:0;background:#fff;border:1px solid #d9e0e6;border-radius:14px;padding:16px}
body.guide .choice,body.guide .sources{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,198px),1fr));gap:14px}
.overview{margin:20px 0;display:grid;gap:14px}.sources img{height:175px;object-fit:contain;border-radius:8px;background:#f1f3f6}
.sources figcaption{margin-top:8px}
@media(min-width:820px){.overview.single{grid-template-columns:2fr 3fr;align-items:start}
.single .sources img{height:auto;max-height:320px}}
.sources a small{display:none}body.guide figcaption{overflow-wrap:anywhere;font-weight:600}
body.guide figcaption b{font-size:.8em;color:#05635c;padding-left:.6em}
body.guide .chosen{border-color:#098578;box-shadow:0 0 0 1px #098578}
.proposal{overflow-wrap:anywhere}.proposal p{margin:2px 0 10px}.proposal h3{color:#05635c}
.proposal details{border-top:1px solid #e5e9eb;padding-top:10px}
body.guide .note{color:#496169;font-size:15px;overflow-wrap:anywhere}
body.guide .choice small{display:block;overflow-wrap:anywhere}body.guide .question{margin-bottom:4px}
.demo{box-sizing:border-box;position:relative;height:126px;overflow:hidden;background:#edf1f5;
  display:flex;justify-content:center;align-items:center;gap:5px;border-radius:8px;margin:0 0 10px}
.demo i,.demo b,.demo span{display:block;border-radius:3px;background:#88a0ae}
.demo span{background:#236b73}.demo button{border:0;padding:.6em 1.2em;border-radius:7px;font:inherit}
.demo .sample{padding:12px;border-radius:8px;width:70%;height:auto;display:grid;gap:6px;background:white}
.demo .sample i{height:6px}.demo .sample span{height:22px}.demo .sample i:last-child{width:58%}
.demo .reading{display:grid;gap:8px}.demo .reading i{height:6px}.demo .reading i:last-child{width:72%}
.demo .grid{display:grid;width:92%;gap:4px}.demo .grid i{height:30px}.demo .grid i:first-child{background:#236b73}
.demo .side,.demo .top,.demo .bottom,.demo .split,.demo .stack,.demo .list{display:flex;width:86%;height:75%;gap:6px}
.demo .top,.demo .bottom,.demo .list,.demo .stack{flex-direction:column}.demo .bottom{flex-direction:column-reverse}
.demo .top span,.demo .bottom span{height:18px}.demo .side span{width:23%}.demo b{flex:1}
.demo .split span{width:40%}.demo .stack span{height:62%}.demo .list i{flex:1}
@media(max-width:540px){body.guide .choice{grid-template-columns:repeat(2,minmax(0,1fr))}
body.guide .choice figure{padding:8px}.demo{height:110px}body.guide figcaption{font-size:14px}}
"""


def illustration(kind, value, *, scale=1):
    values = preview_value(kind, value)
    if not values:
        return ""
    content = ""
    style = ""
    if kind == "theme":
        canvas, surface, ink, muted = values.values()
        style = f"background:{canvas}"
        content = (f'<div class="sample" style="background:{surface};color:{ink}">Aa 文字'
                   f'<i style="background:{muted}"></i><i style="background:{muted}"></i></div>')
    elif kind == "emphasis":
        accent, ink = values.values()
        content = f'<button disabled style="color:{ink};background:{accent};opacity:1">确定</button>'
    elif kind == "media_ratio":
        w, h = map(int, values["--aa2-ratio"].split("/"))
        content = f'<span style="aspect-ratio:{w}/{h};width:min(80%,{86*w/h:.2f}px)"></span>'
    elif kind == "columns":
        count = int(values["--aa2-columns"])
        content = (f'<div class="grid" style="grid-template-columns:repeat({count},1fr)">'
                   + "<i></i>" * (count * 3) + "</div>")
    elif kind == "density":
        gap = int(values["--aa2-gap"][:-2])
        style = f"gap:{gap * scale:.1f}px"
        content = '<i style="width:19%;height:55%"></i>' * 3
    elif kind == "radius":
        content = f'<span style="width:64%;height:65%;border-radius:{values["radius"]}"></span>'
    elif kind == "content_width":
        width = int(values["--aa2-width"][:-2])
        content = f'<div class="reading" style="width:{width * scale:.2f}%">' + "<i></i>" * 6 + "</div>"
    elif kind == "layout" and value == "grid":
        content = '<div class="grid" style="grid-template-columns:repeat(3,1fr)">' + "<i></i>" * 9 + "</div>"
    else:
        shapes = "<i></i>" * 4 if value == "list" else "<span></span><b></b>"
        content = f'<div class="{values[kind]}">{shapes}</div>'
    return f'<div aria-hidden="true" class="demo" style="{style}">{content}</div>'


def question(issue, selected=None):
    kind = issue["target"]
    scale = 1
    if kind in {"density", "content_width"}:
        largest = max(int(o["value"][:-2]) for o in issue["options"])
        scale = min(1, 24 / max(largest, 1)) if kind == "density" else 90 / max(1, largest)
    items = [f'<h2 class="question">{escape(issue["question"])}</h2>',
             f'<p>{escape(issue["reason"])}</p><div class="choice">']
    for index, option in enumerate(issue["options"]):
        mark = "<b>推荐</b>" if index == 0 else ""
        css = ' class="chosen"' if index == selected else ""
        label, value = escape(option["label"]), option["value"]
        detail = f"<small>{escape(value)}</small>" if kind in {"radius", "density", "content_width", "media_ratio"} else ""
        items.append(f'<figure{css}>{illustration(kind, value, scale=scale)}'
                     f'<figcaption>{index+1}. {label}{mark}</figcaption>{detail}</figure>')
    return "".join([*items, "</div>"])


def proposal(decision, answers, sources, choice):
    plan = decision["reference_plan"]["plan"]
    layout = "overview single" if len(sources) == 1 else "overview"
    items = [f'<style>{STYLE}</style>', '<p class="note">请在终端确认或修改方案。</p>', f'<div class="{layout}">']
    if sources:
        items.append('<div class="sources">' + "".join(sources) + '</div>')
    items.append('<section class="proposal">')
    for field, title in sections(decision["summary"]):
        items.append(f'<h3>{title}</h3><p>{escape(decision["summary"][field])}</p>')
    for answer in choice.get("prior_preferences", []):
        items.append(f'<p>已选　{escape(answer["question"])}　{escape(answer["answer"])}</p>')
    items.append('<details><summary>查看方案依据和细节</summary>')
    items.append(layout_details(plan.get("layout_review")) or f'<p>{escape(plan["reason"])}</p>')
    for ref in decision["reference_plan"]["references"]:
        scope = "（仅局部借鉴）" if ref.get("use_structure") is False else ""
        items.append(f'<p>{escape(ref["id"])}{scope}　{escape(ref["adaptation"])}</p>')
        if "structure_reason" in ref:
            items.append(f'<p>结构取舍　{escape(ref["structure_reason"])}</p>')
    for note in [choice.get("idea"), *choice.get("changes", [])]:
        if note:
            items.append(f'<p>你的补充　{escape(note)}</p>')
    for field, title in DETAILS.items():
        items.append(f'<h3>{title}</h3><p>{escape(plan[field])}</p>')
    items.append('</details></section></div>')
    if answers:
        items.append('<p class="note">以下为选项示意。已调整的偏好优先于原方案。</p>')
    for issue, answer in zip(decision["preferences"], answers, strict=True):
        items.append(question(issue, answer.get("index")))
        items.append(f'<p class="note">当前选择　{escape(answer["answer"])}</p>')
    return "".join(items)
