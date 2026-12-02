"""Bounded, offline adaptations of two pinned Modern Web Guidance documents."""
import re
from importlib.resources import files

from ..faults import StateConflict
from ..ui_comparison import enabled
from ..util import digest

REVISION = "9eb7c2884b645e85d6da1731fcaa96f5146f01a6"
ROOT = f"https://github.com/GoogleChrome/modern-web-guidance/blob/{REVISION}/skills/modern-web-guidance/guides"
_GUIDES = (
    ("dialog", "ui-components/dialog.md",
     "6b6557396adca4793763452e43828975896956d7a47a1cb5b92dba2e27782a88",
     r"dialog|modal|弹窗|对话框|面板",
     "Use a named native modal dialog where appropriate, choose the initial focus and safe confirmation action, "
     "support Escape and confirm focus returns to the trigger. Check focus with :focus and account for "
     "equivalent accessible dialog behavior in production components."),
    ("accessible-error-announcement", "accessibility/accessible-error-announcement.md",
     "82b0bc7b4a67cc1aa7d9ddfbbc5c1289560e851bad7597f3fff6db5964ace3c7",
     r"form|validat|input|error|表单|输入|错误|校验|预约|提交",
     "Associate visible, current errors to their fields using aria-invalid and aria-describedby. "
     "Focus the first invalid field or a useful error summary on submission. Clear resolved errors while "
     "retaining unresolved ones. Check actual error text and accessible attribute associations."),
)


def guidance_context(engine, rid, purpose, context):
    if purpose not in {"prototype", "design", "plan", "implement", "implementation", "verify"}:
        return []
    if not enabled(engine.store, rid):
        return []
    spec = engine.store.get(rid, "clarify", {})
    if not spec.get("frontend") or not spec.get("ui_changes", True):
        return []
    task = context.get("task") or {}
    affected = task.get("requirement_ids")
    source = " ".join(text for row in spec.get("requirements", [])
                      if affected is None or row["id"] in affected
                      for text in (row["description"], *row["acceptance"]))
    result = []
    for name, path, sha, terms, notes in _GUIDES:
        if not re.search(terms, source, re.I):
            continue
        raw = files(__package__).joinpath(name + ".md").read_bytes()
        if digest(raw) != sha:
            raise StateConflict("Bundled Modern Web Guidance source changed")
        result.append({"source": f"{ROOT}/{path}", "sha256": sha, "advice": notes,
                       "authority": "Optional implementation guidance. Accepted product obligations and actual checks apply."})
    return result
