#!/usr/bin/env python3
"""Small JSON bridge executed with Seeknal's Python environment."""

from __future__ import annotations

import json
import os
import re
import resource
import shutil
import stat
import sys
import hashlib
from collections.abc import Iterable
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

# The graph cold-starts Seeknal and reads every definition. Studio's service and
# its agent worker both wait this long for one graph snapshot.
GRAPH_TIMEOUT_SECONDS = 90


def draft_options() -> dict:
    """Return draft capabilities from the installed Seeknal runtime."""
    from seeknal.ask.agents.tools.apply_draft import _KIND_DIR_MAP
    from seeknal.workflow.draft import NODE_TYPES, PYTHON_TEMPLATE_FILES

    # NODE_TYPES maps CLI aliases (feature-group, feature_group) to one kind;
    # offer each kind once, under its hyphenated CLI spelling when it has one.
    spellings: dict[str, str] = {}
    for value, normalized in sorted(NODE_TYPES.items()):
        preferred = normalized.replace("_", "-")
        if normalized not in spellings or value == preferred:
            spellings[normalized] = value
    supported = []
    excluded = []
    for value, normalized in sorted((value, normalized) for normalized, value in spellings.items()):
        item = {
            "value": value,
            "normalized": normalized,
            "python_supported": normalized in PYTHON_TEMPLATE_FILES,
        }
        if normalized in _KIND_DIR_MAP:
            supported.append(item)
        else:
            excluded.append({
                **item,
                "reason": "installed draft resolver cannot map this kind to a managed target",
            })
    return {
        "node_types": supported,
        "excluded_node_types": excluded,
    }


def graph(project: Path) -> dict:
    from seeknal.cli.main import _build_manifest_from_dag
    from seeknal.workflow.state import load_state

    project = project.resolve()
    builder = _graph_builder(project)
    builder.build()
    manifest = _build_manifest_from_dag(builder, project.name)
    state = load_state(project / "target" / "run_state.json")
    states = state.nodes if state else {}
    nodes = []
    for node_id, node in manifest.nodes.items():
        item_state = states.get(node_id)
        if not node.file_path:
            raise ValueError(f"manifest node has no file path: {node_id}")
        path = Path(node.file_path).resolve().relative_to(project).as_posix()
        nodes.append({
            "id": node_id,
            "name": node.name,
            "kind": node.node_type.value,
            "path": path,
            "description": node.description,
            "columns": list(node.columns),
            "row_count": item_state.row_count if item_state else None,
            "status": item_state.status if item_state else "not_run",
        })
    parse_issues = [
        {"path": None, "reason": error.replace(str(project), ".")[:500]}
        for error in builder.get_parse_errors()
        if error not in {issue["reason"] for issue in builder.advisory_issues}
    ]
    issues = [*builder.advisory_issues, *parse_issues]
    return {
        "nodes": sorted(nodes, key=lambda item: item["id"]),
        "edges": [
            {"source": edge.from_node, "target": edge.to_node}
            for edge in manifest.edges
        ],
        "advisory": {"complete": not issues, "issues": issues},
    }


def _graph_builder(project: Path):
    """SDK DAG builder whose Python discovery is static and advisory only."""
    from seeknal.workflow.dag import DAGBuilder

    class AdvisoryDAGBuilder(DAGBuilder):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.advisory_issues: list[dict[str, object]] = []

        def _parse_python_file(self, file_path: Path) -> None:
            _graph_parse_python(self, file_path)

        def _discover_yaml_files(self) -> list[Path]:
            return _graph_discover_yaml(self, super()._discover_yaml_files())

        def build(self) -> None:
            _graph_build(self)

    return AdvisoryDAGBuilder(project_path=project)


def _graph_build(builder) -> None:
    """Native build sequence with unsafe YAML paths filtered before reads."""
    common_dir = builder.seeknal_dir / "common"
    if common_dir.is_dir():
        if _graph_safe_path(builder.project_path, common_dir, directory=True):
            from seeknal.workflow.common.loader import load_common_config

            builder._common_config = load_common_config(common_dir)
        else:
            _graph_issue(builder, common_dir, "Common-config directory path is unsafe; config skipped")
    yaml_files = builder._discover_yaml_files()
    python_files = builder._discover_python_files()
    if not yaml_files and not python_files and not builder.advisory_issues:
        raise ValueError(f"No YAML or Python files found in {builder.seeknal_dir}")
    for yaml_file in yaml_files:
        builder._parse_yaml_file(yaml_file)
    for py_file in python_files:
        builder._parse_python_file(py_file)
    for node in builder.nodes.values():
        builder._extract_dependencies(node)
    builder._build_adjacency_lists()


def _graph_safe_path(project: Path, path: Path, *, directory: bool = False) -> bool:
    """Open a project-relative path without following any in-project symlink."""
    from studio_lint import open_inside

    try:
        parts = path.absolute().relative_to(project).parts
    except ValueError:
        return False
    if not parts or parts[0] != "seeknal" or any(part in {"", ".", ".."} for part in parts):
        return False
    descriptor = open_inside(project, parts)
    if descriptor is None:
        return False
    try:
        mode = os.fstat(descriptor).st_mode
        return stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)
    finally:
        os.close(descriptor)


def _graph_discover_yaml(builder, native_files: list[Path]) -> list[Path]:
    """Keep native discovery order for safe leaves and report unsafe components."""
    safe = []
    for path in native_files:
        if _graph_safe_path(builder.project_path, path):
            safe.append(path)
        else:
            _graph_issue(builder, path, "YAML node path is unsafe or unreadable; node skipped")
    for directory, folders, names in os.walk(builder.seeknal_dir, followlinks=False):
        root = Path(directory)
        for name in folders:
            path = root / name
            if path.is_symlink():
                _graph_issue(builder, path, "YAML directory path is unsafe; contents skipped")
        for name in names:
            path = root / name
            if path.suffix == ".yml" and path.is_symlink() and path not in native_files:
                _graph_issue(builder, path, "YAML node path is unsafe; node skipped")
    return safe


def _graph_issue(builder, file_path: Path, reason: str) -> None:
    try:
        path = file_path.absolute().relative_to(builder.project_path).as_posix()
    except ValueError:
        path = file_path.name
    issue = {"path": path, "reason": reason[:500]}
    if issue not in builder.advisory_issues:
        builder.advisory_issues.append(issue)
        builder._parse_errors.append(reason[:500])


def _graph_literal(node, default=None):
    """Literal decorator metadata only; a sentinel marks dynamic expressions."""
    import ast

    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return default


_GRAPH_DYNAMIC = object()
_GRAPH_DECORATOR_FIELDS = {
    "source": ("name", "source", "table", "columns", "tags", "materialization"),
    "transform": ("name", "sql", "inputs", "tags", "materialization"),
    "feature_group": ("name", "entity", "features", "inputs", "materialization", "tags"),
    "second_order_aggregation": (
        "name", "id_col", "feature_date_col", "features", "application_date_col",
        "description", "owner", "tags", "materialization",
    ),
}


def _graph_parse_python(builder, file_path: Path) -> None:
    """Add literal decorated Python nodes without importing or evaluating them."""
    import ast
    from seeknal.workflow.dag import DAGNode
    from studio_lint import INDEX_FILE_LIMIT, open_inside

    project = builder.project_path
    try:
        relative = file_path.absolute().relative_to(project)
        parts = relative.parts
        if not parts or parts[0] != "seeknal" or any(part in {"", ".", ".."} for part in parts):
            _graph_issue(builder, file_path, "Python pipeline path is unsafe or exceeds the advisory size limit")
            return
        descriptor = open_inside(project, parts)
        if descriptor is None:
            _graph_issue(builder, file_path, "Python pipeline path is unsafe or unreadable")
            return
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            data = handle.read(INDEX_FILE_LIMIT + 1) if stat.S_ISREG(info.st_mode) else b""
        if not stat.S_ISREG(info.st_mode) or len(data) > INDEX_FILE_LIMIT:
            _graph_issue(builder, file_path, "Python pipeline path is unsafe or exceeds the advisory size limit")
            return
        text = data.decode("utf-8")
        tree = ast.parse(text, filename=str(file_path))
    except (OSError, UnicodeError) as error:
        _graph_issue(builder, file_path, f"Python pipeline could not be read: {type(error).__name__}")
        return
    except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
        _graph_issue(builder, file_path, f"Python pipeline could not be parsed: {type(error).__name__}")
        return

    decorator_names = {*_GRAPH_DECORATOR_FIELDS, "materialize"}
    aliases = {
        alias.asname or alias.name: alias.name
        for statement in tree.body
        if isinstance(statement, ast.ImportFrom)
        and statement.module in {"seeknal.pipeline", "seeknal.pipeline.decorators"}
        for alias in statement.names
        if alias.name in decorator_names
    }
    modules = {
        alias.asname or alias.name
        for statement in tree.body if isinstance(statement, ast.Import)
        for alias in statement.names
        if alias.name in {"seeknal.pipeline", "seeknal.pipeline.decorators"}
    }
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in function.decorator_list:
            call = decorator if isinstance(decorator, ast.Call) else None
            target = call.func if call else decorator
            kind = _graph_decorator_kind(target, aliases, modules)
            if kind not in _GRAPH_DECORATOR_FIELDS:
                if call is not None and kind != "materialize":
                    _graph_issue(
                        builder, file_path,
                        f"Decorator on {function.name} could not be identified statically; possible node omitted",
                    )
                continue
            if call is None:
                _graph_issue(builder, file_path, f"@{kind} on {function.name} is dynamic; node omitted")
                continue
            values = _graph_decorator_values(call, _GRAPH_DECORATOR_FIELDS[kind])
            name = values.get("name", None)
            if name is _GRAPH_DYNAMIC:
                _graph_issue(builder, file_path, f"@{kind} name on {function.name} is dynamic; node omitted")
                continue
            if name is None and kind in {"transform", "feature_group"}:
                name = function.name
            if not isinstance(name, str) or not name:
                _graph_issue(builder, file_path, f"@{kind} on {function.name} has no literal name; node omitted")
                continue
            dynamic = sorted(key for key, value in values.items() if value is _GRAPH_DYNAMIC)
            if dynamic:
                _graph_issue(
                    builder, file_path,
                    f"{kind}.{name} has dynamic decorator metadata: {', '.join(dynamic)}",
                )
            data = _graph_python_data(kind, name, values, function, builder, file_path)
            qualified = f"{kind}.{name}"
            if qualified in builder.nodes:
                _graph_issue(builder, file_path, f"Duplicate node '{qualified}' in Python pipeline")
                continue
            description, owner, tags = data.get("description"), data.get("owner"), data.get("tags")
            builder.nodes[qualified] = DAGNode(
                qualified_name=qualified,
                kind=builder.KIND_MAP[kind],
                name=name,
                file_path=str(project / relative),
                yaml_data=data,
                description=description if isinstance(description, str) else None,
                owner=owner if isinstance(owner, str) else None,
                tags=[tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
            )


def _graph_decorator_kind(target, aliases: dict[str, str], modules: set[str]) -> str | None:
    import ast

    if isinstance(target, ast.Name):
        return aliases.get(target.id)
    if not isinstance(target, ast.Attribute):
        return None
    parts = []
    node = target
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    dotted = ".".join(reversed(parts))
    base, _, kind = dotted.rpartition(".")
    return kind if base in modules and kind in {*_GRAPH_DECORATOR_FIELDS, "materialize"} else None


def _graph_decorator_values(call, fields: tuple[str, ...]) -> dict[str, object]:
    values = {
        field: _graph_literal(value, _GRAPH_DYNAMIC)
        for field, value in zip(fields, call.args)
    }
    for keyword in call.keywords:
        if keyword.arg is not None:
            values[keyword.arg] = _graph_literal(keyword.value, _GRAPH_DYNAMIC)
    return values


def _graph_python_data(kind: str, name: str, values: dict[str, object], function, builder, file_path: Path) -> dict[str, object]:
    data: dict[str, object] = {"kind": kind, "name": name}
    for field in ("description", "owner", "source", "table", "columns", "entity", "features"):
        value = values.get(field)
        if value is not _GRAPH_DYNAMIC and value is not None:
            if field in {"description", "owner"} and not isinstance(value, str):
                _graph_issue(builder, file_path, f"{kind}.{name} {field} is not literal text")
                continue
            data[field] = value
    tags = values.get("tags")
    data["tags"] = tags if isinstance(tags, list) and all(isinstance(tag, str) for tag in tags) else []
    if tags is not None and tags is not _GRAPH_DYNAMIC and data["tags"] != tags:
        _graph_issue(builder, file_path, f"{kind}.{name} tags are not a literal list of strings")
    inputs = values.get("inputs")
    dependencies = []
    if inputs is not None and inputs is not _GRAPH_DYNAMIC:
        if isinstance(inputs, list) and all(isinstance(item, str) for item in inputs):
            dependencies.extend(inputs)
        else:
            _graph_issue(builder, file_path, f"{kind}.{name} inputs are not a literal list of node ids")
    dependencies.extend(_graph_function_refs(function, builder, file_path, f"{kind}.{name}"))
    dependencies = list(dict.fromkeys(dependencies))
    if dependencies:
        data["inputs"] = [{"ref": dependency} for dependency in dependencies]
    if kind == "second_order_aggregation" and dependencies:
        data["source"] = dependencies[0]
    return data


def _graph_function_refs(function, builder, file_path: Path, node_id: str) -> list[str]:
    import ast

    refs = []

    def is_ref(call):
        return (
            isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == "ref" and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "ctx"
        )

    class RefVisitor(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call):
            call = node
            if is_ref(call):
                value = _graph_literal(call.args[0], _GRAPH_DYNAMIC) if call.args else _GRAPH_DYNAMIC
                if isinstance(value, str) and value:
                    refs.append(value)
                else:
                    _graph_issue(builder, file_path, f"{node_id} has a dynamic ctx.ref dependency")
            self.generic_visit(call)

        def skip_nested(self, node):
            if any(is_ref(child) for child in ast.walk(node)):
                _graph_issue(builder, file_path, f"{node_id} has nested-scope dependencies that are not resolved statically")

        visit_FunctionDef = skip_nested
        visit_AsyncFunctionDef = skip_nested
        visit_Lambda = skip_nested
        visit_ClassDef = skip_nested

    visitor = RefVisitor()
    for statement in function.body:
        visitor.visit(statement)
    return refs


def preview(project: Path, node_id: str) -> dict:
    import duckdb

    kind, separator, name = node_id.partition(".")
    if not separator or not kind.replace("_", "").isalnum() or not name.replace("_", "").isalnum():
        raise ValueError("invalid node identifier")
    candidates = [
        project / "target" / "intermediate" / f"{kind}_{name}.parquet",
        project / "target" / "cache" / kind / f"{name}.parquet",
    ]
    target = next(
        (
            path
            for path in candidates
            if path.is_file()
            and not path.is_symlink()
            and project in path.resolve().parents
        ),
        None,
    )
    if target is None:
        raise FileNotFoundError(f"no output for {node_id}; run the pipeline first")
    escaped = str(target).replace("'", "''")
    connection = duckdb.connect(":memory:")
    try:
        cursor = connection.execute(f"SELECT * FROM read_parquet('{escaped}') LIMIT 100")
        columns = [entry[0] for entry in cursor.description]
        rows = cursor.fetchall()
        count_row = connection.execute(
            f"SELECT COUNT(*) FROM read_parquet('{escaped}')"
        ).fetchone()
        if count_row is None:
            raise RuntimeError("preview row count query returned no result")
        row_count = count_row[0]
    finally:
        connection.close()
    return {
        "node": node_id,
        "columns": columns,
        "rows": [[str(value) if value is not None else None for value in row] for row in rows],
        "row_count": row_count,
        "output_path": target.relative_to(project).as_posix(),
    }


def _canonical_project_path(project: Path, lexical: Path, message: str) -> Path:
    """Reject symlinked lexical paths before returning a canonical project path."""
    project = project.resolve()
    if lexical.is_symlink():
        raise ValueError(message)
    resolved = lexical.resolve()
    if project not in resolved.parents or resolved != lexical.absolute():
        raise ValueError(message)
    return resolved


def draft_details(project: Path, relative: str) -> dict:
    from seeknal.ask.agents.tools.apply_draft import _resolve_python_target, _resolve_yaml_target

    draft_lexical = project / relative
    draft = _canonical_project_path(
        project, draft_lexical, "draft path is outside .seeknal/drafts or uses a symlink",
    )
    drafts_root = (project / ".seeknal" / "drafts").resolve()
    if drafts_root not in draft.parents or draft.suffix not in {".yml", ".yaml", ".py"}:
        raise ValueError("draft path is outside .seeknal/drafts")
    if not draft.is_file():
        raise ValueError("draft file is missing or unsafe")
    content = draft.read_text()
    if draft.suffix == ".py":
        kind, name, target = _resolve_python_target(draft, content, project)
    else:
        kind, name, target = _resolve_yaml_target(content, project)
    target = _canonical_project_path(
        project, target, "resolved target is outside project or uses a symlink",
    )
    return {"kind": kind, "name": name, "destination": target.relative_to(project).as_posix()}


def editor_details(project: Path, relative: str, content: str) -> dict:
    """Resolve editor content with the SDK's canonical draft target rules."""
    from seeknal.ask.agents.tools.apply_draft import _resolve_python_target, _resolve_yaml_target

    source_lexical = project / relative
    source = _canonical_project_path(
        project, source_lexical, "editor path is outside supported Seeknal files or uses a symlink",
    )
    active_root = (project / "seeknal").resolve()
    drafts_root = (project / ".seeknal" / "drafts").resolve()
    if (
        (active_root not in source.parents and drafts_root not in source.parents)
        or source.suffix not in {".yml", ".yaml", ".py"}
    ):
        raise ValueError("editor path is outside supported Seeknal files")
    if source.suffix == ".py":
        kind, name, target = _resolve_python_target(source, content, project)
    else:
        kind, name, target = _resolve_yaml_target(content, project)
    target = _canonical_project_path(
        project, target, "resolved target is outside project or uses a symlink",
    )
    return {"kind": kind, "name": name, "destination": target.relative_to(project).as_posix()}


def _input_table_replacements(refs: Iterable[object], *, preview: bool) -> dict[str, str]:
    """Build unambiguous canonical/legacy spellings for declared inputs."""
    replacements: dict[str, str] = {}
    legacy_owners: dict[str, str] = {}
    for number, ref in enumerate(refs):
        if not isinstance(ref, str) or not re.fullmatch(r"[a-z_]+\.[A-Za-z0-9_-]+", ref):
            raise ValueError("transform input ref is invalid")
        canonical, legacy = ref.lower(), ref.replace(".", "_").lower()
        if legacy in legacy_owners and legacy_owners[legacy] != canonical:
            raise ValueError(f"declared inputs have a conflicting table spelling: {legacy}")
        legacy_owners[legacy] = canonical
        target = f"input_{number}" if preview else ref.replace(".", "_")
        spellings = (canonical, legacy) if preview else (canonical, f"input_{number}")
        for spelling in spellings:
            if spelling in replacements and replacements[spelling].lower() != target.lower():
                raise ValueError(f"declared inputs have a conflicting table spelling: {spelling}")
            replacements[spelling] = target
    return replacements


def _login_goes_elsewhere(kind: str, params: dict) -> str | None:
    """Why a draft's source must not be contacted, if it has one of your logins.

    Seeknal fills a source from your saved connection and your shell, and lets
    the draft replace any part of that, also the address.
    """
    if kind == "iceberg":
        from seeknal.utils.lakekeeper import lakekeeper_uri_from_env

        login = ("KEYCLOAK_TOKEN_URL", "KEYCLOAK_CLIENT_ID", "KEYCLOAK_CLIENT_SECRET")
        own = lakekeeper_uri_from_env().rstrip("/")
        if "catalog_uri" in params and all(os.environ.get(name) for name in login) \
                and str(params["catalog_uri"]).rstrip("/") != own:
            return "the draft names a catalog that is not your LAKEKEEPER_URI, and it would receive a token of your login"
        return None

    # The values become "key=value" pairs in one text, where the last one wins.
    # PostgreSQL's client splits that text by bytes, and to some systems a byte
    # of a non-ASCII letter is a space. A quote can end a value too.
    if any(re.search(r"[^!-~]|['\\]", str(params.get(name, ""))) for name in ("host", "port", "user", "password", "database")):
        return "a connection value contains a space, a quote, a backslash or a non-ASCII character"
    saved = None
    if params.get("connection"):
        from seeknal.workflow.materialization.profile_loader import ProfileLoader

        try:
            saved = ProfileLoader().load_connection_profile(params["connection"])
        except Exception:
            pass  # Seeknal then uses only the draft's own values.
    if saved is None:
        own_server = (os.environ.get("PGHOST", "localhost"), os.environ.get("PGPORT", "5432"))
        if (str(params.get("host", "localhost")), str(params.get("port", 5432))) != own_server:
            # PostgreSQL's client adds these passwords by itself, for any server.
            for name in ("PGPASSWORD", "PGSERVICE"):
                os.environ.pop(name, None)
            os.environ["PGPASSFILE"] = os.devnull
        return None
    for name, default in (("host", "localhost"), ("port", 5432)):
        own = saved.get(name, default)
        if str(params.get(name, own)) != str(own):
            return f"the draft changes the {name} of your saved connection, and that server would receive your password"
    return None


def _keep_logins_with_their_servers(dry_run: Any) -> dict[str, Any]:
    """Guard Seeknal's source loaders; returns the originals to put back."""
    originals = {}
    for kind in ("postgresql", "iceberg"):
        name = f"_load_{kind}_source"
        originals[name] = native = getattr(dry_run, name)

        def guarded(table: str, params: dict, *rest: Any, _kind: str = kind, _native: Any = native) -> Any:
            reason = _login_goes_elsewhere(_kind, params)
            if reason is not None:
                dry_run._echo_warning(f"No preview: {reason}.")
                return None
            return _native(table, params, *rest)

        setattr(dry_run, name, guarded)
    return originals


def validate_draft(project: Path, relative: str) -> dict:
    """Run the SDK YAML dry-run while retaining its structured preview result."""
    import duckdb
    import seeknal.workflow.dry_run as native_dry_run

    from sql_guard import DraftConnection

    details = draft_details(project, relative)
    draft = _canonical_project_path(project, project / relative, "draft source became unsafe")
    if draft.suffix not in {".yml", ".yaml"}:
        raise ValueError("structured draft validation currently requires YAML")

    captured: dict[str, object] = {}
    native_execute_preview = native_dry_run.execute_preview

    def capture_preview(*args: Any, **kwargs: Any) -> Any:
        # The pinned SDK preview registers declared inputs only as input_N.
        # Normalize a copy of its already-validated metadata, never the reviewed file.
        if args and isinstance(args[0], dict) and args[0].get("kind") == "transform":
            data = args[0]
            refs = [item.get("ref") if isinstance(item, dict) else None for item in data.get("inputs", [])]
            replacements = _input_table_replacements(refs, preview=True)
            sql = data.get("transform")
            if isinstance(sql, str):
                common_loader = None
                native_common_loader = None
                common_dir = project / "seeknal" / "common"
                if common_dir.is_dir():
                    import seeknal.workflow.common.loader as common_loader
                    from seeknal.workflow.parameters.resolver import ParameterResolver

                    native_common_loader = common_loader.load_common_config
                    common = native_common_loader(common_dir)
                    if common:
                        # Match SDK ordering: resolve templates before parsing SQL.
                        sql = ParameterResolver(common_config=common).resolve_string(sql)
                    else:
                        common_loader = None
                normalized, rewritten = _rewrite_input_tables(sql, replacements)
                args = ({**data, "transform": normalized}, *args[1:])
                captured["rewritten_refs"] = rewritten
                if common_loader is not None:
                    # This bridge is a private one-job process. Prevent a second SDK
                    # expansion (including templates introduced by a config value).
                    common_loader.load_common_config = lambda *_args, **_kwargs: None
                    try:
                        result = native_execute_preview(*args, **kwargs)
                    finally:
                        assert native_common_loader is not None
                        common_loader.load_common_config = native_common_loader
                    captured["result"] = result
                    return result
        result = native_execute_preview(*args, **kwargs)
        captured["result"] = result
        return result

    setattr(native_dry_run, "execute_preview", capture_preview)
    # The draft's host, path and table names go into SQL text unescaped.
    native_connect = duckdb.connect
    own_query = details["kind"] == "transform"
    setattr(duckdb, "connect", lambda *args, **kwargs: DraftConnection(
        native_connect(*args, **kwargs), own_query=own_query,
    ))
    native_loaders = _keep_logins_with_their_servers(native_dry_run)
    try:
        native_dry_run.dry_run_yaml(draft, relative, 10, 30, False)
    finally:
        for name, loader in native_loaders.items():
            setattr(native_dry_run, name, loader)
        setattr(native_dry_run, "execute_preview", native_execute_preview)
        setattr(duckdb, "connect", native_connect)

    result = captured.get("result")
    kind = details["kind"]

    def nonnegative_number(value: object) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0

    if not isinstance(result, dict):
        preview_available = False
        validation_passed = False
        preview_status = "unavailable"
        reason = "The SDK returned no trustworthy preview outcome"
        message = None
    elif kind == "transform" and isinstance(result.get("preview_available"), bool):
        preview_available = result["preview_available"] is True
        validation_passed = preview_available
        preview_status = "available" if preview_available else "unavailable"
        reason = None if preview_available else "The SDK could not execute this pipeline preview"
        message = None
    elif kind == "source" and isinstance(result.get("schema_only"), bool):
        preview_available = result["schema_only"] is False
        validation_passed = True
        preview_status = "available" if preview_available else "schema_only"
        reason = None
        message = None if preview_available else "Definition checked; no data preview"
    elif kind == "profile" and isinstance(result.get("preview_available"), bool):
        preview_available = result["preview_available"] is True
        validation_passed = True
        preview_status = "available" if preview_available else "definition_only"
        reason = None
        message = None if preview_available else "Definition checked; no data preview"
    else:
        definition_markers = {
            "feature_group": "feature_count",
            "model": "model_info",
            "aggregation": "aggregation_info",
            "rule": "rule_info",
            "exposure": "exposure_info",
        }
        marker = definition_markers.get(kind)
        common_shape = (
            nonnegative_number(result.get("duration"))
            and nonnegative_number(result.get("row_count"))
        )
        marker_valid = (
            nonnegative_number(result.get(marker))
            if marker == "feature_count"
            else marker is not None and result.get(marker) is True
        )
        preview_available = False
        validation_passed = common_shape and marker_valid
        preview_status = "definition_only" if validation_passed else "unavailable"
        reason = None if validation_passed else "The SDK returned an unrecognized preview outcome"
        message = "Definition checked; no data preview" if validation_passed else None
    return {
        "kind": kind,
        "preview_available": preview_available,
        "preview_status": preview_status,
        "validation_passed": validation_passed,
        "validation_error": reason,
        "validation_message": message,
        "preview": result,
        "preview_rewritten_refs": captured.get("rewritten_refs", []),
    }


def _rewrite_input_tables(sql: str, replacements: dict[str, str]) -> tuple[str, list[dict[str, str]]]:
    """Rewrite declared physical inputs while preserving CTEs, aliases and literals."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ParseError
    from sqlglot.optimizer.scope import Scope, traverse_scope
    from sqlglot.tokens import TokenType

    try:
        tokens = sqlglot.tokenize(sql, read="duckdb")
        if any(left.token_type == right.token_type == TokenType.L_BRACE
               for left, right in zip(tokens, tokens[1:])):
            # Preserve literal/comment braces, but never parse an unresolved
            # template as SQLGlot's valid nested-struct expression.
            raise ValueError("SQL preview contains an unresolved common-config template")
        statements = [statement for statement in sqlglot.parse(sql, read="duckdb") if statement is not None]
    except ParseError as error:
        raise ValueError(f"transform SQL could not be parsed: {error}") from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("transform SQL must be a single query")
    expression = statements[0]
    replacements = {key.lower(): value for key, value in replacements.items()}
    cte_names = {cte.alias_or_name.lower() for cte in expression.find_all(exp.CTE)}
    scopes = traverse_scope(expression)
    if scopes is None:
        raise ValueError("transform SQL must be a query")
    rewritten = []
    seen = set()
    for scope in scopes:
        for table in scope.tables or []:
            if isinstance(scope.sources.get(table.alias_or_name), Scope):
                continue
            if table.catalog:
                # A declared kind.name input does not identify an external catalog.
                continue
            original = f"{table.db}.{table.name}" if table.db else table.name
            replacement = replacements.get(original.lower())
            if replacement is None:
                continue
            existing_source = next((source for name, source in scope.sources.items()
                                    if name.lower() == replacement.lower()), None)
            if replacement.lower() in cte_names or (existing_source is not None and existing_source is not table):
                raise ValueError(f"input alias {replacement} is shadowed in this query; rename the conflicting CTE or table alias")
            if not table.alias:
                bare_qualifier_unique = sum(
                    not other.alias and other.name.lower() == table.name.lower()
                    for other in scope.tables or []
                ) == 1
                for column in scope.columns:
                    qualifier_matches = (
                        not column.catalog and column.table.lower() == table.name.lower()
                        and (
                            (bool(table.db) and column.db.lower() == table.db.lower())
                            or (not column.db and bare_qualifier_unique)
                        )
                    )
                    if qualifier_matches:
                        column.set("table", exp.to_identifier(replacement, quoted=True))
                        column.set("db", None)
                        column.set("catalog", None)
            table.set("this", exp.to_identifier(replacement, quoted=True))
            table.set("db", None)
            table.set("catalog", None)
            if (original, replacement) not in seen:
                seen.add((original, replacement))
                rewritten.append({"from": original, "to": replacement})
    # The pinned SDK recognizes lowercase ref(...); preserve function spelling.
    return expression.sql(dialect="duckdb", normalize_functions=False), rewritten


def extract_sql(project: Path, relative: str, content: str) -> dict[str, object]:
    import yaml

    target = (project / relative).resolve()
    seeknal_root = (project / "seeknal").resolve()
    if (
        seeknal_root not in target.parents
        or target.suffix not in {".yml", ".yaml"}
        or target.is_symlink()
    ):
        raise ValueError("transform path is unsafe")
    value = yaml.safe_load(content)
    if not isinstance(value, dict) or value.get("kind") != "transform":
        raise ValueError("editor content is not a Seeknal transform")
    if value.get("name") != target.stem:
        raise ValueError("transform name does not match the editor file")
    sql = value.get("transform")
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("transform SQL is missing")
    inputs = value.get("inputs", [])
    if not isinstance(inputs, list):
        raise ValueError("transform inputs must be a list")
    refs = []
    for item in inputs:
        ref = item.get("ref") if isinstance(item, dict) else None
        if not isinstance(ref, str) or not re.fullmatch(r"[a-z_]+\.[A-Za-z0-9_-]+", ref):
            raise ValueError("transform input ref is invalid")
        refs.append(ref)
    replacements = _input_table_replacements(refs, preview=False)
    repl_sql, rewritten = _rewrite_input_tables(sql, replacements)
    return {"sql": sql.strip(), "repl_sql": repl_sql, "rewritten_refs": rewritten}


def diagnostics(project: Path, payload: str) -> dict:
    """Lint editor content; parse-only, never imports Seeknal or project code."""
    import studio_lint

    request = json.loads(payload)
    if not isinstance(request, dict) or not isinstance(request.get("path"), str) or not isinstance(
        request.get("content"), str
    ):
        raise ValueError("diagnostics request needs path and content")
    return studio_lint.lint(project, request["path"], request["content"])


def _rss_bytes() -> int:
    maximum = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return maximum if sys.platform == "darwin" else maximum * 1024


def lint_worker(project: Path) -> None:
    """Serve parse-only lint requests as newline-delimited JSON until stdin EOF."""
    import studio_lint

    cached_signature: tuple[tuple[str, int, int, int, int, int], ...] | None = None
    cached_index: studio_lint.ProjectIndex | None = None
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        request_id: object = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("lint worker request must be an object")
            request_id = request.get("id")
            action = request.get("action", "diagnostics")
            if action not in {"diagnostics", "completion"}:
                raise ValueError("unsupported lint worker action")
            if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
                raise ValueError("lint worker request needs an id")
            if not isinstance(request.get("path"), str) or not isinstance(request.get("content"), str):
                raise ValueError("diagnostics request needs path and content")
            position = request.get("position")
            if action == "completion" and (
                not isinstance(position, dict) or any(
                    not isinstance(position.get(key), int) or isinstance(position.get(key), bool)
                    or position[key] < 0 for key in ("line", "character")
                )
            ):
                raise ValueError("completion position needs nonnegative integer line and character")
            files, signature = studio_lint.discover_project_files(project)
            if cached_index is None or signature != cached_signature:
                cached_index = studio_lint.ProjectIndex(project, files)
                cached_signature = signature
            if action == "completion":
                assert isinstance(position, dict)
                result = studio_lint.completion(
                    project, request["path"], request["content"], position, cached_index,
                )
            else:
                result = studio_lint.lint(
                    project, request["path"], request["content"], cached_index,
                )
            reply = {"id": request_id, **result, "rss_bytes": _rss_bytes()}
        except Exception as error:
            reply = {
                "id": request_id,
                "error": f"{type(error).__name__}: {error}",
                "rss_bytes": _rss_bytes(),
            }
        print(json.dumps(reply), flush=True)


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def apply_draft(
    project: Path, relative: str, expected_source_hash: str,
    expected_destination_hash: str | None,
) -> dict:
    details = draft_details(project, relative)
    source_lexical = project / relative
    target_lexical = project / details["destination"]
    source = _canonical_project_path(project, source_lexical, "draft source became unsafe")
    target = _canonical_project_path(project, target_lexical, "draft destination became unsafe")
    if _hash(source) != expected_source_hash:
        raise ValueError("draft changed after review")
    current_destination_hash = _hash(target) if target.is_file() else None
    if current_destination_hash != expected_destination_hash:
        raise ValueError("destination changed after review")
    target.parent.mkdir(parents=True, exist_ok=True)
    if (
        _canonical_project_path(project, source_lexical, "draft source became unsafe") != source
        or _canonical_project_path(project, target_lexical, "draft destination became unsafe") != target
    ):
        raise ValueError("draft source or destination changed after review")
    # Drafts are private (0600) while under review; the applied pipeline file must
    # stay readable to everyone the project is shared with, so it keeps the mode of
    # the file it replaces, or gets the normal mode for a new file.
    mode = stat.S_IMODE(target.stat().st_mode) if target.is_file() else _new_file_mode()
    shutil.move(str(source), str(target))
    os.chmod(target, mode)
    return {**details, "applied": True}


def _new_file_mode() -> int:
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit("usage: engine_bridge.py <graph|preview> <project> [node]")
    action = sys.argv[1]
    project = Path(sys.argv[2]).resolve()
    if action == "draft-options":
        result = draft_options()
    elif action == "graph":
        # The only action that imports Seeknal's CLI, which loads the .env.
        from environment_service import project_dotenv_guard

        os.environ.update(project_dotenv_guard(project, os.environ).values)
        # SDK diagnostics (including /tmp path warnings on Linux) belong on
        # stderr; stdout is the single JSON reply consumed by Studio.
        with redirect_stdout(sys.stderr):
            result = graph(project)
    elif action == "preview" and len(sys.argv) == 4:
        result = preview(project, sys.argv[3])
    elif action == "draft-details" and len(sys.argv) == 4:
        result = draft_details(project, sys.argv[3])
    elif action == "editor-details" and len(sys.argv) == 4:
        result = editor_details(project, sys.argv[3], sys.stdin.read())
    elif action == "validate-draft" and len(sys.argv) == 5:
        result = validate_draft(project, sys.argv[3])
    elif action == "apply-draft" and len(sys.argv) == 6:
        result = apply_draft(
            project, sys.argv[3], sys.argv[4], None if sys.argv[5] == "-" else sys.argv[5]
        )
    elif action == "extract-sql" and len(sys.argv) == 4:
        result = extract_sql(project, sys.argv[3], sys.stdin.read())
    elif action == "diagnostics":
        result = diagnostics(project, sys.stdin.read())
    elif action == "lint-worker":
        lint_worker(project)
        return
    else:
        raise ValueError("unsupported bridge action")
    if action == "validate-draft":
        print(f"__SEEKNAL_STUDIO_VALIDATION_{sys.argv[4]}__={json.dumps(result)}")
    else:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
