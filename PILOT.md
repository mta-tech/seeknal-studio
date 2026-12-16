# Seeknal Studio agent pilot

This pilot uses the real Seeknal agent and engine. `pilot/template/` is the
repeatable source-only fixture. `tests/pilot_e2e.py` recreates
`pilot/workspace/` from that template for every live run. The completed first
pilot remains openable at `pilot/` with its model-generated transform and real
output. The two CSV inputs are synthetic and contain six orders and three
customers; the source-only template intentionally contains no target transform.

Provider contract:

- The pilot uses the AI provider configured in Studio (Configuration → Owned
  local agent); Studio has no built-in provider, so configure one first.
- The credential file is read by the backend only.
- The model must pass the tool-call readiness probe; there is no fallback to
  another provider or model.

## Open the completed pilot

Double-click `Open Seeknal Pilot.command`, or run:

```sh
python3 open_pilot.py
```

This launcher always opens `pilot/workspace/`; it accepts no project argument.
It verifies the synthetic CSV fixture and removes only `ATLAS_API_URL` and
`ATLAS_PORTAL_URL` from the pilot child process so unrelated operator settings
cannot make this standalone fixture fail closed. The ordinary Studio launcher
and every other project retain their normal governance environment.

Acceptance sequence:

1. Recreate and start Studio on `pilot/workspace/`; verify owned-runtime project identity.
2. Submit the prompt through the browser and observe real tool events.
3. Confirm the agent produced only a draft and did not apply or run it.
4. Review the real diff, validate the exact draft, and explicitly apply it.
5. Explicitly run the pipeline from Studio.
6. Inspect the materialized Parquet output and compare it to
   `pilot/template/EXPECTED_OUTPUT.json`.
7. Verify lineage includes `transform.customer_value_pilot` with both sources.

Each script writes its receipt to `evidence/pilot/` on your machine. That
directory is not part of the repository, so run a script to get its receipt.
Receipts record the provider/model, tool names, file hashes, job IDs, output
values, and status, but never the API key or raw authorization headers.

- `tests/pilot_e2e.py`: the browser-submitted real model turn, exact
  client/runtime turn correlation, draft-only tool calls, reviewed/applied SHA,
  explicit run, three expected rows, and two lineage edges.
- `tests/pilot_metamorphic.py`: adds one synthetic paid order, checks that the
  aggregate changes as expected, then restores the source and the baseline.
- `tests/pilot_native.py`: loads the verified owned runtime, three-node graph,
  fresh three-row preview, and a successful validation in the actual Webframe.
- `tests/pilot_package.py`: checks the built `.app` against the source hashes,
  loads the completed project, and checks that its backend stops when the native
  window closes.

The scripts that need the agent stop at once when Studio has no AI provider
configured.
