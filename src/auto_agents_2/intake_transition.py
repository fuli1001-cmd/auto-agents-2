"""End an unfinished legacy inventory without retrying its calls or treating it as a verdict."""

from types import SimpleNamespace

from . import intake_contract, intake_plan
from .evidence import invocation_identity
from .faults import StateConflict
from .models import ReviewResult
from .review_completion import require_sources
from .util import digest
from .workspace import tree_hash


def slot(pending):
    return "intake/product-transition/" + digest(pending["candidate"])


def current(store, rid, pending, operation, *, get=None, rows=None):
    """Verify the transition record at preparation and bind it to the managed ticket."""
    get = get or (lambda k: store.get(rid, k))
    name = slot(pending)
    receipt = get(name)
    if (
        not receipt
        or receipt.get("hash") != digest({k: v for k, v in receipt.items() if k != "hash"})
        or receipt.get("operation") != operation
        or receipt.get("version") != intake_contract.VERSION
        or receipt.get("candidate") != pending["candidate"]
        or digest(pending["metadata"]) != receipt.get("draft")
        or receipt.get("sources") != pending["authority_sources"]
    ):
        raise StateConflict("无法核对旧版审查与新需求决策的交接记录。")
    if rows is not None:
        rows[name] = receipt
    for k, expected in receipt["guards"].items():
        value = get(k)
        if digest(value) != expected:
            raise StateConflict("需求决策交接所依据的旧回执发生变化。")
        if rows is not None:
            rows[k] = value
    return receipt


def _retire_child(engine, rid, key, state, request, work, access, schema):
    """Prove a vacant boundary or a completed, cleaned, non-refusal terminal rejection.

    The rejected response remains unavailable. Its diagnostic is neither a
    grant to repeat the failed inventory nor evidence for the product decision.
    """
    from .design_rejection import _claims
    from .ordinary_coverage_recovery import _managed_rejection
    from .provider_failure import verified_refresh_timeout

    store = engine.store
    child = key + "/round/" + str(state["round"])
    with store.connect() as db:
        db.execute("BEGIN")

        def get(name):
            return store.checkpoint_get_db(db, rid, name)

        vacant = ["invocation/" + child, "provider-result/" + child]
        if any(get(k) is not None for k in vacant):
            raise StateConflict("旧审查尚有未纳入进度的调用结果。")
        guards = dict.fromkeys(vacant, digest(None))
        claims = {k: v for k, v in _claims(store, db, rid, child).items() if v is not None}
        if not claims:
            return guards, None
        provider = engine.config.load().active_provider
        name = "infra/" + child + "/" + provider
        claim = claims.get(name) or {}
        selection = state["selection"]
        if (
            len(claims) != 1
            or not claim.get("attempt")
            or any(
                claim.get(k) != v
                for k, v in {
                    "kind": "ordinary_shared_provider",
                    "status": "reserved",
                    "pending": True,
                    "stage": "coverage_review",
                    "provider": provider,
                    "operation": child,
                    "run": rid,
                    "role": "read_only",
                    "logical_attempt": digest([child, access.input_seal, key]),
                }.items()
            )
        ):
            raise StateConflict("旧审查调用的归属或终态不明确。")
        cleanup = get("provider-cleanup/" + claim["attempt"]) or {}
        presentation = "presentation/" + child + "/" + str(cleanup.get("input_identity"))
        ref = get(presentation)
        if not ref or ref["identity"] != cleanup.get("input_identity"):
            raise StateConflict("旧审查缺少请求材料。")
        view = engine.artifacts.json(ref["artifact"])
        task = view["payload"]["authority_completion"]
        if "artifact" in task:
            task = engine.artifacts.json(task["artifact"])
        section = intake_plan.next_section(
            request["controller_review_basis"]["intake_plan"],
            set(request["controller_review_basis"]["response_contract"]["criterion_ids"])
            - state["items"].keys(),
        )
        if (
            task.get("pending_criterion_ids") != section["ids"]
            or section["scope"] != "source"
            or task.get("section", {}).get("scope") != "source"
        ):
            raise StateConflict("旧调用不属于当前未完成的原文批次。")
        context = {**request, "authority_completion": task}
        identity = invocation_identity(
            "coverage_review",
            context,
            schema,
            work,
            engine.config.load(),
            tree_hash(work),
            digest(["ordinary-shared-transport-v1", provider, selection]),
        )
        rows = _managed_rejection(
            store,
            engine.artifacts,
            db,
            get,
            claim,
            selection,
            identity,
            reject_refusal=True,
            phases=("terminal_validation",),
        )
        failure = rows["provider-failure/" + claim["attempt"]]
        fact = engine.artifacts.json(failure)
        signals = [e.get("observed_signals") or {} for e in fact["errors"]]
        if (
            fact["last_terminal"] != {"event": "turn.completed"}
            or fact.get("decoder_error_present") is not False
            or fact.get("kind") != "codex"
            or not verified_refresh_timeout(fact)
            or fact.get("error_sources") != ["controller.terminal_validation", "error", "stderr"]
            or fact.get("error_count") != 1
            or len(signals) != 1
            or signals[0].get("keyword_signals") != ["connection"]
            or signals[0].get("truncated") is not False
            or signals[0].get("public_codes") != []
            or signals[0].get("http_status_markers") != []
            or db.execute(
                "SELECT 1 FROM events WHERE run_id=? AND kind='review.materials_invalid' "
                "AND json_extract(data,'$.attempt')=?",
                (rid, claim["attempt"]),
            ).fetchone()
        ):
            raise StateConflict("旧原文核对仍有无法排除的拒绝或未完成操作。")
        guards.update({k: digest(v) for k, v in {name: claim, presentation: ref, **rows}.items()})
        return guards, failure


def prepare(engine, rid, pending, raw, work, operation, access):
    """Pin the old inventory once. No writes to the original review, candidate or generation."""
    from .authority_completion import SectionResult, _items, _saved_contribution, part_schema
    from .review_authority import coverage_schema

    store = engine.store
    name = slot(pending)
    new = operation + "/product"
    if store.get(rid, name):
        current(store, rid, pending, new)
        return new
    if pending.get("phase") != "sealed" or pending.get("review") or store.get(rid, "invocation/" + operation):
        return operation
    request, schema = engine.authority.prepare(rid, "coverage_review", raw, ReviewResult, work, operation)
    source = tree_hash(work)
    inputs = [
        "coverage_review",
        operation,
        request,
        schema.model_json_schema(),
        str(work),
        source,
        store.run(rid)["data"].get("replans", 0),
        access.model_dump(),
    ]
    key = "authority-review-completion/" + digest(inputs)
    state = store.get(rid, key)
    if not state or state.get("result") or state.get("stopped"):
        return operation
    basis = request["controller_review_basis"]
    plan = basis["intake_plan"]
    intake_plan.verify_sections(plan, key, state)
    if (
        not state["sections"]
        or any(section["scope"] != "source" for section in state["sections"])
        or state["selection"] != engine.config.resolve_ordinary("coverage_review")["fingerprint"]
        or state["basis"] != basis["hash"]
        or state["parent"] != digest(state["guards"])
        or state.get("reused_count")
        or plan["reuse"]
    ):
        return operation
    guards = {**state["guards"], **state["observations"], key: digest(state)}
    if any(digest(store.get(rid, k)) != v for k, v in guards.items()):
        raise StateConflict("未完成的旧审查已经失去原始调用依据。")
    session = SimpleNamespace(engine=engine, store=store, run=rid, key=key, access=access)
    part = part_schema(coverage_schema(SectionResult, basis, revision=False), False)
    additional, failure = _retire_child(engine, rid, key, state, request, work, access, part)
    guards.update(additional)
    held, disputed = {}, {}
    for section in state["sections"]:
        saved = _saved_contribution(
            session, state, "coverage_review", request, part, work, section["round"], {5, 6}
        )
        if not saved or saved[1].get("pending_criterion_ids") != section["ids"]:
            raise StateConflict("旧审查缺少对应批次的成功回执。")
        answer, _, bound = saved
        guards.update(bound)
        received = _items(answer.response, basis, section["ids"])
        if sorted(received) != section["received"]:
            raise StateConflict("旧原文审查的判断与回执不一致。")
        held.update(received)
        intake_plan.retain_concerns(answer.response, held, disputed, plan)
    if held != state["items"] or disputed != state["disputed"]:
        raise StateConflict("旧审查的核验结果或异议发生变化。")
    concerns = []
    for cid, item in held.items():
        for proof in item["proofs"]:
            if proof["kind"] != "advisory":
                concerns.append(
                    intake_contract.concern(
                        digest([key, cid]), item["findings"][proof["finding_index"]], [proof], basis
                    )
                )
    for label, issue in disputed.items():
        if "finding" in issue:
            concerns.append(intake_contract.concern(label, issue["finding"], issue["proofs"], basis))
        else:
            concerns.append(
                {
                    "identity": label,
                    "origin": key,
                    "description": issue.get("unresolved")
                    or issue.get("concern")
                    or issue.get("summary")
                    or issue.get("previous_requirement"),
                    "resolution": issue.get("reason", ""),
                    "anchors": [],
                    "original": issue,
                }
            )
    # These two active rows advance during normal approval. The new ticket binds
    # both before dispatch and the retained receipt checks the immutable seal.
    live = {"candidate/clarify", "workspace-candidate/" + pending["candidate"]["id"]}
    record = {
        "version": intake_contract.VERSION,
        "candidate": pending["candidate"],
        "draft": digest(pending["metadata"]),
        "operation": new,
        "sources": pending["authority_sources"],
        "legacy": key,
        "unaccepted": failure,
        "concerns": concerns,
        "guards": {k: v for k, v in guards.items() if k not in live},
    }
    record["hash"] = digest(record)

    def commit(db, _):
        require_sources(store, db, rid, pending["authority_sources"])

        def get(k):
            return store.checkpoint_get_db(db, rid, k)

        if (
            get(name) is not None
            or get("control/cancel")
            or get("candidate/clarify") != pending
            or any(digest(get(k)) != v for k, v in guards.items())
        ):
            raise StateConflict("需求审查交接时原始记录已改变。")
        return {}

    store.checkpoints(
        rid,
        {name: record},
        publication=commit,
        event=("clarify.contract_transition", {"verified": len(held), "concerns": len(concerns)}),
    )
    return new
