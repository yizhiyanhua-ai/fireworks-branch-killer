#!/usr/bin/env python3
"""
fireworks-branch-killer (fbk) disk audit & manifest-driven safe purge engine.

Zero third-party dependencies (Python 3.9+ stdlib + system lsof / ps / df / tmutil).
Provides:
  - Read-only large-directory concentration profiling (`audit-disk`) without following
    symlinks or triggering macOS iCloud dataless downloads.
  - Two-layer protection scoping (whole-tree hard guards + task-level keyword scoping)
    plus `(dev, inode)` hard blocking via `--protect-manifest`.
  - Global `(dev, inode)` deduplication, hardlink linkage group detection, and retained
    directory independence verification.
  - Six fail-closed machine assertions guarding decoupled manifest-driven execution.
  - Batched controlled removal (heavy blobs first, small-file trees last) with per-batch
    live `lsof`/`ps`/`mtime` recheck, zero parent-directory chmod escape, and post-apply
    64-byte forward-read verification.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# Python 3.14 on macOS does not always expose UF_DATALESS; macOS <sys/stat.h> defines SF_DATALESS=0x40000000.
MACOS_DATALESS_FLAG = int(getattr(stat, "UF_DATALESS", getattr(stat, "SF_DATALESS", 0x40000000)))

PURGE_CATEGORIES: Tuple[str, ...] = (
    "caches",
    "oci",
    "node_modules",
    "vendor",
    "gocache",
    "build_bin",
    "retries",
    "scan_db",
    "xcode_derived",
    "stale_tmp",
)

MANIFEST_COLUMNS: Tuple[str, ...] = (
    "tier",
    "category",
    "path",
    "allocated_bytes",
    "logical_bytes",
    "file_count",
    "protection_check",
)

SYSTEM_ROOT_GUARDS: Set[str] = {
    "/",
    "/System",
    "/Library",
    "/Applications",
    "/bin",
    "/sbin",
    "/usr",
    "/etc",
    "/var",
    "/private",
    "/private/var",
    "/Volumes",
}

DEFAULT_LAYER1_EXACT_SEGMENTS: Set[str] = {"DONE", ".fbk-keep", ".delivery"}

DEFAULT_LAYER1_PATH_SUBSTRINGS: List[str] = [
    "Application Support/orca",
    "artifacts/pipeline-metrics",
    "/Library/Apple",
    "/.ssh",
    "/.gnupg",
    "/Keychains",
]

DEFAULT_LAYER1_SEGMENT_PREFIXES: Tuple[str, ...] = ("com.apple.",)

DEFAULT_LAYER2_TASK_KEYWORDS: List[str] = ["finance", "rollback", "price-sheet"]

DEFAULT_NESTED_CONTAINERS: Set[str] = {
    "source",
    "src",
    "node_modules",
    "vendor",
    "gocache",
    "go-build",
    "build-oci",
    "oci-layout",
    ".venv",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".gradle",
    "DerivedData",
}

ATTEMPT_DIR_RE = re.compile(r"^ATTEMPT[-_].*", re.IGNORECASE)
TMP_DIR_RE = re.compile(r"^(?:tmp|temp|fbk|gate|qa-tmp)-.+|.+\.tmp$", re.IGNORECASE)
DEV_INO_COLON_RE = re.compile(r"^(\d+):(\d+)$")
_PROC_ARG_BOUNDARY_CHARS = set(" \t\r\n/:='\",;)]}")
_REDACTED_MARKERS = ("<redacted>", "[redacted]", "***")


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts_to_utc_iso(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def human_bytes(num_bytes: int) -> str:
    if num_bytes < 0:
        return "-" + human_bytes(-num_bytes)
    units = ["B", "KB", "MB", "GB", "TB"]
    val = float(num_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def normpath_abs(path: str | Path) -> str:
    return os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(path))))


def realpath_str(path: str | Path) -> str:
    return os.path.realpath(os.path.expanduser(os.fspath(path)))


def has_parent_traversal(raw_path: str) -> bool:
    norm_raw = raw_path.replace("\\", "/")
    return ".." in norm_raw.split("/")


def is_subpath(child: str, parent: str) -> bool:
    c = os.path.normpath(child)
    p = os.path.normpath(parent)
    if p == os.sep:
        return c.startswith(os.sep)
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


def is_strict_subpath(child: str, parent: str) -> bool:
    c = os.path.normpath(child)
    p = os.path.normpath(parent)
    if c == p:
        return False
    if p == os.sep:
        return c.startswith(os.sep)
    return c.startswith(p.rstrip(os.sep) + os.sep)


def _private_prefix_variants(path_str: str) -> Set[str]:
    """Return macOS /private equivalence variants for fast lsof/ps prefix matching."""
    out = {os.path.normpath(path_str)}
    if path_str.startswith("/private/"):
        stripped = path_str[len("/private") :]
        if stripped.startswith("/"):
            out.add(os.path.normpath(stripped))
    elif path_str.startswith("/var/") or path_str.startswith("/tmp/") or path_str in ("/var", "/tmp"):
        out.add(os.path.normpath("/private" + path_str))
    return out


def _system_guard_set() -> Set[str]:
    guards = set(SYSTEM_ROOT_GUARDS)
    for base in ("/Users", "/home"):
        guards.add(base)
        guards.add(realpath_str(base))
    home = os.path.expanduser("~")
    if home and home != "~":
        guards.add(normpath_abs(home))
        guards.add(realpath_str(home))
    return guards


def is_dataless_stat(st: os.stat_result) -> bool:
    flags = int(getattr(st, "st_flags", 0) or 0)
    return bool(flags & MACOS_DATALESS_FLAG)


def stat_allocated_bytes(st: os.stat_result) -> int:
    if is_dataless_stat(st):
        return 0
    blocks = getattr(st, "st_blocks", None)
    if blocks is not None:
        return max(0, int(blocks) * 512)
    return max(0, int(st.st_size))


def _probe_existing_ancestor(path: str) -> str:
    cur = normpath_abs(path)
    while not os.path.exists(cur) and cur != os.path.dirname(cur):
        cur = os.path.dirname(cur)
    return cur if os.path.exists(cur) else "/"


def _parse_df_k_output(stdout: str) -> Optional[Dict[str, Any]]:
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    header = lines[0]
    row_line = lines[-1]
    parts = row_line.split()
    if len(parts) < 6:
        return None

    # macOS df -k includes inode columns:
    # Filesystem 1024-blocks Used Available Capacity iused ifree %iused Mounted on
    if "iused" in header and len(parts) >= 9:
        try:
            total_k = int(parts[1])
            used_k = int(parts[2])
            avail_k = int(parts[3])
            cap_str = parts[4].rstrip("%")
            cap_pct = float(cap_str) if cap_str else 0.0
            iused = int(parts[5])
            ifree = int(parts[6])
            mount = " ".join(parts[8:])
            return {
                "filesystem": parts[0],
                "mounted_on": mount,
                "total_bytes": total_k * 1024,
                "used_bytes": used_k * 1024,
                "avail_bytes": avail_k * 1024,
                "avail_human": human_bytes(avail_k * 1024),
                "capacity_pct": cap_pct,
                "iused": iused,
                "ifree": ifree,
            }
        except ValueError:
            pass

    # Generic POSIX/Linux df -k:
    # Filesystem 1K-blocks Used Available Use% Mounted on
    try:
        total_k = int(parts[1])
        used_k = int(parts[2])
        avail_k = int(parts[3])
        cap_str = parts[4].rstrip("%")
        cap_pct = float(cap_str) if cap_str else 0.0
        mount = " ".join(parts[5:])
        return {
            "filesystem": parts[0],
            "mounted_on": mount,
            "total_bytes": total_k * 1024,
            "used_bytes": used_k * 1024,
            "avail_bytes": avail_k * 1024,
            "avail_human": human_bytes(avail_k * 1024),
            "capacity_pct": cap_pct,
            "iused": None,
            "ifree": None,
        }
    except ValueError:
        return None


def collect_df_snapshot(path: str = "/") -> Dict[str, Any]:
    """Capture volume-level df -k (with inode counts when available) and fallback to shutil.disk_usage."""
    probe = _probe_existing_ancestor(path)
    captured_at = now_utc_iso()
    try:
        proc = subprocess.run(
            ["df", "-k", probe],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode == 0:
            parsed = _parse_df_k_output(proc.stdout)
            if parsed is not None:
                if parsed["iused"] is None:
                    iproc = subprocess.run(
                        ["df", "-ik", probe],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=5,
                    )
                    if iproc.returncode == 0:
                        ilines = [ln for ln in iproc.stdout.splitlines() if ln.strip()]
                        if len(ilines) >= 2:
                            iparts = ilines[-1].split()
                            if len(iparts) >= 4:
                                try:
                                    parsed["iused"] = int(iparts[2])
                                    parsed["ifree"] = int(iparts[3])
                                except ValueError:
                                    pass
                return {**parsed, "probe_path": probe, "captured_at": captured_at, "ok": True, "error": None}
    except (OSError, subprocess.TimeoutExpired) as exc:
        err_msg = str(exc)
    else:
        err_msg = "df parse failed"

    try:
        du = shutil.disk_usage(probe)
        cap_pct = round((du.used / float(du.total)) * 100.0, 1) if du.total > 0 else 0.0
        return {
            "filesystem": "",
            "mounted_on": probe,
            "total_bytes": du.total,
            "used_bytes": du.used,
            "avail_bytes": du.free,
            "avail_human": human_bytes(du.free),
            "capacity_pct": cap_pct,
            "iused": None,
            "ifree": None,
            "probe_path": probe,
            "captured_at": captured_at,
            "ok": True,
            "error": f"df fallback: {err_msg}",
        }
    except OSError as exc:
        return {
            "filesystem": "",
            "mounted_on": probe,
            "total_bytes": 0,
            "used_bytes": 0,
            "avail_bytes": 0,
            "avail_human": "0 B",
            "capacity_pct": 0.0,
            "iused": None,
            "ifree": None,
            "probe_path": probe,
            "captured_at": captured_at,
            "ok": False,
            "error": str(exc),
        }


def list_apfs_local_snapshots(mount: str = "/") -> Dict[str, Any]:
    """Read-only macOS APFS local snapshot listing via `tmutil listlocalsnapshots`."""
    if sys.platform != "darwin":
        return {"supported": False, "mount": mount, "count": 0, "snapshots": [], "error": None}
    try:
        proc = subprocess.run(
            ["tmutil", "listlocalsnapshots", mount],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode != 0:
            return {
                "supported": True,
                "mount": mount,
                "count": 0,
                "snapshots": [],
                "error": (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}",
            }
        snaps: List[str] = []
        for ln in proc.stdout.splitlines():
            s = ln.strip()
            if not s or s.lower().startswith("snapshots for"):
                continue
            snaps.append(s)
        return {"supported": True, "mount": mount, "count": len(snaps), "snapshots": snaps, "error": None}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"supported": True, "mount": mount, "count": 0, "snapshots": [], "error": str(exc)}


def collect_active_process_state(
    target_prefixes: Optional[List[str]] = None,
    ignore_self: bool = True,
    timeout: int = 8,
) -> Dict[str, Any]:
    """Capture live open files/cwds via `lsof -nP -F pcn` and process command lines via `ps`."""
    ignore_pids: Set[int] = set()
    if ignore_self:
        ignore_pids.add(os.getpid())
        ignore_pids.add(os.getppid())

    expanded_prefixes: List[str] = []
    if target_prefixes:
        pset: Set[str] = set()
        for raw in target_prefixes:
            if not raw:
                continue
            pset.update(_private_prefix_variants(normpath_abs(raw)))
            pset.update(_private_prefix_variants(realpath_str(raw)))
        expanded_prefixes = sorted(pset)

    def _matches_prefix(p_norm: str) -> bool:
        if not expanded_prefixes:
            return True
        for pref in expanded_prefixes:
            if pref == os.sep:
                return True
            if p_norm == pref or p_norm.startswith(pref + os.sep):
                return True
        return False

    open_paths: Dict[str, Set[str]] = {}
    lsof_status = "ok"
    lsof_error = None
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-F", "pcn"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            lsof_status = "unavailable"
            lsof_error = proc.stderr.strip() or f"exit {proc.returncode}"
        else:
            cur_pid: Optional[int] = None
            cur_cmd = ""
            for line in proc.stdout.splitlines():
                if not line:
                    continue
                tag, val = line[0], line[1:]
                if tag == "p":
                    try:
                        cur_pid = int(val)
                    except ValueError:
                        cur_pid = None
                    cur_cmd = ""
                elif tag == "c":
                    cur_cmd = val.strip()
                elif tag == "n":
                    if cur_pid is None or cur_pid in ignore_pids:
                        continue
                    if not val.startswith("/"):
                        continue
                    p_norm = os.path.normpath(val)
                    if not _matches_prefix(p_norm):
                        continue
                    label = f"{cur_pid}:{cur_cmd or 'proc'}"
                    open_paths.setdefault(p_norm, set()).add(label)
    except (OSError, subprocess.TimeoutExpired) as exc:
        lsof_status = "unavailable"
        lsof_error = str(exc)

    proc_args: List[Tuple[int, str, str]] = []
    ps_status = "ok"
    ps_error = None
    try:
        pproc = subprocess.run(
            ["ps", "-axo", "pid=,comm=,args="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if pproc.returncode != 0 and not pproc.stdout.strip():
            ps_status = "unavailable"
            ps_error = pproc.stderr.strip() or f"exit {pproc.returncode}"
        else:
            for line in pproc.stdout.splitlines():
                s = line.strip()
                if not s:
                    continue
                parts = s.split(None, 2)
                if len(parts) < 2:
                    continue
                try:
                    pid = int(parts[0])
                except ValueError:
                    continue
                if pid in ignore_pids:
                    continue
                comm = parts[1]
                args_str = parts[2] if len(parts) >= 3 else comm
                if os.path.basename(comm) == "ps":
                    continue
                proc_args.append((pid, os.path.basename(comm), args_str))
    except (OSError, subprocess.TimeoutExpired) as exc:
        ps_status = "unavailable"
        ps_error = str(exc)

    return {
        "lsof_status": lsof_status,
        "lsof_error": lsof_error,
        "ps_status": ps_status,
        "ps_error": ps_error,
        "open_paths": open_paths,
        "proc_args": proc_args,
        "captured_at": now_utc_iso(),
    }


def _arg_contains_path_boundary(args_text: str, needle: str) -> bool:
    if not needle or needle not in args_text:
        return False
    start = 0
    nlen = len(needle)
    tlen = len(args_text)
    while True:
        idx = args_text.find(needle, start)
        if idx == -1:
            return False
        before_ok = idx == 0 or args_text[idx - 1] in " \t\r\n:='\",;([{"
        end_idx = idx + nlen
        after_ok = end_idx == tlen or args_text[end_idx] in _PROC_ARG_BOUNDARY_CHARS
        if before_ok and after_ok:
            return True
        start = idx + 1


def find_active_hits_for_path(target_path: str, proc_state: Dict[str, Any]) -> List[str]:
    """Return sorted active lsof/ps references hitting target_path (or inside it)."""
    hits: Set[str] = set()
    t_variants: Set[str] = set()
    t_variants.update(_private_prefix_variants(normpath_abs(target_path)))
    t_variants.update(_private_prefix_variants(realpath_str(target_path)))
    sorted_variants = sorted(t_variants)

    open_paths: Dict[str, Set[str]] = proc_state.get("open_paths", {})
    for op, procs in open_paths.items():
        if any(is_subpath(op, tv) for tv in sorted_variants):
            for pr in procs:
                hits.add(f"lsof:{pr}:{op}")
                if len(hits) >= 20:
                    break
        if len(hits) >= 20:
            break

    proc_args: List[Tuple[int, str, str]] = proc_state.get("proc_args", [])
    for pid, comm, args_str in proc_args:
        if any(_arg_contains_path_boundary(args_str, tv) for tv in sorted_variants):
            hits.add(f"ps:{pid}:{comm}")
            if len(hits) >= 25:
                break

    return sorted(hits)


def _open_maybe_gzip(path: str, mode: str = "rt") -> io.TextIOBase:
    if path.endswith(".gz"):
        return gzip.open(path, mode, encoding="utf-8", errors="replace")  # type: ignore[return-value]
    return open(path, mode, encoding="utf-8", errors="replace")  # type: ignore[return-value]


def _is_redacted_path(raw: str) -> bool:
    low = raw.strip().lower()
    if not low:
        return True
    return any(tok in low for tok in _REDACTED_MARKERS)


class ProtectionEngine:
    """Two-layer protection scope plus `(dev, inode)` hard blocking."""

    def __init__(
        self,
        protect_manifests: Optional[List[str]] = None,
        protect_keywords: Optional[List[str]] = None,
        task_protect_keywords: Optional[List[str]] = None,
        scan_roots: Optional[List[str]] = None,
        nested_containers: Optional[Set[str]] = None,
    ) -> None:
        self.system_guards = _system_guard_set()
        self.scan_roots_norm = [normpath_abs(r) for r in (scan_roots or []) if r]
        self.scan_roots_real = [realpath_str(r) for r in (scan_roots or []) if r]
        self.root_guard_set = set(self.scan_roots_norm) | set(self.scan_roots_real)

        self.layer1_exact_segments: Set[str] = set(DEFAULT_LAYER1_EXACT_SEGMENTS)
        self.layer1_substrings: List[str] = list(DEFAULT_LAYER1_PATH_SUBSTRINGS)
        self.layer1_segment_prefixes: Tuple[str, ...] = DEFAULT_LAYER1_SEGMENT_PREFIXES
        self.extra_layer1_keywords: List[str] = [k.strip() for k in (protect_keywords or []) if k and k.strip()]

        self.layer2_task_keywords: List[str] = []
        seen_kw: Set[str] = set()
        for kw in list(DEFAULT_LAYER2_TASK_KEYWORDS) + list(task_protect_keywords or []):
            clean = kw.strip()
            if clean and clean.lower() not in seen_kw:
                seen_kw.add(clean.lower())
                self.layer2_task_keywords.append(clean)

        self.nested_containers: Set[str] = set(
            nested_containers if nested_containers is not None else DEFAULT_NESTED_CONTAINERS
        )
        self.nested_containers_lower: Set[str] = {s.lower() for s in self.nested_containers}

        self.protected_paths: Set[str] = set()
        self.protected_inodes: Set[Tuple[int, int]] = set()
        self.loaded_manifest_entries: int = 0
        self.manifest_errors: List[str] = []

        for mf in protect_manifests or []:
            self.load_protect_manifest(mf)

    def _register_protected_path(self, raw_path: str) -> None:
        if _is_redacted_path(raw_path):
            return
        if not os.path.isabs(raw_path):
            return
        pn = normpath_abs(raw_path)
        pr = realpath_str(raw_path)
        self.protected_paths.add(pn)
        self.protected_paths.add(pr)

        if not os.path.lexists(pn):
            return
        try:
            st = os.lstat(pn)
            self.protected_inodes.add((st.st_dev, st.st_ino))
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                stack = [pr]
                while stack:
                    cur = stack.pop()
                    try:
                        with os.scandir(cur) as it:
                            for entry in it:
                                try:
                                    est = entry.stat(follow_symlinks=False)
                                    self.protected_inodes.add((est.st_dev, est.st_ino))
                                    if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
                                        stack.append(entry.path)
                                except OSError:
                                    continue
                    except OSError:
                        continue
        except OSError:
            pass

    def load_protect_manifest(self, manifest_path: str) -> None:
        """Load protected paths and/or `(dev, inode)` tuples from .tsv[.gz] or .txt[.gz]."""
        mp = os.path.expanduser(manifest_path)
        if not os.path.isfile(mp):
            self.manifest_errors.append(f"Protect manifest not found: {mp}")
            return
        known_headers = {"path", "realpath", "protected_path", "dev", "inode", "ino", "st_dev", "st_ino", "dev_inode"}
        col_map: Optional[Dict[str, int]] = None
        first_data_seen = False

        try:
            with _open_maybe_gzip(mp, "rt") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    cols = [c.strip() for c in line.split("\t")]
                    if not first_data_seen:
                        first_data_seen = True
                        low_cols = [c.lower() for c in cols]
                        if len(cols) >= 2 and any(c in known_headers for c in low_cols):
                            col_map = {name: idx for idx, name in enumerate(low_cols)}
                            continue
                        if len(cols) == 1 and low_cols[0] in known_headers:
                            col_map = {low_cols[0]: 0}
                            continue

                    self.loaded_manifest_entries += 1
                    if col_map is not None:
                        dev_val: Optional[int] = None
                        ino_val: Optional[int] = None
                        for dk in ("dev", "st_dev"):
                            if dk in col_map and col_map[dk] < len(cols) and cols[col_map[dk]].isdigit():
                                dev_val = int(cols[col_map[dk]])
                                break
                        for ik in ("inode", "ino", "st_ino"):
                            if ik in col_map and col_map[ik] < len(cols) and cols[col_map[ik]].isdigit():
                                ino_val = int(cols[col_map[ik]])
                                break
                        if "dev_inode" in col_map and col_map["dev_inode"] < len(cols):
                            m = DEV_INO_COLON_RE.match(cols[col_map["dev_inode"]])
                            if m:
                                dev_val, ino_val = int(m.group(1)), int(m.group(2))
                        if dev_val is not None and ino_val is not None:
                            self.protected_inodes.add((dev_val, ino_val))
                        for pk in ("path", "realpath", "protected_path"):
                            if pk in col_map and col_map[pk] < len(cols):
                                self._register_protected_path(cols[col_map[pk]])
                        continue

                    # Headerless fallback formats
                    if len(cols) == 1:
                        m = DEV_INO_COLON_RE.match(cols[0])
                        if m:
                            self.protected_inodes.add((int(m.group(1)), int(m.group(2))))
                        else:
                            self._register_protected_path(cols[0])
                    elif len(cols) == 2:
                        m = DEV_INO_COLON_RE.match(cols[0])
                        if m:
                            self.protected_inodes.add((int(m.group(1)), int(m.group(2))))
                            self._register_protected_path(cols[1])
                        elif cols[0].isdigit() and cols[1].isdigit():
                            self.protected_inodes.add((int(cols[0]), int(cols[1])))
                        else:
                            # Handle `path\treason`
                            self._register_protected_path(cols[0])
                    else:
                        if cols[0].isdigit() and cols[1].isdigit():
                            self.protected_inodes.add((int(cols[0]), int(cols[1])))
                            self._register_protected_path(cols[2])
                        else:
                            m = DEV_INO_COLON_RE.match(cols[0])
                            if m:
                                self.protected_inodes.add((int(m.group(1)), int(m.group(2))))
                                self._register_protected_path(cols[1])
                            else:
                                self._register_protected_path(cols[0])
        except OSError as exc:
            self.manifest_errors.append(f"Failed reading protect manifest {mp}: {exc}")

    def is_special_rel_path(self, rel_path: str) -> bool:
        """Fast check used during tree walk so only potentially protected relative paths are retained."""
        parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
        for seg in parts:
            if seg in self.layer1_exact_segments:
                return True
            if any(seg.startswith(pref) for pref in self.layer1_segment_prefixes):
                return True
        norm_rel = rel_path.replace("\\", "/")
        low_rel = norm_rel.lower()
        for sub in self.layer1_substrings:
            if sub.strip("/").lower() in low_rel:
                return True
        for kw in self.extra_layer1_keywords:
            if kw.lower() in low_rel:
                return True
        return False

    def _task_scope_parts(self, cand_norm: str, cand_real: str) -> List[str]:
        """Extract directory segments strictly before entering nested containers (Layer 2 scope)."""
        rel_parts: Optional[List[str]] = None
        for r_real in self.scan_roots_real:
            if is_strict_subpath(cand_real, r_real):
                rel = os.path.relpath(cand_real, r_real)
                rel_parts = [p for p in rel.split(os.sep) if p and p != "."]
                break
        if rel_parts is None:
            for r_norm in self.scan_roots_norm:
                if is_strict_subpath(cand_norm, r_norm):
                    rel = os.path.relpath(cand_norm, r_norm)
                    rel_parts = [p for p in rel.split(os.sep) if p and p != "."]
                    break
        if rel_parts is None:
            rel_parts = [p for p in cand_norm.split(os.sep) if p]

        scope: List[str] = []
        for seg in rel_parts:
            if seg.lower() in self.nested_containers_lower or ATTEMPT_DIR_RE.match(seg):
                break
            scope.append(seg)
        return scope

    def _check_layer1_text(self, path_text: str, reasons: Set[str], prefix: str) -> None:
        slash_text = path_text.replace("\\", "/")
        low_text = slash_text.lower()
        parts = [p for p in slash_text.split("/") if p]
        for seg in parts:
            if seg in self.layer1_exact_segments:
                reasons.add(f"{prefix}_segment({seg})")
            for pref in self.layer1_segment_prefixes:
                if seg.startswith(pref):
                    reasons.add(f"{prefix}_prefix({pref})")
        for sub in self.layer1_substrings:
            if sub.lower() in low_text:
                reasons.add(f"{prefix}_substring({sub})")
        for kw in self.extra_layer1_keywords:
            if kw.lower() in low_text:
                reasons.add(f"{prefix}_keyword({kw})")

    def check_candidate(
        self,
        path: str,
        tree_inodes: Optional[Set[Tuple[int, int]]] = None,
        tree_rel_paths: Optional[List[str]] = None,
    ) -> List[str]:
        reasons: Set[str] = set()
        if not path or not str(path).strip():
            return ["invalid_empty_path"]
        if has_parent_traversal(path):
            reasons.add("invalid_parent_traversal")

        cand_norm = normpath_abs(path)
        cand_real = realpath_str(path)

        # System root & scan root guards
        if cand_norm in self.system_guards or cand_real in self.system_guards:
            reasons.add("layer1_system_root_guard")
        if cand_norm in self.root_guard_set or cand_real in self.root_guard_set:
            reasons.add("layer1_scan_root_self")
        for g in self.system_guards:
            if g != "/" and is_strict_subpath(g, cand_real):
                reasons.add("layer1_ancestor_of_system_guard")
                break

        # Layer 1 explicit protected paths (overlap in either direction)
        for p_prot in self.protected_paths:
            if is_subpath(cand_norm, p_prot) or is_subpath(cand_real, p_prot):
                reasons.add(f"layer1_protected_path({p_prot})")
                break
            if is_subpath(p_prot, cand_norm) or is_subpath(p_prot, cand_real):
                reasons.add(f"layer1_contains_protected_path({p_prot})")
                break

        # Layer 1 (dev, inode) hard block on candidate itself & whole subtree
        if os.path.lexists(cand_norm):
            try:
                st = os.lstat(cand_norm)
                if (st.st_dev, st.st_ino) in self.protected_inodes:
                    reasons.add(f"layer1_protected_inode({st.st_dev}:{st.st_ino})")
            except OSError:
                pass
        if tree_inodes and self.protected_inodes:
            hit_inos = tree_inodes.intersection(self.protected_inodes)
            if hit_inos:
                sample = sorted(hit_inos)[0]
                reasons.add(f"layer1_protected_inode_in_tree({sample[0]}:{sample[1]},count={len(hit_inos)})")

        # Layer 1 whole-tree sentinels & keywords (on candidate path and relative entries inside)
        self._check_layer1_text(cand_norm, reasons, "layer1")
        if cand_real != cand_norm:
            self._check_layer1_text(cand_real, reasons, "layer1")
        for rel in tree_rel_paths or []:
            self._check_layer1_text(rel, reasons, "layer1_inner")

        # Layer 2 task-directory-level keyword scoping (stops before nested containers / ATTEMPT-*)
        scope_parts = self._task_scope_parts(cand_norm, cand_real)
        for seg in scope_parts:
            seg_low = seg.lower()
            for kw in self.layer2_task_keywords:
                if kw.lower() in seg_low:
                    reasons.add(f"layer2_task_protect({kw})")

        return sorted(reasons)


def scan_tree_metadata(
    target_path: str,
    special_rel_predicate: Optional[Callable[[str], bool]] = None,
    collect_inodes: bool = True,
    max_special_paths: int = 200,
) -> Dict[str, Any]:
    """Pure os.scandir/os.lstat metadata walk. Never follows symlinks or hydrates dataless files."""
    exists = os.path.lexists(target_path)
    if not exists:
        return {
            "exists": False,
            "is_symlink": False,
            "is_dir": False,
            "allocated_bytes": 0,
            "raw_allocated_bytes": 0,
            "logical_bytes": 0,
            "raw_logical_bytes": 0,
            "file_count": 0,
            "dir_count": 0,
            "symlink_count": 0,
            "dataless_count": 0,
            "hardlink_file_count": 0,
            "max_mtime": 0,
            "inodes": {},
            "special_rel_paths": [],
            "scan_errors": ["missing_path"],
            "fatal_error": True,
        }

    try:
        root_st = os.lstat(target_path)
    except OSError as exc:
        return {
            "exists": True,
            "is_symlink": False,
            "is_dir": False,
            "allocated_bytes": 0,
            "raw_allocated_bytes": 0,
            "logical_bytes": 0,
            "raw_logical_bytes": 0,
            "file_count": 0,
            "dir_count": 0,
            "symlink_count": 0,
            "dataless_count": 0,
            "hardlink_file_count": 0,
            "max_mtime": 0,
            "inodes": {},
            "special_rel_paths": [],
            "scan_errors": [str(exc)],
            "fatal_error": True,
        }

    max_mtime = int(root_st.st_mtime)
    inodes: Dict[Tuple[int, int], Tuple[int, int, int, int, str]] = {}
    special_rel_paths: List[str] = []
    scan_errors: List[str] = []

    if stat.S_ISLNK(root_st.st_mode):
        return {
            "exists": True,
            "is_symlink": True,
            "is_dir": False,
            "allocated_bytes": 0,
            "raw_allocated_bytes": 0,
            "logical_bytes": int(root_st.st_size),
            "raw_logical_bytes": int(root_st.st_size),
            "file_count": 0,
            "dir_count": 0,
            "symlink_count": 1,
            "dataless_count": 1 if is_dataless_stat(root_st) else 0,
            "hardlink_file_count": 0,
            "max_mtime": max_mtime,
            "inodes": {},
            "special_rel_paths": [],
            "scan_errors": [],
            "fatal_error": False,
        }

    if not stat.S_ISDIR(root_st.st_mode):
        dl = 1 if is_dataless_stat(root_st) else 0
        alloc = stat_allocated_bytes(root_st)
        logi = max(0, int(root_st.st_size))
        nlink = int(root_st.st_nlink)
        if collect_inodes:
            inodes[(root_st.st_dev, root_st.st_ino)] = (alloc, logi, nlink, 1, os.path.basename(target_path))
        return {
            "exists": True,
            "is_symlink": False,
            "is_dir": False,
            "allocated_bytes": alloc,
            "raw_allocated_bytes": alloc,
            "logical_bytes": logi,
            "raw_logical_bytes": logi,
            "file_count": 1,
            "dir_count": 0,
            "symlink_count": 0,
            "dataless_count": dl,
            "hardlink_file_count": 1 if nlink > 1 else 0,
            "max_mtime": max_mtime,
            "inodes": inodes,
            "special_rel_paths": [],
            "scan_errors": [],
            "fatal_error": False,
        }

    alloc_dedup = 0
    raw_alloc = 0
    logical_dedup = 0
    raw_logical = 0
    file_count = 0
    dir_count = 0
    symlink_count = 0
    dataless_count = 0
    hardlink_file_count = 0
    seen_non_collect_inodes: Set[Tuple[int, int]] = set()
    stack: List[Tuple[str, str]] = [(target_path, "")]

    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    rel = entry.name if not rel_prefix else f"{rel_prefix}/{entry.name}"
                    if special_rel_predicate and len(special_rel_paths) < max_special_paths:
                        if special_rel_predicate(rel):
                            special_rel_paths.append(rel)
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        if len(scan_errors) < 20:
                            scan_errors.append(f"{rel}: {exc}")
                        continue

                    mt = int(st.st_mtime)
                    if mt > max_mtime:
                        max_mtime = mt

                    if stat.S_ISLNK(st.st_mode):
                        symlink_count += 1
                        if is_dataless_stat(st):
                            dataless_count += 1
                        continue

                    if stat.S_ISDIR(st.st_mode):
                        dir_count += 1
                        stack.append((entry.path, rel))
                        continue

                    if stat.S_ISREG(st.st_mode):
                        file_count += 1
                        dl = is_dataless_stat(st)
                        if dl:
                            dataless_count += 1
                        a_b = stat_allocated_bytes(st)
                        l_b = max(0, int(st.st_size))
                        nlink = int(st.st_nlink)
                        raw_alloc += a_b
                        raw_logical += l_b
                        if nlink > 1:
                            hardlink_file_count += 1
                        key = (st.st_dev, st.st_ino)
                        if collect_inodes:
                            prev = inodes.get(key)
                            if prev is None:
                                inodes[key] = (a_b, l_b, nlink, 1, rel)
                                alloc_dedup += a_b
                                logical_dedup += l_b
                            else:
                                inodes[key] = (prev[0], prev[1], max(prev[2], nlink), prev[3] + 1, prev[4])
                        else:
                            if key not in seen_non_collect_inodes:
                                seen_non_collect_inodes.add(key)
                                alloc_dedup += a_b
                                logical_dedup += l_b
        except OSError as exc:
            if len(scan_errors) < 20:
                scan_errors.append(f"{rel_prefix or '.'}: {exc}")

    return {
        "exists": True,
        "is_symlink": False,
        "is_dir": True,
        "allocated_bytes": alloc_dedup,
        "raw_allocated_bytes": raw_alloc,
        "logical_bytes": logical_dedup,
        "raw_logical_bytes": raw_logical,
        "file_count": file_count,
        "dir_count": dir_count,
        "symlink_count": symlink_count,
        "dataless_count": dataless_count,
        "hardlink_file_count": hardlink_file_count,
        "max_mtime": max_mtime,
        "inodes": inodes,
        "special_rel_paths": special_rel_paths,
        "scan_errors": scan_errors,
        "fatal_error": False,
    }


def analyze_global_dedup_and_hardlinks(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute global `(dev, inode)` dedup net bytes and intra-/external hardlink linkage groups."""
    simple_sum_alloc = sum(int(it.get("allocated_bytes", 0)) for it in items)
    simple_sum_logical = sum(int(it.get("logical_bytes", 0)) for it in items)

    # key -> [alloc, logical, max_nlink, total_occ_in_candidates, set_of_item_indices, sample_path]
    global_map: Dict[Tuple[int, int], List[Any]] = {}
    for idx, it in enumerate(items):
        inos: Dict[Tuple[int, int], Tuple[int, int, int, int, str]] = it.get("inodes") or {}
        p_base = str(it.get("path", ""))
        for key, (a_b, l_b, nlink, occ, sample_rel) in inos.items():
            rec = global_map.get(key)
            if rec is None:
                sample = os.path.join(p_base, sample_rel) if sample_rel and sample_rel != os.path.basename(p_base) else p_base
                global_map[key] = [a_b, l_b, nlink, occ, {idx}, sample]
            else:
                rec[2] = max(rec[2], nlink)
                rec[3] += occ
                rec[4].add(idx)

    dedup_alloc = 0
    dedup_logical = 0
    externally_linked_inodes = 0
    externally_linked_bytes = 0
    external_samples: List[Dict[str, Any]] = []
    group_acc: Dict[Tuple[int, ...], Dict[str, Any]] = {}

    for key, (a_b, l_b, max_nlink, occ_total, member_set, sample) in global_map.items():
        dedup_alloc += a_b
        dedup_logical += l_b
        if max_nlink > occ_total:
            externally_linked_inodes += 1
            externally_linked_bytes += a_b
            if len(external_samples) < 20:
                external_samples.append(
                    {
                        "dev_inode": f"{key[0]}:{key[1]}",
                        "sample_path": sample,
                        "st_nlink": max_nlink,
                        "links_in_candidates": occ_total,
                        "allocated_bytes": a_b,
                    }
                )
        if len(member_set) >= 2:
            gk = tuple(sorted(member_set))
            grp = group_acc.get(gk)
            if grp is None:
                grp = {
                    "paths": [items[i]["path"] for i in gk],
                    "shared_inode_count": 0,
                    "shared_allocated_bytes": 0,
                }
                group_acc[gk] = grp
            grp["shared_inode_count"] += 1
            grp["shared_allocated_bytes"] += a_b

    intra_groups: List[Dict[str, Any]] = []
    for grp in sorted(group_acc.values(), key=lambda g: (-g["shared_allocated_bytes"], g["paths"])):
        intra_groups.append(
            {
                **grp,
                "shared_allocated_human": human_bytes(grp["shared_allocated_bytes"]),
                "hint": "Hardlink shared group: delete all listed entries together to release physical blocks.",
            }
        )

    reclaimable = max(0, dedup_alloc - externally_linked_bytes)
    return {
        "simple_sum_allocated_bytes": simple_sum_alloc,
        "simple_sum_allocated_human": human_bytes(simple_sum_alloc),
        "dedup_allocated_bytes": dedup_alloc,
        "dedup_allocated_human": human_bytes(dedup_alloc),
        "simple_sum_logical_bytes": simple_sum_logical,
        "dedup_logical_bytes": dedup_logical,
        "unique_inode_count": len(global_map),
        "dedup_savings_bytes": max(0, simple_sum_alloc - dedup_alloc),
        "intra_candidate_groups": intra_groups,
        "externally_linked_inode_count": externally_linked_inodes,
        "externally_linked_bytes": externally_linked_bytes,
        "externally_linked_human": human_bytes(externally_linked_bytes),
        "external_hardlink_warnings": external_samples,
        "fully_reclaimable_dedup_bytes": reclaimable,
        "fully_reclaimable_dedup_human": human_bytes(reclaimable),
        "candidate_inode_set": set(global_map.keys()),
    }


def verify_retained_independence(
    independent_dirs: List[str],
    candidate_paths: List[str],
    candidate_inodes: Set[Tuple[int, int]],
) -> Dict[str, Any]:
    """Verify retained dirs have 0 symlinks, nlink=1 on all regular files, and 0 shared (dev, inode) with candidates."""
    if not independent_dirs:
        return {
            "passed": True,
            "skipped": True,
            "checked_dirs": 0,
            "checked_files": 0,
            "total_violations": 0,
            "violations": [],
        }

    cand_norms = [(normpath_abs(p), realpath_str(p)) for p in candidate_paths]
    violations: List[Dict[str, str]] = []
    checked_files = 0
    checked_dirs = 0

    for raw_dir in independent_dirs:
        d_norm = normpath_abs(raw_dir)
        d_real = realpath_str(raw_dir)
        if not os.path.lexists(d_norm):
            violations.append({"path": d_norm, "reason": "missing_retained_dir"})
            continue
        checked_dirs += 1
        try:
            dst = os.lstat(d_norm)
        except OSError as exc:
            violations.append({"path": d_norm, "reason": f"lstat_failed:{exc}"})
            continue
        if stat.S_ISLNK(dst.st_mode):
            violations.append({"path": d_norm, "reason": "root_is_symlink"})
            continue

        for cn, cr in cand_norms:
            if is_subpath(d_norm, cn) or is_subpath(cn, d_norm) or is_subpath(d_real, cr) or is_subpath(cr, d_real):
                violations.append({"path": d_norm, "reason": f"overlaps_candidate:{cn}"})

        if not stat.S_ISDIR(dst.st_mode):
            if stat.S_ISREG(dst.st_mode):
                checked_files += 1
                if dst.st_nlink > 1:
                    violations.append({"path": d_norm, "reason": f"nlink_gt_1({dst.st_nlink})"})
                if (dst.st_dev, dst.st_ino) in candidate_inodes:
                    violations.append({"path": d_norm, "reason": f"shared_inode_with_candidate({dst.st_dev}:{dst.st_ino})"})
            continue

        stack = [d_real]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError as exc:
                            violations.append({"path": entry.path, "reason": f"stat_failed:{exc}"})
                            continue
                        if stat.S_ISLNK(st.st_mode):
                            violations.append({"path": entry.path, "reason": "symlink_found"})
                        elif stat.S_ISDIR(st.st_mode):
                            stack.append(entry.path)
                        elif stat.S_ISREG(st.st_mode):
                            checked_files += 1
                            if st.st_nlink > 1:
                                violations.append({"path": entry.path, "reason": f"nlink_gt_1({st.st_nlink})"})
                            if (st.st_dev, st.st_ino) in candidate_inodes:
                                violations.append(
                                    {"path": entry.path, "reason": f"shared_inode_with_candidate({st.st_dev}:{st.st_ino})"}
                                )
            except OSError as exc:
                violations.append({"path": cur, "reason": f"scandir_failed:{exc}"})

    return {
        "passed": len(violations) == 0,
        "skipped": False,
        "checked_dirs": checked_dirs,
        "checked_files": checked_files,
        "total_violations": len(violations),
        "violations": violations[:50],
    }


def run_six_assertions(
    items: List[Dict[str, Any]],
    protection: ProtectionEngine,
    dedup_info: Dict[str, Any],
    proc_state: Dict[str, Any],
    idle_hours: float,
    independent_dirs: List[str],
    allowed_roots: Optional[List[str]] = None,
    allow_without_proc_check: bool = False,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate all 6 fail-closed machine assertions for purge."""
    cur_ts = int(time.time()) if now_ts is None else now_ts
    idle_secs = max(0.0, float(idle_hours) * 3600.0)
    cand_paths = [str(it["path"]) for it in items]

    # 1_all_exist
    missing = [it["path"] for it in items if not it.get("exists", False)]
    a1 = {
        "passed": len(missing) == 0,
        "checked": len(items),
        "missing_count": len(missing),
        "details": missing[:20],
    }

    # 2_zero_path_overlap (normpath + realpath)
    overlaps: List[str] = []
    norm_entries = [(it["path"], normpath_abs(it["path"]), realpath_str(it["path"])) for it in items]
    for i in range(len(norm_entries)):
        p1, n1, r1 = norm_entries[i]
        for j in range(i + 1, len(norm_entries)):
            p2, n2, r2 = norm_entries[j]
            if is_subpath(n1, n2) or is_subpath(n2, n1) or is_subpath(r1, r2) or is_subpath(r2, r1):
                overlaps.append(f"{p1} <-> {p2}")
                if len(overlaps) >= 20:
                    break
        if len(overlaps) >= 20:
            break
    a2 = {
        "passed": len(overlaps) == 0,
        "overlap_count": len(overlaps),
        "details": overlaps,
    }

    # 3_zero_protected_hits (paths + inodes + 2-layer rules + symlink targets + root boundary)
    prot_hits: List[Dict[str, Any]] = []
    allowed_reals = [realpath_str(r) for r in (allowed_roots or []) if r]
    for it in items:
        raw_p = str(it["path"])
        reasons = list(
            protection.check_candidate(
                raw_p,
                tree_inodes=set((it.get("inodes") or {}).keys()),
                tree_rel_paths=it.get("special_rel_paths") or [],
            )
        )
        if it.get("is_symlink"):
            reasons.append("symlink_target_forbidden")
        if allowed_reals:
            t_real = realpath_str(raw_p)
            if not any(is_strict_subpath(t_real, ar) for ar in allowed_reals):
                reasons.append("outside_allowed_roots")
        if reasons:
            prot_hits.append({"path": raw_p, "reasons": sorted(set(reasons))})
    a3 = {
        "passed": len(prot_hits) == 0,
        "hit_count": len(prot_hits),
        "manifest_errors": list(protection.manifest_errors),
        "details": prot_hits[:20],
    }
    if protection.manifest_errors:
        a3["passed"] = False

    # 4_zero_active_handles_and_idle (live lsof + ps + idle window)
    active_issues: List[Dict[str, Any]] = []
    lsof_unavail = proc_state.get("lsof_status") == "unavailable" and not allow_without_proc_check
    if lsof_unavail:
        active_issues.append({"path": "*", "reason": f"lsof_unavailable:{proc_state.get('lsof_error') or 'missing'}"})
    for it in items:
        raw_p = str(it["path"])
        hits = find_active_hits_for_path(raw_p, proc_state)
        max_mt = int(it.get("max_mtime", 0))
        too_recent = bool(idle_secs > 0 and max_mt > 0 and (cur_ts - max_mt) < idle_secs)
        if hits or too_recent:
            active_issues.append(
                {
                    "path": raw_p,
                    "active_hits": hits[:10],
                    "within_idle_window": too_recent,
                    "max_mtime_iso": ts_to_utc_iso(max_mt),
                }
            )
    a4 = {
        "passed": len(active_issues) == 0,
        "lsof_status": proc_state.get("lsof_status"),
        "ps_status": proc_state.get("ps_status"),
        "idle_hours": idle_hours,
        "issue_count": len(active_issues),
        "details": active_issues[:20],
    }

    # 5_retained_independence
    indep_res = verify_retained_independence(
        independent_dirs,
        cand_paths,
        dedup_info.get("candidate_inode_set", set()),
    )
    a5 = {
        "passed": bool(indep_res["passed"]),
        "skipped": bool(indep_res["skipped"]),
        "checked_dirs": indep_res["checked_dirs"],
        "checked_files": indep_res["checked_files"],
        "total_violations": indep_res["total_violations"],
        "details": indep_res["violations"][:20],
    }

    # 6_global_inode_dedup
    fatal_meta = [it["path"] for it in items if it.get("fatal_error")]
    dedup_ok = (
        len(fatal_meta) == 0
        and int(dedup_info["dedup_allocated_bytes"]) <= int(dedup_info["simple_sum_allocated_bytes"])
    )
    a6 = {
        "passed": dedup_ok,
        "simple_sum_allocated_bytes": dedup_info["simple_sum_allocated_bytes"],
        "dedup_allocated_bytes": dedup_info["dedup_allocated_bytes"],
        "fully_reclaimable_dedup_bytes": dedup_info["fully_reclaimable_dedup_bytes"],
        "intra_group_count": len(dedup_info["intra_candidate_groups"]),
        "externally_linked_inode_count": dedup_info["externally_linked_inode_count"],
        "fatal_meta_errors": fatal_meta[:20],
    }

    assertions = {
        "1_all_exist": a1,
        "2_zero_path_overlap": a2,
        "3_zero_protected_hits": a3,
        "4_zero_active_handles_and_idle": a4,
        "5_retained_independence": a5,
        "6_global_inode_dedup": a6,
    }
    return {
        "all_passed": all(v["passed"] for v in assertions.values()),
        "assertions": assertions,
    }


def category_to_tier(category: str) -> str:
    if category in ("oci", "scan_db", "caches", "xcode_derived"):
        return "T1"
    if category in ("build_bin", "stale_tmp"):
        return "T2"
    if category == "retries":
        return "T3"
    return "T4"


def assign_purge_batch(item: Dict[str, Any]) -> Tuple[int, str]:
    """Order deletions: heavy blobs/caches first, massive small-file trees last."""
    cat = str(item.get("category", ""))
    fcount = int(item.get("file_count", 0))
    alloc = int(item.get("allocated_bytes", 0))
    if cat in ("oci", "scan_db", "caches", "xcode_derived") or (fcount < 5000 and alloc >= 50 * 1024 * 1024):
        return (1, "B1_heavy_blobs_caches")
    if cat in ("build_bin", "stale_tmp"):
        return (2, "B2_build_artifacts")
    if cat == "retries":
        return (3, "B3_retry_runs")
    return (4, "B4_many_small_files")


def _chmod_inside_target(path: str, target_real: str, is_dir: bool) -> bool:
    """Only chmod objects strictly inside or equal to target_real; never touch external parent dirs."""
    try:
        if os.path.islink(path):
            return False
        p_real = os.path.realpath(path)
        if not is_subpath(p_real, target_real):
            return False
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return False
        new_mode = st.st_mode | stat.S_IWUSR | (stat.S_IXUSR if is_dir else 0)
        os.chmod(path, new_mode)
        return True
    except OSError:
        return False


def safe_delete_target_no_parent_chmod(
    raw_path: str,
    allowed_roots: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Delete one manifest target without following symlinks and without ever chmod'ing any
    parent directory outside `target_real`.
    """
    if not os.path.isabs(raw_path):
        return {
            "path": raw_path,
            "status": "refused_relative_path",
            "deleted_files": 0,
            "deleted_dirs": 0,
            "errors": ["Target path must be absolute"],
            "parent_chmod_attempted": False,
        }
    if has_parent_traversal(raw_path):
        return {
            "path": raw_path,
            "status": "refused_parent_traversal",
            "deleted_files": 0,
            "deleted_dirs": 0,
            "errors": ["Target path contains '..' segment"],
            "parent_chmod_attempted": False,
        }

    guards = _system_guard_set()
    t_norm = normpath_abs(raw_path)
    if t_norm in guards:
        return {
            "path": raw_path,
            "status": "refused_system_guard",
            "deleted_files": 0,
            "deleted_dirs": 0,
            "errors": ["Target matches protected system/home root"],
            "parent_chmod_attempted": False,
        }

    if not os.path.lexists(t_norm):
        return {
            "path": raw_path,
            "status": "skipped_missing",
            "deleted_files": 0,
            "deleted_dirs": 0,
            "errors": ["Path no longer exists"],
            "parent_chmod_attempted": False,
        }

    try:
        top_st = os.lstat(t_norm)
    except OSError as exc:
        return {
            "path": raw_path,
            "status": "failed_lstat",
            "deleted_files": 0,
            "deleted_dirs": 0,
            "errors": [str(exc)],
            "parent_chmod_attempted": False,
        }

    if stat.S_ISLNK(top_st.st_mode):
        return {
            "path": raw_path,
            "status": "refused_symlink_target",
            "deleted_files": 0,
            "deleted_dirs": 0,
            "errors": ["Refused to delete symlink target"],
            "parent_chmod_attempted": False,
        }

    target_real = os.path.realpath(t_norm)
    if target_real in guards:
        return {
            "path": raw_path,
            "status": "refused_system_guard",
            "deleted_files": 0,
            "deleted_dirs": 0,
            "errors": ["Resolved realpath matches protected system/home root"],
            "parent_chmod_attempted": False,
        }

    if allowed_roots:
        allowed_reals = [realpath_str(r) for r in allowed_roots if r]
        if not any(is_strict_subpath(target_real, ar) for ar in allowed_reals):
            return {
                "path": raw_path,
                "status": "refused_outside_allowed_roots",
                "deleted_files": 0,
                "deleted_dirs": 0,
                "errors": [f"Target realpath {target_real} escapes allowed roots"],
                "parent_chmod_attempted": False,
            }
        # Also ensure the parent directory didn't escape via symlink when using a different raw path
        parent_real = os.path.realpath(os.path.dirname(t_norm))
        if not any(is_subpath(parent_real, ar) for ar in allowed_reals):
            return {
                "path": raw_path,
                "status": "refused_symlink_escape",
                "deleted_files": 0,
                "deleted_dirs": 0,
                "errors": [f"Parent directory {parent_real} escapes allowed roots"],
                "parent_chmod_attempted": False,
            }

    if not stat.S_ISDIR(top_st.st_mode):
        try:
            os.unlink(t_norm)
            return {
                "path": raw_path,
                "status": "deleted",
                "deleted_files": 1,
                "deleted_dirs": 0,
                "errors": [],
                "parent_chmod_attempted": False,
            }
        except PermissionError as exc:
            return {
                "path": raw_path,
                "status": "failed_permission_parent_readonly",
                "deleted_files": 0,
                "deleted_dirs": 0,
                "errors": [f"PermissionError: {exc} (parent chmod forbidden)"],
                "parent_chmod_attempted": False,
            }
        except OSError as exc:
            return {
                "path": raw_path,
                "status": "failed_unlink",
                "deleted_files": 0,
                "deleted_dirs": 0,
                "errors": [str(exc)],
                "parent_chmod_attempted": False,
            }

    # Bottom-up iterative deletion inside target_real; NEVER chmod outside target_real.
    deleted_files = 0
    deleted_dirs = 0
    errors: List[str] = []

    _chmod_inside_target(target_real, target_real, is_dir=True)
    walk_stack: List[Tuple[str, bool]] = [(target_real, False)]

    while walk_stack:
        cur_dir, expanded = walk_stack.pop()
        if not expanded:
            walk_stack.append((cur_dir, True))
            try:
                it_cm = os.scandir(cur_dir)
            except PermissionError:
                _chmod_inside_target(cur_dir, target_real, is_dir=True)
                try:
                    it_cm = os.scandir(cur_dir)
                except OSError as exc:
                    if len(errors) < 30:
                        errors.append(f"scandir {cur_dir}: {exc}")
                    continue
            except OSError as exc:
                if len(errors) < 30:
                    errors.append(f"scandir {cur_dir}: {exc}")
                continue

            with it_cm as it:
                for entry in it:
                    ep = entry.path
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        if len(errors) < 30:
                            errors.append(f"lstat {ep}: {exc}")
                        continue
                    if stat.S_ISLNK(est.st_mode) or not stat.S_ISDIR(est.st_mode):
                        try:
                            os.unlink(ep)
                            deleted_files += 1
                        except PermissionError:
                            _chmod_inside_target(cur_dir, target_real, is_dir=True)
                            if not stat.S_ISLNK(est.st_mode):
                                _chmod_inside_target(ep, target_real, is_dir=False)
                            try:
                                os.unlink(ep)
                                deleted_files += 1
                            except OSError as exc:
                                if len(errors) < 30:
                                    errors.append(f"unlink {ep}: {exc}")
                        except OSError as exc:
                            if len(errors) < 30:
                                errors.append(f"unlink {ep}: {exc}")
                    else:
                        _chmod_inside_target(ep, target_real, is_dir=True)
                        walk_stack.append((ep, False))
        else:
            if cur_dir == target_real:
                continue
            try:
                os.rmdir(cur_dir)
                deleted_dirs += 1
            except PermissionError:
                parent = os.path.dirname(cur_dir)
                _chmod_inside_target(parent, target_real, is_dir=True)
                _chmod_inside_target(cur_dir, target_real, is_dir=True)
                try:
                    os.rmdir(cur_dir)
                    deleted_dirs += 1
                except OSError as exc:
                    if len(errors) < 30:
                        errors.append(f"rmdir {cur_dir}: {exc}")
            except OSError as exc:
                if len(errors) < 30:
                    errors.append(f"rmdir {cur_dir}: {exc}")

    # Finally remove the top-level target directory itself (NO parent chmod!).
    try:
        os.rmdir(target_real)
        deleted_dirs += 1
        return {
            "path": raw_path,
            "status": "deleted" if not errors else "partial_errors",
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
            "errors": errors,
            "parent_chmod_attempted": False,
        }
    except PermissionError as exc:
        errors.append(
            f"PermissionError: parent directory is read-only; contents emptied without modifying parent permissions ({exc})"
        )
        return {
            "path": raw_path,
            "status": "partial_readonly_parent_shell",
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
            "errors": errors,
            "parent_chmod_attempted": False,
        }
    except OSError as exc:
        errors.append(f"rmdir {target_real}: {exc}")
        return {
            "path": raw_path,
            "status": "partial_errors",
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
            "errors": errors,
            "parent_chmod_attempted": False,
        }


def verify_retained_paths(paths: List[str], max_files_per_dir: int = 500) -> Dict[str, Any]:
    """Post-apply positive forward-read verification: existence + open & read first 64 bytes."""
    unique_paths: List[str] = []
    seen: Set[str] = set()
    for p in paths:
        if not p:
            continue
        np = normpath_abs(p)
        if np not in seen:
            seen.add(np)
            unique_paths.append(np)

    if not unique_paths:
        return {
            "total_checked": 0,
            "passed_count": 0,
            "failed_count": 0,
            "passed": True,
            "skipped": True,
            "summary": "0/0 PASS",
            "failures": [],
            "samples": [],
        }

    total_checked = 0
    passed_count = 0
    failed_count = 0
    failures: List[Dict[str, str]] = []
    samples: List[Dict[str, Any]] = []

    def _check_file_head(fp: str) -> None:
        nonlocal total_checked, passed_count, failed_count
        total_checked += 1
        try:
            st = os.lstat(fp)
            if is_dataless_stat(st):
                passed_count += 1
                if len(samples) < 20:
                    samples.append({"path": fp, "status": "PASS_DATALESS_SKIP_READ", "bytes_read": 0})
                return
            with open(fp, "rb") as fh:
                chunk = fh.read(64)
            passed_count += 1
            if len(samples) < 20:
                samples.append(
                    {
                        "path": fp,
                        "status": "PASS",
                        "bytes_read": len(chunk),
                        "head_sha256_16": hashlib.sha256(chunk).hexdigest()[:16],
                    }
                )
        except OSError as exc:
            failed_count += 1
            failures.append({"path": fp, "error": str(exc)})

    for p in unique_paths:
        if not os.path.lexists(p):
            total_checked += 1
            failed_count += 1
            failures.append({"path": p, "error": "missing_retained_path"})
            continue
        try:
            st = os.lstat(p)
        except OSError as exc:
            total_checked += 1
            failed_count += 1
            failures.append({"path": p, "error": str(exc)})
            continue

        if stat.S_ISLNK(st.st_mode):
            total_checked += 1
            try:
                os.readlink(p)
                passed_count += 1
                if len(samples) < 20:
                    samples.append({"path": p, "status": "PASS_SYMLINK_READLINK", "bytes_read": 0})
            except OSError as exc:
                failed_count += 1
                failures.append({"path": p, "error": str(exc)})
            continue

        if not stat.S_ISDIR(st.st_mode):
            _check_file_head(p)
            continue

        files_found: List[str] = []
        try:
            for r_dir, dnames, fnames in os.walk(p, followlinks=False):
                dnames.sort()
                for fn in sorted(fnames):
                    fp = os.path.join(r_dir, fn)
                    try:
                        fst = os.lstat(fp)
                    except OSError as exc:
                        total_checked += 1
                        failed_count += 1
                        failures.append({"path": fp, "error": str(exc)})
                        continue
                    if stat.S_ISREG(fst.st_mode):
                        files_found.append(fp)
                        if len(files_found) >= max_files_per_dir:
                            break
                if len(files_found) >= max_files_per_dir:
                    break
        except OSError as exc:
            total_checked += 1
            failed_count += 1
            failures.append({"path": p, "error": str(exc)})
            continue

        if not files_found:
            total_checked += 1
            try:
                os.listdir(p)
                passed_count += 1
                if len(samples) < 20:
                    samples.append({"path": p, "status": "PASS_EMPTY_DIR", "bytes_read": 0})
            except OSError as exc:
                failed_count += 1
                failures.append({"path": p, "error": str(exc)})
        else:
            for fp in files_found:
                _check_file_head(fp)

    tag = "PASS" if failed_count == 0 else "FAIL"
    return {
        "total_checked": total_checked,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "passed": failed_count == 0,
        "skipped": False,
        "summary": f"{passed_count}/{total_checked} {tag}",
        "failures": failures[:30],
        "samples": samples,
    }


def write_frozen_manifest(path: str, items: List[Dict[str, Any]], meta_comments: Optional[List[str]] = None) -> None:
    out_p = Path(os.path.expanduser(path))
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with _open_maybe_gzip(str(out_p), "wt") as fh:
        for c in meta_comments or []:
            fh.write(f"# {c}\n")
        fh.write("\t".join(MANIFEST_COLUMNS) + "\n")
        for it in items:
            row = [
                str(it.get("tier", "T4")),
                str(it.get("category", "")),
                str(it.get("path", "")),
                str(int(it.get("allocated_bytes", 0))),
                str(int(it.get("logical_bytes", 0))),
                str(int(it.get("file_count", 0))),
                str(it.get("protection_check", "PASS")),
            ]
            fh.write("\t".join(row) + "\n")


def read_frozen_manifest(path: str) -> List[Dict[str, Any]]:
    mp = os.path.expanduser(path)
    if not os.path.isfile(mp):
        raise FileNotFoundError(f"Manifest not found: {mp}")
    items: List[Dict[str, Any]] = []
    header: Optional[List[str]] = None
    with _open_maybe_gzip(mp, "rt") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            cols = line.split("\t")
            if header is None:
                header = [c.strip() for c in cols]
                missing_cols = [c for c in MANIFEST_COLUMNS if c not in header]
                if missing_cols:
                    raise ValueError(f"Manifest missing required columns: {missing_cols}")
                continue
            row = dict(zip(header, cols))
            items.append(
                {
                    "tier": row.get("tier", "T4"),
                    "category": row.get("category", ""),
                    "path": row.get("path", ""),
                    "manifest_allocated_bytes": int(row.get("allocated_bytes", "0") or 0),
                    "manifest_logical_bytes": int(row.get("logical_bytes", "0") or 0),
                    "manifest_file_count": int(row.get("file_count", "0") or 0),
                    "protection_check": row.get("protection_check", ""),
                }
            )
    return items


def parse_categories(raw_list: Optional[List[str]]) -> Set[str]:
    if not raw_list:
        return set(PURGE_CATEGORIES)
    selected: Set[str] = set()
    for entry in raw_list:
        for part in str(entry).split(","):
            tok = part.strip().lower()
            if not tok:
                continue
            if tok == "all":
                return set(PURGE_CATEGORIES)
            if tok not in PURGE_CATEGORIES:
                raise ValueError(
                    f"Unknown category '{tok}'. Valid: all, {', '.join(PURGE_CATEGORIES)}"
                )
            selected.add(tok)
    return selected or set(PURGE_CATEGORIES)


def _find_enclosing_git_root(path: str) -> Optional[str]:
    cur = normpath_abs(path)
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _git_tracks_path(git_root: str, target_path: str) -> bool:
    try:
        rel = os.path.relpath(normpath_abs(target_path), normpath_abs(git_root))
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", git_root, "ls-files", "--", rel],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return True
        return bool(proc.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return True


def _is_tmp_root(root_real: str) -> bool:
    return root_real in ("/tmp", "/private/tmp") or os.path.basename(root_real).lower() in ("tmp", "temp")


def _classify_purge_entry(
    entry_path: str,
    name: str,
    parent_name: str,
    is_dir: bool,
    root_real: str,
    depth: int,
    selected_cats: Set[str],
    check_git_tracked: bool = True,
) -> Optional[str]:
    """Return matched purge category name if entry matches a heavy-artifact rule, else None."""
    low = name.lower()
    plow = parent_name.lower()

    if not is_dir:
        if "oci" in selected_cats and low == "overlay.tar":
            return "oci"
        if "scan_db" in selected_cats and low == "vulnerability.db":
            return "scan_db"
        if "vendor" in selected_cats and low.endswith(".tgz") and plow in ("vendor", "npm-cache", "pkg-cache"):
            return "vendor"
        return None

    # Directory rules
    if "oci" in selected_cats:
        if low == "build-oci":
            return "oci"
        if low == "blobs" and plow == "oci-layout":
            return "oci"

    if "node_modules" in selected_cats and low == "node_modules":
        return "node_modules"

    if "vendor" in selected_cats and low == "vendor":
        if check_git_tracked:
            groot = _find_enclosing_git_root(entry_path)
            if groot and _git_tracks_path(groot, entry_path):
                return None
        return "vendor"

    if "gocache" in selected_cats and low in ("gocache", "go-build"):
        return "gocache"

    if "build_bin" in selected_cats:
        if low == "bin" and plow == "build":
            if check_git_tracked:
                groot = _find_enclosing_git_root(entry_path)
                if groot and _git_tracks_path(groot, entry_path):
                    return None
            return "build_bin"
        if low in (".build", ".venv", "__pycache__"):
            return "build_bin"

    if "retries" in selected_cats and ATTEMPT_DIR_RE.match(name):
        return "retries"

    if "xcode_derived" in selected_cats and plow == "deriveddata":
        return "xcode_derived"

    if "caches" in selected_cats:
        if low == "caches" and depth <= 3:
            # Skip macOS system/Apple caches root wholesale; inspect children unless clearly non-Apple
            if "library" in entry_path.replace("\\", "/").lower() and "com.apple." not in low:
                return None
            return "caches"
        if plow == "caches" and not low.startswith("com.apple."):
            return "caches"

    if "stale_tmp" in selected_cats:
        if (depth == 1 and _is_tmp_root(root_real)) or TMP_DIR_RE.match(name):
            return "stale_tmp"

    return None


def discover_purge_candidates(
    roots: List[str],
    selected_cats: Set[str],
    protection: ProtectionEngine,
    proc_state: Dict[str, Any],
    idle_hours: float,
    max_depth: int = 8,
    now_ts: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Scan roots for heavy non-Git process artifacts without following symlinks.
    Returns `(candidates, blocked_items)`.
    """
    cur_ts = int(time.time()) if now_ts is None else now_ts
    idle_secs = max(0.0, float(idle_hours) * 3600.0)
    candidates: List[Dict[str, Any]] = []
    blocked_items: List[Dict[str, Any]] = []
    seen_real: Set[str] = set()

    for raw_root in roots:
        r_real = realpath_str(raw_root)
        if not os.path.isdir(r_real):
            blocked_items.append({"path": raw_root, "category": "", "reasons": ["root_not_found"]})
            continue
        root_name = os.path.basename(r_real)
        stack: List[Tuple[str, str, int]] = [(r_real, root_name, 0)]

        while stack:
            cur_dir, cur_name, depth = stack.pop()
            if depth >= max_depth:
                continue
            try:
                it_cm = os.scandir(cur_dir)
            except OSError:
                continue
            with it_cm as it:
                entries = sorted(list(it), key=lambda e: e.name)
            for entry in entries:
                ename = entry.name
                if ename == ".git":
                    continue
                try:
                    est = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(est.st_mode):
                    continue
                is_dir = stat.S_ISDIR(est.st_mode)
                if not is_dir and not stat.S_ISREG(est.st_mode):
                    continue

                ep = entry.path
                ep_real = os.path.realpath(ep)
                if ep_real in seen_real:
                    continue

                cat = _classify_purge_entry(
                    ep,
                    ename,
                    cur_name,
                    is_dir=is_dir,
                    root_real=r_real,
                    depth=depth + 1,
                    selected_cats=selected_cats,
                )

                if cat is None:
                    # Descend into containers (including DerivedData, Library/Caches, oci-layout, build)
                    if is_dir:
                        # Avoid descending into whole protected DONE / com.apple.* subtrees
                        if ename in protection.layer1_exact_segments or any(
                            ename.startswith(pref) for pref in protection.layer1_segment_prefixes
                        ):
                            blocked_items.append(
                                {"path": ep, "category": "subtree_skipped", "reasons": [f"layer1_segment({ename})"]}
                            )
                            continue
                        stack.append((ep, ename, depth + 1))
                    continue

                seen_real.add(ep_real)
                meta = scan_tree_metadata(
                    ep,
                    special_rel_predicate=protection.is_special_rel_path,
                    collect_inodes=True,
                )
                prot_reasons = protection.check_candidate(
                    ep,
                    tree_inodes=set(meta["inodes"].keys()),
                    tree_rel_paths=meta["special_rel_paths"],
                )
                if prot_reasons:
                    blocked_items.append({"path": ep, "category": cat, "reasons": prot_reasons})
                    continue

                # stale_tmp rule explicitly requires idle and 0 active handles
                if cat == "stale_tmp":
                    active_hits = find_active_hits_for_path(ep, proc_state)
                    max_mt = int(meta["max_mtime"])
                    too_recent = bool(idle_secs > 0 and max_mt > 0 and (cur_ts - max_mt) < idle_secs)
                    if active_hits or too_recent:
                        why = []
                        if active_hits:
                            why.append("active_handle")
                        if too_recent:
                            why.append("within_idle_window")
                        blocked_items.append({"path": ep, "category": cat, "reasons": why})
                        continue

                candidates.append(
                    {
                        "tier": category_to_tier(cat),
                        "category": cat,
                        "path": ep,
                        "protection_check": "PASS",
                        **meta,
                    }
                )

    candidates.sort(key=lambda c: (c["tier"], -int(c["allocated_bytes"]), c["path"]))
    return candidates, blocked_items


def _summarize_tiers(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    summary: Dict[str, Dict[str, Any]] = {}
    for it in items:
        tier = str(it.get("tier", "T4"))
        blk = summary.setdefault(
            tier,
            {"count": 0, "allocated_bytes": 0, "logical_bytes": 0, "file_count": 0},
        )
        blk["count"] += 1
        blk["allocated_bytes"] += int(it.get("allocated_bytes", 0))
        blk["logical_bytes"] += int(it.get("logical_bytes", 0))
        blk["file_count"] += int(it.get("file_count", 0))
    for blk in summary.values():
        blk["allocated_human"] = human_bytes(blk["allocated_bytes"])
        blk["logical_human"] = human_bytes(blk["logical_bytes"])
    return dict(sorted(summary.items()))


def _strip_private_fields(item: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in item.items() if k not in ("inodes", "special_rel_paths")}
    out["allocated_human"] = human_bytes(int(out.get("allocated_bytes", 0)))
    out["logical_human"] = human_bytes(int(out.get("logical_bytes", 0)))
    out["max_mtime_iso"] = ts_to_utc_iso(int(out.get("max_mtime", 0)))
    return out


def _strip_dedup_private(dedup: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in dedup.items() if k != "candidate_inode_set"}


def audit_disk(
    roots: List[str],
    depth: int = 2,
    top_n: int = 30,
    idle_hours: float = 24.0,
    no_proc_check: bool = False,
) -> Dict[str, Any]:
    """Read-only concentration audit across one or more roots."""
    now_ts = int(time.time())
    idle_secs = max(0.0, float(idle_hours) * 3600.0)
    norm_roots = [normpath_abs(r) for r in (roots or [os.getcwd()])]
    existing_roots = [r for r in norm_roots if os.path.isdir(r)]

    if no_proc_check:
        proc_state: Dict[str, Any] = {
            "lsof_status": "skipped",
            "ps_status": "skipped",
            "open_paths": {},
            "proc_args": [],
        }
    else:
        proc_state = collect_active_process_state(target_prefixes=existing_roots, ignore_self=True)

    root_reports: List[Dict[str, Any]] = []
    all_entries: List[Dict[str, Any]] = []
    df_baselines: List[Dict[str, Any]] = []
    seen_mounts: Set[str] = set()
    errors: List[str] = []

    for root in norm_roots:
        if not os.path.isdir(root):
            errors.append(f"Root directory does not exist: {root}")
            continue
        r_real = realpath_str(root)
        df_snap = collect_df_snapshot(r_real)
        mount_key = str(df_snap.get("mounted_on") or r_real)
        if mount_key not in seen_mounts:
            seen_mounts.add(mount_key)
            df_baselines.append(df_snap)

        buckets: Dict[str, Dict[str, Any]] = {}
        root_seen_inodes: Set[Tuple[int, int]] = set()
        root_alloc_dedup = 0
        root_raw_alloc = 0
        root_logical_dedup = 0
        root_files = 0
        root_symlinks = 0
        root_hardlinks = 0
        root_dataless = 0
        root_ext_alloc: Dict[str, int] = {}

        def _get_bucket(b_path: str, b_depth: int) -> Dict[str, Any]:
            blk = buckets.get(b_path)
            if blk is None:
                blk = {
                    "root": r_real,
                    "path": b_path,
                    "depth": b_depth,
                    "allocated_bytes": 0,
                    "raw_allocated_bytes": 0,
                    "logical_bytes": 0,
                    "file_count": 0,
                    "symlink_count": 0,
                    "hardlink_count": 0,
                    "dataless_count": 0,
                    "max_mtime": 0,
                    "seen_inodes": set(),
                    "ext_alloc": {},
                }
                buckets[b_path] = blk
            return blk

        def _add_file_to_bucket(
            blk: Dict[str, Any],
            ino_key: Tuple[int, int],
            alloc_b: int,
            logi_b: int,
            nlink: int,
            dl: bool,
            mtime: int,
            ext: str,
        ) -> None:
            blk["file_count"] += 1
            blk["raw_allocated_bytes"] += alloc_b
            if dl:
                blk["dataless_count"] += 1
            if nlink > 1:
                blk["hardlink_count"] += 1
            if mtime > blk["max_mtime"]:
                blk["max_mtime"] = mtime
            if ino_key not in blk["seen_inodes"]:
                blk["seen_inodes"].add(ino_key)
                blk["allocated_bytes"] += alloc_b
                blk["logical_bytes"] += logi_b
                blk["ext_alloc"][ext] = blk["ext_alloc"].get(ext, 0) + alloc_b

        stack: List[Tuple[str, Tuple[str, ...]]] = [(r_real, ())]
        while stack:
            cur_dir, rel_parts = stack.pop()
            try:
                it_cm = os.scandir(cur_dir)
            except OSError as exc:
                if len(errors) < 30:
                    errors.append(f"scandir {cur_dir}: {exc}")
                continue

            with it_cm as it:
                for entry in it:
                    ep = entry.path
                    cur_parts = rel_parts + (entry.name,)
                    max_b_depth = min(len(cur_parts), max(1, depth))
                    target_bucket_keys = [
                        (os.path.join(r_real, *cur_parts[:d]), d) for d in range(1, max_b_depth + 1)
                    ]
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    mt = int(st.st_mtime)
                    if stat.S_ISLNK(st.st_mode):
                        root_symlinks += 1
                        dl = is_dataless_stat(st)
                        if dl:
                            root_dataless += 1
                        for bp, bd in target_bucket_keys:
                            b = _get_bucket(bp, bd)
                            b["symlink_count"] += 1
                            if dl:
                                b["dataless_count"] += 1
                            if mt > b["max_mtime"]:
                                b["max_mtime"] = mt
                        continue

                    if stat.S_ISDIR(st.st_mode):
                        for bp, bd in target_bucket_keys:
                            b = _get_bucket(bp, bd)
                            if mt > b["max_mtime"]:
                                b["max_mtime"] = mt
                        stack.append((ep, cur_parts))
                        continue

                    if stat.S_ISREG(st.st_mode):
                        dl = is_dataless_stat(st)
                        alloc_b = stat_allocated_bytes(st)
                        logi_b = max(0, int(st.st_size))
                        nlink = int(st.st_nlink)
                        ino_key = (st.st_dev, st.st_ino)
                        ext = Path(entry.name).suffix.lower() or "<noext>"

                        root_files += 1
                        root_raw_alloc += alloc_b
                        if dl:
                            root_dataless += 1
                        if nlink > 1:
                            root_hardlinks += 1
                        if ino_key not in root_seen_inodes:
                            root_seen_inodes.add(ino_key)
                            root_alloc_dedup += alloc_b
                            root_logical_dedup += logi_b
                            root_ext_alloc[ext] = root_ext_alloc.get(ext, 0) + alloc_b

                        for bp, bd in target_bucket_keys:
                            b = _get_bucket(bp, bd)
                            _add_file_to_bucket(b, ino_key, alloc_b, logi_b, nlink, dl, mt, ext)

        # Finalize bucket rows
        root_l1_rows: List[Dict[str, Any]] = []
        root_rows: List[Dict[str, Any]] = []
        for blk in buckets.values():
            top_exts = [
                {"ext": ext, "allocated_bytes": ab, "allocated_human": human_bytes(ab)}
                for ext, ab in sorted(blk["ext_alloc"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]
            ]
            active_procs = [] if no_proc_check else find_active_hits_for_path(blk["path"], proc_state)
            within_idle = bool(idle_secs > 0 and blk["max_mtime"] > 0 and (now_ts - blk["max_mtime"]) < idle_secs)
            if no_proc_check:
                act_status = "recent_mtime" if within_idle else "idle_proc_unchecked"
            elif active_procs:
                act_status = "active_proc"
            elif within_idle:
                act_status = "recent_mtime"
            else:
                act_status = "idle"

            row = {
                "root": blk["root"],
                "path": blk["path"],
                "depth": blk["depth"],
                "allocated_bytes": blk["allocated_bytes"],
                "allocated_human": human_bytes(blk["allocated_bytes"]),
                "raw_allocated_bytes": blk["raw_allocated_bytes"],
                "logical_bytes": blk["logical_bytes"],
                "logical_human": human_bytes(blk["logical_bytes"]),
                "file_count": blk["file_count"],
                "hardlink_count": blk["hardlink_count"],
                "symlink_count": blk["symlink_count"],
                "dataless_count": blk["dataless_count"],
                "max_mtime": blk["max_mtime"],
                "max_mtime_iso": ts_to_utc_iso(blk["max_mtime"]),
                "top_extensions": top_exts,
                "active_procs": active_procs[:10],
                "within_idle_window": within_idle,
                "activity_status": act_status,
            }
            root_rows.append(row)
            if row["depth"] == 1:
                root_l1_rows.append(row)

        root_l1_rows.sort(key=lambda r: (-r["allocated_bytes"], r["path"]))
        root_rows.sort(key=lambda r: (-r["allocated_bytes"], r["depth"], r["path"]))
        all_entries.extend(root_rows)

        l1_sum = sum(r["allocated_bytes"] for r in root_l1_rows)
        denom = float(l1_sum) if l1_sum > 0 else 1.0
        top5_pct = round(sum(r["allocated_bytes"] for r in root_l1_rows[:5]) * 100.0 / denom, 1) if l1_sum > 0 else 0.0
        top10_pct = round(sum(r["allocated_bytes"] for r in root_l1_rows[:10]) * 100.0 / denom, 1) if l1_sum > 0 else 0.0

        root_reports.append(
            {
                "root": r_real,
                "allocated_bytes": root_alloc_dedup,
                "allocated_human": human_bytes(root_alloc_dedup),
                "raw_allocated_bytes": root_raw_alloc,
                "logical_bytes": root_logical_dedup,
                "logical_human": human_bytes(root_logical_dedup),
                "file_count": root_files,
                "hardlink_count": root_hardlinks,
                "symlink_count": root_symlinks,
                "dataless_count": root_dataless,
                "top5_share_pct": top5_pct,
                "top10_share_pct": top10_pct,
                "top_extensions": [
                    {"ext": ext, "allocated_bytes": ab, "allocated_human": human_bytes(ab)}
                    for ext, ab in sorted(root_ext_alloc.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
                ],
                "l1_count": len(root_l1_rows),
            }
        )

    all_entries.sort(key=lambda r: (-r["allocated_bytes"], r["depth"], r["path"]))
    top_entries = all_entries if top_n <= 0 else all_entries[:top_n]
    local_snaps = list_apfs_local_snapshots("/")

    return {
        "command": "audit-disk",
        "scanned_at": now_utc_iso(),
        "roots": norm_roots,
        "depth": depth,
        "top": top_n,
        "idle_hours": idle_hours,
        "active_proc_check": {
            "lsof_status": proc_state.get("lsof_status"),
            "ps_status": proc_state.get("ps_status"),
        },
        "root_summaries": root_reports,
        "entries": top_entries,
        "all_entry_count": len(all_entries),
        "df_baseline": df_baselines,
        "local_snapshots": local_snaps,
        "errors": errors,
    }


def write_audit_tsv(path: str, entries: List[Dict[str, Any]]) -> None:
    out_p = Path(os.path.expanduser(path))
    out_p.parent.mkdir(parents=True, exist_ok=True)
    cols = [
        "depth",
        "allocated_bytes",
        "logical_bytes",
        "file_count",
        "hardlink_count",
        "symlink_count",
        "dataless_count",
        "max_mtime_iso",
        "activity_status",
        "top_extensions",
        "path",
    ]
    with _open_maybe_gzip(str(out_p), "wt") as fh:
        fh.write("\t".join(cols) + "\n")
        for r in entries:
            ext_str = ",".join(f"{e['ext']}:{e['allocated_bytes']}" for e in (r.get("top_extensions") or []))
            fh.write(
                "\t".join(
                    [
                        str(r.get("depth", 1)),
                        str(r.get("allocated_bytes", 0)),
                        str(r.get("logical_bytes", 0)),
                        str(r.get("file_count", 0)),
                        str(r.get("hardlink_count", 0)),
                        str(r.get("symlink_count", 0)),
                        str(r.get("dataless_count", 0)),
                        str(r.get("max_mtime_iso", "")),
                        str(r.get("activity_status", "")),
                        ext_str,
                        str(r.get("path", "")),
                    ]
                )
                + "\n"
            )


def execute_purge_manifest(
    manifest_items: List[Dict[str, Any]],
    protection: ProtectionEngine,
    idle_hours: float = 24.0,
    independent_dirs: Optional[List[str]] = None,
    retained_paths: Optional[List[str]] = None,
    allowed_roots: Optional[List[str]] = None,
    apply: bool = False,
    allow_without_proc_check: bool = False,
    report_out: Optional[str] = None,
    state_dir: Optional[Path] = None,
    before_batch_hook: Optional[Callable[[str, List[Dict[str, Any]]], None]] = None,
    now_ts: Optional[int] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Verify frozen manifest against 6 fail-closed assertions and optionally execute batched deletion."""
    receipt_id = f"purge-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    indep_list = list(independent_dirs or [])
    ret_list = list(retained_paths or [])

    hydrated: List[Dict[str, Any]] = []
    for mi in manifest_items:
        raw_p = str(mi.get("path", ""))
        meta = scan_tree_metadata(
            raw_p,
            special_rel_predicate=protection.is_special_rel_path,
            collect_inodes=True,
        )
        hydrated.append(
            {
                "tier": str(mi.get("tier") or category_to_tier(str(mi.get("category", "")))),
                "category": str(mi.get("category", "")),
                "path": raw_p,
                "protection_check": str(mi.get("protection_check", "")),
                "manifest_allocated_bytes": int(mi.get("manifest_allocated_bytes", 0)),
                **meta,
            }
        )

    dedup_info = analyze_global_dedup_and_hardlinks(hydrated)
    proc_state = collect_active_process_state(
        target_prefixes=[it["path"] for it in hydrated] + list(allowed_roots or []),
        ignore_self=True,
    )
    assertion_report = run_six_assertions(
        hydrated,
        protection=protection,
        dedup_info=dedup_info,
        proc_state=proc_state,
        idle_hours=idle_hours,
        independent_dirs=indep_list,
        allowed_roots=allowed_roots,
        allow_without_proc_check=allow_without_proc_check,
        now_ts=now_ts,
    )

    batches_map: Dict[Tuple[int, str], List[Dict[str, Any]]] = {}
    for it in hydrated:
        bk = assign_purge_batch(it)
        batches_map.setdefault(bk, []).append(it)
    ordered_batches: List[Tuple[str, List[Dict[str, Any]]]] = []
    for bk in sorted(batches_map.keys()):
        b_items = sorted(batches_map[bk], key=lambda x: (-int(x.get("allocated_bytes", 0)), x["path"]))
        ordered_batches.append((bk[1], b_items))

    probe_path = allowed_roots[0] if allowed_roots else (hydrated[0]["path"] if hydrated else "/")
    df_before = collect_df_snapshot(probe_path)
    snaps_before = list_apfs_local_snapshots("/")

    payload: Dict[str, Any] = {
        "receipt_id": receipt_id,
        "command": "purge",
        "mode": "apply" if apply else "dry_run_manifest",
        "timestamp": now_utc_iso(),
        "apply": False,
        "item_count": len(hydrated),
        "tier_summary": _summarize_tiers(hydrated),
        "dedup": _strip_dedup_private(dedup_info),
        "assertions": assertion_report,
        "df_before": df_before,
        "snapshots_before": snaps_before,
        "planned_batches": [
            {"batch": bname, "count": len(bitems), "paths": [x["path"] for x in bitems]}
            for bname, bitems in ordered_batches
        ],
        "batch_results": [],
        "executed": [],
        "skipped": [],
        "errors": [],
        "post_verify": None,
        "volume_reclaim": None,
        "report_path": None,
    }

    if not apply:
        if report_out:
            rp = Path(os.path.expanduser(report_out))
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            payload["report_path"] = str(rp)
        return 0, payload

    # Fail-Closed gate: ALL 6 assertions must pass before ANY deletion.
    if not assertion_report["all_passed"]:
        failed_names = [k for k, v in assertion_report["assertions"].items() if not v["passed"]]
        payload["errors"].append(f"Fail-Closed: assertions failed ({', '.join(failed_names)}). Zero files deleted.")
        if report_out:
            rp = Path(os.path.expanduser(report_out))
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            payload["report_path"] = str(rp)
        return 2, payload

    payload["apply"] = True
    idle_secs = max(0.0, float(idle_hours) * 3600.0)
    reclaimed_est_dedup = int(dedup_info["fully_reclaimable_dedup_bytes"])
    deleted_items = 0
    total_deleted_files = 0
    total_deleted_dirs = 0

    for bname, bitems in ordered_batches:
        if before_batch_hook is not None:
            before_batch_hook(bname, bitems)

        # Fresh live lsof + ps + mtime recheck before every batch
        if allow_without_proc_check:
            live_proc = {"lsof_status": "skipped", "ps_status": "skipped", "open_paths": {}, "proc_args": []}
        else:
            live_proc = collect_active_process_state(
                target_prefixes=[x["path"] for x in bitems] + list(allowed_roots or []),
                ignore_self=True,
            )

        recheck_now = int(time.time()) if now_ts is None else now_ts
        batch_deleted = 0
        batch_skipped = 0
        batch_errors = 0

        for it in bitems:
            raw_p = str(it["path"])
            if not allow_without_proc_check and live_proc.get("lsof_status") == "unavailable":
                msg = f"lsof unavailable before batch {bname}; skipped {raw_p}"
                payload["skipped"].append({"batch": bname, "path": raw_p, "status": "skipped_lsof_unavailable", "reasons": [msg]})
                payload["errors"].append(msg)
                batch_skipped += 1
                continue

            active_hits = find_active_hits_for_path(raw_p, live_proc)
            if active_hits:
                payload["skipped"].append(
                    {"batch": bname, "path": raw_p, "status": "skipped_newly_active", "reasons": active_hits[:10]}
                )
                batch_skipped += 1
                continue

            if idle_secs > 0 and os.path.lexists(raw_p):
                cur_meta = scan_tree_metadata(raw_p, collect_inodes=False)
                cur_mt = int(cur_meta.get("max_mtime", 0))
                if cur_mt > 0 and (recheck_now - cur_mt) < idle_secs:
                    payload["skipped"].append(
                        {
                            "batch": bname,
                            "path": raw_p,
                            "status": "skipped_recently_modified",
                            "reasons": [f"max_mtime={ts_to_utc_iso(cur_mt)}"],
                        }
                    )
                    batch_skipped += 1
                    continue

            res = safe_delete_target_no_parent_chmod(raw_p, allowed_roots=allowed_roots)
            rec = {
                "batch": bname,
                "tier": it["tier"],
                "category": it["category"],
                "allocated_bytes": int(it.get("allocated_bytes", 0)),
                **res,
            }
            payload["executed"].append(rec)
            total_deleted_files += int(res.get("deleted_files", 0))
            total_deleted_dirs += int(res.get("deleted_dirs", 0))
            if res["status"] == "deleted":
                batch_deleted += 1
                deleted_items += 1
            else:
                batch_errors += 1
                for e in res.get("errors", []):
                    payload["errors"].append(f"{raw_p}: {e}")

        df_batch = collect_df_snapshot(probe_path)
        payload["batch_results"].append(
            {
                "batch": bname,
                "count": len(bitems),
                "deleted": batch_deleted,
                "skipped": batch_skipped,
                "errors": batch_errors,
                "df_after_batch": df_batch,
            }
        )

    df_after = collect_df_snapshot(probe_path)
    snaps_after = list_apfs_local_snapshots("/")
    payload["df_after"] = df_after
    payload["snapshots_after"] = snaps_after

    avail_delta = int(df_after.get("avail_bytes", 0)) - int(df_before.get("avail_bytes", 0))
    inode_freed: Optional[int] = None
    if df_before.get("iused") is not None and df_after.get("iused") is not None:
        inode_freed = int(df_before["iused"]) - int(df_after["iused"])
    realization_pct: Optional[float] = None
    if reclaimed_est_dedup > 0:
        realization_pct = round((avail_delta / float(reclaimed_est_dedup)) * 100.0, 2)

    payload["volume_reclaim"] = {
        "estimated_dedup_bytes": int(dedup_info["dedup_allocated_bytes"]),
        "estimated_reclaimable_bytes": reclaimed_est_dedup,
        "df_avail_delta_bytes": avail_delta,
        "df_avail_delta_human": human_bytes(avail_delta),
        "inode_freed": inode_freed,
        "realization_pct": realization_pct,
        "deleted_items": deleted_items,
        "deleted_files": total_deleted_files,
        "deleted_dirs": total_deleted_dirs,
    }

    # Post-apply forward-read verification across independent + retained paths
    verify_targets = indep_list + ret_list
    post_verify = verify_retained_paths(verify_targets)
    payload["post_verify"] = post_verify
    if not post_verify["passed"]:
        payload["errors"].append(f"Post-apply verification failed: {post_verify['summary']}")

    if report_out:
        rp = Path(os.path.expanduser(report_out))
    elif state_dir is not None:
        rp = state_dir / "reports" / f"{receipt_id}.json"
    else:
        rp = None

    if rp is not None:
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        payload["report_path"] = str(rp)

    has_fatal_verify = not post_verify["passed"]
    exit_code = 1 if (has_fatal_verify or any(r["status"] not in ("deleted", "partial_readonly_parent_shell") for r in payload["executed"])) else 0
    return exit_code, payload


def format_audit_disk_text(payload: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append(f"=== fbk audit-disk ({payload['scanned_at']}) ===")
    pc = payload.get("active_proc_check") or {}
    lines.append(
        f"Depth: {payload['depth']} | Top: {payload['top']} | Idle window: {payload['idle_hours']}h | lsof={pc.get('lsof_status')} ps={pc.get('ps_status')}"
    )
    for rs in payload.get("root_summaries", []):
        lines.append(
            f"\nRoot: {rs['root']} | Alloc(dedup)={rs['allocated_human']} | Logical={rs['logical_human']} "
            f"| Files={rs['file_count']} | Hardlinks={rs['hardlink_count']} | Symlinks={rs['symlink_count']} | Dataless={rs['dataless_count']} "
            f"| Top5={rs['top5_share_pct']}% Top10={rs['top10_share_pct']}%"
        )
    if payload.get("entries"):
        lines.append(f"\nTop Entries ({len(payload['entries'])} / {payload['all_entry_count']}):")
        for r in payload["entries"]:
            exts = ",".join(f"{e['ext']}({e['allocated_human']})" for e in (r.get("top_extensions") or [])[:3])
            lines.append(
                f"  [L{r['depth']}] {r['allocated_human']:>10} (log={r['logical_human']}, files={r['file_count']}, "
                f"hl={r['hardlink_count']}, sl={r['symlink_count']}, dl={r['dataless_count']}, {r['activity_status']}) "
                f"{r['path']}" + (f"  [{exts}]" if exts else "")
            )
    if payload.get("df_baseline"):
        lines.append("\nVolume Baseline (df -k):")
        for dfb in payload["df_baseline"]:
            inodes = f"iused={dfb['iused']} ifree={dfb['ifree']}" if dfb.get("iused") is not None else "inodes=n/a"
            lines.append(
                f"  {dfb.get('mounted_on')}: avail={dfb.get('avail_human')} ({dfb.get('capacity_pct')}% used) | {inodes}"
            )
    snaps = payload.get("local_snapshots") or {}
    if snaps.get("supported"):
        lines.append(f"\nAPFS Local Snapshots (/): {snaps.get('count', 0)}" + (f" ({', '.join(snaps['snapshots'][:3])})" if snaps.get("snapshots") else ""))
    for e in payload.get("errors", []):
        lines.append(f"  ! {e}")
    return "\n".join(lines)


def format_purge_text(payload: Dict[str, Any]) -> str:
    lines: List[str] = []
    mode_tag = payload.get("mode", "plan").upper()
    lines.append(f"=== fbk purge [{mode_tag}] (items={payload.get('item_count', 0)}) ===")
    if payload.get("tier_summary"):
        parts = [f"{t}: {b['count']} items ({b['allocated_human']}, {b['file_count']} files)" for t, b in payload["tier_summary"].items()]
        lines.append("Tiers: " + " | ".join(parts))

    dedup = payload.get("dedup") or {}
    if dedup:
        lines.append(
            f"Dedup: simple_sum={dedup.get('simple_sum_allocated_human')} | unique_dedup={dedup.get('dedup_allocated_human')} "
            f"| reclaimable_net={dedup.get('fully_reclaimable_dedup_human')} | unique_inodes={dedup.get('unique_inode_count')}"
        )
        groups = dedup.get("intra_candidate_groups") or []
        if groups:
            lines.append(f"Hardlink Shared Groups ({len(groups)} — delete all members together to free blocks):")
            for g in groups[:5]:
                lines.append(f"  - {g['shared_allocated_human']} ({g['shared_inode_count']} inodes): {', '.join(g['paths'][:4])}")
        if dedup.get("externally_linked_inode_count", 0) > 0:
            lines.append(
                f"External Hardlink Warning: {dedup['externally_linked_inode_count']} inode(s) ({dedup['externally_linked_human']}) linked outside candidate set."
            )

    ar = payload.get("assertions") or {}
    if ar:
        status = "ALL PASS" if ar.get("all_passed") else "FAIL-CLOSED"
        lines.append(f"\n6-Point Machine Assertions: {status}")
        for name, detail in (ar.get("assertions") or {}).items():
            tag = "SKIP" if detail.get("skipped") else ("PASS" if detail.get("passed") else "FAIL")
            lines.append(f"  [{tag}] {name}")

    if payload.get("manifest_out"):
        lines.append(f"\nFrozen Manifest: {payload['manifest_out']}")
    if payload.get("blocked_count"):
        lines.append(f"Protected/Blocked items excluded: {payload['blocked_count']}")

    if payload.get("batch_results"):
        lines.append("\nBatch Execution:")
        for br in payload["batch_results"]:
            dfb = br.get("df_after_batch") or {}
            lines.append(
                f"  - {br['batch']}: deleted={br['deleted']} skipped={br['skipped']} errors={br['errors']} | avail={dfb.get('avail_human', 'n/a')}"
            )

    vr = payload.get("volume_reclaim")
    if vr:
        rp = f"{vr['realization_pct']}%" if vr.get("realization_pct") is not None else "n/a"
        lines.append(
            f"\nVolume Reclaim (df -k): avail_delta={vr['df_avail_delta_human']} | inode_freed={vr.get('inode_freed')} | realization={rp}"
        )

    pv = payload.get("post_verify")
    if pv and not pv.get("skipped"):
        lines.append(f"Post-Apply Forward-Read Verify: {pv['summary']}")

    if payload.get("report_path"):
        lines.append(f"Audit Report: {payload['report_path']}")
    for e in payload.get("errors", []):
        lines.append(f"  ERROR: {e}")
    return "\n".join(lines)
