"""Finite environment outputs independent of model authoring paths."""
from pathlib import Path

from .candidate_workspace import canonical
from .errors import ControllerContractError
from .faults import StateConflict
from .profiles import package_manifest
from .readview import sensitive
from .util import digest


LOCK = "npm-package-lock-only"
TYPES = "next-typegen"
NAMES = {LOCK: "package-lock.json", TYPES: "next-env.d.ts"}
KIND = "candidate_environment_outputs"


def _key(ref):
    return "candidate-environment-outputs/" + ref.id


def required_outputs(work, profile):
    outputs = {}
    for root in profile.node_roots:
        relative = root.relative_to(work)
        if not (root / NAMES[LOCK]).exists():
            outputs[(relative / NAMES[LOCK]).as_posix()] = LOCK
        if (root / "tsconfig.json").is_file():
            manifest = package_manifest(root / "package.json")
            if "next" in {**manifest.get("dependencies", {}), **manifest.get("devDependencies", {})}:
                outputs[(relative / NAMES[TYPES]).as_posix()] = TYPES
    return outputs


def missing_outputs(data, required):
    return {path: generator for path, generator in required.items() if path not in data["spec"]["generated_paths"]}


def reserve(candidates, ref, profile, plan):
    """Bind plan-declared inputs to built-in generators on this sealed task source."""
    if not profile.node_roots:
        return
    data = candidates.execution_state(ref)
    candidates.verify_seal(ref, ref.seal)
    work = Path(ref.source)
    missing = missing_outputs(data, required_outputs(work, profile))
    if not missing:
        return
    spec = data["spec"]
    plan_data = plan.model_dump() if plan is not None else None
    store = candidates.store
    task = next((task for task in plan.tasks if task.id == spec["task"]), None) if plan else None
    owner_key = "develop/task/" + spec["task"]
    owner = store.get(ref.run, owner_key, {})
    commands = [*plan.runtime_prepare, *task.checks] if task else []
    inputs = {name for command in commands for name in command.inputs}
    if (not task or spec["stage"] != "implement" or spec["purpose"] not in {"implementation", "task_repair"}
            or data.get("initialization") or data.get("inspection_owner")
            or spec["operation"] != owner_key or spec["allowed_paths"] != task.allowed_paths
            or store.get(ref.run, "plan") != plan_data or spec["contracts"].get("plan") != digest(plan_data)
            or owner.get("candidate") != ref.model_dump() or owner.get("contracts") != spec["contracts"]
            or owner.get("phase") != "sealed"
            or any(sensitive(Path(path), spec["sensitive_paths"]) for path in missing)):
        raise ControllerContractError("environment_generator_output_registration")
    undeclared = {path: generator for path, generator in missing.items() if path not in inputs}
    if undeclared:
        from .environment_plan_repair import plan_gap
        raise plan_gap(task, ref, plan, undeclared)
    value = {"version": 1, "candidate": ref.model_dump(), "spec": digest(spec), "plan": digest(plan_data),
             "outputs": dict(sorted(missing.items()))}
    pointer = candidates.artifacts.put(value, KIND)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        get = lambda key: store.checkpoint_get_db(db, ref.run, key)
        if (get("plan") != plan_data or get(owner_key) != owner or get(candidates._key(ref.id)) != data
                or get(_key(ref)) not in (None, pointer)):
            raise StateConflict("Environment output reservation changed before publication")
        store._put(db, ref.run, _key(ref), pointer)


def output_proof(candidates, ref, data, generator, path):
    """Check the original finite reservation, including after a derived seal is published."""
    if generator not in NAMES or Path(path).name != NAMES[generator]:
        return None
    pointer = candidates.store.get(ref.run, _key(ref))
    if pointer is None:
        return None
    try:
        value = candidates.artifacts.json(pointer)
        initial = value["candidate"]
        if (pointer.get("kind") != KIND or value["version"] != 1
                or {**initial, "seal": ref.seal} != ref.model_dump() or initial["seal"] not in data["seals"]
                or value["spec"] != digest(data["spec"]) or value["plan"] != data["spec"]["contracts"].get("plan")
                or any(canonical(name) != name or Path(name).name != NAMES[kind]
                       or sensitive(Path(name), data["spec"]["sensitive_paths"]) for name, kind in value["outputs"].items())):
            raise StateConflict("Environment output reservation no longer belongs to this sealed task")
        return pointer if value["outputs"].get(path) == generator else None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Environment output reservation is unavailable or invalid") from exc


def ready_before_generation(candidates, ref, profile, saved):
    """Resume the saved environment only before the first late-registered generator."""
    data = candidates.record(ref)
    if (data.get("pending_derivation") or data.get("derivation_intents") or data.get("derivations")
            or data.get("inspection_owner") or data.get("initialization")
            or any(data.get(name) for name in ("failed_installation", "failed_preparation", "failed_generator"))
            or set(saved) != {"version", "status", "input_seal", "plan_hash"} or saved["version"] != 1
            or not profile.node_roots):
        return False
    work = Path(ref.source)
    first_lock = (profile.node_roots[0].relative_to(work) / NAMES[LOCK]).as_posix()
    if missing_outputs(data, required_outputs(work, profile)).get(first_lock) != LOCK:
        return False
    return all(not any(Path(mount["backing"]).iterdir()) for mount in data["runtime_mounts"])
