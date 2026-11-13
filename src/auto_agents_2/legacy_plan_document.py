"""Exact old controller document modes at a new plan's Git handoff.

Historical atomic_write used 0600. Git records only its executable bit; this
receipt binds the physical preimage without changing the historical record or
making arbitrary mode drift acceptable.
"""
import os
import stat

from .faults import StateConflict
from .safe_files import directory_fd, regular_file
from .util import digest

PATH = "docs/aa2/plan.md"


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_mode,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink]


def observe(work, plan):
    if "output_protocol" in plan or not isinstance(plan.get("document"), str):
        return None
    path = work / PATH
    try:
        with directory_fd(work) as root, directory_fd(path.parent) as parent:
            with regular_file(parent, path.name) as stream:
                before = os.fstat(stream.fileno())
                if stat.S_IMODE(before.st_mode) != 0o600:
                    return None
                if before.st_nlink != 1:
                    raise StateConflict("Historical controller document has an unowned hard-link alias")
                expected = plan["document"].encode()
                body = stream.read(len(expected) + 1)
                after = os.fstat(stream.fileno())
                if _identity(before) != _identity(after) or body != expected:
                    raise StateConflict("Historical plan document differs from its recorded controller output")
                root_info = os.fstat(root)
                return {"version": 1, "path": PATH, "plan_hash": digest(plan),
                        "root": [root_info.st_dev, root_info.st_ino, stat.S_IMODE(root_info.st_mode)],
                        "identity": _identity(before), "hash": digest(body), "mode": 0o600}
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise StateConflict("Historical plan document cannot be safely observed") from exc


def require(work, pending):
    receipt = pending.get("legacy_plan_document")
    expected = pending["spec"]["contracts"].get("legacy_plan_document")
    if "legacy_plan_document" not in pending and "legacy_plan_document" not in pending["spec"]["contracts"]:
        return
    plan = pending["context"]["plan"]
    if (not receipt or expected != digest(receipt)
            or receipt.get("plan_hash") != pending["spec"]["contracts"]["base_plan"]
            or observe(work, plan) != receipt):
        raise StateConflict("Historical plan document preimage changed; preserve the pending candidate")


def _reservation(candidates, ref, data, target):
    spec = data["spec"]
    operation = spec["operation"]
    if spec["purpose"] != "plan_amendment" or not operation.startswith("recovery/patch/"):
        raise StateConflict("Historical document preimage has no plan owner")
    pending = candidates.store.get(ref.run, "candidate/plan-amendment/" + operation.removeprefix("recovery/patch/"))
    if (not pending or pending.get("spec") != spec or pending.get("candidate") != ref.model_dump()
            or pending.get("integration") != str(target)
            or pending.get("base_commit") != data["baseline"]["commit"]):
        raise StateConflict("Historical document preimage lost its exact plan reservation")
    receipt = pending.get("legacy_plan_document")
    if (not receipt or digest(receipt) != spec["contracts"]["legacy_plan_document"]
            or receipt.get("version") != 1 or receipt.get("path") != PATH or receipt.get("mode") != 0o600
            or receipt.get("plan_hash") != spec["contracts"]["base_plan"]):
        raise StateConflict("Historical plan document receipt differs from the reserved contract")
    return pending


def handoff_preimage(candidates, ref, data, target, path, before):
    """Only this reserved plan amendment may consume its exact old 0600 file."""
    if "legacy_plan_document" not in data["spec"]["contracts"] or path != PATH:
        return before
    pending = _reservation(candidates, ref, data, target)
    require(target, pending)
    receipt = pending["legacy_plan_document"]
    if not before or before["kind"] != "file" or before["mode"] != 0o644 or before["hash"] != receipt["hash"]:
        raise StateConflict("Historical document does not match the accepted Git preimage")
    return {**before, "mode": receipt["mode"]}


def mode_intent(candidates, ref, data, target, seal):
    """Git cannot express 0600→0644 when the blob and executable bit stay equal."""
    if ("legacy_plan_document" not in data["spec"]["contracts"]
            or any(row["path"] == PATH for row in seal.delta)):
        return None
    pending = _reservation(candidates, ref, data, target)
    receipt = pending["legacy_plan_document"]
    entry = seal.entries.get(PATH, {})
    before = data["baseline"]["accepted_entries"].get(PATH, {})
    if (entry.get("kind") != "file" or entry.get("mode") != 0o644
            or entry.get("hash") != receipt["hash"] or entry != before):
        raise StateConflict("Historical mode-only handoff lacks an unchanged accepted document")
    return receipt


def require_mode_preimage(candidates, ref, data, target):
    require(target, _reservation(candidates, ref, data, target))


def finish_mode(target, intent):
    """Reconcile one journaled mode operation, never rewrite or refresh bytes.

An interrupted chmod admits only the exact same inode/bytes/mtime and expected
0644 mode. Its changed ctime is not permission to adopt a different file.
"""
    receipt = intent.get("legacy_plan_mode")
    if receipt is None:
        return
    path = target / PATH
    try:
        with directory_fd(target) as root, directory_fd(path.parent) as parent:
            with regular_file(parent, path.name) as stream:
                root_info = os.fstat(root)
                before = os.fstat(stream.fileno())
                actual = _identity(before)
                expected = receipt["identity"]
                body = stream.read(expected[3] + 1)
                if (receipt["root"] != [root_info.st_dev, root_info.st_ino, stat.S_IMODE(root_info.st_mode)]
                        or digest(body) != receipt["hash"] or _identity(os.fstat(stream.fileno())) != actual):
                    raise StateConflict("Historical mode handoff source changed")
                if stat.S_IMODE(before.st_mode) == 0o600:
                    if actual != expected:
                        raise StateConflict("Historical mode handoff preimage changed")
                    os.fchmod(stream.fileno(), 0o644)
                    os.fsync(stream.fileno())
                elif (stat.S_IMODE(before.st_mode) != 0o644
                      or any(actual[i] != expected[i] for i in (0, 1, 3, 4, 6))):
                    raise StateConflict("Historical mode handoff has an unowned postimage")
                after = os.fstat(stream.fileno())
                current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino):
                    raise StateConflict("Historical mode handoff target was replaced")
    except (OSError, ValueError) as exc:
        raise StateConflict("Historical mode handoff cannot be safely reconciled") from exc
