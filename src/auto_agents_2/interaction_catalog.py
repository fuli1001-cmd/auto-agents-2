"""Reviewed public reading list. Match tasks locally, never send search terms or project text."""
from __future__ import annotations

import re
import unicodedata

from .errors import InvalidStructuredResponse, ResearchURLRejected
from .faults import StateConflict
from .research import public_url
from .util import digest

APG = "https://www.w3.org/WAI/ARIA/apg/"
FORMS = "https://www.w3.org/WAI/tutorials/forms/"
FLUENT = "https://fluent2.microsoft.design/components/web/react/core/"
CARBON = "https://www.carbondesignsystem.com/building-blocks/core/"
PATTERNS = "https://v10.carbondesignsystem.com/community/patterns/"
MAX_AUTOMATIC = 6

# Group, short key, title, document, Chinese and English search terms.
_ENTRIES = (
    ("表单", "create", "Carbon v10 · Create flows", PATTERNS + "create-flows/",
     "创建|新建|新增|创建表单|create|creation|new item|new project"),
    ("表单", "validation", "WAI · Validating input", FORMS + "validation/",
     "校验|表单验证|输入验证|必填|validate|validation|required field"),
    ("表单", "steps", "WAI · Multi-page forms", FORMS + "multi-page/",
     "多步|分步|向导|wizard|multi step|multi page"),
    ("表单", "form", "Carbon · Forms", CARBON + "patterns/forms",
     "表单|填表|填写|form|forms"),
    ("弹窗与面板", "drawer", "Fluent 2 · Drawer", FLUENT + "drawer/usage",
     "抽屉|侧栏|侧边栏|侧面板|侧边面板|drawer|side panel"),
    ("弹窗与面板", "inline", "WAI-ARIA APG · Disclosure", APG + "patterns/disclosure/",
     "页内|内联|展开|折叠|收起|disclosure|inline|expand|collapse"),
    ("弹窗与面板", "dialog", "Fluent 2 · Dialog", FLUENT + "dialog/usage",
     "弹窗|弹框|对话框|模态|浮层|dialog|modal|overlay"),
    ("弹窗与面板", "modality", "Apple HIG · Modality",
     "https://developer.apple.com/design/human-interface-guidelines/modality.md",
     "模态呈现|模态交互|modality|ios modal|apple hig"),
    ("弹窗与面板", "material", "Android Material · Dialog",
     "https://developer.android.com/develop/ui/compose/components/dialog",
     "安卓弹窗|android dialog|material dialog|compose dialog"),
    ("弹窗与面板", "radix", "Radix UI · Dialog", "https://www.radix-ui.com/primitives/docs/components/dialog",
     "radix|radix dialog|radix ui"),
    ("弹窗与面板", "react-aria", "React Aria · Modal", "https://react-aria.adobe.com/Modal",
     "react aria|react aria modal"),
    ("弹窗与面板", "ant-drawer", "Ant Design · Drawer", "https://ant.design/components/drawer/",
     "antd drawer|ant design drawer|antd 抽屉|ant design 抽屉"),
    ("导航", "tabs", "WAI-ARIA APG · Tabs", APG + "patterns/tabs/",
     "标签页|页签|选项卡|切换标签|tab|tabs|tablist"),
    ("导航", "breadcrumb", "WAI-ARIA APG · Breadcrumb", APG + "patterns/breadcrumb/",
     "面包屑|层级导航|breadcrumb|breadcrumbs"),
    ("导航", "nav", "Fluent 2 · Nav", FLUENT + "nav/usage",
     "导航|切换页面|切换工作区|navigation|nav|sidebar"),
    ("导航", "menu", "WAI-ARIA APG · Menu", APG + "patterns/menubar/",
     "菜单|menu|menubar"),
    ("数据操作", "pagination", "Carbon · Pagination", CARBON + "components/pagination/guidelines",
     "分页|翻页|下一页|上一页|pagination|paging|next page"),
    ("数据操作", "edit", "Carbon v10 · Edit", PATTERNS + "edit-pattern/",
     "编辑|修改|更改|修订|重命名|edit|editing|rename"),
    ("数据操作", "delete", "Carbon v10 · Remove", PATTERNS + "remove-pattern/",
     "删除|移除|清空|回收站|不可逆|delete|deletion|remove|trash|irreversible"),
    ("反馈", "alert", "WAI-ARIA APG · Alert dialog", APG + "patterns/alertdialog/",
     "危险操作|警示弹窗|二次确认|destructive|alert dialog"),
    ("数据操作", "undo", "WCAG · Error prevention for data",
     "https://www.w3.org/WAI/WCAG22/Understanding/error-prevention-legal-financial-data.html",
     "撤销|防误操作|防误删|撤回|undo|reversible|error prevention"),
    ("数据操作", "data-table", "Carbon · Data table", CARBON + "components/data-table/guidelines",
     "表格|数据表|排序|筛选|批量|多选|data table|table|sort|sorting|filter|filtering|bulk|batch"),
    ("数据操作", "combobox", "WAI-ARIA APG · Combobox", APG + "patterns/combobox/",
     "自动补全|下拉选择|搜索建议|组合框|autocomplete|combobox|typeahead"),
    ("反馈", "progress", "Fluent 2 · Progress bar", FLUENT + "progressbar/usage",
     "进度|加载|等待|处理中|progress|loading|waiting"),
    ("反馈", "errors", "WAI · User notification", FORMS + "notifications/",
     "报错|错误|失败|重试|纠错|error|errors|failure|retry"),
    ("反馈", "toast", "Fluent 2 · Toast", FLUENT + "toast/usage",
     "通知|消息提示|反馈|成功提示|轻提示|toast|notification|feedback"),
    ("无障碍", "dialog-focus", "WAI-ARIA APG · Modal dialog", APG + "patterns/dialog-modal/",
     "弹窗焦点|焦点恢复|焦点返回|焦点陷阱|焦点管理|dialog focus|focus trap|restore focus|modal dialog"),
    ("无障碍", "keyboard", "WAI-ARIA APG · Keyboard interface", APG + "practices/keyboard-interface/",
     "键盘|焦点|无障碍|快捷键|keyboard|focus|accessibility|shortcut"),
    ("无障碍", "status", "WCAG · Status messages",
     "https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html",
     "读屏|屏幕阅读器|状态播报|状态消息|状态反馈|screen reader|aria live|status message"),
    ("无障碍", "grid", "WAI-ARIA APG · Grid", APG + "patterns/grid/",
     "网格导航|交互表格|grid|interactive table"),
)

NOMINATE = (
    " The controller searches the supplied interaction_catalog locally for open tasks. Name the activity "
    "precisely in scenario. In interaction_guides optionally prefer a short catalog:<key> or provide an "
    "official URL for a gap. Catalog titles and matches are discovery hints, never evidence."
)
DECIDE = (
    " In interaction_lookup.candidates, tasks i1, i2, ... are interaction_tasks in order. Read their "
    "matching interaction_sources by g-ID. Cite passages that "
    "actually support behavior. If none of the matched documents apply, explain why in gap even if citing "
    "another source. Catalog titles, failed downloads and visual style are not evidence of interaction."
)


def snapshot():
    entries = {key: {"category": category, "title": title, "url": url, "terms": terms.split("|")}
               for category, key, title, url, terms in _ENTRIES}
    body = {"version": 1, "entries": entries, "limit": MAX_AUTOMATIC,
            "related": {"create": "drawer", "dialog": "dialog-focus", "delete": "alert"}}
    return {**body, "hash": digest(body)}


def index(catalog):
    if catalog.get("version") != 1 or digest({k: v for k, v in catalog.items() if k != "hash"}) != catalog.get("hash"):
        raise StateConflict("Frozen interaction reference catalog changed")
    return {"hash": catalog["hash"], "version": catalog["version"],
            "entries": {key: {k: item[k] for k in ("category", "title")}
                        for key, item in catalog["entries"].items()}}


def resolve(catalog, nominations):
    urls = []
    for ref in nominations:
        if ref.startswith("catalog:") or ref in catalog["entries"]:
            key = ref.removeprefix("catalog:")
            if key not in catalog["entries"]:
                raise InvalidStructuredResponse("Choose a listed interaction catalog key")
            ref = catalog["entries"][key]["url"]
        else:
            try:
                public_url(ref)
            except (ValueError, ResearchURLRejected) as exc:
                raise InvalidStructuredResponse("Use a listed catalog:<key> or public interaction guide URL") from exc
        if ref in urls:
            raise InvalidStructuredResponse("Duplicate interaction guide after catalog resolution")
        urls.append(ref)
    return urls


def _rank(text, entries):
    text = re.sub(r"[\s_-]+", " ", unicodedata.normalize("NFKC", text).casefold())
    scores = {}
    for key, item in entries.items():
        for term in item["terms"]:
            if term.isascii():
                match = re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text)
                start = match.start() if match else -1
            else:
                start = text.find(term)
            if start >= 0:
                scores[key] = min(scores.get(key, (0, 0)), (-len(term), start))
    # Tie-break by stable key, independent of serialized dictionary order.
    return sorted(scores, key=lambda key: (*scores[key], key))


def lookup(catalog, tasks, nominations, skipped):
    """Prefer nominations, then one relevant document per task before secondary matches."""
    entries = catalog["entries"]
    urls = resolve(catalog, nominations)
    by_url = {item["url"]: key for key, item in entries.items()}
    matches = {}
    for i, task in enumerate(tasks, 1):
        if task.prescribed_quote:
            continue
        ranked = _rank(task.scenario, entries)
        if not ranked and not nominations:
            ranked = _rank(task.constraint, entries)
        if len(ranked) == 1 and ranked[0] in catalog["related"]:
            ranked.append(catalog["related"][ranked[0]])
        matches[f"i{i}"] = ranked[:2]

    selected = []
    for position in (0, 1):
        for keys in matches.values():
            if position < len(keys):
                url = entries[keys[position]]["url"]
                if url not in skipped and url not in urls and url not in selected and len(selected) < catalog["limit"]:
                    selected.append(url)
    urls = [u for u in urls if u not in skipped] + selected
    candidates = {}
    for n, url in enumerate(urls, 1):
        key = by_url.get(url)
        if key:
            candidates[f"g{n}"] = {"key": key, **{k: entries[key][k] for k in ("category", "title", "url")},
                                   "tasks": [t for t, keys in matches.items() if key in keys]}
    return {"version": catalog["version"], "hash": catalog["hash"], "candidates": candidates,
            "matches": matches, "limit": catalog["limit"]}, urls
