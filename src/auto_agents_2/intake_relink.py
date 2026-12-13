"""Recover omitted links on a negative recheck from two frozen reviews only."""
from __future__ import annotations

from copy import deepcopy
from string import hexdigits

from pydantic import ValidationError

from .intake_evidence import VERSION, _sources
from .provider_failure import verified_routing_errors
from .review_authority import InvalidAuthorityReview, validate_review
from .util import digest


def local_diagnostic(fact):
    """An unknown stderr remains unknown. Never use this predicate for dispatch."""
    streams = fact.get("streams")
    if not isinstance(streams, dict) or set(streams) != {"stderr"}:
        return False
    stream = streams["stderr"]
    signals = fact.get("stderr_signals") or {}
    if not isinstance(signals, dict) or any(not isinstance(signals.get(k), list)
            for k in ("http_status_markers", "public_codes", "keyword_signals")):
        return False
    sources = ["controller.structured_response", "stderr"]
    if verified_routing_errors(fact):
        sources.insert(1, "error")
    elif fact.get("errors") != [] or fact.get("error_count") != 0:
        return False
    return (fact.get("kind") == "codex" and fact.get("stage") == "coverage_review"
            and fact.get("phase") == "structured_response" and fact.get("os_errno") is None
            and fact.get("last_terminal") == {"event": "turn.completed"}
            and fact.get("tool_errors") == [] and fact.get("tool_errors_truncated") is False
            and fact.get("terminal_failures") == [] and fact.get("error_sources") == sources
            and fact.get("stderr_classification") == "unclassified" and isinstance(stream, dict)
            and type(stream.get("bytes")) is int and type(stream.get("chunks")) is int
            and 0 < stream["chunks"] <= stream["bytes"]
            and isinstance(stream.get("sha256"), str) and len(stream["sha256"]) == 64
            and all(char in hexdigits for char in stream["sha256"])
            and fact.get("stderr_sample_truncated") is False and signals.get("truncated") is False
            and not signals.get("http_status_markers")
            and all(code in ("ERROR", "TIMEOUT") for code in signals["public_codes"])
            and all(label in ("timeout", "connection") for label in signals["keyword_signals"]))


def _row(row):
    return row["requirement_id"], row["acceptance_index"], row["key"]


def _anchor(basis, previous):
    # The previous judge must have selected exactly one behavioral obligation.
    # Never carry slot numbers across generations without checking their contents.
    policy = basis["intake_evidence"]
    old = previous["basis"]["intake_evidence"]
    if (old["version"] != VERSION or policy["version"] != VERSION
            or _sources(previous["basis"]) != _sources(basis)
            or previous["review_hash"] != policy["parent_review"]
            or digest(previous["review"]) != policy["parent_review"]
            or previous["review"]["approved"] is not False):
        return None
    prior = validate_review(previous["review"], previous["basis"])
    anchors = set()
    rechecks = set()
    for proof in prior.findings:
        if proof.kind == "advisory":
            continue
        if len(proof.obligations) != 1:
            return None
        link = proof.obligations[0]
        anchors.add((link.target, link.trigger, link.expected))
        rechecks.add("stage:intake-recheck:" + digest([previous["review_hash"], proof.finding_index]))
    if len(anchors) != 1:
        return None
    target, trigger, expected = anchors.pop()
    row = old["targets"][target]
    if row.get("missing") or trigger != expected:
        return None
    targets = [key for key, v in policy["targets"].items() if not v.get("missing") and _row(v) == _row(row)]
    units = [[key for key, v in policy["units"].items() if v == old["units"][slot]] for slot in (trigger, expected)]
    if len(targets) != 1 or any(len(match) != 1 for match in units):
        return None
    return targets[0], units[0][0], units[1][0], rechecks


def _matches(review, basis, anchor):
    target, _, expected, rechecks = anchor
    policy = basis["intake_evidence"]
    row = policy["targets"][target]
    outcome = policy["units"][expected]
    submitted = "input:goals" if outcome["source"] == "input" else outcome["source"]
    cited = revisited = False
    for proof in review.authority.findings:
        if proof.kind == "advisory":
            continue
        cid = proof.criterion_id
        if proof.owner != "clarify" or proof.obligations:
            return False
        if proof.method_source == "candidate":
            if [key for key, v in policy["targets"].items() if v.get("behavior") == proof.method_quote] != [target]:
                return False
        elif proof.method_source and proof.method_source != row["criterion"]:
            return False
        if cid == submitted:
            detail = review.findings[proof.finding_index]
            matches = [key for key, unit in policy["units"].items()
                       if unit["source"] == outcome["source"] and unit["text"] in proof.source_quote
                       and unit["text"] in detail.evidence]
            if matches != [expected]:
                return False
            cited = True
        elif cid.startswith("revision:old:"):
            entry = basis["revision"]["old"][cid.removeprefix("revision:old:")]
            if entry["field"] != "acceptance_clause" or _row(entry["value"]) != _row(row):
                return False
        elif cid == row["criterion"]:
            continue
        elif (cid in rechecks or cid in {"stage:coverage_review", "stage:acceptance-schedule"}) and proof.method_source:
            revisited |= cid in rechecks
        else:
            return False
    return cited and revisited


def recover(schema, basis, evidence, previous):
    """Return only a fully validated rejection. Preserve each new judge's exact words."""
    if not previous or evidence.get("invalid_selections") or basis.get("scope") != "coverage_review":
        return None
    try:
        raw = evidence["response"]
        review = schema.model_validate(raw)
        if review.approved or review.model_dump(mode="json") != raw:
            return None
        anchor = _anchor(basis, previous)
        if not anchor or not _matches(review, basis, anchor):
            return None
        target, trigger, expected, _ = anchor
        linked = deepcopy(raw)
        for proof in linked["authority"]["findings"]:
            if proof["kind"] == "advisory":
                continue
            finding = raw["findings"][proof["finding_index"]]
            proof["obligations"] = [dict(target=target, trigger=trigger, expected=expected,
                                         gap=finding["description"], counterexample=proof["rationale"],
                                         verification=finding["resolution"])]
        result = schema.model_validate(linked)
        validate_review(result, basis)
        return result
    except (KeyError, IndexError, TypeError, AttributeError, ValidationError, InvalidAuthorityReview):
        return None
