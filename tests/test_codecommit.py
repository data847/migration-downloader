"""AWS CodeCommit: SigV4 known-answer vectors, token/region parsing, the git mirror, the API collectors. Offline: the
remote is a local bare repo and the API is a stub."""

import datetime as dt
import json
import os
import subprocess
import tarfile

import pytest

import codecommit
import jobstore
import runner
import supplementary
from errors import MigrationError

KEYS = "AKIAIOSFODNN7EXAMPLE:wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


@pytest.fixture
def outputs(tmp_path, monkeypatch):
    import datalabs_paths
    monkeypatch.setattr(datalabs_paths, "OUTPUTS_ROOT", tmp_path / "out")
    monkeypatch.setattr(jobstore, "JOBS_DIR", tmp_path / "out" / runner.COMPONENT / ".jobs")
    jobstore.JOBS_DIR.mkdir(parents=True)
    return tmp_path / "out" / runner.COMPONENT


def _git(*a, cwd=None):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a",
                        "GIT_COMMITTER_EMAIL": "a@x", "HOME": str(cwd or "/tmp"), "PATH": "/usr/bin:/bin"})


@pytest.fixture
def remote(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    (work / "a.txt").write_text("1")
    _git("add", ".", cwd=work)
    _git("commit", "-qm", "first", cwd=work)
    _git("tag", "v1", cwd=work)
    bare = tmp_path / "remote.git"
    _git("clone", "-q", "--bare", str(work), str(bare))
    return bare


@pytest.fixture
def fake_git(monkeypatch, remote):
    seen = []
    real = supplementary.run_git

    def run_git(args, *, env, cwd=None):
        seen.append({"args": list(args), "env": dict(env)})
        if "denied" in args[3]:
            return subprocess.CompletedProcess(args, 128, "", "fatal: Authentication failed for 'https://git-codecommit'")
        return real(args[:3] + [str(remote)] + args[4:], env={k: v for k, v in env.items() if not k.startswith("GIT_CONFIG")}, cwd=cwd)

    monkeypatch.setattr(supplementary, "run_git", run_git)
    return seen


def test_signing_key_matches_the_aws_documented_vector():
    # https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html (iam, us-east-1, 20150830)
    key = codecommit.signing_key("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "20150830", "us-east-1", "iam")
    assert key.hex() == "c4afb1cc5771d871763a393e44b703571b55cc28424d1a5e86da6ed3c154a4b9"


def test_token_kinds_region_and_names():
    assert codecommit.parse_token(KEYS)["kind"] == "keys"
    assert codecommit.parse_token(KEYS + ":tok:en")["session"] == "tok:en"
    assert codecommit.parse_token("me-at-123:pw")["kind"] == "git"
    with pytest.raises(MigrationError):
        codecommit.parse_token("nope")
    assert codecommit.region_of("https://codecommit.eu-west-1.amazonaws.com") == "eu-west-1"
    assert codecommit.region_of("") == (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1")
    assert codecommit.normalise("https://git-codecommit.us-east-2.amazonaws.com/v1/repos/shop") == "shop"
    assert codecommit.normalise("codecommit::us-east-2://shop") == "shop"
    assert codecommit.normalise("shop.git") == "shop"
    assert codecommit.clone_url("eu-west-1", "shop") == "https://git-codecommit.eu-west-1.amazonaws.com/v1/repos/shop"
    with pytest.raises(MigrationError):
        codecommit.clone_url("us-east-1", "a/b")


def test_api_and_git_signatures_are_deterministic_and_carry_the_session_token():
    creds = codecommit.parse_token(KEYS + ":SESSION")
    now = dt.datetime(2026, 12, 17, 10, 0, 0)
    h = codecommit.sign_api(creds, "us-east-1", "{}", "ListRepositories", now)
    assert h["x-amz-target"] == "CodeCommit_20150413.ListRepositories" and h["x-amz-security-token"] == "SESSION"
    assert h["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20261217/us-east-1/codecommit/")
    assert h == codecommit.sign_api(creds, "us-east-1", "{}", "ListRepositories", now)
    user, pw = codecommit.git_password(creds, "us-east-1", "shop", now)
    assert user == "AKIAIOSFODNN7EXAMPLE%SESSION" and pw.startswith("20261217T100000Z") and len(pw) == 16 + 64
    # the signed timestamp has no Z (AWS CLI behaviour); only the password carries it
    import hashlib, hmac
    canonical = "GIT\n/v1/repos/shop\n\nhost:git-codecommit.us-east-1.amazonaws.com\n\nhost\n"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", "20261217T100000", "20261217/us-east-1/codecommit/aws4_request",
                         hashlib.sha256(canonical.encode()).hexdigest()])
    key = codecommit.signing_key(creds["secret"], "20261217", "us-east-1")
    assert pw[16:] == hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()


def test_a_run_mirrors_with_signed_git_credentials_and_never_puts_the_secret_in_the_url(outputs, fake_git):
    spec = runner.JobSpec(provider="codecommit", token=KEYS, targets=["shop", "denied"], run_name="c1",
                          for_check=False, verify_checksum=False)
    m = runner.run_job(spec, log=lambda s: None)
    good = [a for a in m["archives"] if a["target"] == "shop"][0]
    bad = [a for a in m["archives"] if a["target"] == "denied"][0]
    assert good["ok"] and (outputs / "c1" / "shop.tar.gz").is_file()
    with tarfile.open(outputs / "c1" / "shop.tar.gz") as t:
        assert "shop.git/HEAD" in t.getnames()
    assert bad["error"] and "check the credentials" in bad["error"]
    url = fake_git[0]["args"][3]
    assert "amazonaws" not in url or "wJalr" not in url
    assert "wJalr" not in json.dumps(m)


def test_https_git_credentials_mirror_but_the_api_extras_say_why_they_cannot_run(outputs, fake_git):
    spec = runner.JobSpec(provider="codecommit", token="me-at-1:pw", targets=["shop"], run_name="c2", extras=["repo-metadata", "refs"],
                          for_check=False, verify_checksum=False)
    m = runner.run_job(spec, log=lambda s: None)
    assert m["archives"][0]["ok"]
    by = {e["extra"]: e for e in m["extras"]}
    assert "HTTPS Git credentials only work for git" in by["repo-metadata"]["error"]
    assert by["refs"]["error"] == "" and (outputs / "c2" / "extras" / "shop" / "refs.json").is_file()


def test_collectors_call_the_api_with_the_target_and_page(outputs, fake_git, monkeypatch):
    calls = []

    def fake_call(token, region, action, params=None):
        calls.append((action, dict(params or {})))
        return {"ListPullRequests": {"pullRequestIds": ["1", "2"]},
                "GetPullRequest": {"pullRequest": {"pullRequestId": (params or {}).get("pullRequestId")}},
                "GetRepository": {"repositoryMetadata": {"repositoryName": "shop", "defaultBranch": "main"}},
                "ListBranches": {"branches": ["main"]},
                "GetBranch": {"branch": {"branchName": "main"}}}.get(action, {})

    monkeypatch.setattr(codecommit, "call", fake_call)
    spec = runner.JobSpec(provider="codecommit", token=KEYS, targets=["shop"], run_name="c3",
                          extras=["pullrequests", "branches"], for_check=False, verify_checksum=False)
    m = runner.run_job(spec, log=lambda s: None)
    assert not [e for e in m["extras"] if e["error"]], m["extras"]
    prs = json.loads((outputs / "c3" / "extras" / "shop" / "pullrequests.json").read_text())
    assert [p["pullRequestId"] for p in prs] == ["1", "2", "1", "2"]      # the stub answers OPEN and CLOSED alike
    assert ("GetBranch", {"repositoryName": "shop", "branchName": "main"}) in calls
    assert json.loads((outputs / "c3" / "extras" / "shop" / "branches.json").read_text())["default"] == "main"


def test_validation_and_trust():
    from safety import trusted_api_base
    assert trusted_api_base("codecommit", "https://codecommit.eu-west-1.amazonaws.com")
    assert not trusted_api_base("codecommit", "https://evil.example.com")
    with pytest.raises(MigrationError):
        runner.JobSpec(provider="codecommit", token=KEYS, targets=["a/b"]).validate()
    with pytest.raises(MigrationError):
        runner.JobSpec(provider="codecommit", token="garbage", targets=["shop"]).validate()
    runner.JobSpec(provider="codecommit", token=KEYS, targets=["shop"]).validate()
