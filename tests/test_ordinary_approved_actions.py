"""Approved action bytes cross the ordinary launch boundary as read-only inputs."""
from pathlib import Path

import pytest

from authority_review_fixtures import authority_review
from test_approved_actions import action_fixture, transport_receipt
from test_candidate_workspace import sealed
from test_ordinary_dispatch import fixture_runtime, launch, product, source
from test_ordinary_provider_ticket import make_spec

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
from auto_agents_2.errors import ProviderError
from auto_agents_2.models import ImplementationMetadata, ReviewResult
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.util import digest
from auto_agents_2.workspace import tree_hash


class Received(Exception):
    """Stop the fixture after the native result, before real candidate edits."""


def material_reader(engine, receipt):
    """Check the exact bytes and the actual projected mount at child entry."""
    stub = engine.project.parent / "inert-bwrap"
    sentinel = engine.project.parent / "read-proof"
    verification = """
import hashlib, json
wire = payload
if kind != 'codex':
    wire = json.loads(wire)['message']['content']
approval = json.loads(wire.split('<context>\\n', 1)[1].split('\\n</context>', 1)[0])['prototype_approval']
material = approval['browser_actions']
reference = material['artifact']
assert material['required_read'] and material['source_ref'] == 'prototype_approval.browser_actions'
location = pathlib.Path(reference['location'])
raw = location.read_bytes()
assert hashlib.sha256(raw).hexdigest() == reference['hash'] == EXACT
actions = json.loads(raw)
assert len(actions) == 915
logical = hashlib.sha256(json.dumps(actions, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
assert logical == approval['actions_hash'] == approval['human']['actions_hash'] == LOGICAL
# Mounts are the actual compiled wrapper argv, not permissions of the inert substitute.
mounts = [(flag, pathlib.Path(target)) for flag, target in
          zip(argv[:argv.index('--')], argv[2:argv.index('--')])
          if flag in ('--bind', '--ro-bind') and location.is_relative_to(target)]
assert mounts and mounts[-1][0] == '--ro-bind', (str(location), mounts)
pathlib.Path(SENTINEL).write_text(logical)
""".replace("EXACT", repr(receipt["browser_actions"]["artifact"]["hash"])).replace(
        "LOGICAL", repr(receipt["actions_hash"])).replace("SENTINEL", repr(str(sentinel)))
    script = stub.read_text()
    read = "payload = sys.stdin.buffer.read().decode()"
    assert script.count(read) == 1
    stub.write_text(script.replace(read, read + "\n" + verification))
    return stub, sentinel


def invalid_material(engine, receipt, monkeypatch, damage, *, router=None):
    """Damage only a synthetic artifact after freezing; no child may spawn."""
    router = engine.agent if router is None else router
    prepare = router._prepare_context
    ref = receipt["browser_actions"]["artifact"]
    artifact = engine.store.root / "artifacts" / ref["hash"][:2] / ref["hash"]

    def disturb(*args, **kwargs):
        result = prepare(*args, **kwargs)
        if damage == "missing":
            artifact.unlink()
        else:
            artifact.write_bytes(b"wrong approved actions")
        return result

    def no_spawn(*args, **kwargs):
        pytest.fail("Invalid approved actions reached the provider launch")

    monkeypatch.setattr(router, "_prepare_context", disturb)
    monkeypatch.setattr("auto_agents_2.ordinary_dispatch.spawn", no_spawn)


def assert_material_read(store, run, operation, receipt, sentinel):
    assert sentinel.read_text() == receipt["actions_hash"]
    manifest = store.get(run, "materials/" + operation)
    assert manifest["omitted_mandatory_content"] == []
    assert receipt["browser_actions"]["artifact"]["hash"] in {row["hash"] for row in manifest["materials"]}
    with store.connect() as db:
        keys = list(store.checkpoint_keys_db(db, run, prefix="presentation/" + operation + "/"))
    assert len(keys) == 1
    saved = store.get(run, keys[0])
    frozen = ArtifactStore(store.root).json(saved["artifact"])
    assert frozen["payload"]["prototype_approval"]["browser_actions"] == receipt["browser_actions"]


@pytest.mark.parametrize("damage", [None, "missing", "corrupt"])
async def test_implementation_receives_required_approved_actions(product, monkeypatch, damage):
    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    spec = make_spec(source, implementation=True)
    actions=action_fixture()
    receipt=transport_receipt(store, actions)
    context={"task":{"id":"T1"}, "prototype_approval":receipt}
    store.checkpoint(run, spec.operation, {"output_protocol": spec.protocol, "phase":"authoring",
        "generation": spec.generation, "contracts": spec.contracts, "request":context})
    store.checkpoint(run,"task_state/T1", {"revision":1,"implementation":"in_progress"})
    fixture_runtime(engine,alias,kind,monkeypatch,response=ImplementationMetadata(summary="verified fixture").model_dump_json(),case="success")
    _, sentinel = material_reader(engine, receipt)
    if not damage:
        invoke=engine.agent.invoke
        async def check(*args, **kwargs):
            result=await invoke(*args,**kwargs)
            assert result.summary == "verified fixture"
            assert_material_read(store, run, args[5], receipt, sentinel)
            raise Received
        monkeypatch.setattr(engine.agent,"invoke",check)
        with launch.controller_lock(store.root), pytest.raises(Received):
            await engine.authoring.generate(spec,source.base,context)
    else:
        invalid_material(engine, receipt, monkeypatch, damage)
        with launch.controller_lock(store.root), pytest.raises(ProviderError,match="unavailable|invalid"):
            await engine.authoring.generate(spec,source.base,context)
        assert not sentinel.exists()


@pytest.mark.parametrize("damage", [None, "missing", "corrupt", "completion"])
async def test_review_receives_required_approved_actions(product, monkeypatch, damage):
    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    spec = make_spec(source, implementation=True)
    actions=action_fixture()
    receipt=transport_receipt(store, actions)
    request={"task":{"id":"T1"},"prototype_approval":receipt}
    candidates=engine.authoring.candidates
    ref=sealed(candidates,candidates.create(spec,source.base),lambda work:None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    access=WorkspaceAccess(mode="read_only",purpose="implementation_review",candidate=ref,input_seal=ref.seal)
    work=Path(ref.source)
    data=candidates.record(ref)
    scope=lambda: source_identity_scope(ref,data["spec"]["sensitive_paths"],data["placeholders"])
    with scope():
        checked=tree_hash(work)
        checks=[{"exit_code":0,"argv":["controlled-fixture-check"]}]
        metadata=ImplementationMetadata(summary="retained synthetic source").model_dump()
        obs=["implementation","T1",7]
        store.checkpoint(run,"task_state/T1",{"revision":1,"implementation":"in_progress"})
        assert ReviewEvidence(store).retain(run,"develop/review-evidence/T1",checks,updates={spec.operation:{
            "output_protocol":spec.protocol,"phase":"tested","generation":spec.generation,"contracts":spec.contracts,
            "request":request,"checks":checks,"candidate":ref.model_dump(),"source_hash":checked,
            "observation_id":obs,"implementation":metadata}})
        op=spec.operation+"/candidate-review/"+digest([ref.seal,obs,None])
        raw={**request,"checks":checks,"review_kind":"implementation","source_hash":checked,
             "candidate_seal":ref.seal,"implementation":metadata,"project":{"fixture":"original"},
             "verification_observation":{"checks_hash":digest(checks),"source_hash":checked}}
        context,schema=engine._prepare_invocation_context("review",raw,ReviewResult,work,run,op,access)
        response=authority_review(context).model_dump_json()
    if damage == "completion":
        fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="authority-completion")
        with launch.controller_lock(store.root), scope():
            result = await engine._invoke("review", raw, ReviewResult, work, run, op, fresh=True, workspace_access=access)
            assert result.approved and store.get(run, "invocation/" + op)["completion"]
            assert candidates.record(ref) == data
        return
    fixture_runtime(engine,alias,kind,monkeypatch,response=response,case="success")
    _, sentinel = material_reader(engine, receipt)
    async def invoke():
        return await engine.agent.invoke("review",context,schema,work,run,op,True,access=access)
    if not damage:
        with launch.controller_lock(store.root), scope():
            result=await invoke()
        assert result.approved
        assert_material_read(store, run, op, receipt, sentinel)
    else:
        invalid_material(engine, receipt, monkeypatch, damage)
        with launch.controller_lock(store.root), scope(), pytest.raises(ProviderError,match="unavailable|invalid"):
            await invoke()
        assert not sentinel.exists()


@pytest.mark.parametrize("damage", [None, "missing", "corrupt"])
async def test_protection_receives_required_approved_actions(product, monkeypatch, damage):
    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    spec = make_spec(source, implementation=True)
    actions=action_fixture()
    receipt=transport_receipt(store, actions)
    request={"project":{"fixture":"original"},"purpose":"preserve assertions","prototype_approval":receipt}
    candidates=engine.authoring.candidates
    def edit(work):
        (work/"tests").mkdir(exist_ok=True)
        (work/"tests/test_change.py").write_text("def test_placeholder():\n    assert True\n")
    ref=sealed(candidates,candidates.create(spec, source.base), edit)
    precheck=candidates.precheck(ref)
    assert candidates.artifacts.json(precheck)["protected_paths"]
    response="{}"
    fixture_runtime(engine,alias,kind,monkeypatch,response=response,case="success")
    stub, sentinel = material_reader(engine, receipt)
    invoke=engine.agent.invoke
    ready=stub.read_text()
    async def observe(stage,context,*args,**kw):
        checked=authority_review(context).model_dump_json()
        stub.write_text(ready.replace("'{}'",repr(checked),1))
        result=await invoke(stage,context,*args,**kw)
        assert result.approved
        assert_material_read(store, run, args[3], receipt, sentinel)
        raise Received
    monkeypatch.setattr(engine.agent,"invoke",observe)
    if not damage:
        with launch.controller_lock(store.root), pytest.raises(Received):
            await engine.authoring.review_protection(ref,request)
    else:
        invalid_material(engine, receipt, monkeypatch, damage)
        with launch.controller_lock(store.root), pytest.raises(ProviderError,match="unavailable|invalid"):
            await engine.authoring.review_protection(ref,request)
        assert not sentinel.exists()
