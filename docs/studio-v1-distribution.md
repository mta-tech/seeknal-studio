# Seeknal Studio v1 distribution contract

Seeknal Studio v1.0.0 is a macOS application for Apple silicon (`arm64`) that
carries its own relocatable Seeknal 2.14.0 runtime instead of pointing at the
build checkout. Every Mach-O file in it is signed ad-hoc with the hardened
runtime; it has no Developer ID signature and is not notarized. `build_app.py`
builds the `.app`; `build_dmg.py` can package that app into an unsigned disk
image.

The app declares `LSMinimumSystemVersion` 15.0, and the builder refuses any
bundled Mach-O file that requires a newer macOS. That minimum is declared, not
tested: every run so far was on the build machine, an Apple silicon Mac running
macOS 26.2. Nothing has run on macOS 15.x, and no second Mac has run the app or
the disk image.

This artifact is useful for local development and controlled pilot work. It is
not an App Store package or a production deployment, and the unsigned disk
image is for local acceptance on the build machine only; it is not to be
distributed.

## Required host software

Before building, the build host must provide:

- `uv` as a thin `arm64` Mach-O executable, found the same way Studio finds it
  or passed with `--uv`; the builder copies it into the bundle;
- a python-build-standalone CPython 3.11.11 tree for macOS `aarch64`. By
  default the builder uses uv's managed `cpython-3.11.11-macos-aarch64-none`
  (`uv python install 3.11.11`); `--python-build` selects another tree. A
  virtualenv or conda interpreter is refused;
- `requirements-runtime.lock.txt`, the hash-pinned 154-distribution lock for
  `seeknal==2.14.0`;
- a thin `arm64` Mach-O Webframe executable at
  `../webframe-evaluation/bin/webframe`, or at the absolute path selected by
  `SEEKNAL_WEBFRAME`;
- the Command Line Tools: `xcrun clang` compiles the app launcher and
  `/usr/bin/codesign` signs the bundle; and
- `/usr/bin/git`, whose HEAD and working-tree state the manifest records.

The builder does not read `.runtime/` and does not need the development runtime
that `runtime_setup.py` creates.

## Bundled runtime

The bundle carries its runtime under `Contents/Resources/runtime`:

- `python/`: the standalone CPython tree with the 154 locked distributions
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
configuration remain intact. The AI agent reads the key file the user configured
for their provider; the bundle contains none.

### Pruned runtime files

After the locked install and before bytecode, signing and sealing, the builder
deletes the reviewed `RUNTIME_PRUNE` list in `build_app.py`, so Gatekeeper's
first-launch scan has fewer files and Mach-O files to check. Paths are relative
to `Contents/Resources/runtime/python`, and `<sp>` is
`lib/python3.11/site-packages`:

| Removed | Why nothing Studio, Seeknal or a pipeline runs loads it |
| --- | --- |
| `<sp>/**/tests`, `<sp>/**/test` | package test suites, run only by pytest |
| `<sp>/numpy/_core/_*_tests.cpython-311-darwin.so` | numpy's compiled test helpers |
| `<sp>/pyarrow/_pyarrow_cpp_tests.cpython-311-darwin.so` | pyarrow's C++ test bindings |
| `lib/python3.11/lib-dynload/_testclinic.cpython-311-darwin.so` | CPython's Argument Clinic test module |
| `lib/python3.11/tkinter`, `idlelib`, `turtledemo`, `turtle.py`; `lib/tcl8.6`, `tcl8`, `tk8.6`, `itcl4.2.2`, `thread2.8.7`; `bin/idle3`, `bin/idle3.11` | Tk and IDLE: Studio's UI is Webframe and jobs are headless |
| `lib/python3.11/lib2to3`, `bin/2to3`, `bin/2to3-3.11` | the deprecated 2to3 converter |
| `share/man` | manual pages |

Whole distributions are never pruned: every `.dist-info` stays, so the
resolver's distribution digest and count are unchanged, and only the RECORD
rows naming deleted files are dropped. jedi's bundled type stubs under
`jedi/third_party` match the `test` rules and are kept. A rule that matches
nothing, a symlink or distribution metadata fails the build, so a CPython or
wheel upgrade forces the list to be reviewed. Kept on purpose: `python/include`
(uv builds sdists for Python nodes against it), package headers and Cython
sources, `*.pyi` stubs, `ensurepip` and `__pycache__`. The manifest records each
rule's path, file, byte and Mach-O counts under `runtime.pruned`.

## Launch environment

`Contents/MacOS/Seeknal Studio` is a compiled C program
(`packaging/macos/launcher/launcher.c`), built for `arm64` with a macOS 15.0
minimum by `packaging/macos/launcher/build_launcher.py`. Build paths are mapped
out of the binary, so the same sources compile to identical bytes in any
directory. The launcher:

- finds its own real path (`_NSGetExecutablePath` and `realpath`) and cuts it
  to `Contents`; it never reads `PATH` and never runs a shell;
- passes the bundled `python3.11` a filtered copy of its environment, built
  entry by entry so a repeated name or an entry without `=` cannot slip
  through. It drops:
  - the Python variables that select code or paths (`PYTHONHOME`,
    `PYTHONPATH`, `PYTHONSTARTUP`, `PYTHONUSERBASE`, `PYTHONEXECUTABLE`,
    `PYTHONPLATLIBDIR`, `PYTHONINSPECT`, `PYTHONSAFEPATH`, `PYTHONWARNINGS`,
    `PYTHONBREAKPOINT`, `PYTHONPYCACHEPREFIX`, `PYTHONCASEOK`,
    `__PYVENV_LAUNCHER__` and `VIRTUAL_ENV`);
  - the variables that select native code or what it loads: every `DYLD_*`
    variable, `LD_LIBRARY_PATH`, `OPENSSL_CONF`, `OPENSSL_MODULES`,
    `OPENSSL_ENGINES` and `SSLKEYLOGFILE`;
  - `SEEKNAL_RUNTIME_PYTHON`, `SEEKNAL_SIGNAL`, `SEEKNAL_STUDIO_RUNTIME_CONFIG`
    and `SEEKNAL_WEBFRAME`, so an inherited setting cannot point the app at
    another runtime or Webframe; and
  - the shell variables the earlier `#!/bin/sh -p` launcher kept from its
    children (`SHELLOPTS`, `BASHOPTS`, `PS4`, `BASH_ENV`, `ENV`, `CDPATH`,
    `GLOBIGNORE` and exported functions, `BASH_FUNC_*`);
- sets `PYTHONDONTWRITEBYTECODE=1` and `PYTHONNOUSERSITE=1`, then execs
  `python3.11 -E -s -B Contents/Resources/studio/launch.py` with its arguments,
  minus any `-psn_*` process serial number; and
- fails closed with a message on stderr.

dyld itself ignores and removes `DYLD_*` for a process signed with the hardened
runtime, so for the signed app the launcher's own `DYLD_` filter is a second
line; it is the one that applies when the app is built unsigned for debugging.
The tests run the compiled launcher both ways and check that none of these
variables reaches the interpreter.

The `seeknal` shim and the rewritten console scripts in the bundled
`python/bin` remain `#!/bin/sh -p` scripts. They unset the same Python and
native-code names, find the runtime by resolving `$0` with `/bin/realpath` and
trimming it with parameter expansion only, and rely on `-p`, which makes macOS
`/bin/sh` (bash 3.2) ignore exported shell functions and `SHELLOPTS`. They do
not need the `DYLD_` prefix: macOS purges `DYLD_*` whenever it starts the
SIP-protected `/bin/sh`. `build_app.py`'s `UNSET_PYTHON_ENV`, `UNSET_NATIVE_ENV`,
`UNSET_NATIVE_PREFIXES` and `UNSET_RUNTIME_SELECTION` are the one source for
both the scripts and the launcher's generated `launcher_env.h`.

`dash` rejects `-p`. On a Mac whose `/bin/sh` has been switched to dash, the
shim and the console scripts therefore refuse to start; the app launcher no
longer depends on `/bin/sh`. This has not been tested on such a machine; only
`/bin/dash -p` rejecting the option has been checked.

Studio's child processes (pipeline jobs, the lint worker, the editor bridge and
the REPL) inherit only `PYTHONUNBUFFERED`, `PYTHONIOENCODING`, `PYTHONUTF8`,
`PYTHONDONTWRITEBYTECODE` and `PYTHONNOUSERSITE` from the `PYTHON*` family, and
never `__PYVENV_LAUNCHER__` or `VIRTUAL_ENV`. The agent worker gets a fixed
minimal environment. This also applies when Studio runs from a checkout (see
[the runtime guide](runtime-2.14.md#runtime-resolution)).

## Start-up and the default project

The first start of a new build is slow: macOS scans the bundle before its code
first runs (see [Gatekeeper's first-launch scan](#gatekeepers-first-launch-scan)),
and the first imports read cold files. `launch.py` therefore opens the Webframe
window at once on a private local page that carries no secret. The page says
"Starting Seeknal Studio…" and, after 5 seconds, "Preparing Seeknal Studio for
first use…" with the elapsed time, then switches to Studio as soon as the
service proves it holds the launch's secret. A local service gets 180 seconds
to start (a remote workspace 60); past that, or if the service exits, the
window shows the error and names the service log under
`~/Library/Logs/Seeknal Studio/`. Closing the window while Studio prepares
stops the service and quits; closing it while an SSH workspace is still
connecting stops that session before any gateway starts. If Webframe itself
exits with a non-zero status or crashes, the launcher says so on stderr and
exits 1. An exit 0 within 2 seconds of opening is only noted on stderr: it
cannot be told from a deliberate close, because Webframe exits 0 when it is
asked to close once its handler is installed, about 0.3 seconds after start.

Without `--project`, the app opens the last project or, failing that, its demo.
The demo inside the bundle is a read-only template: the app copies it once to
`~/Library/Application Support/Seeknal Studio/Demo` (in a private directory,
copied under a temporary name and renamed into place) and opens that copy. An
existing copy is used as it is and never refreshed, also by a newer app,
because it holds the user's edits and run outputs; delete the folder to get a
fresh copy on the next launch. Studio refuses to open any project inside an
application bundle, including a remembered path to the bundle's own demo, and
refuses a location it cannot check (for example under an unreadable directory).

## Build

The builder refuses to replace an existing destination. Use a new output path
for each candidate:

```sh
python3 build_app.py \
  --output 'dist/candidates/Seeknal Studio-v1.0.0.app'
```

`--python-build`, `--uv` and `--uv-cache` select the CPython tree, the uv
executable and a uv cache directory. The uv cache always lives outside the
bundle; by default it is a temporary directory. `--sign-identity`, `--bundle-id`,
`--entitlements-dir` and `--no-hardened-runtime` are described under
[Signing](#signing).

All required sources, the lock, uv, the CPython tree, Webframe, the launcher
recipe, clang, the icon and the entitlements are checked before any candidate
directory is created. The app is assembled in a sibling temporary directory.
The builder installs the lock with `uv pip sync --require-hashes --no-build`,
removes anything not in the lock, prunes the runtime, writes bytecode, verifies
the staged runtime through the same resolver the app uses, compiles the
launcher, and refuses the build if the bundle contains a symlink, any bundled
Mach-O file requires a macOS newer than 15.0, or a file embeds the staging,
checkout or builder home path outside two recorded exemptions. It then signs
every nested Mach-O file, loads every signed library in the signed interpreter,
writes `source-manifest.json`, seals the bundle, verifies the signatures and
resolves the signed runtime once more. It moves the app into place only after
all of that passes. An interrupted or failed build removes the temporary
directory and leaves an existing candidate untouched.

The bundle contains:

- the Studio backend, workers, UI, access controls and project lock modules;
- the source-only synthetic demo template;
- the compiled launcher, the placeholder icon and the verified Webframe
  executable;
- the bundled runtime and its schema-2 runtime configuration; and
- `source-manifest.json`, described [below](#source-manifest).

The demo uses an explicit source-fixture allowlist. The builder rejects a
symlink in any allowed fixture and ignores every unrelated file, including
generated targets, `.seeknal` state, environment files, logs and caches. It does
not read or package provider keys, project credentials or user agent
configuration.

## Signing

By default (`--sign-identity -`) the builder signs ad-hoc with the hardened
runtime. It signs every Mach-O file on its own, inside out: libraries first,
then helper executables, then the bundle, whose signature covers the main
executable and writes `Contents/_CodeSignature/CodeResources` over everything
else. `--deep` is never used to sign, so each file gets the identifier and
entitlements chosen for its role:

| Role | Identifier | Entitlements (`packaging/macos/entitlements`) |
| --- | --- | --- |
| Main executable (the bundle) | the bundle id | `launcher.plist`: none |
| `runtime/python/bin/python`, `python3`, `python3.11` | `<bundle id>.python` | `python.plist`: `com.apple.security.cs.disable-library-validation` and `com.apple.security.cs.allow-jit` |
| `runtime/tools/uv` | `<bundle id>.uv` | `uv.plist`: none |
| `studio/bin/webframe` | `<bundle id>.webframe` | `webframe.plist`: none |
| Libraries and other executables | codesign's default | none |

Only the interpreter opts out of library validation, because Python nodes load
wheels from the user's uv cache that this build never signed, and only it may
map `MAP_JIT` memory, which JIT compilers in such wheels allocate. Under the
hardened runtime without `allow-jit`, `mmap(MAP_JIT)` fails with `EINVAL`.
ctypes and cffi callbacks need neither entitlement (libffi uses prebuilt
trampolines). The acceptance proves exactly these two paths: the signed
interpreter maps, writes and runs `MAP_JIT` code, and runs libffi callbacks. A
JIT compiler that instead makes ordinary anonymous memory executable with
`mprotect` (some llvmlite and numba versions) would also need
`com.apple.security.cs.allow-unsigned-executable-memory`. That entitlement is not
granted, and no such compiler has been tested in the bundled interpreter. The builder refuses entitlements files that grant
`com.apple.security.get-task-allow`, that give the interpreter less than both
entitlements, or that give either to another role.

The release bundle id is `tech.mta.seeknal.studio`, the builder's default.
Builds are signed ad-hoc with it until a Developer ID exists. The guard is still
in place: while the bundle id is the former placeholder
`dev.seeknal.studio.unsigned`, or any of its `.`- or `-`-separated components is
`unsigned`, `local` or `placeholder`, the builder accepts only ad-hoc signing or
`--sign-identity none`. Changing the bundle id after release resets the privacy
(TCC) grants and LaunchServices state keyed to it, and the codesign designated
requirement changes. Studio's own data under
`~/Library/Application Support/Seeknal Studio` is keyed by name and is
unaffected. Earlier ad-hoc builds used `dev.seeknal.studio.unsigned`; installing
the new build over or alongside one is a one-time change of TCC and
LaunchServices identity, and Studio's data is unaffected. The kind of a real
identity is read from its certificate name (`Developer ID Application:`,
`Apple Development:`, `Apple Distribution:` or other), and only a Developer ID
signature gets a secure timestamp. `--sign-identity none` and
`--no-hardened-runtime` exist for debugging only and are recorded in the
manifest; the distribution name then reads `unsigned-bundled-runtime`.

After nested signing the signed interpreter loads every signed library
(`dlopen` with `RTLD_LOCAL`) in one process under the hardened runtime. This
proves that the libraries load, not that their signatures are valid: the
interpreter has `disable-library-validation`. A library that fails counts at
once, except for one failure caused by load order alone: libgcc_s opened first
hides `___emutls_get_address` from scipy's libgfortran, so a failure naming that
symbol is retried alone in a fresh process and recorded under
`signing.dlopen.load_order_retried` when it loads. After the seal,
`codesign --verify --strict --deep` checks every signature, and each helper's
identifier, hardened-runtime flag and entitlements are compared with the table
above.

## Source manifest

`Contents/Resources/studio/source-manifest.json` has `schema_version` 2 and:

- `studio_version`, `bundle_id`, `distribution` (`unsigned-adhoc-bundled-runtime`
  for the default build), `platform` (`macOS 15.0+`), `verified_on` (the build
  machine's macOS), `architecture`, `seeknal_version` and `runtime_provenance`;
- `git`: the build checkout's `head` and whether its tree was `dirty`, or null
  outside a git checkout;
- `sources` and `demo_sources`: SHA-256 of every packaged source and demo file;
- `runtime_config_sha256` and `icon_sha256`;
- `webframe_input_sha256` (the Webframe binary the build was given) and
  `webframe_packaged_sha256` (the packaged copy after signing);
- `launcher`: compiler, SDK version, architecture, minimum macOS, the SHA-256 of
  `launcher.c` and of the generated `launcher_env.h`, and `compiled_sha256`;
- `bundle_max_macho_minos` and `bundle_macho_file_count` over the whole bundle;
- `signing`: identity kind, hardened runtime, timestamp, number of signed files,
  the SHA-256 of each entitlements file, and `dlopen` (libraries checked and
  `load_order_retried`);
- `runtime`: CPython, uv, lock and distribution digests, interpreter, libpython
  and uv digests, the runtime tree digest and file count, the highest Mach-O
  minimum macOS, bytecode mode, the console scripts rewritten and `pruned`; and
- `host_path_exemptions`.

The digests describe different moments, and the manifest cannot describe the
final main executable. `launcher.compiled_sha256` is the compiler's output
before any signing: sealing the bundle re-signs the main executable and binds
`Info.plist` and `CodeResources` into it after the manifest is written. The
runtime digests (`python_sha256`, `libpython_sha256`, `uv_sha256`, `tree_sha256`)
and `webframe_packaged_sha256` are taken after nested signing, so they describe
the shipped bytes; the seal changes none of those files. The disk-image
manifest records the sealed app: its tree digest and the main executable's code
directory hash (`app.signing.cdhash`).

## Disk image

```sh
python3 build_dmg.py --app 'dist/candidates/Seeknal Studio-v1.0.0.app' \
  --output-dir /path/to/installers
```

`build_dmg.py` creates a fixed-size read-write HFS+ image (`GPTSPUD` layout,
sized from the app's `du` plus 20% and 64 MB), attaches it privately, copies the
app with `ditto` and adds an `/Applications` link, checks that the volume holds
exactly those two entries (ignoring `.fseventsd` and `.Trashes`, which macOS may
add) and that the copied app's tree digest equals the source app's, detaches it,
converts it to a compressed read-only image (`ULFO` by default; `UDZO` and
`ULMO` with `--format`), runs `hdiutil verify` and checks the format. Every tool
runs by its absolute `/usr/bin` path. The outputs are the `.dmg`, its `.sha256`
and a `.manifest.json` in `--output-dir` (default `dist/installers`, never under
`dist/candidates` or `evidence/studio-v1`); none of them ever overwrites an
existing file. The image is not byte-reproducible (volume UUIDs and
timestamps); its content is, through the app tree digest.

The image is named `Seeknal-Studio-<version>-arm64-unsigned-<head12>.dmg`, with
`-dirty` before `.dmg` when the app was built from a tree with uncommitted
changes. Name and manifest label come from the app's own `git` record, not from
the checkout that runs `build_dmg.py`. The packager refuses an app that records
no git state, one built from another HEAD than the checkout's, one whose source
hashes differ from the checkout's files, and, without `--allow-dirty`, an app
built from a dirty tree or packaging from one. The image and the app inside it
are not signed or notarized, and the manifest says so.

## Verification and limitations

Release acceptance must verify the candidate outside the source checkout,
compare its manifest to the final source, run the native edit/draft/run/preview
workflow and confirm that closing the window stops owned processes. A unit-test
pass or a successful build alone does not establish native acceptance.

`tests/studio_relocatable_runtime_e2e.py` is the acceptance harness for the
bundled runtime. It builds the app (or takes `--app`, optionally `--in-place`),
copies it to another directory, checks that the app's signed interpreter is
hardened with `allow-jit` and can map, write and run `MAP_JIT` code and run
ctypes callbacks, launches the copy with a temporary HOME, a PATH without uv or
Python 3.11 and uv offline, exercises edit/draft/apply/run/preview natively,
confirms the bundle tree is unchanged afterwards, and confirms that a bundle
with one tampered distribution refuses to launch.

The harness also has a `--hide-checkout-runtime` option, which renames the
checkout's `.runtime` away for the build and the session and restores it
afterwards. It must be run under an interpreter outside `.runtime`, such as
uv's managed standalone CPython. Runs with this option have passed: the build
and the relocated app both worked with `.runtime` absent, its absence was
asserted after launch, after the native run and Python node, and after shutdown
and the tamper control, and the bundle tree digest was the same before and after
the session. The latest such run recorded `git_head` `75056e1` with a clean
working tree, before the launcher, signing and disk-image work described here.

`tests/studio_dmg_e2e.py` builds the app (or takes `--app`), packages it with
`build_dmg.py`, and on the mounted read-only image checks the volume, the app's
tree digest and `codesign --verify --strict --deep`. It then times the first
launch from the image through the preparing window to a ready service, closes
the window while the service is still preparing and checks that nothing of the
app keeps running, runs the relocatable harness in place on the image, launches
with the default demo twice (fresh, and with the bundle's demo remembered),
copies the app as a user would drag it to Applications, times that copy's first
launch and runs the relocatable harness on it, assesses a quarantined copy with
`syspolicy_check` and `spctl`, and launches the copy through LaunchServices
(`open -n`). `--allow-dirty` passes through to `build_dmg.py`;
`--allow-unsigned-app` records instead of requires a passing `codesign --verify`.
Outputs stay in the run's output directory; receipts are not stored in this
repository.

### Gatekeeper's first-launch scan

The first execution of code macOS has not seen before blocks in the kernel
while syspolicyd and XProtect scan the whole bundle; no app code runs during the
scan, so the preparing window appears only after it. The verdict is then cached
per code identity. All of the following was measured on the build machine only
(Apple silicon, macOS 26.2, the app on an external volume), with the ad-hoc
signed app:

- After the runtime was pruned, three launches of fresh copies took a median
  of about 21 seconds to the window from a plain folder (17.0 to 23.0 s) and
  about 30 seconds from a mounted ULFO image (18.9 to 39.3 s). Before pruning
  the medians were about 29 and 51 seconds.
- The last disk-image acceptance run before the review fixes recorded 39.2
  seconds to the window from the read-only image (a 35.4 s scan), 22.3 seconds
  for the copy in an Applications folder (19.4 s) and 0.2 seconds for a second,
  cached execution. The service itself was ready about 0.7 seconds after the
  window opened.
- The run after the review fixes (a fresh build from commit `4c47f36` with
  uncommitted changes, so its image is named `...-4c47f3662c86-dirty.dmg`)
  passed every step and recorded 38.9 seconds to the window from the read-only
  image (a 35.5 s scan), 24.2 seconds for the Applications copy (21.1 s) and
  0.2 seconds cached; the service was ready 0.7 to 0.8 seconds after the window.
  In both relocatable runs the signed interpreter ran `MAP_JIT` code and ctypes
  callbacks. The same check on an earlier build without `allow-jit` failed the
  `MAP_JIT` mapping with `EINVAL` while its ctypes callbacks still worked.

The scan time varies with the medium and with what else the machine is doing; a
signed and notarized build has not been measured. A quarantined copy is
rejected by `spctl` and `syspolicy_check` as unsigned and unnotarized, which
the acceptance records; it fails on a "damaged" verdict, which would mean the
image broke the seal.

### Known limitations

- Builds are not byte-reproducible: two builds of the same source produced
  different runtime digests.
- Two files still contain the builder's home path, both recorded in the
  manifest's `host_path_exemptions`: comment lines in the lock file header and
  the Webframe binary.
- The app is signed ad-hoc only. On another Mac, Gatekeeper is expected to
  refuse a downloaded (quarantined) copy until the user approves it in System
  Settings; App Translocation of such a copy has not been tested, and neither
  has a launch with an environment set by `launchctl setenv`.
- `ssh` (remote workspaces) and `osascript` (the folder picker) are located
  through the user's `PATH`, not by absolute path.
- A few Python variables that change behaviour but not code or paths, such as
  `PYTHONOPTIMIZE`, are not unset by the launcher and still reach the Studio
  server process.
- The resolver's integrity check compares distribution names and versions with
  the build, not file contents, so a changed file that keeps its
  distribution's version is not detected at launch. The bundle's seal covers
  every file and `codesign --verify --strict --deep` detects such a change, but
  the app does not run that check itself.
- SSH remote workspaces have not been exercised from the bundled app; the live
  SSH acceptance ran on the earlier host-bound candidate.
- Because children keep only the `PYTHON*` allowlist above, a variable such as
  `PYTHON_DOTENV_DISABLED` set in the user's environment is dropped as well.

The v1 distribution makes no Developer ID signing, notarization,
automatic-update, Windows or Linux installer promise, and supports macOS
`arm64` only. Cross-machine portability is the design intent for Apple silicon
Macs with macOS 15 or newer, but it is not promised: it has been shown only by
relocating the app and running it from a disk image on the build machine, not on
a second machine. Any signed, notarized or publicly distributed image requires a
new contract and matching acceptance evidence.
