# migration-downloader

UI + CLI for the flow in *Coding Pilot – Upload Instructions v1.0*: pull a
repository out of GitHub or GitLab as a migration/export tarball.

Step 1 of the document (creating the PAT in the web UI) stays manual — it can't
be automated. Steps 2–4 are what this component does, per target, with polling
and retry-free error reporting:

| Step | GitHub (user) | GitHub (org) | GitLab |
|---|---|---|---|
| 2 initiate | `POST /user/migrations` | `POST /orgs/:org/migrations` | `POST /projects/:path/export` |
| 3 poll | `GET /user/migrations/:id` → `state` | `GET /orgs/:org/migrations/:id` | `GET /projects/:path/export` → `export_status` |
| 4 download | `GET …/:id/archive` | `GET …/:id/archive` | `GET /projects/:id/export/download` |

`X-GitHub-Api-Version` defaults to `2022-11-28` for user scope and `2026-03-10`
for org scope, exactly as the document specifies; both are overridable.

## Step 1: the token

The one manual step. In short, create the token with **every** permission in the
"Full set" row for your platform; the tables after it say which step needs what,
so a 403 or 404 can be traced to the one permission that is missing. A missing
permission only fails the steps that need it: the rest of the run carries on and
each failure is listed under the run's issues.

| Platform | Full set (tick all of these) | Account role |
|---|---|---|
| GitHub, repos you own | classic PAT: `repo`, `user`, `read:org`, `admin:repo_hook` (or `read:repo_hook`), `security_events`, `read:project`, `read:packages` | owner of the repos |
| GitHub, repos of an organization | classic PAT: `repo`, `admin:org`, `user`, `admin:repo_hook` (or `read:repo_hook`), `security_events`, `read:project`, `read:packages`; authorize it for the org if the org uses SAML SSO (Settings → Tokens → Configure SSO) | org **Owner**, or the [Migrator role](https://docs.github.com/en/migrations/ado/granting-the-migrator-role) |
| GitLab | personal access token: `api` (it includes `read_api` and `read_repository`) | **Maintainer** or Owner on each project |
| Bitbucket Cloud | API token with scopes, 8 scopes: `read:user:bitbucket`, `read:workspace:bitbucket`, `read:repository:bitbucket`, `read:pullrequest:bitbucket`, `read:pipeline:bitbucket`, `admin:repository:bitbucket`, `read:webhook:bitbucket`, `read:snippet:bitbucket` | member of the workspace; **admin** on the repos for branch restrictions, pipelines config and webhooks; workspace admin for workspace webhooks |
| Bitbucket Data Center | HTTP access token with **Repository read** (Project read for a whole project) | **system admin** for the export job |
| AWS CodeCommit | AWS access keys of an IAM user/role pasted as `AKIA…:<secret>[:<session token>]` (or `CODECOMMIT_TOKEN`, or `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY` in `.env`); or the IAM user's HTTPS Git credentials as `user:password` (mirror only) | IAM policy: `codecommit:GitPull`, `GetRepository`, `ListRepositories`, `ListBranches`, `GetBranch`, `ListPullRequests`, `GetPullRequest`, `GetCommentsForPullRequest`, `ListAssociatedApprovalRuleTemplatesForRepository`, `GetApprovalRuleTemplate`, `GetRepositoryTriggers`, `ListTagsForResource` |

A GitHub repository owned by **someone else's personal account** cannot be
exported at all, whatever the scopes: GitHub only lets an account export its own
repositories (`/user/migrations`), and a personal account has no
`/orgs/<name>/migrations`, so the export answers 404. Either the owner exports
with their own token, the owner moves the repositories into an organization
where you are Owner or Migrator, or you collect them with collaborator access
using `collab-exporter` (no GitHub export archive, the same content rebuilt from
the API).

The GitLab upload document also asks for `write_repository`; nothing in this tool
writes to a repository, so `api` alone is enough here. GitLab.com legacy tokens
and the newer fine-grained ones both work as long as they carry `api`.

### GitHub: what each step needs

| Step | Calls | Classic PAT scope | Role |
|---|---|---|---|
| Sign-in check | `GET /user` | any | — |
| Browse: your repos and the repos shared with you | `GET /user/repos?affiliation=owner,collaborator,organization_member` | `repo` (private repos are hidden without it) | read access |
| Browse: the organization list | `GET /user/orgs` | `read:org` (or `admin:org`, which includes it) | member |
| Browse: one organization's repos | `GET /orgs/<org>/repos` | `repo` | member |
| Export your own repos | `POST /user/migrations`, `GET /user/migrations/<id>`, `GET …/archive` | `repo` + `user` | owner of the repos |
| Export an organization's repos | `POST /orgs/<org>/migrations`, `GET /orgs/<org>/migrations/<id>`, `GET …/archive` | `repo` + `admin:org` (+ SSO authorization) | org Owner or Migrator |
| `--unlock-repos`, `--delete-archive` | `DELETE …/migrations/<id>/repos/<repo>/lock`, `DELETE …/migrations/<id>/archive` | same as the export | same as the export |
| `for-check.csv` counts | `POST /graphql`, `GET /repos/<o>/<r>/issues/comments`, `…/pulls/comments`, `…/comments` | `repo` | read access |
| `for-check.csv` collaborators count | `GET /repos/<o>/<r>/collaborators` | `repo` | **push** access (without it the count is blank and the reason is in the `error` section) |
| `for-check.csv` refs | `git ls-remote` | `repo` | read access |
| Extras `repo-metadata`, `releases`, `wiki` | `GET /repos/<o>/<r>`, `…/releases`, `git clone` of the wiki | `repo` | read access |
| Extras `actions`, `actions-logs`, `actions-artifacts` | `GET …/actions/runs`, `…/runs/<id>/jobs`, `…/runs/<id>/logs`, `…/actions/artifacts` | `repo` | read access |
| Extras `hooks` | `GET …/hooks` | `admin:repo_hook` or `read:repo_hook` | **admin** on the repo |
| Extras `branch-protection` | `GET …/branches?protected=true`, `…/branches/<b>/protection` | `repo` | **admin** on the repo |
| Extras `dependabot-alerts`, `code-scanning`, `secret-scanning` | `GET …/dependabot/alerts`, `…/code-scanning/alerts`, `…/code-scanning/analyses`, `…/secret-scanning/alerts` | `security_events` (and `repo`) | write access for Dependabot and code scanning, admin (or security manager) for secret scanning; the feature must be on in the repo |
| Extras `projects-v2` | `POST /graphql` (`projectsV2`) | `read:project` | can see the projects |
| Extras `packages` | `GET /orgs/<org>/packages` or `/users/<owner>/packages` | `read:packages` | can see the packages |

### GitLab: what each step needs

| Step | Calls | Token scope | Role on the project |
|---|---|---|---|
| Sign-in check | `GET /api/v4/user` | `read_api` | — |
| Browse groups, subgroups and their projects | `GET /groups?min_access_level=40`, `…/groups/<id>/subgroups`, `…/groups/<id>/projects`, `GET /projects?owned=true` | `read_api` | Maintainer (the list only shows Maintainer and above) |
| Export (start, poll, download) | `POST /projects/<id>/export`, `GET …/export`, `GET …/export/download` | `api` | **Maintainer** |
| `for-check.csv` | `GET /projects/<id>?statistics=true` and counts; `git ls-remote` | `read_api`, `read_repository` | Reporter |
| Extras `repo-archive`, `wiki-pages`, `releases` | `GET …/repository/archive.tar.gz`, `…/wikis`, `…/releases` | `read_api` | Reporter |
| Extras `wiki` | `git clone` of the wiki | `read_repository` | Reporter |
| Extras `pipelines`, `job-traces`, `job-artifacts` | `GET …/pipelines`, `…/pipelines/<id>/jobs`, `…/jobs`, `…/jobs/<id>/trace`, `…/jobs/<id>/artifacts` | `read_api` | Reporter (Developer when the project hides pipelines from Reporters) |
| Extras `hooks` | `GET …/hooks` | `read_api` | **Maintainer** |
| Extras `relations-export` | `POST …/export_relations`, status, download | `api` | **Maintainer** |

Self-hosted GitLab also needs project export switched on by an administrator
(*Admin → Settings → General → Import and export settings*).

### Bitbucket Cloud: what each step needs

Bitbucket Cloud has no export archive. The repository itself comes from
`git clone --mirror`, done for every repo of every Bitbucket Cloud run (the UI has
no switch for it; only the CLI's `--no-mirror` skips it), and everything else is
read-only API calls. The scope for every call below
is taken from Bitbucket's own API specification (`swagger.v3.json`, the
`x-atlassian-oauth2-scopes` of each endpoint), checked November 2026.

| Step | Calls | API token scope | Role |
|---|---|---|---|
| Git mirror: the full history (every branch, tag and note) | `git clone --mirror https://bitbucket.org/<ws>/<repo>.git` with the same token: an API token (`email:token`) as user `x-bitbucket-api-token-auth`, an access token as `x-token-auth`; passed through git's environment, never the URL | `read:repository:bitbucket` | read access |
| Browse: the workspace list | `GET /2.0/user/workspaces` | `read:workspace:bitbucket` | workspace member |
| Browse: which workspace is your personal one | `GET /2.0/user` | `read:user:bitbucket` | — |
| Browse: the repos in a workspace | `GET /2.0/repositories/<workspace>` | `read:repository:bitbucket` | read access |
| `repo-metadata`, `refs`, `commits`, `commit-diffstat`, `branching-model`, `downloads`, `forks` | `GET /2.0/repositories/<ws>/<repo>` and `…/refs`, `…/commits`, `…/diffstat/<sha>`, `…/branching-model`, `…/downloads`, `…/forks` | `read:repository:bitbucket` | read access |
| `pullrequests` | `GET …/pullrequests`, `…/pullrequests/<id>`, `…/commits`, `…/statuses` | `read:pullrequest:bitbucket` | read access |
| `pipelines`, pipeline variables | `GET …/pipelines`, `…/pipelines/<id>/steps`, `…/pipelines_config/variables` | `read:pipeline:bitbucket` | read access |
| Pipelines config | `GET …/pipelines_config` | `admin:repository:bitbucket` | **admin** on the repo |
| `branch-restrictions` | `GET …/branch-restrictions` | `admin:repository:bitbucket` | **admin** on the repo |
| `hooks` (repo) | `GET …/hooks` | `read:webhook:bitbucket` | **admin** on the repo |
| `hooks` (workspace) | `GET /2.0/workspaces/<ws>/hooks` | `read:webhook:bitbucket` | **workspace admin** |
| `snippets` | `GET /2.0/snippets/<ws>`, `…/<id>/files/<path>`, `…/<id>/commits` | `read:snippet:bitbucket` | workspace member |
| Archive metadata (always, inside `<ws>-<repo>.tar.gz`) | the repo, `GET /2.0/workspaces/<ws>` and `…/projects/<key>`, the PR listing (`fields=+values.reviewers,+values.participants`), `…/pullrequests/activity`, `…/branch-restrictions`, `…/branching-model`, `…/downloads`, `…/hooks`, `…/pipelines`, `…/pipelines_config/schedules` | as the rows above, plus `read:workspace:bitbucket` and `read:project:bitbucket` for the workspace and project (a repository access token cannot read those: the copies inside the repo object are used and `schema.json` says so) | read access; **admin** for restrictions and hooks |
| Archive LFS objects (only when the history uses LFS) | `git lfs fetch --all`, same credentials as the mirror | `read:repository:bitbucket` | read access |
| `pr-tasks` | `GET …/pullrequests/<id>/tasks`, only for PRs whose listing shows tasks | `read:pullrequest:bitbucket` | read access |
| `deployments` | `GET …/environments/`, `…/deployments/` | `read:pipeline:bitbucket` (not yet checked against the spec) | read access |
| `commit-comments` | `GET …/commit/<sha>/comments`, one per commit | `read:repository:bitbucket` (not yet checked against the spec) | read access |
| `test-reports` | `GET …/pipelines/<id>/steps/<id>/test_reports`, `…/test_cases` | `read:pipeline:bitbucket` (not yet checked against the spec) | read access |

A 403 that says "Your credentials lack one or more required privilege scopes"
means the scope in this table is missing from the token. Scopes cannot be added
to an existing Bitbucket API token: create a new one with all 8. App passwords
no longer work (removed July 2026).

### Bitbucket Data Center: what each step needs

| Step | Calls | Permission |
|---|---|---|
| Browse | `GET /rest/api/1.0/repos` | Repository read (lists what the token can read) |
| Project lookup | `GET /rest/api/1.0/projects/<key>` | Project read |
| `archive` | repository archive download | Repository read |
| Export job (start, preview, status, messages, cancel) | `POST /rest/api/1.0/migration/exports`, `…/preview`, `GET …/<job>`, `…/<job>/messages`, `POST …/<job>/cancel` | **system admin** (from Atlassian's documentation; not yet tried against a live server) |

### AWS CodeCommit

CodeCommit has no export archive, so it works like Bitbucket Cloud: every repo is `git clone --mirror`ed (packed as
`<repo>.tar.gz` holding `<repo>.git/`) and the review data git does not hold is read over the API. Nothing writes to a
repository. AWS closed CodeCommit to new customers in July 2024; existing accounts still work.

```bash
./.venv/bin/python cli.py codecommit my-repo other-repo --extras all
./.venv/bin/python cli.py codecommit my-repo --api-base https://codecommit.eu-west-1.amazonaws.com
```

A target is the repository name (a `https://git-codecommit.<region>.amazonaws.com/v1/repos/<name>` URL is accepted).
CodeCommit is regional: the region comes from `--api-base` (the Another region box in the UI), else `AWS_REGION`, else
us-east-1. With access keys, git is signed with SigV4 the way `git-remote-codecommit` does it and the API calls are signed
the same way (stdlib only, no boto3). With HTTPS Git credentials the mirror works but the API does not accept them, so
browse and the API extras report why they could not run.

Extras: `repo-metadata`, `branches`, `pullrequests`, `pr-comments`, `approval-rules`, `triggers`, `tags` (API) and `refs`,
`commits` (read from the mirror, no API calls). All of them are in `all`.

**Unverified:** SigV4 is checked against AWS's published key-derivation vector and the rest only offline against a local
bare repo and a stubbed API; it has never run against a live CodeCommit account. The git-signature format and the exact
IAM actions are from AWS's documentation.

### Bitbucket: making the token and pasting it

Making a Bitbucket Cloud API token:

1. Open id.atlassian.com → **Security** → **Create and manage API tokens**.
2. **Create API token with scopes**, give it a name and an expiry date.
3. Choose the app **Bitbucket**.
4. Tick all 8 scopes: `read:user:bitbucket`, `read:workspace:bitbucket`,
   `read:repository:bitbucket`, `read:pullrequest:bitbucket`,
   `read:pipeline:bitbucket`, `admin:repository:bitbucket`,
   `read:webhook:bitbucket`, `read:snippet:bitbucket`.
5. Create it and copy it (it is shown once).
6. Paste it into the token box as `your-atlassian-email@example.com:THE_TOKEN`.
7. Check it: **Browse workspaces…** lists your workspaces. A 403 there means
   `read:workspace:bitbucket` (or `read:user:bitbucket`) is missing: make a new
   token with all 8.

Which kind of token to paste:

| Token | Made at | Paste into the token box as |
|---|---|---|
| API token (belongs to you) | id.atlassian.com → Security → API tokens | `email@example.com:API_TOKEN` |
| Repository / project / workspace access token | Bitbucket → Repository (or Workspace) settings → Access tokens | the token alone |
| Data Center HTTP access token | Data Center → Profile → Personal access tokens | the token alone, plus the server's base URL |

An **access token only reaches its own repo, project or workspace**: `snippets` and
workspace-level `hooks` will report a 403 with one. Use an API token for those.
You can check which format a token is with
`curl -u 'EMAIL:TOKEN' https://api.bitbucket.org/2.0/user` (API token) or
`curl -H 'Authorization: Bearer TOKEN' https://api.bitbucket.org/2.0/repositories/WORKSPACE/REPO`
(access token).

An access token (repository, project or workspace) uses the same scope names,
ticked when it is created. If **Browse workspaces…** fails with one, type the
targets as `workspace/repo` instead of browsing.

Then either paste it into the UI (used for that run only, never stored), or put
it in an env file so you never paste it again:

```bash
printf 'GITHUB_TOKEN=ghp_…\nGITLAB_TOKEN=glpat-…\n' > .env && chmod 600 .env
DATALABS_ENV_FILE="$PWD/.env" ./run.sh
```

Inside the DataLabs workspace this is already handled — the one `.env` at the
workspace root is picked up automatically.

## Run the UI

```bash
./run.sh                       # http://127.0.0.1:8765
./run.sh --port 9000
```

Requires Python 3.9+ and nothing else. First run creates `.venv` — the DataLabs
bundled `uv` if present, `uv` from PATH if you have it, otherwise
`python3 -m venv` — and installs Flask, the only dependency (the API clients
are stdlib). Inside the DataLabs workspace it is also registered in
`.claude/launch.json` as `migration-downloader`.

The page: pick GitHub/GitLab, pick the host, pick user/org, choose the repos,
start. The run log streams live (POST → state transitions → download
progress), then each archive appears with its size and SHA-256.

### Host — github.com, GitLab.com, or your own

The **Host** row under the provider toggle is the whole story: `github.com` /
`gitlab.com`, or **Self-hosted**, which reveals an API base URL field.

- GitHub Enterprise: the API root, usually `https://<host>/api/v3`
- Self-hosted GitLab: the instance root, e.g. `https://gitlab.example.com` —
  `/api/v4` is appended for you

Everything honours it: discovery, initiate, poll and download. Nested subgroups
(`group/subgroup/project`) and numeric project IDs work. Two things about a
private instance are worth knowing: **project export must be enabled**
server-side (*Admin → Settings → General → Import and export settings*), and a
**private CA** needs to be trusted — `urllib` uses Python's default TLS
context, so export the bundle before launching:

```bash
SSL_CERT_FILE=/path/to/internal-ca.pem ./run.sh
```

(For the container, mount the PEM and set `SSL_CERT_FILE` in
`docker-compose.yml`.)

### Choosing repos instead of typing them

**Browse & select…** lists what the token can actually see, with a filter box,
select-all and private/archived badges:

| | GitHub | GitLab |
|---|---|---|
| Owners | — (one list covers them) | **Browse groups** → groups you hold Maintainer+ in |
| Repos | one list: repos you own or collaborate on plus every org repo you can reach (`/user/repos?affiliation=owner,collaborator,organization_member`) | projects you could export, newest activity first |

GitHub has no user/org switch any more: targets are always `owner/repo`, and
the default `--scope auto` decides per repo. Repos owned by the token's own
login go through `/user/migrations`; every other owner's go through that org's
`/orgs/{org}/migrations`, one group per owner (so `--single-archive` bundles
within an owner, never across). `--scope user` / `--scope org --org X` still
force the old behaviour, and org scope still takes bare names.

**Browse workspaces** (GitHub: "Browse orgs & personal…", Bitbucket Cloud:
"Browse workspaces…", GitLab: "Browse groups & personal…") shows one list of
what the token belongs to: the GitHub organizations, the Bitbucket workspaces
or the GitLab top-level groups, by name, with your **personal** account last.
Click one to see its repos and tick them; **‹ Back** returns to the list, and
what is ticked stays ticked while you move between workspaces. A GitLab group
also lists its **subgroups**, each of which opens in turn (projects directly in
the group are shown, filtered to the ones you may export, Maintainer or above).
GitHub org repos are added as `org/repo`, personal ones as `you/repo`.

Bitbucket Cloud retired its cross-workspace APIs (CHANGE-2770), so the old
"every repo you are a member of" call (`/2.0/repositories?role=member`) now
answers 404. Its picker therefore always starts from the workspaces
(`/2.0/user/workspaces`, the one cross-workspace endpoint Atlassian keeps; the
older `/2.0/user/permissions/workspaces` is tried if that one is missing) and
lists the repos inside the workspace you open (`/2.0/repositories/<workspace>`),
as `workspace/repo`. Data Center lists
what the token can read (`/rest/api/1.0/repos`) as `PROJECT/slug` and needs its
base URL typed first. Token format for the box: an API token is
`email@example.com:API_TOKEN`; a repository, project or workspace access token
is pasted on its own; a Data Center HTTP access token is pasted on its own.
Leave the box blank to use `BITBUCKET_TOKEN` / `BITBUCKET_DC_TOKEN` from `.env`.

Selected entries are appended to the target list as `owner/repo`
(GitHub) or `group/subgroup/project` (GitLab). GitLab discovery filters to Maintainer
(access level 40) or above, since that is the floor for exporting a project, so
the list holds no rows that would 403 on initiate. Typing targets by hand still
works; the picker only fills the box.

### Downloading

Archives are on disk under `outputs/migration-downloader/<run>/` either way,
but the UI can hand them straight to the browser:

- **Download** per archive, in the Archives table;
- **Download all (.zip)** for a whole run — the tarballs are bundled *stored*,
  not recompressed, so it is a fast repackage rather than a second squeeze;
- **.zip** per past run, in the Output folders table.

### Downloading the log

**⬇ Log** in the run-log header (and per row in the Runs table) saves the run
as a text file — the natural thing to attach when a run fails.

It is scrubbed on the way out by [`redact.py`](redact.py): GitHub and GitLab
token shapes, `Authorization` / `PRIVATE-TOKEN` / `Bearer` values, credentials
embedded in URLs, `token=`-style query parameters, and other common key shapes
(AWS, Slack, JWTs, `sk-…`) are replaced with `<redacted-…>` markers, and the
home directory collapses to `~` so the log does not name the machine's user.
The log carries API URLs, states, sizes, checksums and file names — never
repository content, and never a token in the clear (the runner only ever logs
the masked form).

### Runs survive reloads and restarts

Every run's state and full log are written to
`outputs/migration-downloader/.jobs/` as it progresses:

- **Reload the page** mid-run and it re-attaches: the log replays and keeps
  streaming, download buttons appear when it finishes.
- **Restart the server** (or the container) and the run is restored as
  `interrupted` — the archive is still building on GitHub/GitLab regardless of
  what happens here. Press **Resume this run** and it polls the *same*
  migration id (step 2 skipped), reuses the same output folder, and skips any
  archive already downloaded. Nothing is re-exported needlessly.
- Extras runs write `manifest.json` after every repository, so a run that
  crashes or is killed keeps the record of every repository it finished. A
  resume skips each (repository, collector) that finished cleanly and whose
  files are still on disk, and runs again only what failed, was incomplete or
  never started.
- The **Runs** table lists every run with its state; **View** reopens any log.

## Docker

```bash
./docker-build.sh              # or: docker compose build
docker compose up -d           # http://127.0.0.1:8765
docker compose logs -f
```

The image is `python:3.12-slim`, runs as non-root uid 10001 (override with
`MD_UID` / `MD_GID`, or `chown 10001 ../outputs`, so it can write the outputs
mount), serves with waitress, and carries no secrets — both invariants arrive as mounts, declared in `docker-compose.yml`:

| Host | Container | |
|---|---|---|
| `../outputs` | `/data/outputs` | archives, manifests, job records |
| `../.env` | `/app/secrets/.env` | read-only |

`./docker-build.sh` refuses to continue if `../.env` is missing or is a
directory (Docker creates a root-owned directory for a missing bind-mount
source). The compose file publishes the port on `127.0.0.1` only: the UI has no
login and can use the tokens in `.env`.

`DATALABS_OUTPUTS_DIR` and `DATALABS_ENV_FILE` point at those paths, so job
records land on the host and survive `docker compose down`. Standalone (outside
the DataLabs tree) mount your own:

```bash
docker run -d -p 8765:8765 \
  -v "$PWD/archives:/data/outputs" \
  -v "$PWD/.env:/app/secrets/.env:ro" \
  migration-downloader:latest
```

The CLI works in the container too:

```bash
docker exec migration-downloader python cli.py github --scope org --org TEST_ORG guava
```

## Access control

The UI has no login. It only answers requests whose `Host` / `Origin` is
`localhost`, `127.0.0.1` or `::1` (set `MD_ALLOWED_HOSTS=name1,name2` to add
hosts, e.g. behind a reverse proxy that does its own auth), and every POST must
be `application/json`. The token stored in `.env` is only ever sent to the
provider's default host; to use it against GitHub Enterprise or a self-hosted
GitLab / Bitbucket, list the host in `MD_TRUSTED_API_HOSTS=ghe.example.com`, or
paste a token in the form.

## CLI

```bash
./.venv/bin/python cli.py github --scope user google/guava
./.venv/bin/python cli.py github --scope org --org TEST_ORG guava
./.venv/bin/python cli.py gitlab google/guava --poll-interval 20
./.venv/bin/python cli.py github --file ../github_repos.txt --single-archive
./.venv/bin/python cli.py github --profiler summary.csv --loc-tolerance 5 --pr-tolerance 5   # profiled repos + check-report.json
./.venv/bin/python cli.py github --repo-metrics repo_metrics_detailed.csv   # repo-metrics output instead of / besides the profiler
./.venv/bin/python cli.py github --profiler summary.csv --repo-metrics rm.csv --match repo-metrics   # --match profiler|repo-metrics|both|none; default auto = whatever was supplied; none = metrics only, no user input
```

Exit status: 0 all archives downloaded, 1 some failed, 2 bad invocation.

## `for-check.csv` (for Garmr)

Next to every archive the run also writes `<archive>.for-check.csv` (for example `acme-widgets-42.tar.gz` and
`acme-widgets-42.for-check.csv`): facts the archive cannot tell about itself, so a checker can verify it is complete
without a token or network. Long format, columns `repo,section,key,value`; a blank value means unknown, never a guess.

| Section | Contents |
|---|---|
| `meta` | provider, host, scope, org, migration/export id, final state, API version, start/finish time, archive name, bytes, SHA-256, `Content-Length` the server reported, request options |
| `requested_repo` / `export_repo` | repos asked for, and (GitHub) the repos `GET .../migrations/:id/repositories` says the export contains |
| `counts_before` / `counts_after` | PRs/MRs, issues, labels, milestones, releases, branches, tags, commits on the default branch, issue/review/commit comments, collaborators, default branch, taken just before the export started and just after it finished (GitHub: one GraphQL call plus REST counts; GitLab: `X-Total` headers and `?statistics=true`) |
| `ref_before` / `ref_after` | branches, tags and PR/MR head refs on the source with their shas, from `git ls-remote --refs` (the token goes in the environment, never on the command line) |
| `file` / `file_summary` | every entry in the downloaded archive outside `<repo>.git/objects/` with its size, plus the entry count and bytes of the objects |
| `error` | anything that could not be collected; collection failures never fail the download |

Squirrel reads this CSV, so its format is unchanged. The same source-side facts (counts, ref names, file summary,
errors) are also merged, as sorted sets, into each repo's `source` section of `check-report.json` (below), which is
now the single report for people and tools that can read JSON.

Disable with `--no-for-check` (CLI) or `for_check=false` in the job spec. Counts are two snapshots because things change while
an export runs; a checker should only fail when the archive holds fewer than the lower of the two.

## `check-report.json` (the unified report, schema 2)

One JSON per run, beside `manifest.json`, merging the for-check facts with the archive checks. It is rewritten after
every repo (temp file + rename, under a lock), so it is useful while the run is going; the final pass sets
`"complete": true`. Checking never fails or slows a download beyond the check itself: any error is recorded in the repo's
entry. (`<archive>.for-check.csv` is still written unchanged, for Squirrel.)

**Part 2, `repos`, is always computed**, with or without user input: for every repo, ids, validity, visibility and all
metrics. **Part 1, `check_these_repos`, exists only when user input was supplied** (profiler and/or repo-metrics
output) and lists what to look at.

Optional user input (both may be given; with no repos typed or ticked, every repo in the input is migrated):

- **Codebase Profiler output** (`--profiler PATH`; UI: the **User input** field above the start button): `summary.csv`, `summary.xlsx`
  (needs `openpyxl`) or the profiler's run `.zip`. New profiler columns `repo_uid`, `source_key`, `platform`, `host` are
  used when present; older files match by name.
- **repo-metrics output** (`--repo-metrics PATH`; UI: the same **User input** field): from `lh2-tech/repo-metrics`, either the slim
  `repo_metrics.csv` (headers `Repo`, `Logical LOC (excludes blanks & comments)`, `Non-Authored LOC (auto-gen +
  vendored + deps)`, `Duplication Ratio (0.00-1.00)`, `Non-Merge Commit Count`, `Builds & Tests`; name matching only,
  `Repo` is `owner/path`) or the detailed `repo_metrics_detailed.csv` / `repo_metrics.jsonl` (columns `repo`, `platform`,
  `host`, `repo_uid`, `source_key`, `logical_loc`, `non_authored_loc`, `vendored_loc`, `duplication_ratio`,
  `duplication_pct`, `non_merge_commits`, ...). The shape is detected from the header.

In the UI both are one optional **User input** field (choose or drop one or two files; `.csv .xlsx .zip .jsonl .json`).
The server decides which kind each file is from its *content*, never its name, with the same readers the CLI uses
(`POST /api/user-input`; repo-metrics is tried first because a detailed repo-metrics CSV also has a `repo` column, then
the profiler reader, which also reads the profiler's `.zip` / `.xlsx`). A file that is neither is refused with a message
naming both accepted kinds. Each recognised kind is listed (file name, kind, repos) with its own **Remove** button; a second
file of the same kind replaces the first. Repos are auto-selected; `Match against` and the tolerances work as before.
(`/api/profiler` and `/api/repo-metrics` still exist.)

The report records which *kinds* of input were given (`"user_input": {"supplied": ["profiler", "repo_metrics"]}`),
never their file names or paths. The run folder keeps a copy as `profiler-<name>` / `repo-metrics-<name>` for resume.

**Matching** (per input): `repo_uid` (only if unique on both sides), then `source_key` (unique on both sides), then
the exact name tiers (full path, `owner/repo`, bare name, each unique on both sides; flagged `matched_by: "name"`, low
confidence). A name or id shared by two rows or two repos is left unmatched and listed in `ambiguous_match`, never
guessed. A repo_uid shared by two repos of the run (same code in two orgs, a mirror, a fork) never matches on its own;
both are listed in `same_code_other_source`.

**Ids** (`repo_id.py`, spec v1, shared with the profiler, repo-metrics and Squirrel): `repo_uid` hashes the root commits
of the *declared default branch* (the archive's record, else the source snapshot, else HEAD; never the measured branch);
`source_key` hashes the host and path (GitHub `owner/repo`, GitLab full namespace, Bitbucket `workspace/slug`; the host
is the run's `--api-base`, no token ever). Both are computed from the archive's git data before any redaction. A
GitLab `project.bundle` is unbundled into a temp bare repo that is deleted again. `uid_basis` says `roots`, `shallow`,
`empty` or `non-git` (then `repo_uid` is null).

**Tolerances.** `--loc-tolerance` / `--pr-tolerance` (UI: two fields, default 5 %). Every input value is a floor:
`diff_pct = (migration - input) / input * 100`; at or above the input is OK, lower by up to the tolerance is OK, lower
by more is a mismatch; an input of 0 or blank is not comparable (`ok: null`, never a mismatch). Mismatch-capable:
profiler `loc` and `merged_prs` (`local_merges` when blank); repo-metrics `logical_loc`, `non_authored_loc`,
`non_merge_commits` (LOC tolerance). Informational only (`ok` is not a mismatch): profiler `commits`
(vs `total_commits`) and repo-metrics `duplication_ratio` (the engines can differ).

Keys in `repos`: the `repo_uid`; when it is null the `source_key`; else `n-` + the first 16 hex of sha256(name). When
two repos share a uid the later one (by name) is keyed by its `source_key`, so both stay separate. Keys can therefore
change mid-run until `complete`.

Metrics per repo (all computed whatever the input; LOC and duplication measure the measured branch, which is the
profiler row's `measured_branch`, else the declared default branch, else HEAD; checked out into a temp folder with no
hooks and no LFS smudge, deleted afterwards):

| Field | How |
|---|---|
| `valid` | the archive opens and holds git data (`repositories/<owner>/<repo>.git`, GitLab `project.bundle`, Bitbucket `<repo>.git`) from which `git` reads a commit; otherwise `false` with `valid_reason` |
| `visibility` | the archive's repository record, else `extras/<repo>/repo-metadata.json`, else the for-check snapshot; `null` with a reason when none says |
| `metrics.loc` | `scc --format json` (pinned `SCC_VERSION=3.7.0`, same as the profiler), every kind (code, comment, blank, lines, complexity, files; bytes in the total) summed per language and overall. `null` with a reason when `scc` is not installed |
| `vendored_loc`, `non_authored_loc` | as repo-metrics: total code minus code excluding `vendor,node_modules,dist,build,generated,migrations`; total code minus code with `--no-gen --no-min-gen` and the same dirs excluded |
| `metrics.commits` | `total`, `merge` (`git rev-list --merges --count`), `non_merge` (`--no-merges`, commits whose subject has the word "revert" dropped, like repo-metrics) |
| `metrics.prs` | PR records in the PR files only (`pull_requests_*.json`, `tree/project/merge_requests.ndjson`, Bitbucket `extras/<repo>/pullrequests.json` when the archive has none), never activity, event or review files. `in_archive`, `merged`, `with_metadata`, sorted `numbers` / `merged_numbers` / `missing_metadata_numbers`, `source_total` (for-check `counts_after`, else `counts_before`), `count_match` (informational), `files` |
| `metrics.duplication` | `jscpd` when on PATH (union of clone line ranges / scanned lines), else a built-in line-window detector (5 normalised lines, 50 tokens); `method` says which and the two are not interchangeable. `ratio` is null with a `reason` when neither can run |
| `source` | what for-check recorded: `counts_before` / `counts_after`, `refs` (sorted `branches_*`, `tags_*`, `pr_heads` numbers), `files_summary` (archive-level object and file counts and bytes), `errors` |

Example (abridged):

```json
{
  "schema_version": 2, "run": "github-20261124T100000Z", "provider": "github",
  "generated_at": "2026-11-24T10:12:03+00:00", "complete": true,
  "tolerances": {"loc_pct": 5.0, "pr_pct": 5.0},
  "user_input": {"supplied": ["profiler", "repo_metrics"]},
  "check_these_repos": {
    "mismatch": [{"repo": "acme/gadgets", "repo_uid": "r1-3f2c...", "reasons": ["loc 7.2% below profiler (9280 vs 10000)"]}],
    "not_migrated": ["acme/broken"], "not_in_user_input": ["acme/extra-tool"], "ambiguous_match": [],
    "same_code_other_source": [{"repo_uid": "r1-9a1b...", "repos": ["org-a/tool", "org-b/tool"]}],
    "match_basis_counts": {"uid": 2, "source_key": 0, "name": 1}
  },
  "failed_downloads": [{"repo": "acme/broken", "error": "HTTP 404 POST /orgs/acme/migrations"}],
  "repos": {
    "r1-3f2c...": {
      "name": "acme/gadgets", "archive": "acme-gadgets-42.tar.gz",
      "ids": {"repo_uid": "r1-3f2c...", "source_key": "s1-77d0...", "id_version": "1", "uid_basis": "roots",
              "uid_branch": "main", "root_count": 1},
      "valid": true, "valid_reason": "", "visibility": "private", "visibility_source": "archive",
      "metrics": {
        "loc": {"scc_version": "3.7.0", "branch": "main", "commit": "3f2c...",
                "total": {"code": 9280, "comment": 800, "blank": 1200, "lines": 11280, "complexity": 400,
                          "files": 90, "bytes": 380000},
                "by_language": {"Python": {"code": 9280, "comment": 800, "blank": 1200, "lines": 11280,
                                           "complexity": 400, "files": 90}}},
        "vendored_loc": 0, "non_authored_loc": 120,
        "commits": {"total": 310, "non_merge": 270, "merge": 40},
        "prs": {"in_archive": 12, "merged": 9, "with_metadata": 12, "numbers": [1, 2, 3], "merged_numbers": [1, 3],
                "missing_metadata_numbers": [], "source_total": 12, "count_match": true,
                "files": ["pull_requests_000001.json"]},
        "duplication": {"ratio": 0.04, "pct": 4.0, "method": "builtin-line-window: ..."}},
      "source": {"counts_before": {}, "counts_after": {"prs": 12},
                 "refs": {"branches_before": ["main"], "branches_after": ["main"], "tags_before": [],
                          "tags_after": [], "pr_heads": [1, 2, 3]},
                 "files_summary": {"files_count": 6, "files_bytes": 51000, "objects_count": 900, "objects_bytes": 380000},
                 "errors": []},
      "vs_user_input": {
        "profiler": {"matched_by": "uid", "input_repo": "acme/gadgets",
                     "loc": {"migration": 9280, "input": 10000, "diff_pct": -7.2, "ok": false, "reason": ""},
                     "merged_prs": {"migration": 9, "input": 9, "diff_pct": 0.0, "ok": true, "reason": "",
                                    "input_field": "merged_prs"},
                     "commits": {"migration": 310, "input": 310, "diff_pct": 0.0, "ok": true, "reason": "..."}},
        "repo_metrics": {"matched_by": "name", "input_repo": "acme/gadgets", "logical_loc": {"...": "..."},
                         "non_authored_loc": {"...": "..."}, "non_merge_commits": {"...": "..."},
                         "duplication_ratio": {"migration": 0.04, "input": 0.05, "diff": -0.01, "ok": null,
                                               "reason": "informational: ..."}}},
      "mismatch_reasons": ["loc 7.2% below profiler (9280 vs 10000)"], "notes": [], "errors": [],
      "checked_at": "2026-11-24T10:11:58+00:00"}
  }
}
```

`not_migrated` lists input repos with no archive (a failed download, or never reached); while the run is going only the
failures are listed. `not_in_user_input` lists archives matched by no supplied input. `mismatch_reasons` is also set
without user input: an invalid archive is a mismatch. `failed_downloads` is a top-level extra for repos whose archive
never arrived. The UI shows the mismatches as a red banner with a link to download the report
(`/api/check-report/<run>`); it is also in `run-files.zip`.

## Extras: what the archives leave out

`--extras` runs read-only collectors after the export flow and writes them
under `<run>/extras/<target>/`. **The web UI runs every collector by default**
(`everything`) when you press Start. The CLI runs only what you ask for, except
for Bitbucket Cloud, which runs `everything` unless `--extras` names a set
(`--extras none` for the archive alone). Extras are opt out: `--skip-extras a,b`
leaves those out of whatever `--extras` selects, for any provider.
Names go in a comma list;
`all` runs every light collector, `everything` adds the heavy ones (wikis,
CI logs). `--list-extras` prints the names per provider. A
collector that fails (403, feature disabled) is recorded in `manifest.json`
under `extras` and the rest carry on. `--max-items` is how many items each
listing collects (default `0` = no limit); a listing cut at a limit you set is
reported as an issue, never silently.

In the web UI, the word "download" in the page header opens a dialog where
extras can be unticked for the next runs (the choice and the item limit are
remembered in the browser). Leaving everything ticked is the default.

| Provider | Light collectors | Heavy (name them or `everything`) |
|---|---|---|
| `github` | `repo-metadata` `releases` `actions` `actions-artifacts` `hooks` `branch-protection` `dependabot-alerts` `code-scanning` `secret-scanning` `projects-v2` `packages` | `wiki` `actions-logs` |
| `gitlab` | `repo-archive` `wiki-pages` `releases` `pipelines` `hooks` | `wiki` `job-traces` `job-artifacts` `relations-export` |
| `bitbucket` (Cloud) | `repo-metadata` `refs` `commits` `pullrequests` `pr-tasks` `branch-restrictions` `branching-model` `downloads` `snippets` `hooks` `pipelines` `deployments` `forks` | `commit-comments` `commit-diffstat` `test-reports` |
| `bitbucket-dc` | | `archive` |

Not collected on purpose (GitHub, GitLab): issue/PR/commit comments,
discussions, activity and tasks. For Bitbucket Cloud, PR comments, reviews and
activity are in the archive itself (below), and `pr-tasks` / `commit-comments`
are extras.

For Bitbucket Cloud, `commits` and `commit-diffstat` are computed from the
repo's git mirror when the run has one: no API calls instead of one per commit
each. `commit-comments` and `test-reports` have no bulk form on Bitbucket and
still cost one call per commit or step; untick them for a fast run.

Bitbucket Cloud no longer offers commit statuses, commit patches, PR diffs or
pipeline step logs as extras. Patches and PR diffs can be rebuilt from the git
mirror (`git format-patch`, `git diff base...head`). A saved job or script that
still names `commit-statuses`, `commit-patches`, `pr-diffs` or `pipeline-logs`
skips them instead of failing.

The permission each collector needs is listed per step in
[Step 1: the token](#step-1-the-token) (put a Bitbucket token in `BITBUCKET_TOKEN`).

`wiki` shells out to `git` (the image installs it). Credentials are passed
through git's environment config, never the URL or argv.

Bitbucket Cloud has no export archive, so `cli.py bitbucket ws/repo` assembles
one per repo, at GitHub/GitLab parity: `<workspace>-<repo>.tar.gz` holds the
`git clone --mirror` (same token) as `<repo>.git/`, its LFS objects when the
history uses LFS (`git lfs fetch --all`; the image installs git-lfs), a
`refs/pull/<id>/head` for every PR whose source commit the mirror holds, and,
at its root, GitHub-archive-named JSON: `repositories_000001.json`,
`organizations_000001.json`, `pull_requests_000001.json` (every state, with
reviewers and participants), `pull_request_reviews_000001.json`,
`pull_request_review_comments_000001.json` (inline),
`issue_comments_000001.json` (PR conversation), `issue_events_000001.json`,
`raw/pullrequest_activity.json`, `protected_branches_000001.json`,
`releases_000001.json` (the Downloads listing), `webhooks_000001.json`,
`pipelines_000001.json`, `pipeline_schedules_000001.json`, `users_000001.json`
and `schema.json` (what each file is, what Bitbucket does not have, what is
omitted by policy, and any part that failed). The PR history comes from one
repository-wide activity feed, so a repo with 2,000 PRs costs a few hundred
calls, not thousands. A part that fails does not stop the archive; it is listed
in `schema.json` and the run shows it as an issue. A `for-check.csv` is written
beside it like GitHub/GitLab's. The download bundle then puts it in one
`<workspace>-<repo>.zip` with its `extras/<workspace>-<repo>/` files, and
Squirrel pairs the two by that name. The design is in
[docs/bitbucket-cloud-archive.md](docs/bitbucket-cloud-archive.md). A repo git cannot read fails on its own
(with a hint about `read:repository`); a resumed run (`--skip-done`) does not
clone a repo whose archive is already there. Bitbucket serves no pull request
refs to a mirror, hence the `refs/pull/<id>/head` written locally; PRs whose
source commit is gone (deleted branch, fork) are listed in `schema.json`.
`--no-mirror` makes the run extras-only, as before. Bitbucket Data Center (`bitbucket-dc PROJ/repo --api-base URL`,
token `BITBUCKET_DC_TOKEN`) starts and monitors the server-side export job
(`--dc-action export|preview|cancel|none`, `--dc-job-id` for cancel); the
resulting `.tar` is written to the server's shared home, not downloaded here.

In the web UI, one **Bitbucket** button covers both products, the way GitLab
covers gitlab.com and self-hosted: host `bitbucket.org` is Cloud (the assembled archive plus extras),
and `Data Center (self-hosted)` takes a base URL plus an export-job selector
(start, preview, cancel or none). A run's extras and export jobs show in
their own results card.

Additional export options:

- GitHub: `--exclude metadata,git_data,attachments,releases,owner_projects`,
  `--org-metadata-only`; after a successful download `--unlock-repos` (with
  `--lock-repositories`) and `--delete-archive` (irreversible, off by default).
- GitLab: `--upload-url`/`--upload-method`/`--description` make GitLab push the
  export to a URL itself (nothing is downloaded; only the host is logged).

## Downloading a run

**Download everything (.zip)** returns a zip of zips: one `<target>.zip` per
target holding its archive, its `.for-check.csv` and its `extras/` files, plus
`run-files.zip` (manifest and anything else at the top of the run). Runs with
only extras (Bitbucket Cloud) download the same way. The zip is built in a
temp file one target at a time, so it needs roughly the run's size in free
temp space; the request fails with a clear message if that is missing, and the
temp file is removed once the download ends or the browser disconnects.

**Per-repo bundles.** Each `<target>.zip` can also be had on its own, and
`run-files.zip` separately. They are built by the same code as the inner zips
of the combined download, so each file is byte-for-byte that inner zip: the
original `.tar.gz` stored unmodified (same hash), its `.for-check.csv` and
`extras/<dir>/...`, so it can be handed straight to Garmr.

- UI: **Download bundle** beside each finished archive, and a **run-files.zip**
  button in the Archives card (extras-only runs list their bundles in the
  Extras card). Endpoint: `GET /api/archive-bundle/<run>/<name>`; `name` must be
  one the run really contains, anything else is a 404.
- CLI: `--per-repo-bundles` writes the standalone zips into the run folder,
  beside the archives, after the run. Originals are never touched. Each file is
  built to a hidden `.part` file and renamed into place after a disk-space
  check. An existing identical file is left as it is; a different one is never
  overwritten (it is reported and the exit code is 1, delete it to rebuild).
  The generated zips are not swept into `run-files.zip` or the combined
  download on later runs.

## Issues

A run that did not go cleanly no longer says "partial". It shows **N issues**
as a button (in the run header and the run list); clicking it lists each thing
that went wrong: the target, the step, the host's own message, and in plain
words what usually causes it (missing org Owner role, SSO not authorized, a
feature switched off, a rate limit...). The same list is in `manifest.json`
under `issues`, also for runs recorded before this existed. A listing cut off
by the item limit shows up here too.

A collector that ran but could not fetch some of its items (one commit's
statuses, one PR's diff, one pipeline log) is listed as **incomplete**, with
how many items are missing and the first failure. The rest of its data is kept,
and the run counts as partial rather than clean. The same counts are in
`manifest.json` (`item_errors` and `item_error_examples` per collector,
`extras_incomplete` for the run).

## Rate limits and retries

Every API call goes through one place that waits instead of failing: a `429`
waits `Retry-After`; a `403` that says the hourly budget or a secondary limit
is spent waits for the reset; `5xx` and dropped connections back off and retry
a few times. When a response says the budget is almost used, the next call to
that host pauses first. Waits are logged in the run and can be cancelled. A
`POST` (starting a migration) is never repeated after a `5xx` or a dropped
connection, because that could start a second one; it is only retried when the
host clearly did nothing (`429`, rate-limit `403`). A genuine permission `403`
is reported straight away.

A timeout or dropped connection while a response is being read is retried the
same way for reads, and a file download that breaks off (timeout, reset, short
body) starts again a few times; a full disk is not retried.

Bitbucket Cloud has a rolling hourly budget (about 1,000 calls) and its `429`
names no wait, so the tool backs off 1, 2, 4, 8 and then 10 minutes at a time,
about 95 minutes in all, before giving up on a call: long enough for the hour to
roll over. When Bitbucket answers `X-RateLimit-NearLimit: true`, calls to it are
spaced 4 seconds apart until it stops saying so. A Bitbucket `404` whose body
says "Site temporarily unavailable" is treated as an outage and retried.

**Pause instead of retrying.** Bitbucket's limit is a rolling hour (a call frees up exactly one hour after it was made) and
its 429 names no wait (https://support.atlassian.com/bitbucket-cloud/docs/api-request-limits/), so the tool counts its own
calls to `api.bitbucket.org` (budget 1,000 an hour, or `X-RateLimit-Limit` when Bitbucket sends it) and pauses before the
budget runs out, until a quarter of it is free again. If Bitbucket still answers 429 (the same account used elsewhere), the
whole host is paused: the log says `⏸ PAUSED: ... it resumes on its own at HH:MM ... Nothing is sent ... until then`, the
page's status shows `paused · resumes HH:MM`, every repo and thread waits on that one pause, and no call goes out until it
ends, so waiting never pushes the limit further. When the run's own calls explain the limit, the resume time is exact (and
the budget learnt is kept); when they do not (a fresh run on an hour already used up), it waits 15 minutes and tries one
call. A pause is never a failed attempt; a call fails only after 6 pauses in a row. Leave the run going: it resumes and
completes on its own.

**404 means "not there".** A 404 for something a repository simply does not have (no Pipelines, no branching model, one
commit's comments, a deleted branch) is logged as `unavailable for this repo, not an error` and is not counted as a failure.
When every call for a repository answers 404, the repository itself is missing or the token cannot see it, and that stays an
error.

The per-commit collectors (`commit-comments`, `commit-diffstat` without a
mirror) make one call per commit each, so on a long history they take
hours under that budget. They are heavy (left out of `all`), and the run log says
up front what they cost when they are selected.

## Paging

Listings follow the `Link: rel="next"` header the host sends, not a guessed
`?page=N` (Dependabot and secret-scanning alerts only take cursors, so
`page=2` would repeat page 1). The repo picker loads one page at a time as you
scroll, so there is no cap on how many repos it can list, and keeps loading
while a filter is active so a match on a later page is not missed. Counts show
a `+` until everything is loaded. Organizations that enforce SAML SSO only
appear once the token is authorized for them; when GitHub says results are
hidden for that reason, the picker says so.

## Secrets in collected data

Extras are scrubbed before they are written: JSON fields named like secrets
(`secret`, `token`, `password`, `api_key`, ...) are blanked, which includes the
leaked value in a secret-scanning alert, and strings go through the same
patterns as the run log (tokens, `Authorization` headers, URLs with
credentials, Slack/Discord/Teams webhook URLs, private-key blocks). CI logs
(Actions log zips, GitLab job traces, Bitbucket pipeline logs) are scrubbed
after download. Source diffs, patches and build artifacts are repository
content and are left as they are.

## Safety checks

- Repository names are validated before anything runs (letters, digits and
  `. _ - ~` separated by `/`; no `..`, spaces, `;` or `?`).
- A pagination link is only followed on the host the listing started from, so
  the token cannot be sent elsewhere; only `http(s)` URLs are ever opened.
- A file name that comes from an API response cannot write outside its target
  folder (symlinks included).
- A run refuses to start with under 512 MB free; the download zip checks its
  own space first; scrubbing a zip is skipped past 256 MB uncompressed.
- `--delete-archive` only deletes from GitHub after the downloaded file is
  exactly the size GitHub announced and opens as a tarball; otherwise it keeps
  the remote copy and says why.
- The run zip leaves out symlinks and unfinished `.part` files.

## Invariants (DataLabs workspace)

- **Tokens** come from `DataLabs/.env` (`GH_TOKEN`/`GITHUB_TOKEN`,
  `GITLAB_TOKEN`) via `datalabs_paths`; a PAT typed into the UI overrides for
  that run only and is never persisted or logged (only masked).
- **Outputs**: `outputs/migration-downloader/<run>/` — the tarballs plus a
  `manifest.json` per run (targets, migration ids, sizes, checksums, errors),
  and `.jobs/` for the run records. Nothing is written anywhere else; no clone
  store is touched.
- `bootstrap.py` resolves `datalabs_paths` from the workspace root first and
  `vendor/` only as a fallback, so the vendored copy the image needs can never
  shadow the real one. `./docker-build.sh` refreshes it.

## Notes

- Each target gets its own migration (one tarball per repo) unless
  `--single-archive` / the matching UI checkbox is set, which puts every repo in
  one GitHub migration and one tarball.
- Org migrations need the PAT to hold `admin:org` and the user to be an Owner or
  hold the Migrator role.
- Archives are GitHub/GitLab *migration* tarballs, not git clones — unpack them
  before feeding anything that expects a working tree.
- `--api-base` targets GitHub Enterprise or a self-hosted GitLab.
- Downloads stream to `<name>.tar.gz.part` and are renamed on completion, so a
  killed run never leaves a truncated file that looks finished.

## Tests

```bash
python3 -m pytest tests          # offline: any real network call fails the test
```

`tests/conftest.py` blocks the network and replaces sleeping with a no-op.
`tests/test_packaging.py` fails if a module is missing from the Dockerfile
`COPY` line, which would otherwise only show up as an ImportError in the
container.
