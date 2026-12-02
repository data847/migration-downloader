"""Metrics for `check-report.json`: LOC (every scc column), commits, duplication.

All computed for every repo in a run, whether or not the user gave profiler / repo-metrics output. Definitions follow
lh2-tech/repo-metrics so the numbers can be compared with its output:

  non_authored_loc  total code - code of `scc --no-gen --no-min-gen --exclude-dir vendor,node_modules,dist,build,
                    generated,migrations`
  vendored_loc      total code - code of `scc --exclude-dir <same dirs>` (no gen filter)
  non_merge commits `git log --no-merges` subjects, those containing the word "revert" dropped
  duplication       jscpd when it is on PATH (union of clone line ranges / scanned lines), else the built-in
                    line-window detector below. The method is recorded in the report.

Stdlib only. Nothing here may fail a download: callers catch and record.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

EXCLUDE_DIRS = ["vendor", "node_modules", "dist", "build", "generated", "migrations"]
SCC_TIMEOUT = int(os.environ.get("MD_SCC_TIMEOUT", "600") or 600)
JSCPD_TIMEOUT = int(os.environ.get("MD_JSCPD_TIMEOUT", "1800") or 1800)
MIN_TOKENS, MIN_LINES, FILE_LIMIT = 50, 5, 8000
SCC_KINDS = (("Code", "code"), ("Comment", "comment"), ("Blank", "blank"), ("Lines", "lines"),
             ("Complexity", "complexity"), ("Count", "files"))
REVERT_RE = re.compile(r"\brevert\b", re.IGNORECASE)
BUILTIN_METHOD = ("builtin-line-window: tracked-style source files (known extensions, generated/minified and "
                  f"vendored dirs skipped), comment/blank lines dropped, every window of {MIN_LINES} consecutive "
                  f"normalised lines with at least {MIN_TOKENS} tokens hashed; ratio = repeated windows / windows. "
                  "Not interchangeable with jscpd")
SOURCE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".go", ".rb", ".php", ".cs", ".c", ".h", ".cc", ".cpp",
    ".hpp", ".m", ".mm", ".swift", ".rs", ".scala", ".sh", ".sql", ".vue", ".dart", ".ex", ".exs", ".pl", ".r",
}
SKIP_DIRS = {".git", ".hg", ".svn", ".venv", "venv", "env", ".env", ".tox", ".nox", "__pycache__", ".mypy_cache",
             ".pytest_cache", ".ruff_cache", ".gradle", ".terraform", ".idea", ".vscode", "site-packages", ".cache"}
AUTOGEN = ("*_generated.*", "*.generated.*", "*_pb2.py", "*_pb2_grpc.py", "*.pb.go", "*.min.js", "*.min.css",
           "*.bundle.js", "*.g.dart", "*.designer.cs")


class SccMissing(Exception):
    pass


# ── scc ──────────────────────────────────────────────────────────────────────

def scc_json(tree: Path, args: Sequence[str] = ()) -> List[dict]:
    """`scc --format json` rows (one per language)."""
    exe = shutil.which("scc")
    if not exe:
        raise SccMissing("scc not installed")
    proc = subprocess.run([exe, "--format", "json", *args, str(tree)], capture_output=True, text=True,
                          timeout=SCC_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError("scc failed: " + (proc.stderr or proc.stdout or "")[-300:])
    data = json.loads(proc.stdout or "[]")
    return data if isinstance(data, list) else []


_version: Optional[str] = None


def scc_version() -> Optional[str]:
    global _version
    if _version is None:
        exe = shutil.which("scc")
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30).stdout if exe else ""
        except Exception:
            out = ""
        m = re.search(r"(\d+\.\d+\.\d+)", out)
        _version = m.group(1) if m else ""
    return _version or None


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def summarize_scc(rows: List[dict]) -> Tuple[dict, Dict[str, dict]]:
    """(total with bytes, {language: kinds}); every scc kind summed per language and overall."""
    by_lang: Dict[str, dict] = {}
    total = {k: 0 for _, k in SCC_KINDS}
    total["bytes"] = 0
    for r in rows:
        name = r.get("Name") or r.get("name") or "Unknown"
        cur = by_lang.setdefault(name, {k: 0 for _, k in SCC_KINDS})
        for src, key in SCC_KINDS:
            v = _int(r.get(src, r.get(src.lower())))
            cur[key] += v
            total[key] += v
        total["bytes"] += _int(r.get("Bytes", r.get("bytes")))
    return total, dict(sorted(by_lang.items()))


def _dir_args(dirs: Sequence[str]) -> List[str]:
    return ["--exclude-dir", ",".join(dirs)]


def loc_metrics(tree: Path, scc_fn: Callable[[Path, Sequence[str]], List[dict]] = scc_json) -> dict:
    """{"loc": {...}, "vendored_loc", "non_authored_loc"} for one checked-out tree."""
    total, by_lang = summarize_scc(scc_fn(tree, ()))
    vendor_filtered = summarize_scc(scc_fn(tree, _dir_args(EXCLUDE_DIRS)))[0]["code"]
    authored = summarize_scc(scc_fn(tree, _dir_args(EXCLUDE_DIRS) + ["--no-gen", "--no-min-gen"]))[0]["code"]
    return {"loc": {"scc_version": scc_version(), "total": total, "by_language": by_lang},
            "vendored_loc": max(total["code"] - vendor_filtered, 0),
            "non_authored_loc": max(total["code"] - authored, 0)}


# ── commits ──────────────────────────────────────────────────────────────────

def commit_counts(git: Callable[..., str], rev: str) -> dict:
    """Total / merge / non-merge commits reachable from `rev`. Non-merge drops revert subjects, like repo-metrics."""
    total = int(git("rev-list", "--count", rev).strip() or 0)
    merge = int(git("rev-list", "--merges", "--count", rev).strip() or 0)
    subjects = git("log", rev, "--no-merges", "--pretty=format:%s").splitlines()
    reverts = sum(1 for s in subjects if REVERT_RE.search(s))
    return {"total": total, "non_merge": len(subjects) - reverts, "merge": merge}


# ── duplication ──────────────────────────────────────────────────────────────

def _union_lines(duplicates: List[dict]) -> int:
    per_file: Dict[str, List[Tuple[int, int]]] = {}
    for dup in duplicates:
        for side in ("firstFile", "secondFile"):
            info = dup.get(side) or {}
            if info.get("name") and info.get("start") is not None and info.get("end") is not None:
                lo, hi = sorted((int(info["start"]), int(info["end"])))
                per_file.setdefault(info["name"], []).append((lo, hi))
    counted = 0
    for spans in per_file.values():
        spans.sort()
        lo, hi = spans[0]
        for a, b in spans[1:]:
            if a <= hi + 1:
                hi = max(hi, b)
            else:
                counted += hi - lo + 1
                lo, hi = a, b
        counted += hi - lo + 1
    return counted


def _jscpd(exe: str, tree: Path) -> dict:
    out = Path(tempfile.mkdtemp(prefix=".jscpd-"))
    try:
        ignore = ",".join(f"**/{n}/**" for n in list(dict.fromkeys(EXCLUDE_DIRS + sorted(SKIP_DIRS))))
        subprocess.run([exe, str(tree), "--min-tokens", str(MIN_TOKENS), "--min-lines", str(MIN_LINES),
                        "--reporters", "json", "--output", str(out), "--ignore", ignore],
                       capture_output=True, text=True, timeout=JSCPD_TIMEOUT)
        report = out / "jscpd-report.json"
        if not report.is_file():
            raise RuntimeError("jscpd wrote no report")
        data = json.loads(report.read_text(encoding="utf-8", errors="ignore") or "{}")
        tot = (data.get("statistics") or {}).get("total") or {}
        lines, unique = int(tot.get("lines") or 0), _union_lines(data.get("duplicates") or [])
        if lines and unique:
            ratio, method = min(unique / lines, 1.0), "jscpd: union of clone line ranges / scanned lines"
        else:
            ratio, method = min(float(tot.get("percentage") or 0) / 100.0, 1.0), "jscpd: percentage"
        return {"ratio": round(ratio, 4), "pct": round(ratio * 100, 2), "method": method}
    finally:
        shutil.rmtree(out, ignore_errors=True)


def _is_autogen(name: str) -> bool:
    from fnmatch import fnmatch
    return any(fnmatch(name.lower(), p) for p in AUTOGEN)


def _builtin_dup(tree: Path) -> dict:
    skip = {d.lower() for d in EXCLUDE_DIRS} | SKIP_DIRS
    seen: Counter = Counter()
    windows = files = 0
    for root, dirs, names in os.walk(tree):
        dirs[:] = sorted(d for d in dirs if d.lower() not in skip)
        for name in sorted(names):
            if Path(name).suffix.lower() not in SOURCE_EXTENSIONS or _is_autogen(name):
                continue
            files += 1
            if files > FILE_LIMIT:
                break
            try:
                text = (Path(root) / name).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            code = [s for s in (ln.strip() for ln in text.splitlines())
                    if s and not s.startswith(("//", "#", "*", "/*"))]
            for i in range(len(code) - MIN_LINES + 1):
                block = "\n".join(code[i:i + MIN_LINES])
                if len(re.findall(r"\w+", block)) < MIN_TOKENS:
                    continue
                windows += 1
                seen[block] += 1
    dup = sum(c - 1 for c in seen.values() if c > 1)
    ratio = round(min(dup / windows, 1.0), 4) if windows else 0.0
    return {"ratio": ratio, "pct": round(ratio * 100, 2), "method": BUILTIN_METHOD}


def duplication(tree: Path) -> dict:
    """{"ratio", "pct", "method"} or {"ratio": None, "pct": None, "method": None, "reason": ...}."""
    exe = shutil.which("jscpd")
    if exe:
        try:
            return _jscpd(exe, tree)
        except Exception:
            pass                      # fall through to the built-in detector
    try:
        return _builtin_dup(tree)
    except Exception as exc:
        return {"ratio": None, "pct": None, "method": None,
                "reason": f"duplication not measurable: {type(exc).__name__}: {str(exc)[:160]}"}


# ── PR numbers ───────────────────────────────────────────────────────────────

def pr_number(rec: dict) -> Optional[int]:
    """The PR / MR number: GitHub `number`, GitLab `iid`, Bitbucket `id`, else the trailing /pull/<n> of its url."""
    for k in ("number", "iid", "id"):
        v = rec.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, int) or (isinstance(v, str) and v.strip().isdigit()):
            return int(v)
    for k in ("html_url", "url"):
        m = re.search(r"/(?:pull|pulls|pull-requests|merge_requests|pullrequests)/(\d+)(?:/|$)", str(rec.get(k) or ""))
        if m:
            return int(m.group(1))
    return None
