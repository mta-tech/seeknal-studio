#!/usr/bin/env python3
"""Refuse SQL that a project's names have changed into something else.

Seeknal puts file names, connection names, hosts and table names into SQL text
without escaping them, and DuckDB runs every statement in a string. A crafted
name could so read any file of the user and send it away. These wrappers check
the text at the last moment, before DuckDB sees it. A draft's own query is not
judged by its text, as one SELECT can do the same; it runs without network or
files.
"""

from __future__ import annotations

from pathlib import Path
import re
import tempfile
from typing import Any

# A complete string or quoted identifier, with quotes doubled inside.
_QUOTED = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*\"""")
_INSTALL_AND_LOAD = re.compile(r"INSTALL \w+; LOAD \w+;")
_ICEBERG = r"\(TYPE ICEBERG, ENDPOINT \?, AUTHORIZATION_TYPE \?(?:, TOKEN \?)?\)"
_S3_SETTING = r"SET s3_\w+ = (?:\?|false)"

# Everything Seeknal's SQL REPL sends while it registers a project. Recheck
# this when Seeknal's version changes; a new shape is refused, not run.
_REGISTRATION = re.compile(
    r"CREATE (?:OR REPLACE )?VIEW \? AS SELECT \* FROM (?:read_parquet\(\?\)|\?)"
    r"|SELECT table_name FROM information_schema\.tables WHERE table_schema = \?"
    r"|ATTACH \? AS \? \(TYPE postgres, READ_ONLY\)"
    rf"|ATTACH \? AS (?:\w+|\?) {_ICEBERG}"
    rf"|(?:INSTALL|LOAD) \w+|{_S3_SETTING}"
)
# What it sends to check a draft, apart from the draft's own query.
_DRAFT_STATEMENTS = {
    "ATTACH": re.compile(rf"ATTACH \? AS \w+ (?:\(TYPE sqlite\)|\(TYPE postgres, READ_ONLY\)|{_ICEBERG})"),
    "CREATE": re.compile(r"CREATE OR REPLACE VIEW \w+ AS SELECT \* FROM (?:read_\w+\(\?\)|\w+)"),
    "LOAD": re.compile(r"(?:INSTALL|LOAD) \w+"),
    "SET": re.compile(_S3_SETTING),
}
# Seeknal's own read of the one file a source draft names.
_ONE_FILE = re.compile(r"SELECT \* FROM read_(?:parquet|csv_auto|json_auto)\('((?:[^']|'')*)'\) LIMIT \d+")
_VIEW_OF_FILE = re.compile(r"CREATE OR REPLACE VIEW \w+ AS SELECT \* FROM read_\w+\('((?:[^']|'')*)'\)")
_QUERY = re.compile(r"\s*(?:SELECT|WITH|FROM|PIVOT|UNPIVOT|\()", re.IGNORECASE)
# With a database attached the network has to stay open, so a query may only
# read one table of it and cannot combine that with a local file.
_ONE_TABLE = re.compile(r"SELECT \* FROM (?:postgres_query\(\?, \?\)|(?:\w+|\?)(?:\.(?:\w+|\?))*)")


class UnsafeProjectSQL(ValueError):
    """A name in the project changes the SQL around it."""

    def __init__(self) -> None:
        super().__init__("refused: a name or value in this project changes the SQL around it")


def _shape(sql: str) -> str:
    return _QUOTED.sub("?", sql)


def _local_file(literal: str) -> str:
    """The path in a SQL string, which must name one existing file.

    It must be absolute, as a project can hold a folder named ``http:``, and
    DuckDB reads ``*`` and ``?`` as a pattern even when such a file exists.
    """
    path = literal.replace("''", "'")
    if not Path(path).is_absolute() or "*" in path or "?" in path or not Path(path).is_file():
        raise UnsafeProjectSQL()
    return path


class _Guarded:
    """A DuckDB connection that checks each text before it runs."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def _check(self, sql: Any) -> Any:
        """The text to run instead of *sql*; raises when it is not allowed."""
        raise NotImplementedError

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        return self._connection.execute(self._check(query), *args, **kwargs)

    def _refuse(self, *_args: Any, **_kwargs: Any) -> Any:
        raise UnsafeProjectSQL()

    # Other ways to run SQL text; Seeknal does not use them here.
    executemany = sql = query = from_query = _refuse

    def __enter__(self) -> "_Guarded":
        return self

    def __exit__(self, *_error: Any) -> None:
        self._connection.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


class RegistrationConnection(_Guarded):
    """Allows only the statements that register a project in the SQL REPL."""

    def _check(self, sql: Any) -> Any:
        if not isinstance(sql, str) or _REGISTRATION.fullmatch(_shape(sql)) is None:
            raise UnsafeProjectSQL()
        return sql


class DraftConnection(_Guarded):
    """Runs a draft's query without network or files, and what prepares it.

    The inputs Seeknal registers are loaded into tables first, as the query may
    not open any file. Allowing it a folder or an input's path does not hold: a
    link in the folder leads out of it, and DuckDB lets a query also write to
    an allowed path. The user's stored DuckDB secrets are left out, as DuckDB
    adds them to connections by itself.

    Without *own_query* the draft has no SQL of its own, and Seeknal may also
    read the one file it names, which can be outside the project.
    """

    def __init__(self, connection: Any, *, own_query: bool = True) -> None:
        super().__init__(connection)
        self._own_query = own_query
        self._attached = False
        self._sealed = False
        # DuckDB's own choice is .tmp in the project, which can be a link. The
        # query can use this folder, so nothing else may be in it.
        self._temporary = tempfile.TemporaryDirectory(prefix="seeknal-studio-")
        connection.execute("SET temp_directory = ?", [self._temporary.name])
        # An empty folder: switching stored secrets off breaks the extensions.
        connection.execute("SET secret_directory = ?", [str(Path(self._temporary.name) / "secrets")])

    def _seal(self) -> None:
        if self._sealed:
            return
        # Also stops loading extensions; neither can be switched back on.
        self._connection.execute("SET enable_external_access = false")
        self._connection.execute("SET lock_configuration = true")
        self._sealed = True

    def _check(self, sql: Any) -> Any:
        import duckdb

        if not isinstance(sql, str):
            raise UnsafeProjectSQL()
        if _INSTALL_AND_LOAD.fullmatch(sql):
            return sql
        statements = duckdb.extract_statements(sql)
        if len(statements) != 1:
            raise UnsafeProjectSQL()
        kind = statements[0].type.name
        shape = _shape(sql)
        if kind in {"SELECT", "MULTI"}:
            # MULTI is a PIVOT, also one inside another statement such as COPY.
            if self._attached:
                allowed = _ONE_TABLE.fullmatch(shape) is not None
            else:
                allowed = _QUERY.match(sql) is not None
                source = None if self._own_query else _ONE_FILE.fullmatch(sql)
                if source is not None:
                    _local_file(source[1])
                elif allowed:
                    self._seal()
        else:
            pattern = _DRAFT_STATEMENTS.get(kind)
            allowed = pattern is not None and pattern.fullmatch(shape) is not None
        if not allowed:
            raise UnsafeProjectSQL()
        if kind == "ATTACH":
            self._attached = True
        view = _VIEW_OF_FILE.fullmatch(sql)
        if view is not None:
            _local_file(view[1])
            return sql.replace(" VIEW ", " TABLE ", 1)
        return sql


def guard_repl_registration(repl: type) -> None:
    """Make Seeknal's REPL class register projects through the guard."""
    register = repl._auto_register_project  # type: ignore[attr-defined]

    def guarded(self: Any) -> None:
        connection = self.conn
        self.conn = RegistrationConnection(connection)
        try:
            register(self)
        finally:
            self.conn = connection

    repl._auto_register_project = guarded  # type: ignore[attr-defined]
