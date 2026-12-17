# Migration downloader — UI + CLI for the GitHub/GitLab migration APIs.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    MD_HOST=0.0.0.0 \
    MD_PORT=8765 \
    DATALABS_ENV_FILE=/app/secrets/.env \
    DATALABS_OUTPUTS_DIR=/data/outputs

WORKDIR /app

ARG TARGETARCH=amd64
# same scc as the Codebase Profiler, so check-report.json measures LOC exactly the way the profiler did
ARG SCC_VERSION=3.7.0

# git backs the `wiki` extras and the archive checks; curl only fetches scc below
RUN apt-get update \
 && apt-get install -y --no-install-recommends git git-lfs ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    case "${TARGETARCH}" in \
      arm64) SCC_ARCH=arm64 ;; \
      *) SCC_ARCH=x86_64 ;; \
    esac; \
    for attempt in 1 2 3; do \
      curl -fsSL "https://github.com/boyter/scc/releases/download/v${SCC_VERSION}/scc_Linux_${SCC_ARCH}.tar.gz" \
        -o /tmp/scc.tgz && break || ([ $attempt -eq 3 ] && exit 1); \
      sleep 2; \
    done; \
    tar -xzf /tmp/scc.tgz -C /usr/local/bin scc; \
    rm /tmp/scc.tgz; \
    scc --version

COPY requirements.txt ./
RUN pip install -r requirements.txt

# vendor/datalabs_paths.py is the workspace's single definition of the three
# invariants; bootstrap.py prefers the real workspace copy on the host and this
# vendored one inside the image, so the container needs no repo-root mount.
COPY bootstrap.py errors.py ratelimit.py safety.py bundle.py migration_api.py supplementary.py bitbucket.py bitbucket_archive.py bitbucket_git.py codecommit.py for_check.py repo_id.py report_metrics.py check_report.py runner.py jobstore.py redact.py app.py cli.py ./
COPY vendor/ ./vendor/
COPY templates/ ./templates/

RUN useradd --create-home --uid 10001 md \
 && mkdir -p /data/outputs /app/secrets \
 && chown -R md:md /data /app
USER md

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=4s --start-period=5s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8765/api/runs',timeout=3)"

CMD ["python", "app.py"]
