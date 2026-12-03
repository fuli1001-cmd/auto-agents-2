"""Select bounded public layout examples for static prototype design."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from importlib.resources import files

from .faults import StateConflict
from .safe_files import read_regular
from .util import digest

MAX_IMAGE = 512 * 1024
IMAGE_KIND = "prototype-layout-reference"
PNG = b"\x89PNG\r\n\x1a\n"
CAL_GUIDE = "https://cal.com/blog/cal-com-try-it-for-free-and-discover-how-it-can-simplify-your-scheduling"
CAL_RELEASE = "https://website.cal.com/blog/v-3-0"
TABLER_RELEASE = "https://tabler.io/blog/tabler-1.5"


@dataclass(frozen=True)
class LayoutReference:
    id: str
    purpose: str
    product: str
    source_url: str
    image_url: str
    sha256: str
    observe: str


CATALOG = (
    LayoutReference("cal-workspace", "shared_navigation", "Cal.com", CAL_RELEASE,
                    "https://website.cal.com/media/v-3-0-cal-com-teams-dashboard-mobile-preview.png",
                    "8c10916080b94d17bce0f7de41ac24e29ae31827fecfd325d55ec2be64deee87",
                    "Desktop app destinations with icons, active item and a separate main workspace. "
                    "The image also shows a separate public booking screen. Use only the desktop navigation pattern."),
    LayoutReference("tabler-workspace", "shared_navigation", "Tabler", TABLER_RELEASE,
                    "https://tabler.io/img/blog/tabler-1.5.0-folded-sidebar.png",
                    "9379c5cb358d0dad7a0c345a2716f87048eace3296ed5bece724726580d21875",
                    "A narrow persistent navigation area with a selected destination beside a wide workspace."),
    LayoutReference("cal-list", "record_list", "Cal.com", CAL_GUIDE,
                    "https://framerusercontent.com/images/dTXmSNYOasRJV2tBsK1F6ywJemg.png",
                    "ba3bce34e3476fb3979a4fb6eb1256059f6857504906160a560e9b051492b7ac",
                    "Compact, divided rows in a single surface; top-level tools above, related actions aligned per row. "
                    "Ignore tutorial annotations."),
    LayoutReference("cal-form", "editor", "Cal.com", CAL_GUIDE,
                    "https://framerusercontent.com/images/l77cOiBsggDkxevtgHsOLO8DYrU.png",
                    "5755ae27a89b91e4ecaeb919b62860ddc8363e3de854430c8962e08e141b8ab5",
                    "A focused editor with a clear heading, ordered labelled fields and a distinct action footer."),
    LayoutReference("cal-grid", "schedule", "Cal.com", CAL_RELEASE,
                    "https://website.cal.com/media/v-2-9-cal-com-scheduling-time-slot-views.png",
                    "7003a978021d7765ac964fb99061027a5884c4aeb7ccf85edf3d88bf982713a2",
                    "Use the date toolbar, aligned time scale and comparable columns from the public scheduler."),
    LayoutReference("resource-grid", "schedule", "FullCalendar", "https://fullcalendar.io/docs/render-hook-index",
                    "https://fullcalendar.io/_app/immutable/assets/ResourceTimeGrid-View%402x.C0GABx27.png",
                    "6c0534e2e467390f4400b07e7174278cce0bc1b8ec4749315c8e8d161bbb34da",
                    "A documentation schematic of side-by-side resources on one time scale. Use the arrangement only."),
    LayoutReference("tabler-overview", "overview", "Tabler", "https://github.com/tabler/tabler",
                    "https://raw.githubusercontent.com/tabler/tabler/dev/shared/static/tabler-preview.png",
                    "f1445cf567c3377eed6f862f67d66e1a0a5a5e3f45ae94941872dc6c55a02931",
                    "A dashboard overview with summary metrics and subordinate panels."),
)
PURPOSES = {
    "schedule": r"\b(?:calendar|time slots?|timegrid|schedule grid|scheduler|timetable)\b|日历|日程|排期|时间轴|时段表",
    "record_list": r"\b(?:list(?: view| page)?|data table|record table|datagrid|inventory)\b|列表|数据表|清单",
    "editor": r"\b(?:form|editor|edit dialog)\b|表单|编辑页|编辑弹窗",
    "overview": r"\b(?:dashboard|analytics|overview page|metrics)\b|仪表盘|数据看板|总览页",
}
RESOURCE_GRID = r"\b(?:room|rooms|resources?)\b|房间|会议室|资源并排|场地"
BOOKING = r"\b(?:bookings?|appointments?|reservations?|scheduling)\b|预约|预订|排期"
INSTRUCTIONS = (
    "Use the project DESIGN.md as the single style authority across the prototype. Establish one shared "
    "navigation and visual system for related views, including type, spacing, controls and responsive behavior. "
    "Inspect the attached references and borrow only applicable layout patterns for their named purpose. "
    "Apply a useful shared navigation pattern consistently across views. Decide its responsive treatment "
    "according to the project. Use the project's own branding, styles, content and accepted workflow. "
    "Do not copy source assets, screens, UI text, sample data or unsupported features. Record each reference "
    "ID that influenced a view, the concrete layout adaptation and any important limits in the prototype "
    "explanation. Cite layout screenshot IDs and public URLs in the explanation Markdown only. "
    "Keep layout screenshot and source-page URLs out of structured sources and design_selection. "
    "Those fields use the existing pinned DESIGN.md source contract. If DESIGN.md is writable, record the "
    "resulting shared layout and component rules there. "
    "For independent review, compare actual desktop and mobile prototype images against those decisions "
    "and report meaningful differences using the existing hierarchy and consistency observations. External "
    "examples, missing references and aesthetic differences alone do not create acceptance criteria."
)


def select_layouts(specification, design_baseline):
    brief = specification.visual_brief
    text = "\n".join([specification.summary, brief.primary_task.text if brief else "",
                      *(part for row in specification.requirements for part in (row.description, *row.acceptance))])
    purposes = [purpose for purpose, pattern in PURPOSES.items() if re.search(pattern, text, re.I)]
    products = list(dict.fromkeys(row.product for row in CATALOG))
    named = sorted((index, product) for product in products
                   if (index := design_baseline.casefold().find(product.casefold())) >= 0)
    preferred = named[0][1] if named else "Cal.com" if re.search(BOOKING, text, re.I) else "Tabler"
    if sum(purpose in purposes for purpose in ("schedule", "record_list", "overview")) >= 2:
        purposes.insert(0, "shared_navigation")
    for purpose in purposes:
        candidates = [row for row in CATALOG if row.purpose == purpose]
        # Layout fit takes precedence when the user must compare named resources.
        resource_grid = purpose == "schedule" and re.search(RESOURCE_GRID, text, re.I)
        yield sorted(candidates, key=lambda row: (bool(resource_grid and row.id != "resource-grid"),
                                                  row.product != preferred))


def _reference_bytes(row):
    asset = files("auto_agents_2").joinpath("layout_examples", row.id + ".png")
    try:
        with asset.open("rb") as stream:
            raw = stream.read(MAX_IMAGE + 1)
    except OSError:
        return None
    return raw if len(raw) <= MAX_IMAGE and raw.startswith(PNG) and digest(raw) == row.sha256 else None


def prepare_layouts(store, artifacts, rid, specification, design_baseline):
    choices = list(select_layouts(specification, design_baseline))
    key = "ui_design/layout-references/" + digest([INSTRUCTIONS, [[asdict(row) for row in rows] for rows in choices]])
    saved = store.get(rid, key)
    if saved is not None:
        layout_context(artifacts, saved)
        return saved

    def acquire(candidates):
        for row in candidates:
            raw = _reference_bytes(row)
            if raw is not None:
                return {**asdict(row), "image_artifact": artifacts.put(raw, IMAGE_KIND)}
        return {"purpose": candidates[0].purpose, "status": "unavailable"}

    body = {"version": 1, "references": [acquire(rows) for rows in choices], "instruction": INSTRUCTIONS}
    saved = {**body, "hash": digest(body)}
    store.checkpoint(rid, key, saved)
    return saved


def layout_context(artifacts, saved):
    if (saved.get("version") != 1
            or digest({key: value for key, value in saved.items() if key != "hash"}) != saved.get("hash")):
        raise StateConflict("Prototype layout reference record failed its integrity check")
    references = []
    for row in saved["references"]:
        if row.get("status") == "unavailable":
            references.append(row)
            continue
        ref = row["image_artifact"]
        sha = ref["hash"]
        if (ref.get("kind") != IMAGE_KIND or sha != row["sha256"] or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or not 0 < ref["bytes"] <= MAX_IMAGE):
            raise StateConflict("Prototype layout reference image has an invalid identity")
        path = artifacts.root / sha[:2] / sha
        try:
            raw = read_regular(path, MAX_IMAGE)
        except (OSError, ValueError) as exc:
            raise StateConflict("Frozen prototype layout reference image is unavailable") from exc
        if len(raw) != ref["bytes"] or not raw.startswith(PNG) or digest(raw) != sha:
            raise StateConflict("Frozen prototype layout reference image changed")
        references.append({**row, "screenshot": str(path)})
    return {**saved, "references": references}
