#!/usr/bin/env python3
"""Build, relocate and exercise the Studio app with its bundled relocatable runtime.

Outputs default to a new temporary directory; --output-dir and --receipt (or
SEEKNAL_RELOCATABLE_OUTPUT_DIR / SEEKNAL_RELOCATABLE_RECEIPT) choose others, but
never dist/ or evidence/studio-v1/ of this checkout.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import build_app  # noqa: E402
from local_access import link_secret  # noqa: E402
import studio_v1_package_e2e as v1  # noqa: E402
from trusted_server import trust_beforehand  # noqa: E402


FORBIDDEN_OUTPUTS = (ROOT / "dist", ROOT / "evidence" / "studio-v1")
DESKTOP_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
# /bin/sh runs the launcher and shims; the shims call dirname and realpath.
SHIM_EXECUTABLES = {"/bin/sh", "/usr/bin/dirname", "/bin/realpath"}
ALLOWED_LINKS = ("@executable_path/", "@loader_path/", "@rpath/", "/usr/lib/", "/System/")
MACHO_MAGICS = (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
PROBE_NODE = "relocation_probe"
PROBE_MARKER = "relocation-probe.json"
PROBE_PRINT = "relocation-probe stdout marker"
PROBE_SECONDS = 8
PROBE_SOURCE = f"""from pathlib import Path
from seeknal.pipeline import transform


@transform(name={PROBE_NODE!r}, inputs=['transform.clean_orders'])
def {PROBE_NODE}(ctx):
    import importlib.metadata
    import json
    import os
    import shutil
    import seeknal
    import sys
    Path({PROBE_MARKER!r}).write_text(json.dumps({{
        'executable': sys.executable,
        'prefix': sys.prefix,
        'base_prefix': sys.base_prefix,
        'seeknal_file': seeknal.__file__,
        'seeknal_version': importlib.metadata.version('seeknal'),
        'uv': shutil.which('uv'),
        'path': os.environ.get('PATH'),
    }}))
    print({PROBE_PRINT!r})
    # Keep the run going so the harness can watch job logs arrive mid-run.
    import time
    time.sleep({PROBE_SECONDS})
    return ctx.ref('transform.clean_orders')
"""
# Pre-existing inputs this task may not change: the lock's "uv pip compile"
# header comment names the compiling host's python, and the Go-built Webframe
# binary embeds its module-cache paths. Both are recorded, never silently passed.
LOCK_RELATIVE = f"Contents/Resources/studio/{build_app.LOCK_NAME}"
WEBFRAME_RELATIVE = "Contents/Resources/studio/bin/webframe"
# Run by the app's own signed python3.11 (hardened runtime, python.plist's
# entitlements). MAP_JIT memory is what JIT compilers in user wheels allocate:
# it is mapped, written with pthread_jit_write_protect_np(0), made executable
# again and run (arm64 "mov w0, #42; ret"). Without allow-jit the hardened
# runtime fails the mmap with EINVAL. qsort with a ctypes comparator runs
# libffi closures, as cffi and ctypes callbacks do.
JIT_PROBE = """
import ctypes, json
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_longlong]
libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
libc.pthread_jit_write_protect_np.argtypes = [ctypes.c_int]
libc.pthread_jit_write_protect_np.restype = None
libc.sys_icache_invalidate.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
libc.sys_icache_invalidate.restype = None
PROT_RWX, MAP_PRIVATE, MAP_ANON, MAP_JIT, SIZE = 7, 0x2, 0x1000, 0x800, 16384
result = {}
address = libc.mmap(None, SIZE, PROT_RWX, MAP_PRIVATE | MAP_ANON | MAP_JIT, -1, 0)
if address is None or address == ctypes.c_void_p(-1).value:
    result["map_jit"] = {"mapped": False, "errno": ctypes.get_errno()}
else:
    code = (0x52800540).to_bytes(4, "little") + (0xD65F03C0).to_bytes(4, "little")
    libc.pthread_jit_write_protect_np(0)
    ctypes.memmove(address, code, len(code))
    libc.pthread_jit_write_protect_np(1)
    libc.sys_icache_invalidate(address, len(code))
    result["map_jit"] = {"mapped": True, "returned": ctypes.CFUNCTYPE(ctypes.c_int)(address)()}
    libc.munmap(address, SIZE)
values = (ctypes.c_int * 5)(5, 1, 4, 2, 3)
compare = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int))
calls = []
def order(left, right):
    calls.append(1)
    return left[0] - right[0]
libc.qsort.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, compare]
libc.qsort(values, len(values), ctypes.sizeof(ctypes.c_int), compare(order))
result["ctypes_callback"] = {"sorted": list(values), "calls": len(calls)}
print(json.dumps(result))
"""
JIT_ENTITLEMENT = "com.apple.security.cs.allow-jit"
PINS_SCRIPT = (
    "import importlib.metadata as m, json, re; "
    "print(json.dumps(sorted(re.sub(r'[-_.]+', '-', str(d.metadata['Name'])).lower() "
    "+ '==' + d.version for d in m.distributions())))"
)


def inside(path: str | Path, root: Path) -> bool:
    candidate = Path(os.path.realpath(path))
    for base in {root, Path(os.path.realpath(root))}:
        if candidate == base or base in candidate.parents:
            return True
    return False


def safe_output(path: Path, label: str) -> Path:
    path = build_app.output_path(path)
    for forbidden in FORBIDDEN_OUTPUTS:
        if inside(path, forbidden):
            raise SystemExit(f"{label} must not be under {forbidden}: {path}")
    return path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default=os.environ.get("SEEKNAL_RELOCATABLE_OUTPUT_DIR"))
    parser.add_argument("--receipt", default=os.environ.get("SEEKNAL_RELOCATABLE_RECEIPT"))
    parser.add_argument("--uv-cache", default=os.environ.get("SEEKNAL_RELOCATABLE_UV_CACHE"))
    parser.add_argument(
        "--hide-checkout-runtime", action="store_true",
        help="rename the checkout .runtime away for the build and session, restoring it afterwards; "
        "run the harness with an interpreter outside .runtime",
    )
    parser.add_argument(
        "--app",
        help="exercise this built app instead of building one; it is still verified against the current sources",
    )
    parser.add_argument(
        "--in-place", action="store_true",
        help="run the --app where it is (e.g. on a read-only mounted image) instead of a ditto copy of it",
    )
    args = parser.parse_args(argv)
    if args.in_place and not args.app:
        parser.error("--in-place needs --app")
    return args


CHECKOUT_RUNTIME = ROOT / ".runtime"
HIDE_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def checkout_runtime_absent(stage: str) -> dict[str, Any]:
    if os.path.lexists(CHECKOUT_RUNTIME):
        raise AssertionError(f"{CHECKOUT_RUNTIME} reappeared while hidden ({stage})")
    return {"stage": stage, "exists": False}


def warn(message: str) -> None:
    try:
        print(message, file=sys.stderr, flush=True)
    except OSError:
        pass  # a hung-up terminal must not stop the receipt, which records the same paths


def restore_checkout_runtime(hidden: Path, inode: int, independence: dict[str, Any]) -> str | None:
    """Rename the hidden .runtime back, record the outcome and return the failure, if any."""
    failure: str | None = None
    if os.path.lexists(hidden):
        try:
            if os.path.lexists(CHECKOUT_RUNTIME):
                # Never rename over it: an empty recreated directory would be replaced silently.
                raise AssertionError(f"{CHECKOUT_RUNTIME} exists again")
            os.rename(hidden, CHECKOUT_RUNTIME)
        except (AssertionError, OSError) as error:
            failure = str(error)
            independence["restore"] = {"restored": False, "error": failure}
            outcome = f"was renamed to {hidden} and NOT restored ({failure})"
            warn(
                f"ERROR: the checkout .runtime was not restored: {failure}\n"
                f"  hidden copy:      {hidden}\n"
                f"  checkout runtime: {CHECKOUT_RUNTIME}\n"
                f"  Inspect whatever now sits at {CHECKOUT_RUNTIME}, move it aside, then run:\n"
                f"  mv {shlex.quote(str(hidden))} {shlex.quote(str(CHECKOUT_RUNTIME))}"
            )
        else:
            restored = os.stat(CHECKOUT_RUNTIME, follow_symlinks=False).st_ino
            independence["restore"] = {"restored": True, "inode": restored}
            outcome = f"was renamed to {hidden.name} before the build and restored afterwards"
            if restored != inode:
                failure = f"restored .runtime has inode {restored}, expected {inode}"
                independence["restore"]["inode_mismatch"] = {"expected": inode, "found": restored}
                outcome += f", but {failure}"
    elif os.path.lexists(CHECKOUT_RUNTIME) and os.stat(CHECKOUT_RUNTIME, follow_symlinks=False).st_ino == inode:
        outcome = "was never renamed: the run stopped before hiding it"
    else:
        failure = "hidden copy missing"
        independence["restore"] = {"restored": False, "error": failure}
        outcome = f"was renamed to {hidden}, which was missing at cleanup"
        warn(f"ERROR: the hidden copy {hidden} of {CHECKOUT_RUNTIME} is missing; .runtime was not restored")
    independence["note"] = (
        f"The checkout .runtime {outcome}; independence is also proven by asserting that no owned "
        "process, sys.prefix, sys.base_prefix, seeknal.__file__ or resolved runtime path lies "
        "under the checkout, the original build, or ~/miniconda3."
    )
    return failure


def build_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"}
    }


def otool(flag: str, path: Path) -> list[str]:
    output = subprocess.run(
        ["otool", flag, str(path)], check=True, capture_output=True, text=True, timeout=60
    ).stdout
    # Header lines name the file (once per fat slice); the rest are values.
    return [
        line.strip().split(" (compatibility version")[0]
        for line in output.splitlines()
        if line.strip() and not line.startswith(str(path))
    ]


def static_scan(app: Path, lock: Path) -> dict[str, Any]:
    symlinks = [path.relative_to(app).as_posix() for path in app.rglob("*") if path.is_symlink()]
    if symlinks:
        raise AssertionError(f"relocated app contains symlinks: {symlinks[:10]}")
    checkout = str(ROOT).encode()
    homes = [home.encode() for home in build_app.home_directories()]
    # threadpoolctl's METADATA documents conda paths as examples; only that
    # exact file of the locked version may mention miniconda.
    threadpoolctl = next(pin for pin in build_app.locked_pins(lock) if pin.startswith("threadpoolctl=="))
    documentation = (
        "Contents/Resources/runtime/python/lib/python3.11/site-packages/"
        f"threadpoolctl-{threadpoolctl.split('==')[1]}.dist-info/METADATA"
    )
    files = sorted(path for path in app.rglob("*") if path.is_file())
    leaked: list[str] = []
    binary_home: list[str] = []
    lock_comment_home = False
    conda_text: list[str] = []
    bad_links: list[tuple[str, str]] = []
    text_count = macho_count = link_count = 0
    for path in files:
        relative = path.relative_to(app).as_posix()
        data = path.read_bytes()
        text = b"\0" not in data and data[:4] not in MACHO_MAGICS
        if checkout in data:
            leaked.append(relative)
        elif any(home in data for home in homes):
            if relative == LOCK_RELATIVE and all(
                line.startswith(b"#") for line in data.splitlines() if any(home in line for home in homes)
            ):
                lock_comment_home = True
            elif text or relative != WEBFRAME_RELATIVE:
                leaked.append(relative)
            else:
                binary_home.append(relative)
        if data[:4] in MACHO_MAGICS and build_app.macho_minos(path) is not None:
            macho_count += 1
            own_ids = set(otool("-D", path))
            for dependency in otool("-L", path):
                if dependency in own_ids:
                    continue
                link_count += 1
                if not dependency.startswith(ALLOWED_LINKS):
                    bad_links.append((relative, dependency))
        elif text:
            text_count += 1
            if b"miniconda" in data.lower():
                conda_text.append(relative)
    if leaked:
        raise AssertionError(f"files embed the checkout or home path: {leaked[:10]}")
    if bad_links:
        raise AssertionError(f"Mach-O files link outside the app or system: {bad_links[:10]}")
    undocumented = [name for name in conda_text if name != documentation]
    if undocumented:
        raise AssertionError(f"text files mention miniconda: {undocumented}")

    python = app / "Contents" / "Resources" / "runtime" / "python" / "bin" / "python3.11"
    reported = json.loads(subprocess.run(
        [str(python), "-I", "-B", "-c", PINS_SCRIPT],
        check=True, capture_output=True, text=True, timeout=60, env={"PATH": DESKTOP_PATH},
    ).stdout)
    pins = build_app.locked_pins(lock)
    if reported != pins:
        raise AssertionError(
            "bundled python distributions differ from the lock: "
            f"extra={sorted(set(reported) - set(pins))}, missing={sorted(set(pins) - set(reported))}"
        )
    return {
        "files": len(files),
        "symlinks": 0,
        "text_files": text_count,
        "macho_files": macho_count,
        "macho_links_checked": link_count,
        "checkout_path_hits": 0,
        "home_path_hits_outside_known_inputs": 0,
        "known_home_path_inputs": {
            LOCK_RELATIVE: "header comment only" if lock_comment_home else "none",
            WEBFRAME_RELATIVE: "binary" if binary_home else "none",
        },
        "miniconda_documentation_mentions": conda_text,
        "distribution_pins": len(reported),
        "pins_equal_lock": True,
        "runtime_tree": v1.verify_runtime_tree(
            app / "Contents" / "Resources" / "runtime", lock
        ),
    }


def jit_check(app: Path) -> dict[str, Any]:
    """The app's signed python maps, writes and runs MAP_JIT code and runs ctypes callbacks."""
    python = app / "Contents" / "Resources" / "runtime" / "python" / "bin" / "python3.11"
    entitlements = subprocess.run(
        ["/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", str(python)],
        capture_output=True, timeout=60,
    )
    granted = plistlib.loads(entitlements.stdout) if entitlements.returncode == 0 and entitlements.stdout.strip() else {}
    flags = subprocess.run(
        ["/usr/bin/codesign", "-d", "-vv", str(python)], capture_output=True, text=True, timeout=60
    ).stderr
    hardened = re.search(r"flags=0x[0-9a-f]+\(([^)]*)\)", flags)
    probe = subprocess.run(
        [str(python), "-I", "-B", "-c", JIT_PROBE],
        env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60,
    )
    if probe.returncode != 0:
        raise AssertionError(f"the JIT probe crashed the signed python (exit {probe.returncode}): {probe.stderr[-800:]}")
    result = json.loads(probe.stdout.strip().splitlines()[-1])
    receipt = {
        "python": python.relative_to(app).as_posix(),
        "hardened_runtime": bool(hardened and "runtime" in hardened.group(1).split(",")),
        "allow_jit_entitlement": granted.get(JIT_ENTITLEMENT) is True,
        **result,
    }
    if not receipt["hardened_runtime"] or not receipt["allow_jit_entitlement"]:
        raise AssertionError(f"the app's python is not hardened with {JIT_ENTITLEMENT}: {receipt}")
    if result["map_jit"] != {"mapped": True, "returned": 42}:
        raise AssertionError(f"the signed python cannot run MAP_JIT code: {result['map_jit']}")
    if result["ctypes_callback"]["sorted"] != [1, 2, 3, 4, 5] or not result["ctypes_callback"]["calls"]:
        raise AssertionError(f"ctypes callbacks failed in the signed python: {result['ctypes_callback']}")
    return receipt


def process_executables() -> dict[int, tuple[int, str]]:
    output = subprocess.check_output([v1.PS, "-axo", "pid=,ppid=,comm="], text=True)
    rows: dict[int, tuple[int, str]] = {}
    for line in output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3:
            rows[int(parts[0])] = (int(parts[1]), parts[2])
    return rows


class JobLogSampler(threading.Thread):
    """Watch the run job: its log must stream while the Python node still runs."""

    def __init__(self, base: str, secret: str, marker: Path) -> None:
        super().__init__(daemon=True)
        self.base = base
        self.secret = secret
        self.marker = marker
        self.mid_run_lines = 0
        self.samples = 0
        self.halt = threading.Event()

    def run(self) -> None:
        while not self.halt.is_set():
            try:
                jobs = v1.api(self.base, self.secret, "/api/jobs").get("jobs") or []
            except (URLError, OSError, ValueError):
                jobs = []
            for job in jobs:
                if job.get("action") == "run" and job.get("status") == "running" and self.marker.is_file():
                    self.samples += 1
                    self.mid_run_lines = max(self.mid_run_lines, len((job.get("logs") or "").splitlines()))
            self.halt.wait(0.25)


class ProcessSampler(threading.Thread):
    """Record every executable that appears below the launcher during the session."""

    def __init__(self, root_pid: int) -> None:
        super().__init__(daemon=True)
        self.root_pid = root_pid
        self.seen: dict[int, str] = {}
        self.halt = threading.Event()

    def sample(self) -> None:
        rows = process_executables()
        if self.root_pid in rows:
            self.seen.setdefault(self.root_pid, rows[self.root_pid][1])
        frontier = {self.root_pid}
        while frontier:
            parents, frontier = frontier, set()
            for pid, (parent, executable) in rows.items():
                if parent in parents and pid not in frontier:
                    self.seen.setdefault(pid, executable)
                    frontier.add(pid)

    def run(self) -> None:
        while not self.halt.is_set():
            self.sample()
            self.halt.wait(0.05)


def run_native(webframe: Path, base: str, secret: str, environment: dict[str, str],
               commands: list[str]) -> list[dict[str, Any]]:
    control_environment = dict(environment)
    control_environment[v1.WINDOW_ENV] = secret
    result = subprocess.run(
        [str(webframe), "-c", base + "/index.html"],
        input="\n".join(commands) + "\n",
        cwd=Path(environment["HOME"]),
        env=control_environment,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"native Webframe control failed: {result.stderr.replace(secret, '[redacted]')[-1000:]}"
        )
    values = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if len(values) != len(commands) or not all(isinstance(value, dict) for value in values):
        raise AssertionError(f"native Webframe returned {len(values)} results for {len(commands)}")
    return values


def tamper_check(relocated: Path, tamper: Path, project: Path, environment: dict[str, str]) -> dict[str, Any]:
    subprocess.run(["ditto", str(relocated), str(tamper)], check=True, timeout=600)
    site = tamper / "Contents" / "Resources" / "runtime" / "python" / "lib" / "python3.11" / "site-packages"
    metadata = sorted(site.glob("tabulate-*.dist-info/METADATA"))[0]
    text = metadata.read_text()
    version = re.search(r"^Version: (.+)$", text, re.MULTILINE)
    assert version is not None
    metadata.write_text(text.replace(f"Version: {version.group(1)}", f"Version: {version.group(1)}.post999", 1))
    # An invalid port makes a wrongly accepted runtime exit before any window.
    result = subprocess.run(
        [str(tamper / "Contents" / "MacOS" / "Seeknal Studio"), "--project", str(project), "--port", "70000"],
        env=environment, capture_output=True, text=True, timeout=120,
    )
    output = result.stdout + result.stderr
    if result.returncode == 0 or "distributions do not match" not in output:
        raise AssertionError(f"tampered app did not fail closed: exit {result.returncode}: {output[-800:]}")
    subprocess.run(["rm", "-rf", "--", str(tamper)], check=True, timeout=600)
    return {
        "changed": f"{metadata.parent.name}/METADATA Version {version.group(1)} -> {version.group(1)}.post999",
        "exit_code": result.returncode,
        "error": next(line for line in output.splitlines() if "distributions do not match" in line)[:300],
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    hidden: Path | None = None
    previous_handlers: dict[int, Any] = {}
    stopping = False
    runtime_inode = 0
    if args.hide_checkout_runtime:
        if not CHECKOUT_RUNTIME.is_dir() or CHECKOUT_RUNTIME.is_symlink():
            raise SystemExit(f"--hide-checkout-runtime needs the directory {CHECKOUT_RUNTIME}")
        stale = sorted(str(path) for path in ROOT.glob(".runtime.hidden-*"))
        if stale:
            raise SystemExit(f"refusing to hide .runtime while hidden copies exist: {stale}")
        # sys.prefix is what catches a venv: its python symlink resolves outside .runtime.
        uses_runtime = [
            path for path in (sys.executable, sys.prefix, sys.base_prefix, *sys.path)
            if inside(path, CHECKOUT_RUNTIME)
        ]
        if uses_runtime:
            raise SystemExit(
                f"--hide-checkout-runtime must run under an interpreter outside .runtime: {uses_runtime}"
            )
        runtime_inode = os.stat(CHECKOUT_RUNTIME, follow_symlinks=False).st_ino
        hidden = ROOT / f".runtime.hidden-{os.getpid()}"
    output_dir = safe_output(
        Path(args.output_dir) if args.output_dir else Path(tempfile.mkdtemp(prefix="seeknal-relocatable-")),
        "output directory",
    )
    receipt_path = safe_output(
        Path(args.receipt) if args.receipt else output_dir / "relocatable-runtime-receipt.json",
        "receipt",
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema_version": 1,
        "passed": False,
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()),
        "output_dir": str(output_dir),
        "independence": {
            "checkout_runtime_hidden": False,
            "note": (
                "The stronger variant that renames the checkout .runtime was not run; "
                "independence is proven by asserting that no owned process, sys.prefix, "
                "sys.base_prefix, seeknal.__file__ or resolved runtime path lies under the "
                "checkout, the original build, or ~/miniconda3."
            ),
        },
    }
    if args.hide_checkout_runtime:
        receipt["harness_interpreter"] = {
            "executable": sys.executable,
            "version": sys.version,
            "prefix": sys.prefix,
            "base_prefix": sys.base_prefix,
            "isolated": bool(sys.flags.isolated),
            "no_site": bool(sys.flags.no_site),
        }
        receipt["independence"] = {
            "checkout_runtime_hidden": False,
            "checkout_runtime": str(CHECKOUT_RUNTIME),
            "inode": runtime_inode,
            "absent_while_hidden": [],
            # "note" is written by restore_checkout_runtime once the outcome is known.
        }

        def interrupted(number: int, frame: Any) -> None:
            nonlocal stopping
            # One shot: a later signal, wherever it lands, must never interrupt the restore.
            if stopping:
                return
            stopping = True
            raise SystemExit(128 + number)

        for number in HIDE_SIGNALS:
            previous = signal.getsignal(number)
            if previous in (None, signal.SIG_IGN):  # e.g. SIGHUP under nohup stays ignored
                continue
            previous_handlers[number] = previous
            signal.signal(number, interrupted)
    secret = ""
    launcher: subprocess.Popen[str] | None = None
    sampler: ProcessSampler | None = None
    try:
        if hidden is not None:
            os.rename(CHECKOUT_RUNTIME, hidden)
            receipt["independence"].update(checkout_runtime_hidden=True, hidden_as=str(hidden))
        if args.app:
            built = build_app.output_path(args.app)
            if not built.is_dir():
                raise AssertionError(f"--app is not an app directory: {built}")
            started = time.monotonic()
        else:
            uv = build_app.find_uv()
            if uv is None:
                raise AssertionError("uv is required to build the bundled runtime")
            python_build = build_app.default_python_build(Path(uv))
            built = output_dir / "build" / "Seeknal Studio.app"
            command = [
                sys.executable, str(ROOT / "build_app.py"), "--output", str(built),
                "--uv", uv, "--python-build", str(python_build),
            ]
            if args.uv_cache:
                command += ["--uv-cache", str(build_app.output_path(args.uv_cache))]
            started = time.monotonic()
            build = subprocess.run(
                command, cwd=output_dir, env=build_environment(), capture_output=True, text=True, timeout=1800
            )
            (output_dir / "build.log").write_text(build.stdout + build.stderr)
            if build.returncode != 0:
                raise AssertionError(f"build failed with exit {build.returncode}: {build.stderr[-1500:]}")
        manifest = v1.verify_package(built, v1.source_identity())
        built_digest = v1.tree_digest(built)
        receipt["build"] = {
            "app": str(built),
            "seconds": round(time.monotonic() - started, 1),
            "tree_sha256": built_digest,
            "manifest_runtime": manifest["runtime"],
            "runtime_provenance": manifest["runtime_provenance"],
            "host_path_exemptions": manifest.get("host_path_exemptions"),
        }
        if args.app:
            # "seconds" then times the package verification, not a build.
            receipt["build"].update(supplied=True, in_place=args.in_place)
        exempted = set(manifest.get("host_path_exemptions") or {})
        if not exempted <= {LOCK_RELATIVE, WEBFRAME_RELATIVE}:
            raise AssertionError(f"builder exempted unexpected files from its path scan: {sorted(exempted)}")
        missing_keys = {
            "kind", "python_build", "python_version", "python_sha256", "libpython_sha256",
            "lock_sha256", "distributions_sha256", "distribution_count", "seeknal_version",
            "uv_version", "uv_sha256", "tree_sha256", "file_count", "max_macho_minos",
            "bytecode", "build_host",
        } - set(manifest["runtime"])
        if manifest.get("schema_version") != 2 or missing_keys:
            raise AssertionError(f"manifest v2 runtime block is incomplete: {sorted(missing_keys)}")

        if args.in_place:
            # The app is only read, so a read-only mounted image works as it is.
            relocated = built
        else:
            relocated = output_dir / "relocated" / "Moved Seeknal Studio.app"
            relocated.parent.mkdir(parents=True)
            subprocess.run(["ditto", str(built), str(relocated)], check=True, timeout=600)
        relocated_lock = relocated / "Contents" / "Resources" / "studio" / build_app.LOCK_NAME
        receipt["relocated_app"] = str(relocated)
        receipt["static_scan"] = static_scan(relocated, relocated_lock)
        before = v1.tree_digest(relocated)
        if before != built_digest:
            raise AssertionError("ditto changed the app tree")
        receipt["jit"] = jit_check(relocated)

        workspace = output_dir / "session"
        home = workspace / "home"
        outside = workspace / "outside-source"
        home.mkdir(parents=True, mode=0o700)
        outside.mkdir()
        project = v1.copy_demo(workspace)
        (project / "seeknal" / "transforms" / f"{PROBE_NODE}.py").write_text(PROBE_SOURCE)
        environment = v1.sanitized_environment(home)
        environment.update(PATH=DESKTOP_PATH, UV_OFFLINE="1")
        missing_tools = {
            name: subprocess.run(["/usr/bin/which", name], env=environment, capture_output=True).returncode
            for name in ("uv", "python3.11")
        }
        if not all(missing_tools.values()):
            raise AssertionError(f"desktop environment already provides {missing_tools}")
        receipt["launch_environment"] = {
            "keys": sorted(environment),
            "HOME": environment["HOME"],
            "PATH": environment["PATH"],
            "UV_OFFLINE": environment["UV_OFFLINE"],
            "which_exit_codes": missing_tools,
        }

        trust_beforehand(Path(environment["SEEKNAL_STUDIO_PROJECTS_FILE"]), project)
        executable = relocated / "Contents" / "MacOS" / "Seeknal Studio"
        launcher = subprocess.Popen(
            [str(executable), "--project", str(project)],
            cwd=outside, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        sampler = ProcessSampler(launcher.pid)
        sampler.start()
        link = v1.read_link(launcher, timeout=90)
        secret = link_secret(link)
        split = urlsplit(link)
        base = f"{split.scheme}://{split.netloc}"
        state = v1.api(base, secret, "/api/state")
        if state.get("project_path") != str(project.resolve()):
            raise AssertionError("relocated app opened a project other than the temporary copy")
        if state.get("seeknal_version") != "2.14.0":
            raise AssertionError(f"relocated app reports Seeknal {state.get('seeknal_version')}")
        runtime_state = v1.api(base, secret, "/api/environment").get("runtime") or {}
        if runtime_state.get("runtime_kind") != "bundled" or not inside(runtime_state.get("python", "/"), relocated):
            raise AssertionError(f"relocated app reports another runtime: {runtime_state}")
        receipt["api"] = {"seeknal_version": state["seeknal_version"], "runtime": runtime_state}
        if hidden is not None:
            receipt["independence"]["absent_while_hidden"].append(checkout_runtime_absent("app launched"))

        webframe = relocated / "Contents" / "Resources" / "studio" / "bin" / "webframe"
        commands = v1.control_commands()
        if "s?.nodes===6" not in commands[0]:
            raise AssertionError("v1 readiness control changed shape")
        commands[0] = commands[0].replace("s?.nodes===6", "s?.nodes===7")
        log_sampler = JobLogSampler(base, secret, project / PROBE_MARKER)
        log_sampler.start()
        try:
            values = run_native(webframe, base, secret, environment, commands)
        finally:
            log_sampler.halt.set()
            log_sampler.join(timeout=5)
        run_jobs = [job for job in v1.api(base, secret, "/api/jobs").get("jobs") or [] if job.get("action") == "run"]
        final_log = (run_jobs[0].get("logs") or "") if run_jobs else ""
        if log_sampler.samples == 0 or log_sampler.mid_run_lines == 0:
            raise AssertionError(
                "run job log lines did not arrive while the Python node was running "
                f"(samples={log_sampler.samples}, lines={log_sampler.mid_run_lines})"
            )
        initial = {"nodes": 7, "edges": 6, "file": "seeknal/transforms/customer_ltv.yml", "configured": False}
        if values[0] != initial:
            raise AssertionError(f"unexpected initial UI state with the Python node: {values[0]}")
        # The remaining v1 contract is unchanged by the extra Python node.
        v1.assert_ui_results([
            {"nodes": 6, "edges": 5, "file": initial["file"], "configured": False}, *values[1:]
        ])
        marker_path = project / PROBE_MARKER
        if not marker_path.is_file():
            raise AssertionError("the Python node did not run during the explicit run")
        marker = json.loads(marker_path.read_text())
        for key in ("executable", "prefix", "base_prefix", "seeknal_file"):
            if not inside(marker[key], relocated):
                raise AssertionError(f"Python node {key} is outside the relocated app: {marker[key]}")
        if marker["seeknal_version"] != "2.14.0" or not inside(marker["uv"] or "/", relocated):
            raise AssertionError(f"Python node ran with another SDK or uv: {marker}")
        receipt["native_ui"] = {
            "initial": values[0],
            "draft_validation": values[3],
            "draft_apply": values[5],
            "explicit_run": values[7],
            "preview_rows": values[8].get("rowCount"),
            "python_node_marker": marker,
            "job_log_streaming": {
                "samples_while_python_node_running": log_sampler.samples,
                "max_log_lines_seen_mid_run": log_sampler.mid_run_lines,
                "final_log_lines": len(final_log.splitlines()),
                # seeknal run keeps a Python node's stdout in its result metadata,
                # so the plain print is recorded, not required, in the job log.
                "python_node_print_in_job_log": PROBE_PRINT in final_log,
            },
        }
        if hidden is not None:
            receipt["independence"]["absent_while_hidden"].append(
                checkout_runtime_absent("after native run and Python node")
            )

        owned = v1.descendants(launcher.pid)
        sampler.sample()
        windows = {pid for pid, command in owned.items() if str(webframe) in command and " -w " in command}
        servers = {pid for pid, command in owned.items() if command.endswith("/server.py") or "/server.py " in command}
        if len(windows) != 1 or len(servers) != 1:
            raise AssertionError(f"owned process topology incomplete: windows={len(windows)}, servers={len(servers)}")
        executables = sorted({path for path in sampler.seen.values() if path.startswith("/")})
        foreign = [path for path in executables if path not in SHIM_EXECUTABLES and not inside(path, relocated)]
        if foreign:
            raise AssertionError(f"owned processes ran executables outside the app: {foreign}")
        app_executables = [path for path in executables if path not in SHIM_EXECUTABLES]
        independence_paths = [*app_executables, runtime_state["python"], *(marker[key] for key in ("executable", "prefix", "base_prefix", "seeknal_file"))]
        # In place, the session runs from the supplied app itself, so only a copy is a foreign root.
        for root in (ROOT, *(() if args.in_place else (built,)), Path.home() / "miniconda3"):
            hits = [path for path in independence_paths if inside(path, root)]
            if hits:
                raise AssertionError(f"session depends on {root}: {hits}")
        receipt["processes"] = {
            "sampled_count": len(sampler.seen),
            "executables": [
                path.replace(os.path.realpath(relocated), "<relocated app>").replace(str(relocated), "<relocated app>")
                for path in executables
            ],
            "owned_at_close": len(owned),
        }

        captured = set(owned)
        os.kill(next(iter(windows)), signal.SIGTERM)
        launcher.wait(timeout=30)
        sampler.halt.set()
        if launcher.returncode != 0:
            raise AssertionError(f"launcher exited with {launcher.returncode}")
        if not v1.wait_processes_gone(captured):
            raise AssertionError("owned app processes remained after native window close")
        try:
            v1.api(base, secret, "/api/state")
        except (URLError, OSError):
            pass
        else:
            raise AssertionError("relocated backend remained reachable after window close")
        receipt["shutdown"] = {"launcher_exit": 0, "all_owned_processes_stopped": True}

        after = v1.tree_digest(relocated)
        if after != before:
            raise AssertionError("the relocated app changed during the session")
        receipt["digests"] = {"relocated_before": before, "relocated_after": after, "built": built_digest}
        receipt["tamper"] = tamper_check(relocated, output_dir / "tampered" / "Seeknal Studio.app", project, environment)
        if hidden is not None:
            receipt["independence"]["absent_while_hidden"].append(
                checkout_runtime_absent("after shutdown and tamper control")
            )
        receipt["passed"] = True
    except BaseException as error:
        message = str(error)
        receipt["error"] = (message.replace(secret, "[redacted]") if secret else message)[:1500]
        raise
    finally:
        stopping = True  # first: from here on the one-shot handler never raises
        # Restore first, so no later cleanup failure can leave .runtime hidden.
        restore_error: AssertionError | None = None
        if hidden is not None:
            failure = restore_checkout_runtime(hidden, runtime_inode, receipt["independence"])
            if failure is not None:
                receipt["passed"] = False
                restore_error = AssertionError(f"checkout .runtime was not restored cleanly: {failure}")
        try:
            if sampler is not None:
                sampler.halt.set()
            if launcher is not None and launcher.poll() is None:
                launcher.terminate()
                try:
                    launcher.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    launcher.kill()
                    launcher.wait(timeout=5)
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
            print(f"Receipt: {receipt_path}")
        finally:
            for number, handler in previous_handlers.items():
                signal.signal(number, handler)
            if restore_error is not None:
                raise restore_error
    print(
        "Seeknal Studio relocatable runtime: relocated app ran offline with a desktop PATH, "
        "native edit/draft/apply/run/preview plus a Python node, unchanged tree, owned shutdown, "
        "and a fail-closed tamper control."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
