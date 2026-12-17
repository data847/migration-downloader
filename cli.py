#!/usr/bin/env python
"""Headless equivalent of the UI — same flow, scriptable.

  ./.venv/bin/python cli.py github google/guava TEST_ORG/guava   # personal + org repos mixed
  ./.venv/bin/python cli.py github --scope user  google/guava
  ./.venv/bin/python cli.py github --scope org --org TEST_ORG guava
  ./.venv/bin/python cli.py gitlab google/guava --poll-interval 20
  ./.venv/bin/python cli.py github --file github_repos.txt
  ./.venv/bin/python cli.py github org/repo --extras all            # + wikis, CI, alerts, hooks…
  ./.venv/bin/python cli.py bitbucket ws/repo                       # Cloud: archive + every extra (opt out below)
  ./.venv/bin/python cli.py bitbucket ws/repo --skip-extras commit-comments,test-reports
  ./.venv/bin/python cli.py bitbucket ws/repo --extras none         # the archive alone
  ./.venv/bin/python cli.py github org/repo --per-repo-bundles      # + standalone <target>.zip per repo
  ./.venv/bin/python cli.py codecommit my-repo --extras all         # AWS CodeCommit (AKIA…:secret token)
  ./.venv/bin/python cli.py bitbucket-dc PROJ/repo --api-base https://bb.example.com
  ./.venv/bin/python cli.py github --profiler summary.csv           # every profiled repo + check-report.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import bootstrap  # noqa: F401  (sets sys.path)

import bundle  # noqa: E402
from migration_api import MigrationError  # noqa: E402
from runner import PROVIDERS, JobSpec, run_job  # noqa: E402
from supplementary import HEAVY, REGISTRY  # noqa: E402


def _extras(args) -> list:
    """Bitbucket Cloud: every extra unless --extras names a set (`none` for the archive alone). GitHub and GitLab keep
    their archive-only default."""
    named = [e.strip() for e in args.extras.split(",") if e.strip()]
    if [n.lower() for n in named] == ["none"]:
        return []
    if not named and args.provider == "bitbucket":
        return ["everything"]
    return named


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("provider", choices=sorted(PROVIDERS))
    p.add_argument("targets", nargs="*", help="owner/repo, bare repo name (org scope) or namespace/project")
    p.add_argument("--file", type=Path, help="read targets from a file, one per line")
    p.add_argument("--scope", choices=["auto", "user", "org"], default="auto",
                   help="GitHub only. auto: owner/repo targets, personal vs org decided by owner")
    p.add_argument("--org", default="", help="GitHub organization (with --scope org)")
    p.add_argument("--token", default="", help="PAT; default: from .env")
    p.add_argument("--api-base", default="", help="GitHub Enterprise / self-hosted GitLab base URL")
    p.add_argument("--api-version", default="", help="X-GitHub-Api-Version override")
    p.add_argument("--poll-interval", type=int, default=15)
    p.add_argument("--timeout", type=int, default=3600)
    p.add_argument("--run-name", default="", help="output subdirectory name")
    p.add_argument("--lock-repositories", action="store_true")
    p.add_argument("--single-archive", action="store_true", help="GitHub: one migration for all repos")
    p.add_argument("--no-checksum", action="store_true")
    p.add_argument("--concurrency", type=int, default=1, help="GitLab: projects exported in parallel (default 1)")
    p.add_argument("--resume", action="store_true",
                   help="skip targets already downloaded into --run-name's folder")
    p.add_argument("--no-for-check", action="store_true",
                   help="do not write <archive>.for-check.csv (source-side counts/refs/file list for Garmr)")
    p.add_argument("--no-mirror", action="store_true",
                   help="Bitbucket Cloud: skip the git clone --mirror of each repo (its full history, packed as "
                        "<workspace>-<repo>.tar.gz); on by default")
    p.add_argument("--per-repo-bundles", action="store_true",
                   help="after the run, also write each target's standalone <target>.zip (archive + "
                        "for-check + extras) and run-files.zip into the run folder; originals untouched")
    p.add_argument("--extras", default="",
                   help="comma list of supplementary collectors, or all (light ones) / everything; "
                        "see --list-extras")
    p.add_argument("--skip-extras", default="",
                   help="comma list of collectors to leave out of --extras (opt out); Bitbucket runs everything "
                        "unless told otherwise")
    p.add_argument("--list-extras", action="store_true", help="print collector names per provider and exit")
    p.add_argument("--max-items", type=int, default=0,
                   help="cap on items collected per listing for extras (default 0 = no limit)")
    p.add_argument("--exclude", default="",
                   help="GitHub: comma list of metadata,git_data,attachments,releases,owner_projects")
    p.add_argument("--org-metadata-only", action="store_true", help="GitHub org scope")
    p.add_argument("--unlock-repos", action="store_true",
                   help="GitHub: unlock repos after download (needs --lock-repositories)")
    p.add_argument("--delete-archive", action="store_true",
                   help="GitHub: delete the archive from GitHub after download (irreversible)")
    p.add_argument("--upload-url", default="", help="GitLab: have GitLab upload the export here")
    p.add_argument("--upload-method", default="", choices=["", "PUT", "POST"])
    p.add_argument("--description", default="", help="GitLab export description")
    p.add_argument("--dc-action", default="export", choices=["export", "preview", "cancel", "none"],
                   help="bitbucket-dc export job action")
    p.add_argument("--dc-job-id", default="", help="bitbucket-dc job to cancel")
    p.add_argument("--profiler", type=Path, default=None,
                   help="Codebase Profiler output (summary.csv, summary.xlsx or its .zip) to check every archive "
                        "against in check-report.json; with no targets, every repo in it is migrated")
    p.add_argument("--repo-metrics", type=Path, default=None,
                   help="lh2-tech/repo-metrics output (repo_metrics.csv, repo_metrics_detailed.csv or "
                        "repo_metrics.jsonl) to compare against in check-report.json; may be combined with "
                        "--profiler; with no targets, every repo in it is migrated")
    p.add_argument("--match", choices=["auto", "profiler", "repo-metrics", "both", "none"], default="auto",
                   help="what the check matches against: the --profiler output, the --repo-metrics output, both, or none "
                        "(ignore them; all metrics are still computed). auto (default) uses whichever was supplied")
    p.add_argument("--loc-tolerance", type=float, default=5.0,
                   help="check-report: migration LOC may be this %% below the profiler's loc (default 5)")
    p.add_argument("--pr-tolerance", type=float, default=5.0,
                   help="check-report: merged PRs may be this %% below the profiler's merged_prs (default 5)")
    args = p.parse_args(argv)
    if args.resume and not args.run_name:
        p.error("--resume needs --run-name, the output folder of the run to continue")

    if args.list_extras:
        for provider, names in sorted(REGISTRY.items()):
            print(f"{provider}:")
            for name in sorted(names):
                print(f"  {name}{'  (heavy)' if name in HEAVY.get(provider, set()) else ''}")
        return 0

    targets = list(args.targets)
    if args.file:
        targets += [l.strip() for l in args.file.read_text().splitlines()
                    if l.strip() and not l.startswith("#")]

    spec = JobSpec(
        provider=args.provider,
        scope=args.scope,
        org=args.org,
        targets=targets,
        token=args.token,
        api_base=args.api_base,
        api_version=args.api_version,
        lock_repositories=args.lock_repositories,
        single_archive=args.single_archive,
        poll_interval=args.poll_interval,
        timeout=args.timeout,
        verify_checksum=not args.no_checksum,
        run_name=args.run_name,
        skip_done=args.resume,
        concurrency=max(1, min(16, args.concurrency)),
        for_check=not args.no_for_check,
        extras=_extras(args),
        skip_extras=[e.strip() for e in args.skip_extras.split(",") if e.strip()],
        max_items=args.max_items,
        exclude=[e for e in args.exclude.split(",") if e.strip()],
        org_metadata_only=args.org_metadata_only,
        unlock_repos=args.unlock_repos,
        delete_archive=args.delete_archive,
        upload_url=args.upload_url,
        upload_method=args.upload_method,
        description=args.description,
        dc_action=args.dc_action,
        dc_job_id=args.dc_job_id,
        mirror=not args.no_mirror,
        profiler_path=str(args.profiler.expanduser().resolve()) if args.profiler else "",
        repo_metrics_path=str(args.repo_metrics.expanduser().resolve()) if args.repo_metrics else "",
        match=args.match,
        loc_tolerance_pct=args.loc_tolerance,
        pr_tolerance_pct=args.pr_tolerance,
    )
    try:
        manifest = run_job(spec, log=print)
    except MigrationError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 2
    code = 0 if manifest["failed"] == 0 else 1
    if args.per_repo_bundles:
        print("")
        print("per-repo bundles:")
        try:
            _written, _same, conflicts = bundle.write_all(Path(manifest["output_dir"]), log=print)
        except (MigrationError, OSError) as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            return 2
        if conflicts:
            return code or 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())
