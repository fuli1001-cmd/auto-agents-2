"""External roots join the original run CAS; they cannot be appended after freeze."""
import copy
import shutil
from pathlib import Path

import pytest
from test_skill_external_inputs import roots as roots_fixture
from test_skill_policy import source as source_fixture

from auto_agents_2 import skill_external_inputs
from auto_agents_2.codex_skill_domains import describe, describe_invocation
from auto_agents_2.errors import AA2Error
from auto_agents_2.skill_repo_domain import ADAPTER
from auto_agents_2.workspace import git

roots, source = roots_fixture, source_fixture


def binding(source, roots):
    descriptor, _, _, _ = roots
    layout = {"cwd": ".", "additional_dirs": [], "native_identity": descriptor["invocation"]["native_identity"], "adapter": ADAPTER}
    origin = source.service.bind_observed_origin(source.run, source.project, source.base,
        target=git(source.project, "symbolic-ref", "--short", "HEAD"), repo_layout=layout)
    external = source.service.bind_external_domains(source.run, descriptor)
    return dict(origin_worktree_ref=origin, package_paths=[".agents/skills/demo"], external_descriptor=external)


@pytest.mark.parametrize("binding_version", [1, 2])
def test_all_declared_layer_roots_freeze_in_one_run_policy_and_replay_only_archived_content(
        source, roots, monkeypatch, binding_version):
    if binding_version == 2:
        old = roots[0]
        layers = copy.deepcopy(old["layers"])
        for layer in layers["layers"]:
            layer["disabled"] = False
        invocation = {**old["invocation"], "mode": "fresh_exec", "config_cwd": old["invocation"]["cwd"],
            "codex_home_identity": "fixture-native-root", "argv_identity": "fixture-native-argv",
            "configuration_identity": "fixture-all-inputs", "configuration_observation": "declared_exec_input",
            "plugins_effective": "unknown"}
        descriptor = describe_invocation(invocation=invocation, layers=layers, plugins=old["plugins"],
                                        extra_roots=old["extra_roots"], extra_roots_origin="explicit_inventory")
        roots = (descriptor, *roots[1:])
    args = binding(source, roots)
    ref = source.service.freeze_once(source.run, source.base, source.bindings, source.authority, **args)
    policy = source.service.require_policy(source.run, ref)
    assert policy.version == 2 and len(policy.external_roots) == 4
    assert [row["root"]["scope"] for row in policy.external_roots] == ["User", "User", "System", "Admin"]
    system = next(row for row in policy.external_roots if row["root"]["scope"] == "System")
    assert source.service.artifacts.bytes(system["entries"]["demo/scripts/helper"]["object"]) == b"fixture\x00\xff"
    assert system["native_fingerprint_match"] == "unproven" and policy.qualification == "content_identity_only"
    shutil.rmtree(Path(roots[0]["invocation"]["codex_home"]) / "skills")
    shutil.rmtree(source.package)
    monkeypatch.setattr(skill_external_inputs, "observe", lambda *a, **k: pytest.fail("frozen native root rediscovered"))
    monkeypatch.setattr(source.service, "_capture", lambda *a, **k: pytest.fail("frozen original package recaptured"))
    assert source.service.freeze_once(source.run, source.base, source.bindings, source.authority, **args) == ref
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


def test_bound_domains_cannot_be_omitted_or_replaced_by_another_native_generation(source, roots):
    args = binding(source, roots)
    with pytest.raises(AA2Error, match="exact bound external"):
        source.service.freeze_once(source.run, source.base, source.bindings, source.authority,
            **{k: v for k, v in args.items() if k != "external_descriptor"})
    original = source.store.get(source.run, "skills/external-domain-inputs")
    descriptor = copy.deepcopy(roots[0])
    descriptor["extra_roots"]["generation"] += 1
    changed = describe(layers=descriptor["layers"], plugins=descriptor["plugins"], extra_roots=descriptor["extra_roots"], **descriptor["invocation"])
    with pytest.raises(AA2Error, match="cannot replace"):
        source.service.bind_external_domains(source.run, changed)
    assert source.store.get(source.run, "skills/external-domain-inputs") == original
    assert source.store.get(source.run, "skills/policy") is None
    with source.store.connect() as db:
        assert source.store.checkpoint_rows_db(db, source.run, prefix="skills/external-domain-conflicts/")


@pytest.mark.parametrize("fault", ["capture_interrupted", "late_root", "guard_drift"])
def test_external_capture_unknown_or_changed_inputs_never_publish_or_recapture(source, roots, monkeypatch, fault):
    args = binding(source, roots)
    observe, put = skill_external_inputs.observe, source.service.artifacts.put
    calls = []
    def interrupted(*items, **kwargs):
        value = observe(*items, **kwargs)
        if kwargs.get("artifacts"):
            calls.append(value["root"]["path"])
            if fault == "capture_interrupted":
                raise OSError("controlled interruption after completed external observation")
            if fault == "late_root" and value["root"]["scope"] == "Admin":
                target = Path(value["root"]["path"]) / "new/nested"
                target.mkdir(parents=True)
                (target / "SKILL.md").write_text("preserve late administrator skill")
        return value
    def changed_guard(value, kind="document"):
        ref = put(value, kind)
        if kind == "task_skill_policy" and fault == "guard_drift":
            source.store.checkpoint(source.run, "skills/external-domain-inputs", {"hash": "changed"})
        return ref
    monkeypatch.setattr(skill_external_inputs, "observe", interrupted)
    monkeypatch.setattr(source.service.artifacts, "put", changed_guard)
    with pytest.raises((AA2Error, OSError)):
        source.service.freeze_once(source.run, source.base, source.bindings, source.authority, **args)
    before = list(calls)
    with pytest.raises(AA2Error):
        source.service.freeze_once(source.run, source.base, source.bindings, source.authority, **args)
    assert calls == before and source.store.get(source.run, "skills/policy") is None
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}
    if fault == "late_root":
        assert next(row for row in calls if row.endswith("admin/skills"))
    with source.store.connect() as db:
        assert source.store.checkpoint_rows_db(db, source.run, prefix="skills/admission-objects/")
