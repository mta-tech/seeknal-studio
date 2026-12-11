# Owned agent pilot

This document describes the local Seeknal Studio agent pilot. It uses the real Seeknal agent and engine against an isolated synthetic project. It does not authorize production data access or deployment.

## Runtime flow

```text
Seeknal Studio launcher
  -> loopback Studio service
     -> authenticated owned agent worker
        -> configured provider/model and tool-call readiness checks
        -> real Seeknal create_agent(...) with a draft-only toolset
     -> Studio review and job APIs
        -> validate -> explicit apply -> explicit run -> inspect output
```

The Studio service owns the worker process and closes it on cancellation or shutdown. The worker runs in the selected Seeknal environment and uses the same canonical project as the editor and job system.

## Provider configuration

Studio has no built-in provider. On a fresh install the agent status is `not_configured`: no worker starts and no provider is contacted until the user saves a configuration. A configuration saved by an earlier version (an OpenAI-compatible endpoint with its own base URL) loads unchanged and is shown as **Custom OpenAI-compatible**.

**Configuration → Owned local agent** selects a provider supported by Seeknal 2.14: `openai` (native, or any OpenAI-compatible endpoint through its base URL), `anthropic` (optional base URL for a proxy), `google` (Gemini) and `ollama` (base URL, no key). `POST /api/agent/config` takes `provider`, `model`, `base_url` and `key_path`, and the backend validates them:

- `provider` is one of the four above; `model` is non-empty printable text up to 200 characters;
- `base_url` is optional, except for Ollama, whose default is `http://localhost:11434/v1`; Gemini takes none. It must be `http(s)`, `https` unless the host is loopback, and free of credentials, query and fragment;
- the key file is required except for Ollama. It must be a regular, non-symlink file with mode `0600` holding one token (at most 4 KB, no internal whitespace).

Changing the provider starts from that provider's settings, so a base URL or key file from the previous provider is never reused. A new configuration is verified (worker start, probe, handshake) before it is saved. Invalid input (a mistyped key path, an empty model) is rejected before the worker is touched, so a running agent keeps running; if verification fails, the previous settings stay on disk and their worker is restarted in the background. Starting or verifying the worker does not hold the service's work-acceptance lock, so runs, saves and draft jobs are accepted meanwhile. Status responses always carry every non-secret setting, read from the saved file even before the worker starts, so the settings form never mistakes the configured endpoint. The `/models` request refuses redirects so the key is sent only to the configured URL. The readiness probe first lets the model answer only through the tool (`tool_choice` required) and, if the provider rejects that with HTTP 400/422, retries once with `tool_choice` auto; it allows 1024 output tokens and 25 s per request, its clients make no retries (the OpenAI and Anthropic SDKs otherwise retry twice), and the whole probe ends after 60 s with "the model did not answer the readiness probe within … s". Worker startup may take up to 150 s, which the status message mentions for slow local models. A saved configuration that fails these checks stops the agent with an error; there is no fallback provider.

The worker reads the key directly. Before each readiness check and turn it removes every provider variable it inherited (`OPENAI_*`, `ANTHROPIC_*`, `OLLAMA_*`, `SEEKNAL_ASK_*`, `GOOGLE_API_KEY`, `GEMINI_API_KEY`) and sets only the selected provider's key and base URL, then calls Seeknal's `create_agent` with the configured provider, model and key. Seeknal reads base URLs from the environment (`SEEKNAL_ASK_OPENAI_BASE_URL`, `SEEKNAL_ASK_ANTHROPIC_BASE_URL`, `SEEKNAL_ASK_OLLAMA_URL`). The browser receives provider, model, base URL, key-file path and readiness metadata, never the key.

The managed runtime lock includes the `anthropic` client (added with its dependency `docstring-parser`). If a runtime lacks a provider's client package, readiness fails with an explicit message and makes no request.

Studio persists non-secret agent settings under the user's application-support directory with owner-only permissions. The macOS bundle never contains a key, a key-file path or the user configuration file. For an SSH workspace the backend runs on the host, so the configuration and key file are the host's.

## Readiness and identity

Studio keeps the prompt composer disabled until every check succeeds:

1. for an OpenAI-compatible endpoint that lists models at `/models`, the configured model is listed (an endpoint without that list is not penalized, but a rejected key is);
2. a minimal pydantic-ai agent built from the same model string Seeknal builds, whose only output is a `studio_probe` tool, calls that tool. Probe failures report the provider, model and HTTP status or error type, never the key or a response body;
3. the worker returns the launch nonce, canonical project path, project-content fingerprint, and the configured provider and model;
4. the worker proof matches the supervisor's HMAC calculation; and
5. the effective model request exposes only the expected draft-safe tools.

The project fingerprint covers the project configuration, `seeknal/` definitions, and local `data/` inputs. If those inputs change, the existing worker identity stops being ready and must be re-established.

## Agent authority

The owned worker verifies this tool allowlist and exposes the subset permitted by the selected mode.

- `read_pipeline`
- `search_pipelines`
- `search_project_files`
- `find_pipeline_nodes` searches saved definitions and available schema metadata for table and output column names.
- `focus_pipeline_node` attaches a graph action for an existing node.
- `ask_user`

**Build pipeline** also exposes:

- `draft_node`
- `write_draft`

Draft writes are constrained to regular YAML/Python files inside the selected project's `.seeknal/drafts` directory. The runtime rejects symlink escapes and oversized or invalid draft paths.

**Edit tab** exposes `propose_editor_edit` for a replacement tied to the file and buffer sent at the start of the turn. Studio checks that buffer before inserting the suggestion. **Ask** uses the read-only tools and `ask_user`. A request without a mode gets the Ask tools. Readiness checks the effective tool list of each mode separately, and during a turn any call outside the active mode's tools stops the turn.

The edit buffer reaches the model once, in the user message; the system instructions carry only the mode and node ID. Ask and Edit turns allow 16 tool calls; Build turns allow 48 so a multi-node pipeline can be drafted in one turn. If a Build turn fails part-way, including a turn stopped at the time limit, the session still lists the drafts it already wrote (the worker announces each draft as it is written) and the panel offers **Open** for each. `find_pipeline_nodes` and `focus_pipeline_node` read the saved graph with the same timeout as the Studio service; a timeout or bridge failure becomes a short tool message instead of ending the turn.

With `SEEKNAL_STUDIO_AGENT_MODE=external`, the composer hides the mode selector and sends the question only: an external gateway cannot attest the project, so the service rejects pipeline context in that mode.

The agent does not receive apply, run, execution, shell, publish, ingest, web, or arbitrary project-write tools. Prompt instructions reinforce this boundary, but the enforced tool allowlist is the authority.

Studio owns validation, application, and execution:

- validation runs as an allowlisted Seeknal job;
- apply requires explicit confirmation after successful validation;
- source and destination hashes must still match the reviewed diff; and
- a pipeline run requires a separate explicit action.

## HTTP API

The browser uses these loopback endpoints:

| Endpoint | Purpose |
| --- | --- |
| `GET /api/agent/status` | Read provider, model, readiness, verified project identity, and capabilities. |
| `POST /api/agent/config` | Validate backend-only provider settings and restart the owned worker. |
| `POST /api/agent/ask` | Start a turn with optional mode, node ID, and edit buffer context. Owned mode returns HTTP 202. |
| `GET /api/agent/sessions/<session_id>` | Poll status, ordered tool events, answer, and any matching node IDs, draft paths, or editor proposal. |
| `POST /api/agent/cancel` | Cancel the active turn and reap the worker. |

The frontend polls events by sequence number, refreshes the project and draft list after completion, and keeps review/apply/run as separate controls.

## Isolated acceptance projects

The pilot separates repeatable input from generated evidence:

- `pilot/template/` is the source-only fixture used for every fresh live run.
- `pilot/workspace/` is recreated from the template, then contains the actual model-produced transform and real outputs after a successful run.
- top-level `pilot/` preserves the initial completed run as historical evidence.

The template contains two source definitions and synthetic CSV files:

- 6 orders;
- 3 customers; and
- an independently calculated expected result in `pilot/EXPECTED_OUTPUT.json`.

It intentionally starts without a transform or output. `tests/pilot_e2e.py` replaces `pilot/workspace/` with a fresh copy of this template before the real request. The acceptance prompt asks the model to create one `customer_value_pilot` transform draft that joins the two sources, filters paid orders, and aggregates customer lifetime value and order count.

## Open the verified pilot

Double-click `Open Seeknal Pilot.command`, or run:

```sh
python3 open_pilot.py
```

The helper accepts no project/runtime arguments and always opens the verified `pilot/workspace/`. It rejects changed authority files, unexpected pipeline definitions, symlinks, and an incomplete template/workspace. For this fixed synthetic CSV fixture only, it removes `ATLAS_API_URL` and `ATLAS_PORTAL_URL` from the child process. The ordinary `launch.py` path preserves those governance variables for normal projects.

`evidence/pilot/fixed-launcher-native.json` records a positive native launch: exact model and project verification, three nodes/two edges, 3 customer rows, 6 order rows, three fresh output rows, and exit-zero pipeline execution. No credential value was recorded.

The acceptance sequence verifies:

1. exact provider/model, tool calling, and canonical project identity;
2. browser-submitted real model turn;
3. only draft-safe tools were called;
4. the agent created one draft and did not apply or run it;
5. the browser displayed the real destination diff;
6. Seeknal validated the exact draft;
7. explicit apply moved the reviewed draft;
8. explicit full run produced a Parquet output;
9. output rows matched the independently calculated expected result; and
10. lineage included the applied transform.

Run the repeatable acceptance from the Studio root:

```sh
python3 tests/pilot_e2e.py
```

This command calls the configured AI provider (configure one first) and may incur usage charges. It does not read the key into the test process or record the key in evidence.

The final frozen-source run completed successfully. `evidence/pilot/e2e-real.json` records the current completed workspace; `evidence/pilot/e2e-real-first-success.json` preserves the earlier successful run. The final event record shows project discovery, pipeline reads, draft creation, and draft writes from the model configured at the time, followed by separate browser actions for validation, apply, run, output inspection, and lineage verification. The client-generated UUID exactly matched the runtime `turn_id`, and the reviewed draft SHA exactly matched the applied target SHA.

Additional completed checks:

- `python3 tests/pilot_metamorphic.py` changed one synthetic source row, observed the expected aggregate change, restored the source, and recovered the baseline output.
- `python3 tests/pilot_native.py` loaded the completed workspace through native Webframe and verified the model/project binding, three-node graph, fresh three-row preview, and validation job.

Those checks use `pilot/workspace/`; they do not make another model request. The launcher-hardened source passes 63 discovered tests, 9 frontend contract checks, and 3 fixture checks: 75 checks in total. Ten of the 63 discovered tests cover fixed workspace selection, argument rejection, authority-file changes, extra pipeline definitions, symlink rejection, and selective Atlas-variable removal. The browser readiness regression records **Checking** → **Ready · verified** without exposing credential data; the native receipt independently proves the actual owned runtime ready on the selected project.

`evidence/pilot/e2e-package.json` records the rebuilt application check. Its manifest matches all eight packaged source files to the frozen source, the exact model and project are verified, the graph and preview load, and closing the native window stops the owned backend. Independent architecture review is **CLEAR** in `evidence/pilot/architect-review.md`. The pilot is verified; the tracked goal still awaits the root workflow's final state audit and completion transition.

## Test boundaries

Offline verification:

```sh
python3 -m unittest discover -s tests -v
python3 tests/frontend_pilot_checks.py
python3 -m unittest discover -s tests -p 'pilot_fixture_test.py' -v
python3 -m py_compile server.py engine_bridge.py agent_runtime.py agent_worker.py launch.py build_app.py tests/pilot_e2e.py
node --check app.js
```

The offline suite uses fake workers and temporary project copies for failure, identity, cancellation, API, and packaging tests. Those tests prove control behavior; they do not prove that the selected external model can complete the pipeline task.

Provider readiness proves exact model availability and function calling. It does not by itself prove the full draft-to-output workflow; the successful `tests/pilot_e2e.py` receipt supplies that separate evidence.

## Compatibility and limits

Set `SEEKNAL_STUDIO_AGENT_MODE=external` to use the legacy gateway proxy deliberately. External gateway health cannot prove which project it controls, so Studio treats that identity as unverified.

Agent and run history currently lasts only for the active Studio service session. The pilot does not provide production-data integration, a signed or self-contained installer, durable cross-restart sessions/history, token-by-token UI streaming, an LSP, or production deployment. The owned runtime requires network access (or a local Ollama server), an owner-only readable key file for hosted providers, and a successful tool-call probe before it becomes ready. The recorded acceptance evidence covers the one OpenAI-compatible endpoint used for the pilot; other providers are verified by the readiness probe, not by the pilot acceptance run.
