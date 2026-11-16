"""Finite environment lock exports bound to an already completed preparation."""
import re

from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .safe_files import read_regular
from .util import digest, scrub_text

GENERATOR = "environment_lock_exports"
VERSION = "1"
FILES = {"aa2-pip.lock": "requirements.lock", "aa2-conda.lock": "conda-explicit.lock"}
CONTRACT = digest({"version": VERSION, "generator": GENERATOR, "files": FILES})
PURPOSES = {("readme", "documentation"), ("readme", "delivery_recheck"), ("readme", "delivery_continuation"), ("implement", "delivery_repair"),
            ("implement", "final_task_repair"), ("implement", "final_task_recheck")}


def reserve(engine, ref, environment):
    """Freeze exact controller outputs, without granting an author any new path."""
    candidates = engine.authoring.candidates
    data = candidates.execution_state(ref)
    if data["spec"]["purpose"] == "delivery_continuation":
        from .delivery_design_reentry import require_final_export_source
        require_final_export_source(candidates, ref, data, publish=True)
    if ((data["spec"]["stage"], data["spec"]["purpose"]) not in PURPOSES
            or data["spec"]["contracts"].get(GENERATOR) != CONTRACT):
        raise StateConflict("Candidate did not declare the finite environment export contract")
    candidates.execution_binding(ref, [], environment=environment.execution_binding())
    completion = engine.store.get(ref.run, "candidate-environment/" + ref.id)
    expected = {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
        "resolution": environment.resolution, "candidate_source": environment.candidate_source}
    if (not completion or completion.get("status") != "completed" or completion.get("final_seal") != ref.seal
            or completion.get("environment") != expected
            or not re.fullmatch(r"[0-9a-f]{64}", environment.fingerprint)
            or not engine.environments.valid(environment.prefix, environment.fingerprint)):
        raise StateConflict("Environment export requires the exact completed candidate preparation")
    key = "candidate-environment-exports/" + ref.id
    saved = engine.store.get(ref.run, key)
    if saved is not None:
        proof = engine.artifacts.json(saved)
        if proof.get("candidate") != ref.model_dump() or proof.get("environment_completion") != completion:
            raise StateConflict("Environment export inputs changed after reservation")
        return saved
    outputs = {}
    for name, target in FILES.items():
        source = environment.prefix / name
        if not source.exists() and not source.is_symlink():
            continue
        raw = read_regular(source, 16 * 1024 * 1024).decode("utf-8")
        text = scrub_text(raw.replace(str(environment.prefix / "aa2-source"), "."))
        path = "docs/aa2/environments/" + environment.fingerprint + "/" + target
        outputs[path] = engine.artifacts.put(text.encode("utf-8"), "controller_environment_export")
    if (engine.store.get(ref.run, "candidate-environment/" + ref.id) != completion
            or not engine.environments.valid(environment.prefix, environment.fingerprint)):
        raise StateConflict("Completed environment changed while its exports were being frozen")
    proof = engine.artifacts.put({"version": 1, "candidate": ref.model_dump(), "spec_hash": digest(data["spec"]),
        "contract": CONTRACT, "environment_completion": completion, "outputs": outputs}, "candidate_environment_exports")
    engine.store.checkpoint(ref.run, key, proof)
    return proof


def output_proof(candidates, ref, data, generator, version, path):
    """An exact owned completion may resolve a fixed generator's late-bound path."""
    if generator != GENERATOR or version != VERSION:
        return None
    try:
        owner = candidates.store.get(ref.run, "candidate-environment-exports/" + ref.id)
        proof = candidates.artifacts.json(owner or {})
        initial = CandidateRef.model_validate(proof["candidate"])
        completion = candidates.store.get(ref.run, "candidate-environment/" + ref.id)
        environment = proof["environment_completion"]["environment"]
        fingerprint = environment["fingerprint"]
        allowed = {"docs/aa2/environments/" + fingerprint + "/" + target for target in FILES.values()}
        if data["spec"]["purpose"] == "delivery_continuation":
            from .delivery_design_reentry import require_final_export_source
            require_final_export_source(candidates, ref, data)
        if (proof.get("version") != 1 or proof.get("contract") != CONTRACT
                or (data["spec"]["stage"], data["spec"]["purpose"]) not in PURPOSES
                or data["spec"]["contracts"].get(GENERATOR) != CONTRACT or proof.get("spec_hash") != digest(data["spec"])
                or initial.model_copy(update={"seal": ref.seal}) != ref or initial.seal not in data["seals"]
                or completion != proof["environment_completion"] or completion.get("status") != "completed"
                or completion.get("final_seal") != initial.seal or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or not set(proof["outputs"]) <= allowed or path not in proof["outputs"]):
            raise StateConflict("Environment output lost its exact owned completion and finite target")
        candidates.artifacts.bytes(proof["outputs"][path])
        return owner, proof["outputs"][path]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Environment export proof is unavailable or corrupt") from exc
