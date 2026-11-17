# Seeknal Studio v1.0.0 candidate

Verification is complete for the declared host-bound v1 scope, including live SSH. Accessibility testing was deferred by user instruction. No release tag, publication or deployment
has been performed. Follow the [release plan](../plans/2026-11-12-feat-studio-v1-release-plan.md)
for the current gate status.

> **Later builder change.** These notes describe the persisted v1.0.0
> candidate, `dist/candidates/Seeknal Studio-v1.0.0-7f1f8d2b7811.app`, built from
> commit `b436838`. That candidate is host-bound as described below. Commit
> `d99efd3` later changed `build_app.py` to bundle a relocatable Seeknal 2.14.0
> runtime in the app; an app built from current source does not use the build
> host's `.runtime/venv`. The v1 gates have not been re-run against that
> builder. See the [distribution contract](../studio-v1-distribution.md) for
> current prerequisites and limits.

## Changes

- SQL completion for project nodes, refs, input aliases, CTEs and columns,
  including partial SQL and unclosed `ref('` expressions.
- Keyboard and mouse selection, local filtering, current-buffer response
  checks, and completion dismissal that preserves focus mode.
- Completion stays available while a pipeline owns the execution lock.
- A worker readiness timeout now leaves time for diagnostics fallback and
  backs off instead of repeatedly launching a stalled worker.
- The v1 bundle builder verifies prerequisites, preserves existing artifacts,
  excludes non-fixture files, and records packaged source hashes.
- Draft preview accepts qualified declared-input SQL while preserving reviewed
  bytes. Template resolution, input aliases and shadowing fail closed rather
  than approving a preview against different data.
- Saving Python and refreshing the graph use static discovery instead of
  importing project code. Dynamic metadata produces a visible graph warning.
- Scoped runs omit the mutually exclusive full-run flag.
- Successful scoped runs expose only the selected node's current preview;
  downstream outputs retain their stale state until rerun.

The existing explicit review/validate/apply/run workflow, project-bound REPL,
local access controls, and project locking remain part of acceptance.

## Install and troubleshoot

See the [distribution contract](../studio-v1-distribution.md) for setup and
the isolated `build_app.py --output` command. The candidate targets macOS 26.2
on Apple silicon and uses the build host's external Seeknal 2.14.0 runtime.
It has no Developer ID signature or notarization and is not a portable installer.

For the `b436838` builder, a missing-runtime report meant running
`runtime_setup.py --check` and provisioning the documented managed environment.
The current builder does not read `.runtime/`: if it reports a missing
standalone CPython, run `uv python install 3.11.11` or pass `--python-build`;
if it cannot find uv, pass `--uv`. If Webframe is missing or has the
wrong architecture, provide the arm64 build with `SEEKNAL_WEBFRAME`. Choose a
new output path when an artifact already exists.

If completion is unavailable, verify the file is pipeline YAML and the cursor
is inside an exactly mapped literal/plain SQL scalar or an input ref. Reload
an upgraded remote workspace if an older host returned 404. A failed worker
startup temporarily disables completion while diagnostics use fallback.

## Evidence boundaries

Fresh local, native, package and SSH receipts are recorded under
`evidence/studio-v1/`, including `release-readiness.md`. Missing receipt types
remain open release gates. Historical pilot receipts do not verify this
candidate. Provider-backed agent acceptance requires its own fresh model
receipt; the provider-free harness does not make model-quality claims.

General LSP, refactoring, Python semantic completion, REPL completion,
Atlas-governed remote SQL and production-data integration remain separate work.
