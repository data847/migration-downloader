"""Crash-tolerant job registry.

Every job's state and full log live in a JSON file under
`outputs/migration-downloader/.jobs/`, flushed as the run progresses. So:

* reloading the browser replays the log instead of losing it;
* restarting the server (or `docker compose up` again) still shows the run,
  marked `interrupted`, with the migration ids needed to resume it;
* resuming skips step 2 for targets whose migration already exists and skips
  step 4 for archives already on disk.

Tokens are never persisted — only the masked form, for display.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import bootstrap  # noqa: F401  (sets sys.path)

from datalabs_paths import ensure_outputs, outputs_for
from migration_api import mask, normalise_gitlab_project, safe_name
import redact
from errors import MigrationError
from runner import COMPONENT, JobSpec, existing_archive

JOBS_DIR = ensure_outputs(COMPONENT, ".jobs")
FLUSH_SECONDS = 1.0
KEEP_JOBS = 60

_lock = threading.RLock()
_jobs: Dict[str, dict] = {}
_dirty: Dict[str, float] = {}
_plan_cache: Dict[str, tuple] = {}


class RunBusy(MigrationError):
    """Another job is already writing to that run folder."""


def _path(job_id: str) -> Path:
    return JOBS_DIR / f"{job_id}.json"


def _public_spec(spec: JobSpec) -> dict:
    """The spec minus the secret — safe to write to disk and to the browser."""
    return {
        "provider": spec.provider,
        "scope": spec.scope,
        "org": spec.org,
        "targets": spec.targets,
        "api_base": spec.api_base,
        "api_version": spec.api_version,
        "lock_repositories": spec.lock_repositories,
        "single_archive": spec.single_archive,
        "poll_interval": spec.poll_interval,
        "concurrency": spec.concurrency,
        "timeout": spec.timeout,
        "verify_checksum": spec.verify_checksum,
        "run_name": spec.run_name,
        "extras": spec.extras,
        "max_items": spec.max_items,
        "exclude": spec.exclude,
        "org_metadata_only": spec.org_metadata_only,
        "unlock_repos": spec.unlock_repos,
        "delete_archive": spec.delete_archive,
        "description": spec.description,
        "dc_action": spec.dc_action,
        "dc_job_id": spec.dc_job_id,
        "for_check": spec.for_check,
        "profiler_path": spec.profiler_path,
        "repo_metrics_path": spec.repo_metrics_path,
        "match": spec.match,
        "loc_tolerance_pct": spec.loc_tolerance_pct,
        "pr_tolerance_pct": spec.pr_tolerance_pct,
        "upload_method": spec.upload_method,
        # upload_url is deliberately not stored: a presigned URL is a credential.
        # The flag lets resume refuse instead of silently downloading instead.
        "upload_url_set": bool(spec.upload_url),
        "token_hint": mask(spec.resolved_token()),
        "token_from_env": not spec.token,
    }


def create(spec: JobSpec) -> str:
    job_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    with _lock:
        if spec.run_name and any(
                j["state"] == "running" and j["spec"].get("run_name") == spec.run_name
                for j in _jobs.values()):
            # two jobs on one run dir would fight over the same .part files and manifest
            raise RunBusy(f"run '{spec.run_name}' already has a job in progress")
        _jobs[job_id] = {
            "id": job_id,
            "state": "running",
            "log": [],
            "manifest": None,
            "error": "",
            "cancel": False,
            "spec": redact.scrub_spec(_public_spec(spec)),
            "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "updated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        _flush(job_id, force=True)
    return job_id


def get(job_id: str) -> Optional[dict]:
    with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def append(job_id: str, line: str) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["log"].append(line)
        _flush(job_id)


def update(job_id: str, **fields) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        if "manifest" in fields:
            fields["manifest"] = redact.scrub_obj(fields["manifest"])
        if "error" in fields:
            fields["error"] = redact.scrub(fields["error"] or "")
        job.update(fields)
        job["updated_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _flush(job_id, force=True)


def cancelled(job_id: str) -> bool:
    with _lock:
        job = _jobs.get(job_id)
        return bool(job and job["cancel"])


def request_cancel(job_id: str) -> bool:
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job["state"] != "running":
            return False
        job["cancel"] = True
        _flush(job_id, force=True)
        return True


def _issue_count(job: dict) -> int:
    from runner import issues_from_manifest      # local: keeps the import block untouched for other branches
    manifest = job.get("manifest") or {}
    issues = manifest.get("issues")
    return len(issues if issues is not None else issues_from_manifest(manifest)) if manifest else 0


def listing(limit: int = 25) -> List[dict]:
    """Newest first, log bodies stripped — for the sidebar / history table."""
    with _lock:
        jobs = sorted(_jobs.values(), key=lambda j: j["created_utc"], reverse=True)[:limit]
        return [
            {
                "id": j["id"],
                "state": j["state"],
                "created_utc": j["created_utc"],
                "updated_utc": j["updated_utc"],
                "provider": j["spec"]["provider"],
                "targets": j["spec"]["targets"],
                "run_name": (j.get("manifest") or {}).get("output_dir", "").split("/")[-1],
                "lines": len(j["log"]),
                "resumable": bool(resume_plan(j)),
                "issues": _issue_count(j),
            }
            for j in jobs
        ]


def active() -> Optional[dict]:
    """The job a freshly loaded page should re-attach to, if any."""
    with _lock:
        running = [j for j in _jobs.values() if j["state"] == "running"]
        pool = running or [j for j in _jobs.values() if j["state"] == "interrupted"]
        if not pool:
            return None
        return dict(sorted(pool, key=lambda j: j["created_utc"])[-1])


# ── resume ───────────────────────────────────────────────────────────────────


def _spec_targets(job: dict) -> list:
    """`spec.targets`, normalised the same way ArchiveResult.target is for
    GitLab (runner.py stores `client.normalise(raw)` there), so comparisons
    against `done`/on-disk archives match regardless of how the user typed
    the target (full URL, `.git` suffix, ...)."""
    targets = job.get("spec", {}).get("targets", [])
    if job.get("spec", {}).get("provider") == "gitlab":
        return [normalise_gitlab_project(t) for t in targets]
    return targets


_DEAD_MIGRATION = ("ended in state", "HTTP 404")


def _batch_members(label: str) -> list:
    """single_archive records one result whose target is "a, b, c"."""
    return [t.strip() for t in label.split(",") if t.strip()]


def resume_plan(job: dict) -> Optional[dict]:
    """What is left to do for an interrupted / partial job.

    Cached per job: the listing and every status poll ask for it, and it
    rescans the whole log and lists the run dir. The key covers everything that
    changes the answer, including the run dir's mtime (a resumed job finishing
    an archive there)."""
    if job["state"] not in {"interrupted", "partial", "error", "cancelled"}:
        return None
    if job.get("spec", {}).get("upload_url_set"):
        return None
    manifest = job.get("manifest") or {}
    run = _run_dir_name(job, manifest)
    try:
        mtime = os.stat(outputs_for(COMPONENT, run)).st_mtime_ns if run else 0
    except OSError:
        mtime = 0
    key = (job["state"], job.get("updated_utc"), len(job["log"]), mtime)
    cached = _plan_cache.get(job.get("id", ""))
    if cached and cached[0] == key:
        return cached[1]
    plan = _compute_plan(job, manifest)
    if job.get("id"):
        _plan_cache[job["id"]] = (key, plan)
    return plan


def _compute_plan(job: dict, manifest: dict) -> Optional[dict]:
    archives = manifest.get("archives", [])
    single = bool(job["spec"].get("single_archive"))
    targets = _spec_targets(job)
    done_labels = {a["target"] for a in archives if a.get("ok")}
    # a migration that ended failed / was deleted can never finish; resuming it
    # would re-poll the dead id forever, so only retryable ids are carried over
    known = {a["target"]: a["migration_id"] for a in archives
             if a.get("migration_id") and not any(m in (a.get("error") or "") for m in _DEAD_MIGRATION)}
    # ids also survive in the log when the crash happened before the manifest.
    # runner.py logs "[i/n] <label>" right before each target/batch's own
    # work, so track that marker to attribute a recovered id to the right
    # target instead of always the first one.
    current = targets[0] if job["spec"]["targets"] else ""
    for line in job["log"]:
        marker = re.match(r"^\[\d+/\d+\]\s+(.+)$", line)
        if marker:
            current = marker.group(1)
        elif "migration id = " in line:
            known[current] = line.split("migration id = ")[1].split()[0]
        elif line.lstrip().startswith("ERROR") and any(m in line for m in _DEAD_MIGRATION):
            known.pop(current, None)
    known = {k: v for k, v in known.items() if v}
    done = set(done_labels)
    for label in done_labels:
        if single:
            done |= set(_batch_members(label))
    done |= _already_on_disk(job, manifest, known)
    outstanding = [t for t in targets if t not in done]
    if not outstanding:
        return None
    return {"targets": outstanding, "known_ids": known, "run_name": _run_dir_name(job, manifest)}


def _run_dir_name(job: dict, manifest: dict) -> str:
    """The actual generated output-folder name, even if the manifest was
    never written (crash before completion) and `run_name` was left blank.

    `runner.run_job` logs `output dir : <path>` immediately after choosing
    the folder name, before any target work starts, so it survives in the
    job log the same way a migration id does (see the loop below).
    """
    run = manifest.get("output_dir", "").split("/")[-1]
    if run:
        return run
    for line in job.get("log", []):
        if line.startswith("output dir : "):
            return line.split("output dir : ", 1)[1].strip().rsplit("/", 1)[-1]
    return job.get("spec", {}).get("run_name", "")


def _already_on_disk(job: dict, manifest: dict, known: dict) -> set:
    """Targets whose archive is already in the run directory.

    A crash between the download and the manifest write leaves a good tarball
    with no record of it; without this check the run would look resumable
    forever and a resume would re-export work that is already done. Archives are
    named `{stem}-{id}.tar.gz` and the id is exactly what that crash lost, so
    the name is matched with any numeric id.
    """
    run = _run_dir_name(job, manifest)
    if not run:
        return set()
    run_dir = outputs_for(COMPONENT, run)
    if not run_dir.is_dir():
        return set()
    settled = set()
    if job["spec"].get("single_archive"):
        # the batch archive is `<org|user>-batch-{id}.tar.gz`; only a recovered id can tie it to targets
        names = [p.name for p in run_dir.iterdir() if p.is_file() and p.stat().st_size]
        for label, migration_id in known.items():
            if any(n.endswith(f"-batch-{migration_id}.tar.gz") for n in names):
                settled |= set(_batch_members(label))
        return settled
    for target in _spec_targets(job):
        if existing_archive(run_dir, safe_name(target), [known.get(target)]):
            settled.add(target)
    return settled


def _resume_profiler(s: dict, run: str, key: str = "profiler_path", prefix: str = "profiler-") -> str:
    """The profiler file the run checked against. The stored spec is scrubbed (home dir -> ~), so expand it; if the
    file is gone, the run folder keeps its own copy (profiler-<name>)."""
    raw = str(s.get(key) or "")
    if not raw:
        return ""
    path = Path(os.path.expanduser(raw))
    if path.is_file():
        return str(path)
    if run and not run.startswith("."):
        copies = sorted(outputs_for(COMPONENT, run).glob(prefix + "*"))
        if copies:
            return str(copies[0])
    return str(path)      # validate() then says the file is missing


def spec_for_resume(job: dict, token: str = "") -> JobSpec:
    plan = resume_plan(job) or {"targets": job["spec"]["targets"], "known_ids": {}, "run_name": ""}
    s = job["spec"]
    return JobSpec(
        provider=s["provider"],
        scope=s["scope"],
        org=s["org"],
        targets=plan["targets"],
        token=token,
        api_base=s["api_base"],
        api_version=s["api_version"],
        lock_repositories=s["lock_repositories"],
        single_archive=s["single_archive"],
        poll_interval=s["poll_interval"],
        concurrency=s.get("concurrency", 1),
        timeout=s["timeout"],
        verify_checksum=s["verify_checksum"],
        run_name=plan["run_name"] or s["run_name"],
        extras=s.get("extras", []),
        max_items=s.get("max_items", 0),
        exclude=s.get("exclude", []),
        org_metadata_only=s.get("org_metadata_only", False),
        unlock_repos=s.get("unlock_repos", False),
        delete_archive=s.get("delete_archive", False),
        description=s.get("description", ""),
        for_check=s.get("for_check", True),
        profiler_path=_resume_profiler(s, plan["run_name"] or s["run_name"]),
        repo_metrics_path=_resume_profiler(s, plan["run_name"] or s["run_name"], "repo_metrics_path",
                                           "repo-metrics-"),
        match=s.get("match", "auto"),
        loc_tolerance_pct=s.get("loc_tolerance_pct", 5.0),
        pr_tolerance_pct=s.get("pr_tolerance_pct", 5.0),
        upload_method=s.get("upload_method", ""),
        dc_job_id=s.get("dc_job_id", ""),
        # never start a second Data Center export job on resume; extras re-run
        dc_action="none" if s["provider"] == "bitbucket-dc" else s.get("dc_action", "export"),
        known_ids=plan["known_ids"],
        skip_done=True,
    )


# ── disk ─────────────────────────────────────────────────────────────────────


def _flush(job_id: str, force: bool = False) -> None:
    now = time.time()
    if not force and now - _dirty.get(job_id, 0) < FLUSH_SECONDS:
        return
    _dirty[job_id] = now
    job = _jobs.get(job_id)
    if job is None:
        return
    payload = {k: v for k, v in job.items() if k != "cancel"}
    tmp = _path(job_id).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(_path(job_id))


def flush_all() -> None:
    with _lock:
        for job_id in list(_jobs):
            _flush(job_id, force=True)


def load_from_disk() -> int:
    """Re-hydrate jobs at startup; anything still 'running' died with the process."""
    restored = 0
    for path in sorted(JOBS_DIR.glob("*.json"))[-KEEP_JOBS:]:
        try:
            job = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            continue
        # a stray file (e.g. a run's manifest.json) must not crash startup
        if (not isinstance(job, dict) or job.get("id") != path.stem
                or not isinstance(job.get("spec"), dict) or not job["spec"].get("provider")):
            continue
        job.setdefault("state", "interrupted")
        job.setdefault("manifest", None)
        job.setdefault("error", "")
        job.setdefault("created_utc", "")
        job.setdefault("updated_utc", "")
        job.setdefault("cancel", False)
        if not isinstance(job.get("log"), list):
            job["log"] = []
        if job.get("state") == "running":
            job["state"] = "interrupted"
            job["log"].append("")
            job["log"].append("— server stopped while this run was in flight —")
            job["log"].append("  the archive keeps building on GitHub/GitLab; press Resume to")
            job["log"].append("  poll it again and download (already-finished parts are skipped)")
        with _lock:
            _jobs[job["id"]] = job
            _flush(job["id"], force=True)
        restored += 1
    return restored
