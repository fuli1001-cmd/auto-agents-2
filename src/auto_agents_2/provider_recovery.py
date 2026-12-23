"""Durable retries of one frozen, ordinary model request. No stage or gate authority."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path

from .candidate_workspace import CandidateRef, WorkspaceAccess
from .errors import InvalidStructuredResponse, ProviderError, RecoveryStopped
from .faults import StateConflict
from .interaction import external_retry_choices, question_binding
from .model_selection import execution_scope, fixed_config, legacy_matches, restore
from .ordinary_managed_launch import require_controller_lock
from .provider_cleanup import require as require_cleanup
from .provider_outage import LABELS, classify
from .util import digest, identifier

PREFIX = "provider-recovery/v1/"
DELAYS = (15, 60, 180)
_CURRENT = ContextVar("model_call_recovery", default=None)


def _require(condition, reason="原请求或授权已变化"):
    if not condition:
        raise RecoveryStopped(f"模型调用恢复已停止。{reason}，已保留原调用及进度。",
                              reason_code="provider_retry_unverified")


def _key(run, operation):
    return PREFIX + digest([run, operation]) + "/"


def current(store, run, operation):
    active = _CURRENT.get()
    if active and (active.store, active.run, active.operation) == (store, run, operation):
        return active
    return None


def replacing(store, run, operation, claim):
    active = current(store, run, operation)
    return bool(active and active.previous and active.previous["claim"] == claim)


def pending(store, run, operation):
    """Keep old confirmation handlers for pre-upgrade or specially authorized requests."""
    state = store.get(run, _key(run, operation) + "state", {})
    if state.get("status") in {"retry_wait", "waiting_user", "prepared"}:
        return True
    if state.get("status") not in {"reserved", "running", "failed"}:
        return False
    pointer = store.get(run, "provider-failure/" + state["attempt"])
    if not pointer:
        return False
    from .artifacts import ArtifactStore
    fact = ArtifactStore(store.root, store=store).json(pointer)
    return fact.get("activity", {}).get("status") == "failed_without_writes"


def retry_policy(number, service_delay):
    """One physical reservation spends one opportunity. No new window after a manual grant."""
    if number >= len(DELAYS):
        return "waiting_user", service_delay
    return "retry_wait", max(DELAYS[number], service_delay)


def status(store, run):
    if not run:
        return []
    with store.connect() as db:
        names = store.checkpoint_keys_db(db, run, prefix=PREFIX)
        states = (store.checkpoint_get_db(db, run, key) for key in names if key.endswith("/state"))
        return [row for row in states if row["status"] != "completed"]


def require_completion(store, db, run, operation, claim, receipt):
    """A successful child only supplies its own result. Keep the original evidence chain."""
    prefix = _key(run, operation)

    def get(key):
        return store.checkpoint_get_db(db, run, prefix + key)

    state = get("state")
    if state is None:
        _require(not claim.get("retry_of"), "缺少重试历史")
        return
    last = state["number"]
    _require(state["status"] == "completed" and state["attempt"] == claim["attempt"]
             and get("completion") == {"number": last, "attempt": claim["attempt"], "receipt": digest(receipt)})
    for n in range(last + 1):
        row = get(f"attempts/{n}")
        _require(row and row["number"] == n and row["claim"]["owner"] == digest(row["ticket"]))
        if n == last:
            _require({**row["claim"], "pending": False, "status": "completed"} == claim)
            break
        proof, auth = get(f"failures/{n}"), get(f"authorizations/{n+1}")
        aid = row["claim"]["attempt"]
        _require(proof and auth and auth["number"] == n+1 and auth["proof"] == digest([prefix, n, proof])
                 and store.checkpoint_get_db(db, run, "provider-failure/" + aid) == proof["failure"]
                 and store.checkpoint_get_db(db, run, "provider-cleanup/" + aid) == proof["transport"]
                 and get(f"attempts/{n+1}")["claim"].get("retry_of") == aid)
        _validate_answer(store, db, run, auth)


def _defaults(selection):
    from .transports import CodexTransport
    if selection["kind"] == "codex":
        return CodexTransport().display_profile_settings(selection, os.environ)
    return {}


def _delivery(material, original_selection=None):
    # Scratch locations are unique to a process. Compare content, role and order.
    capability = material["capability"]
    if original_selection is not None:
        capability = {**capability, "profile": original_selection}
    return digest([capability, material["prompt_hash"], material["schema_hash"],
                   material["presentation"], material["context_version"], material["omitted_mandatory_content"],
                   [(m["purpose"], m["hash"], m["required"]) for m in material["materials"]]])


def _source(store, db, run):
    from .review_authority import source_identity
    return source_identity(lambda k: store._submitted_answers(db, run) if k == "authority/submitted-answers"
                           else store.checkpoint_get_db(db, run, k))


def _controls(store, db, run):
    _require(not store.checkpoint_get_db(db, run, "control/cancel")
             and db.execute("SELECT 1 FROM runs WHERE id=? AND status='RUNNING'", (run,)).fetchone(),
             "控制器已暂停或取消")
    return require_controller_lock(store.root)


def _binding(launch, material, store, db, cfg, selected, *, original_selection=None):
    from .evidence import invocation_identity
    ticket = launch.ticket
    stage, context, schema, workspace, _, _, _, access = launch.request
    _require(ticket.selection == selected["fingerprint"])
    projection = launch.projection
    # Freeze public execution constraints. Never copy the native account, environment
    # or command body. The ordinary launcher revalidates the actual mount projection.
    runtime = digest([asdict(projection.executable), asdict(projection.sandbox),
                      str(projection.opaque_app), bool(projection.review_mode)])
    logical = invocation_identity(stage, context, schema, workspace, cfg, source_hash="sealed",
                                  execution=original_selection or ticket.selection)
    ref = access.candidate
    omitted = set()
    if ticket.role == "author":
        # A fresh candidate, lease and writer are physical identities only.
        omitted = {ticket.producer, "workspace-candidate/" + ref.id, "candidate-dispatch/" + access.lease}
    screen = None
    if ticket.purpose == "visual_nomination" and "reference_views" in context:
        screen = digest(store.checkpoint_get_db(db, ticket.run, ticket.operation.rsplit("/workspace/", 1)[0]))
    return {"operation": ticket.operation, "stage": ticket.stage, "purpose": ticket.purpose, "screen": screen,
            "provider": ticket.provider, "kind": ticket.kind, "role": ticket.role, "producer": ticket.producer,
            "selection": original_selection or ticket.selection, "defaults": _defaults(selected),
            "revision": cfg.config_revision, "schema": ticket.schema_hash, "logical": logical,
            "runtime": runtime, "review_sources": digest(ticket.review_sources),
            "reader": None if omitted else ticket.logical_attempt,
            "request": ticket.request_hash, "sources": _source(store, db, ticket.run),
            "access": None if omitted else ticket.access_hash, "delivery": _delivery(material, original_selection),
            "guards": {k: v for k, v in ticket.guards if k not in omitted}}


def _validate_answer(store, db, run, authorization):
    _require(authorization and ("question" in authorization) == (authorization["number"] > len(DELAYS)))
    if "question" not in authorization:
        return
    saved = db.execute("SELECT * FROM questions WHERE id=? AND run_id=?", (authorization["question"], run)).fetchone()
    _require(saved, "重试确认已丢失")
    q = store._question(saved)
    _require(not q["superseded"] and q["answer"] == "y" and question_binding(q) == authorization["answer"]
             and q["artifact_hash"] == authorization["proof"] and q["interaction"] == external_retry_choices(),
             "重试确认已变化")


class ProviderRecovery:
    def __init__(self, engine, run, operation, *, writer=None, reader=None):
        self.engine, self.store = engine, engine.store
        self.run, self.operation = run, operation
        self.writer = writer
        self.reader = reader
        self.prefix = _key(run, operation)
        self.previous = self.authorization = None

    def get(self, db, name):
        return self.store.checkpoint_get_db(db, self.run, self.prefix + name)

    def put(self, db, name, value):
        self.store._put(db, self.run, self.prefix + name, value, provider_recovery=True)

    def reserve(self, db, launch, claim, cfg, selected):
        """Same IMMEDIATE transaction as the managed launcher, before subprocess creation."""
        ticket = launch.ticket
        if (ticket.producer == "replanning/pending" or any(
                key.startswith(("recovery/corrected-design-reentry/", "coverage-rereview/", "research-rereview/"))
                for key, _ in ticket.guards)):
            _require(not self.previous)
            return  # Explicitly bounded operator authorizations keep their own protocol.
        access = launch.request[-1]
        material = self.store.checkpoint_get_db(db, self.run, "materials/" + self.operation)
        _require(material["review_inputs"]["hash"] == launch.materials_hash
                 and material["capability"]["profile"] == ticket.selection)

        state = self.get(db, "state")
        if self.previous:
            self.check_ready(db)
            _require(claim.get("retry_of") == self.previous["claim"]["attempt"])
            if self.writer:
                replaced = self.get(db, f"writers/{state['number']+1}")
                _require(replaced and replaced["successor"] == dict(ticket.guards)[ticket.producer]
                         and access.candidate.id != self.previous["access"]["candidate"]["id"])
            request = self.get(db, "request")
            first = self.get(db, "attempts/0")
            original_model = self.get(db, "models/" + first["claim"]["attempt"])
            if original_model:
                originals = [restore(cfg, original_model["choices"])]
            else:
                originals = legacy_matches(self.engine.config, db, self.run, cfg, ticket.stage,
                                           first["claim"]["attempt"], request["selection"])

            def matches(original):
                # Compare using the first attempt's model only. Each actual attempt
                # keeps its own ticket, settings, materials, cleanup and usage.
                frozen = _binding(launch, material, self.store, db, original, selected,
                                  original_selection=request["selection"])
                return request == {**frozen, "defaults": request["defaults"]}

            _require(any(map(matches, originals)), "权限、冻结请求或附件已变化")
            number = state["number"] + 1
            _require(self.authorization["number"] == number)
        else:
            _require(state is None, "原调用已占用")
            self.put(db, "request", _binding(launch, material, self.store, db, cfg, selected))
            number = 0
        row = {"claim": claim, "ticket": ticket.public_record(), "access": access.model_dump(),
               "material": material, "number": number}
        self.put(db, f"attempts/{number}", row)
        info = {"version": 1, "request_id": self.prefix.split("/")[-2], "stage": ticket.stage,
                "purpose": ticket.purpose, "provider": ticket.provider, "status": "reserved",
                "number": number, "attempt": claim["attempt"], "automatic_retries_limit": len(DELAYS),
                "automatic_retries_used": min(number, len(DELAYS)), "manual_retries_used": max(0, number-len(DELAYS))}
        if state:
            info.update({k: state[k] for k in ("last_failure", "same_failures", "usage_complete")})
            self.store._event(db, self.run, "provider.retry_started", info)
        self.put(db, "state", info)

    def progress(self, attempt, status, *, reason=None):
        """Record a physical boundary without making an unfinished claim reusable."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.get(db, "state")
            if not state or state["attempt"] != attempt or state["status"] not in {"reserved", "running", "failed"}:
                return
            state.update(status=status)
            if reason:
                state["reason"] = reason
            self.put(db, "state", state)

    def blocked(self, error):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.get(db, "state")
            if not state or state["status"] == "completed":
                return
            self.put(db, "state", {**state, "reason": error.reason_code, "blocked": True})
            self.store._event(db, self.run, "provider.retry_blocked", {
                "request_id": state["request_id"], "attempt": state["attempt"], "reason": error.reason_code})

    def complete(self, db, claim, receipt):
        state = self.get(db, "state")
        if state is None:
            return
        _require(state["status"] == "running" and state["attempt"] == claim["attempt"]
                 and self.get(db, f"attempts/{state['number']}")["claim"] == claim)
        if state["number"]:
            auth = self.get(db, f"authorizations/{state['number']}")
            _require(auth == self.authorization and auth)
            _validate_answer(self.store, db, self.run, auth)
            self.store._event(db, self.run, "provider.retry_succeeded", {"request_id": state["request_id"]})
        self.put(db, "completion", {"number": state["number"], "attempt": state["attempt"], "receipt": digest(receipt)})
        self.put(db, "state", {**state, "status": "completed"})

    def _verify(self, db, row, *, switched=False):
        """Read the physical producer, independently recorded cleanup and frozen inputs."""
        from .coverage_rereview import material_identity
        from .review_materials import ReviewMaterials

        store, run, operation = self.store, self.run, self.operation

        def get(key):
            return store.checkpoint_get_db(db, run, key)

        _controls(store, db, run)
        request = self.get(db, "request")
        ticket, claim = row["ticket"], row["claim"]
        access = WorkspaceAccess.model_validate(row["access"])
        ref = access.candidate
        attempt = claim["attempt"]
        slot = f"infra/{operation}/" + ticket["provider"]
        _require(get(slot) == claim and claim["pending"] is True and claim["status"] == "reserved"
                 and claim["owner"] == digest(ticket) and ticket["run"] == run and ticket["operation"] == operation
                 and ref.run == run and access.input_seal == ref.seal
                 and not any(get(k) is not None for k in ("provider-result/" + operation, "invocation/" + operation)))
        cfg = self.engine.config.load()
        selected = self.engine.config.resolve_ordinary(ticket["stage"], config=cfg)
        model = self.get(db, "models/" + attempt)
        if model:
            _require(selected["provider"] == request["provider"] and model["selection"] == ticket["selection"]
                     and model["owner"] == claim["owner"] and model["scope"] == execution_scope(selected)
                     and model["settings"] == digest(fixed_config(cfg).model_dump(mode="json")),
                     "服务、权限或非模型设置已变化")
        else:
            _require(cfg.config_revision == request["revision"] and selected["provider"] == request["provider"]
                     and ticket["selection"] == request["selection"]
                     and any(legacy_matches(self.engine.config, db, run, cfg, ticket["stage"], attempt,
                                            request["selection"])), "无法核对旧版调用的原模型选择")
        _require((ticket["role"] == "author") == bool(self.writer)
                 and request["operation"] == operation and ticket["request_hash"] == request["request"]
                 and digest(row["access"]) == ticket["access_hash"] and digest(ref.seal) == ticket["source_seal"])
        _require(_source(store, db, run) == request["sources"], "上游输入发生变化")
        for key, expected in ticket["guards"]:
            if key != slot and not (switched and key in {ticket["producer"], "workspace-candidate/" + ref.id}):
                _require(digest(get(key)) == expected, "原请求绑定的候选或阶段记录发生变化")
        candidates = self.engine.authoring.candidates
        candidates.verify_seal(ref, ref.seal)
        pointer = get("provider-failure/" + attempt)
        _require(pointer and pointer["kind"] == "provider_failure", "缺少原调用失败回执")
        fact = self.engine.artifacts.json(pointer)
        events = [(kind, when, json.loads(raw)) for kind, when, raw in db.execute(
            "SELECT kind,time,data FROM events WHERE run_id=? AND (kind LIKE 'agent.%' OR kind='review.materials_invalid') "
            "AND json_extract(data,'$.attempt')=? ORDER BY seq",
            (run, attempt))]
        agent = [(kind, data) for kind, _, data in events if kind.startswith("agent.") and kind != "agent.output"]
        _require([kind for kind, _ in agent] == ["agent.started", "agent.spawned", "agent.failure", "agent.finished"]
                 and not any(kind == "review.materials_invalid" for kind, _, _ in events),
                 "原调用事件或附件记录不完整")
        start, spawned, failure, end = [data for _, data in agent]
        transport = require_cleanup(store, run, start, db=db)
        _require(transport["outcome"] == "error" and transport["supervisor"] == claim["process_record"]
                 and transport["supervisor_pid"] == spawned["pid"] and not os.path.lexists(transport["supervisor"])
                 and transport["config_hash"] == ticket["selection"] and fact["kind"] == ticket["kind"]
                 and fact["run_id"] == run and fact["input_identity"] == transport["input_identity"]
                 and all(fact[k] == claim[k] == start[k] for k in ("stage", "operation", "provider", "attempt"))
                 and failure["artifact"] == end["failure_observation"] == pointer
                 and end["complete"] is False and end["outcome"] == "error"
                 and end["failure_observation_status"] == "saved", "原调用终态或进程清理未核实")
        cleanup = None
        work = Path(ref.source)
        if self.writer:
            cleanup = get("candidate-cleanup/" + ticket["logical_attempt"])
            _require(cleanup == {"version": 1, "attempt": ticket["logical_attempt"], "transport_attempt": attempt,
                                 "status": "cleaned", "outcome": "error", "lease": access.lease,
                                 "supervisor": claim["process_record"]}
                     and get("candidate-invalid-metadata/" + access.lease) is None,
                     "写入清理或候选状态未核实")
            inputs = ReviewMaterials(work.parent / "public-git")
        else:
            inputs = ReviewMaterials.for_candidate(store, ref, work)
        material = row["material"]
        if not switched and not self.previous:
            _require(get("materials/" + operation) == material, "原模型材料已变化")
        _require(not material["omitted_mandatory_content"] and material["capability"]["profile"] == ticket["selection"]
                 and _delivery(material, request["selection"]) == request["delivery"])
        manifest = material_identity(material, store, run, attempt, inputs)
        presentation = get(f"presentation/{operation}/" + fact["input_identity"])
        _require(presentation and presentation["identity"] == fact["input_identity"])
        self.engine.artifacts.json(presentation["artifact"])
        native = None
        if request["screen"]:
            key = self.writer[0].operation
            screen = get(key)
            _require(screen and digest(screen) == request["screen"] and "review" not in screen
                     and screen["request"] == get(key + "/owner")["request"], "参考截图批次已变化")
            images = dict.fromkeys(view["image"]["image_artifact"]["hash"]
                                   for view in screen["request"]["reference_views"].values())
            _require(list(images) == [m["hash"] for m in material["materials"] if m["purpose"] == "image"],
                     "参考截图内容或顺序已变化")
            from .codex_review_failure import corroborate_screens
            from .provider_failure import routing_terminal
            if routing_terminal(fact):
                times = {kind: when for kind, when, _ in events}
                native = corroborate_screens(fact, work, material, start, times["agent.spawned"], times["agent.finished"],
                                             [(t, d) for k, t, d in events if k == "agent.output"])
        _require(not fact["activity"].get("reads") or ticket["role"] == "read_only",
                 "写入调用有工具活动，需由候选恢复流程核实")
        outage = classify(fact, corroborated=bool(native))
        _require(outage, "原调用存在未核实的操作、拒绝或诊断")
        usage = db.execute("SELECT data FROM usage WHERE run_id=? AND provider=? AND attempt=?",
                           (run, ticket["provider"], attempt)).fetchall()
        _require(len(usage) == 1, "原调用缺少用量记账回执")
        return {"failure": pointer, "cleanup": cleanup, "transport": transport, "events": digest(events),
                "manifest": manifest, "presentation": presentation, "native": native,
                "usage": json.loads(usage[0][0]), "category": outage.category, "delay": outage.delay}

    def verify(self, db, row, *, switched=False):
        try:
            return self._verify(db, row, switched=switched)
        except (StateConflict, OSError, ValueError, KeyError, AttributeError, IndexError, TypeError, sqlite3.Error):
            raise RecoveryStopped("无法核实原模型调用、候选文件或清理回执。已保留现场，未重新派发。",
                                  reason_code="provider_retry_unverified") from None

    def check_ready(self, db):
        state = self.get(db, "state")
        n = state["number"]
        _require(state["status"] == "prepared" and self.get(db, f"authorizations/{n+1}") == self.authorization
                 and self.get(db, f"attempts/{n}") == self.previous and self.authorization["number"] == n+1)
        _validate_answer(self.store, db, self.run, self.authorization)
        if self.writer and (switched := self.get(db, f"writers/{n+1}")):
            author = self.previous["ticket"]["producer"]
            candidate = "workspace-candidate/" + self.previous["access"]["candidate"]["id"]
            _require(switched["successor"] == digest(self.store.checkpoint_get_db(db, self.run, author))
                     and switched["retired"] == digest(self.store.checkpoint_get_db(db, self.run, candidate)))
        proof = self.get(db, f"failures/{n}")
        _require(proof == self.verify(db, self.previous, switched=bool(self.writer))
                 and digest([self.prefix, n, proof]) == self.authorization["proof"])

    async def _prepare(self):
        """A durable failure is rechecked both before waiting and when spending permission."""
        store, run = self.store, self.run
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.get(db, "state")
            _require(state and state["status"] not in {"completed", "blocked"})
            n = state["number"]
            row = self.get(db, f"attempts/{n}")
            _require(row and row["claim"]["attempt"] == state["attempt"])
            _require(bool(self.writer) == (row["ticket"]["role"] == "author"))
            if self.reader:
                from .models import strict_schema
                context, schema, access = self.reader
                _require(row["ticket"]["request_hash"] == digest([context, strict_schema(schema)])
                         and row["access"] == access.model_dump(), "原只读请求或候选已变化")
            if state["status"] == "prepared":
                self.previous = row
                self.authorization = self.get(db, f"authorizations/{n+1}")
                self.check_ready(db)
                return True
            owner = _controls(store, db, run)
            proof = self.verify(db, row)
            if state["status"] in {"reserved", "running", "failed"}:
                route, delay = retry_policy(n, proof["delay"])
                category = proof["category"]
                state.update(status=route, unclassified_startup=bool((proof["native"] or {}).get("unclassified_startup")),
                             last_failure=category, next_retry_at=time.time() + delay,
                             same_failures=1 + (state.get("same_failures", 0)
                                                if state.get("last_failure") == category else 0),
                             usage_complete=state.get("usage_complete", True) and proof["usage"].get("complete") is True)
                self.put(db, f"failures/{n}", proof)
                self.put(db, "state", state)
                store._event(db, run, "provider.retry_scheduled", {**state, "delay": delay})
            _require(state["status"] in {"retry_wait", "waiting_user"} and self.get(db, f"failures/{n}") == proof)
        identity = digest([self.prefix, n, proof])
        auth = {"number": n + 1, "proof": identity}
        if n >= len(DELAYS):
            from .task_batch import wait_for_batch
            await wait_for_batch()
            question_key = f"provider/{self.operation}/retry/{n+1}"
            _require(all(q["key"] == question_key and q["artifact_hash"] == identity for q in store.pending(run)),
                     "仍有其他未完成的确认")
            with store.connect() as db:
                db.execute("BEGIN")
                _require(self.get(db, "state") == state and self.verify(db, row) == proof)
            usage = "" if state["usage_complete"] else "部分模型用量记录不完整。"
            diagnostic = "原调用有一条输入前的未分类启动诊断。" if state["unclassified_startup"] else ""
            from .display import STAGE_LABELS
            step = STAGE_LABELS.get(state["stage"], "模型调用")
            prompt = (f"{step}遇到{LABELS[proof['category']]}。同一请求已调用 {n+1} 次，自动重试已用完。"
                      f"{usage}{diagnostic}\n"
                      "已核实原调用结束，输入和权限未变。选择 y 只再请求一次，可能产生用量。"
                      "选择 n 保存进度并暂停。")
            receipt = {}
            choice = await self.engine._ask(run, question_key, prompt, identity,
                                            external_retry_choices(), _receipt_out=receipt)
            question = receipt["question"]
            _require(choice == "retry" and question["prompt"] == prompt)
            auth.update(question=question["id"], answer=question_binding(question))
        await wait_until(state["next_retry_at"])
        await self.engine._storage_boundary(run, "provider", force=True)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _require(_controls(store, db, run) == owner, "项目控制进程已变化")
            _require(self.get(db, "state") == state, "等待期间调用状态已变化")
            _require(self.get(db, f"attempts/{n}") == row, "原派发记录已变化")
            _require(self.verify(db, row) == proof, "失败证据已变化")
            _validate_answer(store, db, run, auth)
            self.put(db, f"authorizations/{n+1}", auth)
            self.put(db, "state", {**state, "status": "prepared"})
            store._event(db, run, "provider.retry_authorized",
                         {"request_id": state["request_id"], "number": n+1, "manual": "question" in auth})
        self.previous, self.authorization = row, auth
        return True

    def _new_writer(self):
        from .skill_development import derive_contract_authority
        spec, base, parent = self.writer
        db_key = self.previous["ticket"]["producer"]
        store, run = self.store, self.run
        candidates = self.engine.authoring.candidates
        n = self.authorization["number"]
        old = self.previous["access"]["candidate"]
        previous_key = "workspace-candidate/" + old["id"]
        with store.connect() as db:
            db.execute("BEGIN")
            self.check_ready(db)
            author = store.checkpoint_get_db(db, run, db_key)
            data = store.checkpoint_get_db(db, run, previous_key)
            switched = self.get(db, f"writers/{n}")
            if switched:
                _require(switched["successor"] == digest(author) and switched["retired"] == digest(data))
                return
            guards = dict(self.previous["ticket"]["guards"])
            _require(guards[db_key] == digest(author) and guards[previous_key] == digest(data)
                     and data["spec"] == spec.model_dump() and data["baseline_commit"] == base
                     and data["parent"] == (parent.model_dump() if parent else None)
                     and data["status"] == "WRITING" and author["status"] == "dispatched"
                     and author["access"] == self.previous["access"] and "metadata" not in author)
            cleanup = self.get(db, f"failures/{n-1}")["cleanup"]
        authority = derive_contract_authority(candidates, spec, data["skill_policy_ref"], base)
        ref = candidates.create(spec, base, parent=parent, edit_authority=authority, comparison=old["version"],
                                retry=self)
        before = candidates.verify_seal(CandidateRef.model_validate(old), old["seal"])
        after = candidates.verify_seal(ref, ref.seal)
        _require(ref.id != old["id"] and before.entries == after.entries and before.predecessor == after.predecessor,
                 "新候选与原始文件不一致")
        new_attempt = identifier("author")

        def publish(db, _, access):
            self.check_ready(db)
            _require(store.checkpoint_get_db(db, run, db_key) == author
                     and store.checkpoint_get_db(db, run, previous_key) == data)
            successor = {**author, "attempt": new_attempt, "candidate": ref.model_dump(), "access": access.model_dump()}
            retired = {**data, "status": "INTERRUPTED", "cleanup": cleanup,
                       "writer": {**data["writer"], "status": "cleaned"}}
            self.put(db, f"writers/{n}", {"author": author, "candidate": data,
                                         "successor": digest(successor), "retired": digest(retired)})
            return {db_key: successor, previous_key: retired}

        candidates.begin_write(ref, attempt=new_attempt, retry_publication=publish)

    def reserve_candidate(self, candidates, db, spec, request, cid):
        """Separate physical slot. The original skill reservation stays occupied."""
        from .candidate_preparation import ordinary_source
        _require(self is _CURRENT.get() and candidates is self.engine.authoring.candidates
                 and spec == self.writer[0])
        self.check_ready(db)
        slot = f"candidate-slots/{self.authorization['number']}"
        saved = self.get(db, slot)
        if saved:
            _require(saved["request"] == request)
            return saved["candidate"], False, None
        guard = "skills/candidate-reservation/" + digest([spec.operation, spec.generation])
        _require(self.store.checkpoint_get_db(db, self.run, guard)["request"] == request)
        self.put(db, slot, {"request": request, "candidate": cid})
        return cid, True, ordinary_source(self.store.root, spec.run)

    async def invoke(self, invoke):
        token = _CURRENT.set(self)
        try:
            while True:
                if pending(self.store, self.run, self.operation):
                    await self._prepare()
                    if self.writer:
                        self._new_writer()
                try:
                    return await invoke()
                except InvalidStructuredResponse:
                    raise
                except ProviderError as exc:
                    if not pending(self.store, self.run, self.operation):
                        raise
                    state = self.store.get(self.run, self.prefix + "state")
                    pointer = self.store.get(self.run, "provider-failure/" + state["attempt"])
                    if (state["status"] not in {"reserved", "running", "failed"} or not pointer
                            or exc.evidence.get("provider_failures") != [pointer]):
                        raise
                    self.previous = self.authorization = None
        except RecoveryStopped as error:
            self.blocked(error)
            raise
        finally:
            _CURRENT.reset(token)


async def wait_until(deadline):
    remaining = deadline - time.time()
    if remaining > 0:
        await asyncio.sleep(remaining)
