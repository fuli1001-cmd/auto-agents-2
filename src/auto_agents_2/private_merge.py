"""Private Git tree merge mechanics, without source acceptance or ref publication."""
from .faults import StateConflict


def validate_configuration(controller):
    # Do not run repository-configured programs before source protection.
    status, _ = controller.run("config", "--get-regexp", r"^(merge\..*\.driver|filter\..*\.(clean|smudge|process))$",
                               return_status=True)
    if status != 1:
        raise StateConflict("Private merge cannot execute custom merge/filter drivers")
    status, default = controller.run("config", "--get", "merge.default", return_status=True)
    if status not in {0, 1} or status == 0 and default.strip() not in {b"text", b"binary", b"union"}:
        raise StateConflict("Private merge has an unsupported default merge driver")


def public_tree(controller, entries):
    controller.run("read-tree", "--empty")
    rows = b"".join(entry["mode"].encode() + b" " + entry["oid"].encode() + b"\t" + path.encode() + b"\0"
                    for path, entry in sorted(entries.items()))
    controller.run("update-index", "-z", "--index-info", raw=rows)
    paths = b"".join(path.encode() + b"\0" for path in sorted(entries))
    attrs = controller.run("check-attr", "--cached", "-z", "--stdin", "filter", "ident",
                           "working-tree-encoding", "merge", raw=paths).split(b"\0")
    for index in range(0, len(attrs) - 1, 3):
        allowed = {b"unspecified", b"unset"}
        if attrs[index + 1] == b"merge":
            allowed |= {b"set", b"text", b"binary", b"union"}
        if attrs[index + 2] not in allowed:
            raise StateConflict("Private merge requires unsupported source conversion or merge attributes")
    tree = controller.run("write-tree").decode().strip()
    if controller.entries(tree) != entries:
        raise StateConflict("Private merge projection differs from its input tree")
    return tree


def merge_trees(controller, artifacts, base_tree, incoming_tree, retained_tree, public, *, sensitive_paths):
    from .workspace import CandidateGit
    controller.run("-c", "core.autocrlf=false", "read-tree", "--reset", "-u", incoming_tree)
    status, _ = controller.run("-c", "core.autocrlf=false", "-c", "rerere.enabled=false",
        "-c", "merge.renormalize=false", "merge-recursive", base_tree, "--", incoming_tree, retained_tree,
        return_status=True)
    if status not in {0, 1}:
        raise StateConflict("Private Git merge failed; preserve its inputs and workspace")
    conflicts = []
    for row in controller.run("ls-files", "-u", "-z").split(b"\0"):
        if row:
            meta, path = row.split(b"\t", 1)
            mode, oid, stage = meta.decode().split()
            conflicts.append({"path": path.decode("utf-8"), "mode": mode, "oid": oid, "stage": int(stage),
                "object": artifacts.put(controller.blob(oid), "candidate_conflict_input")})
    if bool(conflicts) != (status == 1):
        raise StateConflict("Private merge status does not match its retained conflict index")
    tree = controller.run("write-tree").decode().strip() if not conflicts else None
    conflict_tree = None
    if conflicts:
        from types import SimpleNamespace

        from .candidate_workspace import collect
        # Preserve the actual unmerged index. A separate private index
        # captures controller-produced conflict material for the next writer.
        conflict_control = controller.control / "conflict-tree"
        conflict_control.mkdir()
        conflict_git = CandidateGit(controller.project, controller.source, conflict_control)
        entries = collect(controller.source, artifacts, sensitive_paths=sensitive_paths)
        conflict_tree = conflict_git.build_tree({"tree": incoming_tree, "inherited": {}, "public": public},
            SimpleNamespace(entries=entries), artifacts)
    return tree, conflict_tree, conflicts
