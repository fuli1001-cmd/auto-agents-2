"""Durable managed cleanup facts for provider readers as well as writers."""
from pathlib import Path

from .faults import StateConflict


def fact(store, run, attempt, *, operation, stage, provider, config_hash, input_identity, process, outcome):
    if process is None or not process.cleanup_confirmed:
        return None  # No fabricated not-started or PID-disappearance proof.
    if process.record.parent != store.root / "processes" or process.command_pid is None:
        raise StateConflict("Provider cleanup has no owned managed launch identity")
    return {"version": 1, "run": run, "attempt": attempt, "operation": operation, "stage": stage,
        "provider": provider, "config_hash": config_hash, "input_identity": input_identity,
        "status": "cleaned", "supervisor": str(process.record), "supervisor_pid": process.pid,
        "command_pid": process.command_pid, "process_start": process.start, "outcome": outcome}
def retain(store, run, attempt, **inputs):
    value = fact(store,run,attempt,**inputs)
    if value is None:
        return None
    key = "provider-cleanup/" + attempt
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = store.checkpoint_get_db(db, run, key)
        if previous not in (None, value):
            raise StateConflict("Provider cleanup receipt identity changed")
        store._put(db, run, key, value)
    return value


def require(store, run, started, *, db):
    """Consume an owned cleanup fact, never an exit event or missing PID."""
    attempt = started["attempt"]
    value = store.checkpoint_get_db(db, run, "provider-cleanup/" + attempt)
    if (not value or value.get("version") != 1 or value.get("run") != run
            or value.get("status") != "cleaned" or value.get("attempt") != attempt
            or any(not started.get(key) or value.get(key) != started[key]
                   for key in ("operation", "stage", "provider", "config_hash"))
            or not value.get("input_identity")
            or Path(value.get("supervisor", "")).parent != store.root / "processes"
            or any(type(value.get(key)) is not int or value[key] <= 0 for key in ("command_pid", "supervisor_pid"))
            or not value.get("process_start")
            or value.get("outcome") not in {"success", "error", "interrupted"}):
        raise StateConflict("skill_origin_managed_launch_cleanup_unproven")
    return value
