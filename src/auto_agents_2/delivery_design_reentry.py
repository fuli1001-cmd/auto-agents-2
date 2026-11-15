"""Frozen inputs for the normal design owner after delivery-target advancement.

This cursor grants no approval or execution permission. Production dispatch is
connected only with the complete design/plan/task/final continuation.
"""
import json
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import CandidateRef, CandidateSpec
from .design_documents import DESIGN_SCOPES, DesignDocuments
from .faults import StateConflict
from .util import digest
from .workspace import git, path_allowed, tree_hash

PREFIX = "delivery/design-reentry/"
KEYS = ("capture", "clarify", "clarify_context", "provider_research", "prototype", "prototype_approval",
        "design", "candidate/design", "design/review-receipt", "authority/accepted/design",
        "plan", "plan_revision/current", "authority/accepted/plan", "evidence_admission/active",
        "develop/done", "task_origins", "verify/candidate", "candidate/readme", "delivery/journal",
        "recovery/active", "replanning/pending", "control/cancel")
PREFIXES = ("develop/task/", "task_state/", "rounds/", "budget_grants/", "recovery/budgets/",
            "recovery/count/", "recovery/diagnosis_grants/", "recovery/cycles/", "recovery/permits/",
            "automation/progress/")


class DeliveryDesignReentry:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.candidates, self.artifacts = engine.authoring.candidates, engine.artifacts

    def _guards(self, db, rid, extra):
        values = {name: self.store.checkpoint_get_db(db, rid, name) for name in (*KEYS, *extra)}
        # Resolve references from this same snapshot, never a preceding get().
        for marker_key in ("authority/accepted/design", "authority/accepted/plan"):
            marker = values.get(marker_key) or {}
            if marker.get("review_key"):
                values[marker["review_key"]] = self.store.checkpoint_get_db(db, rid, marker["review_key"])
        design = values.get("candidate/design") or {}
        if design.get("candidate"):
            name = "workspace-candidate/" + design["candidate"]["id"]
            values[name] = self.store.checkpoint_get_db(db, rid, name)
        for prefix in PREFIXES:
            values.update(self.store.checkpoint_rows_db(db, rid, prefix=prefix))
        values["authority/submitted-answers"] = self.store._submitted_answers(db, rid)
        values["run/replans"] = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0]).get("replans", 0)
        return values

    def _sources(self, rid, value):
        from .candidate_delivery import CandidateDelivery
        original = value["guards"].get("candidate/design") or value["guards"].get("design/review-receipt") or {}
        DesignDocuments(self.engine).verify_review_artifact(original)
        parent = CandidateDelivery(self.engine).require_inputs(rid, value["journal"], value["pending"])
        ref = CandidateRef.model_validate(value["pending"]["candidate"])
        data = self.candidates.record(ref)
        pending, journal = value["pending"], value["journal"]
        merge = pending["merge"]
        if (pending.get("parent") != parent.model_dump() or data.get("parent") != parent.model_dump()
                or data.get("spec") != pending.get("spec") or pending.get("base") != journal["incoming"]
                or data["baseline"]["commit"] != journal["incoming"] or merge.get("incoming") != journal["incoming"]
                or data.get("initialization") != merge.get("receipt")
                or self.artifacts.json(data["initialization"]) != {key: row for key, row in merge.items() if key != "receipt"}):
            raise StateConflict("Design reentry pending lost its exact initialized merge source")
        if (data.get("writer") or data.get("acceptance") or data.get("pending_derivation")
                or data["status"] != "INITIALIZED" or value["pending"]["merge"].get("conflicts")):
            raise StateConflict("Design reentry requires its unchanged closed merge input")
        self.candidates._delivery_recheck_paths(ref, data, CandidateSpec.model_validate(data["spec"]))
        for candidate in (parent, ref):
            self.candidates.verify_seal(candidate, candidate.seal)
        work = Path(value["pending"]["integration"])
        if (git(work, "rev-parse", "HEAD") != value["pending"]["base"]
                or tree_hash(work) != value["pending"]["baseline_hash"]):
            raise StateConflict("Design reentry private integration changed")
        if value.get("integration_scene") is not None:
            from .candidate_task_handoff import snapshot
            if snapshot(self.engine, work, pending["base"]) != value["integration_scene"]:
                raise StateConflict("Design reentry integration identity or complete source changed")
        design = value["guards"].get("design")
        if isinstance(design, dict) and design.get("output_protocol") == "workspace-files-v1":
            marker = value["guards"].get("authority/accepted/design") or {}
            proof = self.engine.authority.receipt(rid, original.get("review", {}))
            old_ref = CandidateRef.model_validate(original["candidate"])
            old = self.store.get(rid, "workspace-candidate/" + old_ref.id, {})
            acceptance = self.artifacts.json(old["acceptance"])
            gate = self.artifacts.json(old["gates"]["design_review"])
            context = DesignDocuments(self.engine).context(rid, Path(parent.source))
            if (not original.get("integrated") or old.get("commit") != original.get("commit")
                    or acceptance.get("candidate") != old_ref.id or acceptance.get("seal") != old_ref.seal
                    or acceptance.get("spec_hash") != digest(old["spec"])
                    or self.artifacts.json(acceptance["metadata"]) != design
                    or marker.get("artifact_hash") != digest(design) or marker.get("review_hash") != digest(original["review"])
                    or marker.get("review_key") != "authority/reviews/" + digest(original["review"])
                    or proof.get("owned_candidate") != design or proof["basis"]["scope"] != "design"
                    or context.get("status") != "approved" or context.get("documents") != original.get("review_documents")
                    or not gate.get("passed") or gate.get("seal") != old_ref.seal
                    or original["review_artifact"] not in gate.get("evidence", [])):
                raise StateConflict("Design reentry lost the original published design acceptance")
        return parent, ref

    def reserve(self, rid, journal, pending_key, pending):
        expected_key = "candidate/delivery-recheck/" + digest([journal["candidate_binding"], journal["incoming"]])
        if (pending_key != expected_key or journal.get("phase") != "reintegrating"
                or journal.get("publication_started") or journal.get("runtime_failure")):
            raise StateConflict("Design reentry cannot replace publication or another delivery operation")
        key = PREFIX + digest([journal["candidate_binding"], journal["incoming"]])
        if self.store.get(rid, key) is not None:
            record = self.require_current(rid, key)
            frozen = self.artifacts.json(record["input"])
            if frozen["journal"] != journal or frozen["pending_key"] != pending_key or frozen["pending"] != pending:
                raise StateConflict("Design reentry cannot replace its original input preimage")
            return key, record
        extra = [pending_key]
        for raw in (pending["parent"], pending["candidate"]):
            extra.append("workspace-candidate/" + raw["id"])
        with self.store.connect() as db:
            guards = self._guards(db, rid, extra)
        if guards[pending_key] != pending or guards["delivery/journal"] != journal:
            raise StateConflict("Design reentry no longer names its original delivery inputs")
        value = {"version": 1, "run": rid, "journal": deepcopy(journal), "pending_key": pending_key,
                 "pending": deepcopy(pending), "guards": guards, "guard_extra": extra}
        from .candidate_task_handoff import snapshot
        value["integration_scene"] = snapshot(self.engine, Path(pending["integration"]), pending["base"])
        parent, ref = self._sources(rid, value)
        bundles = []
        for candidate in (parent, ref):
            entries = self.candidates.verify_seal(candidate, candidate.seal).entries
            documents = {path: {"entry": row, "document": self.candidates.document(candidate, path).model_dump()}
                for path, row in entries.items() if row["kind"] == "file" and path.endswith(".md")
                and path_allowed(path, DESIGN_SCOPES)}
            bundles.append({"candidate": candidate.model_dump(), "documents": documents})
        value.update(old_design_bundle=bundles[0], proposed_design_bundle=bundles[1])
        record = {"version": 1, "phase": "frozen",
                  "input": self.artifacts.put(value, "delivery_design_reentry_input")}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, rid, key) is not None
                    or self._guards(db, rid, extra) != guards):
                raise StateConflict("Design reentry inputs changed before freezing")
            self._sources(rid, value)
            self.store._put(db, rid, key + "/input", {"version": 1, "input": record["input"]})
            self.store._put(db, rid, key, record)
        return key, record

    def require_current(self, rid, key):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = self.store.checkpoint_get_db(db, rid, key)
            if not record or record.get("version") != 1 or record.get("phase") != "frozen":
                raise StateConflict("Design reentry cursor is missing or cannot consume frozen inputs")
            if self.store.checkpoint_get_db(db, rid, key + "/input") != {"version": 1, "input": record["input"]}:
                raise StateConflict("Design reentry lost its immutable input producer")
            value = self.artifacts.json(record["input"])
            if (value.get("version") != 1 or value.get("run") != rid
                    or key != PREFIX + digest([value["journal"]["candidate_binding"], value["journal"]["incoming"]])
                    or self._guards(db, rid, value["guard_extra"]) != value["guards"]):
                raise StateConflict("Frozen design reentry authority, delivery or budget inputs changed")
            self._sources(rid, value)
            return record
