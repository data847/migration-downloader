"""`check-report.json`: per-repo checks on each archive, against the Codebase Profiler output when one is given.

Written beside `manifest.json` and rewritten (tmp + rename, under a lock) after every repo, so it is useful while the
run is still going. Checks per repo:

  1. valid       the archive opens and holds git data a `git` can read a commit from
                 (GitHub `repositories/<owner>/<repo>.git`, GitLab `project.bundle`, Bitbucket mirror `<repo>.git`)
  2. visibility  public / private / internal, from the archive's repository record, else the run's extras, else the
                 source snapshot for_check took
  3. prs         the PR records in the archive's PR files (never activity or event files), how many are merged, how
                 many carry their metadata, and whether that matches the source's own total
  4. loc         `scc` code lines of the profiler's measured branch, checked out from the archive, vs profiler `loc`
  5. merged_prs  merged PRs in the archive vs profiler `merged_prs` (or `local_merges` when that is blank)

Tolerance for 4 and 5: the profiler value is a floor. Migration >= profiler is OK; migration lower by more than the
tolerance is a mismatch; a profiler value of 0 or blank cannot be compared (null with a reason, never a mismatch).

Nothing here may fail a download: every check catches its own errors and records them in the repo's entry.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import urllib.parse
import zipfile
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import repo_id
import report_metrics
from for_check import OBJECTS as _OBJECTS, github_web_base
from migration_api import MigrationError, safe_name

REPORT_NAME = "check-report.json"
DEFAULT_TOLERANCE = 5.0
PROFILER_SUFFIXES = (".csv", ".xlsx", ".zip")
MAX_PROFILER_BYTES = 64 * 1024 * 1024        # a summary.csv of tens of thousands of repos is a few MB
MAX_ZIP_RATIO = 200                          # compressed -> uncompressed; beyond this it is a zip bomb
MAX_JSON_BYTES = 2 * 1024 * 1024 * 1024      # a PR file larger than this is not parsed (memory)
MIN_FREE_BYTES = 512 * 1024 * 1024           # stop unpacking git data below this much free disk
GIT_TIMEOUT = 3600
SCC_TIMEOUT = int(os.environ.get("MD_SCC_TIMEOUT", "600") or 600)
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar", ".zip")
SAFE_BRANCH = re.compile(r"[^\s~^:?*\[\\\-][^\s~^:?*\[\\]{0,250}")   # never an option, never a revision expression
VISIBILITY_LEVELS = {0: "private", 10: "internal", 20: "public"}

# PR record files only. Activity / event / review / comment files are never counted: Bitbucket's
# raw/pullrequest_activity.json alone holds ~5 entries per PR.
GITHUB_PR_FILE = re.compile(r"^pull_requests_\d+\.json$")
GITLAB_MR_FILE = "tree/project/merge_requests.ndjson"
GITLAB_PROJECT_FILE = "tree/project.json"
REPO_FILE = re.compile(r"^repositories_\d+\.json$")
GH_GIT = re.compile(r"^repositories/([^/]+)/([^/]+)\.git(?:/(.*))?$")
BB_GIT = re.compile(r"^([^/]+)\.git(?:/(.*))?$")


SccMissing = report_metrics.SccMissing


# ── profiler output ──────────────────────────────────────────────────────────

def load_profiler(path) -> List[dict]:
    """Rows of the profiler's summary (csv, xlsx or the run's .zip holding summary.csv). Raises MigrationError."""
    path = Path(path)
    if not path.is_file():
        raise MigrationError(f"profiler file not found: {path.name}")
    suffix = path.suffix.lower()
    if suffix not in PROFILER_SUFFIXES:
        raise MigrationError("the profiler output must be summary.csv, summary.xlsx or the profiler's .zip")
    if path.stat().st_size > MAX_PROFILER_BYTES and suffix != ".zip":
        raise MigrationError("the profiler file is too large")
    try:
        if suffix == ".csv":
            rows = _csv_rows(path.read_bytes())
        elif suffix == ".xlsx":
            rows = _xlsx_rows(path)
        else:
            rows = _csv_rows(_zip_summary(path))
    except MigrationError:
        raise
    except Exception as exc:
        raise MigrationError(f"could not read the profiler file: {type(exc).__name__}: {str(exc)[:200]}") from None
    rows = [r for r in rows if r.get("repo")]
    if not rows:
        raise MigrationError("the profiler file has no repo rows (expected the profiler's summary with a repo column)")
    return rows


def _clean(rows: Iterable[dict]) -> List[dict]:
    out = []
    for r in rows:
        out.append({str(k).strip().lower(): ("" if v is None else str(v).strip()) for k, v in r.items() if k})
    return out


def _csv_rows(raw: bytes) -> List[dict]:
    text = raw.decode("utf-8-sig", "replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = [str(f or "").strip().lower() for f in reader.fieldnames or []]
    if "repo" not in fields:
        raise MigrationError("the profiler file has no 'repo' column; is it the profiler's summary.csv?")
    return _clean(reader)


def _xlsx_rows(path: Path) -> List[dict]:
    try:
        import openpyxl  # optional: Flask is the only hard dependency
    except ImportError:
        raise MigrationError("reading .xlsx needs openpyxl, which is not installed here; "
                             "upload summary.csv or the profiler's .zip instead") from None
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb["summary"] if "summary" in wb.sheetnames else wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        header = [str(h or "").strip().lower() for h in next(it, [])]
        if "repo" not in header:
            raise MigrationError("the workbook's summary sheet has no 'repo' column")
        rows = [dict(zip(header, values)) for values in it]
    finally:
        wb.close()
    return _clean(rows)


def _zip_summary(path: Path) -> bytes:
    """summary.csv from the profiler's run zip, read in memory; nothing is extracted."""
    with zipfile.ZipFile(path) as zf:
        candidates = []
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            parts = name.split("/")
            if info.is_dir() or name.startswith("/") or ".." in parts or parts[-1] != "summary.csv":
                continue
            candidates.append((len(parts), name, info))
        if not candidates:
            raise MigrationError("the zip holds no summary.csv; is it the Codebase Profiler's output?")
        _depth, _name, info = min(candidates, key=lambda c: (c[0], c[1]))
        if info.file_size > MAX_PROFILER_BYTES:
            raise MigrationError("summary.csv in the zip is too large")
        if info.compress_size and info.file_size / max(1, info.compress_size) > MAX_ZIP_RATIO:
            raise MigrationError("summary.csv in the zip is compressed suspiciously well (zip bomb?)")
        with zf.open(info) as fh:
            data = fh.read(MAX_PROFILER_BYTES + 1)
        if len(data) > MAX_PROFILER_BYTES:
            raise MigrationError("summary.csv in the zip is too large")
        return data


def profiler_path(row: dict, provider: str) -> str:
    """The repo's path on the source as the downloader names it: GitLab org/subgroup/repo (the subgroup is the path
    between group and project), else org/repo (Bitbucket's subgroup is the project *name*, not part of the path)."""
    org, sub, repo = row.get("org", ""), row.get("subgroup", ""), row.get("repo", "")
    if provider == "gitlab" and sub:
        return "/".join(p.strip("/") for p in (org, sub, repo) if p)
    return "/".join(p for p in (org, repo) if p)


def targets_from_profiler(rows: List[dict], provider: str, scope: str = "auto", org: str = "") -> List[str]:
    """Every profiler repo as a run target for this provider (GitHub org/repo, GitLab org/subgroup/repo, Bitbucket
    workspace/repo). GitHub org scope takes bare names, and only of that org."""
    out: List[str] = []
    for row in rows:
        if provider == "github" and scope == "org":
            if org and row.get("org", "").lower() != org.lower():
                continue
            target = row.get("repo", "")
        else:
            target = profiler_path(row, provider)
        if target and target.lower() not in {t.lower() for t in out}:
            out.append(target)
    return out


# ── name matching (exact only, never fuzzy) ──────────────────────────────────

def normalise(name: str, ids: Iterable[str] = ()) -> str:
    """lowercase, no URL host, no .git, no archive suffix, no `-<migration/export id>` the downloader appended."""
    n = (name or "").strip().strip("/")
    if n.startswith(("http://", "https://")):
        n = re.sub(r"^https?://[^/]+/", "", n).strip("/")
    low = n.lower()
    for s in ARCHIVE_SUFFIXES:
        if low.endswith(s):
            n = n[: -len(s)]
            break
    for i in ids:
        if i and n.endswith(f"-{i}"):
            n = n[: -len(str(i)) - 1]
            break
    if n.lower().endswith(".git"):
        n = n[:-4]
    return n.lower()


def _bare(n: str) -> str:
    return n.split("/")[-1]


def _owner_repo(n: str) -> str:
    parts = n.split("/")
    return f"{parts[0]}/{parts[-1]}" if len(parts) >= 2 else n


def match_repos(repos: List[str], rows: List[dict], provider: str, key_fn=None,
                pre: Optional[Dict[str, dict]] = None) -> Dict[str, dict]:
    """{repo: {"row": index or None, "by": "path"|"owner/repo"|"name"|"", "reason": ...}}.

    Exact tiers: the full path, then owner/repo (first and last segment), then the bare repo name. A tier matches only
    when its key is unique on *both* sides (one profiler row, one repo of this run); a name shared by two profiler
    rows, or by two repos of the run, is left unmatched and says so. Never fuzzy."""
    key_fn = key_fn or (lambda r: profiler_path(r, provider))
    keys = [normalise(key_fn(r)) for r in rows]
    repos = list(dict.fromkeys(repos))
    tiers = [("path", lambda n: n), ("owner/repo", _owner_repo), ("name", _bare)]
    out: Dict[str, dict] = dict(pre or {})          # `pre`: matches already made on ids (uid / source_key)
    used: set = {m["row"] for m in out.values() if m.get("row") is not None}
    for label, fn in tiers:
        prof: Dict[str, List[int]] = {}
        for i, k in enumerate(keys):
            prof.setdefault(fn(k), []).append(i)
        mine: Dict[str, int] = {}
        for repo in repos:
            key = fn(normalise(repo))
            mine[key] = mine.get(key, 0) + 1
        for repo in repos:
            if out.get(repo, {}).get("row") is not None:
                continue
            key = fn(normalise(repo))
            hits = prof.get(key, [])
            if len(hits) == 1 and mine[key] == 1 and hits[0] not in used:
                out[repo] = {"row": hits[0], "by": label, "reason": ""}
                used.add(hits[0])
            elif hits and repo not in out:
                out[repo] = {"row": None, "by": "", "reason": f"ambiguous {label} '{key}': {len(hits)} profiler "
                                                               f"row(s), {mine[key]} repo(s) of this run"}
    for repo in repos:
        out.setdefault(repo, {"row": None, "by": "", "reason": "no profiler row with this name"})
    return out


def match_inputs(entries: List[dict], extra_names: Iterable[str], rows: List[dict], provider: str,
                 key_fn=None) -> Dict[str, dict]:
    """Match the run's repos to one user input's rows. entries: dicts with `name` and `ids`.
    Order: repo_uid (unique on both sides), source_key (unique on both sides), then the exact name tiers.
    -> {name: {"row": index or None, "by": "uid"|"source_key"|"name"|"", "name_tier": ..., "reason": ...}}"""
    pre: Dict[str, dict] = {}
    used: set = set()
    for field, label in (("repo_uid", "uid"), ("source_key", "source_key")):
        prow: Dict[str, List[int]] = {}
        for i, r in enumerate(rows):
            v = str(r.get(field) or "").strip().lower()
            if v:
                prow.setdefault(v, []).append(i)
        mine: Dict[str, int] = {}
        for e in entries:
            v = str((e.get("ids") or {}).get(field) or "").lower()
            if v:
                mine[v] = mine.get(v, 0) + 1
        for e in entries:
            v = str((e.get("ids") or {}).get(field) or "").lower()
            hits = prow.get(v, []) if v else []
            if e["name"] in pre or not v:
                continue
            if len(hits) == 1 and mine[v] == 1 and hits[0] not in used:
                pre[e["name"]] = {"row": hits[0], "by": label, "name_tier": "", "reason": ""}
                used.add(hits[0])
    names = [e["name"] for e in entries] + [n for n in extra_names if n not in {e["name"] for e in entries}]
    out = match_repos(names, rows, provider, key_fn, pre)
    for name, m in out.items():
        if name not in pre:
            m["name_tier"] = m.get("by", "")
            m["by"] = "name" if m.get("row") is not None else ""
    return out


# ── repo-metrics output (lh2-tech/repo-metrics) ──────────────────────────────

SLIM_HEADERS = {
    "repo": "repo",
    "logical loc (excludes blanks & comments)": "logical_loc",
    "non-authored loc (auto-gen + vendored + deps)": "non_authored_loc",
    "duplication ratio (0.00-1.00)": "duplication_ratio",
    "non-merge commit count": "non_merge_commits",
    "builds & tests": "builds_tests",
}
RM_FIELDS = ("repo", "platform", "host", "repo_uid", "source_key", "logical_loc", "non_authored_loc", "vendored_loc",
             "duplication_ratio", "duplication_pct", "non_merge_commits")
MAX_RM_BYTES = 256 * 1024 * 1024


def load_repo_metrics(path) -> List[dict]:
    """Rows of repo-metrics output: the slim `repo_metrics.csv` (6 headline columns), the detailed
    `repo_metrics_detailed.csv`, or `repo_metrics.jsonl`. Detected by header / content; rows are normalised to
    RM_FIELDS (`repo` is owner/path, ids only in the detailed shapes). Raises MigrationError."""
    path = Path(path)
    if not path.is_file():
        raise MigrationError(f"repo-metrics file not found: {path.name}")
    if path.suffix.lower() not in (".csv", ".jsonl", ".json"):
        raise MigrationError("the repo-metrics output must be repo_metrics.csv, repo_metrics_detailed.csv "
                             "or repo_metrics.jsonl")
    if path.stat().st_size > MAX_RM_BYTES:
        raise MigrationError("the repo-metrics file is too large")
    text = path.read_bytes().decode("utf-8-sig", "replace")
    raw: List[dict] = []
    try:
        if path.suffix.lower() in (".jsonl", ".json"):
            for line in text.splitlines():
                line = line.strip()
                if line:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        raw.append(obj)
        else:
            raw = list(csv.DictReader(io.StringIO(text)))
    except ValueError as exc:
        raise MigrationError(f"could not read the repo-metrics file: {str(exc)[:200]}") from None
    rows = []
    for r in raw:
        low = {str(k or "").strip().lower(): ("" if v is None else str(v).strip()) for k, v in r.items()}
        row = {}
        for k, v in low.items():
            row[SLIM_HEADERS.get(k, k)] = v
        if row.get("repo"):
            rows.append({k: row.get(k, "") for k in RM_FIELDS})
    if not rows:
        raise MigrationError("the repo-metrics file has no repo rows (expected repo_metrics.csv, "
                             "repo_metrics_detailed.csv or repo_metrics.jsonl with a Repo / repo column)")
    if not any(r["logical_loc"] != "" or r["non_merge_commits"] != "" for r in rows):
        raise MigrationError("the file has a repo column but no repo-metrics columns (Logical LOC, Non-Merge Commits)")
    return rows


USER_INPUT_REFUSAL = ("not recognised: attach the Codebase Profiler output (summary.csv, summary.xlsx or its .zip) "
                      "or the repo-metrics output (repo_metrics.csv, repo_metrics_detailed.csv or repo_metrics.jsonl)")


def _sniff_suffix(raw: bytes) -> str:
    """The container format from the bytes (never the name): .xlsx / .zip, .jsonl or .csv."""
    if raw[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                return ".xlsx" if "xl/workbook.xml" in zf.namelist() else ".zip"
        except zipfile.BadZipFile:
            return ".zip"
    head = raw[:4096].decode("utf-8-sig", "replace").lstrip()
    return ".jsonl" if head.startswith("{") else ".csv"


def detect_user_input(raw: bytes, folder, stem: str = "input"):
    """Classify one uploaded user-input file by its content with the existing readers: returns
    (kind, path, rows), kind "repo_metrics" or "profiler"; the file is kept in `folder` as <stem><suffix>.
    repo-metrics is tried first (a detailed repo-metrics CSV also has a `repo` column, so the profiler reader would
    accept it). Raises MigrationError (USER_INPUT_REFUSAL) and leaves no file when it is neither."""
    if not raw:
        raise MigrationError("the file is empty")
    suffix = _sniff_suffix(raw)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}{suffix}"
    path.write_bytes(raw)
    try:
        if suffix in (".csv", ".jsonl"):
            try:
                return "repo_metrics", path, load_repo_metrics(path)
            except MigrationError:
                if suffix == ".jsonl":
                    raise
        return "profiler", path, load_profiler(path)
    except MigrationError:
        path.unlink(missing_ok=True)
        raise MigrationError(USER_INPUT_REFUSAL) from None


def rm_key(row: dict) -> str:
    return row.get("repo", "")


def targets_from_repo_metrics(rows: List[dict], provider: str, scope: str = "auto", org: str = "") -> List[str]:
    """Every repo-metrics repo as a run target for this provider (its `repo` is owner/path; a detailed file's
    `platform` column, when present, must name this provider)."""
    out: List[str] = []
    for row in rows:
        plat = str(row.get("platform") or "").lower()
        if plat and not (plat.startswith(provider) or provider.startswith(plat)):
            continue
        path = normalise(row.get("repo", ""))
        if not path:
            continue
        if provider == "github" and scope == "org":
            if org and path.split("/")[0] != org.lower():
                continue
            path = path.split("/")[-1]
        if path not in {t.lower() for t in out}:
            out.append(path)
    return out


# ── tolerance rule ───────────────────────────────────────────────────────────

def _number(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        f = float(str(value).replace(",", ""))
    except ValueError:
        return None
    return int(f) if f.is_integer() else f


def compare(migration, profiler, tolerance_pct: float) -> dict:
    """{"migration", "input", "diff_pct", "ok", "reason"}. ok None = not comparable (never a mismatch)."""
    m, p = _number(migration), _number(profiler)
    out = {"migration": m, "input": p, "diff_pct": None, "ok": None, "reason": ""}
    if p in (None, 0):
        out["reason"] = "input value is blank or 0: not comparable"
        return out
    if m is None:
        out["reason"] = out["reason"] or "migration value unknown: not comparable"
        return out
    out["diff_pct"] = round((m - p) / p * 100, 2)
    tol = Fraction(str(tolerance_pct))
    # exact arithmetic: lower by *more* than the tolerance is a mismatch; exactly at it is OK
    out["ok"] = not (Fraction(str(m)) * 100 < Fraction(str(p)) * (100 - tol))
    return out


# ── reading an archive ───────────────────────────────────────────────────────

class RepoData:
    """What one pass over an archive found about one repo inside it."""

    def __init__(self, repo: str):
        self.repo = repo
        self.git: Optional[Path] = None          # extracted bare git dir
        self.bundle: Optional[Path] = None       # extracted GitLab project.bundle
        self.meta: dict = {}                     # the repository record
        self.prs: List[dict] = []
        self.pr_files: List[str] = []


def _member_path(dest: Path, rel: str) -> Optional[Path]:
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or rel.startswith("/"):
        return None
    path = dest.joinpath(*parts)
    try:
        path.resolve().relative_to(dest.resolve())
    except ValueError:
        return None
    return path


def _extract(tar: tarfile.TarFile, ti: tarfile.TarInfo, dest: Path, rel: str) -> None:
    """One regular file or directory, written by hand: no links, devices, or paths outside dest."""
    path = _member_path(dest, rel)
    if path is None:
        return
    if ti.isdir():
        path.mkdir(parents=True, exist_ok=True)
        return
    if not ti.isfile():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    src = tar.extractfile(ti)
    if src is None:
        return
    with path.open("wb") as out:
        shutil.copyfileobj(src, out, 1024 * 1024)


SAFE_CONFIG = "[core]\n\trepositoryformatversion = {version}\n\tbare = true\n{extensions}"


def _new_git_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "config").write_text(SAFE_CONFIG.format(version=0, extensions=""))
    return path


def _extract_git(tar: tarfile.TarFile, ti: tarfile.TarInfo, git_dir: Path, rel: str) -> None:
    """A member of an archived git dir. The archive's own `config` and `hooks/` are never used: a config can name
    commands (fsmonitor, filter drivers, ssh) that git would run. Only its object format survives."""
    rel = rel.strip("/")
    if rel == "hooks" or rel.startswith("hooks/"):
        return
    if rel == "config":
        fh = tar.extractfile(ti) if ti.isfile() else None
        text = fh.read(1024 * 1024).decode("utf-8", "replace") if fh else ""
        sha256 = re.search(r"(?im)^\s*objectformat\s*=\s*sha256\s*$", text)
        (git_dir / "config").write_text(SAFE_CONFIG.format(
            version=1 if sha256 else 0, extensions="[extensions]\n\tobjectformat = sha256\n" if sha256 else ""))
        return
    _extract(tar, ti, git_dir, rel)


def _json_member(tar: tarfile.TarFile, ti: tarfile.TarInfo):
    if ti.size > MAX_JSON_BYTES:
        raise MigrationError(f"{ti.name} is too large to parse ({ti.size} bytes)")
    fh = tar.extractfile(ti)
    return json.loads(fh.read().decode("utf-8", "replace")) if fh else None


def _ndjson_member(tar: tarfile.TarFile, ti: tarfile.TarInfo) -> List[dict]:
    fh = tar.extractfile(ti)
    out = []
    for line in (fh or []):
        line = line.strip()
        if line:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _url_repo(url: str) -> str:
    """owner/repo from https://host/owner/repo[/pull/1] (or an API URL .../repos/owner/repo)."""
    path = re.sub(r"^https?://[^/]+/", "", str(url or "")).strip("/")
    path = re.sub(r"^(?:api/v3/)?repos/", "", path)
    parts = path.split("/")
    return f"{parts[0]}/{parts[1]}".lower() if len(parts) >= 2 else ""


def _records(data) -> List[dict]:
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        for key in ("values", "pull_requests", "merge_requests", "items"):
            if isinstance(data.get(key), list):
                return [d for d in data[key] if isinstance(d, dict)]
    return []


def scan_archive(archive: Path, labels: List[str], work: Optional[Path],
                 summary: Optional[dict] = None) -> Tuple[str, Dict[str, RepoData], List[str]]:
    """(kind, {repo label: RepoData}, errors). One streaming pass: reads the repository and PR record files and,
    when `work` is given, unpacks each repo's git data under it. Raises on an archive that does not open."""
    kind = ""
    by_key: Dict[str, RepoData] = {}
    single = RepoData(labels[0] if len(labels) == 1 else "")
    errors: List[str] = []
    gh_prs: List[dict] = []
    gh_repos: List[dict] = []
    written = 0

    def unpacked(size: int) -> None:
        nonlocal written
        written += size
        if written > 256 * 1024 * 1024:
            written = 0
            if shutil.disk_usage(work).free < MIN_FREE_BYTES:
                raise MigrationError("not enough free disk to unpack the git data for checking")

    def gh(key: str) -> RepoData:
        if key not in by_key:
            by_key[key] = RepoData(key)
        return by_key[key]

    with tarfile.open(archive, "r|*") as tar:
        for ti in tar:
            name = re.sub(r"^(\./)+", "", ti.name)
            if summary is not None and ti.isfile():     # archive-level file facts, as for-check records them
                if _OBJECTS.match(name):
                    summary["objects_count"] = summary.get("objects_count", 0) + 1
                    summary["objects_bytes"] = summary.get("objects_bytes", 0) + ti.size
                else:
                    summary["files_count"] = summary.get("files_count", 0) + 1
                    summary["files_bytes"] = summary.get("files_bytes", 0) + ti.size
            m = GH_GIT.match(name)
            if m:
                kind = "github"
                rd = gh(f"{m.group(1)}/{m.group(2)}".lower())
                if work is not None:
                    if rd.git is None:
                        rd.git = _new_git_dir(work / f"gh-{len(by_key)}-{safe_name(m.group(2))}.git")
                    if m.group(3):
                        _extract_git(tar, ti, rd.git, m.group(3))
                        unpacked(ti.size)
                continue
            if name == "project.bundle":
                kind = "gitlab"
                if work is not None and ti.isfile():
                    single.bundle = work / "project.bundle"
                    _extract(tar, ti, work, "project.bundle")
                    unpacked(ti.size)
                continue
            m = BB_GIT.match(name)
            if m:
                kind = kind or "bitbucket"
                if work is not None:
                    if single.git is None:
                        single.git = _new_git_dir(work / f"{safe_name(m.group(1))}.git")
                    if m.group(2):
                        _extract_git(tar, ti, single.git, m.group(2))
                        unpacked(ti.size)
                continue
            if not ti.isfile():
                continue
            try:
                if GITHUB_PR_FILE.match(name):
                    gh_prs += _records(_json_member(tar, ti))
                    single.pr_files.append(name)
                elif REPO_FILE.match(name):
                    gh_repos += _records(_json_member(tar, ti))
                elif name == GITLAB_MR_FILE:
                    kind = "gitlab"
                    single.prs += _ndjson_member(tar, ti)
                    single.pr_files.append(name)
                elif name == GITLAB_PROJECT_FILE:
                    kind = "gitlab"
                    data = _json_member(tar, ti)
                    single.meta = data if isinstance(data, dict) else {}
                elif name == "project.json" and not single.meta:     # legacy GitLab JSON export
                    data = _json_member(tar, ti)
                    if isinstance(data, dict):
                        kind = kind or "gitlab"
                        single.meta = data
                        if isinstance(data.get("merge_requests"), list) and GITLAB_MR_FILE not in single.pr_files:
                            single.prs += _records(data["merge_requests"])
                            single.pr_files.append("project.json#merge_requests")
            except MigrationError as exc:
                errors.append(str(exc))
            except ValueError as exc:
                errors.append(f"{name}: not valid JSON ({str(exc)[:120]})")

    if not kind and gh_repos:
        # no git data at all: tell a GitHub migration (html `url` strings) from a Bitbucket archive (API objects)
        bb = any(isinstance(r.get("links"), dict) or "full_name" in r for r in gh_repos)
        kind = "bitbucket" if bb else "github"
    if kind == "github":
        # repos and PRs carry the repo's URL: split them per repo (one archive may hold several)
        for rec in gh_repos:
            key = _url_repo(rec.get("url") or rec.get("html_url") or "")
            if key:
                gh(key).meta = rec
        for rec in gh_prs:
            ref = rec.get("repository")
            if isinstance(ref, dict):
                ref = ref.get("html_url") or ref.get("url")
            key = _url_repo(ref or "") or _url_repo(rec.get("html_url") or rec.get("url") or "")
            if key:
                gh(key).prs.append(rec)
        for rd in by_key.values():
            rd.pr_files = list(single.pr_files)
        out: Dict[str, RepoData] = {}
        want = {normalise(label): label for label in labels}
        for key, rd in by_key.items():
            label = want.get(key) or (labels[0] if len(labels) == 1 and len(by_key) == 1 else key)
            rd.repo = label
            out[label] = rd
        return kind, out, errors
    # one repo per archive (GitLab export, Bitbucket mirror)
    if not kind and gh_repos:
        kind = "bitbucket"
    if gh_prs:
        single.prs += gh_prs
    if gh_repos and not single.meta:
        single.meta = gh_repos[0]
    single.repo = single.repo or (labels[0] if labels else "")
    return kind, {single.repo: single}, errors


# ── per-repo facts ───────────────────────────────────────────────────────────

def pr_stats(prs: List[dict]) -> dict:
    """PR records -> counts and sorted number sets. Merged = merged_at set, or state merged. With metadata = a record
    that carries its identity (number / iid / id / url) and title, i.e. a real PR record rather than a stub."""
    seen = set()
    total = merged = with_meta = 0
    numbers, merged_numbers, missing = set(), set(), set()
    for rec in prs:
        ident = next((rec.get(k) for k in ("number", "iid", "id", "url", "html_url") if rec.get(k) not in (None, "")),
                     None)
        key = str(ident) if ident is not None else f"#{id(rec)}"
        if key in seen:
            continue
        seen.add(key)
        total += 1
        num = report_metrics.pr_number(rec)
        if num is not None:
            numbers.add(num)
        state = str(rec.get("state") or "").lower()
        metrics = rec.get("metrics") if isinstance(rec.get("metrics"), dict) else {}
        is_merged = bool(rec.get("merged_at") or metrics.get("merged_at") or state == "merged"
                         or rec.get("merged") is True)
        if is_merged:
            merged += 1
            if num is not None:
                merged_numbers.add(num)
        if ident is not None and str(rec.get("title") or "").strip():
            with_meta += 1
        elif num is not None:
            missing.add(num)
    return {"in_archive": total, "merged": merged, "with_metadata": with_meta, "numbers": sorted(numbers),
            "merged_numbers": sorted(merged_numbers), "missing_metadata_numbers": sorted(missing)}


def visibility_of(meta: dict) -> Optional[str]:
    if not isinstance(meta, dict) or not meta:
        return None
    vis = meta.get("visibility")
    if isinstance(vis, str) and vis.strip():
        return vis.strip().lower()
    level = meta.get("visibility_level")
    if level not in (None, ""):
        try:
            return VISIBILITY_LEVELS.get(int(level))
        except (TypeError, ValueError):
            pass
    for key in ("private", "is_private", "isPrivate"):
        if isinstance(meta.get(key), bool):
            return "private" if meta[key] else "public"
    return None


def _git_env() -> dict:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ASKPASS": "", "GIT_LFS_SKIP_SMUDGE": "1"}


# hooks off, no transports, no LFS smudge: the archive is data, never code to run
GIT_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never", "-c", "core.fsmonitor=false",
            "-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false",
            "-c", "core.autocrlf=false"]


def git(git_dir: Path, *args: str, env: Optional[dict] = None, check: bool = True) -> str:
    try:
        proc = subprocess.run(["git", *GIT_SAFE, "--git-dir", str(git_dir), *args], capture_output=True,
                              env={**_git_env(), **(env or {})}, timeout=GIT_TIMEOUT)
    except FileNotFoundError:
        raise MigrationError("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise MigrationError(f"git {args[0]} timed out") from None
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise MigrationError(f"git {args[0]} failed: {err[-1] if err else proc.returncode}")
    return proc.stdout.decode("utf-8", "replace")


def git_from_bundle(bundle: Path, dest: Path) -> Path:
    """A bare repo holding the bundle's refs (unbundle + update-ref: no transport is involved)."""
    subprocess.run(["git", "init", "-q", "--bare", str(dest)], capture_output=True, env=_git_env(), check=True,
                   timeout=120)
    heads = git(dest, "bundle", "unbundle", str(bundle))
    head_sha = ""
    branches = []
    for line in heads.splitlines():
        sha, _, ref = line.strip().partition(" ")
        if ref == "HEAD":
            head_sha = sha
        elif ref.startswith("refs/"):
            git(dest, "update-ref", ref, sha)
            if ref.startswith("refs/heads/"):
                branches.append((ref, sha))
    target = next((ref for ref, sha in branches if sha == head_sha), branches[0][0] if branches else "")
    if target:
        git(dest, "symbolic-ref", "HEAD", target)
    return dest


def resolve_commit(git_dir: Path, branches: List[str]) -> Tuple[str, str, str]:
    """(branch used, commit sha, note). Tries each named branch, then HEAD."""
    note = ""
    for b in [b for b in branches if b]:
        if not SAFE_BRANCH.fullmatch(b):
            note = note or f"branch name '{b[:60]}' ignored (not a plain branch name)"
            continue
        for ref in (f"refs/heads/{b}", b):
            sha = git(git_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).strip()
            if sha:
                return b, sha, note
        note = note or f"branch '{b}' is not in the archive"
    sha = git(git_dir, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False).strip()
    if sha:
        head = git(git_dir, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).strip()
        return head or "HEAD", sha, note
    any_ref = git(git_dir, "for-each-ref", "--count=1", "--format=%(objectname) %(refname:short)",
                  "refs/heads/", check=False).strip()
    if any_ref:
        sha, _, name = any_ref.partition(" ")
        if git(git_dir, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False).strip():
            return name, sha, note or "HEAD does not resolve"
    return "", "", note


def checkout(git_dir: Path, sha: str, dest: Path) -> None:
    """The commit's tree written into dest (read-tree + checkout-index into a private index; no hooks, no smudge)."""
    dest.mkdir(parents=True, exist_ok=True)
    index = {"GIT_INDEX_FILE": str(dest.parent / f"{dest.name}.index")}
    git(git_dir, "read-tree", sha, env=index)
    git(git_dir, "--work-tree", str(dest), "-c", "core.bare=false", "checkout-index", "-a", "-f",
        f"--prefix={dest}/", env=index)


# ── the report ───────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _source_counts(fc_repo: Optional[dict]) -> dict:
    """counts_after, else counts_before, from the for_check snapshot (blank = unknown)."""
    fc_repo = fc_repo or {}
    for tag in ("after", "before"):
        counts = (fc_repo.get(tag) or {}).get("counts") or {}
        if counts:
            return counts
    return {}


SCHEMA_VERSION = 2
PROFILER, REPO_METRICS = "profiler", "repo_metrics"


def source_host(provider: str, api_base: str = "") -> Optional[str]:
    """The canonical web host of the run's source (never from a token): github.com, a GitHub Enterprise host, the
    GitLab host, bitbucket.org."""
    base = (api_base or "").strip()
    if provider == "github":
        base = github_web_base(base or "https://api.github.com")
    elif provider == "bitbucket" and (not base or "api.bitbucket.org" in base):
        return "bitbucket.org"
    elif provider == "gitlab" and not base:
        base = "https://gitlab.com"
    host = urllib.parse.urlparse(base if "://" in base else f"https://{base}").hostname if base else None
    return host.lower() if host else None


def _ref_sets(snap: Optional[dict]) -> Tuple[List[str], List[str], List[int]]:
    """(branches, tags, PR/MR numbers with a head ref) from one for_check snapshot, as sorted sets."""
    branches, tags, heads = set(), set(), set()
    for ref in ((snap or {}).get("refs") or {}):
        if ref.startswith("refs/heads/"):
            branches.add(ref[len("refs/heads/"):])
        elif ref.startswith("refs/tags/"):
            tags.add(ref[len("refs/tags/"):])
        else:
            m = re.match(r"refs/(?:pull|merge-requests)/(\d+)/head$", ref)
            if m:
                heads.add(int(m.group(1)))
    return sorted(branches), sorted(tags), sorted(heads)


def _blank_or_none(v):
    return None if v in ("", None) else v


def _code(e: dict):
    total = e["metrics"]["loc"].get("total")
    return total["code"] if isinstance(total, dict) else None


class CheckReport:
    """The run's check-report.json (schema 2). Thread safe: GitLab exports run concurrently."""

    def __init__(self, run_dir: Path, provider: str, *, rows: Optional[List[dict]] = None, profiler_file: str = "",
                 loc_tolerance: float = DEFAULT_TOLERANCE, pr_tolerance: float = DEFAULT_TOLERANCE,
                 expected: Iterable[str] = (), log: Callable[[str], None] = lambda _m: None,
                 repo_metrics_rows: Optional[List[dict]] = None, api_base: str = "",
                 scc_fn: Callable = None, dup_fn: Callable = None):
        self.run_dir = Path(run_dir)
        self.path = self.run_dir / REPORT_NAME
        self.provider = provider
        self.rows = rows or []
        self.rm_rows = repo_metrics_rows or []
        self.profiler_file = profiler_file          # kept for the run log only: never written to the report
        self.host = source_host(provider, api_base)
        self.loc_tol = float(loc_tolerance)
        self.pr_tol = float(pr_tolerance)
        self.log = log
        self.scc_fn = scc_fn or report_metrics.scc_json
        self.dup_fn = dup_fn or report_metrics.duplication
        self.lock = threading.Lock()
        self._mlock = threading.Lock()
        self.entries: Dict[str, dict] = {}
        self.failed: Dict[str, str] = {}
        self.complete = False
        self.expected = list(dict.fromkeys(expected))
        self._hint_matches = match_repos(self.expected, self.rows, provider) if self.rows else {}

    # previous report (resume): its entries stand until this run re-checks the repo
    def load_previous(self) -> None:
        try:
            old = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        repos = old.get("repos") if isinstance(old, dict) and old.get("schema_version") == SCHEMA_VERSION else None
        for e in (repos or {}).values() if isinstance(repos, dict) else []:
            if isinstance(e, dict) and e.get("name") and isinstance(e.get("metrics"), dict):
                self.entries[e["name"]] = e

    def previous(self, repo: str, archive: str) -> Optional[dict]:
        e = self.entries.get(repo)
        return e if e and e.get("archive") == archive and not e.get("errors") else None

    def _row_hint(self, name: str, ids: dict) -> Optional[dict]:
        """The profiler row this repo most likely is, so its measured branch can be used. The final match (with
        uniqueness across the whole run) is made when the report is written."""
        if not self.rows:
            return None
        for field in ("repo_uid", "source_key"):
            v = str(ids.get(field) or "").lower()
            hits = [r for r in self.rows if v and str(r.get(field) or "").lower() == v]
            if len(hits) == 1:
                return hits[0]
        with self._mlock:
            if name not in self._hint_matches:
                self.expected.append(name)
                self._hint_matches = match_repos(self.expected, self.rows, self.provider)
            idx = (self._hint_matches.get(name) or {}).get("row")
        return self.rows[idx] if idx is not None else None

    # ── recording ──
    def record_failure(self, repos: Iterable[str], error: str) -> None:
        with self.lock:
            for repo in repos:
                self.failed[repo] = error
            self._write()

    def check_archive(self, archive: Path, labels: List[str], fc_info: Optional[dict] = None,
                      work_root: Optional[Path] = None, reuse: bool = False) -> List[dict]:
        """Check every repo in one archive and write the report. Never raises. Returns the entries as the report
        shows them (with the user-input comparisons)."""
        entries: List[dict] = []
        try:
            entries = self._check_archive(Path(archive), labels, fc_info, work_root, reuse)
        except Exception as exc:  # the report is a by-product: it never fails the download
            entries = [self._blank(label, Path(archive).name, errors=[f"{type(exc).__name__}: {str(exc)[:300]}"])
                       for label in labels]
            for e in entries:
                e["valid"], e["valid_reason"] = None, "the check itself failed (see errors)"
        with self.lock:
            for e in entries:
                self.failed.pop(e["name"], None)
                self.entries[e["name"]] = e
            try:
                self._write()
            except Exception as exc:
                self.log(f"  warning: could not write {REPORT_NAME} ({type(exc).__name__}: {exc})")
            try:
                views = {v["name"]: v for v in self._analyse()["views"]}
                return [views.get(e["name"], e) for e in entries]
            except Exception:
                return entries

    def _blank(self, name: str, archive: str, errors=None) -> dict:
        ids = repo_id.compute(None, remote=name, host=self.host)
        return {
            "name": name, "archive": archive,
            "ids": {k: ids[k] for k in repo_id.FIELDS},
            "valid": None, "valid_reason": "",
            "visibility": None, "visibility_source": "", "visibility_reason": "",
            "metrics": {
                "loc": {"scc_version": None, "branch": None, "commit": None, "total": None, "by_language": None,
                        "reason": ""},
                "vendored_loc": None, "non_authored_loc": None,
                "commits": {"total": None, "non_merge": None, "merge": None},
                "prs": {"in_archive": None, "merged": None, "with_metadata": None, "numbers": [],
                        "merged_numbers": [], "missing_metadata_numbers": [], "source_total": None,
                        "count_match": None, "files": []},
                "duplication": {"ratio": None, "pct": None, "method": None, "reason": ""},
            },
            "source": {"counts_before": {}, "counts_after": {},
                       "refs": {"branches_before": [], "branches_after": [], "tags_before": [], "tags_after": [],
                                "pr_heads": []},
                       "files_summary": {}, "errors": []},
            "notes": [], "errors": list(errors or []), "checked_at": _now(),
        }

    def _check_archive(self, archive: Path, labels: List[str], fc_info, work_root, reuse) -> List[dict]:
        if reuse:
            prev = [self.previous(label, archive.name) for label in labels]
            if all(prev):
                return [dict(p) for p in prev]
        fc_repos = {normalise(r.get("label", "")): r for r in (fc_info or {}).get("repos", [])}
        work_root = Path(work_root or self.run_dir)
        work_root.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".check-", dir=work_root))
        try:
            files_summary: dict = {}
            try:
                kind, found, scan_errors = scan_archive(archive, labels, work, files_summary)
            except (tarfile.TarError, OSError, EOFError, zipfile.BadZipFile) as exc:
                out = []
                for label in labels:
                    e = self._blank(label, archive.name)
                    e["valid"], e["valid_reason"] = False, f"archive does not open: {type(exc).__name__}: {exc}"
                    self._source(e, fc_repos.get(normalise(label)), fc_info, files_summary)
                    out.append(e)
                return out
            names = list(labels) + [k for k in found if k not in labels]
            out = []
            for label in names:
                rd = found.get(label)
                e = self._blank(label, archive.name, errors=scan_errors)
                fc_repo = fc_repos.get(normalise(label))
                try:
                    self._fill(e, rd, kind, fc_repo, work)
                except Exception as exc:
                    e["errors"].append(f"{type(exc).__name__}: {str(exc)[:300]}")
                self._source(e, fc_repo, fc_info, files_summary)
                out.append(e)
                if rd is not None:          # free the disk as soon as each repo is done
                    for p in (rd.git, rd.bundle):
                        if p is not None:
                            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
            return out
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _source(self, e: dict, fc_repo: Optional[dict], fc_info: Optional[dict], files_summary: dict) -> None:
        """What for_check recorded, as sets: counts, ref names, the archive's file summary, its errors."""
        try:
            src = e["source"]
            fc_repo = fc_repo or {}
            for tag in ("before", "after"):
                snap = fc_repo.get(tag) or {}
                src[f"counts_{tag}"] = {k: _blank_or_none(v) for k, v in sorted((snap.get("counts") or {}).items())}
                b, t, _h = _ref_sets(snap)
                src["refs"][f"branches_{tag}"], src["refs"][f"tags_{tag}"] = b, t
                src["errors"] += [f"{tag}: {m}" for m in snap.get("errors", [])]
            heads = _ref_sets(fc_repo.get("after") or {})[2] or _ref_sets(fc_repo.get("before") or {})[2]
            src["refs"]["pr_heads"] = heads
            src["errors"] += list((fc_info or {}).get("errors", []))
            src["files_summary"] = dict(files_summary)
        except Exception as exc:
            e["errors"].append(f"source section: {type(exc).__name__}: {str(exc)[:200]}")

    def _fill(self, e: dict, rd: Optional[RepoData], kind: str, fc_repo: Optional[dict], work: Path) -> None:
        source = _source_counts(fc_repo)
        m = e["metrics"]
        # 2. visibility
        vis = visibility_of(rd.meta) if rd else None
        if vis:
            e["visibility"], e["visibility_source"] = vis, "archive"
        elif source.get("visibility"):
            e["visibility"], e["visibility_source"] = str(source["visibility"]).lower(), "source snapshot"
        else:
            e["visibility_reason"] = "no repository record in the archive and no source snapshot"
        # 3. PRs
        if rd is not None:
            m["prs"].update(pr_stats(rd.prs), files=list(rd.pr_files))
            if not rd.pr_files:
                e["notes"].append("no PR record file in the archive: 0 PRs counted")
        total = _number(source.get("prs"))
        m["prs"]["source_total"] = total
        if total is not None and m["prs"]["in_archive"] is not None:
            m["prs"]["count_match"] = m["prs"]["in_archive"] == total
            if not m["prs"]["count_match"]:
                e["notes"].append(f"archive has {m['prs']['in_archive']} PR record(s), the source reported {total}")
        # 1. valid
        git_dir = None
        if rd is None:
            e["valid"], e["valid_reason"] = False, f"repo not found in the archive ({kind or 'unknown layout'})"
        elif rd.bundle is not None:
            try:
                git_dir = git_from_bundle(rd.bundle, work / f"bundle-{safe_name(e['name'])}.git")
            except Exception as exc:
                e["valid"], e["valid_reason"] = False, f"project.bundle unreadable: {str(exc)[:200]}"
        elif rd.git is not None:
            git_dir = rd.git
        else:
            e["valid"] = False
            e["valid_reason"] = {"github": "no git data in the archive (repositories/<owner>/<repo>.git missing)",
                                 "gitlab": "no project.bundle in the archive",
                                 }.get(kind, "no git data in the archive")
        # the declared default branch: the archive's own record, else what the source said. Never the measured one.
        declared = ""
        if rd and rd.meta:
            mb = rd.meta.get("mainbranch")
            declared = str(rd.meta.get("default_branch") or (mb.get("name") if isinstance(mb, dict) else "") or "")
        declared = declared or str(source.get("default_branch") or "")
        if declared and not SAFE_BRANCH.fullmatch(declared):
            declared = ""
        # ids, from the archive's git data as it is now (before any redaction)
        try:
            ids = repo_id.compute(str(git_dir) if git_dir is not None else None, remote=e["name"],
                                  host=self.host, default_branch=declared or None)
            e["ids"] = {k: ids[k] for k in repo_id.FIELDS}
        except Exception as exc:
            e["errors"].append(f"ids: {type(exc).__name__}: {str(exc)[:200]}")
        if git_dir is None:
            return
        row = self._row_hint(e["name"], e["ids"])
        branches = ([row.get("measured_branch", ""), row.get("default_branch", "")] if row else []) + [declared]
        try:
            branch, sha, note = resolve_commit(git_dir, [b for b in branches if b])
        except MigrationError as exc:
            branch, sha, note = "", "", str(exc)
        if not sha:
            e["valid"], e["valid_reason"] = False, ("git cannot read a commit from the archive's git data"
                                                    + (f" ({note})" if note else ""))
            return
        e["valid"], e["valid_reason"] = True, ""
        if note:
            e["notes"].append(note)
        m["loc"]["branch"], m["loc"]["commit"] = branch, sha
        try:
            m["commits"] = report_metrics.commit_counts(lambda *a: git(git_dir, *a), sha)
        except Exception as exc:
            e["errors"].append(f"commits: {type(exc).__name__}: {str(exc)[:200]}")
        self._measure(e, git_dir, sha, work)

    def _measure(self, e: dict, git_dir: Path, sha: str, work: Path) -> None:
        """LOC (every scc column, three scc runs) and duplication of the measured branch's checkout."""
        m = e["metrics"]
        tree = work / f"tree-{safe_name(e['name'])}"
        try:
            checkout(git_dir, sha, tree)
            try:
                res = report_metrics.loc_metrics(tree, self.scc_fn)
                m["loc"].update(res["loc"])
                m["vendored_loc"], m["non_authored_loc"] = res["vendored_loc"], res["non_authored_loc"]
            except SccMissing as exc:
                m["loc"]["reason"] = str(exc)
            except Exception as exc:
                m["loc"]["reason"] = f"could not measure LOC: {type(exc).__name__}: {str(exc)[:200]}"
            try:
                m["duplication"] = {**{"reason": ""}, **self.dup_fn(tree)}
            except Exception as exc:
                m["duplication"]["reason"] = f"duplication not measurable: {type(exc).__name__}: {str(exc)[:160]}"
        except Exception as exc:
            m["loc"]["reason"] = f"could not check out the branch: {type(exc).__name__}: {str(exc)[:200]}"
        finally:
            shutil.rmtree(tree, ignore_errors=True)
            (tree.parent / f"{tree.name}.index").unlink(missing_ok=True)

    # ── comparisons with the user's input ──
    def _vs_profiler(self, e: dict, row: dict, match: dict) -> Tuple[dict, List[str]]:
        m, reasons = e["metrics"], []
        loc = compare(_code(e), row.get("loc"), self.loc_tol)
        field = "merged_prs"
        notes = []
        if row.get("merged_prs", "") == "":
            field = "local_merges"
            notes.append("profiler merged_prs is blank: compared with local_merges (merge commits in "
                         "the history), which is not the same thing as merged PRs")
        mp = compare(m["prs"]["merged"], row.get(field), self.pr_tol)
        cm = compare(m["commits"]["total"], row.get("total_commits"), self.loc_tol)
        cm["reason"] = cm["reason"] or "informational: not part of the mismatch verdict"
        if loc["ok"] is None and m["loc"].get("reason"):
            loc["reason"] = m["loc"]["reason"]
        if loc["ok"] is False:
            reasons.append(f"loc {abs(loc['diff_pct'])}% below profiler ({loc['migration']} vs {loc['input']})")
        if mp["ok"] is False:
            reasons.append(f"merged PRs {abs(mp['diff_pct'])}% below profiler {field} "
                           f"({mp['migration']} vs {mp['input']})")
        out = {"matched_by": match["by"], "input_repo": profiler_path(row, self.provider),
               "loc": {k: loc[k] for k in ("migration", "input", "diff_pct", "ok", "reason")},
               "merged_prs": {**{k: mp[k] for k in ("migration", "input", "diff_pct", "ok", "reason")},
                              "input_field": field},
               "commits": {k: cm[k] for k in ("migration", "input", "diff_pct", "ok", "reason")}}
        e["_notes"] = notes
        return out, reasons

    def _vs_repo_metrics(self, e: dict, row: dict, match: dict) -> Tuple[dict, List[str]]:
        m, reasons = e["metrics"], []
        out = {"matched_by": match["by"], "input_repo": row.get("repo")}
        pairs = (("logical_loc", _code(e), "logical LOC"),
                 ("non_authored_loc", m["non_authored_loc"], "non-authored LOC"),
                 ("non_merge_commits", m["commits"]["non_merge"], "non-merge commits"))
        for key, mine, label in pairs:
            c = compare(mine, row.get(key), self.loc_tol)
            out[key] = {k: c[k] for k in ("migration", "input", "diff_pct", "ok", "reason")}
            if c["ok"] is False:
                reasons.append(f"{label} {abs(c['diff_pct'])}% below repo-metrics ({c['migration']} vs {c['input']})")
        mine, theirs = _number(m["duplication"].get("ratio")), _number(row.get("duplication_ratio"))
        out["duplication_ratio"] = {
            "migration": mine, "input": theirs,
            "diff": round(mine - theirs, 4) if mine is not None and theirs is not None else None, "ok": None,
            "reason": "informational: duplication engines may differ, never a mismatch"}
        return out, reasons

    def _analyse(self) -> dict:
        """Matching, comparisons and verdicts over every entry, from what is recorded in them."""
        entries = sorted(self.entries.values(), key=lambda e: e["name"])
        pending = [n for n in dict.fromkeys(list(self.failed) + self.expected) if n not in self.entries]
        matches = {}
        if self.rows:
            matches[PROFILER] = match_inputs(entries, pending, self.rows, self.provider)
        if self.rm_rows:
            matches[REPO_METRICS] = match_inputs(entries, pending, self.rm_rows, self.provider, rm_key)
        by_uid: Dict[str, List[dict]] = {}
        for e in entries:
            if e["ids"].get("repo_uid"):
                by_uid.setdefault(e["ids"]["repo_uid"], []).append(e)
        views = []
        for e in entries:
            v = {**e, "ids": dict(e["ids"]), "notes": list(e.get("notes", [])), "errors": list(e.get("errors", []))}
            v.pop("_notes", None)
            reasons = []
            if v["valid"] is False:
                reasons.append(f"invalid: {v['valid_reason']}")
            vs = {}
            for kind, rows, fn in ((PROFILER, self.rows, self._vs_profiler),
                                   (REPO_METRICS, self.rm_rows, self._vs_repo_metrics)):
                if not rows:
                    continue
                mt = matches[kind].get(v["name"]) or {"row": None, "by": ""}
                if mt.get("row") is None:
                    continue
                tmp = dict(v)
                vs[kind], rs = fn(tmp, rows[mt["row"]], mt)
                reasons += rs
                v["notes"] += tmp.pop("_notes", [])
            v["notes"] = list(dict.fromkeys(v["notes"]))
            twins = [o["name"] for o in by_uid.get(v["ids"].get("repo_uid") or "", []) if o["name"] != v["name"]]
            if twins:
                v["notes"].append("same repo_uid as " + ", ".join(sorted(twins)) + " (other source, or a copy)")
            if self.rows or self.rm_rows:
                v["vs_user_input"] = vs
            v["mismatch_reasons"] = reasons
            views.append(v)
        return {"views": views, "matches": matches, "by_uid": by_uid, "pending": pending}

    @staticmethod
    def _keys(views: List[dict]) -> Dict[str, str]:
        """name -> key: repo_uid, else (uid null or already taken by another repo) source_key, else n-<hash(name)>."""
        used: set = set()
        out = {}
        for v in views:
            ids = v["ids"]
            for cand in (ids.get("repo_uid"), ids.get("source_key"),
                         "n-" + hashlib.sha256(v["name"].encode()).hexdigest()[:16]):
                if cand and cand not in used:
                    used.add(cand)
                    out[v["name"]] = cand
                    break
        return out

    # ── final pass ──
    def finish(self, extras_root: Optional[Path] = None) -> dict:
        """Fill what only the run's extras know (visibility, Bitbucket PR listing), set complete, write."""
        with self.lock:
            for e in self.entries.values():
                try:
                    self._from_extras(e, extras_root)
                except Exception as exc:
                    e["errors"].append(f"final pass: {type(exc).__name__}: {str(exc)[:200]}")
            self.complete = True
            return self._write()

    def _from_extras(self, e: dict, extras_root: Optional[Path]) -> None:
        if not extras_root or not Path(extras_root).is_dir():
            return
        dirs = [Path(extras_root) / safe_name(e["name"]), Path(extras_root) / safe_name(_bare(e["name"]))]
        d = next((p for p in dirs if p.is_dir()), None)
        if d is None:
            return
        if not e.get("visibility"):
            try:
                vis = visibility_of(json.loads((d / "repo-metadata.json").read_text()))
            except (OSError, ValueError):
                vis = None
            if vis:
                e["visibility"], e["visibility_source"], e["visibility_reason"] = vis, "extras repo-metadata.json", ""
        prs = e["metrics"]["prs"]
        if not prs.get("files") and (d / "pullrequests.json").is_file():
            try:
                recs = _records(json.loads((d / "pullrequests.json").read_text()))
            except (OSError, ValueError) as exc:
                e["errors"].append(f"extras pullrequests.json: {exc}")
                return
            prs.update(pr_stats(recs), files=[f"extras/{d.name}/pullrequests.json"])
            e["notes"] = [n for n in e["notes"] if not n.startswith("no PR record file")]
            total = prs.get("source_total")
            if total is not None:
                prs["count_match"] = prs["in_archive"] == total

    # ── output ──
    def to_dict(self) -> dict:
        a = self._analyse()
        views = a["views"]
        keys = self._keys(views)
        data = {
            "schema_version": SCHEMA_VERSION,
            "run": self.run_dir.name,
            "provider": self.provider,
            "generated_at": _now(),
            "complete": self.complete,
            "tolerances": {"loc_pct": self.loc_tol, "pr_pct": self.pr_tol},
            # kinds only: never a file name or path
            "user_input": {"supplied": [k for k, rows in ((PROFILER, self.rows), (REPO_METRICS, self.rm_rows))
                                        if rows]},
        }
        if data["user_input"]["supplied"]:
            data["check_these_repos"] = self._check_these(a, keys)
        data["failed_downloads"] = [{"repo": r, "error": err} for r, err in self.failed.items()]
        data["repos"] = {keys[v["name"]]: v for v in views}
        return data

    def _check_these(self, a: dict, keys: Dict[str, str]) -> dict:
        views, matches = a["views"], a["matches"]
        matched_rows = {k: {m["row"] for n, m in ms.items() if m.get("row") is not None and n in self.entries}
                        for k, ms in matches.items()}
        not_migrated: Dict[str, str] = {}
        for kind, rows in ((PROFILER, self.rows), (REPO_METRICS, self.rm_rows)):
            if not rows:
                continue
            for i, r in enumerate(rows):
                name = profiler_path(r, self.provider) if kind == PROFILER else r.get("repo", "")
                if i in matched_rows[kind]:
                    continue
                if not self.complete:       # while running only the failures are known; the rest may still come
                    hit = next((n for n, m in matches[kind].items() if m.get("row") == i and n in self.failed), None)
                    if hit is None:
                        continue
                not_migrated.setdefault(str(r.get("repo_uid") or "") or name.lower(), name)
        ambiguous, basis = [], {"uid": 0, "source_key": 0, "name": 0}
        for kind, ms in matches.items():
            for name, m in ms.items():
                if m.get("row") is not None and name in self.entries:
                    basis[m["by"]] += 1
                elif m.get("reason", "").startswith("ambiguous") and name in self.entries:
                    ambiguous.append({"repo": name, "input": kind, "reason": m["reason"]})
        unmatched = [v["name"] for v in views
                     if all((matches[k].get(v["name"]) or {}).get("row") is None for k in matches)]
        same = [{"repo_uid": uid, "repos": sorted(o["name"] for o in group)}
                for uid, group in sorted(a["by_uid"].items()) if len(group) > 1]
        return {
            "mismatch": [{"repo": v["name"], "repo_uid": v["ids"].get("repo_uid"), "reasons": v["mismatch_reasons"]}
                         for v in views if v["mismatch_reasons"]],
            "not_migrated": sorted(not_migrated.values(), key=str.lower),
            "not_in_user_input": unmatched,
            "ambiguous_match": ambiguous,
            "same_code_other_source": same,
            "match_basis_counts": basis,
        }

    def _write(self) -> dict:
        data = self.to_dict()
        tmp = self.path.with_name(self.path.name + ".part")
        tmp.write_text(json.dumps(data, indent=2, default=str))
        os.replace(tmp, self.path)
        return data


def lists(data: dict) -> Tuple[List[str], List[str], List[str]]:
    """(mismatch repo names, not migrated, not in the user's input) of a report. Without user input only the invalid
    archives are in `mismatch`."""
    ctr = data.get("check_these_repos")
    repos = [e for e in (data.get("repos") or {}).values() if isinstance(e, dict)]
    if isinstance(ctr, dict):
        return ([m.get("repo") for m in ctr.get("mismatch", [])], list(ctr.get("not_migrated", [])),
                list(ctr.get("not_in_user_input", [])))
    return [e.get("name") for e in repos if e.get("mismatch_reasons")], [r["repo"] for r in
                                                                          data.get("failed_downloads", [])], []


def one_line(e: dict) -> str:
    """A log line for one repo's checks."""
    parts = [e.get("name", "")]
    if e.get("valid"):
        parts.append("valid")
    elif e.get("valid") is False:
        parts.append(f"INVALID ({e.get('valid_reason', '')})")
    else:
        parts.append("validity unknown")
    parts.append(e.get("visibility") or "visibility unknown")
    m = e.get("metrics") or {}
    prs = m.get("prs") or {}
    if prs.get("in_archive") is not None:
        src = f" of {prs['source_total']} on the source" if prs.get("source_total") is not None else ""
        parts.append(f"{prs['in_archive']} PR(s){src}, {prs.get('merged')} merged")
    loc = m.get("loc") or {}
    if isinstance(loc.get("total"), dict):
        parts.append(f"loc {loc['total']['code']}")
    elif loc.get("reason"):
        parts.append(f"loc: {loc['reason']}")
    if e.get("mismatch_reasons"):
        parts.append("MISMATCH: " + "; ".join(e["mismatch_reasons"]))
    return " · ".join(parts)


def summary(path: Path) -> Optional[dict]:
    """The banner's view of a report on disk: the lists, without the per-repo detail."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    mismatch, not_migrated, not_in = lists(data)
    reasons = {e.get("name"): e.get("mismatch_reasons", []) for e in (data.get("repos") or {}).values()
               if isinstance(e, dict)}
    return {"mismatch": mismatch, "not_migrated": not_migrated, "not_in_profiler": not_in,
            "complete": data.get("complete"), "run": data.get("run"),
            "has_input": bool((data.get("user_input") or {}).get("supplied")), "tolerances": data.get("tolerances"),
            "reasons": {r: reasons.get(r, []) for r in mismatch}}
