"""Recover the old decoded-body-limit incident from its original capture evidence."""
import json

from .errors import DocumentAcquisitionUnavailable, DocumentBodyLimitExceeded
from .faults import StateConflict
from .research_acquisition import CURRENT, HARD, PREFIX, WAIT, failure_observation
from .research_documents import ResearchDocumentLedger, commit
from .util import digest, redact

RECEIPTS = "recovery/research-acquisition/body-limit/"
# The old reader threw a plain AA2Error at this exact decoded-size branch.
LEGACY_FRAMES = [
    {"file": "research.py", "line": 192, "function": "_capture"},
    {"file": "research.py", "line": 152, "function": "_capture"},
    {"file": "http_body.py", "line": 61, "function": "read_body"},
]


def _decoded_limit_failure(url):
    return failure_observation(DocumentAcquisitionUnavailable(url, DocumentBodyLimitExceeded(
        4 * 1024 * 1024, "decoded", "Decoded document exceeds acquisition limit")))


def admit(recovery, rid):
    store = recovery.store
    hard = store.get(rid, HARD)
    if (not hard or hard.get("operation") != "research.capture.internal"
            or hard.get("binding_status") != "original_frozen" or hard.get("run_id") != rid
            or hard.get("error_type") != "AA2Error" or hard.get("original_error_type") != "AA2Error"
            or store.get(rid, WAIT) or store.get(rid, "provider_research")
            or store.has_event(rid, "research.acquisition_recording_failed")):
        return
    fault_key = "recovery/current-fault"
    fault = store.get(rid, fault_key, {})
    if (fault.get("route") != "internal_error" or fault.get("phase") != "provider_research"
            or fault.get("exception_type") != "AA2Error" or fault.get("frames", [])[-3:] != LEGACY_FRAMES
            or fault.get("research_recording_failure")):
        return
    stamp, report = hard["dispatch"], hard["observations"]
    failed = [row for row in report if row["status"] == "failed"]
    if (len(failed) != 1 or hard["global_failures"] != [{"url": failed[0]["url"], "error_type": "AA2Error"}]
            or failed[0]["failure"] != {"code": "UNCLASSIFIED_ACQUISITION_ERROR", "classification": "unknown",
                                        "automatic": False, "diagnostic": {}}
            or any(row["status"] not in {"retrieved", "failed", "cancelled"} or row.get("observed_failures")
                   for row in report)):
        return
    recovery.validate_dispatch(rid, stamp)
    record = recovery.episode(rid)
    if (not record or record.get("collecting") is not True or record.get("pending") or record.get("completed")
            or len(record.get("attempts", [])) != 1 or not record.get("dispatches")
            or record["dispatches"][-1]["stamp"] != stamp):
        return
    attempt = record["attempts"][0]
    if (attempt.get("id") != hard.get("acquisition_id") or attempt.get("dispatch") != stamp
            or attempt.get("document_protocol") != 1 or attempt.get("observations") != report):
        return
    with store.connect() as db:
        events = [(row["kind"], json.loads(row["data"])) for row in db.execute(
            "SELECT kind,data FROM events WHERE run_id=? AND kind IN "
            "('workflow.internal_error','research.acquisition_failed') ORDER BY seq DESC LIMIT 2", (rid,))]
    if events != [("workflow.internal_error", redact(fault)), ("research.acquisition_failed", redact({
            "episode_id": record["id"], "attempt": 1, "automatic": False,
            "no_progress": False, "observations": report}))]:
        return

    key = PREFIX + record["id"]
    ledger = ResearchDocumentLedger(recovery, rid, key, stamp)
    if ledger.record() != record:
        return
    # Match every dispatched outcome and verify its mandatory original event.
    outcomes = {}
    for row in report:
        url, status = row["url"], row["status"]
        entries = ledger.entry(record, url)["outcomes"]
        if status == "cancelled" and row.get("capture_started") is False:
            if entries:
                return
            continue
        if len(entries) != 1:
            return
        outcome = entries[0]
        if outcome["dispatch"] != stamp or outcome["status"] != status or outcome.get("observed_failures"):
            return
        operation_id = (row["retrieval"]["acquisition_receipt"]["operation_id"] if status == "retrieved"
                        else row.get("document_operation_id"))
        if outcome["id"] != operation_id:
            return
        outcomes[url] = outcome
    if set(outcomes) != set(record["documents"]):
        return
    row = failed[0]
    url = row["url"]
    outcome = outcomes[url]
    if outcome["failure"] != row["failure"]:
        return
    receipt_key = RECEIPTS + outcome["id"]
    receipt = {"version": 1, "incident": fault["incident_id"], "original_hold": hard,
               "outcome_hash": digest(outcome), "failure": _decoded_limit_failure(url)}
    pending = {"generation": stamp["generation"], "candidate_hash": stamp["candidate_hash"],
               "reason": "A retained research document exceeded the 4 MiB decoded body limit. "
                         "Use an independently verifiable source for its claims."}
    commit(store, rid, stamp, {CURRENT: {"id": record["id"], "key": key}, key: record,
                               HARD: hard, WAIT: None, "provider_research": None, fault_key: fault, receipt_key: None},
           {key: {**record, "collecting": False, "pending": pending}, HARD: None, receipt_key: receipt},
           ("research.body_limit_recovered", {"receipt": receipt_key, "incident": fault["incident_id"]}))


def retained_failure(store, rid, url, outcome, failure):
    if failure["code"] != "UNCLASSIFIED_ACQUISITION_ERROR":
        return failure
    receipt = store.get(rid, RECEIPTS + outcome["id"])
    if receipt is None:
        return failure
    projected = _decoded_limit_failure(url)
    if (receipt.get("version") != 1 or receipt.get("outcome_hash") != digest(outcome)
            or receipt.get("failure") != projected):
        raise StateConflict("Research body-limit correction lost its original outcome")
    return projected
