# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Pattern 15 Per-Project Resource Quota Enforcement Worker (`p15-project-quota-job`)
# Hardened multi-stage image adhering to PSS Restricted (`USER 65532:65532`, read-only rootfs).
# Run `p15-job-orchestrator/scripts/build.sh` (or copy `example-app/common` into this directory)
# before building.

FROM python:3.11-slim AS builder

WORKDIR /build
RUN apt-get update && apt-get dist-upgrade -y && \
    apt-get install -y --no-install-recommends ca-certificates && \
    rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade "pip>=25.1" "setuptools>=78.1.1" "wheel>=0.45.1" && \
    pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HOME=/tmp

RUN apt-get update && apt-get dist-upgrade -y && \
    apt-get install -y --no-install-recommends ca-certificates && \
    (pip uninstall -y setuptools wheel || true) && \
    groupadd -g 65532 nonroot && \
    useradd -u 65532 -g 65532 -M -s /usr/sbin/nologin nonroot && \
    rm -rf /usr/local/lib/python3.11/ensurepip \
           /usr/lib/python3/dist-packages/setuptools* \
           /usr/local/lib/python3.11/site-packages/pip* \
           /usr/local/lib/python3.11/site-packages/setuptools* \
           /usr/local/lib/python3.11/site-packages/wheel* \
           /usr/local/bin/pip* \
           /usr/local/lib/python3.11/site-packages/distutils-precedence.pth \
           /var/lib/apt/lists/*

WORKDIR /app
COPY --from=builder /install /usr/local
COPY --chown=65532:65532 common/ /app/common/
COPY --chown=65532:65532 p15_jobs/ /app/p15_jobs/

USER 65532:65532

# Build-time entrypoint smoke verification
RUN python3 -c "import p15_jobs.quota_common, p15_jobs.pg_index, p15_jobs.k8s_registry, p15_jobs.quota_enforcer, p15_jobs.runner, p15_jobs.auth_oidc, p15_jobs.aggregator, p15_jobs.ui_assets, p15_jobs.dashboard, common.storage; print('project-quota-worker-ok')"

ENTRYPOINT ["python3", "-m", "p15_jobs.runner"]
