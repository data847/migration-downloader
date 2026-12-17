"""Local web UI for the GitHub / GitLab migration download flow.

Run:  ./run.sh                    (http://127.0.0.1:8765)
      docker compose up           (same, in a container)

Jobs run in background threads and are persisted by `jobstore`, so a browser
reload — or a server/container restart — never loses a run in flight: the page
re-attaches to it, and an interrupted run can be resumed from its migration id.

Archives land in outputs/migration-downloader/<run>/ per invariant #2.
"""

from __future__ import annotations

import argparse
import atexit
import base64
import binascii
import io
import json
import os
import sys
import threading
import traceback
import uuid
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, Response, abort, jsonify, render_template, request, send_file

import bootstrap  # noqa: F401  (sets sys.path)

from datalabs_paths import ENV_FILE, github_token, gitlab_token, outputs_for  # noqa: E402
from migration_api import GitHubMigration, GitLabExport, MigrationError, brief_error, mask  # noqa: E402
from runner import COMPONENT, PROFILER_UPLOADS, JobSpec, issues_from_manifest, list_runs, run_job  # noqa: E402
import check_report  # noqa: E402
from supplementary import HEAVY, REGISTRY  # noqa: E402
import bitbucket  # noqa: E402
import codecommit  # noqa: E402
import bundle  # noqa: E402
import jobstore  # noqa: E402
import ratelimit  # noqa: E402
import redact  # noqa: E402
from safety import request_host_allowed, trusted_api_base  # noqa: E402

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False
# pick up template edits without a restart
app.config["TEMPLATES_AUTO_RELOAD"] = True
# the largest body is a profiler upload (base64 in JSON): summary.csv or the profiler's zip
app.config["MAX_CONTENT_LENGTH"] = 96 * 1024 * 1024
atexit.register(jobstore.flush_all)


@app.before_request
def _guard():
    """The UI has no login, so anything that can reach the port could drive it.
    Pin it to local Host/Origin (DNS rebinding) and to real JSON bodies: a
    cross-origin form or text/plain fetch is a "simple" request that skips the
    CORS preflight, and application/json is not."""
    if not request_host_allowed(request.host):
        return jsonify(error="host not allowed (set MD_ALLOWED_HOSTS to add one)"), 403
    origin = request.headers.get("Origin")
    if origin and origin != "null" and not request_host_allowed(urlparse(origin).netloc):
        return jsonify(error="cross-origin request refused"), 403
    if origin == "null":
        return jsonify(error="cross-origin request refused"), 403
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.mimetype != "application/json":
        return jsonify(error="Content-Type must be application/json"), 415
    return None


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _start(spec: JobSpec, notes: tuple = ()) -> str:
    job_id = jobstore.create(spec)
    for note in notes:                  # before the worker starts, so they lead the log
        jobstore.append(job_id, note)
    threading.Thread(target=_worker, args=(job_id, spec), daemon=True).start()
    return job_id


def _worker(job_id: str, spec: JobSpec) -> None:
    log = lambda line: jobstore.append(job_id, line)  # noqa: E731
    cancelled = lambda: jobstore.cancelled(job_id)    # noqa: E731
    try:
        manifest = run_job(spec, log=log, cancelled=cancelled)
        state = "cancelled" if cancelled() else ("done" if not manifest["failed"] else "partial")
        jobstore.update(job_id, manifest=manifest, state=state)
    except MigrationError as exc:
        log(f"ERROR {exc}")
        jobstore.update(job_id, state="error", error=str(exc), manifest=_checkpointed_manifest(job_id))
    except Exception:  # unexpected — traceback into the log, not the console
        log(traceback.format_exc())
        jobstore.update(job_id, state="error", error="unexpected failure; see log",
                        manifest=_checkpointed_manifest(job_id))


def _checkpointed_manifest(job_id: str) -> dict:
    """What a run that died had already recorded: the runner writes manifest.json after every target, so its
    counts, issues and files survive the crash (and a resume skips what is in it)."""
    job = jobstore.get(job_id) or {}
    run = jobstore._run_dir_name(job, {})
    if not run:
        return {}
    try:
        data = json.loads((outputs_for(COMPONENT, run) / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _header_counts(manifest: dict) -> list:
    """The counts lines of a downloaded log. With no manifest the counts are unknown, not zero."""
    if not manifest:
        return ["# archives   : unknown (the run did not record a manifest; see the log below)",
                "# extras     : unknown"]
    unfinished = "" if manifest.get("complete", True) else "  (run did not finish: counts up to the last repo)"
    return [
        f"# archives   : {manifest.get('ok', 0)} ok, "
        f"{manifest.get('archives_failed', manifest.get('failed', 0))} failed{unfinished}",
        f"# extras     : {manifest.get('extras_failed', 0)} collector run(s) failed, "
        f"{manifest.get('extras_incomplete', 0)} incomplete (some items missing){unfinished}",
    ]


def _run_root(run: str) -> Path:
    """Resolve `<outputs>/migration-downloader/<run>`, refusing path escapes."""
    root = outputs_for(COMPONENT).resolve()
    path = (root / run).resolve()
    # dot-dirs (.jobs holds raw job records) are never runs; a real run has a manifest
    if (run.startswith(".") or root != path.parent or not path.is_dir()
            or not (path / "manifest.json").is_file()):
        abort(404)
    return path


# ── routes ───────────────────────────────────────────────────────────────────


def _env_hint(provider: str) -> str:
    token = JobSpec(provider=provider).resolved_token()
    return mask(token) if token else ""


@app.get("/")
def index():
    return render_template(
        "index.html",
        env_file=str(ENV_FILE),
        outputs_dir=str(outputs_for(COMPONENT)),
        github_env=mask(github_token()) if github_token() else "",
        gitlab_env=mask(gitlab_token()) if gitlab_token() else "",
        bitbucket_env=_env_hint("bitbucket"),
        bitbucket_dc_env=_env_hint("bitbucket-dc"),
        codecommit_env=_env_hint("codecommit"),
    )


@app.post("/api/jobs")
def create_job():
    try:
        spec = JobSpec.from_form(_body())
        spec.validate()
    except MigrationError as exc:
        return jsonify(error=str(exc)), 400
    try:
        return jsonify(id=_start(spec))
    except jobstore.RunBusy as exc:
        return jsonify(error=str(exc)), 409


@app.get("/api/jobs")
def jobs():
    return jsonify(jobs=jobstore.listing(), active=(jobstore.active() or {}).get("id", ""))


@app.get("/api/jobs/<job_id>")
def job_status(job_id: str):
    try:
        since = max(0, int(request.args.get("since", 0)))
    except (TypeError, ValueError):
        return jsonify(error="since must be an integer"), 400
    job = jobstore.get(job_id)
    if job is None:
        abort(404)
    manifest = job["manifest"]
    issues = []
    if manifest:
        issues = manifest.get("issues")
        if issues is None:
            issues = issues_from_manifest(manifest)
    # server error bodies and a user:pw@ api_base can carry secrets, and none of
    # these fields went through the log scrubber
    return jsonify(
        id=job["id"],
        state=job["state"],
        error=redact.scrub(job["error"] or ""),
        issues=redact.scrub_obj(issues),
        manifest=redact.scrub_obj(manifest),
        spec=redact.scrub_spec(job["spec"]),
        created_utc=job["created_utc"],
        lines=redact.scrub_lines(job["log"][since:]),
        total_lines=len(job["log"]),
        resumable=bool(jobstore.resume_plan(job)),
        # a rate-limit pause in progress (epoch seconds it ends, 0 when none): the page says when it resumes
        paused_until=ratelimit.paused_until() if job["state"] == "running" else 0,
        # check-report.json as it stands (rewritten after every repo): the page's mismatch banner
        check=redact.scrub_obj(_check_summary(job)),
    )


def _report_dir(run: str) -> Path:
    """`<outputs>/migration-downloader/<run>` holding a check-report.json, refusing path escapes. Unlike `_run_root`
    it does not need manifest.json, which a running job has not written yet."""
    root = outputs_for(COMPONENT).resolve()
    path = (root / run).resolve()
    if (not run or run.startswith(".") or root != path.parent or not path.is_dir()
            or not (path / check_report.REPORT_NAME).is_file()):
        abort(404)
    return path


def _check_summary(job: dict) -> dict:
    run = jobstore._run_dir_name(job, job.get("manifest") or {})
    if not run or run.startswith(".") or "/" in run:
        return {}
    data = check_report.summary(outputs_for(COMPONENT, run) / check_report.REPORT_NAME)
    if not data:
        return {}
    data["run"] = run
    return data


@app.get("/api/jobs/<job_id>/log")
def job_log(job_id: str):
    """The run log as a downloadable text file, with secrets redacted.

    Safe to attach to a bug report: tokens, auth headers and credential-bearing
    URLs are scrubbed, the home directory is collapsed to `~`, and the log
    itself only ever contained API URLs, states, sizes and file names — never
    repository content.
    """
    job = jobstore.get(job_id)
    if job is None:
        abort(404)
    spec = job.get("spec", {})
    manifest = job.get("manifest") or {}
    host = spec.get("api_base") or {
        "github": "https://api.github.com",
        "bitbucket": "https://api.bitbucket.org/2.0",
        "codecommit": f"https://{codecommit.api_host(codecommit.region_of())}",
    }.get(spec.get("provider"), "https://gitlab.com")
    header = [
        "# migration-downloader run log",
        f"# run id     : {job['id']}",
        f"# started    : {job.get('created_utc', '')}",
        f"# finished   : {job.get('updated_utc', '')}",
        f"# state      : {job.get('state', '')}",
        f"# provider   : {spec.get('provider', '')}"
        + (f" ({spec.get('scope')} scope)" if spec.get("provider") == "github" else ""),
        f"# host       : {host}",
        f"# targets    : {len(spec.get('targets', []))}",
        *_header_counts(manifest),
        f"# token      : {spec.get('token_hint', '')}"
        + (" (from .env)" if spec.get("token_from_env") else ""),
        "#",
        "# secrets are redacted and no repository content is included.",
        "",
    ]
    body = header + redact.scrub_lines(job.get("log", []))
    if manifest.get("archives"):
        body += ["", "# --- archives " + "-" * 46]
        for a in manifest["archives"]:
            state = "ok" if a.get("ok") else f"FAILED: {a.get('error', '')}"
            body.append(f"#   {a.get('target')}  id={a.get('migration_id') or '-'}  "
                        f"{a.get('size') or '-'}  sha256={a.get('sha256') or '-'}  {state}")
    payload = redact.scrub("\n".join(body) + "\n")
    return send_file(
        io.BytesIO(payload.encode()),
        mimetype="text/plain",
        as_attachment=True,
        download_name=f"migration-downloader-{job['id']}.log",
    )


@app.post("/api/jobs/<job_id>/cancel")
def cancel_job(job_id: str):
    if jobstore.get(job_id) is None:
        abort(404)
    return jsonify(ok=jobstore.request_cancel(job_id))


@app.post("/api/jobs/<job_id>/resume")
def resume_job(job_id: str):
    job = jobstore.get(job_id)
    if job is None:
        abort(404)
    if job["state"] == "running":
        return jsonify(error="that run is still going"), 409
    if job["spec"].get("upload_url_set"):
        # the presigned URL is a credential and is never stored, so there is nothing to resume with
        return jsonify(error="this run had GitLab upload to a presigned URL, which is not saved; "
                             "start a new run with a fresh upload URL"), 400
    if not jobstore.resume_plan(job):
        return jsonify(error="nothing left to resume — every archive is downloaded"), 400
    token = str(_body().get("token") or "").strip()
    spec = jobstore.spec_for_resume(job, token=token)
    try:
        spec.validate()
    except MigrationError as exc:
        return jsonify(error=str(exc)), 400
    notes = ()
    if not token and not job["spec"].get("token_from_env"):
        notes = ("warning: the original run used a pasted token, which is never saved; "
                 "resuming with the token from .env instead",)
    try:
        return jsonify(id=_start(spec, notes))
    except jobstore.RunBusy as exc:
        return jsonify(error=str(exc)), 409


@app.post("/api/discover")
def discover():
    """One page of what the token can see: orgs/groups, or repos/projects.

    The picker asks for page 1, 2, 3... as the user scrolls, so there is no
    ceiling on how many repos can be listed. The page number is an integer the
    server turns into a URL itself; the browser never supplies one.

    POST, not GET, so the PAT never travels in a URL or a server access log.
    `api_base` is honoured throughout, so this works against GitHub Enterprise
    and a self-hosted GitLab exactly as it does against the public hosts.
    """
    data = _body()
    provider = (data.get("provider") or "github").strip().lower()
    kind = (data.get("kind") or "repos").strip().lower()       # repos | owners | workspaces
    scope = (data.get("scope") or "auto").strip().lower()
    owner = (data.get("owner") or "").strip()                  # org / group / workspace
    # Browse workspaces: what `owner` is (org, workspace, group or the personal account); empty for the older pickers
    owner_kind = (data.get("owner_kind") or "").strip().lower()
    api_base = (data.get("api_base") or "").strip()
    try:
        page = max(1, int(data.get("page") or 1))
    except (TypeError, ValueError):
        return jsonify(error="page must be a number"), 400
    token = (data.get("token") or "").strip()
    if not token and not trusted_api_base(provider, api_base):
        return jsonify(error="paste a token to use a custom API base: the .env token is only "
                             "sent to the default host"), 400
    token = token or JobSpec(provider=provider).resolved_token()
    if not token:
        return jsonify(error=f"no {provider} token supplied and none found in .env"), 400
    try:
        if provider == "bitbucket":
            if kind == "workspaces":
                result = bitbucket.cloud_workspaces_page(token, page)
            else:
                result = bitbucket.cloud_repos_page(token, page, workspace=owner)
        elif provider == "bitbucket-dc":
            result = bitbucket.dc_repos_page(token, api_base, page)
        elif provider == "codecommit":
            result = codecommit.repos_page(token, page, api_base)
        elif provider == "github":
            client = GitHubMigration(token, scope="org" if scope == "org" else "user",
                                     org=owner or "x",
                                     api_base=api_base or "https://api.github.com")
            if kind == "workspaces":
                result = client.owners_page()
            elif owner_kind == "personal":
                result = client.repos_page(page, personal=True)
            elif owner_kind == "org" and owner:
                result = client.repos_page(page, org=owner, full_names=True)
            elif kind == "owners":
                result = client.orgs_page(page)
            else:
                result = client.repos_page(page, org=owner if scope == "org" else "",
                                           everything=scope == "auto")
        else:
            client = GitLabExport(token, api_base=api_base or "https://gitlab.com")
            if kind == "workspaces":
                result = client.workspaces_page()
            elif owner_kind == "personal":
                result = client.personal_projects_page(page)
            elif owner_kind == "group" and owner:
                result = client.group_page(owner, page)
            elif kind == "owners":
                result = client.groups_page(page)
            else:
                result = client.projects_page(page, group=owner)
    except MigrationError as exc:
        return jsonify(error=brief_error(exc).splitlines()[0]), 400
    return jsonify(items=result["items"], count=len(result["items"]), page=page,
                   has_more=result["has_more"], notes=result["notes"])


@app.get("/api/extras")
def extras():
    """Collector names per provider (light first), for the Download options dialog."""
    return jsonify(extras={
        provider: [{"name": name, "heavy": name in HEAVY.get(provider, set())}
                   for name in sorted(names, key=lambda n: (n in HEAVY.get(provider, set()), n))]
        for provider, names in REGISTRY.items()})


@app.get("/api/runs")
def runs():
    return jsonify(runs=list_runs())


@app.get("/api/archive/<run>/<name>")
def archive(run: str, name: str):
    path = (_run_root(run) / name).resolve()
    if path.parent != _run_root(run) or not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=path.name)


@app.get("/api/check-report/<run>")
def check_report_file(run: str):
    """The run's check-report.json (also inside run-files.zip once the run is done)."""
    path = _report_dir(run) / check_report.REPORT_NAME
    return send_file(path, mimetype="application/json", as_attachment=True,
                     download_name=f"{run}-{check_report.REPORT_NAME}", max_age=0)


@app.post("/api/profiler")
def profiler_upload():
    """Store an uploaded Codebase Profiler output (JSON body: {filename, data: base64}) under the outputs folder,
    parse it, and answer with the repos it names per provider, so the page can tick them. The browser later names
    the upload by the returned id; it never sends a path."""
    body = _body()
    filename = os.path.basename(str(body.get("filename") or "").replace("\\", "/")).strip()
    suffix = Path(filename).suffix.lower()
    if suffix not in check_report.PROFILER_SUFFIXES:
        return jsonify(error="upload the profiler's summary.csv, summary.xlsx or its .zip"), 400
    try:
        raw = base64.b64decode(str(body.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        return jsonify(error="the upload is not valid base64"), 400
    if not raw:
        return jsonify(error="the file is empty"), 400
    folder = outputs_for(COMPONENT, PROFILER_UPLOADS)
    folder.mkdir(parents=True, exist_ok=True)
    stem = "".join(ch if ch.isalnum() or ch in "-._" else "-" for ch in Path(filename).stem).strip("-.")[:80]
    name = f"{uuid.uuid4().hex}-{stem or 'summary'}{suffix}"
    path = folder / name
    path.write_bytes(raw)
    try:
        rows = check_report.load_profiler(path)
    except MigrationError as exc:
        path.unlink(missing_ok=True)
        return jsonify(error=str(exc)), 400
    targets = {p: check_report.targets_from_profiler(rows, p) for p in ("github", "gitlab", "bitbucket")}
    return jsonify(upload=name, filename=filename, rows=len(rows), targets=targets)


@app.post("/api/repo-metrics")
def repo_metrics_upload():
    """Like /api/profiler, for the lh2-tech/repo-metrics output (slim or detailed CSV, or the .jsonl)."""
    body = _body()
    filename = os.path.basename(str(body.get("filename") or "").replace("\\", "/")).strip()
    suffix = Path(filename).suffix.lower()
    if suffix not in (".csv", ".jsonl", ".json"):
        return jsonify(error="upload repo_metrics.csv, repo_metrics_detailed.csv or repo_metrics.jsonl"), 400
    try:
        raw = base64.b64decode(str(body.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        return jsonify(error="the upload is not valid base64"), 400
    if not raw:
        return jsonify(error="the file is empty"), 400
    folder = outputs_for(COMPONENT, PROFILER_UPLOADS)
    folder.mkdir(parents=True, exist_ok=True)
    stem = "".join(ch if ch.isalnum() or ch in "-._" else "-" for ch in Path(filename).stem).strip("-.")[:80]
    name = f"{uuid.uuid4().hex}-{stem or 'repo_metrics'}{suffix}"
    path = folder / name
    path.write_bytes(raw)
    try:
        rows = check_report.load_repo_metrics(path)
    except MigrationError as exc:
        path.unlink(missing_ok=True)
        return jsonify(error=str(exc)), 400
    targets = {p: check_report.targets_from_repo_metrics(rows, p) for p in ("github", "gitlab", "bitbucket")}
    return jsonify(upload=name, filename=filename, rows=len(rows), targets=targets)


@app.post("/api/user-input")
def user_input_upload():
    """One upload box for both optional inputs. JSON body {filename, data: base64}; the server decides from the
    content whether it is the Codebase Profiler output or the repo-metrics output (never from the name) and answers
    like /api/profiler or /api/repo-metrics, plus `kind` ("profiler" | "repo_metrics")."""
    body = _body()
    filename = os.path.basename(str(body.get("filename") or "").replace("\\", "/")).strip()
    try:
        raw = base64.b64decode(str(body.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        return jsonify(error="the upload is not valid base64"), 400
    folder = outputs_for(COMPONENT, PROFILER_UPLOADS)
    stem = "".join(ch if ch.isalnum() or ch in "-._" else "-" for ch in Path(filename).stem).strip("-.")[:80]
    try:
        kind, path, rows = check_report.detect_user_input(raw, folder, f"{uuid.uuid4().hex}-{stem or 'input'}")
    except MigrationError as exc:
        return jsonify(error=str(exc)), 400
    to_targets = (check_report.targets_from_profiler if kind == "profiler"
                  else check_report.targets_from_repo_metrics)
    targets = {p: to_targets(rows, p) for p in ("github", "gitlab", "bitbucket")}
    return jsonify(kind=kind, upload=path.name, filename=filename, rows=len(rows), targets=targets)


@app.get("/api/archive-zip/<run>")
def archive_zip(run: str):
    """The whole run as a zip of zips: one zip per target (archive, for-check CSV
    and extras) plus run-files.zip. Built in a temp file, removed once sent."""
    path = _run_root(run)
    try:
        built = bundle.build(path)
    except MigrationError as exc:
        status = 404 if "nothing to download" in str(exc) else 507
        return jsonify(error=brief_error(exc)), status
    return _send_temp(built, f"{run}.zip")


def _send_temp(built: Path, filename: str) -> Response:
    """Stream a temp file as a zip download and remove it afterwards."""
    size = built.stat().st_size

    def stream():
        # a generator's `finally` runs when it is exhausted *and* when the client
        # disconnects (the server closes it); `send_file`'s close hook does not
        # fire for direct-passthrough responses, which would leak the temp file
        try:
            with built.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    yield chunk
        finally:
            built.unlink(missing_ok=True)

    response = Response(stream(), mimetype="application/zip")
    response.headers.set("Content-Disposition", "attachment", filename=filename)
    response.headers["Content-Length"] = str(size)
    return response


@app.get("/api/archive-bundle/<run>")
def archive_bundles(run: str):
    """Names of the standalone per-repo bundles (and run-files.zip) for a run."""
    path = _run_root(run)
    return jsonify(bundles=bundle.names(path), by_archive=bundle.by_archive(path))


@app.get("/api/archive-bundle/<run>/<name>")
def archive_bundle(run: str, name: str):
    """One target's bundle on its own: byte-for-byte the `<target>.zip` that sits
    inside the combined download. `name` must be one the run's plan produced, so it
    can never be used to reach another file."""
    path = _run_root(run)
    if name not in bundle.names(path):
        abort(404)
    try:
        built = bundle.build_one(path, name)
    except MigrationError as exc:
        return jsonify(error=brief_error(exc)), 507
    return _send_temp(built, name)


def main() -> int:
    parser = argparse.ArgumentParser(description="Migration downloader web UI")
    parser.add_argument("--host", default=os.environ.get("MD_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MD_PORT", 8765)))
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    restored = jobstore.load_from_disk()
    print(f"migration-downloader UI  →  http://{args.host}:{args.port}")
    print(f"env file    : {ENV_FILE}")
    print(f"outputs dir : {outputs_for(COMPONENT)}")
    if restored:
        print(f"restored {restored} job record(s) from disk")
    if not args.debug:
        try:
            from waitress import serve
        except ImportError:         # bare checkout without the requirements installed
            serve = None
        if serve:
            # one process on purpose: job state lives in this process's memory
            serve(app, host=args.host, port=args.port, threads=8)
            return 0
    # use_reloader off: the reloader's second process would double every job
    app.run(host=args.host, port=args.port, debug=args.debug,
            threaded=True, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
