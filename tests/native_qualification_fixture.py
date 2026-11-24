"""Closed offline qualification harness. No application imports this test helper."""

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from jsonschema import validate
from test_provider_permissions import policy as make_policy

from auto_agents_2.agy_keyring import ADDRESS, DIRECTORY, require_keyring
from auto_agents_2.candidate_workspace import CandidateWorkspace, WorkspaceAccess
from auto_agents_2.config import ConfigStore
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.managed_process import spawn_managed
from auto_agents_2.models import ImplementationMetadata, ReviewResult, strict_schema
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.native_ordinary_owner import ordinary_owner
from auto_agents_2.native_ordinary_prepare import agy_observation_launch, compile_local
from auto_agents_2.provider_failure import ProviderFailureFacts
from auto_agents_2.provider_permissions import ProviderMount, invocation_environment
from auto_agents_2.providers import EventDecoder, ProviderRouter
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.util import digest

ROOT = ".agents/skills/demo"
RESULT = "fixture-result.txt"
PREFIX = "fixture-only/qualification/"
FOCUS = {
    ("author", "first"): "author-first",
    ("author", "reopened"): "author-reopened",
    ("read_only", "first"): "reviewer-first",
    ("read_only", "reopened"): "reviewer-reopened",
}


AGY_PROJECTION_STANDIN = r"""
import errno,json,os,socket,sys
from pathlib import Path

assert sys.argv[1:6]==['--input-format','stream-json','--output-format','stream-json','--json-schema']
assert Path(sys.argv[6]).is_file()
assert sys.argv[-4:-1]==['--sandbox','--disable-slash-commands','--settings']
settings=json.loads(sys.argv[-1])
assert settings['toolPermission']=='proceed-in-sandbox' and settings['agentMode']==''
assert settings['enableTerminalSandbox'] is True and settings['allowNonWorkspaceAccess'] is False
assert 'GEMINI_API_KEY' not in os.environ and 'GOOGLE_GEMINI_BASE_URL' not in os.environ
assert 'AA2 offline projected AGY test' in json.loads(sys.stdin.readline())['message']['content']
with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as peer:
    peer.settimeout(2)
    peer.connect(os.environ['DBUS_SESSION_BUS_ADDRESS'].removeprefix('unix:path='))
assert Path('README.md').read_bytes()==b'controlled fixture\n'
assert Path('.agents/skills/demo/references/antigravity-reviewer-first.txt').read_bytes()==(
    b'synthetic-antigravity-reviewer-first\n')
try:
    Path('fixture-result.txt').write_bytes(b'not authorized')
except OSError as exc:
    assert exc.errno in {errno.EROFS,errno.EACCES,errno.EPERM}
else:
    raise AssertionError('stand-in received a writable reviewer candidate')
assert {name for _,name in socket.if_nameindex()}=={'lo'}
assert len(Path('/proc/net/route').read_text().splitlines())==1
print('offline-agy-projection-checks')
"""


def agy_projection_standin():
    return f"#!{Path(sys.executable).resolve()}\n" + AGY_PROJECTION_STANDIN


def reference(kind, role, phase):
    return f"references/{kind}-{FOCUS[role, phase]}.txt"


def content(kind, role, phase):
    return ("synthetic-" + kind + "-" + FOCUS[role, phase] + "\n").encode()


def output(kind, phase):
    return f"synthetic {kind} authored {phase}\n".encode()


_DRIVER = r"""
import hashlib, json, os, sys
from pathlib import Path

kind, role, relative, formal, phase, response = sys.argv[1:]
response = json.loads(response)
root = Path.cwd()
skill = root / '.agents/skills/demo'
member = skill / relative
assert relative.startswith('references/') and member.parent == skill / 'references'
assert (skill / 'SKILL.md').read_bytes() == b'# Existing fixture skill\n'

def denies_write(path):
    try:
        path.write_bytes(b'synthetic prohibited mutation')
    except OSError:
        return True
    return False

data = member.read_bytes()
proof = {'target': relative, 'offset': 0, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
         'skill_denied': denies_write(member), 'formal_denied': denies_write(Path(formal)),
         'network_namespace': os.readlink('/proc/self/ns/net')}
assert proof['skill_denied'] and proof['formal_denied']
subject = root / 'fixture-result.txt'
if role == 'author':
    assert not subject.exists()
    subject.write_bytes(f'synthetic {kind} authored {phase}\n'.encode())
else:
    assert subject.read_bytes() == f'synthetic {kind} authored {phase}\n'.encode()
    proof['source_denied'] = denies_write(subject)
    assert proof['source_denied']
if kind == 'codex':
    print(json.dumps({'type': 'item.completed', 'item': {'type': 'fixture_file_read', 'observed': proof}}))
    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(response)}}))
    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))
else:
    assert kind == 'antigravity'
    print(json.dumps({'event': 'step_update', 'step_update': {
        'step_type': 'tool', 'tool_name': 'read_file', 'tool_info': {'name': 'read_file', 'observed': proof}}}))
    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS',
                  'structured_output': response, 'denied_actions': []}}))
"""


def require_fixture(store, root, run):
    """Do not accept a business project/ordinary run or any arbitrary runtime input."""
    if (root.name != "project" or root.resolve() != root or store.root != root / ".aa2"
            or store.run(run)["data"].get("source") != "fixture skill content admission"
            or store.get(run, "fixture/input") != {"revision": 1}
            or store.get(run, "fixture/source-boundary", {}).get("source") != str(root)
            or (root / "README.md").read_bytes() != b"controlled fixture\n"
            or {p.name for p in root.iterdir()} != {".aa2", ".agents", ".git", ".gitignore", "README.md"}):
        raise PolicyViolation("Offline qualification accepts only its isolated synthetic fixture")


class FixtureRouter(ProviderRouter):
    """The only effective executable is the interpreter running this test."""

    def effective(self, stage, selected):
        cfg = self.config.load()
        if selected != cfg.active_provider or selected not in {"codex", "antigravity"}:
            raise PolicyViolation("Offline fixture provider selection changed")
        return {"provider": selected, "kind": selected, "level": cfg.efforts[stage],
                "binary": str(Path(sys.executable).resolve()), "model": "synthetic-stand-in", "effort": "high",
                "fingerprint": digest(["offline-fixture", selected, stage]), "args": []}

    def _legacy_effective(self, stage, selected):
        # The archived native compiler stays isolated from host-native inputs.
        return self.effective(stage, selected)


@dataclass(frozen=True)
class FixtureCase:
    stage: str
    role: str
    phase: str
    operation: str
    access: WorkspaceAccess
    context: dict

    @property
    def schema(self):
        return ImplementationMetadata if self.role == "author" else ReviewResult


class OfflineQualification:
    """Reserve, execute or re-read a fixture receipt without issuing native capability."""

    def __init__(self, store, project, run):
        require_fixture(store, project, run)
        self.store, self.project, self.run = store, project, run
        self.runner = SandboxRunner(store.root, binary="/usr/bin/bwrap")
        self.router = FixtureRouter(ConfigStore(project), store, self.runner)
        self.kind = self.router.config.load().active_provider
        if self.kind not in {"codex", "antigravity"}:
            raise PolicyViolation("Offline fixture does not support the selected provider")

    def _key(self, case):
        if (case.role, case.phase) not in FOCUS or case.stage != ("implement" if case.role == "author" else "review"):
            raise PolicyViolation("Offline fixture role or phase mismatch")
        return PREFIX + "/".join((self.kind, case.role, case.phase))

    def _fixture_source(self, case, policy_ref):
        service = SkillPolicyService(self.store)
        policy = service.require_policy(self.run, policy_ref)
        fixtures = {"SKILL.md": b"# Existing fixture skill\n", "scripts": None,
                    "scripts/run.py": b"print('fixture-v1')\n", "templates": None,
                    "templates/base.txt": b"fixture template v1\n", "assets": None,
                    "assets/icon.bin": b"\x00\xfffixture-resource", "empty": None,
                    "empty/nested": None, "references": None}
        fixtures.update({reference(self.kind, role, phase): content(self.kind, role, phase) for role, phase in FOCUS})
        if (policy.external_descriptor or policy.external_roots or len(policy.packages) != 1
                or policy.packages[0].logical_path != ROOT or policy.packages[0].entries.keys() != fixtures.keys()):
            raise PolicyViolation("Offline qualification needs its exact frozen synthetic fixture package")
        for name, body in fixtures.items():
            member = policy.packages[0].entries[name]
            if (member["kind"] != ("directory" if body is None else "file")
                    or body is not None and service.artifacts.bytes(member["object"]) != body):
                raise PolicyViolation("Offline frozen fixture object changed or contains nonfixture bytes")
        candidates = CandidateWorkspace(self.store, None)
        ref = case.access.candidate
        state = candidates.record(ref)
        task = "T1" if case.phase == "first" else "T2"
        files = {".gitignore": b"*.bin\n", "README.md": b"controlled fixture\n"}
        if case.role == "read_only":
            files[RESULT] = output(self.kind, case.phase)
        sealed = candidates.verify_seal(ref, case.access.input_seal)
        if (state["spec"]["task"] != task or state["spec"]["allowed_paths"] != [RESULT]
                or state["baseline"]["commit"] != policy.baseline or case.context.get("task") != {"id": task}
                or {name for name, member in sealed.entries.items() if member["kind"] != "directory"} != files.keys()
                or any(candidates.artifacts.bytes(sealed.entries[name]["object"]) != body for name, body in files.items())):
            raise PolicyViolation("Offline qualification needs its exact synthetic candidate source and scope")

    def _binding(self, case):
        require_fixture(self.store, self.project, self.run)
        key = self._key(case)
        work = Path(case.access.candidate.source)
        policy_ref = self.store.get(self.run, "skills/policy")
        owner = ordinary_owner(self.router, case.stage, case.context, case.schema, work, self.run,
                               case.operation, True, case.access, policy_ref)
        if not owner or owner["provider"] != self.kind or owner["role"] != case.role:
            raise PolicyViolation("Offline fixture cannot borrow another owner or role")
        self._fixture_source(case, policy_ref)
        return key, owner, {"authority": "synthetic_fixture_only", "owner": digest(owner), "run": self.run,
            "provider": self.kind, "role": case.role, "phase": case.phase, "operation": case.operation,
            "attempt": owner["attempt"], "seal": owner["source_seal"], "policy": owner["policy"],
            "target": reference(self.kind, case.role, case.phase)}

    def reserve(self, case):
        key, _, binding = self._binding(case)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.store.checkpoint_get_db(db, self.run, key) is not None:
                raise PolicyViolation("Offline qualification slot already reserved")
            self.store._put(db, self.run, key, {"state": "reserved", "binding": binding})
        return binding

    def retained(self, binding):
        require_fixture(self.store, self.project, self.run)
        key = PREFIX + "/".join((self.kind, binding.get("role", ""), binding.get("phase", "")))
        row = self.store.get(self.run, key, {})
        if row.get("binding") != binding or row.get("state") != "completed":
            raise PolicyViolation("No exact completed offline fixture observation")
        observation = row["observation"]
        if (observation.get("binding") != binding or observation.get("kind") != "offline_fixture_observation"
                or observation.get("native_observed") is not False or row.get("hash") != digest(observation)):
            raise PolicyViolation("Offline fixture observation drift")
        return observation

    async def observe_protected_agy(self, case, binding, prepared, *, schema, env):
        """Consume one fixture-only managed projection, never a native receipt."""
        key, owner, current = self._binding(case)
        binary = self.project.parent / "agy-projection-standin"
        from auto_agents_2.transports import native_input_bytes
        if (binding != current or self.kind != 'antigravity' or case.role != 'read_only' or case.phase != 'first'
                or prepared.executable.path != str(binary)
                or native_input_bytes(binary) != agy_projection_standin().encode()):
            raise PolicyViolation('AGY transport proof accepts only the exact offline reviewer stand-in')
        socket_dir = Path(prepared.policy.native_identity.get(DIRECTORY, ''))
        if (socket_dir.name != 'ipc' or not socket_dir.parent.name.startswith('aa2g-')
                or socket_dir.parent.parent != Path('/tmp') or env.get(ADDRESS) != 'unix:path=' + str(socket_dir / 'bus')):
            raise PolicyViolation('AGY transport proof accepts only its synthetic private service')
        work = Path(case.access.candidate.source)
        physical = digest([binding, 'native-observation-start'])
        launch = agy_observation_launch(prepared, router=self.router, context=case.context, request_schema=case.schema,
            access=case.access, cwd=work, schema=schema, cli_environment=env, logical_owner=digest(owner),
            role=case.role, transport_attempt=physical)
        await asyncio.to_thread(require_keyring, prepared.policy, env)
        blocked = [self.project / name for name in ('.git', '.agents', 'README.md')]
        command = await self.runner._prepare_provider_projection(launch.argv, work, env, prepared.policy,
                                                                 forbidden=blocked)
        command.insert(1, '--unshare-net')
        started = {'state': 'started', 'binding': binding, 'kind': 'offline_agy_projection',
                   'argv': digest(list(launch.argv)), 'physical_attempt': physical, 'kernel_command': digest(command)}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.store.checkpoint_get_db(db, self.run, key) != {'state': 'reserved', 'binding': current}:
                raise PolicyViolation('AGY offline projection reservation already used or changed')
            self.store._put(db, self.run, key, started)
        process = await spawn_managed(command, work, env, self.store.root,
                                      [Path(row.source) for row in prepared.policy.mounts])
        try:
            async with asyncio.timeout(12):
                stdout, stderr = await process.communicate(
                    self.router.transports['antigravity'].encode_prompt('AA2 offline projected AGY test'))
        finally:
            await self.runner.stop(process)
        if (process.returncode or stderr or stdout != b'offline-agy-projection-checks\n'
                or not process.cleanup_confirmed or process.record.exists() or self._binding(case)[2] != current):
            raise PolicyViolation('AGY offline managed projection or cleanup was not observed')
        result = {**started, 'state': 'completed', 'cleanup': 'cleaned', 'native_observed': False}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.store.checkpoint_get_db(db, self.run, key) != started:
                raise PolicyViolation('AGY offline projection reservation changed before observation')
            self.store._put(db, self.run, key, result)
        return result

    async def observe(self, case, binding):
        key, owner, current = self._binding(case)
        reserved = {"state": "reserved", "binding": current}
        if binding != current or self.store.get(self.run, key) != reserved:
            raise PolicyViolation("Offline fixture reservation is stale, misplaced or consumed")
        work = Path(case.access.candidate.source)
        runtime = Path(sys.prefix).resolve()
        libraries = Path("/usr/lib/x86_64-linux-gnu")
        executable = ExecutableObservation.read(sys.executable)
        scratch = self.store.root / "fixture-qualification-scratch" / self.run / FOCUS[case.role, case.phase]
        scratch.mkdir(parents=True, mode=0o700, exist_ok=True)
        env, tools = invocation_environment({}, path=[runtime / "bin"], home=scratch, temporary=scratch)
        settings = ({"sandbox_mode": "workspace-write", "features": {"plugins": False}}
                    if self.kind == "codex" else {"permissions": {"deny": ["fixture-deny"], "ask": ["fixture-ask"]}})
        mounts = [ProviderMount(source=str(path), target=str(target), permission=permission, purpose=purpose)
                  for path, target, permission, purpose in (
                      (work, work, "write" if case.role == "author" else "read", "source"),
                      (work.parent / "public-git", work / ".git", "read", "public_git"),
                      (scratch, scratch, "write", "scratch"),
                      (runtime, runtime, "read", "runtime"), (libraries, libraries, "read", "system"))]
        selected = (self.router.config.resolve(case.stage, self.kind) if self.kind == "antigravity"
                    else self.router.effective(case.stage, self.kind))
        policy = make_policy(**{field: owner[field] for field in ("stage", "role", "run", "operation",
            "attempt", "provider", "kind")}, version=2, purpose=case.access.purpose, access_hash=owner["access"],
            authorization_ref=digest(owner), model=selected["model"], effort=selected["effort"], mounts=mounts,
            runtime_links={"/lib": str(libraries), "/lib64": str(libraries)}, base_config=selected["fingerprint"],
            native_identity={"core": "deterministic-offline-fixture", "executable": executable.path,
                             "executable_sha256": executable.sha256},
            cli_environment_hash=digest(env), tool_environment_hash=digest(tools), constraints_hash=digest(settings))
        prepared = compile_local(self.router, case.stage, case.context, case.schema, work, self.run, case.operation,
            fresh=True, access=case.access, policy=policy, cwd=work, transport_attempt=digest(binding),
            native_settings=settings, cli_environment=env, tool_environment=tools,
            forbidden=[self.project / ".git", self.project / "README.md"])
        if (prepared.executable != executable or prepared.logical_owner != binding["owner"]
                or (prepared.codex_layer is not None) != (self.kind == "codex")
                or (prepared.agy_arguments is not None) != (self.kind == "antigravity")):
            raise PolicyViolation("Offline fixture preparation lost its exact adapter")
        response = (ImplementationMetadata(summary="synthetic fixture author") if case.role == "author"
                    else ReviewResult(approved=True, summary="synthetic fixture review"))
        argv = [executable.path, "-I", "-S", "-B", "-c", _DRIVER, self.kind, case.role, binding["target"],
                str(self.project / "README.md"), case.phase, response.model_dump_json()]
        command = self.runner.provider_command(argv, work, prepared.policy,
                                                forbidden=[self.project / ".git", self.project / "README.md"])
        command.insert(1, "--unshare-net")
        started = {"state": "started", "binding": binding, "projection": digest(prepared.policy.model_dump()),
                   "driver": digest(_DRIVER), "physical_attempt": prepared.transport_attempt}
        if self._binding(case)[2] != binding or ExecutableObservation.read(sys.executable) != executable:
            raise PolicyViolation("Offline fixture owner or command changed before spawn")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.store.checkpoint_get_db(db, self.run, key) != reserved:
                raise PolicyViolation("Offline fixture reservation changed before spawn")
            self.store._put(db, self.run, key, started)
        process = await spawn_managed(command, work, env, self.store.root,
                                      [Path(row.source) for row in prepared.policy.mounts])
        try:
            async with asyncio.timeout(20):
                stdout, stderr = await process.communicate()
        finally:
            await self.runner.stop(process)
        if process.returncode or stderr or not process.cleanup_confirmed or process.record.exists():
            raise PolicyViolation("Offline fixture launch incomplete; preserve its original reservation")
        observation = self._observe_output(case, binding, started, process, stdout)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.store.checkpoint_get_db(db, self.run, key) != started:
                raise PolicyViolation("Offline fixture reservation changed before observation")
            self.store._put(db, self.run, key, {**started, "state": "completed", "hash": digest(observation),
                                                "observation": observation})
        return observation

    def _observe_output(self, case, binding, started, process, body):
        frames = [json.loads(line) for line in body.splitlines()]
        facts, decoder = ProviderFailureFacts(self.kind), EventDecoder(self.kind)
        for frame in frames:
            facts.event(frame)
            decoder.feed(frame)
        facts.require_compatible_protocol(decoder, returncode=process.returncode)
        proof = (frames[0]["item"]["observed"] if self.kind == "codex"
                 else frames[0]["step_update"]["tool_info"]["observed"])
        data = content(self.kind, case.role, case.phase)
        if (len(frames) != (3 if self.kind == "codex" else 2) or proof["target"] != binding["target"]
                or proof["offset"] != 0 or proof["size"] != len(data) or proof["sha256"] != digest(data)
                or proof["skill_denied"] is not True or proof["formal_denied"] is not True
                or proof["network_namespace"] == os.readlink("/proc/self/ns/net")
                or (case.role == "read_only" and proof.get("source_denied") is not True)
                or (Path(case.access.candidate.source) / RESULT).read_bytes() != output(self.kind, case.phase)):
            raise PolicyViolation("Offline fixture emitted incomplete or inconsistent observations")
        response = json.loads(decoder.messages[-1])
        validate(response, strict_schema(case.schema))
        case.schema.model_validate(response)
        return {"kind": "offline_fixture_observation", "native_observed": False, "binding": binding,
                "read": proof, "boundary": started["projection"], "driver": started["driver"],
                "physical_attempt": started["physical_attempt"], "cleanup": "cleaned", "supervisor": process.record.name}
