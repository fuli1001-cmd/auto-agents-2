"""Durable managed cleanup facts for provider readers as well as writers."""
from .faults import StateConflict


def retain(store, run, attempt, *, operation, stage, provider, config_hash, input_identity, process, outcome):
    if process is None or not process.cleanup_confirmed:
        return None  # No fabricated not-started or PID-disappearance proof.
    if process.record.parent != store.root / "processes" or process.command_pid is None:
        raise StateConflict("Provider cleanup has no owned managed launch identity")
    value = {"version": 1, "run": run, "attempt": attempt, "operation": operation, "stage": stage,
        "provider": provider, "config_hash": config_hash, "input_identity": input_identity,
        "status": "cleaned", "supervisor": str(process.record), "supervisor_pid": process.pid,
        "command_pid": process.command_pid, "process_start": process.start, "outcome": outcome}
    key = "provider-cleanup/" + attempt
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = store.checkpoint_get_db(db, run, key)
        if previous not in (None, value):
            raise StateConflict("Provider cleanup receipt identity changed")
        store._put(db, run, key, value)
    return value
