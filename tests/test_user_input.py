"""The single "User input" upload: the server tells the Codebase Profiler output from the repo-metrics output
by content (never by file name)."""
import base64
import io
import json
import zipfile

import pytest

import app
import check_report as cr
import runner

PROFILER = "org,subgroup,repo,loc\nacme,,widgets,1\ngrp,sub,proj,2\n"
SLIM = ("Repo,Logical LOC (excludes blanks & comments),Non-Authored LOC (auto-gen + vendored + deps),"
        "Duplication Ratio (0.00-1.00),Non-Merge Commit Count,Builds & Tests\nacme/widgets,100,5,0.1,7,yes\n")
DETAILED = ("repo,platform,host,repo_uid,source_key,logical_loc,non_authored_loc,vendored_loc,duplication_ratio,"
            "duplication_pct,non_merge_commits\nacme/widgets,github,github.com,u1,k1,100,5,1,0.1,10,7\n"
            "acme/other,github,github.com,u2,k2,50,0,0,0,0,3\n")
JSONL = (json.dumps({"repo": "acme/widgets", "logical_loc": 100, "non_merge_commits": 7}) + "\n"
         + json.dumps({"repo": "acme/other", "logical_loc": 5, "non_merge_commits": 1}) + "\n")


def _zip(name="run/summary.csv", text=PROFILER):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, text)
    return buf.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "outputs_for", lambda comp, *parts: tmp_path.joinpath(*parts))
    monkeypatch.setattr(runner, "outputs_for", lambda comp, *parts: tmp_path.joinpath(*parts))
    return app.app.test_client()


def _post(client, name, content):
    raw = content.encode() if isinstance(content, str) else content
    return client.post("/api/user-input", json={"filename": name, "data": base64.b64encode(raw).decode()})


@pytest.mark.parametrize("name,content,kind,rows", [
    ("summary.csv", PROFILER, "profiler", 2),
    ("anything.zip", _zip(), "profiler", 2),
    ("repo_metrics.csv", SLIM, "repo_metrics", 1),
    ("repo_metrics_detailed.csv", DETAILED, "repo_metrics", 2),
    ("repo_metrics.jsonl", JSONL, "repo_metrics", 2),
    # the name never decides
    ("repo_metrics.csv", PROFILER, "profiler", 2),
    ("summary.csv", SLIM, "repo_metrics", 1),
    ("summary.csv", DETAILED, "repo_metrics", 2),
    ("summary.csv", JSONL, "repo_metrics", 2),
])
def test_detects_the_kind_from_the_content(client, tmp_path, name, content, kind, rows):
    r = _post(client, name, content)
    d = r.get_json()
    assert r.status_code == 200, d
    assert d["kind"] == kind and d["rows"] == rows and d["filename"] == name
    assert (tmp_path / ".profiler-uploads" / d["upload"]).is_file()
    assert set(d["targets"]) == {"github", "gitlab", "bitbucket"}


def test_targets_per_kind(client):
    d = _post(client, "a.csv", PROFILER).get_json()
    assert d["targets"]["github"] == ["acme/widgets", "grp/proj"]
    d = _post(client, "b.csv", DETAILED).get_json()
    assert d["targets"]["github"] == ["acme/widgets", "acme/other"]


@pytest.mark.parametrize("name,content", [
    ("notes.csv", "a,b\n1,2\n"),
    ("notes.txt", "hello"),
    ("bad.zip", b"PK\x03\x04garbage"),
    ("other.zip", _zip("x/readme.txt", "hi")),
    ("bad.jsonl", "{not json}\n"),
    ("empty.csv", ""),
])
def test_wrong_or_empty_files_are_refused_and_leave_nothing(client, tmp_path, name, content):
    r = _post(client, name, content)
    assert r.status_code == 400
    err = r.get_json()["error"]
    assert err == "the file is empty" or ("Codebase Profiler" in err and "repo-metrics" in err)
    folder = tmp_path / ".profiler-uploads"
    assert not folder.exists() or not list(folder.iterdir())


def test_bad_base64_is_refused(client):
    r = client.post("/api/user-input", json={"filename": "x.csv", "data": "***"})
    assert r.status_code == 400


def test_two_files_of_different_kinds_attach_as_their_own_kinds(client):
    a = _post(client, "one.csv", PROFILER).get_json()
    b = _post(client, "two.csv", SLIM).get_json()
    assert (a["kind"], b["kind"]) == ("profiler", "repo_metrics")
    assert a["upload"] != b["upload"]
    # each upload resolves through the existing spec fields
    assert runner.profiler_upload_path(a["upload"]).is_file()
    assert runner.profiler_upload_path(b["upload"]).is_file()


def test_detect_reuses_the_readers_directly(tmp_path):
    kind, path, rows = cr.detect_user_input(SLIM.encode(), tmp_path, "x")
    assert kind == "repo_metrics" and path.suffix == ".csv" and rows == cr.load_repo_metrics(path)
    kind, path, rows = cr.detect_user_input(_zip(), tmp_path, "y")
    assert kind == "profiler" and rows == cr.load_profiler(path)
