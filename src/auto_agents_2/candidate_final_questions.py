"""Exact README answers advance a retained draft, not the task graph or approvals."""
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .faults import StateConflict
from .review_authority import source_identity
from .util import digest


def binding(store, rid, fingerprint, answers):
    result = []
    with store.connect() as db:
        receipts = store.checkpoint_rows_db(db, rid, prefix="decisions/applied/")
        for index, answer in enumerate(answers):
            rows = db.execute("SELECT * FROM questions WHERE run_id=? AND key=? AND artifact_hash=? AND superseded=0",
                              (rid, f"readme/{index}", fingerprint)).fetchall()
            human = next((store._question(row) for row in rows if row["answer"] is not None), None)
            if human:
                actual = human["answer"]
                if human["interaction"].get("kind") == "choice":
                    actual = next(row["value"] for row in human["interaction"]["options"] if row["key"] == actual)
                if actual != answer["answer"]:
                    raise StateConflict("README answer does not match its exact submitted question")
                result.append({"actor": "human", "question": human})
                continue
            matched = [(key, value) for key, value in receipts if value.get("applied")
                       and value.get("request", {}).get("owner") == "readme"
                       and value["request"].get("scope", {}).get("fingerprint") == fingerprint
                       and value.get("answers", {}).get(str(index)) == answer["answer"]]
            if len(matched) != 1:
                raise StateConflict("README answer lacks its original human or factual-decision receipt")
            result.append({"actor": "agent", "key": matched[0][0], "receipt": matched[0][1]})
    return result


def require_binding(store, db, rid, values):
    for value in values:
        if value["actor"] == "human":
            row = db.execute("SELECT * FROM questions WHERE run_id=? AND id=?", (rid, value["question"]["id"])).fetchone()
            if row is None or store._question(row) != value["question"]:
                raise StateConflict("README submitted answer changed before its successor")
        elif value["actor"] != "agent" or store.checkpoint_get_db(db, rid, value["key"]) != value["receipt"]:
            raise StateConflict("README factual-answer receipt changed before its successor")


def publish(final, rid, integration, previous, updated, ref, *, extra_guards=None, extra_updates=None):
    final.require_inputs(rid, integration, previous)
    with final.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        def get(name):
            return final.store._submitted_answers(db, rid) if name == "authority/submitted-answers" else final.store.checkpoint_get_db(db, rid, name)
        origins = {"origins": get("task_origins") or {}, "budgets": {
            name.removeprefix("rounds/"): value for name, value in final.store.checkpoint_rows_db(db, rid, prefix="rounds/")
            if name != "rounds/delivery"}}
        if (get(final.key) != previous or source_identity(get) != previous["authority_sources"]
                or origins != previous["origin_state"]
                or digest(get("provider_research")) != previous["research"]
                or any(get(name) != value for name, value in (extra_guards or {}).items())):
            raise StateConflict("README question continuation lost source, authority or cumulative budget ownership")
        require_binding(final.store, db, rid, updated.get("answer_binding", previous.get("answer_binding", [])))
        final.candidates.verify_seal(ref, ref.seal)
        from .workspace import git, tree_hash
        if git(integration, "rev-parse", "HEAD") != previous["base"] or tree_hash(integration) != previous["baseline_hash"]:
            raise StateConflict("README question continuation integration changed before publication")
        final.store._put(db, rid, final.key, updated)
        for name, value in (extra_updates or {}).items():
            final.store._put(db, rid, name, value)


async def continue_answers(final, rid, integration, pending, document):
    if final.key != "candidate/readme" or pending["spec"]["purpose"] != "documentation":
        raise StateConflict("Only the documentation owner may continue README questions")
    ref = CandidateRef.model_validate(pending["candidate"])
    data = final.candidates.record(ref)
    if data.get("acceptance") or pending.get("environment_completion"):
        raise StateConflict("README questions cannot rewrite an accepted or already executing candidate")
    fingerprint = digest([document.model_dump(), ref.model_dump()])
    if pending.get("phase") != "answered":
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            if data["status"] == "AUTHOR_SEALED":
                final.candidates.precheck(ref)
            if final.candidates.record(ref)["status"] == "PRECHECKED":
                await final.engine.authoring.review_protection(ref, pending["request"])
            answers = await final.engine._questions(rid, "readme", document.questions, fingerprint, work=Path(ref.source),
                workspace_access=WorkspaceAccess(mode="read_only", purpose="decision", candidate=ref, input_seal=ref.seal))
            if pending.get("request", {}).get("readme_answers") == answers:
                raise StateConflict("README repeated the same resolved questions without new information")
            answered = {**pending, "phase": "answered", "answers": answers,
                        "answer_binding": binding(final.store, rid, fingerprint, answers)}
            publish(final, rid, integration, pending, answered, ref)
            pending = answered
    expected_prompts = [question if isinstance(question, str) else question.prompt for question in document.questions]
    if ([row.get("question") for row in pending["answers"]] != expected_prompts
            or binding(final.store, rid, fingerprint, pending["answers"]) != pending["answer_binding"]):
        raise StateConflict("README answered checkpoint does not bind its original questions and receipts")
    sequence = final.store.get(rid, "author-sequence/readme")
    generation = max(sequence or 0, pending["spec"]["generation"]) + 1
    request = {**deepcopy(pending["request"]), "readme_answers": pending["answers"],
               "previous_readme": {**pending["metadata"], "document_refs": [final.candidates.document(ref, "README.md").model_dump()]}}
    updated = {**pending, "phase": "reserved", "spec": {**pending["spec"], "generation": generation},
               "parent": ref.model_dump(), "request": request,
               "answer_dependencies": [*pending.get("answer_dependencies", []), *pending["answer_binding"]]}
    for field in ("candidate", "metadata", "answers", "answer_binding"):
        updated.pop(field, None)
    publish(final, rid, integration, pending, updated, ref,
        extra_guards={"author-sequence/readme": sequence},
        extra_updates={"author-sequence/readme": generation, "candidate/readme-history/" + digest(pending): pending})
