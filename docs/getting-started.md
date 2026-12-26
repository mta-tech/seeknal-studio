# Getting started with Seeknal Studio (browser mode)

This guide runs Seeknal Studio from a source checkout and uses it in your web browser. It covers setup, the included demo project, the AI agent, Atlas-governed projects, and remote SSH workspaces.

## Prerequisites

- macOS or Linux. Windows is not supported.
- `git`.
- [`uv`](https://docs.astral.sh/uv/) on your `PATH` (or in `~/.local/bin`).
- Python 3.11.5 or a newer 3.11 for the managed runtime. Install it with uv if you do not have it:

  ```sh
  uv python install '>=3.11.5,<3.12'
  ```

- Any `python3` (3.9 or newer) to run the setup and launch scripts.
- A Chromium-based browser, Firefox or Safari.

Browser mode does not need the Webframe binary that the desktop window uses.

## Install

```sh
git clone https://github.com/mta-tech/seeknal-studio.git
cd seeknal-studio
python3 runtime_setup.py --python "$(uv python find '>=3.11.5,<3.12')"
```

`runtime_setup.py` creates `.runtime/venv`, installs the 153 hash-locked distributions including Seeknal 2.14.0, and compiles them to bytecode. The first run takes about 4 to 6 minutes, most of it downloading packages; later runs reuse the cache.

Check the result at any time:

```sh
python3 runtime_setup.py --check
```

It prints the runtime identity and `"bytecode_compiled": true`. If it reports `false` (a runtime created by an older checkout), run the install command again.

## Start Studio

```sh
python3 launch.py --browser
```

Studio starts a local service on `127.0.0.1`, prints its details, and opens the workbench in your default browser:

```text
Seeknal Studio: http://127.0.0.1:<port>
Project: …
Service log: …
Access link file: …/access-url
```

Keep the terminal open while you work. Press **Ctrl+C** in it to stop Studio.

Options:

- `--project /absolute/path/to/project` opens a specific Seeknal project (a directory with `seeknal_project.yml`). Without it, Studio opens the last project you used, or the included demo.
- `--no-open` (with `--browser`) starts the service without opening a tab. Open the link stored in the **Access link file** yourself, on the same machine: `open "$(cat <access link file>)"` on macOS, or paste it into the browser.
- `--port <n>` picks the loopback port; by default Studio chooses a free one.

## Trust a project

The first time you open a project, Studio asks **Do you trust this project?** and shows its folder. A project's files can run code with your account, connect to servers and use your saved logins, so select **Trust and open** only if you know who made it. Until then, Studio uses nothing in the project. To look at the files first, use another editor.

Studio remembers the answer for that folder and does not ask again when files change, also not after `git pull`. To take it back, select **Configuration → Workspace → Stop trusting this project**. Studio does not ask about the demo that comes with it.

## Open the demo and run the pipeline

The first launch opens the included `demo/` project (`commerce_analytics`), which uses synthetic CSV data.

The first graph load after setup can take 20–45 seconds while the operating system's file caches warm up (measured on a fresh clone on an external disk); later loads take a few seconds. The agent's first readiness check in a session takes about 10–30 seconds.

1. The **Graph** view shows the pipeline's sources and transforms. Select a node to see its dependencies, then open its definition in **YAML**.
2. Use **Run pipeline** to execute it. Progress and output appear in **Logs**.
3. Select a node after the run to preview its materialized rows, or open the **SQL REPL** and select **Start REPL** to query the outputs (`.tables`, `.schema <table>`).

Edits to a pipeline file go through **Dry run changes** and then **Save changes**; drafts go through **Dry run** and **Apply draft**. Neither starts a run on its own.

## Project settings (`seeknal_studio.yml`)

Runs use the project's own `profiles.yml` (passed as `--profile`) when the project has one. A run in which any node fails to write to its materialization target ends as **failed**. Those nodes show ✕ "not written" in the graph, even though Seeknal itself reports them as successful. Job logs redact passwords, credentials in connection URLs, and secret-named values from the project's `.env` and `profiles.yml`.

A project can add an optional `seeknal_studio.yml` next to `seeknal_project.yml`:

```yaml
editable:            # extra files Studio may open and save (plain Save, no dry run)
  - config/*.yaml
  - lib/**/*.py
  - tests/**/*.py
pii_columns:         # values masked in node previews and SQL REPL results
  - customer_name
  - phone
```

- `editable` globs use `*` and `?` within one folder name, `[...]`, and `**` as a whole path segment. They add only `.yml`, `.yaml` and `.py` files. Some files are never added, whatever the glob says: `.env*`, `profiles*`, names containing `secret` or `credential`, `target/`, `.seeknal/`, `.git/`, virtualenvs, symlinks, and files outside the project. Edits to these files mark outputs stale, like pipeline edits.
- `pii_columns` masks columns by name. A SQL alias (`SELECT phone AS p`) or a nested STRUCT field is not masked, so treat masking as protection against accidental exposure, not as an access control. With `pii_columns` set, dry runs of Python drafts validate the schema only, so no preview rows reach the job log.
- The agent reads and searches only Studio's scope: pipeline files, drafts and the `editable` files. Run outputs, data files and secrets are never read.
- A malformed file is reported in the status bar and ignored. `seeknal_studio.yml` stays openable, so you can fix it in Studio.

## Configure the AI agent

Open **Configuration** in the activity rail and find **Owned local agent**.

Studio has no built-in AI provider: the agent stays **Setup required**, and nothing contacts a provider, until you save one. You need your own key (or a local Ollama server).

1. Choose a **Provider** preset:

   | Preset | What you need |
   | --- | --- |
   | OpenAI | An OpenAI API key. Leave the base URL empty for api.openai.com. |
   | Anthropic | An Anthropic API key; base URL optional (for a proxy). |
   | Google Gemini | A Gemini API key. No base URL. |
   | Ollama (local) | A running Ollama server (default `http://localhost:11434/v1`) and a model that supports tool calling. No key. |
   | Custom OpenAI-compatible | The endpoint's `/v1` base URL and its key. |

2. Adjust **Model** and **Base URL** if needed. A base URL must use `https` unless it points at this machine (`localhost`, `127.0.0.1`).
3. Put the key, and nothing else, in a file only you can read, and enter its path in **API key file**:

   ```sh
   mkdir -p ~/.config/seeknal-studio
   printf '%s' 'paste-your-key-here' > ~/.config/seeknal-studio/openai-api-key   # or use an editor
   chmod 600 ~/.config/seeknal-studio/openai-api-key
   ```

   The file must be a regular file (not a symlink), mode `600`, at most 4 KB, and contain only the key on one line. Studio reads it only in its backend; the key never reaches the browser, status responses, or logs. Prefer an editor over `printf` if your shell history is shared.

4. Select **Save & verify**. Studio checks that the model answers with a tool call and that the agent is bound to the open project. This usually takes 10–30 seconds; a slow or local model can take up to 2 minutes. The agent panel then shows **Ready · verified** with the provider and model. If the new settings fail verification, they are not saved and Studio restores the previous ones.

Settings (without the key) are saved in `~/Library/Application Support/Seeknal Studio/agent.json`; Studio uses that same path on Linux.

In the agent panel, choose **Ask** (questions about the pipeline), **Build pipeline** (creates drafts in `.seeknal/drafts` for you to review) or **Edit tab** (suggests a change to the open file). The agent never applies or runs anything itself.

## Atlas-governed projects

If a project is governed by Atlas, log in before running it:

```sh
.runtime/venv/bin/seeknal auth login
.runtime/venv/bin/seeknal auth status
```

Set the Atlas address yourself. If all your projects are governed, save it once:

```sh
.runtime/venv/bin/seeknal auth config set --api-url https://atlas.example.com
```

A saved address applies to every project you open, including the demo. If only some of your projects are governed, set it in the shell you start Studio from instead:

```sh
export ATLAS_API_URL=https://atlas.example.com
```

Studio does not take the Atlas address, login settings or, when you use Atlas, a proxy from a project's `.env`, because your Atlas login would be sent there. If that is the only place with an address, Run and Validate stop and say so.

When an Atlas address is set and your Atlas session has expired, runs fail closed (they stop instead of running ungoverned). Log in again. For a project that is not governed, start Studio from a shell without `ATLAS_API_URL`; a saved address has to be removed from `~/.config/seeknal/atlas.json` first.

## Remote SSH workspaces

To run a project on another machine, open **Configuration → Workspaces → Add workspace**, set **Location** to **SSH remote host**, and enter `user@host` (or an `~/.ssh/config` alias) and the remote project directory.

- Studio connects with your existing SSH keys (no passwords).
- The host needs `python3` and `uv`. On first open Studio uploads its backend to `~/.cache/seeknal-studio/` on the host and builds the same pinned runtime there.
- Pipeline jobs, the graph, the SQL REPL and the agent run on the host. The agent's key file and settings are the host's, so put the key file on the host.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| The first graph load is slow | Expected right after setup: 20–45 s while caches warm, then a few seconds. |
| The graph shows "Seeknal bridge timed out during graph" | The runtime lacks bytecode. Run `python3 runtime_setup.py --python "$(uv python find '>=3.11.5,<3.12')"`, check `--check` reports `"bytecode_compiled": true`, then select **Retry** in the graph. |
| The browser shows `403 Open Seeknal Studio from the app` | The tab has no Studio session. Open the link from the printed **Access link file** (it changes on every launch), in the same browser. Allow cookies for `127.0.0.1`. |
| `cannot listen on 127.0.0.1:<port>` | Another process uses that port. Omit `--port`, or choose another one. |
| `Seeknal SDK 2.14.0 runtime is unavailable` | Run the install command again; `--check` shows what is missing. |
| The agent stays **Unavailable** | Read the error in **Configuration → Owned local agent**: usually the key file path or permissions (`chmod 600`), the model name, or the base URL. |
| Anything else | Read the service log printed as **Service log**: `~/Library/Logs/Seeknal Studio/studio-<port>.log` on macOS, `~/.local/state/seeknal-studio/studio-<port>.log` on Linux. |

## Known limitations

- Browser mode is for a machine where you are the only user. Browsers send the Studio cookie to every `127.0.0.1` port, so another local user's web server could capture it. The one-time bootstrap link can also appear in your browser history; it stops working when Studio exits. See [Local access token](../README.md#local-access-token).
- Windows is not supported.
- Agent and run history last only while the Studio service runs.
