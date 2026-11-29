# Sealed clarification coverage re-review

A coverage review that exhausted its ordinary structured-response correction may be
eligible for one fresh, read-only review of the original request. Eligibility requires
two controller-observed `incomplete_or_duplicate_coverage` rejections and confirmed
cleanup. Use the operator attestation to describe the separately observed failures
before the intended reads and the launcher fix that was verified. The attestation
stays in the controller audit. The old transport observations establish the outer
result and terminal state. Proof of an inner command or file read requires a separate
observation.

```text
aa2 plan-coverage-rereview --project <project> --run <run> --reason "<operator attestation>"
aa2 authorize-coverage-rereview --project <project> --run <run> --reason "<same attestation>" --expected-sha256 <plan digest>
aa2 resume --project <project> --run <run>
```

The quote derives the candidate and operation from the current paused clarification.
It reconstructs the prepared controller request before checking either historical
transport. The original request and its one correction have different wire identities.
The correction is reconstructed with the first rejection's feedback. Authorization
recomputes the quote under the controller and configuration locks, then commits an
immutable authorization and audit event together. The slot is unique per run and
logical operation. An identical authorization returns its receipt.

The quote binds the candidate seal and lifecycle, source and public Git snapshots,
integration baseline, current authority, strict schema, frozen presentation, admitted
artifact identities and modes, public provider selection, controller source build, and
retained check evidence. A competing owner, unresolved question or refusal, unconfirmed
process, changed sealed inputs or stale quote blocks the action. Historical attempt
scratch may already be reclaimed. The controller compares the new prompt, schema and
artifact projection by role and content, while the actual launch still verifies its
current files and mount policy.

## Resume and intake

| Durable state | Normal resume |
| --- | --- |
| Authorized and unspent | Revalidates the quote. The controller records the spent receipt before entering the child invocation. |
| Spent without complete publication | Pauses. A missing process, failed preparation, failed dispatch or cleanup cannot renew the slot. |
| Child publication committed | Revalidates the ordinary result, attempt, cleanup, artifact, delivered inputs and spent controller identity. Replays the child in persisted-only mode. |
| Child normalized | Revalidates the same receipts and the exact logical alias. Continues from the genuine verdict, including after the candidate has stored it. |
| Third response invalid | Retains the rejection details and available failure reference. Pauses with the spent receipt and original exhaustion intact. |

The ordinary provider transport and read-only business mounts handle the child
`coverage-review/<generation-1>/operator-rereview/1`. The logical invocation is
linked to it during guarded normalization. Both historical operations retain their
absence of physical results. Their rejection records, infrastructure claims, cleanup
and completed permit are preserved. The child gets no additional provider retry,
decision or material probe.

A negative verdict records ordinary review feedback or publishes the bound source
dispute and its ordinary replan journal. Resume pauses at that disposition before
starting another author or provider call. An approval must still satisfy authority
validation, the existing verification obligation where applicable, `retain_gate`,
candidate acceptance and normal intake publication. Resume pauses at the intake
disposition. A later ordinary resume can continue from the accepted clarification
when the workflow calls for further implementation.

Where intake requires checks, the controller accepts only the already completed
batch for the exact candidate, seal, execution gate, commands, mounts, environment
and ordinary verification operation. The current observation validator rechecks
each result and requires a passing observation. If that proof is absent or invalid,
the genuine review remains in the invocation and candidate records and intake pauses
before environment preparation, checks or acceptance. The separate all-satisfied
verification and no-change certification path remains paused at its own boundary.
Its distinct source, environment and verification operation require their own
controller-owned proof. Existing passes keep their original bindings, and a
clarification or coverage-review receipt cannot certify delivery.

## Implementation differences from the Astra proposal

- The original proposal-recovery state at the base commit may be unversioned.
  Admission uses its retained shape, both observations, the counter, exact request key
  and terminal permit and cycle. Only the new authorization and receipts add a version.
- The ordinary router validates authority before publishing. The two historical
  invalid body artifacts are optional. Admission uses the original proposal
  observations and the managed failure artifacts. The third invalid response retains
  the available failure or unaccepted-response reference.
- The original frozen presentation is reused directly by the child. The current
  managed launch verifies comparable delivered bytes. No historical scratch files,
  native account logs, or new native read probes are needed.
- The generic completed-batch reuse path can dispatch checks on a cache miss.
  The explicit recovery uses its binding and the ordinary intake observation
  validator in a read-only path. The disposition pause also prevents one successful
  review from starting downstream work during the same recovery resume.

## Offline validation

The synthetic fixtures use a disposable Git-backed project, the real CLI resume
and controller entry points, and an inert local executable that emits native-shaped
Codex output. They exercise the ordinary launch reservation, decoder, publication,
normalization and intake gate. The tests fail on environment preparation, project
checks, interactive retries and legacy provider fallback. The seven retained check
records are synthetic and remain at their original test bindings.

The repository pytest preflight could not run under the restricted offline shell
because the WSL host disk probe could not find PowerShell. The focused runs use
pytest's built-in temporary paths with `--noconftest`, a fresh synthetic home per
process, an isolated network namespace, and only the asyncio plugin. The supplied
project Conda Python imported AA2 from this checkout.

```bash
offline_pytest() {
    trial="$(mktemp -d /tmp/aa2-offline-coverage.XXXXXXXX)"
    mkdir "$trial/home"
    aa_python="$(command -v python)"
    unshare --user --map-current-user --net -- env -i \
        HOME="$trial/home" PATH="${aa_python%/*}:/usr/bin:/bin" LC_ALL=C.UTF-8 COLUMNS=120 \
        PYTHONPATH="$PWD/src:$PWD" PYTHONNOUSERSITE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
        GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
        "$aa_python" -s -P -m pytest --noconftest -p no:cacheprovider -p pytest_asyncio.plugin \
        --basetemp "$trial/pytest" "$@" --tb=short
}
offline_pytest -q tests/test_coverage_rereview.py -k 'cli_consumes or reuses_only or prepared_prompt'
offline_pytest -q tests/test_coverage_rereview.py -k 'declines or concurrent or cancellation_after or missing_original'
offline_pytest -q tests/test_coverage_rereview.py -k 'interruption'
offline_pytest -q tests/test_ordinary_engine_replay.py \
    'tests/test_ordinary_dispatch.py::test_new_workflow_reaches_managed_author_and_independent_review_in_order[codex-coverage-correction]' \
    'tests/test_ordinary_dispatch.py::test_new_workflow_reaches_managed_author_and_independent_review_in_order[codex-coverage-correction-twice]'
offline_pytest -q tests/test_coverage_rereview.py -k reuses_only
offline_pytest -q 'tests/test_coverage_rereview.py::test_cli_consumes_one_genuine_verdict[checks]'
ruff check --no-cache src/auto_agents_2/coverage_rereview.py tests/test_coverage_rereview.py
git diff --check
```

The first complete development run of the new cases reported 22 passed and two
failed. The attachment fixture had changed the original capture file rather than
an admitted model attachment. The exact-proof fixture omitted the current README
evidence path and reached the normal clarification replan. The revised fixtures
exercise the intended boundaries. The next focused run passed all 28 recovery
cases in groups of 8, 13 and 7. The companion ordinary replay and correction run
passed all 15 cases. The final check-proof change makes resume revalidate proof
even after the candidate is committed and before intake publication. Its focused
reruns passed three proof tests and the separate missing-proof case. Ruff and
`git diff --check` passed.

Live eligibility, the bindings and reuse legality of the real seven passes, the
eventual independent verdict, and an actual successful inner read remain
unverified. The inert adapter verifies the read-only Codex argument using a
synthetic configuration. Actual native sandbox behavior remains a live validation
item. No live recovery or project check was run.
