"""Advisory diagnostics for Seeknal pipeline files open in the Studio editor.

Pure analysis only: YAML, SQL and Python are parsed, never executed. Seeknal is
not imported, user Python is never imported, no SQL is run and nothing is
written. Positions are LSP-style 0-based line/character offsets into the editor
buffer.
"""

from __future__ import annotations

import ast
import bisect
import collections
import difflib
import gc
import hashlib
import itertools
import json
import logging
import os
import re
import stat
import time
from pathlib import Path

import yaml

SOURCE = "seeknal-studio"
ERROR, WARNING, INFO = 1, 2, 3
INDEX_FILE_LIMIT = 300_000
INDEX_COUNT_LIMIT = 2_000
INDEX_BYTES_LIMIT = 20_000_000
YAML_NODE_LIMIT = 100_000  # nodes after alias expansion; larger buffers are not analysed
MAX_DIAGNOSTICS = 200
INFER_BUDGET = 40  # upstream schemas inferred per lint
INFER_DEPTH = 12
MESSAGE_LIMIT = 500
VALUE_LIMIT = 120
PATH_LIMIT = 1_000
MAX_SYMBOLS = 2_000
MAX_TARGETS = 500
MAX_COMPLETIONS = 200
ANNOTATE_BUDGET = 0.010  # seconds of sqlglot type annotation per lint
ANNOTATE_NODE_LIMIT = 2_000  # larger statements are not annotated (about 10 ms of annotate_types)
DEFINITION_FILES = 50  # upstream node files read per lint to locate definitions
DEFINITION_BUDGET = 0.050  # seconds of upstream file reading per lint; none starts past it
DEFINITION_BYTES = 2_000_000  # bytes of upstream files read per lint
DEFINITION_CACHE_LIMIT = 500  # files whose definition positions are kept in the process
YAML_FLOW_DEPTH = 500  # deeper [ / { nesting is never parsed (libyaml is quadratic, then crashes)

# Copy of seeknal.workflow.validators.SCHEMAS (Seeknal is not imported here;
# tests/test_diagnostics.py keeps the copy in step with the installed SDK).
SCHEMAS = {
    "source": {
        "required": ["kind", "name"],
        "optional": ["description", "owner", "tags", "source", "table", "params", "columns", "freshness"],
    },
    "transform": {
        "required": ["kind", "name"],
        "optional": ["description", "owner", "tags", "inputs", "params", "transform", "output"],
    },
    "feature_group": {
        "required": ["kind", "name", "entity", "materialization"],
        "optional": ["description", "owner", "tags", "inputs", "transform", "features", "tests"],
    },
    "model": {
        "required": ["kind", "name", "output_columns", "inputs"],
        "optional": ["description", "owner", "tags", "aggregation", "training", "tests"],
    },
    "aggregation": {
        "required": ["kind", "name", "id_col", "feature_date_col"],
        "optional": ["description", "owner", "application_date_col", "features"],
    },
    "second_order_aggregation": {
        "required": ["kind", "name", "id_col", "feature_date_col", "source", "features"],
        "optional": ["description", "owner", "application_date_col", "inputs", "tags", "materialization"],
    },
    "profile": {
        "required": ["kind", "name", "inputs"],
        "optional": ["description", "owner", "tags", "profile"],
    },
    "rule": {
        "required": ["kind", "name", "rule"],
        "optional": ["description", "owner", "params"],
    },
    "exposure": {
        "required": ["kind", "name", "type"],
        "optional": ["description", "owner", "tags", "depends_on", "url", "params"],
    },
    "semantic_model": {
        "required": ["kind", "name", "model"],
        "optional": ["description", "default_time_dimension", "entities", "dimensions", "measures", "joins", "metrics"],
    },
    "metric": {
        "required": ["kind", "name", "type"],
        "optional": ["description", "filter", "measure", "numerator", "denominator", "grain_to_date", "expr", "inputs"],
    },
}
# Keys the SDK reads for any node although SCHEMAS does not list them; they
# are never reported as unknown.
COMMON_KEYS = {
    "description", "owner", "tags", "params", "columns", "materialization", "materializations",
    "audits", "tests", "engine", "connection", "freshness", "output",
}
PYTHON_DECORATORS = {"source", "transform", "feature_group", "second_order_aggregation"}
# Same pattern as Seeknal's TransformExecutor._REF_PATTERN.
# A top-level `kind:` or `name:` line with a plain or quoted single-word value.
TOP_LEVEL_FIELD = re.compile(r"""^(kind|name):[ \t]+(['"]?)([\w.-]+)\2[ \t]*(?:#.*)?$""", re.MULTILINE)
REF_PATTERN = re.compile(r"""ref\(\s*['"]([^'"]+)['"]\s*\)""")
INPUT_ALIAS = re.compile(r"input_(\d+)", re.IGNORECASE)
DUCKDB_NEAR = re.compile(r'at or near "(.*)"$')
# Parse-only DuckDB session: no file, network or extension access.
DUCKDB_CONFIG = {
    "enable_external_access": False,
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    "errors_as_json": True,
}


def clip(value: object, limit: int = VALUE_LIMIT) -> str:
    """User-derived text for messages: only strings are shown, and shortened."""
    text = value if isinstance(value, str) else f"<{type(value).__name__}>"
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def diagnostic(start: tuple[int, int], end: tuple[int, int], severity: int, code: str,
               message: str, suggestions: list[str] | None = None) -> dict:
    item = {
        "range": {
            "start": {"line": start[0], "character": start[1]},
            "end": {"line": end[0], "character": end[1]},
        },
        "severity": severity,
        "code": code,
        "source": SOURCE,
        "message": clip(message, MESSAGE_LIMIT),
    }
    if suggestions:
        item["data"] = {"suggestions": [clip(suggestion) for suggestion in suggestions]}
    return item


def node_range(node: yaml.Node) -> tuple[tuple[int, int], tuple[int, int]]:
    return (node.start_mark.line, node.start_mark.column), (node.end_mark.line, node.end_mark.column)


def did_you_mean(message: str, suggestions: list[str]) -> str:
    return f"{message}. Did you mean '{clip(suggestions[0])}'?" if suggestions else message


def discover_project_files(
    project: Path,
) -> tuple[list[Path], tuple[tuple[str, int, int, int, int, int], ...]]:
    """Discover pipeline node files and return their persistent-worker signature."""
    root = project / "seeknal"
    files: list[Path] = []
    signature: list[tuple[str, int, int, int, int, int]] = []
    for directory, folders, names in os.walk(root):
        folders.sort()
        relative_dir = Path(directory).relative_to(root).parts
        for name in sorted(names):
            path = Path(directory, name)
            if path.suffix == ".yml" and relative_dir[:1] != ("common",):
                pass
            elif (
                path.suffix == ".py" and not name.startswith("_")
                and relative_dir[:1] not in {("common",), ("templates",)}
            ):
                pass
            else:
                continue
            files.append(path)
            try:
                info = path.lstat()
            except OSError:
                continue
            signature.append((
                path.relative_to(project).as_posix(), info.st_dev, info.st_ino,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            ))
    return files, tuple(signature)


class ProjectIndex:
    """Node ids of the project, read from YAML with safe_load and from Python
    decorator calls with ast; no project code is imported."""

    def __init__(self, project: Path, files: list[Path] | None = None) -> None:
        self.nodes: set[str] = set()
        # node id -> {"kind", "columns" (declared names or None), "types", "sql", "inputs", "path"}
        self.meta: dict[str, dict] = {}
        self.incomplete = False
        # (kind or None, lowercased name) -> (path, why it was not indexed), for reasons worth naming
        self.skipped: dict[tuple[str | None, str], tuple[str, str]] = {}
        digest = hashlib.sha256()
        if files is None:
            files, _ = discover_project_files(project)
        if len(files) > INDEX_COUNT_LIMIT:
            files, self.incomplete = files[:INDEX_COUNT_LIMIT], True
        remaining = INDEX_BYTES_LIMIT
        for path in files:
            try:
                info = path.lstat()
                if path.is_symlink() or info.st_size > min(INDEX_FILE_LIMIT, remaining):
                    self.incomplete = True
                    continue
                remaining -= info.st_size
                text = path.read_text(encoding="utf-8")
                digest.update(f"{path.relative_to(project)}\0{info.st_mtime_ns}\0{info.st_size}\0".encode())
                relative = path.relative_to(project).as_posix()
                if path.suffix == ".py":
                    self._add_python(text, relative)
                else:
                    self._add_yaml(text, relative)
            except Exception:  # one unreadable or malformed file must not stop the index
                self.incomplete = True
        self.rev = digest.hexdigest()[:16]
        self.by_lower = {node.lower(): node for node in self.nodes}

    def _add_yaml(self, text: str, path: str) -> None:
        if flow_too_deep(text) is not None:
            self.incomplete = True  # skipped like an unreadable file: libyaml would hang or crash on it
            # Its node id from the top-level kind: / name: lines (never parsed); the stem when unnamed.
            found = {}
            for key, _, value in TOP_LEVEL_FIELD.findall(text):
                found.setdefault(key, value)
            kind = found.get("kind") if found.get("kind") in SCHEMAS else None
            name = found.get("name") or Path(path).stem
            self.skipped.setdefault((kind, name.lower()), (path, f"nesting deeper than {YAML_FLOW_DEPTH} levels"))
            return
        try:
            data = yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        except yaml.YAMLError:
            self.incomplete = True
            return
        kind = data.get("kind") if isinstance(data, dict) else None
        name = data.get("name") if isinstance(data, dict) else None
        if isinstance(kind, str) and kind in SCHEMAS and isinstance(name, str):
            self.nodes.add(f"{kind}.{name}")
            sql = data.get("transform")
            self.meta[f"{kind}.{name}"] = {
                "kind": kind, "columns": declared_columns(data.get("columns")),
                "types": declared_types(data.get("columns")),
                "sql": sql if isinstance(sql, str) else None, "inputs": data.get("inputs"), "path": path,
            }
        elif not (isinstance(kind, (str, type(None))) and isinstance(name, (str, type(None)))):
            self.incomplete = True  # a malformed node we cannot name

    def _add_python(self, text: str, path: str) -> None:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            self.incomplete = True
            return
        lines = None
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in function.decorator_list:
                call = decorator if isinstance(decorator, ast.Call) else None
                target = call.func if call else decorator
                kind = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
                if kind not in PYTHON_DECORATORS:
                    continue
                name = decorator_name(call, function.name, kind)
                if name is None:
                    self.incomplete = True
                else:
                    lines = lines or text.split("\n")
                    self.nodes.add(f"{kind}.{name}")
                    self.meta[f"{kind}.{name}"] = {
                        "kind": kind, "columns": decorator_columns(call), "types": decorator_types(call),
                        "sql": None, "inputs": None, "path": path,
                        # Definitions: the decorator name, and each literal `columns={...}` key.
                        "definition": python_range(lines, target),
                        "column_definitions": {
                            key.value.lower(): python_range(lines, key)
                            for keyword in (call.keywords if call else []) if keyword.arg == "columns"
                            and isinstance(keyword.value, ast.Dict)
                            for key in reversed(keyword.value.keys)
                            if isinstance(key, ast.Constant) and isinstance(key.value, str)
                        },
                    }

    def resolve(self, name: str) -> str | None:
        return self.by_lower.get(name.lower())

    def not_indexed(self, name: str) -> str:
        """Why a node (kind.name, or the kind_name table form) may be unknown: the
        index skipped the file declaring it (or, when unnamed, named after it)."""
        if not self.skipped:
            return ""
        kind, _, bare = name.lower().partition(".")
        if not bare:
            kind = next((item for item in sorted(SCHEMAS, key=len, reverse=True) if kind.startswith(f"{item}_")), None)
            if kind is None:
                return ""
            bare = name.lower()[len(kind) + 1:]
        found = self.skipped.get((kind, bare)) or self.skipped.get((None, bare))
        return f" ({found[0]} was not indexed: {found[1]})" if found else ""

    def suggest(self, name: str, extra: tuple[str, ...] = ()) -> list[str]:
        lowered = name.lower()
        exact = sorted(node for node in self.nodes if node.split(".", 1)[1].lower() == lowered)
        candidates = sorted(self.nodes | set(extra))
        close = difflib.get_close_matches(name, candidates, n=3, cutoff=0.6)
        return list(dict.fromkeys(exact + close))[:3]


def declared_columns(value: object) -> list[str] | None:
    """Column names from a node's `columns:` (Seeknal keeps it as given: a
    mapping of name -> details, or a list of names / {name: ...} items)."""
    if isinstance(value, dict):
        names = list(value)
    elif isinstance(value, list):
        names = [item.get("name") if isinstance(item, dict) else item for item in value]
    else:
        return None
    return names if names and all(isinstance(name, str) for name in names) else None


def declared_types(value: object) -> dict[str, str]:
    """Declared `dtype` per column name, as written."""
    items = value.items() if isinstance(value, dict) else (
        [(item.get("name"), item) for item in value if isinstance(item, dict)] if isinstance(value, list) else []
    )
    return {
        name: details["dtype"] for name, details in items
        if isinstance(name, str) and isinstance(details, dict) and isinstance(details.get("dtype"), str)
    }


def decorator_types(call: ast.Call | None) -> dict[str, str]:
    """Literal string values of a decorator's `columns={...}`, read as types."""
    for keyword in call.keywords if call else []:
        if keyword.arg == "columns" and isinstance(keyword.value, ast.Dict):
            return {
                key.value: value.value for key, value in zip(keyword.value.keys, keyword.value.values)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
                and isinstance(value, ast.Constant) and isinstance(value.value, str)
            }
    return {}


def decorator_columns(call: ast.Call | None) -> list[str] | None:
    """Literal `columns={...}` keys of a Python decorator; never evaluated."""
    for keyword in call.keywords if call else []:
        if keyword.arg == "columns" and isinstance(keyword.value, ast.Dict):
            keys = keyword.value.keys
            if keys and all(isinstance(key, ast.Constant) and isinstance(key.value, str) for key in keys):
                return [key.value for key in keys]
    return None


def decorator_name(call: ast.Call | None, function_name: str, kind: str) -> str | None:
    """Node name declared by a Seeknal decorator, or None when not a literal."""
    if call is not None:
        for keyword in call.keywords:
            if keyword.arg == "name":
                value = keyword.value
                return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None
        if call.args:
            first = call.args[0]
            return first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
    # @source and @second_order_aggregation require a name; the others default to the function name.
    return None if kind in {"source", "second_order_aggregation"} else function_name


def python_range(lines: list[str], node: ast.AST) -> dict | None:
    """UTF-16 LSP range of a one-line ast node (ast columns are UTF-8 byte offsets)."""
    line = node.lineno - 1
    if node.end_lineno != node.lineno or not 0 <= line < len(lines):
        return None
    encoded = lines[line].encode("utf-8")

    def column(offset: int) -> int:
        return len(encoded[:offset].decode("utf-8", errors="ignore").encode("utf-16-le")) // 2

    return {"start": {"line": line, "character": column(node.col_offset)},
            "end": {"line": line, "character": column(node.end_col_offset)}}


def lint(project: Path, relative: str, content: str, index: ProjectIndex | None = None) -> dict:
    lines = content.split("\n")
    symbols = Symbols()
    try:
        if relative.endswith(".py"):
            result = {"diagnostics": lint_python(content), "skipped": [], "index_rev": None}
        else:
            result = lint_yaml(project, relative, content, symbols, index)
    except Exception as error:  # advisory: e.g. RecursionError on deeply nested SQL or YAML
        symbols = Symbols()
        result = {
            "diagnostics": [diagnostic(
                (0, 0), (0, len(lines[0])), INFO, "unanalysed",
                f"Studio could not analyse this file ({type(error).__name__})",
            )],
            "skipped": [{"code": "all", "reason": type(error).__name__}],
            "index_rev": None,
        }
    column = utf16_columns(lines)
    result["diagnostics"] = [utf16_range(item, lines, column) for item in result["diagnostics"][:MAX_DIAGNOSTICS]]
    try:
        result["targets"], result["symbols"] = symbols.export(lines, column)
    except Exception:  # hover data is optional and never costs the diagnostics
        result["targets"], result["symbols"] = [], []
    if symbols.capped:
        result["skipped"].append({
            "code": "symbols", "reason": f"more than {MAX_SYMBOLS} symbols or {MAX_TARGETS} targets; the rest are not shown",
        })
    return result


def completion(
    project: Path, relative: str, content: str, position: dict[str, int],
    index: ProjectIndex | None = None,
) -> dict[str, object]:
    """Return bounded, parse-only completion candidates at one UTF-16 position.

    Completion only analyses YAML and SQL text. It never imports project code,
    executes SQL, or mutates the project. Invalid/inexact locations return an
    empty reply so an advisory editor feature cannot interfere with editing.
    """
    lines = content.split("\n")
    cursor = completion_cursor(lines, position)
    empty = completion_reply(lines, cursor, None, cursor[1], cursor[1], [])
    if cursor[0] >= len(lines) or relative.endswith(".py") or flow_too_deep(content) is not None:
        return empty
    try:
        loader = yaml.SafeLoader(content)
        try:
            root = loader.get_single_node()
            size = expanded_size(root, YAML_NODE_LIMIT) if root is not None else 0
            if not isinstance(root, yaml.MappingNode) or size is None or size > YAML_NODE_LIMIT:
                return empty
            data = loader.construct_document(root)
        finally:
            loader.dispose()
    except (yaml.YAMLError, ValueError, RecursionError, MemoryError):
        return empty
    if not isinstance(data, dict):
        return empty
    fields = {key.value: (key, value) for key, value in root.value if isinstance(key, yaml.ScalarNode)}
    inputs = read_inputs(fields.get("inputs"))
    index = index or ProjectIndex(project)
    schemas = SchemaResolver(project, index)

    input_value = completion_input_value(fields.get("inputs"), cursor)
    if input_value is not None:
        start, end = completion_word(lines[cursor[0]], cursor[1], dotted=True)
        return completion_reply(
            lines, cursor, "node", start, end,
            completion_node_items(index, prefix=input_value.removeprefix("ref:")),
        )

    transform = fields.get("transform")
    if transform is None or not isinstance(transform[1], yaml.ScalarNode):
        return empty
    value = transform[1]
    origin = sql_origin(value, lines)
    if origin is None:
        return empty
    sql = completion_sql_text(value, lines, cursor, origin)
    sql_position = completion_sql_position(sql, lines, cursor, origin)
    if sql_position is None:
        return empty
    before = sql[:sql_position]
    code, ref_prefix, in_code = completion_lex_prefix(before)
    if ref_prefix is not None:
        start = cursor[1] - len(ref_prefix)
        _, end = completion_word(lines[cursor[0]], cursor[1], dotted=True)
        return completion_reply(
            lines, cursor, "node", start, end,
            completion_node_items(index, prefix=ref_prefix),
        )
    if not in_code:
        return empty

    word_start, word_end = completion_word(lines[cursor[0]], cursor[1])
    sql_word_start = sql_position - (cursor[1] - word_start)
    table_start = completion_table_start(code)
    if table_start is not None:
        start = cursor[1] - (sql_position - table_start)
        _, end = completion_word(lines[cursor[0]], cursor[1], dotted=True)
        return completion_reply(
            lines, cursor, "table", start, end,
            completion_table_items(index, inputs, sql),
        )

    qualifier = re.search(r"([A-Za-z_][\w$]*)\.([A-Za-z_]\w*)?\Z", code)
    if qualifier:
        return completion_reply(
            lines, cursor, "column", word_start, word_end,
            completion_column_items(
                project, index, schemas, inputs, sql, sql_position,
                sql_word_start, qualifier.group(1),
            ),
        )

    return completion_reply(
        lines, cursor, "column", word_start, word_end,
        completion_column_items(project, index, schemas, inputs, sql, sql_position, sql_word_start),
    )


def completion_cursor(lines: list[str], position: dict[str, int]) -> tuple[int, int]:
    """Clamp a UTF-16 LSP position and convert its character to code points."""
    line = position.get("line") if isinstance(position, dict) else 0
    character = position.get("character") if isinstance(position, dict) else 0
    line = line if isinstance(line, int) and not isinstance(line, bool) else 0
    character = character if isinstance(character, int) and not isinstance(character, bool) else 0
    line = min(max(line, 0), max(len(lines) - 1, 0))
    text, units, column = lines[line], 0, 0
    for item in text:
        width = 2 if ord(item) > 0xFFFF else 1
        if units + width > max(character, 0):
            break
        units += width
        column += 1
    return line, column


def completion_word(line: str, cursor: int, *, dotted: bool = False) -> tuple[int, int]:
    allowed = r"[\w.$-]" if dotted else r"[\w$]"
    start, end = cursor, cursor
    while start > 0 and re.fullmatch(allowed, line[start - 1], re.UNICODE):
        start -= 1
    while end < len(line) and re.fullmatch(allowed, line[end], re.UNICODE):
        end += 1
    return start, end


def completion_reply(
    lines: list[str], cursor: tuple[int, int], context: str | None,
    start: int, end: int, candidates: list[dict[str, str]],
) -> dict[str, object]:
    column = utf16_columns(lines)
    unique = []
    seen = set()
    for item in candidates:
        key = (item.get("label"), item.get("insertText"), item.get("kind"))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    unique.sort(key=lambda item: (item.get("sortText", item["label"].lower()), item["label"].lower()))
    return {
        "context": context,
        "isIncomplete": len(unique) > MAX_COMPLETIONS,
        "replace": {
            "start": {"line": cursor[0], "character": column(cursor[0], start)},
            "end": {"line": cursor[0], "character": column(cursor[0], end)},
        },
        "items": unique[:MAX_COMPLETIONS],
    }


def completion_input_value(entry: tuple[yaml.ScalarNode, yaml.Node] | None, cursor: tuple[int, int]) -> str | None:
    """Value under `inputs` when it is a scalar ref entry."""
    if entry is None:
        return None
    _, node = entry
    values = []
    if isinstance(node, yaml.SequenceNode):
        for item in node.value:
            if isinstance(item, yaml.MappingNode):
                values.extend(value for key, value in item.value if getattr(key, "value", None) == "ref")
            elif isinstance(item, yaml.ScalarNode):
                values.append(item)
    elif isinstance(node, yaml.MappingNode):
        values.extend(value for _, value in node.value)
    for value in values:
        if isinstance(value, yaml.ScalarNode) and node_range(value)[0] <= cursor <= node_range(value)[1]:
            return value.value if isinstance(value.value, str) else ""
    return None


def completion_sql_position(
    sql: str, lines: list[str], cursor: tuple[int, int], origin: tuple[int, int],
) -> int | None:
    first, indent = origin
    line, character = cursor
    sql_lines = sql.split("\n")
    offset = line - first
    blank = line < len(lines) and not lines[line].strip()
    if offset < 0 or offset >= len(sql_lines) or (character < indent and not blank):
        return None
    sql_column = max(character - indent, 0)
    if sql_column > len(sql_lines[offset]):
        return None
    return sum(len(item) + 1 for item in sql_lines[:offset]) + sql_column


def completion_sql_text(
    node: yaml.ScalarNode, lines: list[str], cursor: tuple[int, int],
    origin: tuple[int, int],
) -> str:
    """Exact editor SQL, including whitespace the YAML value discards."""
    first, indent = origin
    if node.style != "|":
        return lines[first][indent:] if first < len(lines) else node.value
    value_lines = node.value.split("\n")
    count = max(len(value_lines), cursor[0] - first + 1)
    return "\n".join(
        lines[line][indent:] if line < len(lines) and len(lines[line]) >= indent else ""
        for line in range(first, min(first + count, len(lines)))
    )


def completion_lex_prefix(text: str) -> tuple[str, str | None, bool]:
    """Mask SQL strings/comments and identify an unfinished ref() string."""
    characters = list(text)
    state, quote_start = "code", None
    index = 0
    while index < len(characters):
        current = characters[index]
        following = characters[index + 1] if index + 1 < len(characters) else ""
        if state == "code":
            if current == "-" and following == "-":
                characters[index] = characters[index + 1] = " "
                state, index = "line-comment", index + 2
                continue
            if current == "/" and following == "*":
                characters[index] = characters[index + 1] = " "
                state, index = "block-comment", index + 2
                continue
            if current in {"'", '"'}:
                state, quote_start = current, index
                characters[index] = " "
        elif state == "line-comment":
            if current == "\n":
                state = "code"
            else:
                characters[index] = " "
        elif state == "block-comment":
            characters[index] = " "
            if current == "*" and following == "/":
                characters[index + 1] = " "
                state, index = "code", index + 2
                continue
        else:
            characters[index] = " "
            if current == state:
                if following == state:  # SQL quote escaping: '' or ""
                    characters[index + 1] = " "
                    index += 2
                    continue
                state, quote_start = "code", None
        index += 1
    ref_prefix = None
    if state in {"'", '"'} and quote_start is not None:
        code = "".join(characters[:quote_start])
        if re.search(r"\bref\s*\(\s*$", code, re.IGNORECASE):
            ref_prefix = text[quote_start + 1:]
    return "".join(characters), ref_prefix, state == "code"


def completion_node_items(
    index: ProjectIndex, *, prefix: str = "",
) -> list[dict[str, str]]:
    lowered = prefix.lower().removeprefix("ref:")
    return [
        completion_item(
            node, "node", node,
            completion_node_detail(node, index), f"1{node.lower()}",
        )
        for node in sorted(index.nodes)
        if not lowered or node.lower().startswith(lowered)
    ]


def completion_node_detail(node: str, index: ProjectIndex) -> str:
    meta = index.meta.get(node, {})
    declared = meta.get("columns")
    count = len(declared) if declared is not None else None
    path = meta.get("path")
    return " · ".join(item for item in (
        meta.get("kind"), f"{count} declared columns" if count is not None else None,
        path,
    ) if item)


def completion_item(
    label: str, kind: str, insert: str, detail: str = "", sort: str = "",
) -> dict[str, str]:
    return {
        "label": clip(label), "kind": kind, "detail": clip(detail, MESSAGE_LIMIT),
        "insertText": clip(insert), "sortText": sort or label.lower(),
    }


def completion_ctes(sql: str) -> list[str]:
    code, _, _ = completion_lex_prefix(sql)
    return list(dict.fromkeys(
        match.group(1) for match in re.finditer(
            r"(?:\bWITH|,)\s*([A-Za-z_]\w*)\s*(?:\([^)]*\)\s*)?AS\s*\(",
            code, re.IGNORECASE,
        )
    ))


def completion_table_items(
    index: ProjectIndex, inputs: "Inputs", sql: str,
) -> list[dict[str, str]]:
    items = []
    for position, node in enumerate(inputs.positions):
        items.append(completion_item(
            f"input_{position}", "input", f"input_{position}",
            node or "input has no resolvable ref", f"0{position:06}",
        ))
    if inputs.count == 1:
        items.append(completion_item("__THIS__", "input", "__THIS__", inputs.positions[0] or "single input", "0000000"))
    for name, node in sorted(inputs.mapping.items()):
        items.append(completion_item(f"${name}", "input", f"${name}", node, f"0{name.lower()}"))
    for cte in completion_ctes(sql):
        items.append(completion_item(cte, "cte", cte, "query CTE", f"0{cte.lower()}"))
    declared = inputs.declared
    for node in sorted(index.nodes):
        detail = completion_node_detail(node, index)
        if node.lower() not in declared:
            detail = f"{detail} · not in inputs" if detail else "not in inputs"
        items.append(completion_item(
            node, "node", node, detail,
            f"{0 if node.lower() in declared else 1}{node.lower()}",
        ))
    return items


def completion_table_start(before: str) -> int | None:
    match = re.search(r"(?:\bFROM|\bJOIN|,)\s+([\w.$]*)\Z", before, re.IGNORECASE)
    if match is None:
        return None
    introducer = before[match.start():match.start(1)].lstrip().upper()
    if introducer.startswith(("FROM", "JOIN")):
        return match.start(1)
    return match.start(1) if completion_in_from_clause(before[:match.start()]) else None


def completion_in_from_clause(code: str) -> bool:
    """Whether a comma at the cursor is in the current query's FROM list."""
    depth = 0
    for character in code:
        depth = depth + 1 if character == "(" else max(depth - 1, 0) if character == ")" else depth
    current_depth, depth, in_from = depth, 0, False
    for match in re.finditer(r"[()]|[A-Za-z_]\w*", code):
        token = match.group().upper()
        if token == "(":
            depth += 1
            continue
        if token == ")":
            depth = max(depth - 1, 0)
            if depth < current_depth:
                in_from = False
            continue
        if depth != current_depth:
            continue
        if token == "FROM":
            in_from = True
        elif token in {"WHERE", "GROUP", "HAVING", "QUALIFY", "ORDER", "LIMIT", "UNION", "EXCEPT", "INTERSECT"}:
            in_from = False
    return in_from


def completion_column_items(
    project: Path, index: ProjectIndex, schemas: "SchemaResolver", inputs: "Inputs",
    sql: str, sql_position: int, word_start: int, qualifier: str | None = None,
) -> list[dict[str, str]]:
    """Columns visible at the cursor; fall back to all input schemas."""
    from sqlglot.errors import OptimizeError, ParseError, SchemaError, TokenError
    from sqlglot.optimizer.scope import traverse_scope

    marker = "__studio_cursor__"
    candidate = sql[:word_start] + marker + sql[sql_position:]
    try:
        masked, _, _, placeholders = mask_sql(candidate, inputs.names if inputs.form == "mapping" else [])
        statements = parse_sql(masked)
        tables = TableResolver(statements, inputs, index, placeholders)
        marker_scope = None
        aliases = []
        for statement in statements:
            scopes = traverse_scope(statement) or []
            sources, _, _ = analyse_scopes(scopes, tables, schemas)
            for scope in scopes:
                if any(column.name == marker for column in scope.columns):
                    marker_scope = (scope, sources.get(id(scope), {}))
                    aliases = [
                        projection.alias_or_name for projection in getattr(scope.expression, "expressions", [])
                        if projection.alias_or_name and projection.alias_or_name != marker
                    ]
                    break
            if marker_scope:
                break
        if marker_scope:
            scope, found = marker_scope
            selected = list(found.items())
            if qualifier:
                selected = [(name, source) for name, source in selected if name.lower() == qualifier.lower()]
            return completion_sources(selected, unresolved=False) + [
                completion_item(alias, "alias", alias, "select alias", f"1{alias.lower()}")
                for alias in aliases
            ]
    except (ParseError, TokenError, OptimizeError, SchemaError, RecursionError):
        pass
    selected = []
    for raw, _ in inputs.refs:
        node = index.resolve(raw.removeprefix("ref:"))
        if node:
            selected.append((node, Source(schemas.schema(node), node, node)))
    if qualifier:
        aliases = completion_alias_nodes(sql, index, inputs)
        node = aliases.get(qualifier.lower())
        selected = [(qualifier, Source(schemas.schema(node), node, node))] if node else []
    return completion_sources(selected, unresolved=True)


def completion_alias_nodes(sql: str, index: ProjectIndex, inputs: "Inputs") -> dict[str, str]:
    aliases = {}
    code, _, _ = completion_lex_prefix(sql)
    for match in re.finditer(
        r"(?:\bFROM|\bJOIN)\s+([\w.]+)(?:\s+(?:AS\s+)?([A-Za-z_]\w*))?",
        code, re.IGNORECASE,
    ):
        table, alias = match.group(1), match.group(2)
        node = index.resolve(table) or bare_node(table, index)
        input_alias = INPUT_ALIAS.fullmatch(table)
        if node is None and input_alias:
            position = int(input_alias.group(1))
            raw = inputs.positions[position] if position < len(inputs.positions) else None
            node = index.resolve(raw) if raw else None
        if node:
            aliases[(alias or table).lower()] = node
    return aliases


def completion_sources(selected: list[tuple[str, "Source"]], *, unresolved: bool) -> list[dict[str, str]]:
    items = []
    for alias, source in selected:
        for name, info in zip(source.names or [], source.columns or []):
            data_type = info_type(info)
            owner = source.node or source.label or alias
            detail = " · ".join(item for item in (
                data_type, owner, "not resolved" if unresolved else None,
            ) if item)
            items.append(completion_item(name, "column", name, detail, f"0{name.lower()}"))
    return items


class Symbols:
    """Hover targets and the buffer ranges that name them. Targets are shared,
    so repeated references do not repeat them; only exact ranges are kept.
    A target's definition is its "range": in this buffer, or with "path" in that
    project file (already in that file's UTF-16 units); without one, "reason"
    may say why."""

    def __init__(self) -> None:
        self.targets: list[dict] = []
        self.items: list[tuple] = []
        self.keys: dict[str, int] = {}
        self.seen: set[tuple] = set()
        self.capped = False

    def add(self, start: tuple[int, int], end: tuple[int, int], target: dict | None) -> None:
        if target is None or (start, end) in self.seen:
            return
        key = json.dumps(target, sort_keys=True)
        index = self.keys.get(key)
        if index is None:
            if len(self.targets) >= MAX_TARGETS:
                self.capped = True
                return
            index = self.keys[key] = len(self.targets)
            self.targets.append(target)
        if len(self.items) >= MAX_SYMBOLS:
            self.capped = True
            return
        self.seen.add((start, end))
        self.items.append((start, end, index))

    def export(self, lines: list[str], column) -> tuple[list[dict], list[list[int]]]:
        def convert(start, end) -> dict:
            return {"start": {"line": start[0], "character": column(*start)}, "end": {"line": end[0], "character": column(*end)}}

        targets = []
        for target in self.targets:
            # Paths and node ids are needed whole to navigate: too long, they are dropped, not clipped.
            item = {
                key: [clip(value) for value in values[:10]] if isinstance(values, list) else
                values if isinstance(values, int) else clip(values)
                for key, values in target.items() if key != "range" and not (
                    (key in {"file", "node", "path"} or (key == "name" and target.get("kind") == "node"))
                    and len(values) > PATH_LIMIT
                )
            }
            if "range" in target and "path" not in target:
                item["range"] = convert(*target["range"])
            elif "range" in target and "path" in item:  # a range without its path would point into this buffer
                item["range"] = target["range"]
            targets.append(item)
        symbols = []
        for start, end, index in self.items:
            converted = convert(start, end)
            symbols.append([converted["start"]["line"], converted["start"]["character"],
                            converted["end"]["line"], converted["end"]["character"], index])
        return targets, symbols


def utf16_range(item: dict, lines: list[str], column=None) -> dict:
    """Convert code-point characters to UTF-16 code units (the LSP default and
    what the browser editor indexes by)."""
    column = column or utf16_columns(lines)
    for end in ("start", "end"):
        position = item["range"][end]
        position["character"] = column(position["line"], position["character"])
    return item


def utf16_columns(lines: list[str]):
    """Code-point column -> UTF-16 column, with one offset table per non-ASCII
    line, so converting many positions on a long line stays linear."""
    tables: dict[int, list[int] | None] = {}

    def column(line: int, character: int) -> int:
        text = lines[line] if 0 <= line < len(lines) else ""
        if line not in tables:
            tables[line] = None if text.isascii() else list(
                itertools.accumulate((2 if ord(item) > 0xFFFF else 1 for item in text), initial=0)
            )
        table = tables[line]
        if table is None or character <= 0:
            return character
        return table[min(character, len(text))] + max(0, character - len(text))

    return column


def lint_python(content: str) -> list[dict]:
    lines = content.split("\n")
    try:
        ast.parse(content)
    except SyntaxError as error:
        line = min(max((error.lineno or 1) - 1, 0), len(lines) - 1)
        character = min(max((error.offset or 1) - 1, 0), len(lines[line]))
        end_line = min(max((error.end_lineno or 0) - 1, line), len(lines) - 1)
        end_character = min(max((error.end_offset or 0) - 1, 0), len(lines[end_line]))
        if (end_line, end_character) <= (line, character):
            end_line, end_character = line, min(character + 1, len(lines[line]))
        return [diagnostic((line, character), (end_line, end_character), ERROR, "python-syntax",
                           f"Python syntax error: {error.msg}")]
    except (ValueError, RecursionError, MemoryError) as error:
        return [diagnostic((0, 0), (0, len(lines[0])), INFO, "unanalysed", f"Python could not parse this file: {error}")]
    return []


def is_node_file(relative: str) -> bool:
    return (
        (relative.startswith("seeknal/") and not relative.startswith("seeknal/common/"))
        or relative.startswith(".seeknal/drafts/")
    )


def flow_too_deep(text: str) -> int | None:
    """Offset of the first [ or { nested deeper than YAML_FLOW_DEPTH, else None.
    libyaml is quadratic in that depth and crashes the process from about 60,000
    levels, so such text is never parsed. Linear; brackets in quotes and comments
    count too, which can only skip a file, never parse a deep one."""
    if text.count("[") + text.count("{") <= YAML_FLOW_DEPTH:
        return None
    depth = 0
    for match in re.finditer(r"[\[{\]}]", text):
        depth = depth + 1 if match.group() in "[{" else max(depth - 1, 0)
        if depth > YAML_FLOW_DEPTH:
            return match.start()
    return None


def expanded_size(root: yaml.Node, limit: int) -> int | None:
    """Node count with aliases expanded, capped just above limit, so alias
    bombs are detected without being expanded. None for a recursive alias.
    Iterative and linear in the composed document."""
    sizes: dict[int, int] = {}
    active: set[int] = set()  # nodes whose children are still being counted
    stack = [(root, False)]
    while stack:
        node, finished = stack.pop()
        if isinstance(node, yaml.SequenceNode):
            children = node.value
        elif isinstance(node, yaml.MappingNode):
            children = [child for pair in node.value for child in pair]
        else:
            children = []
        if finished:
            active.discard(id(node))
            sizes[id(node)] = min(limit + 1, 1 + sum(sizes[id(child)] for child in children))
        elif id(node) not in sizes and id(node) not in active:
            if any(id(child) in active or child is node for child in children):
                return None
            active.add(id(node))
            stack.append((node, True))
            stack.extend((child, False) for child in children if id(child) not in sizes)
    return sizes[id(root)]


def lint_yaml(
    project: Path, relative: str, content: str, symbols: Symbols,
    index: ProjectIndex | None = None,
) -> dict:
    lines = content.split("\n")
    result = {"diagnostics": [], "skipped": [], "index_rev": None}
    deep = flow_too_deep(content)
    if deep is not None:
        line = content.count("\n", 0, deep)
        character = deep - (content.rfind("\n", 0, deep) + 1)
        result["diagnostics"].append(diagnostic(
            (line, character), (line, character + 1), WARNING, "yaml-too-deep",
            f"YAML nesting deeper than {YAML_FLOW_DEPTH} levels is not checked",
        ))
        return result
    loader = yaml.SafeLoader(content)
    try:
        root = loader.get_single_node()
        size = expanded_size(root, YAML_NODE_LIMIT) if root is not None else 0
        if size is None or size > YAML_NODE_LIMIT:
            message = (
                "YAML contains a recursive alias; the file was not analysed" if size is None else
                f"YAML aliases expand to more than {YAML_NODE_LIMIT} values; the file was not analysed"
            )
            result["diagnostics"].append(diagnostic((0, 0), (0, len(lines[0])), WARNING, "yaml-too-large", message))
            return result
        data = loader.construct_document(root) if root is not None else None
    except yaml.YAMLError as error:
        result["diagnostics"].append(yaml_error(error, lines))
        return result
    finally:
        loader.dispose()
    if not is_node_file(relative):
        return result
    if relative.startswith("seeknal/") and relative.endswith(".yaml"):
        # DAGBuilder._discover_yaml_files globs seeknal/**/*.yml only.
        result["diagnostics"].append(diagnostic(
            (0, 0), (0, len(lines[0])), INFO, "not-discovered",
            "Seeknal only discovers *.yml files; rename this file to .yml to make it part of the pipeline",
        ))
    if not isinstance(root, yaml.MappingNode) or not isinstance(data, dict):
        result["diagnostics"].append(diagnostic(
            (0, 0), (0, len(lines[0])), ERROR, "node-shape", "A Seeknal node file must be a YAML mapping",
        ))
        return result
    fields = {key.value: (key, value) for key, value in root.value if isinstance(key, yaml.ScalarNode)}
    shape = check_shape(relative, data, fields, lines)
    result["diagnostics"].extend(shape)
    if any(item["code"] in {"missing-kind", "unknown-kind"} for item in shape):
        return result
    inputs = read_inputs(fields.get("inputs"))
    result["diagnostics"].extend(inputs.notes)
    sql_entry = fields.get("transform") if isinstance(data.get("transform"), str) else None
    if not inputs.refs and sql_entry is None:
        return result
    index = index or ProjectIndex(project)
    result["index_rev"] = index.rev
    schemas = SchemaResolver(project, index)
    severity = WARNING if index.incomplete else ERROR
    for raw, node in inputs.refs:
        ref = raw.removeprefix("ref:")
        if index.resolve(ref) is None:
            suggestions = index.suggest(ref)
            result["diagnostics"].append(diagnostic(
                *node_range(node), severity, "unknown-node",
                did_you_mean(f"Unknown node '{clip(ref)}' in inputs{index.not_indexed(ref)}", suggestions), suggestions,
            ))
    if sql_entry is not None:
        label = f"{data['kind']}.{data['name']}" if isinstance(data.get("name"), str) else "this node"
        diagnostics, skipped = check_sql(sql_entry, lines, inputs, index, severity, data["kind"], schemas, symbols, label)
        result["diagnostics"].extend(diagnostics)
        result["skipped"].extend(skipped)
    for raw, node in inputs.refs:
        resolved = index.resolve(raw.removeprefix("ref:"))
        if resolved and node is not None:
            symbols.add(*node_range(node), schemas.node_target(resolved))
    if schemas.files_capped:
        result["skipped"].append({
            "code": "definitions", "reason": f"{schemas.files_capped}; the rest have no definition",
        })
    return result


def yaml_error(error: yaml.YAMLError, lines: list[str]) -> dict:
    mark = getattr(error, "problem_mark", None) or getattr(error, "context_mark", None)
    line = min(mark.line, len(lines) - 1) if mark else 0
    character = min(mark.column, len(lines[line])) if mark else 0
    problem = getattr(error, "problem", None) or str(error)
    context = getattr(error, "context", None)
    message = f"YAML syntax error: {problem}" + (f" ({context})" if context else "")
    return diagnostic((line, character), (line, min(character + 1, len(lines[line]))), ERROR, "yaml-syntax", message)


def check_shape(relative: str, data: dict, fields: dict, lines: list[str]) -> list[dict]:
    kind = data.get("kind")
    if "kind" not in fields:
        return [diagnostic((0, 0), (0, len(lines[0])), ERROR, "missing-kind", "Missing required field 'kind'")]
    kind_key, kind_value = fields["kind"]
    if not isinstance(kind, str) or kind not in SCHEMAS:
        suggestions = difflib.get_close_matches(kind, sorted(SCHEMAS), n=3) if isinstance(kind, str) else []
        message = did_you_mean(f"Unknown node kind '{clip(kind)}'", suggestions)
        return [diagnostic(*node_range(kind_value), ERROR, "unknown-kind", message, suggestions)]
    diagnostics = []
    schema = SCHEMAS[kind]
    missing = [field for field in schema["required"] if field not in data]
    if missing:
        diagnostics.append(diagnostic(
            *node_range(kind_key), ERROR, "missing-field",
            f"Missing required field{'s' if len(missing) > 1 else ''} for {kind}: {', '.join(missing)}",
        ))
    name = data.get("name")
    stem = Path(relative).stem
    if "name" in fields and not isinstance(name, str):
        diagnostics.append(diagnostic(
            *node_range(fields["name"][1]), ERROR, "invalid-name", "Node name must be a string",
        ))
    elif "name" in fields and relative.startswith("seeknal/") and name != stem:
        diagnostics.append(diagnostic(
            *node_range(fields["name"][1]), WARNING, "name-mismatch",
            f"Node name '{clip(name)}' does not match the file name '{clip(stem)}'",
        ))
    allowed = set(schema["required"]) | set(schema["optional"]) | COMMON_KEYS
    for key, (key_node, _) in fields.items():
        if key not in allowed:
            suggestions = difflib.get_close_matches(key, sorted(allowed), n=3)
            diagnostics.append(diagnostic(
                *node_range(key_node), WARNING, "unknown-field",
                did_you_mean(f"Unknown field '{clip(key)}' for {kind}", suggestions), suggestions,
            ))
    return diagnostics


class Inputs:
    """Declared inputs as Seeknal's executor reads them. List form resolves
    ref('x') (x matched verbatim against each item) and input_N views; mapping
    form ({name: "ref:kind.x"}) only resolves $name and {{name}} placeholders."""

    def __init__(self, form: str | None, refs: list[tuple[str, yaml.Node | None]], names: list[str],
                 notes: list[dict], count: int = 0, positions: list[str | None] | None = None,
                 mapping: dict[str, str] | None = None, entries: dict | None = None) -> None:
        self.form, self.refs, self.names, self.notes = form, refs, names, notes
        self.lookup = {raw for raw, _ in refs} if form == "list" else set()
        self.declared = {raw.removeprefix("ref:").lower() for raw, _ in refs}
        self.count = count  # input_N views exist for N < count (list form only)
        self.positions = positions or []  # node behind input_N, when the executor can create it
        self.mapping = mapping or {}  # $name -> node (mapping form)
        self.entries = entries or {}  # list position or mapping name -> buffer range of its inputs entry


def item_position(item: object) -> str | None:
    """Node the executor registers as input_N for a list item ({ref: ...} only)."""
    ref = item.get("ref") if isinstance(item, dict) else None
    return ref.removeprefix("ref:") if isinstance(ref, str) and ref else None


def inputs_from_data(value: object) -> Inputs:
    """Inputs of an upstream node from its parsed YAML (no positions needed)."""
    if isinstance(value, list):
        raws = [item.get("ref") if isinstance(item, dict) else item for item in value]
        refs = [(raw, None) for raw in raws if isinstance(raw, str) and raw]
        return Inputs("list", refs, [], [], len(value), [item_position(item) for item in value])
    if isinstance(value, dict):
        mapping = {key: ref.removeprefix("ref:") for key, ref in value.items() if isinstance(key, str) and isinstance(ref, str)}
        return Inputs("mapping", [(ref, None) for ref in mapping.values()], list(mapping), [], 0, None, mapping)
    return Inputs(None, [], [], [])


def read_inputs(entry: tuple | None) -> Inputs:
    if entry is None:
        return Inputs(None, [], [], [])
    key, node = entry
    values, names, notes = [], [], []
    form = None
    if isinstance(node, yaml.SequenceNode):
        form = "list"
        for item in node.value:
            if isinstance(item, yaml.MappingNode):
                values.extend(value for item_key, value in item.value if getattr(item_key, "value", None) == "ref")
            else:
                values.append(item)
    elif isinstance(node, yaml.MappingNode):
        form = "mapping"
        for item_key, value in node.value:
            if isinstance(item_key, yaml.ScalarNode) and isinstance(item_key.value, str):
                names.append(item_key.value)
                values.append(value)
        # DAGBuilder._extract_dependencies reports non-list inputs and adds no edges.
        notes.append(diagnostic(
            *node_range(key), WARNING, "inputs-mapping",
            "Seeknal's DAG expects inputs as a list; the mapping form adds no dependency edges "
            "and only resolves $name / {{name}} placeholders",
        ))
    refs = [
        (value.value, value) for value in values
        if isinstance(value, yaml.ScalarNode) and isinstance(value.value, str) and value.value
    ]
    if form == "list":
        positions = [item_position(yaml_scalar_mapping(item)) for item in node.value]
        entries = {
            position: (node_range(item)[0], (item.value[-1][1].end_mark.line, item.value[-1][1].end_mark.column))
            if isinstance(item, yaml.MappingNode) and item.value else node_range(item)
            for position, item in enumerate(node.value)
        }
        return Inputs(form, refs, names, notes, len(node.value), positions, None, entries)
    mapping = {
        name: value.value.removeprefix("ref:") for name, value in zip(names, values)
        if isinstance(value, yaml.ScalarNode) and isinstance(value.value, str)
    }
    entries = {
        item_key.value: node_range(item_key) for item_key, _ in node.value
        if isinstance(item_key, yaml.ScalarNode) and isinstance(item_key.value, str)
    } if form == "mapping" else {}
    return Inputs(form, refs, names, notes, 0, None, mapping, entries)


def yaml_scalar_mapping(node: yaml.Node) -> dict | None:
    """The string entries of a YAML mapping node, without constructing it."""
    if not isinstance(node, yaml.MappingNode):
        return None
    return {
        key.value: value.value for key, value in node.value
        if isinstance(key, yaml.ScalarNode) and isinstance(value, yaml.ScalarNode)
    }


def sql_origin(node: yaml.ScalarNode, lines: list[str], start: tuple[int, int] | None = None,
               end: tuple[int, int] | None = None) -> tuple[int, int] | None:
    """Buffer (line, column) where the SQL starts when it maps 1:1 onto buffer
    text: literal blocks and single-line plain scalars. Otherwise None. `start`
    and `end` override the node's (line, column) marks."""
    sql_lines = node.value.split("\n")
    start = start or (node.start_mark.line, node.start_mark.column)
    end = end or (node.end_mark.line, node.end_mark.column)
    if node.style == "|":
        first = start[0] + 1
        body = next((line for line in lines[first:] if line.strip()), "")
        indent = len(body) - len(body.lstrip(" "))
    elif not node.style and start[0] == end[0]:  # plain: None from the Python loader, "" from the C loader
        first, indent = start
    else:
        return None
    for offset, text in enumerate(sql_lines):
        if text and (first + offset >= len(lines) or lines[first + offset][indent:indent + len(text)] != text):
            return None
    return first, indent


class SqlLocator:
    """Maps character offsets in the transform SQL to editor buffer positions."""

    def __init__(self, sql: str, key: yaml.Node, value: yaml.ScalarNode, lines: list[str]) -> None:
        self.starts = [0]
        for index, character in enumerate(sql):
            if character == "\n":
                self.starts.append(index + 1)
        self.origin = sql_origin(value, lines)
        self.key_range = node_range(key)

    def position(self, offset: int) -> tuple[int, int]:
        line = bisect.bisect_right(self.starts, offset) - 1
        return line, offset - self.starts[line]

    def range(self, start: int, end: int) -> tuple[tuple[int, int], tuple[int, int], bool]:
        """Buffer range for SQL offsets [start, end); falls back to the key."""
        if self.origin is None:
            return (*self.key_range, False)
        first, indent = self.origin
        (start_line, start_column), (end_line, end_column) = self.position(start), self.position(end)
        return (first + start_line, indent + start_column), (first + end_line, indent + end_column), True

    def describe(self, offset: int) -> str:
        line, column = self.position(offset)
        return f" (SQL line {line + 1}, column {column + 1})"


def template_spans(sql: str) -> list[tuple[int, int]]:
    """Spans of {{ ... }} as Seeknal's ParameterResolver matches them
    (\\{\\{\\s*([^}]+)\\s*\\}\\}, which may span lines), found in linear time."""
    spans = []
    position, close = 0, -1
    while True:
        start = sql.find("{{", position)
        if start < 0:
            return spans
        if close < start + 2:
            close = sql.find("}", start + 2)
            if close < 0:
                return spans
        if close > start + 2 and sql.startswith("}", close + 1):
            spans.append((start, close + 2))
            position = close + 2
        elif close == start + 2:
            position = start + 1  # empty content; a later "{{" may still match
        else:
            position = close + 1  # every "{{" before this lone "}" fails the same way


def mask_sql(sql: str, names: list[str]) -> tuple[str, list[tuple[str, int, int]], list[tuple[int, int]], dict]:
    """Replace {{ }} templates, $name input placeholders and ref('x') with
    same-length placeholders so offsets stay exact. Returns the masked SQL, the
    ref calls, the masked spans and {span: ("ref" | "input", name)}."""
    masked_spans = template_spans(sql)
    placeholders = {}
    characters = list(sql)
    for start, end in masked_spans:
        characters[start:end] = "_" * (end - start)
    masked = "".join(characters)
    for name in names:
        pattern = re.compile(rf"\${re.escape(name)}\b")
        for match in pattern.finditer(masked):
            masked_spans.append(match.span())
            placeholders[match.span()] = ("input", name)
        masked = pattern.sub(lambda match: "_" * len(match.group()), masked)
    refs = [(match.group(1), match.start(), match.end()) for match in REF_PATTERN.finditer(masked)]
    for name, start, end in refs:
        masked_spans.append((start, end))
        placeholders[(start, end)] = ("ref", name)
    masked = REF_PATTERN.sub(lambda match: "_" * len(match.group()), masked)
    return masked, refs, masked_spans, placeholders


LITERAL_TOKENS: set = set()  # sqlglot token types of literals, filled on first parse


def parse_sql(sql: str):
    """Parse with sqlglot (DuckDB dialect), recording the source span of each
    table, column, column qualifier and single-token identifier (CTE names,
    aliases and AS projections)."""
    from sqlglot import exp
    from sqlglot.dialects.duckdb import DuckDB
    from sqlglot.tokens import TokenType

    logging.getLogger("sqlglot").setLevel(logging.ERROR)

    class SpanParser(DuckDB.Parser):
        def _parse_column(self):
            start = self._index
            result = super()._parse_column()
            # Names are matched in order (db, qualifier, column), skipping literals,
            # so `status->>'status'` marks the column, not the string.
            tokens = [token for token in self._tokens[start:self._index] if token.token_type not in LITERAL_TOKENS]
            for column in result.find_all(exp.Column) if result is not None else []:
                if "span" in column.meta:
                    continue
                position, found = 0, {}
                for part in ("db", "table", "this"):
                    text = column.text(part).lower() if part != "this" else column.name.lower()
                    if not text:
                        continue
                    index = next((index for index in range(position, len(tokens)) if tokens[index].text.lower() == text), None)
                    if index is None:
                        break
                    found[part], position = tokens[index], index + 1
                if "this" in found:
                    column.meta["span"] = (found["this"].start, found["this"].end + 1)
                    if "table" in found:
                        column.meta["qualifier_span"] = (found["table"].start, found["table"].end + 1)
            return result

        def _parse_id_var(self, *args, **kwargs):
            token = self._curr
            result = super()._parse_id_var(*args, **kwargs)
            if isinstance(result, exp.Identifier) and token is not None and self._prev is token:
                result.meta.setdefault("span", (token.start, token.end + 1))
            return result

        def _parse_table_parts(self, *args, **kwargs):
            start = self._curr
            table = super()._parse_table_parts(*args, **kwargs)
            end = self._prev
            if isinstance(table, exp.Table) and start is not None and end is not None:
                table.meta["span"] = (start.start, end.end + 1)
            return table

    dialect = DuckDB()
    if not LITERAL_TOKENS:
        LITERAL_TOKENS.update({
            TokenType.STRING, TokenType.NUMBER, TokenType.NATIONAL_STRING, TokenType.RAW_STRING,
            TokenType.BIT_STRING, TokenType.HEX_STRING, TokenType.BYTE_STRING, TokenType.HEREDOC_STRING,
            TokenType.UNICODE_STRING,
        })
    return [tree for tree in SpanParser(dialect=dialect).parse(dialect.tokenize(sql), sql) if tree is not None]


def duckdb_syntax_error(sql: str) -> tuple[str, tuple[int, int] | None] | None:
    """DuckDB's parse-only verdict: None if it accepts the SQL, otherwise its
    message and the (offset, length) in characters it points at, if any."""
    import duckdb

    connection = duckdb.connect(":memory:", config=DUCKDB_CONFIG)
    try:
        connection.extract_statements(sql)
        return None
    except duckdb.Error as error:
        text = str(error)
    finally:
        connection.close()
    try:
        details = json.loads(text[text.index("{"):])
        message = str(details["exception_message"])
        position = int(details["position"])
    except (ValueError, KeyError, TypeError):
        return text.split("\n", 1)[0].removeprefix("Parser Error: "), None
    # DuckDB reports a byte offset into the UTF-8 SQL.
    offset = len(sql.encode("utf-8")[:position].decode("utf-8", errors="ignore"))
    near = DUCKDB_NEAR.search(message)
    length = len(near.group(1)) if near and sql[offset:offset + len(near.group(1))] == near.group(1) else 1
    return message, (offset, length)


def sqlglot_error_offset(error: Exception, sql: str) -> int | None:
    details = (getattr(error, "errors", None) or [{}])[0]
    line, column = details.get("line"), details.get("col")
    if not isinstance(line, int) or not isinstance(column, int):
        return None
    sql_lines = sql.split("\n")
    line = min(max(line - 1, 0), len(sql_lines) - 1)
    start = max(column - len(details.get("highlight") or ""), 0)
    return sum(len(item) + 1 for item in sql_lines[:line]) + min(start, len(sql_lines[line]))


def check_sql(entry: tuple, lines: list[str], inputs: Inputs, index: ProjectIndex, severity: int, kind: str,
              schemas: "SchemaResolver", symbols: Symbols, label: str) -> tuple[list[dict], list[dict]]:
    """Syntax for every kind's SQL; table rules only where they mirror the
    executor. TransformExecutor resolves ref(), input_N, __THIS__ and $name.
    FeatureGroupExecutor runs the SQL as written against a view named
    `source`, alongside whatever views earlier nodes left in the shared
    session, so only ref() (never resolved there) is checked."""
    from sqlglot.errors import ParseError, TokenError

    key, value = entry
    sql = value.value
    locator = SqlLocator(sql, key, value, lines)
    masked, ref_calls, masked_spans, placeholders = mask_sql(sql, inputs.names if kind == "transform" else [])
    if kind == "transform":
        diagnostics = check_ref_calls(ref_calls, inputs, index, locator, severity)
        for name, start, end in ref_calls:
            node = index.resolve(name.removeprefix("ref:"))
            begin, finish, exact = locator.range(start, end)
            if node and exact:
                symbols.add(begin, finish, schemas.node_target(node))
    else:
        diagnostics = [
            diagnostic(*locator.range(start, end)[:2], ERROR, "ref-not-resolved",
                       f"ref() is not resolved in {kind} SQL; the upstream data is the table 'source'")
            for _, start, end in ref_calls
        ]
    syntax = sql_syntax_error(sql, masked, locator, key)
    if syntax is not None:
        diagnostics.append(syntax)
        return diagnostics, [{"code": "tables", "reason": "SQL has a syntax error"}]
    if kind != "transform":
        return diagnostics, [{"code": "tables", "reason": f"table names in {kind} SQL depend on the run"}]
    try:
        statements = parse_sql(masked)
    except (ParseError, TokenError):
        diagnostics.append(diagnostic(
            *node_range(key), INFO, "sql-unanalysed",
            "Studio could not analyse this SQL (DuckDB accepts it); table checks skipped",
        ))
        return diagnostics, [{"code": "tables", "reason": "sqlglot could not parse the SQL"}]
    diagnostics.extend(check_tables(statements, masked_spans, inputs, index, locator, severity))
    tables = TableResolver(statements, inputs, index, placeholders)
    diagnostics.extend(check_columns(statements, tables, schemas, locator, masked_spans, symbols, label))
    return diagnostics, []


def sql_syntax_error(sql: str, masked: str, locator: SqlLocator, key: yaml.Node) -> dict | None:
    """A syntax error only when DuckDB's own parser rejects the SQL."""
    from sqlglot.errors import ParseError, TokenError

    rejected = duckdb_syntax_error(masked)
    if rejected is None:
        return None
    message, span = rejected
    offset = span[0] if span else None
    if offset is None:
        try:
            parse_sql(masked)
        except (ParseError, TokenError) as error:
            offset = sqlglot_error_offset(error, masked)
    start, end, exact = locator.range(offset or 0, (offset or 0) + (span[1] if span else 1))
    # A template placeholder may not parse like the rendered value would.
    level = WARNING if template_spans(sql) else ERROR
    detail = "" if exact or offset is None else locator.describe(offset)
    return diagnostic(start, end, level, "sql-syntax", f"SQL {clip(message, 300)}{detail}")


def check_ref_calls(ref_calls: list[tuple[str, int, int]], inputs: Inputs, index: ProjectIndex,
                    locator: SqlLocator, severity: int) -> list[dict]:
    diagnostics = []
    for name, start, end in ref_calls:
        if name in inputs.lookup:
            continue
        begin, finish, exact = locator.range(start, end)
        detail = "" if exact else locator.describe(start)
        if inputs.form == "mapping":
            diagnostics.append(diagnostic(
                begin, finish, ERROR, "ref-not-resolved",
                f"ref() is not resolved when inputs is a mapping; use $name{detail}",
            ))
        elif index.resolve(name) is None:
            suggestions = index.suggest(name)
            message = did_you_mean(f"Unknown node '{clip(name)}' in ref(){detail}{index.not_indexed(name)}", suggestions)
            diagnostics.append(diagnostic(begin, finish, severity, "unknown-node", message, suggestions))
        elif f"ref:{name}" in inputs.lookup:
            # ref() matches list items verbatim, so a "ref:" prefix never resolves.
            diagnostics.append(diagnostic(
                begin, finish, ERROR, "ref-not-in-inputs",
                f"ref('{clip(name)}') does not match inputs: it is listed as 'ref:{clip(name)}'; "
                f"write it as '{clip(name)}' in inputs{detail}",
            ))
        else:
            diagnostics.append(diagnostic(
                begin, finish, ERROR, "ref-not-in-inputs",
                f"ref('{clip(name)}') is not listed in inputs{detail}",
            ))
    return diagnostics


def bare_node(name: str, index: ProjectIndex) -> str | None:
    """Node id for the bare `kind_name` table form, e.g. source_orders."""
    for kind in sorted(SCHEMAS, key=len, reverse=True):
        if name.lower().startswith(f"{kind}_"):
            node = index.resolve(f"{kind}.{name[len(kind) + 1:]}")
            if node:
                return node
    return None


def check_tables(statements: list, masked_spans: list[tuple[int, int]], inputs: Inputs,
                 index: ProjectIndex, locator: SqlLocator, severity: int) -> list[dict]:
    from sqlglot import exp

    ctes = {cte.alias_or_name.lower() for tree in statements for cte in tree.find_all(exp.CTE)}
    created, targets = set(), set()
    for tree in statements:
        for create in tree.find_all(exp.Create):
            target = create.this.this if isinstance(create.this, exp.Schema) else create.this
            if isinstance(target, exp.Table):
                created.add(target.name.lower())
                targets.add(id(target))
    aliases = [f"input_{position}" for position in range(inputs.count)]
    diagnostics = []
    for tree in statements:
        for table in tree.find_all(exp.Table):
            span = table.meta.get("span")
            if (
                span is None or id(table) in targets or table.args.get("catalog")
                or not isinstance(table.this, exp.Identifier)
                or any(start < span[1] and span[0] < end for start, end in masked_spans)
            ):
                continue
            name, schema = table.name, table.db
            if "/" in name or "." in name:
                continue  # a quoted file path such as FROM 'data/orders.csv'
            if schema:
                if schema.lower() not in SCHEMAS:
                    continue  # another catalog or attached database, not a Seeknal node
                text = f"{schema}.{name}"
                node = index.resolve(text)
            else:
                text = name
                lowered = name.lower()
                if lowered in ctes or lowered in created:
                    continue
                if lowered == "__this__":
                    # The executor creates __THIS__ only for exactly one list-form input.
                    if inputs.count != 1:
                        begin, finish, exact = locator.range(*span)
                        reason = (
                            "__THIS__ is not created when inputs is a mapping; use $name"
                            if inputs.form == "mapping" else
                            f"__THIS__ is only available when the transform has exactly one input "
                            f"(it has {inputs.count})"
                        )
                        diagnostics.append(diagnostic(
                            begin, finish, ERROR, "this-unavailable",
                            reason + ("" if exact else locator.describe(span[0])),
                        ))
                    continue
                alias = INPUT_ALIAS.fullmatch(name)
                if alias:
                    if int(alias.group(1)) >= inputs.count:
                        begin, finish, exact = locator.range(*span)
                        reason = (
                            "input_N views are not created when inputs is a mapping; use $name"
                            if inputs.form == "mapping" else
                            f"{clip(name)} is out of range: this node declares {inputs.count} list input"
                            f"{'' if inputs.count == 1 else 's'}"
                        )
                        diagnostics.append(diagnostic(
                            begin, finish, ERROR, "input-out-of-range",
                            reason + ("" if exact else locator.describe(span[0])),
                        ))
                    continue
                node = bare_node(name, index)
            begin, finish, exact = locator.range(*span)
            detail = "" if exact else locator.describe(span[0])
            if node is None:
                suggestions = index.suggest(text, (*sorted(ctes), *aliases))
                diagnostics.append(diagnostic(
                    begin, finish, severity, "unknown-table",
                    did_you_mean(f"Unknown table '{clip(text)}'{detail}{index.not_indexed(text)}", suggestions), suggestions,
                ))
            elif node.lower() not in inputs.declared:
                diagnostics.append(diagnostic(
                    begin, finish, WARNING, "not-in-inputs",
                    f"{node} is used here but not listed in inputs{detail}",
                ))
    return diagnostics


# Column names (M3). Column truth per upstream node, first available wins:
# declared `columns:` (unless a last-run Parquet schema exists, which is then
# authoritative), inferred from the upstream transform's SQL, the last run's
# Parquet footer. Seeknal does not project sources to their declared columns,
# so only complete schemas (SQL outputs over complete inputs) give errors; all
# others give warnings. A name is reported only when every table it could
# belong to has known columns; anything not modelled makes columns unknown.

ORIGIN_RANK = {"inferred": 0, "declared": 1, "last_run": 2}
SPECIAL_COLUMNS = {"rowid", "all"}  # DuckDB pseudo column; GROUP/ORDER BY ALL


class TableResolver:
    """Maps a table reference in one transform's SQL to the project node the
    executor would read, mirroring check_tables; None when it is not a node."""

    def __init__(self, statements: list, inputs: Inputs, index: ProjectIndex, placeholders: dict) -> None:
        from sqlglot import exp

        self.inputs, self.index, self.placeholders = inputs, index, placeholders
        self.created = {
            (create.this.this if isinstance(create.this, exp.Schema) else create.this).name.lower()
            for tree in statements for create in tree.find_all(exp.Create)
            if isinstance(create.this, (exp.Schema, exp.Table))
        }

    def node(self, table) -> str | None:
        from sqlglot import exp

        span = table.meta.get("span")
        if span in self.placeholders:
            form, name = self.placeholders[span]
            if form == "input":
                target = self.inputs.mapping.get(name)
            else:
                target = name if name in self.inputs.lookup else None
            return self.index.resolve(target.removeprefix("ref:")) if target else None
        if table.args.get("catalog") or not isinstance(table.this, exp.Identifier):
            return None
        name, schema = table.name, table.db
        if schema:
            return self.index.resolve(f"{schema}.{name}") if schema.lower() in SCHEMAS else None
        lowered = name.lower()
        if lowered in self.created:
            return None
        if lowered == "__this__":
            target = self.inputs.positions[0] if self.inputs.count == 1 and self.inputs.positions else None
            return self.index.resolve(target) if target else None
        alias = INPUT_ALIAS.fullmatch(name)
        if alias:
            position = int(alias.group(1))
            target = self.inputs.positions[position] if position < len(self.inputs.positions) else None
            return self.index.resolve(target) if target else None
        return bare_node(name, self.index)


class Schema:
    """Column names of a node or query scope ("" marks an unnamed position),
    where they came from, and whether a miss against them is certain. Each
    position also has an info dict: "origin", and where known "type",
    "last_run_type", "via" (the info of the column it passes through), "span"
    (the SQL naming it) or "star" (expanded from *). `declared` keeps a node's
    declared names, which a last-run schema may lack."""

    def __init__(self, names: list[str] | None, origin: str | None, complete: bool = False,
                 columns: list[dict] | None = None, declared: list[str] | None = None) -> None:
        self.names, self.origin, self.complete, self.declared = names, origin, complete, declared
        self.columns = columns if columns is not None or names is None else [{"origin": origin} for _ in names]

    def usable(self) -> "Schema":
        """Unknown when any position is unnamed."""
        return self if self.names is not None and "" not in self.names else UNKNOWN


UNKNOWN = Schema(None, None)


class Source:
    """A table in a query scope with its schema, a label for messages and the
    project node, if any."""

    def __init__(self, schema: Schema, label: str, node: str | None = None, table=None) -> None:
        schema = schema.usable()
        self.names, self.origin, self.complete = schema.names, schema.origin, schema.complete
        self.columns = schema.columns
        self.declared = {name.lower() for name in schema.declared or []}
        self.label, self.node, self.table = label, node, table
        self.lowered = {name.lower() for name in self.names} if self.names is not None else None
        self.info = {
            name.lower(): info for name, info in reversed(list(zip(self.names, schema.columns)))
        } if self.names is not None else {}


def info_type(info: dict | None) -> str | None:
    """A column's type, following pass-through columns."""
    for _ in range(100):
        if info is None or info.get("type"):
            return info.get("type") if info else None
        info = info.get("via")
    return None


def weakest(origins) -> str | None:
    known = [origin for origin in origins if origin]
    return max(known, key=ORIGIN_RANK.__getitem__) if known else None


class SchemaResolver:
    """Column names of project nodes, memoised per lint, with cycle protection
    and a bounded number of inferred upstream schemas."""

    def __init__(self, project: Path, index: ProjectIndex) -> None:
        self.project, self.index = project, index
        self.memo: dict[str, Schema] = {}
        self.active: set[str] = set()
        self.budget = INFER_BUDGET
        self.annotate_spent = 0.0
        self.types: dict[str, object] = {}
        self.files: dict[str, NodeFile | None] = {}  # definition positions of the node files read so far
        self.files_capped = ""  # why further node files are not read, once that happens
        self.files_spent, self.files_bytes = 0.0, 0

    def schema(self, node: str, depth: int = 0) -> Schema:
        if node in self.memo:
            return self.memo[node]
        if node in self.active or depth > INFER_DEPTH:
            return UNKNOWN
        meta = self.index.meta.get(node, {})
        result = UNKNOWN
        if meta.get("columns"):
            # Declared names keep their declared type and origin; the last run only adds its type.
            types = meta.get("types") or {}
            declared = {name.lower(): types.get(name) for name in meta["columns"]}
            last_run = last_run_schema(self.project, node)
            if last_run:
                columns = []
                for name, run_type in last_run:
                    if name.lower() not in declared:
                        columns.append({"origin": "last_run", **({"type": run_type} if run_type else {})})
                        continue
                    info, written = {"origin": "declared"}, declared[name.lower()]
                    if written:
                        info["type"] = written
                    if run_type and not self.same_type(written, run_type):
                        info["last_run_type"] = run_type
                    columns.append(info)
                result = Schema([name for name, _ in last_run], "last_run", columns=columns, declared=meta["columns"])
            else:
                result = Schema(meta["columns"], "declared", columns=[
                    {"origin": "declared", **({"type": types[name]} if types.get(name) else {})} for name in meta["columns"]
                ], declared=meta["columns"])
        elif meta.get("kind") == "transform" and meta.get("sql") and self.budget > 0:
            self.budget -= 1
            self.active.add(node)
            try:
                result = self.infer(meta["sql"], inputs_from_data(meta.get("inputs")), depth)
            finally:
                self.active.discard(node)
        if result.names is None and not meta.get("columns"):
            last_run = last_run_schema(self.project, node)
            result = Schema([name for name, _ in last_run], "last_run", columns=[
                {"origin": "last_run", **({"type": run_type} if run_type else {})} for _, run_type in last_run
            ]) if last_run else UNKNOWN
        self.memo[node] = result
        return result

    def data_type(self, text: str | None):
        """sqlglot type for a type name, or None when it does not parse (e.g. float64)."""
        from sqlglot import exp

        if not text:
            return None
        if text not in self.types:
            try:
                self.types[text] = exp.DataType.build(text, dialect="duckdb")
            except Exception:
                self.types[text] = None
        return self.types[text]

    def same_type(self, written: str | None, other: str) -> bool:
        if not written:
            return False
        built, built_other = self.data_type(written), self.data_type(other)
        return written.upper() == other.upper() or (built is not None and built == built_other)

    def node_target(self, node: str) -> dict:
        meta = self.index.meta.get(node, {})
        target = {"kind": "node", "name": node}
        if meta.get("path"):
            target["file"] = meta["path"]
        schema = self.schema(node).usable()
        if schema.names is not None:
            # Declared wins, as for its columns, even when a last-run schema is read.
            declared = meta.get("columns")
            target["columns"], target["origin"] = (len(declared), "declared") if declared else (len(schema.names), schema.origin)
        return {**target, **self.definition(node)}

    def definition(self, node: str, column: str | None = None, info: dict | None = None) -> dict:
        """Where a node (its `name:` value or decorator) or one of its columns
        (declared key, else its select item in the node's SQL) is defined:
        {"path", "range"} in that file's UTF-16 units, or {"reason"}. Never raises."""
        if column is not None and (info or {}).get("origin") not in {"declared", "inferred"}:
            return {"reason": "known from last run only" if info else f"columns of {node} are unknown"}
        meta = self.index.meta.get(node, {})
        path = meta.get("path")
        try:
            if not path:
                found = None
            elif path.endswith(".py"):
                found = meta.get("definition") if column is None else (meta.get("column_definitions") or {}).get(column.lower())
            else:
                file = self.node_file(path)
                if file is None:
                    return {"reason": f"{node} is not looked up ({self.files_capped})"
                            if self.files_capped and path not in self.files else f"{path} could not be read"}
                if column is None:
                    found = file.name[1] if file.name and file.name[0] == node.partition(".")[2] else None
                elif info["origin"] == "declared":
                    found = file.columns.get(column.lower())
                elif info.get("star"):
                    return {"reason": f"selected with * in {node}"}
                elif info.get("span") is None:
                    found = None
                else:
                    found = file.sql_range(info["span"], meta.get("sql"))
        except Exception:  # a definition is optional and never costs hover or diagnostics
            found = None
        return {"path": path, "range": found} if found else {"reason": f"no exact position in {path or node}"}

    def node_file(self, path: str) -> "NodeFile | None":
        """Definition positions of one indexed YAML node file, read at most once
        per lint, within DEFINITION_FILES, DEFINITION_BUDGET and DEFINITION_BYTES."""
        if path not in self.files:
            if len(self.files) >= DEFINITION_FILES:
                self.files_capped = f"more than {DEFINITION_FILES} files"
            elif self.files_spent >= DEFINITION_BUDGET or self.files_bytes >= DEFINITION_BYTES:
                self.files_capped = "lookup budget spent"
            if self.files_capped:
                return None
            started = time.perf_counter()
            self.files[path], read = read_node_file(self.project, path)
            self.files_spent += time.perf_counter() - started
            self.files_bytes += read
        return self.files[path]

    def infer(self, sql: str, inputs: Inputs, depth: int) -> Schema:
        """Output columns of an upstream transform's final query."""
        from sqlglot import exp
        from sqlglot.optimizer.scope import traverse_scope

        try:
            masked, _, masked_spans, placeholders = mask_sql(sql, inputs.names if inputs.form == "mapping" else [])
            statements = parse_sql(masked)
            query = next((tree for tree in reversed(statements) if isinstance(tree, exp.Query)), None)
            scopes = traverse_scope(query) or [] if query is not None else []
        except Exception:  # an upstream we cannot analyse simply has unknown columns
            return UNKNOWN
        if not scopes:
            return UNKNOWN
        tables = TableResolver(statements, inputs, self.index, placeholders)
        output = analyse_scopes(scopes, tables, self, depth + 1)[1].get(id(scopes[-1]), UNKNOWN).usable()
        for info in output.columns or []:
            span = info.get("span")
            if span and any(start < span[1] and span[0] < end for start, end in masked_spans):
                del info["span"]  # a placeholder is not where the column is defined
        return output


def last_run_columns(project: Path, node: str) -> list[str] | None:
    """Top-level column names of the node's last-run output."""
    columns = last_run_schema(project, node)
    return [name for name, _ in columns] if columns else None


def last_run_schema(project: Path, node: str) -> list[tuple[str, str | None]] | None:
    """Top-level (name, DuckDB type) from the Parquet footer of the node's last-run
    output (the same files engine_bridge.preview reads); row data is never read."""
    kind, _, name = node.partition(".")
    if not name or kind in {"", ".", ".."} or any(character in node for character in "/\\\0"):
        return None
    root = project.resolve()
    for parts in (
        ("target", "intermediate", f"{kind}_{name}.parquet"),
        ("target", "cache", kind, f"{name}.parquet"),
    ):
        descriptor = open_inside(root, parts)
        if descriptor is not None:
            return parquet_schema_columns(descriptor)
    return None


def open_inside(root: Path, parts: tuple[str, ...]) -> int | None:
    """Open root/parts one component at a time, refusing a symlink at every
    level, so swapping any parent directory for a link cannot redirect the read
    outside the project. Non-blocking, so a FIFO cannot hang the lint."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        directory = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return None
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | nofollow, dir_fd=directory)
    except OSError:
        return None
    finally:
        os.close(directory)


DEFINITION_CACHE: "collections.OrderedDict[tuple[str, str], tuple[tuple, NodeFile | None]]" = collections.OrderedDict()


class NodeFile:
    """Definition positions in an upstream YAML node file, composed (never
    constructed) with the safe loader: the `name:` value, each declared column
    key and where the transform SQL sits. Ranges are UTF-16 LSP ranges in that
    file as the editor shows it (see /api/file), over its "\n"-separated lines
    (YAML also breaks lines at U+0085, U+2028 and U+2029, so its line marks are
    not used). Only positions are kept, not the text."""

    def __init__(self, text: str) -> None:
        # The editor gets the file as /api/file serves it: \r\n and lone \r become \n and a
        # BOM is kept, while libyaml's marks skip the BOM. Positions follow the editor's text.
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        bom = 1 if text.startswith("\ufeff") else 0
        if flow_too_deep(text) is not None:
            raise ValueError("nested too deeply")
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)(text[bom:])
        try:
            root = loader.get_single_node()
        finally:
            loader.dispose()
        size = expanded_size(root, YAML_NODE_LIMIT) if root is not None else 0
        if not isinstance(root, yaml.MappingNode) or size is None or size > YAML_NODE_LIMIT:
            raise ValueError("not a node mapping")
        lines = text.split("\n")
        starts = list(itertools.accumulate((len(line) + 1 for line in lines[:-1]), initial=0))
        column = utf16_columns(lines)

        def position(mark) -> tuple[int, int]:  # marks index code points
            offset = mark.index + bom
            line = bisect.bisect_right(starts, offset) - 1
            return line, offset - starts[line]

        def convert(node: yaml.Node) -> dict:
            (start_line, start), (end_line, end) = position(node.start_mark), position(node.end_mark)
            return {"start": {"line": start_line, "character": column(start_line, start)},
                    "end": {"line": end_line, "character": column(end_line, end)}}

        fields = {key.value: (key, value) for key, value in root.value if isinstance(key, yaml.ScalarNode)}
        name = fields.get("name", (None, None))[1]
        self.name = (name.value, convert(name)) if isinstance(name, yaml.ScalarNode) else None
        self.columns: dict[str, dict] = {}
        columns = fields.get("columns", (None, None))[1]
        if isinstance(columns, yaml.MappingNode):
            keys = [key for key, _ in columns.value]
        elif isinstance(columns, yaml.SequenceNode):
            keys = [
                next((value for key, value in item.value if getattr(key, "value", None) == "name"), None)
                if isinstance(item, yaml.MappingNode) else item for item in columns.value
            ]
        else:
            keys = []
        for key in keys:
            if isinstance(key, yaml.ScalarNode) and isinstance(key.value, str):
                self.columns.setdefault(key.value.lower(), convert(key))
        # The SQL: its digest (to match the index's copy), where it starts and its line starts,
        # with UTF-16 tables for its non-ASCII lines only.
        value = fields.get("transform", (None, None))[1]
        sql = value.value if isinstance(value, yaml.ScalarNode) and isinstance(value.value, str) else None
        self.sql_digest = hashlib.sha256(sql.encode("utf-8", "surrogatepass")).hexdigest() if sql is not None else None
        self.sql_origin = sql_origin(value, lines, position(value.start_mark), position(value.end_mark)) if sql is not None else None
        self.sql_starts: list[int] = []
        self.sql_tables: dict[int, list[int]] = {}
        if self.sql_origin is not None:
            self.sql_starts = [0, *(index + 1 for index, character in enumerate(sql) if character == "\n")]
            first = self.sql_origin[0]
            for line in range(first, min(first + len(self.sql_starts), len(lines))):
                if not lines[line].isascii():
                    self.sql_tables[line] = list(itertools.accumulate((2 if ord(item) > 0xFFFF else 1 for item in lines[line]), initial=0))

    def sql_range(self, span: tuple[int, int], sql: str | None) -> dict | None:
        """Range of SQL offsets [start, end) when the SQL maps exactly onto the file
        and is the SQL given (the index's copy)."""
        if self.sql_origin is None or sql is None or hashlib.sha256(sql.encode("utf-8", "surrogatepass")).hexdigest() != self.sql_digest:
            return None
        first, indent = self.sql_origin

        def convert(offset: int) -> dict:
            line = bisect.bisect_right(self.sql_starts, offset) - 1
            character = indent + offset - self.sql_starts[line]
            table = self.sql_tables.get(first + line)
            return {"line": first + line, "character": table[min(character, len(table) - 1)] if table else character}

        return {"start": convert(span[0]), "end": convert(span[1])}


def read_node_file(project: Path, relative: str) -> tuple[NodeFile | None, int]:
    """Definition positions of an indexed node file (seeknal/**.yml), opened
    without following a link at any level and read within INDEX_FILE_LIMIT,
    and the bytes read (0 from the cache). Cached in the process (least
    recently used out first) by inode, size, mtime and ctime. None when the
    file is unreadable or malformed."""
    parts = tuple(relative.split("/"))
    if parts[0] != "seeknal" or not relative.endswith(".yml") or any(part in {"", ".", ".."} for part in parts):
        return None, 0
    root = project.resolve()
    descriptor = open_inside(root, parts)
    if descriptor is None:
        return None, 0
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > INDEX_FILE_LIMIT:
            return None, 0
        key = (str(root), relative)
        signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        cached = DEFINITION_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            DEFINITION_CACHE.move_to_end(key)
            return cached[1], 0
        data = handle.read(INDEX_FILE_LIMIT + 1)
    try:
        file = NodeFile(data.decode("utf-8")) if len(data) <= INDEX_FILE_LIMIT else None
    except Exception:  # e.g. a YAML error or too deep: this file only loses its definitions
        file = None
    DEFINITION_CACHE[key] = (signature, file)
    DEFINITION_CACHE.move_to_end(key)
    while len(DEFINITION_CACHE) > DEFINITION_CACHE_LIMIT:
        DEFINITION_CACHE.popitem(last=False)
    return file, len(data)


PARQUET_ELEMENT_LIMIT = 100_000


def parquet_columns(source: Path | int) -> list[str] | None:
    columns = parquet_schema_columns(source)
    return [name for name, _ in columns] if columns else None


def parquet_schema_columns(source: Path | int) -> list[tuple[str, str | None]] | None:
    """Top-level (name, duckdb_type) via DuckDB's parquet_schema(), which reads only
    the footer. A path is opened first without following symlinks or blocking
    (a FIFO is rejected); an already-open descriptor is taken over. DuckDB
    reads it through /dev/fd/N on a separate connection that may access that
    one descriptor and nothing else, so the file cannot be swapped between the
    check and the read. The descriptor is always closed."""
    import duckdb

    if isinstance(source, int):
        descriptor = source
    else:
        try:
            descriptor = os.open(source, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return None
    try:
        info = os.fstat(descriptor)
        handle = f"/dev/fd/{descriptor}"
        if not stat.S_ISREG(info.st_mode) or info.st_size < 12 or not os.path.exists(handle):
            return None
        connection = duckdb.connect(":memory:", config={
            "autoinstall_known_extensions": False, "autoload_known_extensions": False,
            "threads": 1, "memory_limit": "128MB",
        })
        try:
            connection.execute("SET allowed_paths = ?", [[handle]])
            connection.execute("SET enable_external_access = false")
            connection.execute("SET lock_configuration = true")
            rows = connection.execute(
                "SELECT name, num_children, duckdb_type FROM parquet_schema(?)", [handle],
            ).fetchmany(PARQUET_ELEMENT_LIMIT + 1)
        finally:
            connection.close()
    except Exception:  # junk, truncated or hostile footer: unknown
        return None
    finally:
        os.close(descriptor)
    if len(rows) > PARQUET_ELEMENT_LIMIT:
        return None
    return top_level_names([(name, children or 0, kind) for name, children, kind in rows])


def top_level_names(elements: list[tuple]) -> list[tuple[str, str | None]] | None:
    """(name, type) of the children of the root schema element; nested groups
    are skipped as subtrees."""
    if not elements or any(not isinstance(children, int) or children < 0 for _, children, *_ in elements):
        return None
    names, position = [], 1
    for _ in range(elements[0][1]):
        if position >= len(elements) or not isinstance(elements[position][0], str):
            return None
        kind = elements[position][2] if len(elements[position]) > 2 else None
        names.append((elements[position][0], kind if isinstance(kind, str) and kind else None))
        pending = elements[position][1]
        position += 1
        while pending:
            if position >= len(elements):
                return None
            pending += elements[position][1] - 1
            position += 1
    return names or None


def analyse_scopes(scopes: list, tables: TableResolver, schemas: SchemaResolver,
                   depth: int = 0) -> tuple[dict, dict, dict]:
    """Sources of every scope, the output schema of every scope, innermost
    first (the order traverse_scope yields), and the column info of every
    named select item ({id: (projection, info)})."""
    from sqlglot import exp
    from sqlglot.optimizer.scope import Scope

    sources: dict[int, dict[str, Source]] = {}
    outputs: dict[int, Schema] = {}
    projections: dict[int, tuple] = {}
    for scope in scopes:
        found = {}
        for alias, value in scope.sources.items():
            if isinstance(value, exp.Table):
                node = tables.node(value)
                found[alias.lower()] = Source(schemas.schema(node, depth) if node else UNKNOWN, node or alias, node, value)
            elif isinstance(value, Scope):
                found[alias.lower()] = Source(outputs.get(id(value), UNKNOWN), alias or "the subquery")
            else:
                found[alias.lower()] = Source(UNKNOWN, alias or "the subquery")
        sources[id(scope)] = found
        outputs[id(scope)] = renamed_output(scope, scope_output(scope, sources, outputs, projections))
    annotate_outputs(scopes, sources, projections, schemas)
    return sources, outputs, projections


def annotate_outputs(scopes: list, sources: dict, projections: dict, schemas: SchemaResolver) -> None:
    """Types of computed select items from sqlglot's annotate_types, run on a
    copy of the tree whose node tables are renamed to typed schema entries and
    whose owned unqualified columns get their owner's qualifier (sqlglot types
    only qualified columns). No qualify(). A statement over ANNOTATE_NODE_LIMIT
    nodes is not annotated, and none starts once ANNOTATE_BUDGET is spent (one
    call may still overrun it). The collector is paused meanwhile, so a full
    collection is not billed to it."""
    from sqlglot import exp
    from sqlglot.optimizer.annotate_types import annotate_types
    from sqlglot.schema import MappingSchema

    pending = [(projection, info) for projection, info in projections.values() if info_type(info) is None]
    if not scopes or not pending or schemas.annotate_spent >= ANNOTATE_BUDGET:
        return
    if any(count >= ANNOTATE_NODE_LIMIT for count, _ in zip(itertools.count(), scopes[-1].expression.walk())):
        return
    collecting = gc.isenabled()
    gc.disable()
    started = time.perf_counter()
    try:
        root = scopes[-1].expression
        clone = root.copy()
        pairs = dict(zip(map(id, root.walk()), clone.walk()))
        typed: dict[str, dict] = {}
        for scope in scopes:
            found = sources[id(scope)]
            for alias, value in scope.sources.items():
                source = found.get(alias.lower())
                copy = pairs.get(id(value))
                if not isinstance(value, exp.Table) or copy is None or source is None or source.names is None:
                    continue
                columns = {}
                for name, info in zip(source.names, source.columns):
                    data_type = schemas.data_type(info_type(info))
                    if data_type is not None:
                        columns.setdefault(name, data_type)
                if not columns or not isinstance(value.this, exp.Identifier):
                    continue
                name = f"__studio_t{len(typed)}"
                typed[name] = columns
                if not copy.alias:
                    copy.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
                copy.set("this", exp.to_identifier(name))
                copy.set("db", None)
                copy.set("catalog", None)
            chain = scope_chain(scope)
            for column in scope.columns:
                if column.table or id(column) not in pairs:
                    continue
                owner = column_owner(column, chain, sources)
                if owner and owner[0] == "source":
                    pairs[id(column)].set("table", exp.to_identifier(owner[2]))
        annotate_types(clone, schema=MappingSchema(typed, dialect="duckdb"))
        for projection, info in pending:
            data_type = getattr(pairs.get(id(projection)), "type", None)
            if data_type is not None and not data_type.is_type(exp.DataType.Type.UNKNOWN, exp.DataType.Type.NULL):
                info["type"] = data_type.sql(dialect="duckdb")
    except Exception:  # types are optional: an expression sqlglot cannot annotate leaves them unknown
        pass
    finally:
        schemas.annotate_spent += time.perf_counter() - started
        if collecting:
            gc.enable()


def renamed_output(scope, schema: Schema) -> Schema:
    """Apply a CTE or derived-table column list, e.g. WITH r(n) AS (...)."""
    from sqlglot import exp

    parent = scope.expression.parent
    renamed = parent.alias_column_names if isinstance(parent, (exp.Subquery, exp.CTE)) else []
    if not renamed or schema.names is None:
        return schema
    names = list(renamed) + schema.names[len(renamed):]
    columns = schema.columns[:len(names)] + [{"origin": "inferred"} for _ in names[len(schema.columns):]]
    # A renamed column is defined by its name in the column list, not by the inner select item.
    identifiers = parent.args["alias"].columns
    for position in range(min(len(renamed), len(columns))):
        span = identifiers[position].meta.get("span") if position < len(identifiers) else None
        columns[position] = {"origin": columns[position]["origin"], "via": columns[position], **({"span": span} if span else {})}
    return Schema(names, schema.origin, schema.complete, columns)


def scope_output(scope, sources: dict, outputs: dict, projections: dict) -> Schema:
    from sqlglot import exp

    expression = scope.expression
    if isinstance(expression, exp.Union):
        branches = [outputs.get(id(branch), UNKNOWN) for branch in getattr(scope, "union_scopes", None) or []]
        if not branches:
            return UNKNOWN
        if not expression.args.get("by_name"):
            return branches[0]  # positional set operations take the first branch's names
        if any(branch.usable().names is None for branch in branches):
            return UNKNOWN
        merged = {
            name.lower(): (name, info) for branch in reversed(branches)
            for name, info in zip(reversed(branch.names), reversed(branch.columns))
        }
        items = list(merged.values())[::-1]
        return Schema([name for name, _ in items], weakest(branch.origin for branch in branches),
                      all(branch.complete for branch in branches), [info for _, info in items])
    if not isinstance(expression, exp.Select) or expression.find(exp.Pivot):
        alias = expression.args.get("alias") if isinstance(expression, exp.Unnest) else None
        columns = [column.name for column in alias.columns] if alias is not None and alias.columns else None
        return Schema(columns, "inferred", True) if columns else UNKNOWN
    found = sources[id(scope)]
    names, infos, origins, complete = [], [], ["inferred"], True
    selected = [found.get(alias.lower()) for alias in scope.selected_sources]
    for projection in expression.expressions:
        star = projection if isinstance(projection, exp.Star) else (
            projection.this if isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star) else None
        )
        if star is None:
            names.append(projection.alias_or_name)  # "" for unnamed expressions
            infos.append(projection_info(projection, scope, sources))
            projections[id(projection)] = (projection, infos[-1])
            continue
        expanded = [found.get(projection.table.lower())] if isinstance(projection, exp.Column) else selected
        star_columns = expand_star(star, expanded)
        if star_columns is None:
            return UNKNOWN  # SELECT * expands only over known schemas and modelled modifiers
        names.extend(name for name, _ in star_columns)
        infos.extend(info for _, info in star_columns)
        origins += ["last_run" if source.origin == "last_run" else "inferred" for source in expanded]
        complete = complete and all(source.complete for source in expanded)
    return Schema(names, weakest(origins), complete, infos)


def projection_info(projection, scope, sources: dict) -> dict:
    """A select item's column info; a plain column passes its owner's through.
    "span" is the SQL span naming it (its alias or column), its definition."""
    from sqlglot import exp

    inner = projection.this if isinstance(projection, exp.Alias) else projection
    info = {"origin": "inferred"}
    span = projection.args["alias"].meta.get("span") if isinstance(projection, exp.Alias) and projection.args.get("alias") else (
        projection.meta.get("span") if isinstance(projection, exp.Column) else None
    )
    if span is not None:
        info["span"] = span
    if isinstance(inner, exp.Column) and isinstance(inner.this, exp.Identifier):
        try:
            owner = column_owner(inner, scope_chain(scope), sources)
        except Exception:
            owner = None
        if owner and owner[0] == "source" and owner[3].info.get(inner.name.lower()):
            info["via"] = owner[3].info[inner.name.lower()]
    return info


def expand_star(star, expanded: list) -> list[tuple[str, dict]] | None:
    """(name, info) columns of *, t.* with EXCLUDE, REPLACE and RENAME; None when unknown."""
    from sqlglot import exp

    if not expanded or any(source is None or source.names is None for source in expanded):
        return None
    if set(key for key, value in star.args.items() if value) - {"except", "replace", "rename"}:
        return None
    columns = [item for source in expanded for item in zip(source.names, source.columns)]
    lowered = {name.lower() for name, _ in columns}
    excluded = {column.name.lower() for column in star.args.get("except") or []}
    renames = {}
    for item in star.args.get("rename") or []:
        if not isinstance(item, exp.Alias) or not isinstance(item.this, exp.Column) or not item.alias:
            return None
        renames[item.this.name.lower()] = item.alias
    replaced = set()
    for item in star.args.get("replace") or []:
        if not isinstance(item, exp.Alias) or item.alias.lower() not in lowered:
            return None  # REPLACE must name an existing column
        replaced.add(item.alias.lower())
    if not set(renames) <= lowered:
        return None
    return [
        (renames.get(name.lower(), name), {"origin": "inferred", "star": True} if name.lower() in replaced else
         {"origin": "inferred", "star": True, "via": info})
        for name, info in columns if name.lower() not in excluded
    ]


def scope_chain(scope) -> list:
    """The scope and the outer scopes whose tables it may also reference
    (correlated, lateral and DuckDB's implicit-lateral subqueries)."""
    from sqlglot.optimizer.scope import ScopeType

    chain = [scope]
    while chain[-1].parent is not None and chain[-1].scope_type not in {ScopeType.CTE, ScopeType.ROOT}:
        chain.append(chain[-1].parent)
    return chain


def ignored_column(column) -> bool:
    """Names that are not table columns: lambda parameters, list comprehension
    variables, keyword arguments, EXCLUDE/REPLACE lists and DuckDB pseudo columns."""
    from sqlglot import exp

    if not isinstance(column.this, exp.Identifier) or column.name.lower() in SPECIAL_COLUMNS:
        return True
    name = column.name.lower()
    node = column
    while node.parent is not None:
        parent = node.parent
        if isinstance(parent, exp.Star):
            return True
        if isinstance(parent, (exp.Kwarg, exp.PropertyEQ)) and parent.this is node:
            return True
        if not column.table and isinstance(parent, exp.Lambda) and name in {
            param.name.lower() for param in parent.expressions
        }:
            return True
        if (
            not column.table and isinstance(parent, exp.Comprehension)
            and isinstance(parent.expression, exp.Column) and parent.expression.name.lower() == name
        ):
            return True
        node = parent
    return False


def check_columns(statements: list, tables: TableResolver, schemas: SchemaResolver,
                  locator: SqlLocator, masked_spans: list[tuple[int, int]],
                  symbols: Symbols | None = None, label: str = "this node") -> list[dict]:
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    diagnostics, unknown = [], {}
    for statement in statements:
        try:
            scopes = traverse_scope(statement) or []
        except Exception:  # a statement sqlglot cannot scope is not checked
            continue
        sources, outputs, projections = analyse_scopes(scopes, tables, schemas)
        names = SymbolNames(statement, scopes, outputs, projections, tables, schemas, locator, masked_spans, label)
        if symbols is not None:
            try:
                names.declarations(symbols)
            except Exception:  # hover data is optional and never costs a diagnostic
                pass
        owners = {}
        for scope in scopes:
            for column in scope.columns:
                owners.setdefault(id(column), (scope, column))
        for scope, column in owners.values():
            span = column.meta.get("span")
            if (
                span is None or ignored_column(column)
                or any(start < span[1] and span[0] < end for start, end in masked_spans)
            ):
                continue  # template and $name placeholders are not real columns
            chain = scope_chain(scope)
            if symbols is not None:
                try:
                    names.column(symbols, column, chain, sources)
                except Exception:
                    pass
            candidates = column_sources(column, chain, sources)
            if candidates is None:
                continue
            missing = [source for source in candidates if source.names is None]
            for source in missing:
                if source.node and source.table is not None:
                    unknown.setdefault(source.node, source.table)
            if missing or not candidates:
                continue
            name = column.name.lower()
            if any(name in source.lowered for source in candidates):
                continue
            in_scope = selected_sources(chain, sources)
            if column.table and any(
                source.lowered is None or column.table.lower() in source.lowered for source in in_scope
            ):
                continue  # `t.x` may be field x of a struct column t
            # DuckDB lets select-list aliases be reused in the same SELECT, WHERE,
            # GROUP BY, HAVING and ORDER BY.
            aliases = set() if column.table else {
                projection.alias.lower() for item in chain if isinstance(item.expression, exp.Select)
                for projection in item.expression.expressions if isinstance(projection, exp.Alias)
            }
            if name in aliases:
                continue
            diagnostics.append(column_diagnostic(column.name, span, candidates, aliases, locator))
    for node, table in unknown.items():
        begin, finish, _ = locator.range(*table.meta["span"])
        diagnostics.append(diagnostic(
            begin, finish, INFO, "columns-unknown",
            f"Columns of {clip(node)} are unknown (no declared columns, no inferable SQL and no readable last-run output); "
            "its column references are not checked",
        ))
    return diagnostics


def column_owner(column, chain: list, sources: dict) -> tuple | None:
    """Owner of a column reference: ("source", scope, alias, source, also) for
    a qualified column, the one table in scope that has it (when no other has
    unknown columns), or the left table of the USING / NATURAL join that joins
    every table having it (the others in `also`); ("alias", scope, projection)
    for a reused select alias; ("ambiguous" | "unresolved",
    candidates, labels whose columns are unknown) otherwise. None when it
    cannot be told: an unknown qualifier or a struct field, as for diagnostics."""
    from sqlglot import exp

    chain = [scope for scope in chain if id(scope) in sources]
    if column.catalog:
        return None
    name = column.name.lower()
    if column.table:
        qualifier, schema = column.table.lower(), column.db.lower()
        for scope in chain:
            source = sources[id(scope)].get(qualifier)
            if source is None:
                continue
            if schema and (source.table is None or source.table.alias or source.table.db.lower() != schema):
                return None
            if source.lowered is None or name in source.lowered:
                return ("source", scope, column.table, source, [])
            if any(item.lowered is None or qualifier in item.lowered for item in selected_sources(chain, sources)):
                return None
            return ("unresolved", [source.label], [])
        return None
    for scope in chain:
        selected = [(alias, sources[id(scope)].get(alias.lower())) for alias in scope.selected_sources]
        selected = [(alias, source) for alias, source in selected if source is not None]
        shared = {source.label for _, source in selected if sum(item.label == source.label for _, item in selected) > 1}

        def label(alias: str, source: Source) -> str:
            return f"{source.label} ({alias})" if source.label in shared else source.label

        matching = [(alias, source) for alias, source in selected if source.lowered is not None and name in source.lowered]
        unknown = [label(alias, source) for alias, source in selected if source.lowered is None]
        if len(selected) == 1 and unknown:
            return ("source", scope, *selected[0], [])
        if matching and unknown:
            return ("unresolved", list(dict.fromkeys([label(*item) for item in matching] + unknown)), unknown)
        if len(matching) == 1:
            return ("source", scope, *matching[0], [])
        if matching:
            # Tables merged on this name by USING / NATURAL: each such join adds its own
            # table to the one earlier table having the name (or the group already merged).
            joined, order = set(), [alias.lower() for alias in scope.selected_sources]
            having = {alias.lower() for alias, _ in matching}
            for join in scope.expression.args.get("joins") or [] if isinstance(scope.expression, exp.Select) else []:
                right = join.this.alias_or_name.lower()
                if right in order and (
                    (join.args.get("method") or "").upper() == "NATURAL"
                    or name in {item.name.lower() for item in join.args.get("using") or []}
                ):
                    left = {alias for alias in order[:order.index(right)] if alias in having}
                    if len(left) > 1 and not left <= joined:
                        break  # DuckDB rejects USING when several left tables have the name
                    joined |= left | ({right} if right in having else set())
            else:
                if having <= joined:
                    also = list(dict.fromkeys(label(*item) for item in matching[1:]))
                    return ("source", scope, *matching[0], also)
            return ("ambiguous", list(dict.fromkeys(label(*item) for item in matching)), [])
        if unknown:
            return ("unresolved", unknown, unknown)
    # DuckDB resolves select aliases after table columns, also from a subquery (innermost first).
    for scope in chain:
        if isinstance(scope.expression, exp.Select):
            for projection in scope.expression.expressions:
                if isinstance(projection, exp.Alias) and projection.alias.lower() == name:
                    return ("alias", scope, projection)
    return ("unresolved", list(dict.fromkeys(source.label for source in selected_sources(chain, sources))), [])


class SymbolNames:
    """Hover targets for the tables, CTEs, aliases and columns of one statement."""

    def __init__(self, statement, scopes: list, outputs: dict, projections: dict, tables: TableResolver,
                 schemas: SchemaResolver, locator: SqlLocator, masked_spans: list, label: str) -> None:
        from sqlglot import exp

        self.statement, self.outputs, self.projections = statement, outputs, projections
        self.tables, self.schemas, self.locator, self.masked, self.label = tables, schemas, locator, masked_spans, label
        self.by_expression = {id(scope.expression): scope for scope in scopes}
        self.ctes = {}
        for cte in statement.find_all(exp.CTE):
            self.ctes.setdefault(cte.alias_or_name.lower(), cte)

    def range(self, span) -> tuple | None:
        """Exact buffer range of SQL offsets outside template placeholders, else None."""
        if span is None or (
            span not in self.tables.placeholders and any(start < span[1] and span[0] < end for start, end in self.masked)
        ):
            return None
        begin, finish, exact = self.locator.range(*span)
        return (begin, finish) if exact else None

    def add(self, symbols: Symbols, span, target: dict | None) -> None:
        found = self.range(span)
        if found is not None and target is not None:
            symbols.add(*found, target)

    def with_range(self, target: dict, span) -> dict:
        found = self.range(span)
        return {**target, "range": found} if found else target

    def cte_target(self, cte) -> dict:
        target = {"kind": "cte", "name": cte.alias_or_name}
        output = self.outputs.get(id(self.by_expression.get(id(cte.this))), UNKNOWN).usable()
        if output.names is not None:
            target["columns"] = len(output.names)
        alias = cte.args.get("alias")
        return self.with_range(target, alias.this.meta.get("span") if alias is not None and alias.this else None)

    def table_target(self, table) -> dict | None:
        """What a table reference stands for: a CTE, an input view or a node."""
        if not table.db and table.name.lower() in self.ctes and table.name.lower() not in self.tables.created:
            return self.cte_target(self.ctes[table.name.lower()])
        node = self.tables.node(table)
        if node is None:
            return None
        inputs, placeholder = self.tables.inputs, self.tables.placeholders.get(table.meta.get("span"))
        entry, written = None, table.name
        if placeholder and placeholder[0] == "input":
            entry, written = inputs.entries.get(placeholder[1]), f"${placeholder[1]}"
        elif placeholder is None and not table.db and table.name.lower() == "__this__":
            entry = inputs.entries.get(0)
        elif placeholder is None and not table.db and INPUT_ALIAS.fullmatch(table.name):
            entry = inputs.entries.get(int(INPUT_ALIAS.fullmatch(table.name).group(1)))
        else:
            return self.schemas.node_target(node)
        target = {"kind": "input", "name": written, "node": node}
        if self.schemas.index.meta.get(node, {}).get("path"):
            target["file"] = self.schemas.index.meta[node]["path"]
        return {**target, "range": entry} if entry else target

    def declaration_target(self, item) -> dict | None:
        """Target of a FROM item (a table or subquery) as its alias or name refers to it."""
        from sqlglot import exp

        alias = item.args.get("alias")
        if alias is None or not alias.name:
            return self.table_target(item) if isinstance(item, exp.Table) else None
        target = {"kind": "alias", "name": alias.name}
        named = self.table_target(item) if isinstance(item, exp.Table) else None
        if named is not None:
            target["of"] = named.get("node") or named["name"]
        elif isinstance(item, exp.Subquery):
            target["of"] = "the subquery"
        return self.with_range(target, alias.this.meta.get("span") if alias.this else None)

    def scope_label(self, scope) -> str:
        from sqlglot import exp

        node = scope.expression
        while isinstance(node.parent, exp.Union):
            node = node.parent
        if isinstance(node.parent, exp.CTE):
            return node.parent.alias_or_name
        if isinstance(node.parent, exp.Subquery):
            return node.parent.alias or "the subquery"
        return self.label

    def projection_target(self, scope, projection) -> dict:
        from sqlglot import exp

        target = {"kind": "column", "name": projection.alias, "origin": "inferred"}
        top = scope.expression
        while isinstance(top.parent, exp.Union):
            top = top.parent
        first = top
        while isinstance(first, exp.Union):
            first = first.this
        # A positional set operation takes its names from the first branch only.
        if first is scope.expression or any(
            isinstance(node, exp.Union) and node.args.get("by_name") for node in (top, *top.find_all(exp.Union))
        ):
            target["owner"] = self.scope_label(scope)
        kind = info_type(self.projections.get(id(projection), (None, None))[1])
        if kind:
            target["type"] = kind
        return self.with_range(target, projection.args["alias"].meta.get("span"))

    def declarations(self, symbols: Symbols) -> None:
        from sqlglot import exp

        created = set()
        for create in self.statement.find_all(exp.Create):
            created.add(id(create.this.this if isinstance(create.this, exp.Schema) else create.this))
        for table in self.statement.find_all(exp.Table):
            if id(table) in created or not isinstance(table.this, exp.Identifier):
                continue
            self.add(symbols, table.meta.get("span"), self.table_target(table))
            alias = table.args.get("alias")
            if alias is not None and alias.this:
                self.add(symbols, alias.this.meta.get("span"), self.declaration_target(table))
        for subquery in self.statement.find_all(exp.Subquery):
            alias = subquery.args.get("alias")
            if alias is not None and alias.this:
                self.add(symbols, alias.this.meta.get("span"), self.declaration_target(subquery))
        for cte in self.statement.find_all(exp.CTE):
            alias = cte.args.get("alias")
            if alias is not None and alias.this:
                self.add(symbols, alias.this.meta.get("span"), self.cte_target(cte))
        for scope in self.by_expression.values():
            if isinstance(scope.expression, exp.Select):
                for projection in scope.expression.expressions:
                    if isinstance(projection, exp.Alias) and projection.args.get("alias") is not None:
                        self.add(symbols, projection.args["alias"].meta.get("span"), self.projection_target(scope, projection))

    def column(self, symbols: Symbols, column, chain: list, sources: dict) -> None:
        owner = column_owner(column, chain, sources)
        if owner is None:
            return
        if owner[0] == "source":
            source, also = owner[3], owner[4]
            info = source.info.get(column.name.lower())
            target = {"kind": "column", "name": column.name, "owner": source.label}
            if info is not None:
                target["origin"] = info["origin"]
                if info_type(info):
                    target["type"] = info_type(info)
                if info.get("last_run_type"):
                    target["last_run_type"] = info["last_run_type"]
            if also:
                target["also"] = also
            if source.node is not None:
                target.update(self.schemas.definition(source.node, column.name, info))
            elif self.range((info or {}).get("span")):
                target["range"] = self.range(info["span"])  # a CTE or subquery select item in this buffer
            else:
                target["reason"] = (
                    f"columns of {source.label} are unknown" if info is None else
                    f"selected with * in {source.label}" if info.get("star") else "no exact position"
                )
            if column.table:
                item = next((node for alias, (node, _) in owner[1].selected_sources.items()
                             if alias.lower() == owner[2].lower()), None)
                self.add(symbols, column.meta.get("qualifier_span"), self.declaration_target(item) if item is not None else None)
        elif owner[0] == "alias":
            target = self.projection_target(owner[1], owner[2])
        else:
            target = {"kind": "column", "name": column.name, "origin": owner[0], "candidates": owner[1]}
            if owner[2]:
                target["unknown"] = owner[2]
            target["reason"] = (
                f"ambiguous: {' or '.join(owner[1])}" if owner[0] == "ambiguous" else
                f"columns of {', '.join(owner[2])} are unknown" if owner[2] else
                "not found" + (f" in {' or '.join(owner[1])}" if owner[1] else "")
            )
            # Declared wins: a declared name the last run lacks still goes to its declared key
            # (not when it is uncertain because another table's columns are unknown).
            name = column.name.lower()
            declaring = [
                source for source in column_sources(column, chain, sources) or []
                if source.node and name in source.declared and name not in (source.lowered or set())
            ] if owner[0] == "unresolved" and not owner[2] else []
            if len({source.node for source in declaring}) == 1:
                found = self.schemas.definition(declaring[0].node, column.name, {"origin": "declared"})
                target.update(found, owner=declaring[0].label)
                if "range" in found:
                    del target["reason"]
        self.add(symbols, column.meta.get("span"), target)


def selected_sources(chain: list, sources: dict) -> list[Source]:
    return [
        source for scope in chain for alias, source in sources[id(scope)].items()
        if alias in {selected.lower() for selected in scope.selected_sources}
    ]


def column_sources(column, chain: list, sources: dict) -> list[Source] | None:
    """Tables a column may belong to, or None when it is not checkable (an
    unknown qualifier, which DuckDB may read as struct field access)."""
    if column.catalog:
        return None
    qualifier, schema = column.table.lower(), column.db.lower()
    if not qualifier:
        return selected_sources(chain, sources) or None
    for scope in chain:
        source = sources[id(scope)].get(qualifier)
        if source is None:
            continue
        if schema:
            table = source.table
            if table is None or table.alias or table.db.lower() != schema:
                return None
        return [source]
    return None


def column_diagnostic(name: str, span: tuple[int, int], candidates: list[Source], aliases: set[str],
                      locator: SqlLocator) -> dict:
    # A node with declared columns is described as declared, as hover does, even
    # when its last run adds names; severities follow `complete` and do not change.
    origin = weakest("declared" if source.declared else source.origin for source in candidates)
    complete = all(source.complete for source in candidates)
    declaring = list(dict.fromkeys(source.label for source in candidates if name.lower() in source.declared))
    if declaring:
        # Declared, but the last-run schema the names come from does not have it (e.g. not re-run yet).
        where = clip(declaring[0] if len(declaring) == 1 else ", ".join(declaring[:-1]) + f" or {declaring[-1]}", 300)
        message = f"Column '{clip(name)}' is declared but not in the last run output of {where}"
        begin, finish, exact = locator.range(*span)
        item = diagnostic(begin, finish, ERROR if complete else WARNING, "unknown-column",
                          message + ("" if exact else locator.describe(span[0])))
        item["data"] = {"schema_origin": "last_run"}
        return item
    known = {known.lower(): known for source in candidates for known in source.names}
    for alias in aliases:
        known.setdefault(alias, alias)
    close = difflib.get_close_matches(name.lower(), sorted(known), n=3, cutoff=0.6)
    suggestions = [known[item] for item in close]
    labels = list(dict.fromkeys(source.label for source in candidates))
    where = clip(labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + f" or {labels[-1]}", 300)
    if origin == "declared" and len(labels) == 1:
        message, note = f"Column '{clip(name)}' is not in the declared columns of {where}", ""
    else:
        message = f"Column '{clip(name)}' not found in {where}"
        note = (
            " (from last run)" if origin == "last_run" else
            " (declared columns may be incomplete)" if origin == "declared" else
            "" if complete else " (inferred from declared columns, which may be incomplete)"
        )
    message = did_you_mean(message, suggestions)
    begin, finish, exact = locator.range(*span)
    if not exact:
        message += locator.describe(span[0])
    item = diagnostic(begin, finish, ERROR if complete else WARNING, "unknown-column", message + note, suggestions)
    item.setdefault("data", {})["schema_origin"] = origin
    return item
