---
title: Seeknal Studio v1 release
type: feat
status: completed
date: 2026-11-12
---

# Seeknal Studio v1 release plan

Reconstructed from the current checkout; this is not a recovered copy of the
missing original. Gate checks below record only current direct evidence.

## 1. Goal

Release a dependable desktop workbench for trusted Seeknal projects:

1. Open and switch projects safely.
2. Edit YAML/Python definitions with diagnostics.
3. Use SQL hover, definition navigation and completion.
4. Review, validate and apply drafts.
5. Explicitly run pipelines.
6. Inspect output, lineage and logs.
7. Use the project-bound SQL REPL.
8. Preserve project isolation locally and over SSH.

Initial proposed platform: macOS with Seeknal 2.14.0.

The distribution contract must explicitly state runtime prerequisites and whether
the artifact is unsigned, signed or notarized. A development bundle does not
prove portable installation.

## 2. Starting baseline

Source baseline: `feat/lsp-m4`, commit `806d6ca`.

These describe the starting commit before this release work, not its final candidate:

- Workbench, drafts, REPL, workspace switching and SSH support are documented.
- Hover, go to definition and the persistent lint worker are implemented.
- M4.4 SQL completion remains unfinished in `docs/lsp-m4-plan.md`.
- The managed runtime is pinned to Seeknal 2.14.0.
- The agent's authorized tool surface is draft-only.
- `build_app.py` creates an unsigned development bundle using external runtime
  prerequisites and currently declares version `0.1.0`.

References:

- `README.md`
- `DESIGN.md`
- `docs/lsp-m4-plan.md`
- `docs/ide-workflow.md`
- `docs/runtime-2.14.md`
- `docs/agent-pilot.md`
- `PILOT.md`

## 3. Boundaries

Preserve these invariants:

- Diagnostics and completion never execute project Python code.
- Replies apply only to the matching project, file and buffer version.
- Agent tools create drafts; apply and execution remain explicit user actions.
- Approval binds the exact reviewed source and destination content.
- Credentials remain backend-only and absent from logs and receipts.
- Runtime selection verifies Seeknal 2.14.0 without silent fallback.
- Mutations retain project locking.
- Switching and shutdown clean up owned workers and project-bound state.
- Normal projects retain their governance environment.

No new dependencies without explicit authorization.

Deferred: general LSP server, editor replacement, rename/find references,
Python semantic intelligence, REPL completion and new hosted multi-user services.

User scope update, 2026-11-12: accessibility testing, including VoiceOver speech
acceptance, is deferred and is not a v1 release gate. Existing keyboard and ARIA
behavior remains implemented; no accessibility certification is claimed.

Atlas-governed SQL and production-data integration require separate contracts
and acceptance. Local REPL or SSH evidence cannot establish those capabilities.

## 4. Milestones

### R0 — Establish the release baseline

- [x] Record branch, candidate commit and owned paths.
- [x] Verify interpreter, managed runtime identity and Webframe prerequisites.
- [x] Run baseline checks; distinguish existing failures and skipped checks.
- [x] Define supported macOS versions and artifact installation prerequisites.
- [x] Decide and document signing/notarization requirements.
- [x] Reproduce worker startup, timeout, crash and fallback behavior.
- [x] Fix confirmed defects with focused regression coverage.

Acceptance: reproducible baseline and a concrete distribution contract.

### R1 — Complete SQL completion

Follow the M4.4 contract in `docs/lsp-m4-plan.md`, with accessibility acceptance
deferred by the user scope update above.

- [x] Implement `POST /api/completion`.
- [x] Accept path, content, version and UTF-16 cursor position.
- [x] Support table, ref/node, qualified-column and general-column contexts.
- [x] Support unclosed `ref('`, YAML inputs, aliases and CTEs.
- [x] Respect scalar forms, indentation, replacement ranges and payload limits.
- [x] Implement documented parsing fallback.
- [x] Use worker completion priority without acquiring execution locks.
- [x] Add popup positioning, filtering and keyboard/mouse selection.
- [x] Reject stale completion replies.
- [x] Accept completion with one undo step.
- [x] Close the popup with Esc without leaving focus mode.
- [x] Handle unavailable workers and older remote hosts safely.
- [x] Add completion tests and frontend behavior coverage.
- [x] Measure local request-to-popup p95 below 100 ms.
- [x] Measure SSH latency and apply the documented 250 ms mitigation rule.

Acceptance: every M4.4 scenario passes locally and over SSH, including completion
while a pipeline holds its execution lock.

### R2 — Verify integrated workflows and safety

- [x] Open/edit/save YAML and Python files with dirty-buffer guards.
- [x] Verify diagnostics, hover and cross-file definitions.
- [x] Review, validate and apply an exact draft.
- [x] Reject changed drafts, destinations and stale approvals.
- [x] Prove applying a draft never starts a run.
- [x] Verify full/scoped runs, output values, lineage and logs.
- [x] Exercise failure/cancellation and stale-output indicators.
- [x] Verify REPL success, failure, cancellation and project isolation.
- [x] Verify local/SSH switching and failed reconnect behavior.
- [x] Verify cleanup after switch, close, worker crash and server termination.
- [x] Verify lock contention and release after failure/cancellation.
- [x] Test missing/incorrect access tokens and unsafe project paths.
- [x] Verify credentials do not enter browser state or evidence.
- [x] Obtain independent review of safety-sensitive changes.
- [x] Resolve findings and retain meaningful negative-control evidence.

Acceptance: fresh integrated receipts tied to the candidate commit.
Local unit tests alone do not establish native or SSH acceptance.

### R3 — Build and verify the release artifact

- [x] Update release version metadata consistently.
- [x] Resolve external interpreter/runtime assumptions against the R0 contract.
- [x] Preserve existing bundles when building.
- [x] Verify bundled files match candidate sources.
- [x] Include all required backend, worker, access and locking modules.
- [x] Exclude credentials, environment files, caches and generated outputs.
- [x] Launch the artifact outside the source working directory.
- [x] Exercise open/edit/draft/run/preview in the native app.
- [x] Verify shutdown stops owned processes.
- [x] Verify setup under a clean user environment with declared prerequisites.
- [x] Check missing-runtime and missing-Webframe error behavior.
- [x] Verify signing/notarization if promised by the distribution contract.
- [x] Record artifact checksum and source identity.

Acceptance: the actual artifact meets its declared installation and runtime
contract, supported by native smoke evidence.

### R4 — Freeze documentation and evidence

- [x] Update README, setup instructions and troubleshooting.
- [x] Document supported platforms, prerequisites and known limitations.
- [x] Write v1 release notes.
- [x] Run final checks against the candidate.
- [x] Collect matching native and SSH acceptance receipts.
- [x] Store secret-safe evidence under `evidence/studio-v1/`.
- [x] Write `evidence/studio-v1/release-readiness.md`.
- [x] Map every release gate to commands, results and evidence.
- [x] Resolve all release-blocking findings.

Publication, deployment and release tagging are separate external actions.

## 5. Validation

Use the verified managed interpreter:

    python3 runtime_setup.py --check
    env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m unittest discover -s tests -v
    env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m unittest discover -s tests -p '*_checks.py' -v
    env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m unittest discover -s tests -p 'pilot_fixture_test.py' -v
    node --check app.js

Run focused regression tests before broader checks.

Inspect browser/native/SSH harness prerequisites before execution. Use disposable
synthetic projects and preserve unrelated workspaces.

Record exact commands, exit status, skipped checks and unavailable tools.
Apply repository lint/static checks where configured.

Performance evidence must identify fixture, sample count, cold/warm conditions
and measurement boundaries.

Live agent claims require fresh provider/model evidence. Historical receipts,
screenshots and a passing local suite cannot substitute for that evidence.

## 6. Completion rule

Order: R0 → R1 → R2 → R3 → R4.
Documentation may proceed alongside implementation.

The release is ready only when every required gate has current, direct evidence
against the final candidate. Relevant changes invalidate affected earlier
receipts.

Missing native, SSH, packaging, safety or performance evidence leaves the
corresponding gate open. The plan's existence does not establish release readiness.

## 7. Execution record

2026-11-12: R0 baseline established on `feat/lsp-m4`, base commit
`806d6cade6baeaa7efab89d12209bc9a25e4d17b`. Implementation started from this
commit; the finished candidate commit and file hashes are bound in
`evidence/studio-v1/source-identity.json`. The base commit alone does not identify it.
Owned implementation paths are `server.py`, `engine_bridge.py`, `studio_lint.py`,
`app.js`, `index.html`, `styles.css`, `build_app.py`, related new completion,
startup, packaging and acceptance tests, and release documentation. Existing
bundles and unrelated projects are preserved.

- Baseline: 368 unit tests, 59 frontend checks and 3 source-fixture checks passed,
  with no failures or skips. Logs: `evidence/studio-v1/baseline-unit.log`,
  `baseline-frontend.log`, `baseline-fixture.log`.
- Runtime identity: managed Python 3.11, published Seeknal 2.14.0; Webframe exists.
  Receipt: `evidence/studio-v1/runtime.json`.
- Distribution contract: [unsigned host-bound macOS arm64 bundle](../studio-v1-distribution.md),
  targeting the verified macOS 26.2 host with the external managed runtime.
  Signing and notarization are not promised by this contract.
- Startup-hang regression failed before the repair (`lint timed out after 1 s`),
  then passed after reserving half the original deadline for fallback. The
  pre-readiness failure backs off for diagnostics and completion; established
  worker failures retain their separate recovery behavior. All 26 existing
  worker tests pass (`evidence/studio-v1/worker-regression.log`).
- Completion API integration: 5 tests pass, including a real worker while the
  execution lock is held, crash recovery, malformed UTF-16 positions, unsafe
  paths, missing/wrong tokens and wrong origins. Receipt:
  `evidence/studio-v1/completion-api.log`.
- The initial SSH probe required a Tailscale identity check. The user completed
  authentication; final isolated SSH acceptance and cleanup now pass (section 8).

All release gates for the user-approved v1 scope are verified in `evidence/studio-v1/release-readiness.md`. SSH acceptance and current native artifact evidence are complete. Accessibility testing remains deferred by user instruction.

## 8. Final candidate verification

The final candidate passes 417 unit tests, 65 frontend checks and 3 fixture
checks, plus 17 local browser/native and 14 live SSH acceptance checks.

Live SSH acceptance uses an isolated mode-0700 synthetic project on Linux with
pinned Python 3.11 and Seeknal 2.14.0. Completion request-to-popup p95 is 48.7 ms
across 20 warm samples, below the 250 ms mitigation threshold. Exact transformed
values, completion during a real execution lock, worker crash recovery, fresh
reconnection, repeated-loss local fallback, local/remote REPL isolation and
owned-process cleanup all pass. A separate backend-SIGKILL check proves worker
EOF cleanup; all exact remote fixtures are removed and pre-existing projects
are preserved.

SSH verification found and repaired SDK warnings contaminating graph JSON,
uv availability and Python-ABI binding, and generated bytecode falsely changing
source freshness. The same managed runtime binding also protects local desktop
SDK children. Each defect has a red-before/green-after regression; independent
review approves the changes. Governance environment and existing PATH priority
remain intact.

The current app/zip, checksums and source identity are recorded in
`evidence/studio-v1/release-artifact.json`; earlier candidates are preserved.
The final candidate commit/file hashes are in `evidence/studio-v1/source-identity.json`.
The artifact is unnotarized, host-bound macOS 26.2 arm64 with the external
managed Seeknal 2.14.0 runtime. No release tag, publication or production
infrastructure change was performed.

Accessibility testing was explicitly deferred by the user. Strict ad hoc typing
retains baseline annotation debt (213 baseline errors versus 212 candidate,
with no new error messages); it is not claimed as a green strict-type build.
All 59 gates, commands, evidence identities and these boundaries are recorded
in the readiness report. Evidence/artifacts are local ignored files.
