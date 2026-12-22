"""The finite static-prototype protocol, separate from product test attachments.

This is controller capability/ownership metadata, not a semantic waiver or a
plugin API. It never executes candidate collectors or changes a gate's verdict.
"""
from __future__ import annotations

import json
from collections import Counter
from typing import get_args
from urllib.parse import urlsplit

from . import browser_checks
from .models import BrowserAction
from .util import digest

PROTOTYPE_VIEWPORTS = ((1440, 900), (390, 844))

# Guidance for new proposals and independent reviews. The evidence protocol and
# frozen acceptance schedule of existing candidates retain their identities.
SIMULATION_SCOPE = (
    " Where the user allows local simulation, distinguish the required UI transition from a service "
    "decision scheduled for later execution. Keep the actual input, buttons, feedback, invalidation, "
    "cancel, confirmation and resulting state changes observable. Document the finite sample inputs, "
    "service outcomes and unsupported cases. Explicit prototype obligations always take precedence. "
    "Keep later application checks mandatory."
)
SIMULATION_AUTHOR = SIMULATION_SCOPE + (
    " Model service decisions with deterministic local data behind one shared boundary. For example, "
    "use a small set of representative revisions with accepted, blocked and re-estimation outcomes. "
    "An unchanged blocked item, unrelated edits or an unsupported revision must never silently authorize "
    "resumption. Give useful feedback and keep the draft editable. Preserve ordinary editing and positive "
    "controls. Never branch on test routes, selectors or action sequences. Avoid expanding a text parser "
    "one phrasing at a time to simulate general understanding. Preserve all existing checks, cover the "
    "reported trigger and contrasting states on both viewports and explain the simulation in the report."
)
SIMULATION_REVIEW = SIMULATION_SCOPE + (
    " For each defect identify the due interaction and the required observable outcome. Distinguish "
    "an actual UI or state-transition error from classification accuracy on an additional free-text variant. "
    "For a finite simulation, a new wording alone does not expand the required input domain. Record "
    "out-of-scope processing limits as advisory and retain their later checks. A documented limitation "
    "cannot excuse a broken supported flow, bypassed confirmation, unsafe fallback, missing required "
    "evidence or an explicit requirement. Treat prior proposed fixes as suggestions. State separately "
    "what was exercised and what was inferred from the sealed source."
)


PROTOTYPE_DESIGN_SELECTION_RULE = (
    "For every pinned design-catalog or retained reference URL cited in sources, return exactly one "
    "design_selection entry, including comparison-only and non-adopted references. In rationale explain "
    "product fit, or the comparison purpose and why it is not adopted. In adaptations describe concrete "
    "changes, or explicitly state not adopted/not applicable and why. Citation and design_selection coverage "
    "do not imply adoption; never claim adoption merely to satisfy this URL coverage contract."
)


PROTOTYPE_OUTPUT_RULE = (
    "Return one complete prototype proposal on every correction, not a patch to the previous response. "
    "Supply the full current document, browser_actions, sources and design_selection, including still-valid "
    "actions and reference rationales from retained proposals. Empty fields mean an empty current contract, "
    "not inheritance; use them only when the complete current scope warrants it. Explain intentional changes "
    "without treating historical action counts or rejected claims as proof of coverage. files has different "
    "semantics: propose only the changes currently needed in the allowed workspace scope. Historical files "
    "may already be applied and must never be copied or replayed automatically. Historical proposals and "
    "reviews are references; they do not grant permission or approve this new proposal. "
) + PROTOTYPE_DESIGN_SELECTION_RULE


def prototype_output_contract(protocol=None):
    if protocol == "workspace-files-v1":
        return {"version": 3, "output_protocol": protocol,
                "complete_fields": ["browser_actions", "sources", "design_selection"],
                "report_path": "docs/aa2/prototype.md",
                "source": "Edit actual scoped files; the controller seals complete bytes and creates document references.",
                "history": "reference_only", "design_selection_coverage": PROTOTYPE_DESIGN_SELECTION_RULE}
    return {"version": 2, "complete_fields": ["document", "browser_actions", "sources", "design_selection"],
            "files": "current_changes_only", "history": "reference_only",
            "design_selection_coverage": PROTOTYPE_DESIGN_SELECTION_RULE}


def design_selection_feedback(expected_urls, selections, public_candidate_urls):
    """Describe only the existing URL-set gate; unknown proposal values stay opaque."""
    expected, known = set(expected_urls), set(public_candidate_urls)
    urls = [row["url"] for row in selections]
    counts = Counter(urls)

    def identify(url):
        try:
            parsed = urlsplit(url)
            if (url in known and parsed.scheme == "https" and parsed.netloc == "raw.githubusercontent.com"
                    and not parsed.query and not parsed.fragment):
                return url  # Exact frozen public catalog candidate, never arbitrary proposal/prior text.
        except ValueError:
            pass
        return {"sha256": digest(url), "characters": len(url)}

    def rows(urls):
        return [{"reference": identify(url),
                 "design_selection_indexes": [index for index, value in enumerate(selections)
                                              if value["url"] == url]} for url in sorted(urls)]

    differences = {"missing": [identify(url) for url in sorted(expected - counts.keys())],
                   "unexpected": rows(counts.keys() - expected),
                   "duplicates": rows(url for url, count in counts.items() if count > 1)}
    return ("design_selection URL coverage mismatch: " + json.dumps(differences, sort_keys=True) +
            "\n" + PROTOTYPE_DESIGN_SELECTION_RULE)


def prototype_contract(*, extended=True):
    body = {
        "version": 1,
        "producer": "inspect_prototype",
        "stage": "prototype",
        "actions": list(get_args(BrowserAction.model_fields["action"].annotation) if extended else browser_checks.BASE),
        "viewports": [{"width": width, "height": height} for width, height in PROTOTYPE_VIEWPORTS],
        "records": ["route/status/errors", "completed_actions/failed_action", "viewport_png/scroll_tiles",
                    "capture_origin/page_dimensions"],
        "not_collected": ["dom_json", "local_storage_snapshot", "download_bytes", "file_chooser_upload",
                          "candidate_collector_execution"],
        "execution": "Declared actions run sequentially per route in a fresh context for each route and viewport. "
                     "mouse_down hovers the selector then holds the real left button until context closure; at most one "
                     "is allowed per route, followed only by expect_visible/expect_text. For active-state evidence, "
                     "declare an explicit selector:active assertion: sending down alone does not prove the target is active. "
                     "Screenshots and scroll tiles never replay down or release the button; terminal assertions are "
                     "rechecked and state loss fails collection. Only the declared action schema is executable; "
                     "candidate helper modules do not add capabilities.",
        "authority": "Controller protocol only, not evidence of collection, product acceptance or permission to run code.",
        "ownership": {
            "prototype": "Author static UI and supported interaction checks; submit corrections for independent review.",
            "review": "Read-only semantic review of requirements, proposal, actual images and executed actions; cannot add collectors.",
            "verification": "Later planned product checks create and attach required PNG/JSON/real-file evidence "
                            "through VerificationService's existing test_file_attachments protocol.",
        },
        "correction": "Distinguish original user requirements and explicit timing, approved contracts, and unapproved "
                      "model-derived technical proposals. Correct an unsupported derived mechanism or misplaced phase "
                      "through its owning stage with rationale and preserved substantive acceptance; do not silently drop "
                      "a user requirement or treat a prior review suggestion as new authority. An explicit user requirement "
                      "for unsupported evidence at this stage remains unresolved; it needs an authorized solution, not a waiver.",
    }
    if extended:
        body["ui_checks"] = {"version": browser_checks.VERSION, "guide": browser_checks.GUIDE,
            "evidence": "Only routes with extended actions or device scopes record input and measurements. "
                        "Indexes in evidence are relative to that route and device. Other routes retain the "
                        "two existing viewport checks. The original action list keeps global indexes."}
    return {**body, "hash": digest(body)}


def current_prototype_contract(value):
    return value == prototype_contract() or value == prototype_contract(extended=False)


def source_context(store, artifacts, rid, specification=None):
    """Read only the retained capture; never follow a candidate-supplied path."""
    captured = store.get(rid, "capture")
    spec = store.get(rid, "clarify", specification or {})
    source = {"status": "unavailable", "specification_hash": digest(spec),
              "limit": "Missing legacy original capture does not prove a clause is model-derived or removable."}
    if captured and captured.get("artifact"):
        ref = captured["artifact"]
        # ArtifactStore validates bytes/hash; corrupt or missing retained material
        # is an error, unlike a legacy record that never contained a capture.
        source = {"status": "available", "capture": ref,
                  "raw_requirements": artifacts.read(ref), "specification_hash": digest(spec)}
    answers = store.submitted_answers(rid)
    if answers:
        source["submitted_answers"] = answers
    from .intake_contract import verification_cases
    cases = verification_cases(lambda key: store.get(rid, key), "prototype")
    if cases:
        source["verification_cases"] = cases
    from .prototype_downloads import download_capture_profile
    return {"controller_prototype_contract": prototype_contract(), "prototype_requirement_source": source,
            "controller_prototype_download_capture": download_capture_profile()}


def prototype_instructions(purpose, context):
    evidence = context.get("decision_request", {}).get("evidence", {}) if purpose == "decision" else context
    if "controller_prototype_contract" not in evidence:
        return ""
    return ("\nStatic prototype evidence contract: read controller_prototype_contract and prototype_requirement_source. "
            "The original user input determines substantive obligations and any explicit stage timing; candidate documents "
            "and earlier review suggestions are not new user authorization. Use only the supplied prototype action/collector "
            "capabilities. controller_prototype_download_capture is a passive extension of the stable base protocol: "
            "only actual browser_evidence rows with its exact download_capture profile contain observed events/none, "
            "file refs and trusted format facts. For those actual rows the extension takes precedence over base "
            "not_collected.download_bytes; for missing rows it does not. Missing legacy fields mean not observed, "
            "not observed none. Complete "
            "UTF-8 SRT text is a text attachment; opaque media bytes are not required LLM text reads. MP4 validity "
            "requires clean controller-browser decoded-frame facts, never filename/ftyp/candidate claims alone. File "
            "identity/version, confirmation-state gating and semantic acceptance still need ordinary independent review. "
            "Writing a helper script, DOM JSON element or adapter instructions does not execute a collector "
            "or create evidence; do not ask the controller to run candidate modules. Screenshots and action passes do not "
            "prove uncollected file/state content. For an unsupported model-derived precondition in an UNAPPROVED prototype, "
            "the prototype author must explain and correct its mechanism/timing through normal re-entry and independent "
            "review while explicitly retaining the user's later product checks. Review must assess that correction against "
            "the original input, not require every unapproved technical promise to be implemented. Do not defer an explicit "
            "user requirement for this stage, weaken approved obligations, or excuse real UI defects/missing supported "
            "evidence. If original source or a legitimate capability is unavailable, report the gap and use only existing "
            "authorized recovery choices; this protocol grants no action, approval or acceptance. Product state JSON, "
            "real file round trips and independent final verification remain required when specified.\n")


def prototype_context(engine, rid, specification=None):
    return source_context(engine.store, engine.artifacts, rid, specification)
