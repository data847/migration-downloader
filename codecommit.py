"""AWS CodeCommit: the full git history by `git clone --mirror`, plus the review data only the API has.

CodeCommit has no export archive (like Bitbucket Cloud), so each repo comes from git and the rest is read-only API calls.
Nothing here writes to a repository. AWS closed CodeCommit to new customers in July 2024; existing accounts still work.

Token (one string, so the UI and CLI need no extra fields):
  AKIA…:<secret>[:<session token>]   AWS access keys (an IAM user's, or temporary ASIA… ones). Git is signed with SigV4
                                     (what `git-remote-codecommit` does) and the API calls are signed the same way, so
                                     everything works: browse, mirror and every extra.
  <username>:<password>              the IAM user's "HTTPS Git credentials". Git works, so the mirror does; the REST API
                                     does not accept them, so browse and the API extras are unavailable.
Region comes from --api-base (https://codecommit.<region>.amazonaws.com), else AWS_REGION / AWS_DEFAULT_REGION, else
us-east-1. A target is the repository name. Credentials go through git's environment, never the URL or argv.

SigV4 is done with the standard library (no boto3). It follows AWS's published algorithm, and the git password format of
git-remote-codecommit, but has only been tested offline against known-answer vectors, never against a live account.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import shutil
import tarfile
import urllib.parse
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import bitbucket_git
import supplementary
from migration_api import MigrationError, _json_request, safe_name
from supplementary import Ctx, collector

SERVICE = "codecommit"
DEFAULT_REGION = "us-east-1"
TARGET_PREFIX = "CodeCommit_20150413"
_KEY_ID = re.compile(r"^(?:AKIA|ASIA|AIDA)[A-Z0-9]{16}$")
_REPO = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
BROWSE_PAGE = 100


# ── credentials + region ─────────────────────────────────────────────────────

def parse_token(token: str) -> dict:
    """{'kind': 'keys', key_id, secret, session} or {'kind': 'git', user, password}."""
    parts = token.strip().split(":")
    if len(parts) >= 2 and _KEY_ID.match(parts[0]):
        return {"kind": "keys", "key_id": parts[0], "secret": parts[1], "session": ":".join(parts[2:])}
    if len(parts) == 2 and parts[0] and parts[1]:
        return {"kind": "git", "user": parts[0], "password": parts[1]}
    raise MigrationError("a CodeCommit token is AKIA…:<secret key>[:<session token>] (AWS access keys) or "
                         "<username>:<password> (IAM HTTPS Git credentials)")


def region_of(api_base: str = "") -> str:
    """Region from codecommit.<region>.amazonaws.com (or git-codecommit.<region>…), else the environment, else us-east-1."""
    host = urllib.parse.urlparse(api_base).hostname or "" if api_base else ""
    m = re.match(r"^(?:git-)?codecommit(?:-fips)?\.([a-z0-9-]+)\.amazonaws\.com(?:\.cn)?$", host)
    if m:
        return m.group(1)
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or DEFAULT_REGION


def api_host(region: str) -> str:
    return f"codecommit.{region}.amazonaws.com" + (".cn" if region.startswith("cn-") else "")


def git_host(region: str) -> str:
    return f"git-codecommit.{region}.amazonaws.com" + (".cn" if region.startswith("cn-") else "")


def normalise(target: str) -> str:
    """A repo name, from a name, a clone URL (https://git-codecommit.<r>.amazonaws.com/v1/repos/<name>) or grc://."""
    target = target.strip().strip("/")
    if target.startswith(("http://", "https://")):
        target = urllib.parse.urlparse(target).path.strip("/")
    elif target.startswith(("grc://", "codecommit::")):
        target = target.split("/")[-1].split("::")[-1]
    if target.startswith("v1/repos/"):
        target = target[len("v1/repos/"):]
    return target[:-4] if target.endswith(".git") else target


def _check_repo(name: str) -> str:
    if not _REPO.match(name):
        raise MigrationError(f"'{name[:80]}' is not a CodeCommit repository name (letters, digits, . _ -)")
    return name


# ── SigV4 ────────────────────────────────────────────────────────────────────

def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def signing_key(secret: str, date: str, region: str, service: str = SERVICE) -> bytes:
    k = _hmac(("AWS4" + secret).encode(), date)
    return _hmac(_hmac(_hmac(k, region), service), "aws4_request")


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)


def sign_api(creds: dict, region: str, body: str, target: str, now: Optional[_dt.datetime] = None) -> dict:
    """Headers for one CodeCommit JSON-1.1 POST, signed with SigV4."""
    now = now or _now()
    stamp, date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    host = api_host(region)
    headers = {"content-type": "application/x-amz-json-1.1", "host": host, "x-amz-date": stamp,
               "x-amz-target": f"{TARGET_PREFIX}.{target}"}
    if creds.get("session"):
        headers["x-amz-security-token"] = creds["session"]
    names = sorted(headers)
    canonical = "\n".join(["POST", "/", "", "".join(f"{n}:{headers[n].strip()}\n" for n in names), ";".join(names),
                           hashlib.sha256(body.encode()).hexdigest()])
    scope = f"{date}/{region}/{SERVICE}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    sig = hmac.new(signing_key(creds["secret"], date, region), to_sign.encode(), hashlib.sha256).hexdigest()
    out = {k: v for k, v in headers.items() if k != "host"}
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={creds['key_id']}/{scope}, "
                            f"SignedHeaders={';'.join(names)}, Signature={sig}")
    out["User-Agent"] = "DataLabs-migration-downloader"
    return out


def git_password(creds: dict, region: str, repo: str, now: Optional[_dt.datetime] = None) -> Tuple[str, str]:
    """(username, password) for git over HTTPS signed with SigV4, as git-remote-codecommit builds them. The password is
    `<timestamp>Z<signature>`; the timestamp is signed WITHOUT its Z (checked against the AWS CLI) but sent with it. It is only accepted for a few minutes, so it is made right before each git command."""
    now = now or _now()
    stamp, date = now.strftime("%Y%m%dT%H%M%S"), now.strftime("%Y%m%d")
    path = f"/v1/repos/{repo}"
    canonical = f"GIT\n{path}\n\nhost:{git_host(region)}\n\nhost\n"
    scope = f"{date}/{region}/{SERVICE}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    sig = hmac.new(signing_key(creds["secret"], date, region), to_sign.encode(), hashlib.sha256).hexdigest()
    user = creds["key_id"] + (f"%{creds['session']}" if creds.get("session") else "")
    return user, f"{stamp}Z{sig}"


def git_auth(token: str, region: str, repo: str) -> Tuple[str, str]:
    creds = parse_token(token)
    if creds["kind"] == "git":
        return creds["user"], creds["password"]
    return git_password(creds, region, repo)


def clone_url(region: str, repo: str) -> str:
    return f"https://{git_host(region)}/v1/repos/{urllib.parse.quote(_check_repo(repo))}"


# ── API ──────────────────────────────────────────────────────────────────────

def call(token: str, region: str, action: str, params: Optional[dict] = None):
    """One signed API call; returns the decoded JSON body, or raises MigrationError."""
    creds = parse_token(token)
    if creds["kind"] != "keys":
        raise MigrationError("the CodeCommit API needs AWS access keys (AKIA…:secret); HTTPS Git credentials only work "
                             "for git, so the mirror runs but browse and the API extras are unavailable")
    body = json.dumps(params or {})
    headers = sign_api(creds, region, body, action)
    status, data = _json_request(f"https://{api_host(region)}/", method="POST", headers=headers, payload=json.loads(body))
    return data if data is not None else {}


def _listing(token: str, region: str, action: str, key: str, params: Optional[dict] = None, cap: int = 0) -> list:
    items, params = [], dict(params or {})
    while True:
        data = call(token, region, action, params)
        items.extend(data.get(key, []))
        nxt = data.get("nextToken")
        if cap and len(items) >= cap:
            return items[:cap]
        if not nxt:
            return items
        params["nextToken"] = nxt


def repos_page(token: str, page: int = 1, api_base: str = "") -> dict:
    """The repositories in the region, by name (the API pages by token; the picker gets them in one go)."""
    region = region_of(api_base)
    repos = _listing(token, region, "ListRepositories", "repositories", {"sortBy": "repositoryName"})
    return {"items": [{"target": r["repositoryName"], "label": r["repositoryName"], "private": True, "archived": False,
                       "size_kb": 0, "updated": ""} for r in repos if r.get("repositoryName")],
            "has_more": False,
            "notes": [f"region {region}: repositories in other regions need --api-base "
                      f"https://codecommit.<region>.amazonaws.com"]}


# ── the mirror ───────────────────────────────────────────────────────────────

def mirror_archive(target: str, token: str, api_base: str, dest_dir: Path, log: Callable[[str], None]) -> Path:
    """Clone target with --mirror and pack it as dest_dir/<target>.tar.gz holding <target>.git/ (.part, then renamed)."""
    region = region_of(api_base)
    url = supplementary.http_url(clone_url(region, target))
    work = dest_dir / ".mirror-work" / safe_name(target)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    bare = work / f"{safe_name(target)}.git"
    try:
        user, password = git_auth(token, region, target)
        log(f"  git clone --mirror {url}")
        proc = supplementary.run_git(["clone", "--mirror", "--", url, str(bare)],
                                     env=supplementary.git_env(user, password))
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            hint = ""
            low = " ".join(err).lower()
            if any(w in low for w in ("403", "401", "authentication", "not found", "denied")):
                hint = (" (check the credentials can GitPull this repo, and the region: this run used "
                        f"{region})")
            raise MigrationError(f"git clone --mirror failed: {err[-1] if err else proc.returncode}{hint}")
        dest = dest_dir / f"{safe_name(target)}.tar.gz"
        part = dest.with_name(dest.name + ".part")
        with tarfile.open(part, "w:gz", compresslevel=1) as tar:
            tar.add(bare, arcname=bare.name)
        part.replace(dest)
        return dest
    finally:
        shutil.rmtree(work, ignore_errors=True)
        try:
            (dest_dir / ".mirror-work").rmdir()
        except OSError:
            pass


# ── collectors ───────────────────────────────────────────────────────────────

def _region(ctx: Ctx) -> str:
    return region_of(ctx.api_base)


def _api(ctx: Ctx, action: str, params: Optional[dict] = None):
    ctx.check_cancelled()
    try:
        return call(ctx.token, _region(ctx), action, params)
    except MigrationError as exc:
        # CodeCommit answers a missing thing with a 400 and an __type like RepositoryDoesNotExistException
        raise MigrationError(str(exc)) from None


def _list(ctx: Ctx, action: str, key: str, params: Optional[dict] = None) -> list:
    items = _listing(ctx.token, _region(ctx), action, key, params, cap=ctx.max_items)
    if ctx.max_items and len(items) >= ctx.max_items:
        ctx.truncate(action)
    return items


@collector("codecommit", "repo-metadata")
def cc_repo_metadata(ctx):
    return [ctx.save_json("repo-metadata", _api(ctx, "GetRepository", {"repositoryName": ctx.target}))]


@collector("codecommit", "branches")
def cc_branches(ctx):
    names = _list(ctx, "ListBranches", "branches", {"repositoryName": ctx.target})
    out = []
    for name in names:
        try:
            out.append(_api(ctx, "GetBranch", {"repositoryName": ctx.target, "branchName": name}).get("branch", {}))
        except MigrationError as exc:
            ctx.item_error(f"branch {name}", exc)
    return [ctx.save_json("branches", {"default": _default_branch(ctx), "branches": out})]


def _default_branch(ctx: Ctx) -> str:
    try:
        return _api(ctx, "GetRepository", {"repositoryName": ctx.target}).get("repositoryMetadata", {}).get("defaultBranch", "")
    except MigrationError:
        return ""


@collector("codecommit", "pullrequests")
def cc_pullrequests(ctx):
    ids = []
    for status in ("OPEN", "CLOSED"):
        ids += _list(ctx, "ListPullRequests", "pullRequestIds", {"repositoryName": ctx.target, "pullRequestStatus": status})
    prs = []
    for pid in ids:
        try:
            prs.append(_api(ctx, "GetPullRequest", {"pullRequestId": pid}).get("pullRequest", {}))
        except MigrationError as exc:
            ctx.item_error(f"pull request {pid}", exc)
    return [ctx.save_json("pullrequests", prs)]


@collector("codecommit", "pr-comments")
def cc_pr_comments(ctx):
    ids = []
    for status in ("OPEN", "CLOSED"):
        ids += _list(ctx, "ListPullRequests", "pullRequestIds", {"repositoryName": ctx.target, "pullRequestStatus": status})
    out = {}
    for pid in ids:
        try:
            out[pid] = _listing(ctx.token, _region(ctx), "GetCommentsForPullRequest", "commentsForPullRequestData",
                                {"pullRequestId": pid, "repositoryName": ctx.target}, cap=ctx.max_items)
        except MigrationError as exc:
            ctx.item_error(f"comments of pull request {pid}", exc)
    return [ctx.save_json("pr-comments", out)]


@collector("codecommit", "approval-rules")
def cc_approval_rules(ctx):
    names = _list(ctx, "ListAssociatedApprovalRuleTemplatesForRepository", "approvalRuleTemplateNames",
                  {"repositoryName": ctx.target})
    rules = []
    for name in names:
        try:
            rules.append(_api(ctx, "GetApprovalRuleTemplate", {"approvalRuleTemplateName": name})
                         .get("approvalRuleTemplate", {}))
        except MigrationError as exc:
            ctx.item_error(f"approval rule template {name}", exc)
    return [ctx.save_json("approval-rules", rules)]


@collector("codecommit", "triggers")
def cc_triggers(ctx):
    return [ctx.save_json("triggers", _api(ctx, "GetRepositoryTriggers", {"repositoryName": ctx.target}))]


@collector("codecommit", "tags")
def cc_tags(ctx):
    arn = _api(ctx, "GetRepository", {"repositoryName": ctx.target}).get("repositoryMetadata", {}).get("Arn", "")
    return [ctx.save_json("tags", _api(ctx, "ListTagsForResource", {"resourceArn": arn}))]


# Commit-level data is read from the mirror the run already made, at no API cost (same as Bitbucket Cloud).
def _bare(ctx: Ctx) -> Path:
    cfg = ctx.shared.get("cc_git")
    if not cfg or not cfg.get("use"):
        raise MigrationError("refs and commits are read from the git mirror: run with the mirror on")
    bare = cfg["bare"].get(ctx.target)
    if bare is None:
        archive = Path(cfg["dest_dir"]) / f"{safe_name(ctx.target)}.tar.gz"
        if not archive.is_file():
            raise MigrationError(f"no git mirror of {ctx.target} to read ({archive.name} is missing: the clone failed "
                                 f"or was skipped)")
        bare = cfg["bare"][ctx.target] = bitbucket_git.extract_mirror(
            archive, Path(cfg["dest_dir"]) / ".git-work" / safe_name(ctx.target))
    return bare


def release_git(shared: dict, target: str) -> None:
    cfg = shared.get("cc_git")
    if cfg and cfg["bare"].pop(target, None) is not None:
        shutil.rmtree(Path(cfg["dest_dir"]) / ".git-work" / safe_name(target), ignore_errors=True)


@collector("codecommit", "refs")
def cc_refs(ctx):
    return [ctx.save_json("refs", bitbucket_git.refs(_bare(ctx)))]


@collector("codecommit", "commits")
def cc_commits(ctx):
    items = bitbucket_git.commits(_bare(ctx))
    if ctx.max_items and len(items) > ctx.max_items:
        ctx.truncate("commits")
        items = items[:ctx.max_items]
    return [ctx.save_json("commits", items)]
