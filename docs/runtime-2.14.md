# Seeknal 2.14 managed runtime

Seeknal Studio uses a Studio-owned, isolated runtime for the published Seeknal 2.14.0 distribution selected as the latest release for this upgrade. This is a local development runtime, not a global upgrade of the adjacent Signal repository.

## Create or resynchronize the runtime

Install `uv`, make a Python 3.11 or newer interpreter available, then run from the Studio root:

```sh
PYTHON_311="$(uv python find 3.11)"
python3 runtime_setup.py --python "$PYTHON_311"
python3 runtime_setup.py --check
```

The bootstrap script itself supports the macOS Python 3.9 interpreter. The interpreter passed with `--python` must satisfy Seeknal's Python 3.11 requirement. Do not invoke `.runtime/runtime_setup.py`; the script lives at the Studio root.

`runtime_setup.py` creates `.runtime/venv`, synchronizes `requirements-runtime.lock.txt` with required hashes, compiles the installed modules to bytecode (`uv pip sync --compile-bytecode`), and writes `.runtime/runtime-config.json`. The current lock resolves 154 distributions: the 152 recorded below plus `anthropic` and its dependency `docstring-parser`, added so the agent can use the Anthropic provider. The `--check` command is read-only and prints the selected interpreter, CLI, module origin, version, distribution version, provenance, and whether the installed modules have bytecode (`bytecode_compiled`, `modules_without_bytecode`); it exits 1 with a warning when they do not.

Bytecode matters because Studio runs its children with `PYTHONDONTWRITEBYTECODE=1`. Without precompiled modules every graph request cold-compiles Seeknal (about 50 s measured on a fresh clone, against about 6 s once bytecode exists) and can exceed the graph timeout. A runtime created before this change reports `bytecode_compiled: false`; rerun `python3 runtime_setup.py --python "$PYTHON_311"` to compile it in place. Remote SSH hosts compile their runtime the same way when it is first built.

## Runtime resolution

The default resolver reads `.runtime/runtime-config.json` and accepts only Seeknal 2.14.0. It verifies the installed distribution and importable module through the selected interpreter, requires the module and CLI to come from that interpreter's environment, and rejects a managed Python path that escapes the configured runtime root.

Studio's runtime children (pipeline jobs, the lint worker, the editor bridge and the REPL) inherit only an allowlist of Python variables: `PYTHONUNBUFFERED`, `PYTHONIOENCODING`, `PYTHONUTF8`, `PYTHONDONTWRITEBYTECODE` and `PYTHONNOUSERSITE`. Every other `PYTHON*` variable, `VIRTUAL_ENV` and `__PYVENV_LAUNCHER__` is dropped. This prevents an editable source checkout from shadowing the managed wheel. It applies in development mode too: a `PYTHONPATH`, `PYTHONWARNINGS` or similar variable set in the developer's shell no longer reaches jobs, and neither does `PYTHON_DOTENV_DISABLED`. A missing or invalid managed runtime is an error; Studio does not fall back to the editable Seeknal 2.12.0 checkout.

The following settings are explicit overrides:

| Setting | Selection |
| --- | --- |
| `SEEKNAL_RUNTIME_PYTHON` | Absolute path to a runtime Python interpreter |
| `SEEKNAL_STUDIO_RUNTIME_CONFIG` | Absolute path to another runtime configuration |
| `SEEKNAL_SIGNAL` | Legacy checkout override; selects `<checkout>/.venv/bin/python` |

Every override must independently resolve the published Seeknal 2.14.0 distribution. Seeknal 2.12.0 and other versions are rejected. `SEEKNAL_SIGNAL` remains available for deliberate compatibility work, but it is no longer runtime discovery or a default. These overrides apply only to the development runtime; inside the macOS app they are ignored or rejected (see [Runtime modes](#runtime-modes)).

## Verified provenance

The runtime receipt records:

| Property | Verified value |
| --- | --- |
| Seeknal distribution and CLI | `2.14.0` |
| Wheel | `seeknal-2.14.0-py3-none-any.whl` |
| Wheel SHA-256 | `a39b786ea8b310b13386030d72a3f0993e9047caa06a44eb3091a530ed870e1c` |
| Managed Python | `.runtime/venv/bin/python` (Python 3.11.4 in the recorded runtime) |
| Dependency set | 152 hash-locked distributions |
| Pydantic AI | `pydantic-ai-slim==1.107.9` |
| Pydantic Deep | `pydantic-deep==0.3.31` |
| System site packages | disabled |
| Provenance | `managed-pypi` |

See [`evidence/seeknal-2.14/runtime-receipt.json`](../evidence/seeknal-2.14/runtime-receipt.json) for the wheel and runtime identity and [`evidence/seeknal-2.14/runtime-freeze.txt`](../evidence/seeknal-2.14/runtime-freeze.txt) for the installed distribution snapshot.

The existing dirty Signal checkout and its editable Seeknal 2.12.0 virtual environment were preserved. The upgrade does not claim that repository or its virtual environment was upgraded. Compatibility changes remain in Studio: adapters handle Pydantic AI 1.107 streaming and native tool events, subprocesses bind to the lexical managed-venv interpreter, and readiness reports the actual SDK distribution and module origin. The installed Seeknal package source remains the published wheel baseline.

## Verify locally

Run compatibility checks through the managed interpreter and remove inherited Python path state:

```sh
python3 runtime_setup.py --check
.runtime/venv/bin/seeknal --version
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m unittest discover -s tests -p 'test_runtime_resolver.py' -v
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV -u __PYVENV_LAUNCHER__ .runtime/venv/bin/python -m unittest discover -s tests -p 'test_sdk214_compat.py' -v
```

The runtime-specific commands above pass 7 resolver tests and 5 SDK compatibility tests. The [independent final review](../evidence/seeknal-2.14/code-review.md) also records the broader 69-test scoped set, managed-runtime Pyright with zero errors and warnings, Ruff and compilation passing, and all 152 locked distributions compatible. The checks cover managed identity under a polluted `PYTHONPATH`, the real CLI draft/dry-run/apply/run path, the persistent REPL, agent event/tool compatibility, cancellation, and project rebind behavior.

The final deterministic browser acceptance passes 7/7 checks. It verifies the managed PyPI SDK identity, real YAML and Python CLI scaffolds, a three-row dry-run preview, exact apply, explicit run, persistent REPL results, a fresh worker nonce after the Apply fingerprint change, project-switch isolation, and unchanged canonical fixtures. See [`evidence/seeknal-2.14/e2e-receipt.json`](../evidence/seeknal-2.14/e2e-receipt.json).

One real provider turn was observed on managed Seeknal 2.14.0 before the final rebind delta and preserved in [`real-agent-turn-observation.json`](../evidence/seeknal-2.14/real-agent-turn-observation.json). The final run replayed that observed event shape to verify one answer, one terminal status, and stable scrolling without making another provider request. This proves deterministic UI handling of the real event shape; it does not claim a fresh full model turn after the final source hash.

## Runtime modes

Studio has two runtime modes. Whether Studio runs inside an app bundle is decided by where `runtime_resolver.py` sits, never by whether a config parses or by an environment variable:

| Mode | When | Runtime |
| --- | --- | --- |
| Development | Studio runs from a checkout | `.runtime/venv`, created by `runtime_setup.py` and selected by a schema-1 `.runtime/runtime-config.json` or the overrides above |
| Bundled | Studio sits at `<name>.app/Contents/Resources/studio` | `Contents/Resources/runtime/python`, selected by the app's schema-2 `Contents/Resources/studio/.runtime/runtime-config.json` |

Development-mode runtime selection is unchanged; only the child-environment allowlist described under [Runtime resolution](#runtime-resolution) is new. Outside an app bundle, a schema-2 config is accepted only when it sits in an app layout, which is how the builder verifies its staging tree.

In bundled mode the resolver accepts only the app's own config. It must be exactly schema 2 of kind `bundled`, with relative paths that stay inside `Contents/Resources`, no symlinks on the interpreter, `uv` or shim paths, and `uv` and the `seeknal` shim as regular executables in `runtime/tools`. The resolver then requires:

- an expected Seeknal version of 2.14.0, and the published 2.14.0 distribution reported by the bundled interpreter;
- the interpreter's prefix, executable and `seeknal` module inside the bundled `python/` tree;
- the SHA-256 of the packaged `requirements-runtime.lock.txt` to match the config; and
- the digest and count of installed distributions to match the values recorded at build time.

Both digests must be 64 lowercase hex characters and the count a positive integer; a malformed config is refused. The distribution digest covers names and versions, not file contents.

`SEEKNAL_SIGNAL` and `SEEKNAL_STUDIO_RUNTIME_CONFIG` are ignored, and a `SEEKNAL_RUNTIME_PYTHON` other than the bundled interpreter is rejected. A missing, unreadable or mismatched config stops the launch; the app never falls back to `.runtime/venv` or any other runtime. Bundled-mode children get the bundled `tools/` first on PATH, `UV_PYTHON` set to the bundled interpreter, `UV_PYTHON_DOWNLOADS=never`, `PYTHONDONTWRITEBYTECODE=1` and `PYTHONNOUSERSITE=1`, with `UV_SYSTEM_PYTHON` and `UV_BREAK_SYSTEM_PACKAGES` removed. The app's launcher is a compiled program that passes the bundled interpreter a filtered environment without the Python variables that select code or paths, the variables that select native code (`DYLD_*`, `LD_LIBRARY_PATH` and OpenSSL's) and the runtime-selection variables; the `seeknal` shim and console scripts are `#!/bin/sh -p` scripts that unset the same Python and native-code names. See the [distribution contract](studio-v1-distribution.md#launch-environment), including the dash trade-off for those scripts.

## Local macOS bundle boundary

`build_app.py` no longer points the app at `.runtime/venv`. It copies a python-build-standalone CPython 3.11.11 tree into `Contents/Resources/runtime/python`, installs the locked distributions straight into its `site-packages` with `uv pip sync --require-hashes --no-build`, adds `uv` and a `seeknal` shim under `Contents/Resources/runtime/tools`, and writes the schema-2 config. The source must be a standalone CPython; a virtualenv or conda interpreter is refused. See the [distribution contract](studio-v1-distribution.md) for prerequisites, flags and limits.

The earlier final package QA passed 2/2 checks on a host-bound build: the bundle manifest matched 12 packaged source files and `.runtime/runtime-config.json` to the frozen source, the native app launched the managed 2.14.0 backend, and closing the launcher stopped it. That receipt predates the bundled runtime and does not verify it. See [`package-receipt.json`](../evidence/seeknal-2.14/package-receipt.json) and the [13-entry bundle manifest](../evidence/seeknal-2.14/bundle-manifest.json).

Build only when `dist/Seeknal Studio.app` does not exist; the builder refuses to overwrite an existing bundle:

```sh
python3 build_app.py
open 'dist/Seeknal Studio.app'
```

The app is designed to run on another Apple silicon Mac without provisioning a runtime, but that has not been tested on a second machine. On the build machine, the relocatable-runtime harness has also built and run the app with the checkout's `.runtime` renamed away (`--hide-checkout-runtime`); the latest such run passed on a clean tree at commit `75056e1` (see the [distribution contract](studio-v1-distribution.md#verification-and-limitations)).

If the pinned CPython is absent, the builder names the missing tree and suggests `uv python install 3.11.11` or `--python-build`; if uv is not found, it asks for `--uv`.
