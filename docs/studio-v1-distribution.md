# Seeknal Studio v1 distribution contract

Seeknal Studio v1.0.0 is an unnotarized macOS application with no Developer ID
signature. It carries its own relocatable Seeknal 2.14.0 runtime instead of
pointing at the build checkout. Its bundled Webframe binary has only its
build-time ad-hoc signature.
The verified release target is macOS 26.2 on Apple silicon (`arm64`). Other macOS
versions and architectures remain unsupported until they receive equivalent
native acceptance coverage.

This artifact is useful for local development and controlled pilot work. It is
a bare `.app`, not a `.dmg` installer, an App Store package or a production
deployment. Running it on another Apple silicon Mac with macOS 15 or newer is
the design intent, but it has only been relocated and run on the machine that
built it.

## Required host software

Before building, the build host must provide:

- `uv` as a thin `arm64` Mach-O executable, found the same way Studio finds it
  or passed with `--uv`; the builder copies it into the bundle;
- a python-build-standalone CPython 3.11.11 tree for macOS `aarch64`. By
  default the builder uses uv's managed `cpython-3.11.11-macos-aarch64-none`
  (`uv python install 3.11.11`); `--python-build` selects another tree. A
  virtualenv or conda interpreter is refused;
- `requirements-runtime.lock.txt`, the hash-pinned 152-distribution lock for
  `seeknal==2.14.0`; and
- a thin `arm64` Mach-O Webframe executable at
  `../webframe-evaluation/bin/webframe`, or at the absolute path selected by
  `SEEKNAL_WEBFRAME`.

The builder does not read `.runtime/` and does not need the development runtime
that `runtime_setup.py` creates.

The bundle carries its runtime under `Contents/Resources/runtime`:

- `python/`: the standalone CPython tree with the 152 locked distributions
  installed directly into its `site-packages` (no virtualenv), precompiled as
  unchecked-hash bytecode; and
- `tools/`: a copy of `uv` and a `seeknal` shim.

`Contents/Resources/studio/.runtime/runtime-config.json` is a schema-2 config
of kind `bundled` whose paths are relative to the bundle. Inside an app bundle
the resolver requires that config to be valid and checks the Seeknal version,
the interpreter location, the lock SHA-256, and a digest and count of the
installed distributions. The digests must be 64 lowercase hex characters and
the count a positive integer; a malformed config is refused with a resolution
error. Any mismatch stops the launch. The app never falls
back to a checkout's `.runtime/venv` and rejects a `SEEKNAL_RUNTIME_PYTHON`
other than its own interpreter. See [the runtime guide](runtime-2.14.md).

The app is designed to need no Python, uv or Studio checkout on the host.
Python pipeline execution uses the bundled uv: Studio puts `tools/` first on
PATH, binds uv children to the bundled interpreter and sets
`UV_PYTHON_DOWNLOADS=never`, so a different system Python cannot silently
change ABI. The user's uv configuration and normal project governance
configuration remain intact. The AI pilot still reads its provider key from
`~/sumopod-ai-api-key` on the host.

## Launch environment

The app launcher (`Contents/MacOS/Seeknal Studio`), the `seeknal` shim and the
rewritten console scripts in the bundled `python/bin` are `#!/bin/sh -p`
scripts. Each one:

- unsets the Python variables that select code or paths (`PYTHONHOME`,
  `PYTHONPATH`, `PYTHONSTARTUP`, `PYTHONUSERBASE`, `PYTHONEXECUTABLE`,
  `PYTHONPLATLIBDIR`, `PYTHONINSPECT`, `PYTHONSAFEPATH`, `PYTHONWARNINGS`,
  `PYTHONBREAKPOINT`, `PYTHONPYCACHEPREFIX`, `PYTHONCASEOK`,
  `__PYVENV_LAUNCHER__` and `VIRTUAL_ENV`); the launcher also unsets
  `SEEKNAL_RUNTIME_PYTHON`, `SEEKNAL_SIGNAL`, `SEEKNAL_STUDIO_RUNTIME_CONFIG`
  and `SEEKNAL_WEBFRAME`, so an inherited setting cannot point the app at
  another runtime or Webframe;
- finds the bundle by resolving `$0` with `/bin/realpath` and trimming it with
  parameter expansion only, without `cd`, `pwd` or `dirname`; and
- relies on `-p`, which makes macOS `/bin/sh` (bash 3.2) ignore exported shell
  functions and `SHELLOPTS`.

`dash` rejects `-p`. On a Mac whose `/bin/sh` has been switched to dash, the
app, the shim and the console scripts therefore refuse to start. This has not
been tested on such a machine; only `/bin/dash -p` rejecting the option has been
checked.

Studio's child processes (pipeline jobs, the lint worker, the editor bridge and
the REPL) inherit only `PYTHONUNBUFFERED`, `PYTHONIOENCODING`, `PYTHONUTF8`,
`PYTHONDONTWRITEBYTECODE` and `PYTHONNOUSERSITE` from the `PYTHON*` family, and
never `__PYVENV_LAUNCHER__` or `VIRTUAL_ENV`. The agent worker gets a fixed
minimal environment. This also applies when Studio runs from a checkout (see
[the runtime guide](runtime-2.14.md#runtime-resolution)).

## Build

The builder refuses to replace an existing destination. Use a new output path
for each candidate:

```sh
python3 build_app.py \
  --output 'dist/candidates/Seeknal Studio-v1.0.0.app'
```

`--python-build`, `--uv` and `--uv-cache` select the CPython tree, the uv
executable and a uv cache directory. The uv cache always lives outside the
bundle; by default it is a temporary directory.

All required sources, the lock, uv, the CPython tree and Webframe are checked
before any candidate directory is created. The app is assembled in a sibling
temporary directory. The builder installs the lock with
`uv pip sync --require-hashes --no-build`, removes anything not in the lock,
verifies the staged runtime through the same resolver the app uses, and refuses
the build if the bundle contains a symlink, a bundled runtime binary requires a
macOS newer than 26.2, or a file embeds the staging, checkout or builder home
path outside two recorded exemptions. It moves the app into place only after it
is complete. An interrupted or failed build removes that temporary directory and
leaves an existing candidate untouched.

The bundle contains:

- the Studio backend, workers, UI, access controls and project lock modules;
- the source-only synthetic demo;
- the verified Webframe executable;
- the bundled runtime and its schema-2 runtime configuration; and
- `source-manifest.json` (`schema_version` 2, distribution
  `unsigned-bundled-runtime`), with v1 version, platform, architecture,
  dependency identity, SHA-256 hashes for every packaged source, a `runtime`
  block (CPython, uv, lock and distribution digests, runtime tree digest and
  file count, highest Mach-O minimum macOS) and `host_path_exemptions`.

The demo uses an explicit source-fixture allowlist. The builder rejects a
symlink in any allowed fixture and ignores every unrelated file, including
generated targets, `.seeknal` state, environment files, logs and caches. It does
not read or package provider keys, project credentials or user agent
configuration.

## Verification and limitations

Release acceptance must verify the candidate outside the source checkout,
compare its manifest to the final source, run the native edit/draft/run/preview
workflow and confirm that closing the window stops owned processes. A unit-test
pass or a successful build alone does not establish native acceptance.

`tests/studio_relocatable_runtime_e2e.py` is the acceptance harness for the
bundled runtime. It builds the app, copies it to another directory, launches the
copy with a temporary HOME, a PATH without uv or Python 3.11 and uv offline,
exercises edit/draft/apply/run/preview natively, confirms the bundle tree is
unchanged afterwards, and confirms that a bundle with one tampered distribution
refuses to launch.

The harness also has a `--hide-checkout-runtime` option, which renames the
checkout's `.runtime` away for the build and the session and restores it
afterwards. It must be run under an interpreter outside `.runtime`, such as
uv's managed standalone CPython. One run with this option has passed: the build
and the relocated app both worked with `.runtime` absent, its absence was
asserted after launch, after the native run and Python node, and after shutdown
and the tamper control, and the bundle tree digest was the same before and after
the session.

That run recorded `git_head` `d99efd3` with a dirty working tree (documentation
and the harness option above, then uncommitted), so it is not a clean commit-bound
receipt. A clean re-run is planned. All runs so far were on the build machine;
no second clean Mac has run the app.

The latest measured build is about 967 MB with 38,704 files, no symlinks and
381 Mach-O files. The highest minimum macOS among those Mach-O files is 15.0,
but `Info.plist` still declares `LSMinimumSystemVersion` 26.2. Nothing has been
run on a macOS release older than 26.2.

Known limitations of the bundled build:

- Builds are not byte-reproducible: two builds of the same source produced
  different runtime digests.
- Two files still contain the builder's home path, both recorded in the
  manifest's `host_path_exemptions`: comment lines in the lock file header and
  the Webframe binary.
- Gatekeeper behaviour for the bundled app has not been tested, including App
  Translocation paths, and neither has a launch through Finder/LaunchServices
  with an environment set by `launchctl setenv`.
- `ssh` (remote workspaces) and `osascript` (the folder picker) are located
  through the user's `PATH`, not by absolute path.
- A few Python variables that change behaviour but not code or paths, such as
  `PYTHONOPTIMIZE`, are not unset by the launcher and still reach the Studio
  server process.
- The resolver's integrity check compares distribution names and versions with
  the build, not file contents. A changed file that keeps its distribution's
  version is not detected.
- SSH remote workspaces have not been exercised from the bundled app; the live
  SSH acceptance ran on the earlier host-bound candidate.
- Because children keep only the `PYTHON*` allowlist above, a variable such as
  `PYTHON_DOTENV_DISABLED` set in the user's environment is dropped as well.

The v1 distribution makes no Developer ID signing, notarization, `.dmg`,
automatic-update, Windows or Linux installer promise, and supports macOS
`arm64` only. Cross-machine portability is the design intent for Apple silicon
Macs with macOS 15 or newer, but it is not promised: it has been shown only by
relocating the app on the build machine, not on a second clean machine. macOS
may display the standard warning for unsigned local applications. Any future
signed or installer-based distribution requires a new contract and matching
acceptance evidence.
