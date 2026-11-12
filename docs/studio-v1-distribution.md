# Seeknal Studio v1 distribution contract

Seeknal Studio v1.0.0 is an unnotarized, host-bound macOS application with no
Developer ID signature. Its bundled Webframe binary has only its build-time
ad-hoc signature.
The verified release target is macOS 26.2 on Apple silicon (`arm64`). Other macOS
versions and architectures remain unsupported until they receive equivalent
native acceptance coverage.

This artifact is useful for local development and controlled pilot work on the
machine that builds it. It is not a portable installer, an App Store package or
a production deployment.

## Required host software

Before building, the host must provide:

- the Studio-managed Python environment selected by
  `.runtime/runtime-config.json`;
- the published `seeknal` distribution at exactly version 2.14.0 in that
  environment; and
- a thin `arm64` Mach-O Webframe executable at
  `../webframe-evaluation/bin/webframe`, or at the absolute path selected by
  `SEEKNAL_WEBFRAME`.

Prepare and verify the managed runtime with:

```sh
PYTHON_311="$(uv python find 3.11)"
python3 runtime_setup.py --python "$PYTHON_311"
python3 runtime_setup.py --check
```

The bundle copies the runtime configuration but not the Python environment. Its
launcher records the verified managed interpreter's absolute path. Moving the
application to a host without that same runtime path is unsupported and fails
closed during launch.

Python pipeline execution also requires `uv`. Studio discovers the existing
user installation without reordering PATH and binds uv children to the verified
managed interpreter, so a different system Python cannot silently change ABI.
Normal project governance configuration remains intact.

## Build

The builder refuses to replace an existing destination. Use a new output path
for each candidate:

```sh
python3 build_app.py \
  --output 'dist/candidates/Seeknal Studio-v1.0.0.app'
```

All required sources, the runtime identity and Webframe are checked before any
candidate directory is created. The app is assembled in a sibling temporary
directory and moved into place only after it is complete. An interrupted or
failed build removes that temporary directory and leaves an existing candidate
untouched.

The bundle contains:

- the Studio backend, workers, UI, access controls and project lock modules;
- the source-only synthetic demo;
- the verified Webframe executable;
- the external-runtime configuration; and
- `source-manifest.json`, with v1 version, platform, architecture, dependency
  identity and SHA-256 hashes for every packaged source.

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

The v1 distribution makes no Developer ID signing, notarization, automatic-update,
cross-machine portability, Windows or Linux installer promise. macOS may display
the standard warning for unsigned local applications. Any future portable or
signed distribution requires a new contract and matching acceptance evidence.
