"""Project scope shared by the Studio backend and the agent worker.

A project may add a ``seeknal_studio.yml`` next to ``seeknal_project.yml``::

    editable:          # extra files Studio may open and save (plain save, no dry run)
      - config/*.yaml
      - lib/**/*.py
      - tests/**/*.py
    pii_columns:       # values masked in node previews and SQL REPL results
      - buyer_name_raw
      - owner_phone

Without the file, Studio's scope is unchanged: ``seeknal/**``, managed drafts and
``seeknal_project.yml``. Secrets (``.env*``, ``profiles*``, ``*secret*``,
``*credential*``), run outputs (``target/``), Studio state (``.seeknal/``), VCS and
virtualenv folders, and symlinks are never in scope, whatever the globs say. The
agent reads and searches only this scope.

Globs use ``*`` and ``?`` within one path segment, ``[...]`` classes, and ``**`` as a
whole segment for any number of folders. They match the real, case-sensitive names
found by walking the project, so ``TARGET/*`` never reaches ``target/`` on a
case-insensitive disk.
"""
from __future__ import annotations

import fnmatch
import os
import re
import threading
import time
from pathlib import Path, PurePosixPath

CONFIG_NAME = "seeknal_studio.yml"
EDITABLE_SUFFIXES = frozenset({".yml", ".yaml", ".py"})
MAX_PATTERNS = 50
MAX_EXTRA_FILES = 2000
MAX_WALK_ENTRIES = 50_000
MAX_PII_COLUMNS = 500
CACHE_SECONDS = 2.0
MASK = "••• masked (PII)"
_BLOCKED_DIRS = frozenset({
    "target", ".seeknal", ".git", "__pycache__", ".venv", "venv", "node_modules",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".benchmarks", ".tox", ".eggs",
})
_COLUMN = re.compile(r"[A-Za-z_][A-Za-z0-9_.$ -]{0,127}")
_SEGMENT_CHARS = re.compile(r"[^/\0\\]+")


class StudioConfigError(ValueError):
    pass


# ----------------------------------------------------------------------------- config

def _stat_key(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


_LOCK = threading.Lock()
_CONFIG_CACHE: dict[str, tuple[tuple[int, int] | None, dict]] = {}
_EXTRA_CACHE: dict[str, tuple[tuple[int, int] | None, float, list[str] | StudioConfigError]] = {}


def load_config(project: Path) -> dict:
    """Return {"editable": [...], "pii_columns": [...], "error": str|None}. Never raises."""
    path = Path(project) / CONFIG_NAME
    key = _stat_key(path)
    with _LOCK:
        cached = _CONFIG_CACHE.get(str(path))
        if cached and cached[0] == key:
            return cached[1]
    result: dict = {"editable": [], "pii_columns": [], "error": None}
    if key is not None:
        try:
            result.update(_parse(path))
        except StudioConfigError as error:
            result["error"] = str(error)
    with _LOCK:
        _CONFIG_CACHE[str(path)] = (key, result)
    return result


def _parse(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise StudioConfigError(f"{CONFIG_NAME} must be a regular file")
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise StudioConfigError(f"{CONFIG_NAME} is not valid YAML: {error}") from error
    if not isinstance(data, dict):
        raise StudioConfigError(f"{CONFIG_NAME} must be a mapping")
    unknown = set(data) - {"editable", "pii_columns"}
    if unknown:
        raise StudioConfigError(f"{CONFIG_NAME} has unknown keys: {', '.join(sorted(map(str, unknown)))}")
    editable = data.get("editable") or []
    pii = data.get("pii_columns") or []
    if not isinstance(editable, list) or len(editable) > MAX_PATTERNS:
        raise StudioConfigError(f"editable must be a list of at most {MAX_PATTERNS} globs")
    patterns = [compile_glob(pattern) for pattern in editable]
    if not isinstance(pii, list) or len(pii) > MAX_PII_COLUMNS:
        raise StudioConfigError(f"pii_columns must be a list of at most {MAX_PII_COLUMNS} column names")
    columns = []
    for column in pii:
        if not isinstance(column, str) or not _COLUMN.fullmatch(column):
            raise StudioConfigError(f"pii_columns entry is not a column name: {column!r}")
        columns.append(column)
    return {"editable": patterns, "pii_columns": columns}


class Glob:
    """A validated relative glob, matched segment by segment against real names."""

    def __init__(self, text: str, segments: tuple[str, ...]):
        self.text = text
        self.segments = segments
        regex = []
        for index, segment in enumerate(segments):
            last = index == len(segments) - 1
            if segment == "**":  # never last: compile_glob requires a file pattern at the end
                regex.append("(?:[^/]+/)*")
                continue
            regex.append(_segment_regex(segment) + ("" if last else "/"))
        self.regex = re.compile("".join(regex) + r"\Z", re.DOTALL)
        literal = []
        for segment in segments:
            if any(char in segment for char in "*?["):
                break
            literal.append(segment)
        self.literal_prefix = tuple(literal)
        self.recursive = "**" in segments

    def matches(self, relative: str) -> bool:
        return self.regex.match(relative) is not None

    def may_descend(self, parts: tuple[str, ...]) -> bool:
        """Could a file under the folder ``parts`` match this glob?"""
        prefix = self.literal_prefix
        if parts[: len(prefix)] != prefix[: len(parts)]:
            return False
        return self.recursive or len(parts) <= len(self.segments) - 1

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Glob({self.text!r})"


def _segment_regex(segment: str) -> str:
    out, index = [], 0
    while index < len(segment):
        char = segment[index]
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = segment.find("]", index + 2 if segment[index + 1: index + 2] in ("!", "]") else index + 1)
            if end == -1:
                raise StudioConfigError(f"unclosed [ in editable glob segment {segment!r}")
            body = segment[index + 1: end]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\").replace("/", "") + "]")
            index = end
        else:
            out.append(re.escape(char))
        index += 1
    return "".join(out)


def compile_glob(pattern: object) -> Glob:
    if not isinstance(pattern, str) or not pattern or pattern.startswith("/") or "\\" in pattern or "\0" in pattern:
        raise StudioConfigError(f"editable glob must be a relative POSIX pattern: {pattern!r}")
    segments = tuple(pattern.split("/"))
    for segment in segments:
        if segment in ("", ".", ".."):
            raise StudioConfigError(f"editable glob may not use empty, '.' or '..' segments: {pattern!r}")
        if "**" in segment and segment != "**":
            raise StudioConfigError(f"'**' must be a whole path segment: {pattern!r}")
        if not _SEGMENT_CHARS.fullmatch(segment):
            raise StudioConfigError(f"invalid characters in editable glob: {pattern!r}")
    if segments[-1] == "**":
        raise StudioConfigError(f"editable glob must end with a file pattern, not '**': {pattern!r}")
    try:
        return Glob(pattern, segments)
    except re.error as error:
        raise StudioConfigError(f"invalid editable glob {pattern!r}: {error}") from error


# ------------------------------------------------------------------------------ scope

def _blocked_name(name: str) -> bool:
    lowered = name.casefold()
    return (
        lowered == ".env" or lowered.startswith(".env.") or lowered.startswith("profiles")
        or "secret" in lowered or "credential" in lowered
    )


def _blocked_dir(name: str) -> bool:
    return name.casefold() in _BLOCKED_DIRS


def _through_symlink(project: Path, relative: PurePosixPath) -> bool:
    current = project
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _inside(project: Path, path: Path) -> bool:
    try:
        return Path(project).resolve() in path.resolve().parents
    except OSError:
        return False


def _walk_extras(project: Path, globs: list[Glob]) -> list[str]:
    found: set[str] = set()
    visited = 0
    root = str(project)
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(directory, root)
        parts = () if rel_dir == "." else tuple(PurePosixPath(Path(rel_dir).as_posix()).parts)
        keep = []
        for name in dirnames:
            child = parts + (name,)
            if _blocked_dir(name) or os.path.islink(os.path.join(directory, name)):
                continue
            if not parts and name.casefold() == "seeknal":
                continue  # pipeline files keep their own dry-run flow
            if any(glob.may_descend(child) for glob in globs):
                keep.append(name)
        dirnames[:] = sorted(keep)
        for name in filenames:
            visited += 1
            if visited > MAX_WALK_ENTRIES:
                raise StudioConfigError(f"editable globs scan more than {MAX_WALK_ENTRIES} files; narrow them")
            if Path(name).suffix not in EDITABLE_SUFFIXES or _blocked_name(name):
                continue
            relative = "/".join(parts + (name,))
            if not any(glob.matches(relative) for glob in globs):
                continue
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file() or not _inside(project, path):
                continue
            found.add(relative)
            if len(found) > MAX_EXTRA_FILES:
                raise StudioConfigError(f"editable globs match more than {MAX_EXTRA_FILES} files")
    return sorted(found)


def extra_files(project: Path) -> list[str]:
    """Relative paths matched by ``editable`` that pass every guard, sorted.

    Raises StudioConfigError for a bad config. Cached briefly, keyed on the config file.
    """
    project = Path(project)
    config_file = project / CONFIG_NAME
    key = _stat_key(config_file)
    now = time.monotonic()
    with _LOCK:
        cached = _EXTRA_CACHE.get(str(project))
        if cached and cached[0] == key and now - cached[1] < CACHE_SECONDS:
            result = cached[2]
            if isinstance(result, StudioConfigError):
                raise result
            return list(result)
    config = load_config(project)
    try:
        if config["error"]:
            raise StudioConfigError(config["error"])
        files = _walk_extras(project, config["editable"]) if config["editable"] else []
        if config_file.is_file() and not config_file.is_symlink():
            files = sorted(set(files) | {CONFIG_NAME})
        result: list[str] | StudioConfigError = files
    except StudioConfigError as error:
        result = error
    except OSError as error:  # an unreadable folder must not take Studio down
        result = StudioConfigError(f"could not list editable files: {error}")
    with _LOCK:
        _EXTRA_CACHE[str(project)] = (key, now, result)
    if isinstance(result, StudioConfigError):
        raise result
    return list(result)


def invalidate(project: Path) -> None:
    with _LOCK:
        _EXTRA_CACHE.pop(str(Path(project)), None)


def pipeline_files(project: Path) -> list[str]:
    project = Path(project)
    files = []
    for top in (project / "seeknal", project / ".seeknal" / "drafts"):
        if not top.is_dir() or _through_symlink(project, PurePosixPath(top.relative_to(project).as_posix())):
            continue
        for path in sorted(top.glob("**/*")):
            if path.suffix not in EDITABLE_SUFFIXES or not path.is_file():
                continue
            relative = PurePosixPath(path.relative_to(project).as_posix())
            if _through_symlink(project, relative) or not _inside(project, path):
                continue
            if path.parent == project / ".seeknal" / "drafts" and path.name.startswith(".editor-"):
                continue
            files.append(relative.as_posix())
    if (project / "seeknal_project.yml").is_file() and not (project / "seeknal_project.yml").is_symlink():
        files.append("seeknal_project.yml")
    return files


def scoped_files(project: Path) -> list[str]:
    """Everything Studio and its agent may read: pipeline files plus ``editable`` extras."""
    try:
        extras = extra_files(project)
    except StudioConfigError:
        extras = []
    return sorted(set(pipeline_files(project)) | set(extras))


def in_scope(project: Path, relative: str) -> bool:
    if not isinstance(relative, str) or relative.startswith("/") or "\0" in relative or "\\" in relative:
        return False
    normalized = PurePosixPath(relative)
    if ".." in normalized.parts:
        return False
    return normalized.as_posix() in set(scoped_files(project))


# ---------------------------------------------------------------------------- masking

def pii_matcher(project: Path):
    names = {name.casefold() for name in load_config(project)["pii_columns"]}
    return lambda column: isinstance(column, str) and column.casefold() in names


def has_pii_columns(project: Path) -> bool:
    return bool(load_config(project)["pii_columns"])


def mask_table(project: Path, columns, rows):
    """Mask PII columns by name. Returns (rows, masked_column_names)."""
    if not isinstance(columns, list) or not isinstance(rows, list):
        return rows, []
    is_pii = pii_matcher(project)
    names = [column.get("name") if isinstance(column, dict) else column for column in columns]
    hits = [index for index, name in enumerate(names) if is_pii(name)]
    if not hits:
        return rows, []
    masked_rows = []
    for row in rows:
        if isinstance(row, list):
            row = [MASK if index in hits and value is not None else value for index, value in enumerate(row)]
        elif isinstance(row, dict):
            row = {key: (MASK if is_pii(key) and value is not None else value) for key, value in row.items()}
        masked_rows.append(row)
    return masked_rows, [names[index] for index in hits]


# ------------------------------------------------------------------------ agent tools

def _readable(project: Path, relative: str) -> Path | None:
    if not in_scope(project, relative):
        return None
    path = Path(project) / relative
    if _through_symlink(Path(project), PurePosixPath(relative)) or not _inside(Path(project), path):
        return None
    return path


def search(project: Path, pattern: str, file_pattern: str = "", max_results: int = 30) -> str:
    """Regex search over the Studio scope only (agent tool backend)."""
    try:
        regex = re.compile(pattern)
    except re.error as error:
        return f"Invalid regex pattern: {error}"
    try:
        max_results = max(1, min(int(max_results or 30), 100))
    except (TypeError, ValueError):
        max_results = 30
    matches: list[str] = []
    for relative in scoped_files(project):
        if file_pattern and not (fnmatch.fnmatch(relative, file_pattern) or fnmatch.fnmatch(PurePosixPath(relative).name, file_pattern)):
            continue
        path = _readable(project, relative)
        if path is None:
            continue
        try:
            if path.stat().st_size > 1_000_000:
                continue
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(content.splitlines(), 1):
            if regex.search(line):
                shown = line.strip()
                matches.append(f"{relative}:{number}: {shown[:200] + '...' if len(shown) > 200 else shown}")
                if len(matches) >= max_results:
                    break
        if len(matches) >= max_results:
            break
    if not matches:
        return f"No matches found for pattern: {pattern}"
    return f"Found {len(matches)} match{'es' if len(matches) != 1 else ''}:\n\n" + "\n".join(f"- `{m}`" for m in matches)


def read(project: Path, relative: str) -> str | None:
    path = _readable(project, relative)
    if path is None:
        return None
    try:
        if path.stat().st_size > 500_000:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
