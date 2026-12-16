from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "pilot" / "workspace"
sys.path.insert(0, str(ROOT))

from runtime_resolver import resolve_runtime  # noqa: E402
from repl_service import ReplService  # noqa: E402
from repl_worker import _load_project_environment  # noqa: E402

RUNTIME = resolve_runtime()
PYTHON = RUNTIME.python


def wait_for(predicate, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last and last.get("status", last.get("state")) not in {"queued", "starting", "running"}:
            return last
        time.sleep(0.05)
    raise AssertionError(f"timed out; last value: {last}")


def require_snapshot(value: dict | None) -> dict:
    assert value is not None
    return value


@unittest.skipUnless(PYTHON.is_file(), "Seeknal virtualenv is unavailable")
class CredentialNameTests(unittest.TestCase):
    """Credential-named variables never reach the SQL REPL, whoever they belong to."""

    ENVIRONMENT = {
        "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "SEEKNAL_PROJECT": "commerce",
        "ACME_API_KEY": "acme-secret", "MY_GATEWAY_TOKEN": "gateway-secret", "BILLING_APIKEY": "b",
        "SERVICE_SECRET": "s", "WAREHOUSE_PASSWORD": "w", "VENDOR_ACCESS_KEY": "v",
        "ATLAS_API_URL": "https://atlas.example.test", "ATLAS_API_TOKEN": "atlas-session",
        "AWS_ACCESS_KEY_ID": "AKIA", "AWS_SECRET_ACCESS_KEY": "aws-secret", "LAKEKEEPER_TOKEN": "catalog",
        "PG_PASSWORD": "profile-password", "STORE_SECRET_KEY": "profile-store", "PG_PASS": "profile-pass",
        "VENDOR_SECRET_KEY": "v", "SIGNING_PRIVATE_KEY": "v", "VENDOR_KEY": "v", "SMTP_PASS": "v",
        "SMTP_PASSWD": "v", "SSH_PASSPHRASE": "v", "API_KEY": "v", "TOKEN": "v", "PASSWORD": "v",
        # Interpolated by the profile below, but not to connect to data.
        "XAI_API_KEY": "v", "XAI_KEY": "v", "VENDOR_APIKEY": "v", "VENDOR_API_TOKEN": "v", "HF_TOKEN": "v",
        "MISTRAL_TOKEN": "v", "SEEKNAL_REPORT_API_KEY": "v", "SEEKNAL_PUBLISH_TOKEN": "v",
        # Plural, numbered and joined forms.
        "VENDOR_API_KEYS": "v", "VENDOR_API_KEY_2": "v", "VENDOR_APITOKEN": "v", "VENDOR_SECRETKEY": "v",
        "SEEKNAL_API_TOKENS": "v", "VENDOR_PAT": "v", "VENDOR_CREDENTIALS": "v", "VENDOR_PWD": "v",
        "AWS_BEARER_TOKEN_BEDROCK": "v", "VENDOR_API_SECRET": "v", "VENDOR_API_SECRET_KEY": "v",
        "VENDOR_API_KEY_PROD": "v", "VENDOR_API_ACCESS_TOKEN": "v", "VENDOR_API_KEY_SECRET": "v", "VENDOR_CLIENTSECRET": "v",
        "KEYCLOAK_CLIENT_SECRET": "v",
        # Connection secrets in the other forms Seeknal accepts.
        "BARE_PASSWORD": "profile-bare", "PG_PASSWORD_2": "profile-second", "SOURCE_DSN_SECRET": "registry-dsn",
        "PGPASSWORD": "driver", "MYSQL_PWD": "driver", "API_DB_PASSWORD": "profile-api-db",
        # Not credentials, although the names contain one.
        "KEYSPACE": "events", "TOKENIZER": "simple", "COMPASS": "north", "API_ACCESS_LOG": "on",
    }
    PROFILE = """\
connections:
  warehouse: {password: "${PG_PASSWORD}", fallback: "${PG_PASS:none}", secret_key: "${ STORE_SECRET_KEY }"}
  other: {password: "$BARE_PASSWORD", fallback: "${PG_PASSWORD_2}", extra: "${API_DB_PASSWORD}"}
assistant:
  keys: ["${XAI_API_KEY}", "${XAI_KEY}", "${VENDOR_APIKEY}", "${VENDOR_API_TOKEN}", "${HF_TOKEN}", "${MISTRAL_TOKEN}",
         "$VENDOR_API_KEYS", "${VENDOR_API_SECRET}", "${VENDOR_API_SECRET_KEY}", "${AWS_BEARER_TOKEN_BEDROCK}",
         "${VENDOR_API_KEY_PROD}", "${VENDOR_API_ACCESS_TOKEN}", "${VENDOR_API_KEY_SECRET}",
         "${KEYCLOAK_CLIENT_SECRET}"]
publish:
  default: {api_key: "${SEEKNAL_REPORT_API_KEY}", token: "${SEEKNAL_PUBLISH_TOKEN}"}
"""
    # Seeknal reads these itself: Atlas governance, S3, the Iceberg catalog,
    # and the connection secrets the project's profile interpolates.
    KEPT = {"LANG", "SEEKNAL_PROJECT", "ATLAS_API_URL", "ATLAS_API_TOKEN", "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY", "LAKEKEEPER_TOKEN", "PG_PASSWORD", "PG_PASS", "STORE_SECRET_KEY",
            "BARE_PASSWORD", "PG_PASSWORD_2", "API_DB_PASSWORD", "SOURCE_DSN_SECRET", "PGPASSWORD", "MYSQL_PWD",
            "KEYSPACE", "TOKENIZER", "COMPASS", "API_ACCESS_LOG"}
    STRIPPED = set(ENVIRONMENT) - KEPT - {"PATH"}

    def project(self, directory: str) -> Path:
        project = Path(directory) / "project"
        shutil.copytree(PILOT, project)
        (project / "profiles.yml").write_text(self.PROFILE)
        # Seeknal reads the registry here as well as in the project root.
        (project / "seeknal" / "seeknal_agent.yml").write_text("sources:\n  wh:\n    dsn_env: SOURCE_DSN_SECRET\n")
        return project

    def test_service_child_environment_strips_credential_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = ReplService(self.project(directory), PYTHON, ROOT / "repl_worker.py", lambda: dict(self.ENVIRONMENT), threading.Lock())
            child = service._child_environment()
        self.assertFalse(self.STRIPPED & set(child), sorted(self.STRIPPED & set(child)))
        self.assertTrue(self.KEPT <= set(child), sorted(self.KEPT - set(child)))
        self.assertIn("PATH", child)

    def test_worker_dotenv_and_inherited_environment_strip_credential_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = self.project(directory)
            (project / ".env").write_text("".join(f"{name}={value}\n" for name, value in self.ENVIRONMENT.items() if name != "PATH"))
            names = set(self.ENVIRONMENT) - {"PATH"}
            with patch.dict(os.environ, {"MY_GATEWAY_TOKEN": "inherited"}, clear=False):
                for name in names - {"MY_GATEWAY_TOKEN"}:
                    os.environ.pop(name, None)
                _load_project_environment(project)
                self.assertFalse(self.STRIPPED & set(os.environ))
                expected = {name for name in self.KEPT if not name.startswith("ATLAS_")}
                self.assertEqual(set(), expected - set(os.environ))
                for name in names:
                    os.environ.pop(name, None)

    def test_worker_strips_inherited_credentials_without_a_project_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = self.project(directory)
            (project / ".env").unlink(missing_ok=True)
            inherited = {name: value for name, value in self.ENVIRONMENT.items() if name != "PATH"}
            with patch.dict(os.environ, inherited, clear=False):
                _load_project_environment(project)
                self.assertEqual(set(), self.STRIPPED & set(os.environ))
                self.assertEqual(set(), self.KEPT - set(os.environ))

    def test_seeknal_does_not_load_the_dotenv_again_behind_the_filter(self) -> None:
        # Seeknal's CLI module loads .env from the working directory or a
        # parent when it is imported, so this needs a real worker process.
        script = """
import json, os, sys
import repl_worker
worker = repl_worker.Worker()
worker.initialize({"project_path": os.getcwd()})
worker.query("SELECT 1 AS n")
assert "seeknal.cli.main" in sys.modules
print("NAMES " + json.dumps(sorted(os.environ)))
"""
        values = {name: value for name, value in self.ENVIRONMENT.items() if name != "PATH" and not name.startswith("ATLAS_")}
        for location in ("project", "parent"):
            with self.subTest(location=location), tempfile.TemporaryDirectory() as directory:
                project = self.project(directory)
                target = project if location == "project" else project.parent
                (target / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))
                environment = {"PATH": "/usr/bin:/bin", "HOME": directory, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
                result = subprocess.run(
                    [str(PYTHON), "-c", script], cwd=project, env=environment,
                    capture_output=True, text=True, timeout=90,
                )
                self.assertEqual(0, result.returncode, result.stderr[-2000:])
                line = next(line for line in result.stdout.splitlines() if line.startswith("NAMES "))
                names = set(json.loads(line.removeprefix("NAMES ")))
                self.assertEqual(set(), self.STRIPPED & names)
                if location == "project":
                    self.assertEqual(set(), (self.KEPT & set(values)) - names)
                else:
                    self.assertEqual(set(), set(values) & names, "a parent folder's .env was read")

    def test_profile_connections_still_receive_their_password(self) -> None:
        # Seeknal skips a connection it cannot interpolate without an error,
        # so check what reaches the connection string, not only the names.
        script = """
import os
import seeknal.connections.postgresql as postgresql
import repl_worker
def record(config):
    print("PASSWORD " + config.password)
    raise RuntimeError("recorded; no connection is opened")
postgresql.build_attach_string = record
repl_worker.Worker().initialize({"project_path": os.getcwd()})
"""
        for label, reference, linked in (
            ("braces", "${PG_PASSWORD}", False), ("bare", "$PG_PASSWORD", False), ("symlinked profile", "${PG_PASSWORD}", True),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                project = self.project(directory)
                (project / "seeknal" / "seeknal_agent.yml").unlink()
                profile = project / "profiles.yml"
                profile.unlink()
                target = project.parent / "shared-profile.yml" if linked else profile
                target.write_text(
                    "connections:\n  wh: {type: postgresql, host: 127.0.0.1, user: u, database: d, "
                    f'password: "{reference}"}}\n'
                )
                if linked:
                    profile.symlink_to(target)
                (project / ".env").write_text("PG_PASSWORD=synthetic-password\n")
                result = subprocess.run(
                    [str(PYTHON), "-c", script], cwd=project, capture_output=True, text=True, timeout=90,
                    env={"PATH": "/usr/bin:/bin", "HOME": directory, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"},
                )
                self.assertEqual(0, result.returncode, result.stderr[-2000:])
                self.assertIn("PASSWORD synthetic-password", result.stdout)

class ReplServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lock = threading.Lock()
        self.seen_environment: list[Path] = []

        def environment_factory(project: Path) -> dict[str, str]:
            self.seen_environment.append(Path(project))
            return {
                "HOME": os.environ.get("HOME", ""),
                "OPENAI_API_KEY": "must-not-reach-worker",
                "SEEKNAL_STUDIO_CONTROL_FILE": "/private/control.json",
                "SEEKNAL_STUDIO_CONTROL_NONCE": "private-control-nonce",
                "SEEKNAL_STUDIO_BASELINE_RECEIPT": "/private/receipt.json",
                "SEEKNAL_STUDIO_BASELINE_NONCE": "private-baseline-nonce",
                "SEEKNAL_STUDIO_PROJECTS_FILE": "/private/projects.json",
                "SEEKNAL_GATEWAY_URL": "https://gateway.private.test",
                "SEEKNAL_GATEWAY_TOKEN": "private-gateway-token",
                "SEEKNAL_PROJECT_PATH": "/private/host-project",
                "WAREHOUSE_DSN": "postgresql://reader@db/warehouse",
                "ATLAS_API_URL": "https://atlas.example.test",
            }

        self.service = ReplService(
            PILOT,
            PYTHON,
            ROOT / "repl_worker.py",
            environment_factory,
            self.lock,
        )

    def tearDown(self) -> None:
        self.service.close()

    def start_ready(self) -> dict:
        self.service.start()
        status = wait_for(self.service.status)
        self.assertEqual(status["state"], "ready", status)
        return status

    def execute(self, sql: str) -> dict:
        query = self.service.execute(sql)
        result = wait_for(lambda: self.service.get(query["query_id"]))
        self.assertEqual(result["status"], "succeeded", result)
        return result

    def test_real_repl_persists_and_queries_pilot_outputs(self) -> None:
        status = self.start_ready()
        first = self.execute("SELECT count(*) AS n FROM orders")
        second = self.execute("SELECT sum(amount) AS total FROM orders WHERE status = 'paid'")
        self.assertEqual(first["rows"], [[6]])
        self.assertGreater(second["rows"][0][0], 0)
        self.assertEqual(first["generation"], second["generation"])
        self.assertEqual(status["generation"], first["generation"])
        self.assertEqual(self.seen_environment, [PILOT])

    def test_tables_schema_invalid_sql_and_bounded_rows(self) -> None:
        tables = self.execute(".tables")
        names = {row[0] for row in tables["rows"]}
        self.assertIn("orders", names)
        self.assertIn("customer_value_pilot", names)
        schema = self.execute(".schema orders")
        self.assertEqual(schema["kind"], "schema")
        self.assertIn("order_id", {row[0] for row in schema["rows"]})

        rejected = self.service.execute("DROP TABLE orders")
        rejected = wait_for(lambda: self.service.get(rejected["query_id"]))
        self.assertEqual(rejected["status"], "failed")
        self.assertIn("read-only", rejected["error"])

        bounded = self.execute("SELECT range AS n FROM range(1000)")
        self.assertEqual(bounded["row_count"], 500)
        self.assertTrue(bounded["truncated"])

    def test_single_statement_terminator_strings_and_comments_are_parser_safe(self) -> None:
        self.start_ready()
        terminated = self.execute(
            "SELECT order_id, customer_id, amount, status "
            "FROM orders ORDER BY order_id;"
        )
        self.assertGreater(terminated["row_count"], 0)
        literal = self.execute("SELECT ';' AS marker;")
        self.assertEqual(literal["rows"], [[";"]])
        commented = self.execute("SELECT 1 AS n /* internal ; remains a comment */;")
        self.assertEqual(commented["rows"], [[1]])
        trailing_comment = self.execute("SELECT 2 AS n; -- trailing ; comment")
        self.assertEqual(trailing_comment["rows"], [[2]])

        multiple = self.service.execute("SELECT 1; SELECT 2")
        multiple = wait_for(lambda: self.service.get(multiple["query_id"]))
        self.assertEqual(multiple["status"], "failed")
        self.assertIn("one SQL statement", multiple["error"])

    def test_reload_changes_generation_and_close_reaps_worker(self) -> None:
        before = self.start_ready()["generation"]
        self.service.reload()
        after = wait_for(self.service.status)
        self.assertEqual(after["state"], "ready", after)
        self.assertGreater(after["generation"], before)
        process = self.service._process
        assert process is not None
        self.service.close()
        self.assertIsNotNone(process.poll())
        self.assertEqual(self.service.status()["state"], "stopped")

    def test_run_change_requires_reload_and_marks_old_results_historical(self) -> None:
        import duckdb

        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            shutil.copytree(PILOT, project)
            service = ReplService(
                project,
                PYTHON,
                ROOT / "repl_worker.py",
                lambda: {"HOME": os.environ.get("HOME", "")},
                threading.Lock(),
            )
            try:
                service.start()
                ready = wait_for(service.status)
                self.assertFalse(ready["needs_reload"])
                old = service.execute("SELECT count(*) AS n FROM orders")
                old = wait_for(lambda: service.get(old["query_id"]))
                self.assertTrue(old["current"])

                output = project / "target" / "intermediate" / "transform_refresh_probe.parquet"
                escaped = str(output).replace("'", "''")
                connection = duckdb.connect(":memory:")
                try:
                    connection.execute(f"COPY (SELECT 42 AS answer) TO '{escaped}' (FORMAT PARQUET)")
                finally:
                    connection.close()
                state_path = project / "target" / "run_state.json"
                state = json.loads(state_path.read_text())
                state["run_id"] = "refresh_probe_run"
                state["nodes"]["transform.refresh_probe"] = {
                    "status": "success",
                    "metadata": {"intermediate_path": str(output)},
                }
                state_path.write_text(json.dumps(state))

                stale_status = service.status()
                self.assertTrue(stale_status["needs_reload"])
                self.assertEqual(stale_status["bound_run_id"], ready["bound_run_id"])
                self.assertEqual(stale_status["current_run_id"], "refresh_probe_run")
                old_snapshot = require_snapshot(service.get(old["query_id"]))
                self.assertTrue(old_snapshot["historical"])
                self.assertFalse(old_snapshot["current"])

                rejected = service.execute("SELECT * FROM refresh_probe")
                rejected = wait_for(lambda: service.get(rejected["query_id"]))
                self.assertEqual(rejected["status"], "failed")
                self.assertEqual(rejected["error_code"], "reload_required")

                service.reload()
                refreshed = wait_for(service.status)
                self.assertFalse(refreshed["needs_reload"])
                tables = service.execute(".tables")
                tables = wait_for(lambda: service.get(tables["query_id"]))
                self.assertEqual(tables["status"], "succeeded", tables)
                self.assertIn("refresh_probe", {row[0] for row in tables["rows"]})
                self.assertEqual(tables["run_id"], "refresh_probe_run")
                self.assertTrue(tables["current"])
            finally:
                service.close()

    def test_execution_waits_for_shared_lock_and_can_cancel_queued_query(self) -> None:
        self.start_ready()
        self.lock.acquire()
        try:
            query = self.service.execute("SELECT 1 AS n")
            time.sleep(0.1)
            pending = require_snapshot(self.service.get(query["query_id"]))
            self.assertEqual(pending["status"], "queued")
            cancelled = require_snapshot(self.service.cancel(query["query_id"]))
            self.assertEqual(cancelled["status"], "cancelled")
        finally:
            self.lock.release()
        time.sleep(0.1)
        final = require_snapshot(self.service.get(query["query_id"]))
        self.assertEqual(final["status"], "cancelled")

    def test_running_query_cancellation_restarts_clean_worker(self) -> None:
        before = self.start_ready()["generation"]
        query = self.service.execute("SELECT sum(i) FROM range(1000000000000) AS values(i)")
        deadline = time.monotonic() + 10
        current: dict = {}
        while time.monotonic() < deadline:
            current = require_snapshot(self.service.get(query["query_id"]))
            if current["status"] == "running":
                break
            time.sleep(0.02)
        else:
            self.fail(f"query did not enter running state: {current}")
        cancelled = require_snapshot(self.service.cancel(query["query_id"]))
        self.assertEqual(cancelled["status"], "cancelled")
        recovered = self.execute("SELECT 1 AS n")
        self.assertEqual(recovered["rows"], [[1]])
        self.assertGreater(recovered["generation"], before)

    def test_oversized_input_and_provider_credentials_are_rejected_or_isolated(self) -> None:
        with self.assertRaisesRegex(ValueError, "too large"):
            self.service.execute("SELECT '" + ("x" * 100_001) + "'")
        child = self.service._child_environment()
        self.assertNotIn("OPENAI_API_KEY", child)
        for name in (
            "SEEKNAL_STUDIO_CONTROL_FILE",
            "SEEKNAL_STUDIO_CONTROL_NONCE",
            "SEEKNAL_STUDIO_BASELINE_RECEIPT",
            "SEEKNAL_STUDIO_BASELINE_NONCE",
            "SEEKNAL_STUDIO_PROJECTS_FILE",
            "SEEKNAL_GATEWAY_URL",
            "SEEKNAL_GATEWAY_TOKEN",
            "SEEKNAL_PROJECT_PATH",
        ):
            self.assertNotIn(name, child)
        self.assertEqual(child["WAREHOUSE_DSN"], "postgresql://reader@db/warehouse")
        self.assertEqual(child["ATLAS_API_URL"], "https://atlas.example.test")

    def test_only_selected_project_dotenv_is_loaded_without_provider_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / ".env").write_text(
                "WAREHOUSE_DSN=postgresql://reader:secret@db/warehouse\n"
                "ATLAS_API_URL=https://atlas.project.example.test\n"
                "OPENAI_API_KEY=must-not-load\n"
                "SEEKNAL_ASK_MODEL=must-not-load\n"
                "SEEKNAL_STUDIO_CONTROL_FILE=/private/control.json\n"
                "SEEKNAL_STUDIO_CONTROL_NONCE=private-control-nonce\n"
                "SEEKNAL_STUDIO_BASELINE_RECEIPT=/private/receipt.json\n"
                "SEEKNAL_STUDIO_BASELINE_NONCE=private-baseline-nonce\n"
                "SEEKNAL_STUDIO_PROJECTS_FILE=/private/projects.json\n"
                "SEEKNAL_GATEWAY_URL=https://project-gateway.private.test\n"
                "SEEKNAL_GATEWAY_TOKEN=project-gateway-token\n"
                "SEEKNAL_PROJECT_PATH=/private/project-override\n"
            )
            with patch.dict(
                os.environ,
                {
                    "SEEKNAL_STUDIO_CONTROL_FILE": "/inherited/private-control.json",
                    "SEEKNAL_GATEWAY_URL": "https://inherited-gateway.private.test",
                    "SEEKNAL_GATEWAY_TOKEN": "inherited-gateway-token",
                    "SEEKNAL_PROJECT_PATH": "/inherited/private-project",
                },
                clear=False,
            ):
                os.environ.pop("WAREHOUSE_DSN", None)
                os.environ.pop("ATLAS_API_URL", None)
                os.environ.pop("OPENAI_API_KEY", None)
                os.environ.pop("SEEKNAL_ASK_MODEL", None)
                _load_project_environment(project)
                self.assertEqual(
                    os.environ["WAREHOUSE_DSN"],
                    "postgresql://reader:secret@db/warehouse",
                )
                # Only the user chooses where their Atlas login is sent.
                self.assertNotIn("ATLAS_API_URL", os.environ)
                self.assertNotIn("OPENAI_API_KEY", os.environ)
                self.assertNotIn("SEEKNAL_ASK_MODEL", os.environ)
                for name in (
                    "SEEKNAL_STUDIO_CONTROL_FILE",
                    "SEEKNAL_STUDIO_CONTROL_NONCE",
                    "SEEKNAL_STUDIO_BASELINE_RECEIPT",
                    "SEEKNAL_STUDIO_BASELINE_NONCE",
                    "SEEKNAL_STUDIO_PROJECTS_FILE",
                    "SEEKNAL_GATEWAY_URL",
                    "SEEKNAL_GATEWAY_TOKEN",
                    "SEEKNAL_PROJECT_PATH",
                ):
                    self.assertNotIn(name, os.environ)


if __name__ == "__main__":
    unittest.main()
