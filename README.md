# Seeknal Studio

Seeknal Studio is a local desktop workbench for building and running Seeknal pipelines. It links the project tree, pipeline graph, YAML/Python editor, materialized-output preview, run logs, and a project-bound AI agent in one window.

The included projects use synthetic local CSV data. Studio does not connect to production data by default.

**New here? Read [Getting started](docs/getting-started.md)** and the [1.0.0 release notes](docs/releases/v1.0.0.md). Quickstart on macOS or Linux with `git` and `uv`:

```sh
uv python install 3.11
git clone https://github.com/mta-tech/seeknal-studio.git && cd seeknal-studio
python3 runtime_setup.py --python "$(uv python find 3.11)"   # about 4–6 minutes the first time
python3 launch.py --browser                                  # opens the demo in your browser
# then choose an AI provider in Configuration → Owned local agent
```

The v1.0.0 candidate adds SQL completion and a verified, unsigned macOS arm64
bundle build. See the [release plan](docs/plans/2026-11-12-feat-studio-v1-release-plan.md),
[distribution contract](docs/studio-v1-distribution.md), and
[release notes](docs/releases/studio-v1.0.0.md). The declared local/native/SSH release gates pass for the host-bound
candidate at commit `b436838`; accessibility testing was explicitly deferred. Since
commit `d99efd3` the builder bundles its own runtime (see [macOS development bundle](#macos-development-bundle));
the v1 package gates have not been re-run against it. See the local
`evidence/studio-v1/release-readiness.md` ledger.

### SQL editor intelligence

Pipeline YAML buffers support diagnostics, hover, F12 definition navigation,
and SQL completion. Completion opens after a qualifier (`o.`), `ref('`,
`FROM `, `JOIN `, or two identifier characters. Press Ctrl+Space or Cmd/Ctrl+I
to request it explicitly. Use Up/Down to select, Enter or Tab to accept, and
Escape to close it while keeping focus mode. One Cmd/Ctrl+Z undoes acceptance.

Candidates include project nodes, input aliases, CTEs and columns. Types and
origins appear where known; a parse fallback labels columns “not resolved”.
Results apply only to the current file, buffer and caret. Completion parses
text and metadata; it does not execute project Python or the SQL being edited.
Folded/quoted SQL scalars and Python semantic completion remain outside this
feature's scope. An older SSH backend returning 404 disables completion until
the workspace reloads.

Saving Python and browsing the graph do not execute project Python. The graph
reads literal decorator metadata and dependencies; dynamic definitions may be
omitted and produce an incomplete-graph warning. Pipeline execution remains an
explicit Run action. A scoped run selects its nodes without the full-run flag.
Its successful output can be previewed as current; other outputs remain stale
until a full run establishes their freshness. Source edits, failed or cancelled
runs, and outside run-state changes invalidate the scoped preview receipt.

## Start the desktop app

Running Studio from this checkout currently expects:

- the Studio-managed Seeknal 2.14.0 runtime at `.runtime/venv`;
- for the desktop window only, the source-built Webframe binary at `../webframe-evaluation/bin/webframe` (or `SEEKNAL_WEBFRAME`). Browser mode (`--browser`) does not need it;
- `uv` plus a Python 3.11 or newer interpreter to create the managed runtime; and
- for the AI agent, your own provider key in an owner-only file, or a local Ollama server. Studio has no built-in provider.

Create or resynchronize the runtime from the hash-locked dependency set, then verify its identity:

```sh
PYTHON_311="$(uv python find 3.11)"
python3 runtime_setup.py --python "$PYTHON_311"
python3 runtime_setup.py --check
```

`runtime_setup.py` can start under the macOS Python 3.9 bootstrap interpreter, but the selected SDK interpreter must satisfy Seeknal's Python 3.11 requirement. The default resolver uses `.runtime/runtime-config.json`, requires the published Seeknal distribution to be exactly 2.14.0, and fails closed if the runtime is missing, malformed, or resolves outside the managed environment. It never silently falls back to the adjacent editable Signal checkout.

The legacy `SEEKNAL_SIGNAL` setting is now an explicit override, not the default. `SEEKNAL_RUNTIME_PYTHON`, `SEEKNAL_SIGNAL`, or `SEEKNAL_STUDIO_RUNTIME_CONFIG` may select another runtime only when that interpreter independently proves Seeknal 2.14.0. These overrides apply only when running from the checkout; the packaged app uses its bundled runtime. Studio's jobs, lint worker, editor bridge and REPL inherit only an allowlist of `PYTHON*` variables (such as `PYTHONUNBUFFERED`), so a `PYTHONPATH` or `PYTHONWARNINGS` set in your shell does not reach them. See [docs/runtime-2.14.md](docs/runtime-2.14.md) for setup, provenance, override, test, and local app-bundle boundaries.

Protect your provider key file (see [Owned AI agent](#owned-ai-agent)):

```sh
chmod 600 ~/.config/seeknal-studio/openai-api-key
```

To open the verified synthetic pilot, double-click **Open Seeknal Pilot.command**, or run:

```sh
python3 open_pilot.py
```

This fixed launcher accepts no project argument. It verifies `pilot/workspace/` against the source-only template and clears exactly `ATLAS_API_URL` and `ATLAS_PORTAL_URL` from the pilot child. Those unrelated operator settings cannot make the standalone synthetic fixture fail closed. The native launcher receipt confirms the exact model/project binding, a successful three-node run, a fresh three-row preview, and no recorded credential value.

For the ordinary commerce demo, run:

```sh
python3 launch.py
```

`pilot/template/` is the repeatable source-only fixture. Each live acceptance run recreates `pilot/workspace/` from that template, then asks the real model to build the transform. The top-level `pilot/` directory preserves the initial completed run as historical evidence; do not use it as the clean rerun input.

To open another trusted Seeknal project:

```sh
python3 launch.py --project /absolute/path/to/seeknal-project
```

The normal launcher preserves the project's governance environment, including Atlas variables. The fixed synthetic-pilot launcher removes those two variables. Set `SEEKNAL_WEBFRAME` when the binary lives elsewhere. Use the runtime overrides described above to select another verified Seeknal 2.14.0 environment.

Both launchers select an available loopback port, start the Studio service, wait for readiness, and open Webframe. Closing the window stops the owned service and agent process. On macOS, service logs are stored under `~/Library/Logs/Seeknal Studio/`.

### Run Studio in a browser

The browser workbench includes the project explorer, pipeline graph, YAML and Python editor, run logs, SQL REPL, workspace settings, and project-bound agent.

```sh
python3 launch.py --browser --project /absolute/path/to/seeknal-project
```

This starts the local Studio service and opens the workbench in your default browser. Keep the launcher running while you work. Press **Ctrl+C** in the launch terminal to stop the service.

To choose the browser yourself or start the service from a terminal without opening a tab, add `--no-open`. Open the URL from the private file printed as **Access link file** on the same machine. The Studio service listens on loopback and continues to manage local and SSH workspaces.

Browser mode isolates Studio less than the app window on a shared machine: use it only on a machine where you are the only user (see the limitations under [Local access token](#local-access-token)). The one-time bootstrap link (`http://127.0.0.1:<port>/?studio_session=…`) can appear in the browser's history. It stops working when the launcher exits, but treat it as private while Studio runs.

### Local access token

Each app launch creates a random browser secret and hands it to the local service (or SSH gateway) through a private environment variable. A loopback request is served only when it carries the port-scoped `seeknal_studio_<port>` cookie (HttpOnly, SameSite=Strict) or the secret in the `X-Seeknal-Studio-Token` header; anything else gets `403 Open Seeknal Studio from the app`, so other users and processes on this machine cannot drive Studio. The browser obtains the cookie once from `http://127.0.0.1:<port>/?studio_session=<secret>`, which redirects to `/`; the query is never accepted on `/api` paths. Webframe receives the secret through its environment. Browser mode uses the private access URL to establish the same session. If cookies are blocked, the window tries the bootstrap once per tab and then shows the message.

The launcher binds the loopback port once and hands that listening socket to every service incarnation, so the port is never free during a workspace switch or reconnect; requests made during a restart wait in the socket backlog. The same secret is reused for the whole launch. The launcher's readiness probe sends no credential: the service answers a random challenge with an HMAC proof that it holds the secret.

The secret and link are never printed or logged. Developer tooling reads the link from `access-url` (mode 0600) in the launcher's private 0700 directory, whose path the launcher prints as `Access link file: …`; the file is removed when the launcher exits. A service started directly with `server.py` and no `SEEKNAL_STUDIO_UI_SECRET` keeps the earlier unauthenticated loopback behaviour for development.

Limitations:

- The app window (Webframe) is the protected path. With `--browser`, the browser sends the Studio cookie to every `127.0.0.1` port, because cookies ignore ports, so a page another local user serves on another loopback port can capture and replay it. Use `--browser` only on a single-user machine. On Linux, `xdg-open` also briefly exposes the one-time link in its command line (macOS passes it to `osascript` on stdin).
- Webframe exposes the secret as the `STUDIO_SESSION` page global to any top-level page it shows, for example a link or file dropped onto the window.

## Owned AI agent

Studio starts its own agent worker. You do not need to start a separate Seeknal gateway or export a gateway URL.

Studio ships without an AI provider. Until you choose one in **Configuration → Owned local agent** and select **Save & verify**, the agent shows **Setup required** and Studio contacts no provider. The AI features need your own provider key (or a local Ollama server).

| Preset | Provider | Suggested model | Base URL | Key file (suggested path) |
| --- | --- | --- | --- | --- |
| OpenAI | OpenAI | `gpt-4o` | empty (api.openai.com) | `~/.config/seeknal-studio/openai-api-key` |
| Anthropic | Anthropic | `claude-sonnet-4-6` | optional, for a proxy | `~/.config/seeknal-studio/anthropic-api-key` |
| Google Gemini | Google (`GOOGLE_API_KEY`) | `gemini-2.5-flash` | none | `~/.config/seeknal-studio/gemini-api-key` |
| Ollama (local) | Ollama | `llama3.1` | `http://localhost:11434/v1` | none |
| Custom OpenAI-compatible | OpenAI-compatible (vLLM, LM Studio, LiteLLM, a company gateway) | you choose | required | `~/.config/seeknal-studio/custom-api-key` |

The model and base URL are editable. A base URL must use `https` unless its host is this machine (`localhost`, `127.0.0.1`, `::1`), and may not contain credentials or a query. The key file must be a regular file, not a symlink, readable only by you (`chmod 600`), at most 4 KB, and hold the key alone on one line without spaces (so, for example, an SSH private key is refused). Only the backend reads it: the key value never enters browser state, status responses, logs, evidence files, or the app bundle. Settings are saved without the key in `~/Library/Application Support/Seeknal Studio/agent.json` (mode 0600; Studio uses the same path on Linux). A configuration saved by an earlier Studio version (an OpenAI-compatible endpoint with its own base URL) keeps working and appears as **Custom OpenAI-compatible**.

The managed runtime includes the OpenAI, Anthropic and Google clients (OpenAI also serves Ollama and custom endpoints). A runtime created before the `anthropic` package was added to the lock needs `python3 runtime_setup.py --python "$(uv python find 3.11)"` once; until then the **Anthropic** preset fails verification with a message saying so.

Before enabling the prompt box, Studio checks the configured model with a one-tool probe (the model must call `studio_probe`; for OpenAI-compatible endpoints it also checks `/models` when the endpoint has one), authenticates the worker handshake against the configured provider and model, matches the worker to the canonical selected project and its current fingerprint, and confirms a draft-only tool surface for each mode. The agent panel shows the active provider and model.

Choose a mode in the agent composer.

- **Ask** uses the selected node as context. Ask where a table or column comes from, then select **Focus** on a result to see the matching node and its immediate dependencies in the graph.
- **Build pipeline** takes a description and can create multiple YAML or Python drafts in `.seeknal/drafts`. Open the draft files from the answer. For dependent drafts, review and apply upstream nodes first.
- **Edit tab** is also available from **Ask AI** in the editor. Sending shares the current pipeline YAML or Python buffer, including unsaved edits, with the configured model. Review the suggested replacement and select **Insert into editor** to accept it as one undoable edit.

Use the editor’s **Dry run** and **Apply draft** actions to promote a generated draft. The editor’s existing save workflow applies to inserted suggestions. Run the pipeline from the Studio controls to materialize its output.

Source and destination hashes bind review approval to the applied content. A changed draft or destination requires a fresh review. Applying a draft never starts a pipeline run automatically.

See [docs/agent-pilot.md](docs/agent-pilot.md) for architecture, API behavior, security boundaries, and pilot reproduction.

## Pipeline workbench

Open **Graph**, **YAML**, **Logs**, **SQL REPL**, and **Configuration** from the activity rail. Open tools appear as closable tabs in editor groups. Split the workspace to keep two tools side by side, and move tabs between the left and right groups. Select a graph node to inspect its dependencies, then open its definition in YAML. Studio supports:

- YAML and Python pipeline editing with dirty-buffer guards;
- SQL help inside transform YAML without saving the active editor buffer;
- explorer-based draft creation and contextual **Dry run → Apply draft** or **Dry run → Save changes** actions;
- a project-bound Seeknal SQL REPL with tables, schemas, session history, and output provenance;
- managed workspace switching through the title bar, **File → Saved Workspaces**, and **Configuration → Workspaces**;
- movable lineage nodes with a saved per-project layout, search, fit, and auto layout;
- a resizable YAML workspace with focus mode;
- plan, validation, full/scoped execution, lineage generation, logs, and cancellation;
- data exploration and resizable results in the real Seeknal SQL REPL;
- saved named workspaces with editable project paths and a quick title-bar switcher;
- masked project environment editing through Configuration; and
- stale-output tracking after edits, failed runs, cancellation, and restart.

Studio exposes only allowlisted project actions. It does not provide an arbitrary interactive shell. Run and REPL history currently cover the active Studio session.

See [docs/ide-workflow.md](docs/ide-workflow.md) for the editor-to-draft flow, SQL REPL, and project switching.

## Open and switch projects

Start Studio with `python3 launch.py`. Use **Configuration → Workspaces → Add workspace**, **File → Add Workspace…**, or `⌘O`/`Ctrl+O` to save a project name and directory. On macOS, **Browse…** opens the native folder picker. Saving a registration leaves the current project open. Choose the saved name from the title-bar selector, **File → Saved Workspaces**, or its **Open** button to switch.

Studio accepts only a directory containing `seeknal_project.yml`. Cancelling the picker, choosing an invalid directory, declining the dirty-buffer warning, or hitting an active job, agent turn, or REPL query leaves the current project unchanged. A standalone `python3 server.py` process cannot switch projects; the endpoint returns HTTP 409 because no managed launcher is available.

After the launcher accepts a project, it stops the current window and project-bound backend, then starts a new backend, agent, and REPL for the selected canonical directory. No editor, agent, or REPL context carries across projects.

The fixed synthetic pilot remains isolated only while its verified authority files match. Switching from that pilot to a normal project restores the launcher's original Atlas governance environment. Project switching does not weaken production governance.

### Remote workspaces over SSH

In the workspace form, set **Location** to **SSH remote host**, enter the host as `user@host` or an `~/.ssh/config` alias (optional port), and the remote project directory (`/…` or `~/…`). Saving checks the host over SSH and stores the canonical remote path. Opening it works like VS Code Remote-SSH: the whole project-bound backend (pipeline jobs, graph, previews, SQL REPL, agent) runs on the host, next to the data.

- Authentication uses your existing SSH keys and agent with `BatchMode=yes`. Studio never prompts for or stores passwords.
- First open uploads the Studio backend to `~/.cache/seeknal-studio/server/<content-hash>/` and builds the pinned runtime (`requirements-runtime.lock.txt`, Seeknal 2.14.0, Python 3.11 via `uv`) under `~/.cache/seeknal-studio/runtimes/<lock-hash>/`. This took about 30 s on our Linux test host. Later opens take about 2 s. The host needs `python3` and `uv`.
- The remote backend binds an OS-assigned loopback port on the host and accepts only requests carrying a random per-session token. The token is sent over the SSH channel, never on a command line. On this Mac, the SSH forward ends in a Unix socket inside the launcher's private 0700 directory. A local gateway serves the UI, the saved-workspace list, and switching, so you can always switch back to a local project.
- The session sends a heartbeat every 10 s. If the host stops hearing it for 45 s, for example after the laptop sleeps or changes networks, it stops the backend and its workers. Only one backend at a time can hold a remote project.
- Closing the window, quitting, or switching away stops the remote backend. After a lost connection the launcher reconnects at most once per 5 minutes. If opening or reconnecting fails, it reopens the last local project and shows the error.
- Agent provider settings and the key file are the host's (configure the provider while the remote workspace is open). Nothing is copied from this Mac.
- Remote workspaces are never used as the startup project, so launching Studio never depends on the network.

Live acceptance: `python tests/remote_ssh_e2e.py` (set `SEEKNAL_REMOTE_E2E_HOST` to the SSH host; the remote project defaults to `~/project/seeknal-studio-remote-demo`; receipt in `evidence/remote-ssh/receipt.json`).

### Several Studios on one project

Studio backends that open the same project directory (two accounts on one SSH host, a local Studio and a remote one over a shared directory, an orphaned backend) exclude each other through `.seeknal/studio.lock`. Pipeline jobs (run, validate, plan, lineage, validate-draft, apply-draft, CLI draft creation), editor saves, editor prepare and draft creation, and `.env` saves take the lock without waiting and hold it only while they run. A queued job holds it from acceptance until it finishes. If another Studio is working, the request fails at once with a message such as `Another Studio is running 'run' in this project (user on devbox, pid 1234, since 10:42). Try again when it finishes.` The lock is released when the operation ends, fails, times out or is cancelled, and by the OS if the backend dies; a pipeline process the backend started shares the lock, so an orphaned run keeps other Studios out until it exits.

- The lock uses `flock`, not POSIX record locks. Those are dropped as soon as the process closes any descriptor for the file, which reading the holder record would do. Anyone who can open the lock file can hold it, so it is never accessible to other accounts outside the group: Studio creates `.seeknal` as 0770 and the lock file as 0660, both narrowed by the umask (umask `002` keeps a group-shared project lockable by every member; `022` gives 0750/0640), and removes "other" permissions from an existing lock file it owns. Write access to a project inherently lets an account block Studio there, for example by holding the lock or replacing files. A lock file another account created read-only still locks, without a holder record. A symlink, hard link, FIFO or other non-regular lock path is refused. The holder record is untrusted: only bounded, printable, well-typed fields are shown.
- When the lock is held but no record is left (for example by a background process an earlier run left behind, which inherited the lock from its pipeline process, or by an account that cannot write the record), Studio says so; the lock is released when that process exits.
- NFS: Linux maps `flock` to NFS byte-range locks, which work across machines only when the NFS lock service is available (NLM for NFSv3, built into NFSv4). Mounts with `nolock` or `local_lock=all` keep locks per machine. If the filesystem refuses locks, Studio refuses the work and says so.
- Agent turns do not take the lock: a turn can wait minutes for your answer, and holding the lock that long would block teammates. The agent only writes under `.seeknal/drafts/`: new drafts use link-not-replace writes, and it rewrites only its own drafts after checking nobody changed them, so it cannot overwrite pipeline files or another backend's draft. Validating and applying a draft take the lock and recheck its hashes.
- A `seeknal run` started from a terminal does not take the lock. If it overlaps a Studio full run, both rewrite the same `run_state.json`, so Studio may mark outputs fresh for its own sources. Avoid running from a terminal while Studio runs, or rerun from Studio.
- The SSH host also keeps its one-backend-per-project lock under `~/.cache/seeknal-studio`, per account.

## Draft SQL from transform YAML

Select a transform `.yml` or `.yaml` file. The editor’s **Tools** menu provides SQL assistance and transfer actions:

- **Draft SQL with AI** sends the current editor buffer, selected transform, declared graph inputs, and observed output columns to the verified project-bound model. The request requires the same transform kind and name, preserves non-SQL metadata, and may create only a reviewable draft.
- **Send SQL to REPL** parses the transform SQL, rewrites only references declared in `inputs` (including `input_N` aliases), and fills the REPL editor. It does not execute the SQL.

Open drafts from the explorer’s **Drafts** section. Editing a draft offers **Dry run**; after a successful check, **Apply draft** publishes that exact version to the project. The editor then follows the active file.

Editing an active pipeline YAML offers **Dry run changes**. It validates a temporary snapshot without changing the project file. A successful check offers **Save changes**. Editing again clears that approval and requires another dry run. Failed or cancelled checks preserve the buffer and never save the active file. Apply and Save changes never start a pipeline run.

The clean editor shows its saved state without disabled Draft/Dry run/Apply buttons. Ordinary project configuration files retain direct Save behavior. `⌘S`/`Ctrl+S` follows the same contextual action as the footer.

## SQL REPL

Open the **SQL REPL** tab and select **Start REPL**. Studio starts a persistent, read-only Seeknal REPL bound to the selected project and its profile/environment context. It loads non-provider values from the project's `.env`; provider API keys and tokens are removed from the REPL process.

The REPL supports SQL plus:

- `.tables`
- `.schema <table>`
- `.help`
- `.reload`
- `.quit`

Queries and results remain available in the current browser/Studio session. Each result records the pipeline output provenance used by that REPL generation. When pipeline outputs change, Studio marks earlier results historical and requires **Reload outputs** before another query can run against the new outputs.

## Development

Start the service on its default port:

```sh
.runtime/venv/bin/python server.py
```

Then open `http://127.0.0.1:18766`. Set `SEEKNAL_STUDIO_PORT` to change the port and `SEEKNAL_STUDIO_PROJECT` to select a project.

Legacy external-gateway compatibility is opt-in:

```sh
SEEKNAL_STUDIO_AGENT_MODE=external \
SEEKNAL_GATEWAY_URL=http://127.0.0.1:8000 \
python3 launch.py
```

External gateway health does not attest project identity. Studio labels that mode as unverified and requires acknowledgement before sending a prompt.

## Current IDE workflow verification

The final current-source Seeknal 2.14 gate passed. The deterministic end-to-end receipt records 7/7 checks: managed PyPI identity; replay of the preserved real-turn event shape without another provider request; real YAML and Python CLI scaffolds; a three-row dry-run preview; exact apply; explicit pipeline run; persistent REPL query; a fresh verified worker nonce after Apply; isolated project switching; and unchanged canonical fixtures. The separate native package receipt passes 2/2 checks: all 12 packaged sources plus `.runtime/runtime-config.json` match the frozen source, the packaged backend launches on managed Seeknal 2.14.0, and closing the launcher stops it. See the [2.14 end-to-end receipt](evidence/seeknal-2.14/e2e-receipt.json), [package receipt](evidence/seeknal-2.14/package-receipt.json), and [13-entry bundle manifest](evidence/seeknal-2.14/bundle-manifest.json).

The preserved real-agent observation records one actual provider turn on managed Seeknal 2.14.0 before the final rebind delta. Final deterministic replay verified that observed event shape and the answer/status deduplication without issuing another user turn; it does not claim a fresh full provider turn after the final source hash. The frozen runtime uses `pydantic-ai-slim==1.107.9` and `pydantic-deep==0.3.31`. [Independent review](evidence/seeknal-2.14/code-review.md) approved the upgrade after 12 focused runtime/compatibility tests and the broader 69-test scoped set; managed-runtime Pyright reported zero errors and warnings, Ruff and compilation passed, and all 152 locked distributions were compatible.

The adjacent dirty Signal checkout and its editable Seeknal 2.12.0 environment were not upgraded or modified. Studio's Pydantic AI 1.107 streaming/native-tool compatibility, managed-interpreter binding, and SDK identity checks live in Studio code rather than changes to Seeknal package source. See [the 2.14 runtime guide](docs/runtime-2.14.md) and [runtime receipt](evidence/seeknal-2.14/runtime-receipt.json).

The current frozen source passed a 14-check end-to-end workflow covering the real model draft, dirty-buffer review, hash-bound dry run and apply, explicit pipeline run, persistent REPL, SQL-to-REPL provenance, output reload, project switching, cleanup, and unchanged canonical pilot fixtures. See the [IDE workflow receipt](evidence/ide-workflow/receipt.json).

The manual dirty-buffer regression separately proves that draft creation and dry run do not write the source, while explicit Apply writes the exact reviewed snapshot. The architecture review additionally confirms that newer editor changes are preserved instead of discarded. See the [manual dirty-buffer receipt](evidence/ide-workflow/manual-dirty-regression.json), [native observation](evidence/ide-workflow/manual-dirty-apply.png), and [architecture review](evidence/ide-workflow/architecture-review.md).

The rebuilt development app matched all 11 packaged source files to the frozen source. In the actual packaged app, a typed canonical path switched project A to project B on the same port, reaped the old project processes, and reached **Ready · verified** with fresh project identity. See the [bundle manifest](evidence/ide-workflow/bundle-manifest.json) and [native package receipt](evidence/ide-workflow/native-package.json). This receipt and the 2.14 package receipt above were taken on host-bound builds that launched the checkout's `.runtime/venv`; they predate the bundled runtime and do not verify it.

The macOS **Browse…** control launched the native folder picker, but the separate OS dialog was not addressable through Computer Use. Native-picker selection is therefore unverified; the typed-path fallback is verified. Independent review concluded **APPROVE** and architecture review concluded **CLEAR**. The focused frozen-source records show [99 unit tests](evidence/ide-workflow/final-unit-tests.txt) and [5 frontend checks](evidence/ide-workflow/final-frontend-tests.txt) passing. At documentation close, the final aggregate was rerunning after a test-fixture-only positive-PID publication race fix; no product defect or packaged-source change was identified.

The earlier real-agent synthetic pilot evidence remains valid historical evidence for its own frozen source and fixture. The current IDE workflow receipt is the authority for the newer editor, project-switch, and persistent-REPL claims.

## Historical pilot verification

Run the offline regression suite and static checks:

```sh
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m unittest discover -s tests -v
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python tests/frontend_pilot_checks.py
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m unittest discover -s tests -p 'pilot_fixture_test.py' -v
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m py_compile server.py engine_bridge.py agent_runtime.py agent_worker.py launch.py build_app.py tests/pilot_e2e.py
node --check app.js
```

For the earlier frozen pilot source, the recorded verification passed 75 checks: 63 discovered regression tests, 9 frontend contract checks, and 3 source-only fixture checks. The receipts cover turn correlation, project identity mismatch, missing/failed provider readiness, draft-only tool policy, draft-path and symlink escape rejection, worker/descendant cancellation, API redaction, file/job serialization, hash-bound draft application, stale-output behavior, fixed-workspace validation, selective Atlas isolation, launcher ownership, and bundle boundaries.

The real provider-backed acceptance command is:

```sh
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python tests/pilot_e2e.py
```

That command makes a real, billable request to the configured AI provider (configure one first). It recreates and mutates only `pilot/workspace/` from the source-only template and requires the configured key file.

The frozen-source browser acceptance run succeeded with the provider configured at the time. Its client UUID matched the runtime `turn_id`; it used only draft-safe tools, stopped before apply/run, displayed and validated the real diff, applied the exact reviewed SHA through an explicit action, ran the pipeline explicitly, and matched three output rows and lineage to the independent expected result. The receipt is [evidence/pilot/e2e-real.json](evidence/pilot/e2e-real.json); the earlier completed run remains in [evidence/pilot/e2e-real-first-success.json](evidence/pilot/e2e-real-first-success.json).

A metamorphic check then added one synthetic paid order, observed the expected output change, restored the source, and recovered the original output. Native Webframe also loaded the verified project, real three-node graph, and three-row preview. See [evidence/pilot/e2e-metamorphic.json](evidence/pilot/e2e-metamorphic.json) and [evidence/pilot/e2e-native.json](evidence/pilot/e2e-native.json).

These receipts verify the pilot and its input sensitivity. The asynchronous frontend regression records **Checking** → **Ready · verified**, and the native run independently confirms the real owned runtime ready against the completed project. The fixed launcher then repeated the real native run successfully while isolating only the two Atlas variables. Independent architecture review is **CLEAR**. The tracked goal still awaits the root workflow's final state audit and completion transition; these execution receipts do not perform that transition.

## macOS development bundle

Build the unsigned local bundle only when the destination does not already exist.
Use a separate candidate path to preserve an existing development bundle:

```sh
python3 build_app.py --output 'dist/candidates/Seeknal Studio-v1.0.0.app'
open 'dist/candidates/Seeknal Studio-v1.0.0.app'
```

The v1 builder checks uv, a standalone CPython 3.11.11 build and the arm64
Webframe before creating the artifact, packages only the explicit synthetic demo
sources, and records source hashes in `source-manifest.json`. Existing bundles
are preserved. The app carries its own runtime: a python-build-standalone
CPython 3.11 tree with the 154 locked distributions in
`Contents/Resources/runtime/python`, plus `uv` and a `seeknal` shim in
`Contents/Resources/runtime/tools`. It does not use `.runtime/venv`, and it
refuses to launch if its bundled runtime fails the identity check. By default
the builder takes uv's managed CPython (`uv python install 3.11.11`);
`--python-build`, `--uv` and `--uv-cache` select other inputs. The app's
launcher is a compiled program that drops inherited Python, native-code
(`DYLD_*`, `LD_LIBRARY_PATH`, OpenSSL) and runtime-selection variables before it
starts the bundled interpreter; the runtime's `seeknal` shim and console
scripts are `#!/bin/sh -p` scripts, so they refuse to start on a Mac whose
`/bin/sh` has been switched to dash (not tested on such a machine). The builder
signs every Mach-O file ad-hoc with the hardened runtime and per-role
entitlements, and the app declares macOS 15.0 or newer, although it has only
run on the build machine's macOS 26.2. `build_dmg.py` packages a built app into
an unsigned disk image for local acceptance. See the
[distribution contract](docs/studio-v1-distribution.md) for prerequisites, the
launch environment, signing, the disk image and platform limits.

`tests/studio_relocatable_runtime_e2e.py` builds the app, copies it to another
directory, and runs the copy with a temporary HOME, a bare PATH and uv offline;
`--hide-checkout-runtime` also renames the checkout's `.runtime` away for the
run. Its latest passing run, with that option, recorded commit `75056e1` on a
clean working tree; the receipt is not stored in this repository. It ran on
the build machine only; the app has not been run on a second machine.
Historical package evidence at
[evidence/seeknal-2.14/package-receipt.json](evidence/seeknal-2.14/package-receipt.json)
does not verify this candidate. The app is signed ad-hoc only, not notarized
and macOS arm64 only. `tests/studio_dmg_e2e.py` builds the app and its disk
image and runs the app from the read-only image, from a copy and through
LaunchServices, on the build machine. Developer ID signing, notarization, a
distributable disk image, automatic updates, and Windows/Linux installers
remain future work.

The editor uses an advisory HTTP interface rather than an LSP server or
refactoring engine. The artifact supports trusted local pilot projects; v1
candidate verification does not establish a production deployment.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
