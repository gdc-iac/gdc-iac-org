-- Copyright 2026 Google LLC
--
-- Licensed under the Apache License, Version 2.0 (the "License");
-- you may not use this file except in compliance with the License.
-- You may obtain a copy of the License at
--
--     http://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing, software
-- distributed under the License is distributed on an "AS IS" BASIS,
-- WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
-- See the License for the specific language governing permissions and
-- limitations under the License.

-- Standalone idempotent DDL migration for the optional Per-Project Resource Quota
-- materialised read index (`platform_jobs.project_quota_index`).
-- Safe to apply repeatedly against both fresh and upgraded Pattern 15 PostgreSQL DBClusters:
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f example-app/job-manager/sql/002_project_quota_index.sql

CREATE SCHEMA IF NOT EXISTS platform_jobs;

CREATE TABLE IF NOT EXISTS platform_jobs.project_quota_index (
    project_id              TEXT PRIMARY KEY,
    shard_key               TEXT NOT NULL DEFAULT 'all',
    tier_ref                TEXT NOT NULL DEFAULT '',
    enforcement_tier        TEXT NOT NULL DEFAULT 'prod-mr-only',
    breach_action           TEXT NOT NULL DEFAULT 'gitops-mr-export',
    health                  TEXT NOT NULL DEFAULT 'healthy' CHECK (health IN ('healthy', 'attention', 'breach')),
    peak_util_pct           DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    ci_freeze_recommended   BOOLEAN NOT NULL DEFAULT FALSE,
    unlimited_count         INTEGER NOT NULL DEFAULT 0,
    finding_count           INTEGER NOT NULL DEFAULT 0,
    last_run_id             TEXT NOT NULL DEFAULT '',
    policy_json             JSONB NOT NULL DEFAULT '{}'::jsonb,
    headroom_json           JSONB NOT NULL DEFAULT '[]'::jsonb,
    findings_json           JSONB NOT NULL DEFAULT '[]'::jsonb,
    mr_exports_json         JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_project_quota_index_triage
    ON platform_jobs.project_quota_index (shard_key, health, peak_util_pct DESC);

CREATE INDEX IF NOT EXISTS idx_project_quota_index_health_updated
    ON platform_jobs.project_quota_index (health, updated_at DESC);
