from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from .diagnostics import adopt_logs
from .errors import AA2Error, IncompleteIteration
from .interaction import question_binding, validate_answer
from .models import parse_plan
from .recovery import implemented_candidate
from .replanning import assess
from .state_codec import (
    checkpoint_get_db,
    checkpoint_keys_db,
    checkpoint_query_db,
    checkpoint_reader,
    checkpoint_rows_db,
    checkpoint_wire_bytes_db,
    checkpoint_wire_sha256_db,
    delete_query_db,
    put_wire_db,
)
from .state_connection import MIGRATION_INTENT, StateConnection, migration_gate, require_format
from .state_format import SCHEMA as SCHEMA
from .state_format import create_schema
from .util import digest, file_lock, identifier, now, redact

TERMINAL = ("SUCCEEDED", "CANCELLED")


class Store:
    checkpoint_reader = staticmethod(checkpoint_reader)
    checkpoint_get_db = staticmethod(checkpoint_get_db)
    checkpoint_wire_bytes_db = staticmethod(checkpoint_wire_bytes_db)
    checkpoint_wire_sha256_db = staticmethod(checkpoint_wire_sha256_db)
    checkpoint_keys_db = staticmethod(checkpoint_keys_db)
    checkpoint_rows_db = staticmethod(checkpoint_rows_db)
    def __init__(self, project: Path, *, readonly=False, _snapshot_locks=(), _initialize=False):
        self.readonly = readonly
        if _snapshot_locks and not readonly:
            raise ValueError("An immutable state snapshot must be read-only")
        self.root = project.resolve() / ".aa2"
        if self.root.is_symlink():
            raise AA2Error("Project state must be a local directory, not a symlink")
        self.path = self.root / "state.sqlite"
        self._snapshot_locks = _snapshot_locks
        self._immutable_state = self._snapshot_state() if _snapshot_locks else None
        if (self.root / MIGRATION_INTENT).exists():
            raise AA2Error("Offline state migration is incomplete; preserve files and follow its receipt")
        if self.path.exists():
            with closing(sqlite3.connect(self._uri("ro"), uri=True)) as db:
                require_format(db)
            if self._immutable_state is not None:
                self.verify_snapshot()
            return
        if readonly:
            raise AA2Error("Project state database does not exist")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        with file_lock(self.root / "initialize.lock"):
            if (self.root / MIGRATION_INTENT).exists():
                raise AA2Error("Offline state migration is incomplete")
            if self.path.exists():
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                    require_format(db)
                return
            temporary = self.root / "state.initializing.sqlite"
            temporary.unlink(missing_ok=True)
            try:
                with closing(sqlite3.connect(temporary, factory=StateConnection)) as db:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                    create_schema(db)
                    db.commit()
                with temporary.open("rb") as stream:
                    os.fsync(stream.fileno())
                temporary.replace(self.path)
                fd = os.open(self.root, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temporary.unlink(missing_ok=True)

    @classmethod
    @contextmanager
    def immutable_snapshot(cls, project):
        """Hold existing source locks for all reads and the caller's admission commit."""
        root = project.resolve() / ".aa2"
        with (file_lock(root / "controller.lock", blocking=False, existing=True) as controller,
              file_lock(root / "migration.lock", blocking=False, existing=True) as migration):
            # An exclusive migration lock excludes normal Store connections as well as maintenance.
            source = cls(project, readonly=True, _snapshot_locks=(
                ("controller.lock", controller), ("migration.lock", migration)))
            try:
                yield source
            finally:
                source._snapshot_locks = ()

    def _uri(self, mode):
        return self.path.as_uri() + "?mode=" + mode + ("&immutable=1" if self._immutable_state is not None else "")

    def _snapshot_state(self):
        if not self._snapshot_locks:
            raise AA2Error("Source state snapshot requires its controller and migration locks")
        root = self.root.lstat()
        if not stat.S_ISDIR(root.st_mode):
            raise AA2Error("Source state must be a local directory")
        observed = [root]
        for name, fd in self._snapshot_locks:
            held, current = os.fstat(fd), (self.root / name).lstat()
            if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino) or (
                    not stat.S_ISREG(held.st_mode) or held.st_uid != os.getuid() or held.st_nlink != 1):
                raise AA2Error("Source state lock is unsafe or changed during the snapshot")
            observed.append(current)
        if os.path.lexists(self.root / MIGRATION_INTENT):
            raise AA2Error("Offline source state migration is incomplete")
        if os.path.lexists(self.path.with_name(self.path.name + "-journal")):
            raise AA2Error("Source state must have its journal reconciled")
        for suffix in ("", "-wal", "-shm"):
            try:
                info = self.path.with_name(self.path.name + suffix).lstat()
            except FileNotFoundError:
                if not suffix:
                    raise
                observed.append(None)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise AA2Error("Source database and sidecars must be regular local files")
            if suffix == "-wal" and info.st_size:
                raise AA2Error("Source state must have its WAL reconciled")
            observed.append(info)
        return tuple(None if info is None else
                     (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                     for info in observed)

    def verify_snapshot(self):
        if self._snapshot_state() != self._immutable_state:
            raise AA2Error("Source state changed during the read-only snapshot")

    @contextmanager
    def connect(self):
        # Normal write entry points share this finite maintenance gate.
        # It does not imply legacy processes/handles obey it.
        immutable = self._immutable_state is not None
        with (nullcontext() if immutable else migration_gate(self.root)):
            if immutable:
                self.verify_snapshot()
            if (self.root / MIGRATION_INTENT).exists():
                raise AA2Error("Offline state migration is incomplete")
            mode = "ro" if self.readonly else "rw"
            db = sqlite3.connect(self._uri(mode), uri=True,
                                 timeout=15, factory=StateConnection)
            try:
                db.row_factory = sqlite3.Row
                require_format(db)  # before WAL PRAGMA or any project write
                db.execute("PRAGMA foreign_keys=ON")
                if not self.readonly:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA synchronous=FULL")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()
            if immutable:
                self.verify_snapshot()

    def migrate(self):
        """Schema 8 conversion is an explicit offline command, never a runtime side effect."""
        if self.readonly:
            raise AA2Error("Read-only state cannot migrate")
        with self.connect() as db:
            require_format(db)

    def finish_recovery(self, rid, updates, pending, *, replan=None, successor=None):
        """Dispatch and retire the obsolete question together; retain raw history."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            from .candidate_environment_failure import publish_recovery_owner, recovery_transaction_guard
            failed_owner = recovery_transaction_guard(self, db, rid, updates, dispatch=True)
            for key, value in updates.items():
                self._put(db, rid, key, value)
            publish_recovery_owner(self, db, rid, failed_owner, updates)
            if pending:
                db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=?",
                           (rid, f"replan-stalled/{pending['evaluation']}"))
            if replan is not None:
                next_plan = self._prepare_replan(db, rid, *replan)
                self._put(db, rid, "replanning/pending", {**next_plan, "controller_owned": True})
            if successor is not None:
                count_key = "recovery/count/" + successor["id"]
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, count_key), wire_index=0).fetchone()
                count = (json.loads(row[0]) if row else 0) + 1
                self._put(db, rid, count_key, count)
                self._put(db, rid, "recovery/active", {"version": 1, "failure": successor, "attempt": count})
                self._put(db, rid, f"recovery/failures/{successor['id']}/{count}", successor)
                self._event(db, rid, "recovery.requested", {"failure": successor["id"], "owner": successor["origin_id"],
                    "component": successor["component"], "kind": successor["kind"]})
            self._event(db, rid, "recovery.dispatched", {"pending_issues_retained": True})

    def _put(self, db, rid, key, value, *, frontend_recovery=False, clarify_anchor_recovery=False,
             coverage_rereview=False, research_rereview=False, prototype_admission=False, corrected_design_reentry=False,
             provider_recovery=False):
        from .state_codec import _transaction
        _transaction(db, write=True)
        if key.startswith("provider-recovery/"):
            from .faults import StateConflict
            from .ordinary_managed_launch import require_controller_lock
            if not provider_recovery or (not key.endswith("/state") and self.checkpoint_get_db(db, rid, key) is not None):
                raise StateConflict("Model recovery evidence requires its original controller transaction")
            require_controller_lock(self.root)
        if key.startswith("recovery/corrected-design-reentry/"):
            missing = object()
            if not corrected_design_reentry or self.checkpoint_get_db(db, rid, key, missing) is not missing:
                from .faults import StateConflict
                raise StateConflict("Corrected design re-entry receipts require their owning transaction and are immutable")
        if key.startswith("prototype-admission/"):
            from .faults import StateConflict
            from .ordinary_managed_launch import require_controller_lock
            if not prototype_admission:
                raise StateConflict("Prototype admission records require their owning controller transaction")
            require_controller_lock(self.root)
        for scope, owned in (("coverage", coverage_rereview), ("research", research_rereview)):
            if key.startswith(scope + "-rereview/") and (
                    not owned or key in self.checkpoint_keys_db(db, rid, prefix=key)):
                from .faults import StateConflict
                raise StateConflict(scope.capitalize() + " re-review records require their owning transaction and are immutable")
        if key.startswith("clarify-anchor-recovery/"):
            from .faults import StateConflict
            if not clarify_anchor_recovery or key in self.checkpoint_keys_db(db, rid, prefix=key):
                raise StateConflict("Clarification anchor recovery records require their owning transaction and are immutable")
        if key.startswith("candidate-frontend-recovery/"):
            from .faults import StateConflict
            missing = object()
            previous = self.checkpoint_get_db(db, rid, key, missing)
            if previous is not missing:
                if previous != value:
                    raise StateConflict("Frontend preparation recovery records are immutable")
                return  # Even byte-level rewrites of an equal legacy record are unnecessary.
            if not frontend_recovery:
                raise StateConflict("Frontend preparation recovery requires its owning transaction")
        if key.startswith('candidate-environment-prerequisite/') and key.endswith((
                '/input', '/question', '/answer-input', '/answer', '/revalidation-input', '/revalidation-choice',
                '/ready-input', '/ready-choice', '/ready', '/metadata-input', '/metadata-launch',
                '/metadata-observation', '/metadata', '/resolution-input', '/resolution', '/completion-input', '/completion', '/task-handoff',
                '/task-checks-input', '/task-checks', '/task-tested', '/task-review-input', '/task-review-launch', '/task-review',
                '/task-reviewed', '/candidate-gates-input', '/candidate-acceptance-input', '/candidate-acceptance',
                '/candidate-commit-input', '/candidate-commit-intent', '/candidate-commit',
                '/task-success-input', '/task-success', '/task-integration-input', '/task-integration/intent',
                '/task-integration-done', '/task-integration-anchor/input', '/task-integration-anchor')) or (
                    key.startswith('candidate-environment-prerequisite/') and '/candidate-gate/' in key):
            from .faults import StateConflict
            previous = self.checkpoint_get_db(db, rid, key)
            if previous is not None and previous != value:
                raise StateConflict('Initial failed preparation input is immutable')
        if key.startswith('candidate-initial-resolution/'):
            from .faults import StateConflict
            previous = self.checkpoint_get_db(db, rid, key)
            if previous is not None and previous != value:
                from .artifacts import ArtifactStore
                completed = {**previous, 'phase': 'completed',
                    'receipt': ArtifactStore.reference(previous['input'], 'candidate_initial_resolution_failure')}
                if previous.get('phase') != 'recording' or value != completed:
                    raise StateConflict('Initial resolver observation and completed receipt are immutable')
        if key.startswith('candidate-initial-repair-input/'):
            from .faults import StateConflict
            previous = self.checkpoint_get_db(db, rid, key)
            if previous is not None and previous != value:
                identity = value.get('control_identity')
                ready = {**previous, 'control_identity': identity}
                completed = {**previous, 'phase': 'completed', 'receipt': value.get('receipt')}
                if not (previous.get('phase') == 'started' and (
                        'control_identity' not in previous and identity is not None and value == ready
                        or previous.get('control_identity') is not None and value == completed)):
                    raise StateConflict('Initial resolver repair input and its completed receipt are immutable')
        if key.startswith('candidate-initial-repair-materialization/'):
            from .faults import StateConflict
            previous = self.checkpoint_get_db(db, rid, key)
            if previous is not None and previous != value:
                prepared = {**previous, 'phase': 'prepared', 'candidate': value.get('candidate'),
                    'candidate_record': value.get('candidate_record')}
                if previous.get('phase') != 'creating' or value != prepared:
                    raise StateConflict('Initial resolver materialization reservation is immutable')
        if key.startswith(('candidate-initial-repair-candidate/', 'candidate-initial-repair-author/')) or (
                key.startswith('candidate-initial-repair-materialization/') and key.endswith('/created')):
            from .faults import StateConflict
            previous = self.checkpoint_get_db(db, rid, key)
            if previous is not None and previous != value:
                raise StateConflict('Initial resolver candidate ownership is immutable')
        if key.startswith('delivery/design-reentry/') and (('/task-handoff/' in key and key.endswith('/intent')) or any(part in key for part in (
                '/final-review/correction/',
                "/task-prepared/", "/task-phase/", "/task-terminal/", "/task-progress/", "/final-preparation/", "/final-acceptance/")) or key.endswith((
                '/input', '/design-permission', '/design-start', '/design-git-input', '/design-git-intent',
                '/design-handoff-input', '/design-publication', '/plan-permission', '/plan-start',
                '/plan-input', '/plan-writer-input', '/plan-author-result', '/plan-precheck-input', '/plan-protection-input', '/plan-review',
                '/plan-git-input', '/plan-git-intent', '/plan-activation-input', '/plan-activation', '/plan-handoff-input',
                '/plan-publication', '/plan-publication-history', '/plan-completion', '/task-transition', '/task-followup',
                '/task-followup-dispatch', '/task-integration-anchor', '/final-input',
                '/final/initialization-start', '/final/initialization-prepared', '/final/initialization', '/final-checks', '/final-review',
                '/final-review/history', '/final-acceptance', '/final-git-input', '/final-git-intent', '/final-handoff-input',
                '/final-verified', '/final-adoption/start', '/final-progress/result', '/final-publication',
                '/final-adoption/result'))):
            from .faults import StateConflict
            previous = self.checkpoint_get_db(db, rid, key)
            if previous is not None and previous != value:
                raise StateConflict('Delivery design input producer is immutable')
        if key.startswith('legacy-successor-inspection/') and key.endswith('/root'):
            from .faults import StateConflict
            previous = self.checkpoint_get_db(db, rid, key)
            if previous is not None and previous != value:
                raise StateConflict('Historical inspection reconstruction root is immutable')
        if key == "recovery/output-limit-handoff" or key.startswith("recovery/gate-history/output-limit-handoff/"):
            from .faults import StateConflict
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
            if row is not None and json.loads(row[0]) != value:
                raise StateConflict("Normal recovery handoff records are immutable")
        if key.startswith("recovery/contract-reentry/") and key.endswith(("/base", "/accepted", "/closed")):
            from .faults import StateConflict
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
            if row is not None and json.loads(row[0]) != value:
                raise StateConflict("Accepted rebuild source records are immutable")
        if key.startswith("verification/batches/"):
            from .faults import StateConflict
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
            previous = json.loads(row[0]) if row else None
            if previous and previous.get("phase") == "completed" and previous != value:
                raise StateConflict("Completed verification observation cannot be overwritten")
        if key.startswith("recovery/permits/"):
            from .faults import StateConflict
            from .recovery_identity import action_contract
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
            previous = json.loads(row[0]) if row else None
            if previous and previous.get("outcome_hash") and previous["outcome_hash"] != digest(previous.get("outcome", {})):
                raise StateConflict("Completed action result integrity mismatch")
            if previous and previous.get("phase") == "completed":
                if (not value or value.get("phase") != "completed" or value.get("outcome") != previous.get("outcome")
                        or action_contract(value.get("action", {})) != action_contract(previous.get("action", {}))
                        or any(value.get(name) != previous.get(name) for name in
                               ("source_hash", "plan_hash", "task_scopes", "prototype_binding", "cycle_id", "owner"))):
                    raise StateConflict("Completed action outcome cannot be overwritten")
            if value and value.get("phase") == "completed":
                value = {**value, "outcome_hash": digest(value.get("outcome", {}))}
        put_wire_db(db, *(rid, key, json.dumps(value, ensure_ascii=True)))
        adopt_logs(db, self.root, value)

    def prepare_recording_recovery(self, rid, key, record, guards, question_keys, questions, *,
                                   previous, observation_key, observation):
        """Keep the same failure/attempt; preparation does not answer or retire a wait."""
        from .faults import StateConflict
        from .recording_recovery import OWNER
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] not in {'RUNNING', 'WAITING_USER'}:
                raise StateConflict('Recording admission requires the normal running recovery entry')
            for name, expected in {**guards, OWNER + record['task_id']: previous, observation_key: None}.items():
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, name), wire_index=0).fetchone()
                if (json.loads(row[0]) if row else None) != expected:
                    raise StateConflict('Recording admission inputs changed before publication')
            current = self._decision_questions(db, rid, question_keys)
            if current != questions or any(q['answer'] is not None for q in current):
                raise StateConflict('Recording admission cannot reinterpret an existing human answer')
            self._put(db, rid, key, record)
            self._put(db, rid, OWNER + record['task_id'], key)
            self._put(db, rid, observation_key, observation)
            self._event(db, rid, 'recording.diagnosis_prepared', {'receipt': key,
                'task_id': record['task_id'], 'failure': record['original_active']['failure']['id']})

    def activate_plan_patch(self, rid, journal_id):
        """CAS activation. Git/files are snapshotted before this transaction, never called atomic with it."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Decode only this activation's dependencies, under the same write
            # transaction. Cache absence as well as values during validation.
            rows = {"authority/submitted-answers": self._submitted_answers(db, rid)}
            absent, missing = set(), object()
            def get(name, default=None):
                if name not in rows and name not in absent:
                    value = checkpoint_get_db(db, rid, name, missing)
                    if value is missing:
                        absent.add(name)
                    else:
                        rows[name] = value
                return rows.get(name, default)

            key = "plan_revision/journal/" + journal_id
            get(key)
            journal = rows[key]
            from .delivery_design_reentry import validate_plan_activation
            design_impact = validate_plan_activation(self, db, rid, journal)
            from .final_plan_transition import validate_activation
            validate_activation(self, rid, journal, get)
            from .plan_candidates import validate_candidate_journal
            validate_candidate_journal(self, rid, journal, get)
            from .failed_environment_plan import validate_activation as validate_failed_activation
            validate_failed_activation(self, db, rid, journal)
            from .plan_proposals import validate_materialization
            validate_materialization(journal, get, self.root, journal_id)
            if journal["phase"] == "activated":
                from .recording_recovery import validate_journal
                validate_journal(journal, get, self.root)
                return
            revision = get("plan_revision/current", {}).get("revision", 1)
            get("plan")
            if revision != journal["base_revision"] or rows["plan"] != journal["previous_plan"]:
                raise AA2Error("Plan activation CAS failed; preserving proposal and recovery snapshots")
            from .plan_revision import validate_timing_journal
            validate_timing_journal(journal)
            from .recording_recovery import validate_journal
            validate_journal(journal, get, self.root)
            from .contract_corrections import (
                legacy_contract_contexts,
                validate_contract_journal,
            )
            contexts = None
            if journal.get("version") == 2 and journal.get("patch", {}).get("contract_corrections"):
                from .artifacts import ArtifactStore
                operations = ("recovery/patch/" + journal_id, "recovery/patch-review/" + journal_id)
                legacy_keys = ["recovery/patch-context/" + journal_id,
                               *("invocation/" + operation for operation in operations)]
                for operation in operations:
                    legacy_keys.extend(checkpoint_keys_db(db, rid, prefix="presentation/" + operation + "/"))
                for name in legacy_keys:
                    get(name)
                legacy_rows = {name: rows[name] for name in legacy_keys if name in rows}
                contexts = legacy_contract_contexts(journal, journal_id, legacy_rows, ArtifactStore(self.root).json)
            validate_contract_journal(journal, get, legacy_contexts=contexts)
            from .evidence_admission import (
                requires_admission,
                validate_admission_journal,
            )
            if requires_admission(journal):
                from .config import ConfigStore
                admission_options = {"shared_browsers": ConfigStore(self.root.parent).load().shared_cache.enabled}
                if design_impact is not None:
                    admission_options["design_impact"] = design_impact
                validate_admission_journal(journal, get,
                    **admission_options)
            # History retains every old task/development slot, including evidence
            # outside the affected set. Freeze these and the fixed activation
            # inputs BEFORE any writes: later decisions must still see old done,
            # task state and missing records, never our own new checkpoint values.
            for prefix in ("develop/", "task_state/"):
                for name in checkpoint_keys_db(db, rid, prefix=prefix):
                    get(name)
            get("task_origins")
            get("develop/done")
            if get("authority/protocol") or journal.get("review", {}).get("authority"):
                from .review_authority import validate_journal_authority
                validate_journal_authority(journal, get)
                review = (journal.get("authority_reassessment") or journal)["review"]
                review_key = "authority/reviews/" + digest(review)
                get(review_key)
                get("authority/correction")
                self._put(db, rid, "authority/accepted/plan", {"version": 1,
                    "artifact_hash": digest(journal["plan"]), "review_hash": digest(review), "review_key": review_key})
                correction = rows[review_key]["basis"].get("correction")
                if correction:
                    if correction != rows.get("authority/correction"):
                        raise AA2Error("Plan correction changed before activation")
                    self._put(db, rid, "authority/correction", {**correction, "completed": {
                        "review_key": review_key, "artifact_hash": digest(journal["plan"])}})
            self._put(db, rid, f"plan_revision/history/{revision}", {
                "plan": rows["plan"], "tasks": {k: v for k, v in rows.items() if k.startswith(("develop/", "task_state/"))}})
            origins = dict(rows.get("task_origins", {}))
            for task in journal["plan"]["tasks"]:
                origins[task["id"]] = task["origin_id"]
            self._put(db, rid, "task_origins", origins)
            self._put(db, rid, "plan", journal["plan"])
            if journal.get('recording'):
                proof = journal['recording']
                self._put(db, rid, 'recovery/recording/plans/' + proof['receipt_hash'] + '/' + digest(journal['plan']),
                          {'journal': key, 'review_hash': digest(journal['recording_review'])})
            from .check_production import activation_updates
            for name, value in activation_updates(journal.get("evidence_admission", {})).items():
                self._put(db, rid, name, value)
            self._put(db, rid, "plan_revision/current", {"version": 1, "revision": revision + 1})
            done = set(rows.get("develop/done", [])) - set(journal["affected"])
            done &= {t["id"] for t in journal["plan"]["tasks"]}
            self._put(db, rid, "develop/done", sorted(done))
            for task_id in set(journal["affected"]) | set(journal.get("patch", {}).get("remove_tasks", [])):
                delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?', (rid, 'develop/review-evidence/' + task_id))
            for task_id in journal["affected"]:
                predecessor = task_id
                if task_id not in journal["reopen"] and task_id not in {t["id"] for t in journal["previous_plan"]["tasks"]}:
                    replaced = [t["id"] for t in journal["previous_plan"]["tasks"]
                                if t["id"] in journal.get("patch", {}).get("remove_tasks", []) and t["origin_id"] == origins[task_id]]
                    if len(replaced) == 1:
                        predecessor = replaced[0]
                accepted = predecessor in rows.get("develop/done", [])
                previous = rows.get("develop/task/" + predecessor, {})
                old = rows.get("task_state/" + task_id, {})
                # A task can have completed independent acceptance before its
                # scheduler integration checkpoint. Preserve that existing
                # state; the subsequent inspection still validates the exact
                # candidate acceptance and activated contract before execution.
                accepted = accepted or (previous.get("phase") == "accepted" and bool(previous.get("commit"))
                    and rows.get("task_state/" + predecessor, {}).get("implementation") == "accepted")
                state = {"version": 1, "revision": old.get("revision", 1) + 1,
                         "implementation": "needs_repair" if task_id in journal["reopen"] else (
                             "accepted" if accepted else "pending"),
                         "evidence": "stale"}
                self._put(db, rid, "task_state/" + task_id, state)
                retained = {}
                if previous.get("output_protocol") == "workspace-files-v1":
                    retained = {k: previous[k] for k in (
                        "output_protocol", "candidate", "workspace", "source_hash", "base", "contracts",
                        "generation", "request", "implementation", "author_input") if k in previous}
                elif task_id not in rows.get("develop/done", []) and journal.get("snapshots", {}).get(task_id):
                    retained["workspace"] = journal["snapshots"][task_id]["workspace"]
                elif task_id not in {t["id"] for t in journal["previous_plan"]["tasks"]}:
                    origin = origins[task_id]
                    inherited = [snapshot for old_id, snapshot in journal.get("snapshots", {}).items()
                                 if origins.get(old_id) == origin and old_id not in rows.get("develop/done", [])]
                    if len(inherited) > 1:
                        raise AA2Error("Multiple unfinished candidates need explicit reconciliation before splitting their origin")
                    if inherited:
                        if inherited[0].get("output_protocol") == "workspace-files-v1":
                            owner = rows.get("develop/task/" + inherited[0]["task_id"], {})
                            retained = {k: owner[k] for k in (
                                "output_protocol", "candidate", "workspace", "source_hash", "base", "contracts",
                                "generation", "request", "implementation", "author_input") if k in owner}
                        else:
                            retained["resume_base"] = inherited[0]["commit"]
                gap = journal.get("generator_input_gap") or {}
                generator_continuation = (gap and gap["task"]["id"] == task_id
                                          and gap["candidate"] == previous.get("candidate"))
                self._put(db, rid, "develop/task/" + task_id, {
                    **retained,
                    "phase": ("rejected" if task_id in journal["reopen"] else "reverify"
                              if generator_continuation or implemented_candidate(previous, accepted) else "pending"),
                    "feedback": {"controller_recovery": journal["reason"]},
                    "previous_evidence": previous, "revision": state["revision"]})
            for prefix in ("readme", "candidate/readme", "verify"):
                delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND (key=? OR substr(key,1,?)=?)', (rid, prefix, len(prefix) + 1, prefix + '/'))
            self._put(db, rid, key, {**journal, "phase": "activated"})
            from .final_plan_transition import record_activation
            record_activation(self, db, rid, journal)
            if journal.get("output_protocol") == "workspace-files-v1":
                self._put(db, rid, "plan_revision/pending-handoff", {"journal": key,
                    "candidate": journal["candidate"], "commit": journal["candidate_commit"]})
            from .failed_environment_plan import record_activation as record_failed_activation
            record_failed_activation(self, db, rid, journal, key, rows.keys())
            from .delivery_design_reentry import record_plan_activation
            record_plan_activation(self, db, rid, journal, key)
            self._event(db, rid, "plan.patch_activated", {"revision": revision + 1, "affected": journal["affected"], "journal": key})

    def finish_plan_candidate_handoff(self, rid, pointer, journal, candidate, *, publication=None):
        from .faults import StateConflict
        from .review_authority import source_identity
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if journal.get("delivery_design_reentry") and publication is None:
                raise StateConflict("Design-transition plan publication requires its exact owner guard")
            def get(key):
                return checkpoint_get_db(db, rid, key)
            if (get("plan_revision/pending-handoff") != pointer or get(pointer["journal"]) != journal
                    or get("plan") != journal["plan"]
                    or get("workspace-candidate/" + candidate["ref"]["id"]) != candidate
                    or candidate.get("handoff_receipt", {}).get("status") != "completed"):
                raise StateConflict("Plan handoff consumer changed; preserve the activated journal")
            from .candidate_workspace import CandidateRef, CandidateWorkspace
            from .workspace import WorkspaceManager
            seal = CandidateWorkspace(self, None).verify_seal(CandidateRef.model_validate(candidate["ref"]), candidate["ref"]["seal"])
            WorkspaceManager.verify_stage_checkout(Path(journal["integration"]), candidate["handoff_receipt"], seal)
            pending = get(journal["candidate_reservation"])
            from .plan_candidates import UPSTREAM
            for key in UPSTREAM:
                expected = (digest({"version": 1, "artifact_hash": digest(journal["plan"]),
                    "review_hash": digest(journal["review"]),
                    "review_key": "authority/reviews/" + digest(journal["review"])})
                    if key == "authority/accepted/plan" else pending["upstream_receipts"][key])
                if digest(get(key)) != expected:
                    raise StateConflict("Plan upstream acceptance changed before handoff publication")
            sources = dict(pending["authority_sources"])
            sources["plan"] = digest(journal["plan"])
            sources["plan_revision/current"] = digest(get("plan_revision/current"))
            actual = source_identity(lambda key: self._submitted_answers(db, rid) if key == "authority/submitted-answers" else get(key))
            if actual != sources:
                raise StateConflict("Plan authority or answers changed before final handoff publication")
            from .final_plan_transition import validate_activation
            validate_activation(self, rid, journal, lambda key:
                self._submitted_answers(db, rid) if key == "authority/submitted-answers" else get(key))
            from .failed_environment_plan import validate_activation as validate_failed_activation
            validate_failed_activation(self, db, rid, journal)
            upstream = {k: v for k, v in sources.items() if k not in {"plan", "plan_revision/current"}}
            upstream["provider_research"] = digest(get("provider_research"))
            pending_plan = {"output_protocol": "workspace-files-v1",
                "metadata": journal["plan"], "candidate": journal["candidate"], "commit": journal["candidate_commit"],
                "integrated": True, "authority_sources": sources, "upstream_sources": upstream}
            if journal.get("delivery_design_reentry"):
                pending_plan["delivery_design_reentry"] = journal["delivery_design_reentry"]
            updates = {"candidate/plan": pending_plan, pointer["journal"]: {**journal, "handoff_completed": True},
                       "plan_revision/pending-handoff": None}
            extra = publication(db, updates) if publication is not None else {}
            if set(extra) & set(updates):
                raise StateConflict("Plan publication callback cannot replace normal consumer updates")
            for name, value in {**updates, **extra}.items():
                self._put(db, rid, name, value)
            self._event(db, rid, "plan.candidate_handoff_completed", {"journal": pointer["journal"], "commit": journal["candidate_commit"]})

    def _run(self, row):
        if row is None:
            return None
        return {**dict(row), "data": json.loads(row["data"])}

    def current(self, unfinished: bool = False):
        with self.connect() as db:
            where = "WHERE status NOT IN ('SUCCEEDED','CANCELLED')" if unfinished else ""
            row = db.execute(f"SELECT * FROM runs {where} ORDER BY created DESC LIMIT 1").fetchone()
            return self._run(row)

    def run(self, run_id: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise AA2Error(f"Unknown run: {run_id}")
            return self._run(row)

    def admit(self, source: str, config: dict, *, original_project: Path | None = None) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM runs WHERE status NOT IN ('SUCCEEDED','CANCELLED')").fetchone():
                raise IncompleteIteration("上一轮迭代尚未完成")
            rid = identifier("run")
            data = {"source": source, "config": redact(config), "outcome": "", "replans": 0}
            if original_project is not None:
                from .ui_comparison import VERSION
                data["ui_comparison_version"] = VERSION
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)",
                       (rid, "RUNNING", "capture", now(), now(), json.dumps(data)))
            if original_project is not None:
                from .skill_startup import bind_project
                bind_project(self, rid, original_project, db=db)
            self._event(db, rid, "run.created", {"source": source})
        return self.run(rid)

    def _event(self, db, rid, kind, data):
        db.execute("INSERT INTO events(run_id,time,kind,data) VALUES(?,?,?,?)",
                   (rid, now(), kind, json.dumps(redact(data), ensure_ascii=True)))

    def event(self, rid, kind, data):
        with self.connect() as db:
            self._event(db, rid, kind, data)

    def update(self, rid: str, *, status=None, stage=None, **data):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._update_run(db, rid, status=status, stage=stage, **data)

    def _update_run(self, db, rid, *, status=None, stage=None, **data):
        row = db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        body = json.loads(row["data"])
        body.update(data)
        db.execute("UPDATE runs SET status=?,stage=?,updated=?,data=? WHERE id=?",
                   (status or row["status"], stage or row["stage"], now(), json.dumps(body), rid))
        self._event(db, rid, "run.updated", {"status": status, "stage": stage, **data})

    def stop_recovery(self, rid, error):
        """Retain the failure, and retire only the still-unanswered obsolete retry question."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = {"reason_code": error.reason_code, "reason": str(error), "evidence_refs": error.evidence_refs}
            for qid in error.retire:
                db.execute("UPDATE questions SET superseded=1 WHERE id=? AND run_id=? AND answer IS NULL", (qid, rid))
            if error.failure is not None:
                record.update(failure=error.failure.id, phase=error.failure.phase)
                self._put(db, rid, "recovery/current-fault", {"route": "stopped", **record})
            self._put(db, rid, "recovery/stops/" + digest(record), record)
            self._event(db, rid, "recovery.stopped", record)
            self._update_run(db, rid, status="PAUSED", last_error=error.code, pause_reason=str(error))
        return self.run(rid)

    def record_fault(self, rid, record, *, pause=False):
        """Save the classification and retire generic legacy prompts atomically."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._put(db, rid, "recovery/current-fault", record)
            self._put(db, rid, "recovery/faults/" + record.get("incident_id", digest(record)), record)
            if pause or record.get("route") == "human":
                db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key LIKE 'incident/%' AND answer IS NULL", (rid,))
            if pause:
                body = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])
                body.update(pause_reason="internal_error", incident_id=record["incident_id"])
                db.execute("UPDATE runs SET status='PAUSED',updated=?,data=? WHERE id=?", (now(), json.dumps(body), rid))
            self._event(db, rid, "workflow.internal_error" if pause else "recovery.classified", record)

    def checkpoint(self, rid, key, data):
        self.checkpoints(rid, {key: data})

    def reserve_skill_admission(self, rid, key, intent, guards):
        """Reserve one immutable skill capture request; never refresh its preimage."""
        from .faults import StateConflict
        conflict = False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = checkpoint_get_db(db, rid, key)
            if existing is not None:
                if (existing.get("request") != intent["request"]
                        or checkpoint_get_db(db, rid, "skills/admission-active") != key
                        or any(checkpoint_get_db(db, rid, name) != value for name, value in guards.items())):
                    raise StateConflict("skill_admission_conflict: original request retained")
                return existing
            if any(checkpoint_get_db(db, rid, name) != value for name, value in guards.items()):
                raise StateConflict("skill_admission_inputs_changed")
            active = checkpoint_get_db(db, rid, "skills/admission-active")
            if active is not None and active != key:
                conflict = True
                self._put(db, rid, "skills/admission-conflicts/" + intent["request"], intent)
                self._event(db, rid, "skills.admission_blocked", {"request": intent["request"], "reason": "different_active_request"})
            else:
                self._put(db, rid, key, intent)
                self._put(db, rid, "skills/admission-active", key)
                self._event(db, rid, "skills.admission_started", {"request": intent["request"]})
        if conflict:
            raise StateConflict("skill_admission_conflict: original active request retained")
        return intent

    def transition_skill_admission(self, rid, key, previous, updated):
        from .faults import StateConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (checkpoint_get_db(db, rid, key) != previous
                    or checkpoint_get_db(db, rid, "skills/admission-active") != key
                    or any(checkpoint_get_db(db, rid, name) != value for name, value in previous["guards"].items())
                    or {k: v for k, v in previous.items() if k not in {"phase", "policy"}}
                       != {k: v for k, v in updated.items() if k not in {"phase", "policy"}}
                    or (previous["phase"], updated["phase"]) not in {("reserved", "capturing"), ("capturing", "captured")}):
                raise StateConflict("skill_admission_transition_changed_or_unknown")
            self._put(db, rid, key, updated)

    def retain_skill_capture_object(self, rid, key, ref):
        from .faults import StateConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            intent = checkpoint_get_db(db, rid, key, {})
            if (intent.get("phase") != "capturing" or checkpoint_get_db(db, rid, "skills/admission-active") != key
                    or any(checkpoint_get_db(db, rid, name) != value for name, value in intent["guards"].items())):
                raise StateConflict("skill_capture_owner_changed")
            self._put(db, rid, "skills/admission-objects/" + intent["request"] + "/" + ref["hash"], ref)

    def publish_skill_policy(self, rid, key, intent, policy_ref, guards):
        """Publish once under the exact admission and input preimages."""
        from .faults import StateConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = checkpoint_get_db(db, rid, "skills/policy")
            if current is not None:
                if current != policy_ref:
                    raise StateConflict("skill_policy_conflict: both observations retained")
                return current
            if (checkpoint_get_db(db, rid, key) != intent
                    or checkpoint_get_db(db, rid, "skills/admission-active") != key
                    or intent.get("phase") != "captured" or intent.get("policy") != policy_ref
                    or any(checkpoint_get_db(db, rid, name) != value for name, value in guards.items())):
                raise StateConflict("skill_policy_publication_inputs_changed")
            if "managed" in intent:
                from .skill_origin import managed_observation
                if managed_observation(self, rid, db=db) != intent["managed"]:
                    raise StateConflict("skill_managed_boundary_changed_before_publication")
            self._put(db, rid, "skills/policy", policy_ref)
            self._put(db, rid, key, {**intent, "phase": "frozen", "policy": policy_ref})
            self._event(db, rid, "skills.frozen", {"policy": policy_ref})
            return policy_ref

    def _research_publication_guard(self, db, rid, values):
        from .research_replacement import CURRENT as replacement_key
        from .research_replacement import current as replacement_current
        if "provider_research" in values and replacement_key not in values:
            registered = replacement_current(self, rid, db=db)
            if registered and registered["phase"] == "pending_review":
                from .faults import StateConflict
                raise StateConflict("Pending research replacement publication requires its atomic acceptance receipt")
        if replacement_key in values:
            registered = replacement_current(self, rid, db=db)
            accepted = values[replacement_key]
            if (not registered or accepted != {**registered, "phase": "accepted", "review_key": accepted.get("review_key"),
                                                       "review_receipt_hash": accepted.get("review_receipt_hash"),
                                                       "retrieved_sources_hash": accepted.get("retrieved_sources_hash"),
                                                       "verified_sources": accepted.get("verified_sources")}
                    or not accepted.get("review_key") or "provider_research" not in values):
                from .faults import StateConflict
                raise StateConflict("Research replacement acceptance lost its exact atomic transition")
            proof = checkpoint_query_db(db, "SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?",
                                        (rid, accepted["review_key"]), wire_index=0).fetchone()
            proof = json.loads(proof[0]) if proof else {}
            proposal = registered["request"]["proposal"]
            published = values["provider_research"]
            if (proof.get("owned_candidate") != proposal or not proof.get("review", {}).get("approved")
                    or digest(proof) != accepted.get("review_receipt_hash")
                    or proof.get("basis", {}).get("observations", {}).get("retrieved_sources") != accepted.get("retrieved_sources_hash")
                    or published.get("verified_sources", []) != accepted.get("verified_sources")
                    or {k: v for k, v in published.items() if k != "verified_sources"} != proposal):
                from .faults import StateConflict
                raise StateConflict("Research replacement needs its original owned independent review receipt")

    def checkpoints(self, rid, values, *, usage=None, event=None, publication=None):
        """Publish related phases, round counters and evidence references atomically."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if publication is not None:
                owned = publication(db, values)
                if any(key in values and values[key] != value for key, value in owned.items()):
                    raise AA2Error("Owning checkpoint publication cannot replace its producer updates")
                values = {**values, **owned}
            from .candidate_delivery_refusal import authorization_transaction_guard
            authorization_transaction_guard(self, db, rid, values)
            from .candidate_environment_failure import publish_recovery_owner, recovery_transaction_guard
            failed_owner = recovery_transaction_guard(self, db, rid, values)
            from .candidate_environment_repair import validate_terminal_publication
            validate_terminal_publication(self, db, rid, values)
            if usage:
                provider, attempt, body = usage
                db.execute("INSERT OR IGNORE INTO usage VALUES(?,?,?,?,?)",
                           (digest([provider, attempt, "invocation"]), rid, provider, attempt, json.dumps(body)))
            self._research_publication_guard(db, rid, values)
            for key, data in values.items():
                if key.startswith("rounds/"):
                    existing = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                    if existing:
                        data = {**data, "round": max(data.get("round", 0), json.loads(existing[0]).get("round", 0))}
                self._put(db, rid, key, data)
                self._event(db, rid, "checkpoint.saved", {"key": key})
            publish_recovery_owner(self, db, rid, failed_owner, values)
            if event is not None:
                kind, data = event
                self._event(db, rid, kind, data)

    def register_research_replacement(self, request):
        """Archive the unaccepted proposal and register a different exact source operation."""
        from .faults import StateConflict
        from .research_acquisition import WAIT
        from .research_replacement import CURRENT, HISTORY, VERSION, snapshot
        rid, identity = request["run_id"], digest(request)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _, records, basis = snapshot(db, rid)
            if basis != request["basis"]:
                raise StateConflict("Research replacement state changed before atomic registration")
            prior = records.get(CURRENT) or {}
            episode = records[request["episode_key"]]
            record = {"version": VERSION, "request": request, "request_hash": identity,
                      "phase": "pending_review", "replacement_count": prior.get("replacement_count", 0) + 1,
                      "original_attempt_hashes": [digest(row) for row in episode["attempts"]],
                      "original_fault_hash": digest(records.get("recovery/current-fault", {}))}
            self._put(db, rid, HISTORY + identity,
                      {"request": request, "original_candidate": records["candidate/provider_research"],
                       "registration": record, "previous_registration": records.get(CURRENT), "original_episode": episode,
                       "original_fault": records.get("recovery/current-fault"), "original_wait": records.get(WAIT),
                       "original_questions": [dict(row) for row in db.execute(
                           "SELECT * FROM questions WHERE run_id=? ORDER BY id", (rid,))]})
            self._put(db, rid, "candidate/provider_research", {"document": request["proposal"]})
            self._put(db, rid, CURRENT, record)
            self._event(db, rid, "research.sources_replaced", {"request_hash": identity,
                        "source_count": len(request["proposal"]["sources"])})

    def consume_research_prerequisite(self, rid, wait_key, hard_key, receipt_key, expected, question_id):
        """Consume the exact research-source answer and wait in one transaction."""
        from .faults import StateConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            def get(key, default=None):
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                return json.loads(row[0]) if row else default
            stamp = expected["dispatch"]
            body = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])
            candidate = (get("candidate/provider_research") or {}).get("document")
            identity = digest([expected["reason_code"], expected["phase"], expected["requirement"]])
            counter = "prerequisite/" + identity
            key = counter + "/" + str(expected["attempt"])
            question = db.execute("SELECT * FROM questions WHERE id=? AND run_id=?", (question_id, rid)).fetchone()
            valid_answer = False
            if question:
                interaction = json.loads(question["interaction"])
                valid_answer = any(option["key"] == question["answer"] and option["value"] == "retry"
                                   for option in interaction.get("options", []))
            if (expected.get("kind") != "source_wait" or get(wait_key) != expected or get(hard_key) is not None
                    or stamp.get("run_id") != rid or body.get("replans", 0) != stamp["generation"]
                    or {name: digest(get(name)) for name in ("capture", "clarify")} != stamp["binding"]
                    or candidate is None or digest(candidate) != stamp["candidate_hash"]
                    or digest(candidate.get("sources", [])) != stamp["sources_hash"]
                    or get(counter, 0) != expected["attempt"] or identity != expected["identity"]
                    or not question or question["superseded"] or question["key"] != key
                    or question["artifact_hash"] != identity or not valid_answer):
                raise StateConflict("Research prerequisite source, state or actual answer changed")
            self._put(db, rid, counter, expected["attempt"] + 1)
            self._put(db, rid, wait_key, None)
            self._put(db, rid, receipt_key, {"dispatch": stamp, "acquisition_id": expected["acquisition_id"],
                                           "question_id": question_id, "identity": identity})
            self._event(db, rid, "research.prerequisite_consumed",
                        {"wait_id": expected["id"], "question_id": question_id,
                         "candidate_hash": stamp["candidate_hash"]})

    def authorize_output_limit(self, request):
        """Supersede exactly one unanswered gate and add separate one-use authority."""
        from .output_limit_recovery import KEY, latest_failure, raw_hash
        rid = request["run_id"]
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute('SELECT 1 FROM checkpoint_records WHERE run_id=? AND key=?', (rid, KEY)).fetchone():
                raise AA2Error("Output-limit authority already exists; it cannot be replenished")
            run = db.execute("SELECT status,stage FROM runs WHERE id=?", (rid,)).fetchone()
            if not run or tuple(run) != ("PAUSED", "implement"):
                raise AA2Error("Stop the original controller normally before authorizing its correction")
            if latest_failure(db, request) != {key: request[key] for key in ("started_seq", "started_sha256", "started_at")}:
                raise AA2Error("Original provider attempt changed before authorization")
            resource = db.execute("SELECT data FROM resources WHERE id=? AND run_id=?",
                                  (request["resource_id"], rid)).fetchone()
            finished = db.execute("SELECT data FROM events WHERE seq=? AND run_id=?", (request["finished_seq"], rid)).fetchone()
            if (not resource or raw_hash(resource[0]) != request["resource_data_sha256"]
                    or not finished or raw_hash(finished[0]) != request["finished_sha256"]):
                raise AA2Error("Original native resource or terminal event changed before authorization")
            for key, expected in request["guards"].items():
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                if (raw_hash(row[0]) if row else None) != expected:
                    raise AA2Error("Correction checkpoint changed before authorization")
            question = db.execute("SELECT id,key,artifact_hash,answer,superseded FROM questions WHERE id=? AND run_id=?",
                                  (request["question_id"], rid)).fetchone()
            if not question or dict(question) != request["question"] or question["answer"] is not None or question["superseded"]:
                raise AA2Error("Correction question changed before authorization")
            pending = db.execute("SELECT id FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0", (rid,)).fetchall()
            if [row[0] for row in pending] != [request["question_id"]]:
                raise AA2Error("Another unanswered question requires its own decision")
            from .output_limit_runtime import budget_for_request
            state = {"state": "active", "request": request, "calls": {}, "authorized_at": now(),
                     "limits": budget_for_request(request), "runtime_binding": {"state": "unbound"},
                     "runtime_quotes": {}}
            self._put(db, rid, KEY, state)
            db.execute("UPDATE questions SET superseded=1 WHERE id=? AND run_id=? AND answer IS NULL AND superseded=0",
                       (request["question_id"], rid))
            self._event(db, rid, "output_limit.authorized", {"request_hash": digest(request),
                "question": request["question_id"], "failed_attempt": request["failed_attempt"],
                "authorization_reference": request["authorization_reference"], "correction_calls_max": 1,
                "material_probe_authorization_reference": request.get("material_probe_authorization_reference"),
                "limits": state["limits"], "runtime_state": "unbound"})

    def handoff_output_limit(self, request, source_history):
        """Archive, then release only the old execution boundary in one CAS transaction.

        The normal engine records the next failure observation and action permit.
        This operation does not dispatch, accept a candidate or change any counter.
        """
        from .config import ConfigStore
        from .output_limit_recovery import (
            HANDOFF_HISTORY,
            HANDOFF_KEY,
            HANDOFF_VERSION,
            KEY,
            _handoff_pending,
            _handoff_processes,
            code_identity,
            raw_hash,
        )
        from .workspace import tree_hash
        rid, request_hash = request["run_id"], digest(request)
        archive_key = HANDOFF_HISTORY + request_hash
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute('SELECT 1 FROM checkpoint_records WHERE run_id=? AND key IN (?,?)', (rid, HANDOFF_KEY, archive_key)).fetchone():
                raise AA2Error("A normal recovery handoff already exists; read its original receipt")
            run = db.execute("SELECT status,stage,data FROM runs WHERE id=?", (rid,)).fetchone()
            if (not run or {"status": run[0], "stage": run[1], "data_sha256": raw_hash(run[2])} != request["run"]
                    or run[0] != "PAUSED" or request["version"] != HANDOFF_VERSION
                    or not request["authorization_reference"].strip()
                    or code_identity() != request["code_identity"]
                    or digest(ConfigStore(self.root.parent).load().model_dump(mode="json")) != request["config_hash"]):
                raise AA2Error("Handoff run, configuration or code changed before publication")
            archived = {}
            for key, expected in request["guards"].items():
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                if (raw_hash(row[0]) if row else None) != expected:
                    raise AA2Error("Handoff checkpoint changed before publication: " + key)
                if row:
                    archived[key] = json.loads(row[0])
            incident = archived.get(KEY, {})
            if (incident.get("state") != "stopped" or digest(incident.get("request")) != request["incident_request_hash"]
                    or digest(self._submitted_answers(db, rid)) != request["answers_hash"]
                    or db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0", (rid,)).fetchone()
                    or _handoff_pending(self, rid, db) != request["accounted_pending"]
                    or _handoff_processes(self) != request["process_records"]
                    or tree_hash(Path(request["workspace"])) != request["source_hash"]
                    or source_history.get("source_hash") != request["source_hash"]
                    or not source_history.get("artifact")):
                raise AA2Error("Handoff evidence, answers or candidate changed before publication")
            archive = {"version": HANDOFF_VERSION, "request_hash": request_hash,
                       "checkpoints": archived, "source_history": source_history,
                       "meaning": "Retained rejected candidate and historical observations; no acceptance or new execution authority."}
            self._put(db, rid, archive_key, archive)
            receipt = {"version": HANDOFF_VERSION, "mode": "normal_recovery", "request": request,
                       "request_hash": request_hash, "archive_key": archive_key,
                       "archive_sha256": raw_hash(json.dumps(archive, ensure_ascii=True)), "authorized_at": now()}
            self._put(db, rid, HANDOFF_KEY, receipt)
            self._event(db, rid, "output_limit.handed_off", {"request_hash": request_hash,
                "archive": archive_key, "authorization_reference": request["authorization_reference"],
                "execution_policy": "normal_recovery", "fixed_call_limits": False})

    def update_output_limit(self, rid, request_hash, updates):
        from .output_limit_recovery import KEY
        if not set(updates) <= {"state", "stop_reason", "prepared_patch", "applied_source", "commit"}:
            raise AA2Error("Unsupported output-limit transition fields")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, KEY), wire_index=0).fetchone()
            state = json.loads(row[0]) if row else None
            if not state or digest(state["request"]) != request_hash:
                raise AA2Error("Output-limit request identity changed")
            if state["state"] != "active" and any(state.get(key) != value for key, value in updates.items()):
                raise AA2Error("A closed output-limit incident cannot be reopened")
            for key in {"prepared_patch", "applied_source", "commit"} & updates.keys():
                if state.get(key) not in {None, updates[key]}:
                    raise AA2Error("Output-limit candidate identity changed")
            state.update(updates)
            self._put(db, rid, KEY, state)
            self._event(db, rid, "output_limit.updated", {"request_hash": request_hash, **updates})

    def _output_limit_row(self, db, rid, request_hash):
        from .config import ConfigStore
        from .output_limit_recovery import KEY, code_identity, raw_hash
        from .output_limit_runtime import budget_for_request
        row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, KEY), wire_index=0).fetchone()
        state = json.loads(row[0]) if row else None
        if (not state or digest(state["request"]) != request_hash or state["state"] != "active"
                or state.get("limits") != budget_for_request(state["request"])
                or any(role not in state["limits"] or not state["limits"][role] for role in state["calls"])):
            raise AA2Error("Output-limit authority or fixed role limits changed")
        request = state["request"]
        if (request["code_identity"] != code_identity()
                or request["config_hash"] != digest(ConfigStore(self.root.parent).load().model_dump(mode="json"))):
            raise AA2Error("Incident code or configuration changed")
        fixed = {request["infra_key"], "plan", "plan_revision/current", "recovery/active",
                 "replanning/pending", "control/cancel"}
        for name in fixed:
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, name), wire_index=0).fetchone()
            if (raw_hash(row[0]) if row else None) != request["guards"][name]:
                raise AA2Error("Original incident authority or budget changed")
        rounds = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, 'rounds/' + request['origin_id']), wire_index=0).fetchone()
        question = db.execute("SELECT answer,superseded,artifact_hash FROM questions WHERE id=? AND run_id=?",
                              (request["question_id"], rid)).fetchone()
        if (not rounds or json.loads(rounds[0]).get("round") != request["round"] or not question
                or tuple(question) != (None, 1, request["question"]["artifact_hash"])):
            raise AA2Error("Original incident round or question changed")
        if db.execute("SELECT id FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0 LIMIT 1", (rid,)).fetchone():
            raise AA2Error("Another unanswered incident gate has priority")
        return state

    def quote_output_limit_runtime(self, rid, request_hash, quote, quote_sha256):
        from .output_limit_recovery import KEY
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._output_limit_row(db, rid, request_hash)
            if (quote["request_hash"] != request_hash or quote["run_id"] != rid
                    or quote["budget_hash"] != digest(state["limits"])
                    or quote["claims_hash"] != digest(state["calls"])
                    or quote["nonce"] in state["runtime_quotes"]):
                raise AA2Error("Runtime quote or call occupancy changed")
            state["runtime_quotes"][quote["nonce"]] = {"quote": quote, "sha256": quote_sha256,
                                                        "consumed": False, "revoked": False}
            state["runtime_binding"] = {"state": "unbound", "nonce": quote["nonce"]}
            self._put(db, rid, KEY, state)
            self._event(db, rid, "output_limit.runtime_quoted", {"nonce": quote["nonce"], "sha256": quote_sha256})

    def bind_output_limit_runtime(self, rid, request_hash, nonce, quote_sha256, message_sha256, controller):
        from .output_limit_recovery import KEY
        from .output_limit_runtime import controller_identity
        if controller_identity(self.root) != controller:
            raise AA2Error("Runtime activation must be consumed by the live lock owner")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._output_limit_row(db, rid, request_hash)
            entry = state["runtime_quotes"].get(nonce)
            if (not entry or entry["revoked"] or entry["consumed"] or entry["sha256"] != quote_sha256
                    or state["runtime_binding"] != {"state": "unbound", "nonce": nonce}
                    or entry["quote"]["controller"] != controller
                    or entry["quote"]["claims_hash"] != digest(state["calls"])):
                raise AA2Error("Runtime activation quote is stale or consumed")
            request = state["request"]
            question = db.execute("SELECT answer,superseded,artifact_hash FROM questions WHERE id=? AND run_id=?",
                                  (request["question_id"], rid)).fetchone()
            if not question or tuple(question) != (None, 1, request["question"]["artifact_hash"]):
                raise AA2Error("Original incident question changed after authorization")
            entry.update(consumed=True, message_sha256=message_sha256)
            state["runtime_binding"] = {"state": "bound", "nonce": nonce, "runtime": entry["quote"]["runtime"]}
            self._put(db, rid, KEY, state)
            self._event(db, rid, "output_limit.runtime_bound", {"nonce": nonce, "quote_sha256": quote_sha256,
                                                              "message_sha256": message_sha256})

    def revoke_output_limit_quote(self, rid, request_hash, nonce):
        from .output_limit_recovery import KEY
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, KEY), wire_index=0).fetchone()
            state = json.loads(row[0]) if row else None
            if not state or digest(state["request"]) != request_hash:
                raise AA2Error("Runtime revocation request changed")
            entry = state.get("runtime_quotes", {}).get(nonce)
            if entry and not entry["consumed"]:
                entry["revoked"] = True
                self._put(db, rid, KEY, state)
                self._event(db, rid, "output_limit.runtime_quote_revoked", {"nonce": nonce})

    def claim_output_limit_call(self, rid, request_hash, role, operation, attempt, input_identity, launch,
                                challenge=None):
        from .output_limit_recovery import KEY
        from .output_limit_runtime import BUSINESS_ROLES, PROBE_ROLES, controller_identity
        owner = controller_identity(self.root)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._output_limit_row(db, rid, request_hash)
            bound = state.get("runtime_binding", {})
            if (role not in state["limits"] or state["limits"][role] != 1 or role in state["calls"]
                    or bound.get("state") != "bound" or bound["runtime"]["controller"] != owner
                    or launch.get("controller") != owner or launch.get("runtime_nonce") != bound["nonce"]
                    or launch.get("runtime_hash") != digest(bound["runtime"])
                    or launch.get("role") != role or launch.get("operation") != operation
                    or launch.get("execution_input") != input_identity):
                raise AA2Error("Output-limit invocation is occupied, unbound or changed")
            group = "implement" if role in {"correction", "material_probe_implement"} else "review"
            profile = bound["runtime"]["profiles"][group]
            if launch.get("profile") != profile:
                raise AA2Error("Actual launch profile changed")
            if role in PROBE_ROLES:
                expected = "material-probe/" + profile["capability_key"]
                if (not challenge or challenge["capability_key"] != profile["capability_key"]
                        or challenge["parent_role"] not in ({"correction"} if group == "implement"
                                                            else {"protected_review", "implementation_review"})):
                    raise AA2Error("Material probe is not bound to its fixed parent/key")
                if challenge["parent_role"] in state["calls"]:
                    raise AA2Error("Material probe parent is already occupied")
                if group == "review":
                    correction = state["calls"].get("correction", {})
                    task_row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, state['request']['operation']), wire_index=0).fetchone()
                    task = json.loads(task_row[0]) if task_row else {}
                    expected_phase = "implementing" if challenge["parent_role"] == "protected_review" else "tested"
                    if (correction.get("state") != "completed" or task.get("phase") != expected_phase
                            or digest(task.get("implementation")) != correction.get("result_hash")):
                        raise AA2Error("Review probe has no eligible existing acceptance parent")
            else:
                expected = state["request"]["operation"] + {
                    "correction": "", "protected_review": "/test-change-review", "implementation_review": "/review"}[role]
                if challenge is not None:
                    raise AA2Error("Business call cannot replace material proof")
            if operation != expected:
                raise AA2Error("Output-limit invocation operation changed")
            if role == "correction" and (launch.get("logical_input") != state["request"]["logical_input"]
                    or launch.get("schema_hash") != state["request"]["schema_hash"]
                    or launch.get("source_hash") != state["request"]["source_hash"]):
                raise AA2Error("Original corrective business input changed before claim")
            if (role in BUSINESS_ROLES and role != "correction"
                    and state["calls"].get("correction", {}).get("state") != "completed"):
                raise AA2Error("Acceptance cannot precede a complete correction response")
            if role in {"protected_review", "implementation_review"}:
                task_row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, state['request']['operation']), wire_index=0).fetchone()
                task = json.loads(task_row[0]) if task_row else {}
                expected_source = state["request"]["source_hash"] if role == "protected_review" else state.get("applied_source")
                if (task.get("phase") != ("implementing" if role == "protected_review" else "tested")
                        or digest(task.get("implementation")) != state["calls"]["correction"]["result_hash"]
                        or not expected_source or launch["source_hash"] != expected_source):
                    raise AA2Error("Acceptance candidate/source changed before claim")
            state["calls"][role] = {"state": "claimed", "operation": operation, "attempt": attempt,
                "input_identity": input_identity, "claimed_at": now(), "launch": launch,
                **({"challenge": challenge, "capability_key": profile["capability_key"]} if role in PROBE_ROLES else {})}
            self._put(db, rid, KEY, state)
            self._event(db, rid, "output_limit.call_claimed", {"request_hash": request_hash,
                "role": role, "operation": operation, "attempt": attempt, "input_identity": input_identity})

    def complete_output_limit_call(self, rid, request_hash, role, attempt, result_hash):
        from .output_limit_recovery import KEY
        from .output_limit_runtime import PROBE_ROLES
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._output_limit_row(db, rid, request_hash)
            claim = state["calls"].get(role)
            if (not claim or claim["attempt"] != attempt
                    or claim.get("result_hash") not in {None, result_hash}):
                raise AA2Error("Output-limit result does not belong to its occupied call")
            if role in PROBE_ROLES:
                if claim["state"] != "proof_confirmed":
                    claim.update(state="native_result", result_hash=result_hash)
            else:
                claim.update(state="completed", result_hash=result_hash)
            self._put(db, rid, KEY, state)
            self._event(db, rid, "output_limit.call_completed", {"request_hash": request_hash,
                "role": role, "attempt": attempt, "result_hash": result_hash, "state": claim["state"]})

    def confirm_output_limit_probe(self, rid, request_hash, role, attempt, proof, expected):
        from .output_limit_recovery import KEY, raw_hash
        from .output_limit_runtime import PROBE_ROLES, verify_historical_launch
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._output_limit_row(db, rid, request_hash)
            claim = state["calls"].get(role)
            if (role not in PROBE_ROLES or not claim or claim["attempt"] != attempt
                    or claim["state"] != "native_result"
                    or proof != {"status": "observed_read", "challenge_identity": claim["challenge"]["expected_identity"]}):
                raise AA2Error("Probe proof does not match its occupied native result")
            verify_historical_launch(state, role, claim)
            key = "material-capability/" + claim["capability_key"]
            keys = {key, "invocation/" + claim["operation"], "provider-result/" + claim["operation"]}
            if set(expected) != keys:
                raise AA2Error("Probe proof publication needs exact receipt CAS")
            for name, fingerprint in expected.items():
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, name), wire_index=0).fetchone()
                if (raw_hash(row[0]) if row else None) != fingerprint:
                    raise AA2Error("Probe result/capability changed before proof publication")
                if name != key and (not row or fingerprint is None):
                    raise AA2Error("Probe native result receipt is missing")
            invocation = json.loads(checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, 'invocation/' + claim['operation']), wire_index=0).fetchone()[0])
            result = json.loads(checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, 'provider-result/' + claim['operation']), wire_index=0).fetchone()[0])
            if (invocation.get("attempt") != attempt or result.get("attempt") != attempt
                    or not invocation.get("artifact") or invocation["artifact"] != result.get("artifact")
                    or digest(invocation.get("result")) != claim["result_hash"]
                    or invocation.get("incident_launch") != claim["launch"]):
                raise AA2Error("Probe committed result differs from its occupied claim")
            capability = {**proof, "capability": claim["capability_key"], "scope": "text read; not task correctness",
                          "incident_request": request_hash, "role": role, "attempt": attempt}
            claim.update(state="proof_confirmed", proof=proof, capability_record=capability)
            self._put(db, rid, key, capability)
            self._put(db, rid, KEY, state)
            self._event(db, rid, "output_limit.material_proof_confirmed", {"role": role, "attempt": attempt,
                "capability_key": claim["capability_key"], "challenge_identity": proof["challenge_identity"]})

    def restore_output_limit_proposal(self, rid, request_hash, expected, proposal):
        from .output_limit_recovery import KEY, raw_hash
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, KEY), wire_index=0).fetchone()
            record = json.loads(row[0]) if row else None
            if not record or record["state"] != "active" or digest(record["request"]) != request_hash:
                raise AA2Error("Output-limit proposal authority changed")
            request, claim = record["request"], record["calls"].get("correction", {})
            operation = request["operation"]
            if (set(expected) != {operation, "invocation/" + operation, "provider-result/" + operation}
                    or claim.get("state") != "completed" or claim.get("operation") != operation
                    or claim.get("input_identity") != claim.get("launch", {}).get("execution_input")
                    or claim.get("result_hash") != digest(proposal)):
                raise AA2Error("Output-limit proposal receipt changed")
            values = {}
            for key, fingerprint in expected.items():
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                if not row or raw_hash(row[0]) != fingerprint:
                    raise AA2Error("Output-limit proposal publication lost its compare-and-set")
                values[key] = json.loads(row[0])
            task = values[operation]
            if (task.get("phase") != "implementing" or task.get("implementation") or task.get("patch") is not None
                    or task.get("commit") or task.get("workspace") != request["workspace"]
                    or task.get("source_hash") != request["source_hash"]
                    or values["invocation/" + operation].get("result") != proposal):
                raise AA2Error("Output-limit pending task changed before proposal publication")
            self._put(db, rid, operation, {**task, "implementation": proposal})
            self._event(db, rid, "output_limit.proposal_restored", {"request_hash": request_hash,
                "operation": operation, "attempt": claim["attempt"], "result_hash": claim["result_hash"],
                "task_before_sha256": expected[operation]})

    def get(self, rid, key, default=None):
        with self.connect() as db:
            row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
            return json.loads(row[0]) if row else default

    @staticmethod
    def _decision_questions(db, rid, keys):
        if not keys:
            return []
        slots = ",".join("?" for _ in keys)
        return [dict(row) for row in db.execute(
            f"SELECT id,key,artifact_hash,answer FROM questions WHERE run_id=? AND superseded=0 AND key IN ({slots}) ORDER BY id",
            (rid, *keys))]

    def decision_questions(self, rid, keys):
        with self.connect() as db:
            return self._decision_questions(db, rid, keys)

    def decision_requests(self, rid, state_identity=None):
        """Find original decision snapshots for the same guarded controller state."""
        with self.connect() as db:
            rows = [(row["key"], json.loads(row["data"])) for row in checkpoint_query_db(db, "SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=? AND key LIKE 'decisions/requests/%' ORDER BY rowid DESC", (rid,), wire_index=1)]
        return [(key, value) for key, value in rows
                if state_identity is None or value.get("request", {}).get("state_identity") == state_identity]

    def decision_question_keys(self, rid, prefix):
        with self.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT key FROM questions WHERE run_id=? AND superseded=0 "
                "AND (key=? OR substr(key,1,?)=?) ORDER BY key",
                (rid, prefix, len(prefix) + 1, prefix + "/"))]

    def apply_decision(self, rid, receipt, request, result, actor, guards, updates, questions, question_keys,
                       *, result_key=None, answers=None, supersede_keys=None, publication=None):
        """CAS the state, human answers, grant and audit receipt in one transaction."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            from .candidate_environment_failure import publish_recovery_owner, recovery_transaction_guard
            failed_owner = recovery_transaction_guard(self, db, rid, updates)
            if db.execute('SELECT 1 FROM checkpoint_records WHERE run_id=? AND key=?', (rid, receipt)).fetchone():
                return True
            status = db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0]
            if status not in {"RUNNING", "WAITING_USER"}:
                return False
            for key, expected in guards.items():
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                if (json.loads(row[0]) if row else None) != expected:
                    return False
            current = self._decision_questions(db, rid, question_keys)
            if current != questions or actor != "human" and any(q["answer"] is not None for q in current):
                return False
            from .candidate_delivery_refusal import authorization_transaction_guard
            authorization_transaction_guard(self, db, rid, updates)
            receipt_value = {"actor": actor, "request": request, "result": result,
                "result_key": result_key, "answers": answers or {}, "applied": True}
            if publication is not None:
                owned = publication(db, updates, receipt, receipt_value)
                if any(key in updates and updates[key] != value for key, value in owned.items()):
                    raise AA2Error("Owning decision publication cannot replace its action updates")
                updates = {**updates, **owned}
            for key, value in updates.items():
                self._put(db, rid, key, value)
            publish_recovery_owner(self, db, rid, failed_owner, updates)
            self._put(db, rid, receipt, receipt_value)
            db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key LIKE 'incident/%' AND answer IS NULL", (rid,))
            if actor != "human" or supersede_keys is not None:
                for key in question_keys if supersede_keys is None else supersede_keys:
                    db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=? AND answer IS NULL", (rid, key))
            self._event(db, rid, "decision.applied", {"actor": actor, "kind": request["kind"],
                "owner": request["owner"], "action": result["action"], "budget": request.get("budget", {}),
                "reason": result["reason"]})
            return True

    def invalidate(self, rid, keys: list[str]):
        from .candidate_frontend_recovery import RESERVATIONS
        from .faults import StateConflict

        if any(key == RESERVATIONS.rstrip("/") or key.startswith(RESERVATIONS) for key in keys):
            raise StateConflict("Frontend preparation recovery records are immutable")
        if any(key == "prototype-admission" or key.startswith("prototype-admission/") for key in keys):
            raise StateConflict("Prototype admission evidence is immutable")
        if any(key == "recovery/corrected-design-reentry"
               or key.startswith("recovery/corrected-design-reentry/") for key in keys):
            raise StateConflict("Corrected design re-entry evidence is immutable")
        for scope in ("coverage", "research"):
            namespace = scope + "-rereview"
            if any(key == namespace or key.startswith(namespace + "/") for key in keys):
                raise StateConflict(scope.capitalize() + " re-review records are immutable")
        with self.connect() as db:
            if "recovery" in keys:
                db.execute("BEGIN IMMEDIATE")
                if self.checkpoint_keys_db(db, rid, prefix="recovery/corrected-design-reentry/"):
                    raise StateConflict("Corrected design re-entry evidence is immutable")
            for key in keys:
                delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND (key=? OR substr(key,1,?)=?)', (rid, key, len(key) + 1, key + '/'))
            self._event(db, rid, "checkpoints.invalidated", {"keys": keys})

    def prepare_replan(self, rid, stage, reason, *, owner=None, diagnostic=None, repair_review=None):
        """Journal the decision and counters together, before asking or invalidating."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._prepare_replan(db, rid, stage, reason, owner=owner, diagnostic=diagnostic, repair_review=repair_review)

    def _prepare_replan(self, db, rid, stage, reason, *, owner=None, diagnostic=None, repair_review=None):
        rows = {r["key"]: json.loads(r["data"]) for r in checkpoint_query_db(db, "SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=? AND key LIKE 'replanning/%'", (rid,), wire_index=1)}
        if rows.get("replanning/pending"):
            if owner is not None:
                from .faults import StateConflict

                raise StateConflict("A pending replan already owns the architecture return")
            return rows["replanning/pending"]
        observations = {key.removeprefix("replanning/evidence/"): value for key, value in rows.items()
                        if key.startswith("replanning/evidence/")}
        state, decision = assess(rows.get("replanning/progress", {}), observations)
        body = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])
        pending = {"stage": stage, "reason": reason, "decision": decision,
                   "evaluation": state["evaluations"], "generation": body.get("replans", 0), "granted": False}
        if repair_review:
            pending["repair_review"] = repair_review
        if diagnostic:
            pending["display_diagnostic"] = diagnostic
        if owner is not None:
            pending = owner(db, pending)
        for key, data in (("replanning/progress", state), ("replanning/pending", pending)):
            put_wire_db(db, *(rid, key, json.dumps(data, ensure_ascii=True)))
        self._event(db, rid, "replan.assessed", {"stage": stage, **decision})
        return pending

    def complete_replan(self, rid, stages, recovery_refs, *, complete_permit=False, plan_review_completion=None,
                        check_owner=None, preserve=(), record_reset=None):
        """Finish a journalled rollback atomically; crash recovery cannot double count."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = checkpoint_query_db(db, "SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key='replanning/pending'", (rid,), wire_index=0).fetchone()
            if row is None:
                if plan_review_completion is not None or check_owner is not None:
                    from .faults import StateConflict
                    raise StateConflict("Prepared upstream plan reset lost its pending operation")
                return
            pending = json.loads(row[0])
            if check_owner is not None:
                check_owner(db, pending)
            body = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])
            prior_generation = body.get("replans", 0)
            body["replans"] = pending["generation"] + 1
            records = {r["key"]: json.loads(r["data"]) for r in checkpoint_query_db(db, 'SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=?', (rid,), wire_index=1)}
            from .plan_review_recovery import validate_prepared_reset
            validate_prepared_reset(self, db, rid, pending, records, recovery_refs, plan_review_completion)
            request = pending.get("correction_request")
            if request:
                from .stage_responsibilities import validate_correction_request
                validate_correction_request(request, records.get, action=(
                    "plan_patch" if pending["stage"] == "plan" else pending["stage"]))
            if complete_permit:
                # New callers may commit the already started permit's result in
                # this same transaction, eliminating the post-reset crash gap.
                from .faults import StateConflict
                key = pending.get("permit")
                permit = records.get(key, {})
                outcome = {"status": "gate_reset", "stage": pending["stage"]}
                action = "plan_patch" if pending["stage"] == "plan" else pending["stage"]
                if (prior_generation != pending["generation"] or not pending.get("granted")
                        or not request or request.get("permit") != key
                        or permit.get("phase") not in {"started", "completed"}
                        or permit.get("action", {}).get("action") != action
                        or permit.get("source_hash") != pending.get("correction_source", {}).get("hash")
                        or permit.get("plan_hash") != digest(records.get("plan"))
                        or permit.get("outcome") not in ({}, outcome)
                        or permit.get("phase") == "completed" and permit.get("outcome_hash") != digest(outcome)):
                    raise StateConflict("Gate reset cannot complete an unrelated or unstarted permit")
                self._put(db, rid, key, {**permit, "phase": "completed", "outcome": outcome,
                                         "outcome_hash": digest(outcome)})
                cycle_key = "recovery/cycles/" + permit["cycle_id"]
                cycle = records.get(cycle_key)
                if (not cycle or key not in cycle.get("permits", []) or cycle.get("owner") != permit.get("owner")
                        or cycle.get("id") != permit.get("cycle_id")
                        or cycle.get("failure_id") != permit.get("action", {}).get("failure_id")):
                    raise StateConflict("Gate reset lost its original authorization cycle")
                self._put(db, rid, cycle_key, {**cycle, "phase": "completed", "outcomes": outcome})
            removed = {key: value for key, value in records.items() if any(
                key == prefix + stage or key.startswith(prefix + stage + "/")
                for stage in stages for prefix in ("", "candidate/", "invocation/", "provider-result/"))}
            history_key = f"recovery/gate-history/{pending['generation']}"
            history = {"version": 1, "pending": pending, "checkpoints": removed, "recovery_refs": recovery_refs}
            self._put(db, rid, history_key, history)
            if record_reset is not None:
                record_reset(db, history_key, history)
            from .contract_reentry import begin
            records["authority/submitted-answers"] = self._submitted_answers(db, rid)
            for name, value in begin(records, rid, pending, history_key, history).items():
                self._put(db, rid, name, value)
            if "plan" in removed:
                revision = records.get("plan_revision/current", {}).get("revision", 1)
                self._put(db, rid, f"plan_revision/history/{revision}", {
                    "plan": removed["plan"], "tasks": {k: v for k, v in records.items() if k.startswith(("develop/", "task_state/"))}})
                self._put(db, rid, "plan_revision/current", {"version": 1, "revision": revision + 1})
            if preserve:
                from .faults import StateConflict
                if check_owner is None or not set(preserve) <= removed.keys():
                    raise StateConflict("Gate reset lost its owner's exact preserved evidence")
                for key in removed.keys() - set(preserve):
                    delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key))
            else:
                for stage in stages:
                    for prefix in ("candidate/", "invocation/", "provider-result/"):
                        delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND (key=? OR substr(key,1,?)=?)', (rid, prefix + stage, len(prefix + stage) + 1, prefix + stage + '/'))
                    delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND (key=? OR substr(key,1,?)=?)', (rid, stage, len(stage) + 1, stage + '/'))
            feedback = {"stage": pending["stage"], "reason": pending["reason"], "recovery_refs": recovery_refs}
            if request:
                feedback.update(correction_request=request, preserved_specification=records.get("clarify"),
                                preserved_plan=records.get("plan"))
            repair = records.get("repair/method/" + (pending.get("permit") or ""))
            if repair:
                feedback["repair_assessment"] = repair
            if pending.get("verification_recheck"):
                feedback["verification_recheck"] = pending["verification_recheck"]
            put_wire_db(db, *(rid, 'replan_feedback', json.dumps(feedback, ensure_ascii=True)))
            db.execute("UPDATE runs SET status='RUNNING',stage=?,updated=?,data=? WHERE id=?",
                       (pending["stage"], now(), json.dumps(body), rid))
            delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key='replanning/pending'", (rid,))
            prototype_failure = pending.get("prototype_failure", {})
            self._event(db, rid, "replan.completed", {"stage": pending["stage"], "replans": body["replans"],
                "recovery_refs": recovery_refs, "granted": pending["granted"],
                **({"diagnostic": pending["display_diagnostic"]} if pending.get("display_diagnostic") else {}),
                **({"scenario_declaration": prototype_failure["detail"]} if prototype_failure.get("kind") == "declaration" else {})})

    def ensure_contract_reentry(self, rid):
        """Conservative migration of an open pre-protocol rebuild, under one snapshot."""
        from .contract_reentry import ACTIVE, legacy_baseline, state
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            def get(key, default=None):
                return checkpoint_get_db(db, rid, key, default)

            # Validate an open chain before considering the ordinary-plan fast
            # path. Unrelated frozen requests are never reentry inputs.
            if get(ACTIVE):
                state(get)
                return
            if get("plan") is not None or not get("replan_feedback"):
                return
            rows = {row[0]: json.loads(row[1]) for row in checkpoint_query_db(db, 'SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=?', (rid,), wire_index=1)}
            data = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])
            rows["authority/submitted-answers"] = self._submitted_answers(db, rid)
            updates = legacy_baseline(rows, rid, data.get("replans", 0))
            for key, value in updates.items():
                self._put(db, rid, key, value)
            if updates:
                self._event(db, rid, "contract.baseline_migrated", {"binding": updates[ACTIVE]})

    def publish_candidate_stage(self, rid, owner, pending, candidate, sources, updates, *, publication=None):
        """Publish a journaled stage under its exact pending/source/answer CAS."""
        from .faults import StateConflict
        from .review_authority import source_identity, validate_review
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if publication is not None:
                owned = publication(db, updates)
                if any(key in updates and updates[key] != value for key, value in owned.items()):
                    raise AA2Error("Stage continuation cannot replace its normal producer updates")
                updates = {**updates, **owned}
            def get(key):
                if key == "authority/submitted-answers":
                    return self._submitted_answers(db, rid)
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?',
                                          (rid, key), wire_index=0).fetchone()
                return json.loads(row[0]) if row else None
            pending_key = "prototype/pending" if owner == "prototype" else "candidate/" + owner
            candidate_key = "workspace-candidate/" + candidate["ref"]["id"]
            private_intake = owner == "clarify" and candidate.get("status") == "COMMITTED"
            if (get(pending_key) != pending or get(candidate_key) != candidate
                    or source_identity(get) != sources or not private_intake and (
                        candidate.get("status") != "INTEGRATED"
                        or candidate.get("handoff_receipt", {}).get("status") != "completed")):
                raise StateConflict("Stage candidate, handoff, authority or submitted answers changed before publication")
            from .candidate_workspace import CandidateRef, CandidateWorkspace
            seal = CandidateWorkspace(self, None).verify_seal(CandidateRef.model_validate(candidate["ref"]), candidate["ref"]["seal"])
            if not private_intake:
                from .workspace import WorkspaceManager
                intent = candidate["handoff_receipt"]
                WorkspaceManager.verify_stage_checkout(Path(intent["target"]), intent, seal)
            if private_intake:
                from .workspace import git, tree_hash
                integration = Path(pending["integration"])
                if (tree_hash(integration) != pending["baseline_hash"]
                        or git(integration, "rev-parse", "HEAD") != pending["base"]):
                    raise StateConflict("Clarification source changed at publication; preserve both versions")
            accepted = updates.get("authority/accepted/" + owner, {})
            review = get(accepted.get("review_key", "")) or {}
            if owner == "prototype":
                from .approvals import PrototypeApprovals, prototype_identity
                from .prototype_research import require_binding
                from .prototype_review import validate_review as validate_prototype
                approval = updates.get("prototype_approval", {})
                review = get("authority/prototype-reviews/" + digest(pending.get("review"))) or {}
                human = approval.get("human", {})
                question = db.execute("SELECT * FROM questions WHERE id=?", (human.get("question_id"),)).fetchone()
                binding = prototype_identity(Path(candidate["ref"]["source"]), updates[owner].get("browser_actions", []))
                if (digest(get("provider_research")) != pending["research"]
                        or digest(get("ui_design/brief")) != pending["brief"]
                        or review.get("source_identity") != sources or review.get("review") != pending.get("review")
                        or not question or not PrototypeApprovals._approved(question) or question["key"] != "prototype-approval"
                        or question["run_id"] != human.get("run_id") or question["answer"] != human.get("answer")
                        or question["artifact_hash"] != human.get("artifact_hash")
                        or human.get("decision") != "approve" or approval.get("review") != pending.get("review")
                        or any(approval.get(k) != binding[k] for k in ("hash", "identity", "actions_hash"))
                        or human.get("content_hash") != binding["hash"] or human.get("actions_hash") != binding["actions_hash"]
                        or approval.get("visuals") != pending.get("visuals")
                        or approval.get("actions_hash") != digest(updates[owner].get("browser_actions", []))
                        or {k: v for k, v in updates[owner].items() if k != "verified_sources"} != pending["document"]):
                    raise StateConflict("Prototype publication lost its exact review, consent or upstream source")
                from .ui_comparison import REFERENCE
                reference = pending.get("ui_reference")
                if reference is not None and (updates.get(REFERENCE) != reference
                        or reference["prototype_identity"] != binding["identity"]):
                    raise StateConflict("Prototype UI scenarios lost their approval binding")
                require_binding(get, review["source"])
                validate_prototype(review["review"], review["basis"], review["source"])
                if review["review"].get("approved") is not True:
                    raise StateConflict("A rejected prototype review cannot publish")
            elif (accepted.get("artifact_hash") != digest(updates.get(owner))
                    or accepted.get("review_hash") != review.get("review_hash")
                    or review.get("basis", {}).get("source_identity") != sources
                    or review.get("review", {}).get("approved") is not True):
                raise StateConflict("Stage publication lost its exact independent authority review")
            if owner != "prototype":
                validate_review(review["review"], review["basis"])
            from .clause_migration import require_review_schedule
            require_review_schedule(get, owner, review["basis"])
            self._research_publication_guard(db, rid, updates)
            if owner == "provider_research":
                from .research_acquisition import PREFIX
                for key, value in updates.items():
                    if key.startswith(PREFIX):
                        previous = get(key)
                        completed = value.get("completed", {})
                        if (not previous or value != {**previous, "completed": completed}
                                or completed.get("candidate_hash") != digest(pending["document"])
                                or completed.get("review_key") != accepted.get("review_key")):
                            raise StateConflict("Research acquisition changed before its candidate acceptance")
            if owner == "plan":
                from .check_production import activation_updates
                from .config import ConfigStore
                from .evidence_admission import admission_context, validate_admission_review
                from .models import EvidencePlanReview
                admission = pending.get("admission", {})
                context = admission.get("context")
                if (not context or get("evidence_admission/initial") != admission
                        or admission.get("candidate_hash") != digest(updates[owner])
                        or admission.get("review_hash") != digest(review["review"])
                        or admission.get("authority") != review["basis"]
                        or admission.get("binding") != digest({k: v for k, v in admission.items() if k != "binding"})
                        or any(updates.get(k) != v for k, v in activation_updates(admission).items())):
                    raise StateConflict("Candidate plan admission lost its exact activation receipt")
                current = admission_context(get, shared_browsers=ConfigStore(self.root.parent).load().shared_cache.enabled)
                if any(context.get(k) != v for k, v in current.items()):
                    raise StateConflict("Candidate plan admission sources changed before publication")
                validate_admission_review(parse_plan(updates[owner]), EvidencePlanReview.model_validate(review["review"]),
                                          {**context, "controller_review_basis": review["basis"]})
            for key, value in updates.items():
                self._put(db, rid, key, value)
            self._event(db, rid, "candidate.stage_published", {"owner": owner,
                "candidate": candidate["ref"]["id"], "commit": candidate["commit"], "seal": candidate["ref"]["seal"]})

    def accept_contract(self, rid, owner, document, review, updates, *, publication=None):
        """Keep acceptance, effective source head and plan admission atomic."""
        from .contract_reentry import ACTIVE, acceptance_updates
        from .faults import StateConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = {row[0]: json.loads(row[1]) for row in checkpoint_query_db(db, 'SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=?', (rid,), wire_index=1)}
            rows["authority/submitted-answers"] = self._submitted_answers(db, rid)
            review_key = "authority/reviews/" + digest(review)
            active = rows.get(ACTIVE)
            if document.get("output_protocol") == "workspace-files-v1":
                from .candidate_workspace import CandidateRef, CandidateWorkspace
                pending = rows.get("candidate/" + owner, {})
                candidate = rows.get("workspace-candidate/" + pending.get("candidate", {}).get("id", ""), {})
                if (pending.get("metadata") != document or candidate.get("ref") != pending.get("candidate")
                        or candidate.get("status") not in {"COMMITTED", "INTEGRATED"}):
                    raise StateConflict("Rebuilt contract lost its exact committed source candidate")
                CandidateWorkspace(self, None).verify_seal(CandidateRef.model_validate(candidate["ref"]), candidate["ref"]["seal"])
            receipt_key = "authority/accepted/" + owner
            expected_receipt = {"version": 1, "artifact_hash": digest(document),
                "review_hash": digest(review), "review_key": review_key}
            if updates.get(receipt_key) != expected_receipt:
                raise StateConflict("Contract acceptance receipt does not bind this document and review")
            same = (rows.get(receipt_key) == expected_receipt and rows.get(owner) == document
                and (rows.get(review_key) or {}).get("review") == review)
            head = rows.get(active.get("head", ""), {}) if active else {}
            if same and (not active or head.get("review_key") == review_key and head.get("document") == document):
                return  # Exact committed no-op; never append twice or reopen a closed chain.
            if not active:
                raise StateConflict("Contract rebuild was already closed by a different acceptance")
            from .clause_migration import require_review_schedule
            require_review_schedule(rows.get, owner, rows[review_key]["basis"])
            new, action = acceptance_updates(rows.get, owner, document, review_key,
                rows["authority/submitted-answers"])
            if updates.get(owner) != document or not updates.get(receipt_key):
                raise StateConflict("Contract acceptance must publish its exact reviewed document")
            if owner == "plan" and active:
                from .config import ConfigStore
                from .evidence_admission import admission_context, validate_admission_review
                from .models import EvidencePlanReview
                proof = rows[review_key]
                record = rows.get("evidence_admission/initial", {})
                context = record.get("context")
                if (not context or record.get("candidate_hash") != digest(document)
                        or record.get("review_hash") != digest(review) or record.get("authority") != proof["basis"]
                        or record.get("binding") != digest({k: v for k, v in record.items() if k != "binding"})):
                    raise StateConflict("Rebuilt plan lost its exact independent admission receipt")
                from .check_production import activation_updates
                if any(updates.get(key) != value for key, value in activation_updates(record).items()):
                    raise StateConflict("Rebuilt plan cannot activate another candidate's admission")
                current = admission_context(rows.get,
                    shared_browsers=ConfigStore(self.root.parent).load().shared_cache.enabled)
                if any(context.get(key) != value for key, value in current.items()):
                    raise StateConflict("Rebuilt plan admission inputs changed before acceptance")
                context = {**context, "controller_review_basis": proof["basis"]}
                validate_admission_review(parse_plan(document),
                    EvidencePlanReview.model_validate(review), context)
            updates = {**updates, **new}
            if publication is not None:
                owned = publication(db, updates)
                if any(key in updates and updates[key] != value for key, value in owned.items()):
                    raise StateConflict("Contract continuation cannot replace its normal acceptance updates")
                updates.update(owned)
            for key, value in updates.items():
                self._put(db, rid, key, value)
            if action == "close":
                delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?', (rid, ACTIVE))
            self._event(db, rid, "contract.accepted", {"owner": owner, "document_hash": digest(document),
                "rebuild": bool(active), "rebuild_closed": action == "close"})

    def recover_verification_replan(self, rid, pending, task_key, previous, updated, recovery_key, record):
        """Replace obsolete checker feedback atomically, retaining budgets and history."""
        self.recover_task_replan(rid, pending, task_key, previous, updated, recovery_key, record, "verification.recovered")

    def _task_replan_inputs(self, db, rid, pending, task_key, previous, guards, authority_sources, questions,
                            additional_question_keys=()):
        from .faults import StateConflict
        from .review_authority import source_identity
        def get(key):
            return self._submitted_answers(db, rid) if key == "authority/submitted-answers" else checkpoint_get_db(db, rid, key)
        expected = {"replanning/pending": pending, task_key: previous, **(guards or {})}
        if any(get(key) != value for key, value in expected.items()):
            raise StateConflict("Task recovery inputs changed; preserve the original request and observation")
        if authority_sources is not None and source_identity(get) != authority_sources:
            raise StateConflict("Task recovery authority or submitted answers changed before publication")
        question_keys = [f"replan-stalled/{pending['evaluation']}", *additional_question_keys]
        if questions is not None and self._decision_questions(db, rid, question_keys) != questions:
            raise StateConflict("Task recovery question changed before publication; preserve the answer")

    def observe_task_replan(self, rid, pending, task_key, previous, observation, *,
                            guards, authority_sources, questions):
        """Attach failed refreshed evidence without replacing concurrent recovery input."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._task_replan_inputs(db, rid, pending, task_key, previous, guards, authority_sources, questions)
            self._put(db, rid, "replanning/pending", {**pending, "verification_recheck": observation})

    def recover_task_replan(self, rid, pending, task_key, previous, updated, recovery_key, record, event, *,
                            guards=None, authority_sources=None, questions=None, additional_question_keys=()):
        """Reassess an unchanged proposal with repaired evidence, preserving all budgets."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._task_replan_inputs(db, rid, pending, task_key, previous, guards, authority_sources, questions,
                                     additional_question_keys)
            for key, value in ((recovery_key, {**record, "recovered": True}), (task_key, updated)):
                put_wire_db(db, *(rid, key, json.dumps(value, ensure_ascii=True)))
                adopt_logs(db, self.root, value)
            delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key='replanning/pending'", (rid,))
            db.executemany("UPDATE questions SET superseded=1 WHERE run_id=? AND key=?",
                           [(rid, key) for key in (f"replan-stalled/{pending['evaluation']}", *additional_question_keys)])
            self._event(db, rid, event, {"task": task_key, "recovery": recovery_key})

    @staticmethod
    def _resolution_wait_questions(db, rid, keys):
        rows = []
        for key in keys:
            prefix = key + "/history/"
            rows.extend(dict(row) for row in db.execute(
                "SELECT id,key,artifact_hash,answer,superseded FROM questions WHERE run_id=? "
                "AND (key=? OR substr(key,1,?)=?) ORDER BY id", (rid, key, len(prefix), prefix)))
        return rows

    def resolution_wait_questions(self, rid, keys):
        with self.connect() as db:
            return self._resolution_wait_questions(db, rid, keys)

    def _frontend_recovery_attempt(self, db, rid, candidate):
        from .candidate_frontend_recovery import RESERVATIONS, RETRY_SUFFIX, RecoveryAttempt
        from .faults import StateConflict

        def get(key):
            missing = object()
            value = self.checkpoint_get_db(db, rid, key, missing)
            if value is missing:
                return None
            if not isinstance(value, dict) or not value:
                raise StateConflict("Malformed frontend recovery record")
            return value

        key = RESERVATIONS + candidate
        reservation, proof, completed = get(key), get(key + "/proof"), get(key + "/completed")
        prior = None
        if reservation is not None:
            prior = {"plan_sha256": reservation["plan_sha256"],
                     "reservation_wire_sha256": self.checkpoint_wire_sha256_db(db, rid, key)}
        retry_key = key + RETRY_SUFFIX
        retry, retry_proof, retry_completed = get(retry_key), get(retry_key + "/proof"), get(retry_key + "/completed")
        if retry is not None:
            if (prior is None or proof is not None or completed is not None
                    or retry["plan"].get("retry_of") != prior or retry["old_mount"] != reservation["old_mount"]):
                raise StateConflict("Frontend retry lost its exact, unproven predecessor")
            key, reservation, proof, completed = retry_key, retry, retry_proof, retry_completed
        if (retry is None and (retry_proof is not None or retry_completed is not None)
                or reservation is None and proof is not None or proof is None and completed is not None):
            raise StateConflict("Frontend recovery contains incomplete attempt records")
        return RecoveryAttempt(key, reservation, proof, completed, prior)

    def frontend_recovery_attempt(self, rid, candidate):
        with self.connect() as db:
            db.execute("BEGIN")
            return self._frontend_recovery_attempt(db, rid, candidate)

    def _frontend_recovery_snapshot(self, db, rid, *, replay_question=None):
        from .candidate_frontend_recovery import OWNER, QUEUE, WAIT
        from .errors import RecoveryStopped
        from .faults import StateConflict
        from .research_acquisition import WAIT as RESEARCH_WAIT
        from .review_authority import source_identity

        active = db.execute("SELECT id,status,stage FROM runs WHERE status NOT IN ('SUCCEEDED','CANCELLED') "
                            "ORDER BY created DESC LIMIT 2").fetchall()
        if len(active) != 1 or active[0]["id"] != rid or active[0]["status"] not in {"WAITING_USER", "PAUSED"}:
            raise StateConflict("Frontend preparation recovery requires the stopped prerequisite owner")

        def get(key, default=None):
            return self.checkpoint_get_db(db, rid, key, default)

        owner, wait = get(OWNER), get(WAIT)
        if active[0]["status"] == "PAUSED":
            data = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])
            fault = get("recovery/current-fault")
            if (data.get("last_error") != RecoveryStopped.code or not wait or not fault
                    or fault.get("reason_code") != wait.get("reason_code") or fault.get("phase") != wait.get("phase")
                    or fault.get("human_requirement") != wait.get("requirement")):
                raise StateConflict("The pause is not bound to this frontend preparation failure")
        try:
            candidate = owner["candidate"]["id"]
            identity = wait["identity"]
            attempt = get("prerequisite/" + identity, 0)
            if type(attempt) is not int or attempt < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise StateConflict("Frontend preparation recovery lacks its original candidate or wait") from None
        frontend = self._frontend_recovery_attempt(db, rid, candidate)
        questions = [self._question(row) for row in db.execute(
            "SELECT * FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0 ORDER BY id", (rid,))]
        if not questions and replay_question and frontend.completed is not None:
            # A recorded answer permits read-only replay of the completed remedy.
            answered = db.execute("SELECT * FROM questions WHERE run_id=? AND id=? AND answer='y' AND superseded=0",
                                  (rid, replay_question)).fetchone()
            if answered is not None:
                questions = [self._question(answered)]
        if (len(questions) != 1 or questions[0]["key"] != f"prerequisite/{identity}/{attempt}"
                or questions[0]["artifact_hash"] != identity):
            raise StateConflict("Frontend preparation recovery requires the sole exact unanswered prerequisite question")
        return {"run": dict(active[0]), "owner": owner, "wait": wait, "question": questions[0],
                "attempt": attempt, "queue": get(QUEUE), "research_wait": get(RESEARCH_WAIT),
                "recovery": get("recovery/active"),
                "cancel": get("control/cancel"), "candidate": get("workspace-candidate/" + candidate),
                "review_receipt": get("authority/reviews/" + digest(owner.get("review"))),
                "started": get("candidate-environment/" + candidate), "frontend": frontend,
                "authority": source_identity(lambda key: self._submitted_answers(db, rid)
                                             if key == "authority/submitted-answers" else get(key))}

    def frontend_recovery_snapshot(self, rid, *, replay_question=None):
        with self.connect() as db:
            db.execute("BEGIN")
            return self._frontend_recovery_snapshot(db, rid, replay_question=replay_question)

    def _claim_frontend_recovery(self, rid, snapshot, plan, expected_sha256, old_mount, mount):
        """Durably occupy the launch before any staging or command can begin."""
        from .candidate_frontend_recovery import RETRY_SUFFIX, _retry_predecessor, _state_sha256
        from .faults import StateConflict

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._frontend_recovery_snapshot(db, rid)
            if (current != snapshot or plan["run"] != rid or plan["question"] != current["question"]["id"]
                    or plan["candidate"] != current["owner"]["candidate"]["id"]
                    or plan["state_sha256"] != _state_sha256(current) or digest(plan) != expected_sha256
                    or old_mount not in current["candidate"]["runtime_mounts"] or mount == old_mount
                    or mount != {**old_mount, "backing": mount["backing"]}):
                raise StateConflict("Frontend preparation recovery approval or inputs changed before reservation")
            attempt = current["frontend"]
            key = attempt.key
            retry = plan.get("retry_of")
            if retry is not None:
                if (retry != _retry_predecessor(self.root, current, retry["plan_sha256"])
                        or old_mount != attempt.reservation["old_mount"]):
                    raise StateConflict("Frontend retry lost its exact predecessor before reservation")
                key += RETRY_SUFFIX
            elif attempt.reservation is not None:
                raise StateConflict("Frontend preparation already has a durable recovery reservation")
            record = {"version": 2, "status": "started", "plan_sha256": expected_sha256, "plan": plan,
                      "old_mount": old_mount, "mount": mount}
            self._put(db, rid, key, record, frontend_recovery=True)
            self._event(db, rid, "environment.frontend_recovery_reserved",
                        {"reservation": key, "plan_sha256": expected_sha256, "question": plan["question"]})
            return self._frontend_recovery_attempt(db, rid, plan["candidate"])

    def _save_frontend_recovery_proof(self, rid, snapshot, proof):
        from .faults import StateConflict

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._frontend_recovery_snapshot(db, rid)
            attempt = current["frontend"]
            if (current != snapshot or attempt.reservation is None or attempt.proof is not None
                    or proof["reservation_sha256"] != digest(attempt.reservation)):
                raise StateConflict("Frontend recovery proof lost its exact active reservation")
            self._put(db, rid, attempt.key + "/proof", proof, frontend_recovery=True)

    def _publish_frontend_recovery(self, rid, snapshot, proof):
        """Select the independently proven runtime and record completion together."""
        from .faults import StateConflict

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._frontend_recovery_snapshot(db, rid)
            attempt = current["frontend"]
            reservation = attempt.reservation
            candidate = snapshot["owner"]["candidate"]["id"]
            if (current != snapshot or reservation is None or reservation.get("status") != "started"
                    or attempt.proof != proof
                    or proof["reservation_sha256"] != digest(reservation)
                    or attempt.completed is not None):
                raise StateConflict("Frontend recovery publication lost its exact active wait or durable proof")
            record = current["candidate"]
            mounts = record["runtime_mounts"]
            if mounts.count(reservation["old_mount"]) != 1 or reservation["mount"] in mounts:
                raise StateConflict("Frontend recovery no longer owns the original selected runtime")
            selected = [reservation["mount"] if row == reservation["old_mount"] else row for row in mounts]
            completion = {"version": 1, "status": "completed", "proof_sha256": digest(proof), "receipt": proof["receipt"]}
            self._put(db, rid, "workspace-candidate/" + candidate, {**record, "runtime_mounts": selected})
            self._put(db, rid, attempt.key + "/completed", completion, frontend_recovery=True)
            self._event(db, rid, "environment.frontend_recovery_completed",
                        {"reservation": attempt.key, "proof_sha256": completion["proof_sha256"], "question": reservation["plan"]["question"]})
        return completion

    def admit_resolution_diagnosis(self, rid, receipt, record, guards, updates, question_keys, questions):
        """CAS one original external wait into diagnosis; never answer a question."""
        from .faults import StateConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            status = db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0]
            if status not in {"RUNNING", "WAITING_USER"}:
                raise StateConflict("Resolution admission requires the normal running controller")
            for key, expected in guards.items():
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                if (json.loads(row[0]) if row else None) != expected:
                    raise StateConflict("Resolution admission inputs changed; preserve the original wait")
            current = self._resolution_wait_questions(db, rid, question_keys)
            if current != questions or any(q["answer"] is not None for q in current):
                raise StateConflict("Resolution admission cannot replace a concurrent human answer")
            if source := record.get("candidate_source"):
                from .candidate_environment_failure import require_diagnosis_source
                from .candidate_workspace import CandidateWorkspace
                from .review_authority import source_identity
                def get(name):
                    return (self._submitted_answers(db, rid) if name == "authority/submitted-answers"
                            else self.checkpoint_get_db(db, rid, name))
                origins = {key: value for key, value in self.checkpoint_rows_db(db, rid, prefix="rounds/")}
                actual = {"origins": get("task_origins") or {}, "budgets": {
                    key.removeprefix("rounds/"): value for key, value in origins.items() if key != "rounds/delivery"}}
                if (source["candidate"]["run"] != rid or source_identity(get) != source["authority_sources"]
                        or actual != source["origin_state"]):
                    raise StateConflict("Failed source authority, submitted answers or budgets changed before diagnosis admission")
                require_diagnosis_source(CandidateWorkspace(self, None), source)
            from .candidate_generator_handoff import admission_updates
            terminal = admission_updates(self, db, rid, record, updates)
            if set(terminal) & set(updates):
                raise StateConflict('Generator admission cannot replace an unrelated terminal record')
            updates = {**updates, **terminal}
            for key, value in updates.items():
                self._put(db, rid, key, value)
            self._put(db, rid, receipt, record)
            for key in question_keys:
                db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=? AND answer IS NULL",
                           (rid, key))
            self._event(db, rid, "environment.diagnosis_admitted", {
                "receipt": receipt, "observation": record["observation"],
                "failure": record["failure"]["id"], "initial_action": "diagnose",
                "questions": [q["id"] for q in questions]})

    def refresh_design_questions(self, rid, previous, updated, keys, questions, history_key, record):
        """Publish a reconciled design proposal without losing concurrent human answers."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = checkpoint_query_db(db, "SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key='candidate/design'", (rid,), wire_index=0).fetchone()
            current = self._decision_questions(db, rid, keys)
            fingerprint = digest(previous["document"])
            if (not row or json.loads(row[0]) != previous or current != questions
                    or any(q["answer"] is not None and q["artifact_hash"] == fingerprint for q in current)):
                from .faults import StateConflict
                raise StateConflict("Design questions changed during evidence refresh; preserve the proposal and human answers")
            self._put(db, rid, history_key, record)
            self._put(db, rid, "candidate/design", updated)
            for key in keys:
                db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=? AND artifact_hash=? AND answer IS NULL",
                           (rid, key, fingerprint))
            self._event(db, rid, "design.questions_refreshed", {"history": history_key})

    def refresh_clarify_questions(self, rid, original, refreshed, guards, consent, answers,
                                  operation, history_key, record):
        """CAS a retained-evidence refresh; a concurrent real answer keeps its meaning."""
        from .faults import StateConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            def get(key):
                row = checkpoint_query_db(db, 'SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key), wire_index=0).fetchone()
                return json.loads(row[0]) if row else None
            previous = original["invocation"]
            fingerprint = digest(previous["result"])
            questions = [q for q in self._decision_questions(db, rid, original["keys"])
                         if q["artifact_hash"] == fingerprint]
            if any(q["answer"] is not None and q["artifact_hash"] == fingerprint for q in questions):
                return False
            current_run = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])
            candidate_outcome = record.get("version") == 2
            refreshed_key = ("candidate/clarify-reentry-outcome/" + digest(operation)
                             if candidate_outcome else "invocation/" + operation)
            if (current_run.get("replans", 0) != record["replans"]
                    or get("invocation/clarify") != previous
                    or get(original["presentation_key"]) != original["presentation"]
                    or not refreshed or get(refreshed_key) != refreshed
                    or questions != original["questions"]
                    or self._submitted_answers(db, rid) != answers
                    or any(get(key) != expected for key, expected in guards.items())):
                raise StateConflict("Clarification refresh inputs changed; preserve the proposal and questions")
            if candidate_outcome:
                from .candidate_workspace import CandidateRef, CandidateWorkspace
                pending = get("candidate/clarify") or {}
                author = get(refreshed.get("authoring_key", ""))
                if (refreshed.get("kind") != "candidate_outcome" or refreshed.get("output_protocol") != "workspace-files-v1"
                        or pending.get("metadata") != refreshed.get("result") or pending.get("candidate") != refreshed.get("candidate")
                        or not author or digest(author) != refreshed.get("authoring_hash") or author.get("status") != "sealed"
                        or pending.get("spec", {}).get("operation") != operation
                        or refreshed.get("identity") != digest([operation, pending["candidate"], pending["metadata"]])):
                    raise StateConflict("Clarification refresh lost its exact author and sealed candidate outcome")
                ref = CandidateRef.model_validate(refreshed["candidate"])
                CandidateWorkspace(self, None).verify_seal(ref, ref.seal)
            for qid, expected in consent.items():
                row = db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
                if row is None or self._question(row) != expected:
                    raise StateConflict("Retained prototype consent changed during clarification refresh")
            existing = get(history_key)
            if existing is not None and existing != record:
                raise StateConflict("Clarification refresh receipt changed")
            self._put(db, rid, history_key, record)
            if not candidate_outcome:
                self._put(db, rid, "invocation/clarify", {**refreshed, "recovered_from": operation})
            for key in original["keys"]:
                db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=? AND artifact_hash=? AND answer IS NULL",
                           (rid, key, fingerprint))
            self._event(db, rid, "clarify.questions_refreshed", {"history": history_key,
                "operation": operation, "questions": [q["id"] for q in questions]})
        return True

    @staticmethod
    def _question(row):
        values = dict(row)
        return {**values, "interaction": json.loads(values.get("interaction", "{}")), "superseded": values.get("superseded", 0)}

    def question(self, qid):
        with self.connect() as db:
            row = db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
            return self._question(row) if row else None

    def request(self, rid, key, prompt, artifact_hash="", interaction=None) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if key == "prototype-approval" and (interaction or {}).get("prototype_version"):
                # A delayed answer must not operate on a different menu. An
                # answered earlier version can have exactly the same content hash.
                old = db.execute("SELECT * FROM questions WHERE run_id=? AND key=? AND artifact_hash=?",
                                 (rid, key, artifact_hash)).fetchone()
                if old and json.loads(old["interaction"]) != interaction:
                    from .approvals import PrototypeApprovals
                    previous_target = json.loads(old["interaction"]).get("candidate")
                    if old["answer"] is None or previous_target and not PrototypeApprovals._approved(old):
                        db.execute("UPDATE questions SET key=key||'/history/'||id,superseded=1 WHERE id=?", (old["id"],))
            qid = identifier("question")
            db.execute("INSERT OR IGNORE INTO questions(id,run_id,key,prompt,artifact_hash,answer,created,interaction) VALUES(?,?,?,?,?,NULL,?,?)",
                       (qid, rid, key, prompt, artifact_hash, now(), json.dumps(interaction or {})))
            # Refresh preview URLs after restart without losing question history.
            db.execute("UPDATE questions SET prompt=?,interaction=?,superseded=0 WHERE run_id=? AND key=? AND artifact_hash=? AND answer IS NULL",
                       (prompt, json.dumps(interaction or {}), rid, key, artifact_hash))
            db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=? AND artifact_hash!=? AND answer IS NULL",
                       (rid, key, artifact_hash))
            row = db.execute("SELECT * FROM questions WHERE run_id=? AND key=? AND artifact_hash=?",
                             (rid, key, artifact_hash)).fetchone()
            return self._question(row)

    def retire_unanswered_db(self, db, rid, expected):
        """Retire only the exact obsolete question in the caller's publication transaction."""
        from .faults import StateConflict
        rows = db.execute("SELECT * FROM questions WHERE run_id=? AND key=? AND superseded=0",
                          (rid, expected["key"])).fetchall()
        if not rows:  # The handoff can commit before the prompt is created.
            return
        value = self._question(rows[0])
        if (len(rows) != 1 or value["answer"] is not None
                or any(value[k] != expected[k] for k in ("key", "artifact_hash", "prompt", "interaction"))):
            raise StateConflict("待处理问题与需求修订停点不一致。")
        db.execute("UPDATE questions SET superseded=1 WHERE id=? AND answer IS NULL", (value["id"],))
        self._event(db, rid, "question.superseded", {"key": value["key"], "question_id": value["id"]})

    def supersede_questions(self, rid, key, *, include_answered=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=? AND answer IS NULL", (rid, key))
            if include_answered:
                db.execute("UPDATE questions SET superseded=1,key=key||'/history/'||id WHERE run_id=? AND key=? AND answer IS NOT NULL", (rid, key))
            self._event(db, rid, "question.superseded", {"key": key})

    def pending(self, rid):
        with self.connect() as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(questions)")}
            restriction = " AND superseded=0" if "superseded" in columns else ""
            return [self._question(r) for r in db.execute(
                "SELECT * FROM questions WHERE run_id=? AND answer IS NULL" + restriction + " ORDER BY created", (rid,))]

    @staticmethod
    def _submitted_answers(db, rid):
        """External requirements answers, never automatic decisions or approvals.

        Question prose is context, not a statement made by its respondent. Keep
        the original answer and binding; do not infer that a human wrote it.
        """
        import re
        rows = db.execute("SELECT * FROM questions WHERE run_id=? AND answer IS NOT NULL "
                          "AND superseded=0 ORDER BY created,id", (rid,))
        answers = []
        for row in rows:
            if not re.fullmatch(r"(?:(?:clarify/[^/]+|prototype-clarification|provider_research|design)/[0-9]+|prototype-feedback|prototype-requirements/question_[a-f0-9]+)", row["key"]):
                continue
            item = {k: row[k] for k in ("id", "key", "prompt", "answer", "artifact_hash")}
            item["raw_answer"] = row["answer"]
            item["interaction"] = interaction = json.loads(row["interaction"])
            if interaction.get("kind") == "choice":
                choices = [o for o in interaction["options"] if o["key"] == row["answer"]]
                if len(choices) != 1:
                    raise AA2Error("Submitted requirement answer lost its exact selected option")
                item["selected_option"] = selected = choices[0]
                item["answer"] = selected["label"] + ("\n" + selected["value"] if selected["value"] != selected["label"] else "")
            answers.append(item)
        return answers

    def submitted_answers(self, rid):
        with self.connect() as db:
            return self._submitted_answers(db, rid)

    def authority_get(self, rid, key):
        if key == "authority/submitted-answers":
            return self.submitted_answers(rid)
        return self.get(rid, key)

    def answer(self, qid, answer, artifact_hash: str | None = None, *, weixin_receipt=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
            if not row or row["answer"] is not None or row["superseded"]:
                raise AA2Error("问题不存在或已经处理")
            if weixin_receipt is not None:
                run = db.execute("SELECT status FROM runs WHERE id=?", (row["run_id"],)).fetchone()
                if (run["status"] not in {"RUNNING", "WAITING_USER"} or weixin_receipt["run"] != row["run_id"]
                        or weixin_receipt["question"] != qid or weixin_receipt["answer_hash"] != digest(answer)
                        or weixin_receipt["binding"] != question_binding(self._question(row))):
                    raise AA2Error("该问题已变化，请重新核对")
                receipt_key = "weixin/answer/" + weixin_receipt["event"]
                if self.checkpoint_get_db(db, row["run_id"], receipt_key) is not None:
                    raise AA2Error("微信回复已处理")
                self._put(db, row["run_id"], receipt_key, weixin_receipt)
            if artifact_hash is not None and row["artifact_hash"] != artifact_hash:
                raise AA2Error("审批版本不匹配")
            if row["key"] == "prototype-approval" and artifact_hash != row["artifact_hash"]:
                raise AA2Error("原型审核必须指定当前审批版本")
            answer = validate_answer(answer, json.loads(row["interaction"]))
            if row["key"].startswith("prerequisite/"):
                from .candidate_frontend_recovery import OWNER
                owner = self.checkpoint_get_db(db, row["run_id"], OWNER, {}) or {}
                candidate = (owner.get("candidate") or {}).get("id")
                if candidate:
                    attempt = self._frontend_recovery_attempt(db, row["run_id"], candidate)
                    reservation = attempt.reservation or {}
                    if (reservation.get("plan", {}).get("question") == qid
                            and reservation.get("status") == "started"
                            and attempt.completed is None):
                        raise AA2Error("The original frontend prerequisite is waiting for a verified recovery completion")
            db.execute("UPDATE questions SET answer=? WHERE id=?", (answer, qid))
            self._event(db, row["run_id"], "question.answered", {"question_id": qid})

    def add_usage(self, rid, provider, attempt, event_id, usage):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO usage VALUES(?,?,?,?,?)",
                       (digest([provider, attempt, event_id]), rid, provider, attempt, json.dumps(usage)))

    def usage_summary(self, rid):
        result = {k: 0 for k in ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens", "total_tokens")}
        result["complete"] = True
        with self.connect() as db:
            for row in db.execute("SELECT data FROM usage WHERE run_id=?", (rid,)):
                usage = json.loads(row[0])
                for key in result:
                    if key == "complete":
                        result[key] = result[key] and usage.get(key, False)
                    else:
                        result[key] += usage.get(key, 0)
            recorded = {r[0] for r in db.execute("SELECT DISTINCT attempt FROM usage WHERE run_id=?", (rid,))}
            started = {json.loads(r[0]).get("attempt") for r in db.execute(
                "SELECT data FROM events WHERE run_id=? AND kind='agent.started'", (rid,))}
            if started - recorded:
                result["complete"] = False
        return result

    def has_event(self, rid, kind):
        """Read an event marker without materializing historical event bodies."""
        with self.connect() as db:
            return db.execute("SELECT 1 FROM events WHERE run_id=? AND kind=? LIMIT 1", (rid, kind)).fetchone() is not None

    def events(self, rid=None, after=0):
        with self.connect() as db:
            sql, params = "SELECT * FROM events WHERE seq>?", [after]
            if rid:
                sql += " AND run_id=?"
                params.append(rid)
            return [{**dict(r), "data": json.loads(r["data"])} for r in db.execute(sql + " ORDER BY seq", params)]

    def successful(self):
        with self.connect() as db:
            return [self._run(r) for r in db.execute("SELECT * FROM runs WHERE status='SUCCEEDED' ORDER BY created DESC")]

    def complete_delivery(self, rid, receipt):
        """Receipt, current runtime ownership and success are one durable transaction."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            finished = db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()
            if finished and finished[0] == "SUCCEEDED":
                prior = checkpoint_query_db(db, "SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key='delivery/receipt'", (rid,), wire_index=0).fetchone()
                if not prior or json.loads(prior[0]) != receipt:
                    raise AA2Error("Completed delivery cannot be replaced by a different receipt")
                return
            row = db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()
            body = json.loads(row[0])
            body.update(outcome=receipt["outcome"], branch=receipt["target"],
                        delivery_commit=receipt["candidate"], verified_source_hash=receipt["source_hash"],
                        cleanup_pending=True, delivery_phase="complete")
            put_wire_db(db, *(rid, 'delivery/receipt', json.dumps(receipt)), replace=True)
            db.execute("INSERT OR REPLACE INTO meta VALUES('current_delivery',?)", (rid,))
            db.execute("DELETE FROM delivery_pins")
            db.executemany("INSERT INTO delivery_pins VALUES(?,?)", [(p, rid) for p in receipt["runtime"]["resources"]])
            db.execute("UPDATE runs SET status='SUCCEEDED',stage='deliver',updated=?,data=? WHERE id=?",
                       (now(), json.dumps(body), rid))
            self._event(db, rid, "delivery.completed", {"target": receipt["target"], "commit": receipt["candidate"]})

    def task_origin_state(self, rid):
        """Read the registry and consumed task budgets from one database snapshot."""
        with self.connect() as db:
            rows = {row["key"]: json.loads(row["data"]) for row in checkpoint_query_db(db, "SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=? AND (key='task_origins' OR key LIKE 'rounds/%')", (rid,), wire_index=1)}
        # Delivery repair has a separate budget, unrelated to task lineage.
        return {"origins": rows.get("task_origins", {}),
                "budgets": {key.removeprefix("rounds/"): value for key, value in rows.items()
                            if key.startswith("rounds/") and key != "rounds/delivery"}}

    def recovery_budgets(self, rid):
        with self.connect() as db:
            return {row["key"]: json.loads(row["data"]) for row in checkpoint_query_db(db, "SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=? AND (key LIKE 'recovery/budgets/%' OR key LIKE 'rounds/%' OR key LIKE 'budget_grants/%' OR key LIKE 'automation/%' OR key LIKE 'decisions/applied/%' OR key LIKE 'recovery/diagnosis_grants/%' OR key LIKE 'recovery/cycles/%' OR key LIKE 'recovery/permits/%')", (rid,), wire_index=1)}

    def status_recovery_summary(self, rid):
        """Read current counters and count audit records without opening their bodies."""
        with self.connect() as db:
            rows = checkpoint_query_db(db, """
                SELECT key, slot_order AS data FROM checkpoint_records
                WHERE run_id=? AND (
                    key GLOB 'rounds/*' OR key GLOB 'recovery/budgets/*'
                    OR key GLOB 'automation/progress/*' OR key GLOB 'automation/engineering/*'
                    OR key='automation/final-round')
                """, (rid,), wire_index=1)
            counters = {row["key"]: json.loads(row["data"]) for row in rows}
            counts = db.execute("""
                SELECT count(CASE WHEN key GLOB 'decisions/applied/*' THEN 1 END) AS applied_decisions,
                       count(CASE WHEN key GLOB 'recovery/permits/*' THEN 1 END) AS permits,
                       count(CASE WHEN key GLOB 'recovery/cycles/*' THEN 1 END) AS cycles
                FROM checkpoint_records WHERE run_id=?
                """, (rid,)).fetchone()
        return counters, dict(counts)

    _STATUS_HISTORY = """(
        key='issues' OR key IN ('delivery/journal', 'delivery/receipt')
        OR key GLOB 'recovery/observations/*' OR key GLOB 'decisions/applied/*'
        OR key GLOB 'recovery/permits/*' OR key GLOB 'recovery/cycles/*'
        OR key GLOB 'recovery/diagnosis_grants/*' OR key GLOB 'budget_grants/*'
        OR key GLOB 'automation/*' OR key GLOB 'recovery/budgets/*' OR key GLOB 'rounds/*'
    )"""

    def status_history(self, rid, *, after, limit):
        with self.connect() as db:
            rows = [dict(row) for row in db.execute(f"""
                SELECT key, raw_bytes FROM checkpoint_records
                WHERE run_id=? AND key>? AND {self._STATUS_HISTORY}
                ORDER BY key LIMIT ?
                """, (rid, after, limit + 1))]
        return {"records": rows[:limit], "next_after": rows[limit - 1]["key"] if len(rows) > limit else None}

    def write_status_history_record(self, rid, key, output):
        with self.connect() as db:
            reader = checkpoint_reader(db)
            row = db.execute(f"""
                SELECT slot_order, parse_status FROM checkpoint_records
                WHERE run_id=? AND key=? AND {self._STATUS_HISTORY}
                """, (rid, key)).fetchone()
            if row is None:
                raise AA2Error("找不到指定的状态详情记录")
            if row["parse_status"] not in {"valid", "duplicate_inline"}:
                raise AA2Error("指定的状态详情记录无法作为 UTF-8 JSON 输出")
            # Verify the complete record before publishing bytes from the same read snapshot.
            for _ in reader.iter_wire(row[0]):
                pass
            for block in reader.iter_wire(row[0]):
                output.write(block)
            output.write(b"\n")

    def recovery_history(self, rid, owner):
        """Bound the decision context without discarding durable attempts or outcomes."""
        with self.connect() as db:
            rows = [json.loads(row[0]) for row in checkpoint_query_db(db, "SELECT slot_order AS data FROM checkpoint_records WHERE run_id=? AND key LIKE 'recovery/permits/%' ORDER BY rowid", (rid,), wire_index=0)]
        rows = [row for row in rows if row.get("owner") == owner]
        counts = {}
        for row in rows:
            action = row["action"]["action"]
            counts[action] = counts.get(action, 0) + 1
        return {"total_actions": len(rows), "by_action": counts, "recent": rows[-16:],
                "older_actions": max(0, len(rows) - 16)}

    def delivery_evidence(self, rid):
        result = {}
        with self.connect() as db:
            for row in checkpoint_query_db(db, 'SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=?', (rid,), wire_index=1):
                key, value = row["key"], json.loads(row["data"])
                if key.startswith("develop/task/"):
                    result[key] = {k: value[k] for k in ("commit", "checks", "review", "source_hash") if k in value}
                elif key in {"capture", "clarify", "provider_research", "prototype", "prototype_approval", "design", "design/review-receipt", "plan", "issues",
                             "readme", "coverage_checks", "verify/identity", "verify/checks", "verify/review", "verify/visuals",
                             "verify/candidate"} or key.startswith(
                                 ("rounds/", "budget_grants/", "plan_revision/", "task_state/", "recovery/", "migration/", "automation/", "decisions/")):
                    result[key] = value
            result["approvals"] = [dict(r) for r in db.execute("SELECT key,artifact_hash,answer FROM questions WHERE run_id=? AND answer IS NOT NULL", (rid,))]
        return result
