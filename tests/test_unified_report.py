"""check-report.json schema 2: ids, metrics, source arrays, repo-metrics input, id matching."""
import json
import shutil
import tarfile
from pathlib import Path

import pytest

import check_report as cr
import repo_id
from test_check_report import (add_json, bitbucket_archive, fake_scc, git, github_archive, make_repo, report,
                               repos_by_name, write_profiler)

SLIM = ("Repo,Logical LOC (excludes blanks & comments),Non-Authored LOC (auto-gen + vendored + deps),"
        "Duplication Ratio (0.00-1.00),Non-Merge Commit Count,Builds & Tests\n")
DETAILED = ("repo,platform,host,repo_uid,source_key,logical_loc,non_authored_loc,vendored_loc,duplication_ratio,"
            "duplication_pct,non_merge_commits,default_branch\n")


def archive_git_dir(tmp: Path, archive: Path, inner: str) -> str:
    """The archive's git dir unpacked, to compute the ids the way the check does."""
    dest = tmp / "unpacked"
    with tarfile.open(archive) as tar:
        tar.extractall(dest)
    return str(dest / inner)


# ── schema, no user input ────────────────────────────────────────────────────

def merge_repo(tmp: Path) -> Path:
    src = tmp / "src" / "acme" / "widgets"
    make_repo(src, {"a.py": "1\n2\n", "gen_generated.py": "1\n"})
    (src / "vendor").mkdir()
    (src / "vendor" / "v.py").write_text("1\n2\n3\n")
    git("add", ".", cwd=src)
    git("commit", "-qm", "vendor", cwd=src)
    git("checkout", "-q", "-b", "feat", cwd=src)
    (src / "b.py").write_text("x\n")
    git("add", ".", cwd=src)
    git("commit", "-qm", "Revert something", cwd=src)
    git("checkout", "-q", "main", cwd=src)
    git("merge", "-q", "--no-ff", "-m", "merge feat", "feat", cwd=src)
    return src / ".git"


def test_unified_schema_without_user_input(tmp_path):
    gitdir = merge_repo(tmp_path)
    archive = tmp_path / "acme-widgets-1.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(gitdir, arcname="repositories/acme/widgets.git")
        add_json(tar, "repositories_000001.json", [{"url": "https://github.com/acme/widgets", "private": False,
                                                    "default_branch": "main"}])
        add_json(tar, "pull_requests_000001.json", [
            {"url": "https://github.com/acme/widgets/pull/7", "repository": "https://github.com/acme/widgets",
             "number": 7, "title": "t", "merged_at": "x"},
            {"url": "https://github.com/acme/widgets/pull/3", "repository": "https://github.com/acme/widgets",
             "number": 3, "title": ""}])
    fc_info = {"errors": ["e0"], "repos": [{"label": "acme/widgets", "after": {
        "counts": {"prs": 2, "branches": 2, "commits": ""},
        "refs": {"refs/heads/main": "a", "refs/heads/feat": "b", "refs/tags/v1": "c", "refs/pull/7/head": "d",
                 "refs/pull/3/head": "e"}, "errors": ["ls: boom"]}}]}
    rep = report(tmp_path, expected=["acme/widgets"], api_base="https://api.github.com")
    rep.check_archive(archive, ["acme/widgets"], fc_info)
    data = rep.finish()
    assert data["schema_version"] == 2 and data["complete"] is True
    assert "check_these_repos" not in data and data["user_input"] == {"supplied": []}
    (key, e), = data["repos"].items()
    ids = e["ids"]
    assert key == ids["repo_uid"] and ids["repo_uid"].startswith("r1-") and ids["source_key"].startswith("s1-")
    assert ids["uid_basis"] == "roots" and ids["uid_branch"] == "main" and ids["root_count"] == 1
    assert ids["source_key"] == repo_id.source_key("acme/widgets", "github.com")
    m = e["metrics"]
    assert m["loc"]["total"]["code"] == 7 and m["loc"]["by_language"]["Python"]["files"] == 4
    assert set(m["loc"]["total"]) == {"code", "comment", "blank", "lines", "complexity", "files", "bytes"}
    assert m["vendored_loc"] == 3 and m["non_authored_loc"] == 4        # vendor/ dir; vendor/ + *generated*
    assert m["commits"] == {"total": 4, "non_merge": 2, "merge": 1}      # the revert subject is not counted
    assert m["prs"]["numbers"] == [3, 7] and m["prs"]["merged_numbers"] == [7]
    assert m["prs"]["missing_metadata_numbers"] == [3] and m["prs"]["source_total"] == 2
    assert m["duplication"]["method"] == "test"
    src = e["source"]
    assert src["refs"]["branches_after"] == ["feat", "main"] and src["refs"]["tags_after"] == ["v1"]
    assert src["refs"]["pr_heads"] == [3, 7] and src["counts_after"]["commits"] is None
    assert src["files_summary"]["objects_count"] > 0 and src["files_summary"]["files_count"] >= 2
    assert "e0" in src["errors"] and "after: ls: boom" in src["errors"]
    assert "vs_user_input" not in e and e["visibility"] == "public"


def test_report_is_rewritten_after_every_repo_and_never_leaves_part_files(tmp_path):
    a = github_archive(tmp_path, {"acme/one": {"files": {"a.py": "1\n"}}}, name="one.tar.gz")
    rep = report(tmp_path)
    rep.check_archive(a, ["acme/one"])
    mid = json.loads((tmp_path / cr.REPORT_NAME).read_text())
    assert mid["complete"] is False and len(mid["repos"]) == 1
    assert not (tmp_path / (cr.REPORT_NAME + ".part")).exists()


def test_gitlab_bundle_ids_use_the_declared_default_branch(tmp_path):
    from test_check_report import gitlab_archive
    archive = gitlab_archive(tmp_path, [])
    rep = report(tmp_path, "gitlab", api_base="https://gitlab.example.com")
    e = rep.check_archive(archive, ["grp/sub/proj"], {"repos": [{"label": "grp/sub/proj",
                                                                 "after": {"counts": {"default_branch": "main"}}}]})[0]
    assert e["ids"]["uid_branch"] == "main" and e["ids"]["repo_uid"].startswith("r1-")
    assert e["ids"]["source_key"] == repo_id.source_key("grp/sub/proj", "gitlab.example.com")
    assert not list(tmp_path.glob(".check-*"))                       # bundle clone removed


def test_bitbucket_key_is_workspace_slug(tmp_path):
    archive = bitbucket_archive(tmp_path, [])
    e = report(tmp_path, "bitbucket").check_archive(archive, ["ws/repo"])[0]
    assert e["ids"]["source_key"] == repo_id.source_key("ws/repo", "bitbucket.org")


# ── repo-metrics input ───────────────────────────────────────────────────────

def test_slim_repo_metrics_csv(tmp_path):
    p = tmp_path / "repo_metrics.csv"
    p.write_text(SLIM + "acme/widgets,100,10,0.25,40,Dockerfile\n")
    (row,) = cr.load_repo_metrics(p)
    assert row["repo"] == "acme/widgets" and row["logical_loc"] == "100" and row["non_authored_loc"] == "10"
    assert row["duplication_ratio"] == "0.25" and row["non_merge_commits"] == "40" and row["repo_uid"] == ""


def test_detailed_repo_metrics_csv_and_jsonl(tmp_path):
    p = tmp_path / "repo_metrics_detailed.csv"
    p.write_text(DETAILED + "acme/widgets,github,github.com,r1-abc,s1-def,100,10,5,0.25,25,40,main\n")
    (row,) = cr.load_repo_metrics(p)
    assert row["repo_uid"] == "r1-abc" and row["source_key"] == "s1-def" and row["vendored_loc"] == "5"
    j = tmp_path / "repo_metrics.jsonl"
    j.write_text(json.dumps({"repo": "acme/gadgets", "platform": "github", "logical_loc": 7, "repo_uid": "r1-x",
                             "non_merge_commits": 2}) + "\n")
    (row,) = cr.load_repo_metrics(j)
    assert row["repo"] == "acme/gadgets" and row["logical_loc"] == "7" and row["repo_uid"] == "r1-x"


def test_repo_metrics_junk_is_refused(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("a,b\n1,2\n")
    with pytest.raises(cr.MigrationError):
        cr.load_repo_metrics(p)
    p.write_text("repo,other\nacme/x,1\n")
    with pytest.raises(cr.MigrationError):
        cr.load_repo_metrics(p)


def test_targets_from_repo_metrics_filter_by_platform():
    rows = [{"repo": "acme/a", "platform": "github"}, {"repo": "grp/sub/b", "platform": "gitlab"},
            {"repo": "acme/c", "platform": ""}]
    assert cr.targets_from_repo_metrics(rows, "github") == ["acme/a", "acme/c"]
    assert cr.targets_from_repo_metrics(rows, "gitlab") == ["grp/sub/b", "acme/c"]
    assert cr.targets_from_repo_metrics(rows, "github", "org", "acme") == ["a", "c"]


def test_repo_metrics_compared_with_the_same_asymmetric_tolerance(tmp_path):
    archive = github_archive(tmp_path, {"acme/widgets": {"files": {"a.py": "1\n2\n3\n4\n"}}})
    rm = [{"repo": "acme/widgets", "logical_loc": "100", "non_authored_loc": "0", "non_merge_commits": "1",
           "duplication_ratio": "0.5"}]
    rep = report(tmp_path, repo_metrics_rows=rm)
    e = rep.check_archive(archive, ["acme/widgets"])[0]
    vs = e["vs_user_input"]["repo_metrics"]
    assert vs["matched_by"] == "name" and vs["logical_loc"]["ok"] is False
    assert vs["non_merge_commits"]["ok"] is True and vs["duplication_ratio"]["ok"] is None
    assert vs["non_authored_loc"]["ok"] is None                       # input 0: not comparable
    assert e["mismatch_reasons"] == ["logical LOC 96.0% below repo-metrics (4 vs 100)"]
    data = rep.finish()
    assert data["user_input"] == {"supplied": ["repo_metrics"]}
    assert data["check_these_repos"]["mismatch"][0]["reasons"] == e["mismatch_reasons"]


def test_both_inputs_at_once(tmp_path):
    archive = github_archive(tmp_path, {"acme/widgets": {"files": {"a.py": "1\n"}}})
    rep = report(tmp_path, rows=[{"org": "acme", "repo": "widgets", "loc": "1"}],
                 repo_metrics_rows=[{"repo": "acme/widgets", "logical_loc": "1"}])
    data = (rep.check_archive(archive, ["acme/widgets"]), rep.finish())[1]
    assert data["user_input"] == {"supplied": ["profiler", "repo_metrics"]}
    e = next(iter(data["repos"].values()))
    assert set(e["vs_user_input"]) == {"profiler", "repo_metrics"}
    assert data["check_these_repos"]["match_basis_counts"]["name"] == 2


# ── matching: uid -> source_key -> name ──────────────────────────────────────

def test_match_by_uid_then_source_key_then_name(tmp_path):
    a1 = github_archive(tmp_path / "1", {"acme/one": {"files": {"a.py": "1\n"}}}, name="one.tar.gz") \
        if (tmp_path / "1").mkdir() is None else None
    (tmp_path / "2").mkdir()
    (tmp_path / "3").mkdir()
    a2 = github_archive(tmp_path / "2", {"acme/two": {"files": {"b.py": "1\n2\n"}}}, name="two.tar.gz")
    a3 = github_archive(tmp_path / "3", {"acme/three": {"files": {"c.py": "1\n2\n3\n"}}}, name="three.tar.gz")
    uid1 = repo_id.compute(archive_git_dir(tmp_path / "1", a1, "repositories/acme/one.git"), default_branch="main")
    rows = [
        # renamed on the profiler side: only the uid can match it
        {"org": "old", "repo": "name", "loc": "1", "repo_uid": uid1["repo_uid"]},
        # no uid, source key matches though the name differs
        {"org": "x", "repo": "y", "loc": "2", "source_key": repo_id.source_key("acme/two", "github.com")},
        # older file: name only
        {"org": "acme", "repo": "three", "loc": "3"},
    ]
    rep = report(tmp_path, rows=rows, api_base="https://api.github.com")
    for a, n in ((a1, "acme/one"), (a2, "acme/two"), (a3, "acme/three")):
        rep.check_archive(a, [n])
    data = rep.finish()
    by = repos_by_name(data)
    assert by["acme/one"]["vs_user_input"]["profiler"]["matched_by"] == "uid"
    assert by["acme/two"]["vs_user_input"]["profiler"]["matched_by"] == "source_key"
    assert by["acme/three"]["vs_user_input"]["profiler"]["matched_by"] == "name"
    assert data["check_these_repos"]["match_basis_counts"] == {"uid": 1, "source_key": 1, "name": 1}
    assert data["check_these_repos"]["not_migrated"] == [] and data["check_these_repos"]["mismatch"] == []


def test_non_unique_uid_never_matches_on_its_own():
    entries = [{"name": "acme/a", "ids": {"repo_uid": "r1-1", "source_key": None}},
               {"name": "org2/a", "ids": {"repo_uid": "r1-1", "source_key": None}}]
    rows = [{"org": "z", "repo": "q", "repo_uid": "r1-1"}]
    out = cr.match_inputs(entries, [], rows, "github")
    assert all(m["row"] is None for m in out.values())


# ── same code from two orgs ──────────────────────────────────────────────────

def test_same_code_in_two_orgs_is_two_entries_listed_together(tmp_path):
    gitdir = make_repo(tmp_path / "src", {"a.py": "1\n"})
    archives = []
    for org in ("org-a", "org-b"):
        a = tmp_path / f"{org}.tar.gz"
        with tarfile.open(a, "w:gz") as tar:
            tar.add(gitdir, arcname=f"repositories/{org}/tool.git")
            add_json(tar, "repositories_000001.json", [{"url": f"https://github.com/{org}/tool", "private": True}])
        archives.append((a, f"{org}/tool"))
    rep = report(tmp_path, rows=[{"org": "org-a", "repo": "tool", "loc": "1"}], api_base="https://api.github.com")
    for a, n in archives:
        rep.check_archive(a, [n])
    data = rep.finish()
    assert len(data["repos"]) == 2
    uids = {e["ids"]["repo_uid"] for e in data["repos"].values()}
    assert len(uids) == 1
    uid = uids.pop()
    keys = set(data["repos"])
    assert uid in keys and (keys - {uid}).pop().startswith("s1-")
    same = data["check_these_repos"]["same_code_other_source"]
    assert same == [{"repo_uid": uid, "repos": ["org-a/tool", "org-b/tool"]}]
    e = repos_by_name(data)
    assert e["org-a/tool"]["ids"]["source_key"] != e["org-b/tool"]["ids"]["source_key"]
    # the uid is shared, so it cannot match the profiler row on its own: the name decides, and only one repo can take it
    assert any("same repo_uid" in n for n in e["org-a/tool"]["notes"])


def test_two_repos_with_no_uid_and_no_source_key_get_name_hash_keys(tmp_path):
    junk = tmp_path / "junk.tar.gz"
    junk.write_bytes(b"not a tarball")
    rep = report(tmp_path)
    rep.check_archive(junk, ["acme/junk"])
    (key, e), = rep.to_dict()["repos"].items()
    assert key == e["ids"]["source_key"]             # no git: the location id is the next best key
    rep2 = cr.CheckReport(tmp_path, "github", scc_fn=fake_scc)
    rep2.check_archive(junk, ["acme/junk"])
    assert next(iter(rep2.to_dict()["repos"])).startswith("s1-")


def test_key_falls_back_to_hash_of_name():
    views = [{"name": "x/y", "ids": {"repo_uid": None, "source_key": None}}]
    assert cr.CheckReport._keys(views)["x/y"].startswith("n-") and len(cr.CheckReport._keys(views)["x/y"]) == 18


# ── privacy ──────────────────────────────────────────────────────────────────

def test_user_input_lists_kinds_only_never_names_or_paths(tmp_path):
    archive = github_archive(tmp_path, {"acme/widgets": {"files": {"a.py": "1\n"}}})
    prof = write_profiler(tmp_path / "secret-client-summary.csv", [{"org": "acme", "repo": "widgets", "loc": "1"}])
    rep = report(tmp_path, rows=cr.load_profiler(prof), profiler_file="secret-client-summary.csv")
    rep.check_archive(archive, ["acme/widgets"])
    text = (tmp_path / cr.REPORT_NAME).read_text()
    assert "secret-client" not in text and str(tmp_path) not in text
    assert json.loads(text)["user_input"] == {"supplied": ["profiler"]}


# ── metrics helpers ──────────────────────────────────────────────────────────

def test_builtin_duplication_detects_a_copied_file(tmp_path, monkeypatch):
    import report_metrics as rmx
    monkeypatch.setattr(rmx.shutil, "which", lambda n: None)
    body = "".join(f"value_{i} = compute(alpha, beta, gamma_{i}, delta, epsilon, zeta, eta, theta)\n" for i in range(12))
    (tmp_path / "a.py").write_text(body)
    (tmp_path / "b.py").write_text(body)
    d = rmx.duplication(tmp_path)
    assert d["ratio"] and 0 < d["ratio"] <= 1 and d["method"].startswith("builtin-line-window")


def test_pr_number_variants():
    from report_metrics import pr_number
    assert pr_number({"number": 5}) == 5 and pr_number({"iid": "9"}) == 9 and pr_number({"id": 3}) == 3
    assert pr_number({"url": "https://github.com/a/b/pull/12"}) == 12 and pr_number({"title": "x"}) is None


@pytest.mark.skipif(shutil.which("scc") is None, reason="scc not installed")
def test_real_scc_all_kinds(tmp_path):
    import report_metrics as rmx
    (tmp_path / "a.py").write_text("# c\n\nx = 1\ny = 2\n")
    res = rmx.loc_metrics(tmp_path)
    t = res["loc"]["total"]
    assert (t["code"], t["comment"], t["blank"], t["lines"], t["files"]) == (2, 1, 1, 4, 1)
    assert t["bytes"] > 0 and res["loc"]["by_language"]["Python"]["code"] == 2


# ── match mode: which supplied outputs the check matches against ─────────────

def _spec(match, profiler="", metrics=""):
    from runner import JobSpec
    return JobSpec(provider="github", targets=["acme/widgets"], match=match, profiler_path=profiler, repo_metrics_path=metrics)


def test_match_modes_keep_only_the_named_outputs(tmp_path):
    p, m = tmp_path / "summary.csv", tmp_path / "repo_metrics.jsonl"
    for mode, want in {"auto": (str(p), str(m)), "both": (str(p), str(m)), "profiler": (str(p), ""),
                       "repo-metrics": ("", str(m)), "none": ("", "")}.items():
        spec = _spec(mode, str(p), str(m))
        spec.apply_match()
        assert (spec.profiler_path, spec.repo_metrics_path) == want, mode
        spec.apply_match()                                   # idempotent: validate runs more than once
        assert (spec.profiler_path, spec.repo_metrics_path) == want, mode


def test_match_mode_naming_a_missing_output_is_an_error(tmp_path):
    from runner import MigrationError
    for mode, kw in {"profiler": {"metrics": "x"}, "repo-metrics": {"profiler": "x"}, "both": {"profiler": "x"}}.items():
        with pytest.raises(MigrationError):
            _spec(mode, **kw).apply_match()
    with pytest.raises(MigrationError):
        _spec("bogus").apply_match()


def test_match_none_is_ok_with_nothing_supplied():
    spec = _spec("none")
    spec.apply_match()
    assert spec.match == "none"
