"""Bitbucket Cloud: the commit-level extras, read from the git mirror instead of the API.

Bitbucket allows about 1,000 API calls an hour per account, and a git clone costs none of them. The mirror
(`<workspace>-<repo>.tar.gz`, holding `<repo>.git/`) already contains every commit, ref and diff, so the commit list, the
refs, the per-commit diffstat and the per-commit patches are rebuilt from it locally, at zero API cost.

What git cannot know stays on the API: build statuses, pull requests, pipelines, hooks, branch restrictions. One field is
lost in the move: the API's `author.user` (the Bitbucket account behind an author). The git author name and email are
kept instead; see AUTHOR_NOTE.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Dict, List, Optional

from migration_api import MigrationError

AUTHOR_NOTE = ("author.user (the Bitbucket account) is not in git: only the author name and email recorded in the "
               "commit are kept")
GIT_LOCAL_TIMEOUT = 3600
_HASH = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_RS, _US = "\x1e", "\x1f"          # record / unit separators: cannot appear in a name, an email or a hash


def _git(bare: Path, args: List[str], stdin: Optional[bytes] = None) -> bytes:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C", GIT_CONFIG_NOSYSTEM="1")
    try:
        proc = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(bare), *args], input=stdin, env=env,
                              capture_output=True, timeout=GIT_LOCAL_TIMEOUT)
    except FileNotFoundError:
        raise MigrationError("git is not installed or not on PATH") from None
    except subprocess.TimeoutExpired:
        raise MigrationError(f"git {args[0]} timed out after {GIT_LOCAL_TIMEOUT}s") from None
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise MigrationError(f"git {args[0]} failed: {err[-1] if err else proc.returncode}")
    return proc.stdout


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


# ── the mirror on disk ───────────────────────────────────────────────────────────────────────────────────────────────


def extract_mirror(archive: Path, work: Path) -> Path:
    """Unpack `<ws>-<repo>.tar.gz` into `work` and return the bare repository inside it."""
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    root = work.resolve()
    with tarfile.open(archive, "r:*") as tar:
        for member in tar.getmembers():
            target = (root / member.name).resolve()
            if root != target and root not in target.parents:
                raise MigrationError(f"{archive.name}: '{member.name}' would unpack outside its folder")
            if member.issym() or member.islnk():
                raise MigrationError(f"{archive.name}: '{member.name}' is a link; not unpacking it")
            tar.extract(member, root, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    repos = [p for p in root.iterdir() if p.is_dir() and (p / "HEAD").is_file()]
    if len(repos) != 1:
        raise MigrationError(f"{archive.name}: expected one bare repository inside, found {len(repos)}")
    return repos[0]


# ── refs ─────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _utc(iso: str) -> str:
    """An ISO-8601 date with its own offset -> the same instant in UTC, written as the API does."""
    from datetime import datetime, timezone
    try:
        return datetime.fromisoformat(iso).astimezone(timezone.utc).isoformat()
    except ValueError:
        return iso


def refs(bare: Path) -> List[dict]:
    """Every ref in the mirror: branches, tags (annotated ones resolved to the commit), and anything else Bitbucket keeps
    (a refs/pull-requests or refs/notes namespace would show up as type "other")."""
    fmt = _US.join(["%(refname)", "%(objectname)", "%(objecttype)", "%(*objectname)", "%(*objecttype)",
                    "%(taggername)", "%(taggeremail)", "%(creatordate:iso-strict)", "%(subject)"]) + _RS
    out: List[dict] = []
    for rec in _text(_git(bare, ["for-each-ref", f"--format={fmt}"])).split(_RS):
        rec = rec.strip("\n")
        if not rec:
            continue
        ref, obj, otype, peeled, ptype, tagger, temail, date, subject = rec.split(_US)
        commit = peeled if otype == "tag" else obj
        kind = "branch" if ref.startswith("refs/heads/") else "tag" if ref.startswith("refs/tags/") else "other"
        name = ref.split("/", 2)[2] if ref.count("/") >= 2 and kind != "other" else ref
        item = {"type": kind, "name": name, "ref": ref,
                "target": {"type": "commit" if (ptype or otype) == "commit" else (ptype or otype), "hash": commit}}
        if otype == "tag":
            item["tag_object"] = obj
            item["tagger"] = {"name": tagger, "email": temail.strip("<>"), "date": _utc(date) if date else ""}
            item["message"] = subject
        out.append(item)
    out.sort(key=lambda r: (r["type"], r["name"]))
    return out


# ── commits ──────────────────────────────────────────────────────────────────────────────────────────────────────────


def commits(bare: Path) -> List[dict]:
    """Every commit reachable from any ref, newest first, with the fields the API's commit listing carries."""
    fmt = _US.join(["%H", "%P", "%an", "%ae", "%aI", "%cn", "%ce", "%cI", "%B"]) + _RS
    raw = _text(_git(bare, ["log", "--all", "--date-order", f"--format={fmt}"]))
    out: List[dict] = []
    for rec in raw.split(_RS):
        rec = rec.lstrip("\n")
        if not rec:
            continue
        h, parents, an, ae, ad, cn, ce, cd, body = rec.split(_US, 8)
        out.append({
            "type": "commit", "hash": h, "date": _utc(ad), "message": body,
            "parents": [{"hash": p, "type": "commit"} for p in parents.split()],
            "author": {"raw": f"{an} <{ae}>", "name": an, "email": ae, "date": ad},
            "committer": {"raw": f"{cn} <{ce}>", "name": cn, "email": ce, "date": cd},
            "source": "git"})
    return out


# ── diffstat ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_STATUS = {"A": "added", "M": "modified", "D": "removed", "R": "renamed", "C": "copied", "T": "type_changed"}


def _tokens(raw: bytes) -> List[str]:
    return [_text(t) for t in raw.split(b"\0")]


def _name_status(raw: bytes) -> Dict[str, list]:
    """`git diff-tree --stdin -z --name-status`: `<sha>\\0` then `<status>\\0<path>\\0[<new path>\\0]` per file."""
    out: Dict[str, list] = {}
    toks, i, cur = _tokens(raw), 0, None
    while i < len(toks):
        t = toks[i]
        if _HASH.match(t):
            cur = out.setdefault(t, [])
            i += 1
        elif t and cur is not None:
            letter = t[0]
            if letter in "RC":
                cur.append((letter, toks[i + 1], toks[i + 2]))
                i += 3
            else:
                cur.append((letter, toks[i + 1], toks[i + 1]))
                i += 2
        else:
            i += 1
    return out


def _numstat(raw: bytes) -> Dict[str, list]:
    """`git diff-tree --stdin -z --numstat`: `<sha>\\0` then `<added>\\t<removed>\\t<path>\\0`, a rename being
    `<added>\\t<removed>\\t\\0<old>\\0<new>\\0`. A binary file counts `-`."""
    out: Dict[str, list] = {}
    toks, i, cur = _tokens(raw), 0, None
    while i < len(toks):
        t = toks[i]
        if _HASH.match(t):
            cur = out.setdefault(t, [])
            i += 1
        elif "\t" in t and cur is not None:
            added, removed, path = t.split("\t", 2)
            if path == "":                                  # rename or copy: old and new path follow
                path = toks[i + 2]
                i += 3
            else:
                i += 1
            binary = added == "-"
            cur.append((0 if binary else int(added), 0 if binary else int(removed), binary))
        else:
            i += 1
    return out


def _first_parents(bare: Path) -> Dict[str, str]:
    """commit -> its first parent ("" for a root commit), for every commit reachable from any ref."""
    out: Dict[str, str] = {}
    for line in _text(_git(bare, ["rev-list", "--all", "--parents"])).splitlines():
        parts = line.split()
        if parts:
            out[parts[0]] = parts[1] if len(parts) > 1 else ""
    return out


def diffstat(bare: Path, hashes: List[str]) -> Dict[str, list]:
    """Per commit, the files it changed and the lines added and removed, as the API's diffstat lists them.

    Every commit is compared with its FIRST parent (a root commit with the empty tree), which is what the API does. It is
    spelled out as `<commit> <first parent>` lines because `git diff-tree -m --first-parent` does not hold: it prints the
    diff against every parent and a merge's second-parent diff would be mixed in. A merge whose tree equals its first
    parent's (a merge that brought nothing new) has an empty diffstat, as in the API.
    """
    if not hashes:
        return {}
    parents = _first_parents(bare)
    stdin = "".join(f"{h} {parents[h]}\n" if parents.get(h) else f"{h}\n" for h in hashes).encode()
    base = ["diff-tree", "--stdin", "--root", "-r", "-M", "-z"]
    status = _name_status(_git(bare, base + ["--name-status"], stdin))
    counts = _numstat(_git(bare, base + ["--numstat"], stdin))
    out: Dict[str, list] = {}
    for h in hashes:
        files, nums = status.get(h, []), counts.get(h, [])
        if len(files) != len(nums):
            raise MigrationError(f"commit {h[:10]}: git listed {len(files)} files but {len(nums)} line counts")
        entries = []
        for (letter, old, new), (added, removed, binary) in zip(files, nums):
            entry = {"type": "diffstat", "status": _STATUS.get(letter, letter), "lines_added": added,
                     "lines_removed": removed,
                     "old": None if letter == "A" else {"path": old, "type": "commit_file"},
                     "new": None if letter == "D" else {"path": new, "type": "commit_file"}}
            if binary:
                entry["binary"] = True
            entries.append(entry)
        out[h] = entries
    return out


# ── patches ──────────────────────────────────────────────────────────────────────────────────────────────────────────


def patch_bytes(bare: Path, sha: str) -> bytes:
    """The commit as mail-format patches, the same text the API's /patch/<sha> returns.

    A normal commit is its own single patch. A merge is not: the API answers with the series of commits the merge brought
    in, `git format-patch <first parent>..<merge>` (`[PATCH 1/2]` ...), which is empty when it brought in nothing new.
    (`git format-patch -1 <merge>` is no help: it silently prints the nearest non-merge ancestor instead.)
    """
    parents = _text(_git(bare, ["rev-list", "--parents", "-n", "1", sha])).split()[1:]
    if len(parents) > 1:
        return _git(bare, ["format-patch", "--stdout", "--no-signature", f"{parents[0]}..{sha}"])
    out = _git(bare, ["format-patch", "--stdout", "-1", "--no-signature", "--root", sha])
    if not out.startswith(f"From {sha} ".encode()):
        raise MigrationError(f"git produced the patch of another commit for {sha[:10]}")
    return out
