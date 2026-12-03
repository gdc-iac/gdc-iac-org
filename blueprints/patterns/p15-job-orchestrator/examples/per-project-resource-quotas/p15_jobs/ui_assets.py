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
"""100% Offline, CDN-Free, XSS-Safe HTML/CSS/JS UI Renderer for the Quotas Dashboard (:8088)."""

from __future__ import annotations


def render_dashboard_html(require_oidc_auth: bool = True, pkce_enabled: bool = False) -> str:
    """Return 100% offline, CDN-free, XSS-safe HTML dashboard (OIDC-gated & 100-project scalable)."""
    auth_flag = "true" if require_oidc_auth else "false"
    pkce_flag = "true" if pkce_enabled else "false"
    template = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GDC Per-Project Resource Quotas Dashboard — Pattern 15</title>
<style>
  :root {
    --bg: #f8fafd; --surface: #ffffff; --surface-2: #f1f5fb; --border: #dadce0;
    --text: #202124; --muted: #5f6368; --blue: #1a73e8; --blue-bg: #e8f0fe;
    --green: #188038; --green-bg: #e6f4ea; --amber: #b06000; --amber-bg: #fef7e0;
    --red: #c5221f; --red-bg: #fce8e6; --radius: 10px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text); line-height: 1.45; }
  header {
    background: #174ea6; color: #fff; padding: 14px 24px;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
    border-bottom: 3px solid #4285f4;
  }
  .brand h1 { margin: 0; font-size: 18px; font-weight: 600; letter-spacing: -0.2px; }
  .brand .sub { font-size: 12px; color: #d2e3fc; margin-top: 2px; }
  .hdr-right { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .pill {
    font-size: 11.5px; padding: 4px 10px; border-radius: 999px;
    background: rgba(255,255,255,0.16); color: #fff; font-family: var(--mono);
  }
  .pill-auth { background: rgba(52,168,83,0.32); border: 1px solid rgba(255,255,255,0.35); }
  main { max-width: 1420px; margin: 0 auto; padding: 18px 24px 48px; }
  .auth-card {
    max-width: 720px; margin: 48px auto; background: var(--surface); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 24px 26px; box-shadow: 0 2px 10px rgba(60,64,67,0.08);
  }
  .auth-card h2 { margin: 0 0 6px; font-size: 19px; }
  .auth-row { display: flex; gap: 8px; margin-top: 14px; }
  .auth-row input { flex: 1; }
  .toolbar {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
    background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 12px 16px; margin-bottom: 14px;
  }
  .toolbar-left, .toolbar-right { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  select, input[type="text"], input[type="password"], input[type="number"] {
    padding: 7px 10px; border: 1px solid var(--border); border-radius: 6px;
    font-size: 13px; background: #fff; color: var(--text);
  }
  .btn {
    border: 1px solid var(--border); background: #fff; color: var(--text);
    padding: 6px 12px; border-radius: 6px; font-size: 12.5px; font-weight: 500; cursor: pointer;
    text-decoration: none; display: inline-flex; align-items: center; gap: 5px;
  }
  .btn:hover { background: var(--surface-2); }
  .btn-primary { background: var(--blue); border-color: var(--blue); color: #fff; }
  .btn-primary:hover { background: #1557b0; }
  .btn-ghost { background: rgba(255,255,255,0.14); border-color: rgba(255,255,255,0.35); color: #fff; }
  .btn-ghost:hover { background: rgba(255,255,255,0.24); }
  .btn-sm { padding: 4px 9px; font-size: 11.5px; }
  .chip-group { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    border: 1px solid var(--border); background: #fff; border-radius: 999px;
    padding: 4px 11px; font-size: 12px; font-weight: 500; cursor: pointer;
  }
  .chip.active { background: var(--blue); border-color: var(--blue); color: #fff; }
  .kpi-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 12px; margin-bottom: 14px;
  }
  .kpi-card {
    background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 13px 15px; border-top: 3px solid var(--blue);
  }
  .kpi-card.ok { border-top-color: var(--green); }
  .kpi-card.warn { border-top-color: #f29900; }
  .kpi-card.breach { border-top-color: var(--red); }
  .kpi-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; }
  .kpi-val { font-size: 25px; font-weight: 700; margin-top: 3px; font-variant-numeric: tabular-nums; }
  .kpi-sub { font-size: 11px; color: var(--muted); margin-top: 2px; font-family: var(--mono); }
  .banner {
    background: var(--blue-bg); border: 1px solid #aecbfa; color: #174ea6;
    padding: 10px 14px; border-radius: 8px; margin-bottom: 14px; font-size: 13px;
  }
  .banner.err { background: var(--red-bg); border-color: #f6aea9; color: var(--red); }
  .card {
    background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
    margin-bottom: 16px; overflow: hidden; box-shadow: 0 1px 2px rgba(60,64,67,0.06);
  }
  .card-hdr {
    padding: 12px 16px; background: var(--surface-2); border-bottom: 1px solid var(--border);
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
  }
  .card-hdr h2 { margin: 0; font-size: 15.5px; }
  .card-body { padding: 14px 16px; }
  .badge {
    font-size: 10.5px; font-weight: 600; padding: 2px 8px; border-radius: 999px;
    text-transform: uppercase; letter-spacing: 0.3px; display: inline-block; white-space: nowrap;
  }
  .badge-healthy, .badge-ok { background: var(--green-bg); color: var(--green); }
  .badge-attention, .badge-warn, .badge-critical-warn, .badge-medium { background: var(--amber-bg); color: var(--amber); }
  .badge-breach, .badge-critical, .badge-high { background: var(--red-bg); color: var(--red); }
  .badge-info { background: var(--blue-bg); color: var(--blue); }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #eceff1; vertical-align: middle; }
  th { font-size: 11px; text-transform: uppercase; color: var(--muted); background: var(--surface-2); white-space: nowrap; }
  th.sortable { cursor: pointer; user-select: none; }
  th.sortable:hover { color: var(--blue); }
  tbody tr:hover { background: #f8fbff; }
  .mini-bar { width: 84px; height: 7px; background: #e8eaed; border-radius: 999px; overflow: hidden; display: inline-block; vertical-align: middle; margin-right: 6px; }
  .bar-track { height: 8px; background: #e8eaed; border-radius: 999px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 999px; }
  .bar-ok { background: var(--green); }
  .bar-warn { background: #f29900; }
  .bar-breach { background: var(--red); }
  .pager {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    padding: 10px 16px; background: var(--surface-2); border-top: 1px solid var(--border); font-size: 12.5px;
  }
  .planes-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; }
  .plane-box { border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px; background: #fff; }
  .plane-box h3 { margin: 0 0 10px; font-size: 12.5px; text-transform: uppercase; color: var(--muted); }
  .metric-row { margin-bottom: 9px; }
  .metric-top { display: flex; justify-content: space-between; gap: 8px; font-size: 12px; margin-bottom: 3px; }
  .mono { font-family: var(--mono); }
  .muted { color: var(--muted); }
  .native-caps { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; padding-top: 9px; border-top: 1px dashed var(--border); font-size: 12px; }
  .cap-chip { background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; padding: 4px 9px; font-family: var(--mono); }
  pre.code-out {
    background: #1e222a; color: #e6edf3; padding: 12px; border-radius: 8px;
    overflow-x: auto; font-size: 11.5px; margin: 8px 0 0; max-height: 320px; font-family: var(--mono);
  }
  .drawer-backdrop {
    position: fixed; inset: 0; background: rgba(32,33,36,0.45);
    display: none; justify-content: flex-end; z-index: 50;
  }
  .drawer-backdrop.open { display: flex; }
  .drawer {
    width: min(760px, 96vw); background: #fff; height: 100%; overflow-y: auto;
    padding: 20px 22px; box-shadow: -4px 0 24px rgba(0,0,0,0.18);
  }
  .drawer-hdr {
    display: flex; justify-content: space-between; align-items: center;
    border-bottom: 1px solid var(--border); padding-bottom: 12px; margin-bottom: 14px;
  }
  .drawer-hdr h2 { margin: 0; font-size: 17px; }
  .form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-bottom: 12px; }
  .field label { display: block; font-size: 11.5px; font-weight: 600; color: var(--muted); margin-bottom: 3px; }
  .field input, .field select { width: 100%; }
  .tier-row { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
  .preview-box { background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; margin-bottom: 12px; font-size: 12.5px; }
  .hidden { display: none !important; }
  @media (max-width: 720px) { .planes-grid, .form-grid { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>GDC Per-Project Resource Quotas Dashboard</h1>
    <div class="sub">Pattern 15 Multi-Shard Governance &mdash; Plane 1 Kubernetes ResourceQuotas + Plane 2 GDC IaaS/PaaS Caps (OIDC-Protected &bull; GitOps-First)</div>
  </div>
  <div class="hdr-right">
    <span class="pill" id="pill-storage">storage: --</span>
    <span class="pill" id="pill-shards">shards: --</span>
    <span class="pill pill-auth" id="pill-user">Not signed in</span>
    <button class="btn btn-ghost hidden" id="btn-logout" type="button">Sign Out</button>
  </div>
</header>

<main>
  <!-- OIDC Sign-In Gate (shown whenever REQUIRE_OIDC_AUTH=true and user has no session) -->
  <section id="auth-gate" class="auth-card hidden">
    <h2>Sign In to Per-Project Resource Quotas Dashboard</h2>
    <p class="muted" style="margin:4px 0 0;font-size:13px;">
      Protected by Keycloak OIDC RS256 JWKS verification + surface-isolated <code>HttpOnly</code> session cookie,
      mapped directly to GDC project IAM roles/groups.
      <strong>Platform Administrators (<code>pa-job-admin</code>)</strong> view all onboarded projects and the GitOps Adjustment Planner;
      <strong>Application Operators / Viewers</strong> view only projects granted to their IdP group/role.
    </p>
    <div id="pkce-row" class="hidden" style="margin-top:14px;">
      <a class="btn btn-primary" id="btn-pkce-login" href="/auth/login">Sign In via Keycloak OIDC SSO (PKCE S256)</a>
    </div>
    <div class="auth-row">
      <input id="oidc-jwt-input" type="password" placeholder="Paste Keycloak RS256 Bearer JWT (POST /auth/oidc/session)">
      <button class="btn btn-primary" id="btn-oidc-login" type="button">Sign In with Keycloak JWT</button>
    </div>
    <div id="auth-err" class="banner err hidden" style="margin-top:12px;"></div>
  </section>

  <!-- Main Authenticated Dashboard Surface -->
  <div id="app-shell" class="hidden">
    <div id="status-banner" class="banner hidden"></div>

    <section class="kpi-grid">
      <div class="kpi-card"><div class="kpi-label">Governed Projects</div><div class="kpi-val" id="kpi-projects">-</div><div class="kpi-sub" id="kpi-projects-sub"></div></div>
      <div class="kpi-card breach"><div class="kpi-label">Breached Projects</div><div class="kpi-val" id="kpi-breach-proj">-</div><div class="kpi-sub" id="kpi-breach-metrics"></div></div>
      <div class="kpi-card warn"><div class="kpi-label">Attention / Drift / -1</div><div class="kpi-val" id="kpi-attn-proj">-</div><div class="kpi-sub" id="kpi-warn-metrics"></div></div>
      <div class="kpi-card ok"><div class="kpi-label">Healthy Projects</div><div class="kpi-val" id="kpi-ok-proj">-</div><div class="kpi-sub" id="kpi-ok-metrics"></div></div>
      <div class="kpi-card"><div class="kpi-label">Active Findings / MRs</div><div class="kpi-val" id="kpi-findings">-</div><div class="kpi-sub" id="kpi-mrs-sub"></div></div>
    </section>

    <section class="toolbar">
      <div class="toolbar-left">
        <input type="text" id="search-input" placeholder="Search project, shard, repo, breach policy..." style="width:260px;">
        <div class="chip-group" id="health-chips">
          <button class="chip active" data-health="" type="button">All</button>
          <button class="chip" data-health="breach" type="button">Breach</button>
          <button class="chip" data-health="attention" type="button">Attention</button>
          <button class="chip" data-health="healthy" type="button">Healthy</button>
        </div>
        <select id="shard-filter"><option value="">All Shards</option></select>
      </div>
      <div class="toolbar-right">
        <button class="btn" id="btn-view-toggle" type="button">Switch to Card View</button>
        <button class="btn" id="btn-onboard" type="button">+ Plan New Project (GitOps)</button>
        <a class="btn" href="/api/v1/quotas/headroom.csv" download="project-quota-headroom.csv">Download CSV</a>
        <button class="btn btn-primary" id="btn-refresh" type="button">Refresh Live</button>
      </div>
    </section>

    <!-- Scalable Portfolio Summary Table (default at scale) -->
    <section class="card" id="portfolio-table-card">
      <div class="card-hdr">
        <h2 id="table-title">Project Quota Portfolio</h2>
        <div style="display:flex;gap:8px;align-items:center;">
          <label for="page-size" class="muted" style="font-size:12px;">Rows:</label>
          <select id="page-size">
            <option value="25" selected>25</option>
            <option value="50">50</option>
            <option value="100">100</option>
            <option value="1000">All</option>
          </select>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th class="sortable" data-sort="project_id">Project ID</th>
              <th class="sortable" data-sort="shard">Shard</th>
              <th class="sortable" data-sort="health">Health</th>
              <th>Breach Policy</th>
              <th class="sortable" data-sort="peak_util_pct">Peak Util %</th>
              <th>Plane 1 (CPU / Mem / Pods)</th>
              <th>Plane 2 (VM vCPU / RAM / DB)</th>
              <th>Unlimited (-1)</th>
              <th class="sortable" data-sort="findings">Findings</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody id="portfolio-tbody"></tbody>
        </table>
      </div>
      <div class="pager">
        <span id="pager-info" class="muted"></span>
        <div style="display:flex;gap:6px;">
          <button class="btn btn-sm" id="btn-prev" type="button">&larr; Prev</button>
          <button class="btn btn-sm" id="btn-next" type="button">Next &rarr;</button>
        </div>
      </div>
    </section>

    <!-- Card View (optional for small portfolios) -->
    <section id="cards-container" class="hidden"></section>

    <!-- Multi-Shard Freshness & Audit Timeline -->
    <section class="card">
      <div class="card-hdr">
        <h2>Multi-Shard Audit Freshness &amp; WAL Timeline</h2>
        <span class="mono muted" style="font-size:12px;" id="history-meta"></span>
      </div>
      <div class="card-body table-wrap" id="shard-status-body"></div>
    </section>
  </div>
</main>

<!-- Click-to-Inspect Single Project Detail Drawer -->
<div class="drawer-backdrop" id="inspect-backdrop" aria-hidden="true">
  <div class="drawer" role="dialog" aria-label="Project Quota Detail">
    <div class="drawer-hdr">
      <h2 id="inspect-title">Project Detail</h2>
      <div style="display:flex;gap:8px;">
        <button class="btn btn-primary" id="btn-inspect-plan" type="button">Plan Adjustment (GitOps)</button>
        <button class="btn" id="btn-close-inspect" type="button">Close</button>
      </div>
    </div>
    <div id="inspect-body"></div>
  </div>
</div>

<!-- Read-Only GitOps Quota Adjustment & New Project Planner Drawer -->
<div class="drawer-backdrop" id="planner-backdrop" aria-hidden="true">
  <div class="drawer" role="dialog" aria-label="Plan Quota Adjustment">
    <div class="drawer-hdr">
      <h2 id="planner-title">Plan Project Quota Adjustment (GitOps)</h2>
      <button class="btn" id="btn-close-planner" type="button">Close</button>
    </div>
    <div class="banner">
      Read-only GitOps planner: adjust caps or breach behaviour below to preview recalculated utilisation and generate a standalone per-project <code>ConfigMap/p15-quota-proj-&lt;id&gt;</code> + PA-locked <code>ResourceQuota</code> for Argo CD / Flux. Production tiers (<code>prod-*</code>) automatically prohibit workload deletion.
    </div>
    <div class="tier-row">
      <span class="muted" style="font-size:12px;font-weight:600;align-self:center;">T-Shirt Preset:</span>
      <button class="btn btn-sm" type="button" data-tier="small">Tier S (Sandbox)</button>
      <button class="btn btn-sm" type="button" data-tier="medium">Tier M (Standard App)</button>
      <button class="btn btn-sm" type="button" data-tier="large">Tier L (Analytics / AI)</button>
    </div>
    <div class="form-grid">
      <div class="field"><label>Project ID</label><input type="text" id="f-project-id" placeholder="proj-payments"></div>
      <div class="field"><label>Shard</label><input type="text" id="f-shard" value="shard-00"></div>
      <div class="field"><label>Enforcement Tier</label>
        <select id="f-tier">
          <option value="prod-mr-only">prod-mr-only (Production)</option>
          <option value="nonprod-hitl">nonprod-hitl (Non-Prod Four-Eyes)</option>
          <option value="nonprod-audit">nonprod-audit (Sandbox Audit)</option>
        </select>
      </div>
      <div class="field"><label>Breach Behaviour (<code>breach_action</code>)</label>
        <select id="f-breach-action">
          <option value="gitops-mr-export">gitops-mr-export (Default Prod MR + Alert)</option>
          <option value="block-ci-and-mr">block-ci-and-mr (Strict CI Freeze + MR)</option>
          <option value="alert-only">alert-only (Notify &amp; WAL Only)</option>
          <option value="hitl-scale-down">hitl-scale-down (Non-Prod Four-Eyes Only)</option>
        </select>
      </div>
      <div class="field"><label>GitOps Repo</label><input type="text" id="f-repo" placeholder="gitlab.gdc.local/team/proj-iac"></div>
      <div class="field"><label>Warn % / Critical %</label><div style="display:flex;gap:6px;"><input type="number" id="f-warn" value="80" min="1" max="99"><input type="number" id="f-crit" value="95" min="1" max="100"></div></div>
      <div class="field"><label>Plane 1 requests.cpu</label><input type="text" id="f-p1-cpu" value="4"></div>
      <div class="field"><label>Plane 1 requests.memory</label><input type="text" id="f-p1-mem" value="4Gi"></div>
      <div class="field"><label>Plane 1 pods</label><input type="text" id="f-p1-pods" value="20"></div>
      <div class="field"><label>Plane 2 max_vm_vcpu</label><input type="number" id="f-p2-vcpu" value="16" min="0"></div>
      <div class="field"><label>Plane 2 max_vm_ram_gi</label><input type="number" id="f-p2-ram" value="64" min="0"></div>
      <div class="field"><label>Plane 2 max_disk_gib</label><input type="number" id="f-p2-disk" value="1024" min="0"></div>
      <div class="field"><label>Plane 2 max_db_clusters / max_db_vcpu</label><div style="display:flex;gap:6px;"><input type="number" id="f-p2-dbc" value="2" min="0"><input type="number" id="f-p2-dbv" value="8" min="0"></div></div>
      <div class="field"><label>Plane 2 max_cluster_nodes / max_buckets</label><div style="display:flex;gap:6px;"><input type="number" id="f-p2-nodes" value="6" min="0"><input type="number" id="f-p2-bkt" value="4" min="0"></div></div>
      <div class="field"><label>Gemini RPM Cap (no -1)</label><input type="number" id="f-gemini" value="120" min="1"></div>
      <div class="field"><label>Harbor Storage Cap (GiB, immutable)</label><input type="number" id="f-harbor" value="250" min="1"></div>
    </div>
    <div class="preview-box" id="planner-impact">Adjust any cap to preview recalculated headroom against live usage.</div>
    <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;">
      <strong style="font-size:13px;">Generated Per-Project GitOps Manifest (ConfigMap + Plane 1 ResourceQuota)</strong>
      <button class="btn btn-primary" type="button" id="btn-copy-yaml">Copy GitOps Snippet</button>
    </div>
    <pre class="code-out" id="planner-yaml"></pre>
  </div>
</div>

<script>
(function() {
  "use strict";
  const REQUIRE_OIDC = __REQUIRE_OIDC_AUTH__;
  const PKCE_ENABLED = __PKCE_ENABLED__;
  let STATE = null;
  let CSRF_TOKEN = "";
  let VIEW_MODE = "auto";
  let HEALTH_FILTER = "";
  let SORT_BY = "health";
  let SORT_DIR = 1;
  let PAGE = 1;
  let ACTIVE_INSPECT_PROJECT = null;
  let ACTIVE_PLAN_PROJECT = null;

  const TIERS = {
    small:  { tier: "nonprod-audit", breach: "alert-only",       warn: 85, crit: 95, p1Cpu: "2",  p1Mem: "4Gi",  p1Pods: "15", vcpu: 8,  ram: 32,  disk: 512,  dbc: 1, dbv: 2,  nodes: 3,  bkt: 2,  gemini: 30,  harbor: 50 },
    medium: { tier: "prod-mr-only",  breach: "gitops-mr-export", warn: 75, crit: 90, p1Cpu: "8",  p1Mem: "16Gi", p1Pods: "40", vcpu: 16, ram: 64,  disk: 1024, dbc: 2, dbv: 8,  nodes: 6,  bkt: 4,  gemini: 120, harbor: 250 },
    large:  { tier: "prod-mr-only",  breach: "block-ci-and-mr",  warn: 80, crit: 95, p1Cpu: "16", p1Mem: "64Gi", p1Pods: "80", vcpu: 64, ram: 256, disk: 4096, dbc: 4, dbv: 16, nodes: 12, bkt: 10, gemini: 300, harbor: 1000 }
  };

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function(k) {
        if (k === "className") node.className = attrs[k];
        else node.setAttribute(k, attrs[k]);
      });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showBanner(msg, isErr) {
    const b = document.getElementById("status-banner");
    if (!msg) { b.className = "banner hidden"; b.textContent = ""; return; }
    b.className = isErr ? "banner err" : "banner";
    b.textContent = msg;
  }

  function showAuthGate(errMsg) {
    document.getElementById("app-shell").classList.add("hidden");
    document.getElementById("auth-gate").classList.remove("hidden");
    document.getElementById("pkce-row").classList.toggle("hidden", !PKCE_ENABLED);
    document.getElementById("btn-logout").classList.add("hidden");
    document.getElementById("pill-user").textContent = "Not signed in";
    const errEl = document.getElementById("auth-err");
    if (errMsg) { errEl.textContent = errMsg; errEl.classList.remove("hidden"); }
    else { errEl.textContent = ""; errEl.classList.add("hidden"); }
  }

  function statusBarClass(status) {
    const s = String(status || "ok").toLowerCase();
    if (s === "breach") return "bar-breach";
    if (s === "warn" || s === "critical-warn") return "bar-warn";
    return "bar-ok";
  }

  function renderMetricRow(name, used, limit, pct, status, driftNote) {
    const row = el("div", { className: "metric-row" });
    const top = el("div", { className: "metric-top" });
    const left = el("span", { className: "mono", style: "font-weight:600;" }, name);
    if (driftNote) {
      left.appendChild(el("span", { className: "badge badge-breach", style: "margin-left:6px;" }, "DRIFT"));
    }
    const right = el("span", { className: "mono muted" });
    right.appendChild(document.createTextNode(used + " / " + limit + " (" + pct + "%) "));
    right.appendChild(el("span", { className: "badge badge-" + String(status || "ok").toLowerCase() }, String(status || "ok")));
    top.appendChild(left);
    top.appendChild(right);
    const track = el("div", { className: "bar-track" });
    const fill = el("div", { className: "bar-fill " + statusBarClass(status) });
    fill.style.width = Math.min(100, Math.max(0, Number(pct) || 0)) + "%";
    track.appendChild(fill);
    row.appendChild(top);
    row.appendChild(track);
    return row;
  }

  function renderProjectDetailDOM(proj) {
    const wrap = el("div");
    const metaBar = el("div", { className: "preview-box mono" });
    metaBar.textContent =
      "Shard: " + proj.shard +
      (proj.tier_ref ? " | Preset: " + proj.tier_ref : "") +
      " | Tier: " + proj.quotas.enforcement_tier +
      " | Breach Action: " + proj.quotas.breach_action +
      (proj.ci_freeze_recommended ? " [CI FREEZE]" : "") +
      " | Alerts: warn>=" + proj.quotas.warn_pct + "% crit>=" + proj.quotas.critical_pct + "%" +
      " | Repo: " + (proj.gitops_repo || "n/a");
    wrap.appendChild(metaBar);

    const planes = el("div", { className: "planes-grid" });
    const p1Rows = (proj.headroom || []).filter(function(r) { return r.plane === "k8s-user-cluster"; });
    const p2Rows = (proj.headroom || []).filter(function(r) { return r.plane !== "k8s-user-cluster"; });
    const hasDrift = (proj.findings || []).some(function(f) { return f.rule_id === "POL-QUOTA-DRIFT-001"; });

    const p1Box = el("div", { className: "plane-box" });
    p1Box.appendChild(el("h3", null, "Plane 1: Kubernetes ResourceQuotas"));
    if (p1Rows.length > 0) {
      p1Rows.forEach(function(r) {
        const keyShort = String(r.metric || "").replace(/^k8s:/, "");
        const expHard = (proj.quotas.plane1_k8s_resource_quota || {})[keyShort];
        const drifted = hasDrift && expHard && String(expHard) !== String(r.limit).replace(/\.0$/, "");
        p1Box.appendChild(renderMetricRow(r.metric, r.used, r.limit, r.utilisation_pct, r.status, drifted));
      });
    } else {
      Object.keys(proj.quotas.plane1_k8s_resource_quota || {}).forEach(function(k) {
        p1Box.appendChild(renderMetricRow("k8s:" + k, "0", proj.quotas.plane1_k8s_resource_quota[k], "0", "ok", false));
      });
    }
    planes.appendChild(p1Box);

    const p2Box = el("div", { className: "plane-box" });
    p2Box.appendChild(el("h3", null, "Plane 2: GDC IaaS & PaaS Aggregate Caps"));
    if (p2Rows.length > 0) {
      p2Rows.forEach(function(r) {
        p2Box.appendChild(renderMetricRow(r.metric, r.used, r.limit, r.utilisation_pct, r.status, false));
      });
    } else {
      Object.keys(proj.quotas.plane2_caps || {}).forEach(function(k) {
        p2Box.appendChild(renderMetricRow("plane2:" + k, "0", proj.quotas.plane2_caps[k], "0", "ok", false));
      });
    }
    const unlimRules = (proj.findings || []).filter(function(f) { return f.rule_id === "POL-QUOTA-UNLIMITED-004"; });
    const unlimG = unlimRules.some(function(f) { return f.target_kind === "QuotaValue"; });
    const unlimH = unlimRules.some(function(f) { return f.target_kind === "HarborProject"; });
    const nWrap = el("div", { className: "native-caps" });
    const gChip = el("div", { className: "cap-chip" }, "Gemini RPM: " + (proj.quotas.gemini_rpm_cap ?? "unset") + " ");
    gChip.appendChild(el("span", { className: "badge " + (unlimG ? "badge-breach" : "badge-ok") }, unlimG ? "UNLIMITED (-1)" : "CAPPED"));
    const hChip = el("div", { className: "cap-chip" }, "Harbor: " + (proj.quotas.harbor_storage_gb ?? "unset") + " GiB ");
    hChip.appendChild(el("span", { className: "badge " + (unlimH ? "badge-breach" : "badge-ok") }, unlimH ? "UNLIMITED (-1)" : "CAPPED"));
    nWrap.appendChild(gChip);
    nWrap.appendChild(hChip);
    p2Box.appendChild(nWrap);
    planes.appendChild(p2Box);
    wrap.appendChild(planes);

    const fnds = proj.findings || [];
    if (fnds.length > 0) {
      const fWrap = el("div", { style: "margin-top:14px;" });
      fWrap.appendChild(el("h3", { style: "margin:0 0 8px;font-size:13px;" }, "Active Findings & Remediation Actions (" + fnds.length + ")"));
      const tbl = el("table");
      const thead = el("thead");
      const htr = el("tr");
      ["Severity", "Rule", "Target", "Details", "Channel"].forEach(function(h) { htr.appendChild(el("th", null, h)); });
      thead.appendChild(htr); tbl.appendChild(thead);
      const tbody = el("tbody");
      fnds.forEach(function(f) {
        const tr = el("tr");
        const tdS = el("td");
        tdS.appendChild(el("span", { className: "badge badge-" + String(f.severity || "medium").toLowerCase() }, f.severity || "medium"));
        tr.appendChild(tdS);
        tr.appendChild(el("td", { className: "mono" }, f.rule_id || ""));
        tr.appendChild(el("td", { className: "mono" }, (f.target_kind || "") + "/" + (f.target_name || "")));
        const tdR = el("td");
        tdR.appendChild(el("div", null, f.reason || ""));
        if (f.planned_patch && Object.keys(f.planned_patch).length > 0) {
          const det = el("details", { style: "margin-top:4px;" });
          det.appendChild(el("summary", { style: "cursor:pointer;font-size:11.5px;color:var(--blue);" }, "Inspect planned GitOps patch JSON"));
          det.appendChild(el("pre", { className: "code-out" }, JSON.stringify(f.planned_patch, null, 2)));
          tdR.appendChild(det);
        }
        tr.appendChild(tdR);
        tr.appendChild(el("td", { className: "mono" }, f.remediation_channel || "gitops-mr-export"));
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      fWrap.appendChild(tbl);
      wrap.appendChild(fWrap);
    }
    return wrap;
  }

  function openInspect(proj) {
    ACTIVE_INSPECT_PROJECT = proj;
    document.getElementById("inspect-title").textContent = proj.project_id + " [" + proj.health.toUpperCase() + "]";
    const body = document.getElementById("inspect-body");
    body.textContent = "";
    body.appendChild(renderProjectDetailDOM(proj));
    const canPlan = STATE && STATE.viewer && STATE.viewer.is_pa_admin;
    document.getElementById("btn-inspect-plan").classList.toggle("hidden", !canPlan);
    const bd = document.getElementById("inspect-backdrop");
    bd.className = "drawer-backdrop open";
    bd.setAttribute("aria-hidden", "false");
  }

  function closeInspect() {
    const bd = document.getElementById("inspect-backdrop");
    bd.className = "drawer-backdrop";
    bd.setAttribute("aria-hidden", "true");
  }

  function filteredProjects() {
    if (!STATE) return [];
    const q = (document.getElementById("search-input").value || "").trim().toLowerCase();
    const shardVal = document.getElementById("shard-filter").value;
    const rank = { breach: 0, attention: 1, healthy: 2 };
    const list = STATE.projects.filter(function(p) {
      if (HEALTH_FILTER && p.health !== HEALTH_FILTER) return false;
      if (shardVal && p.shard !== shardVal) return false;
      if (q) {
        const hay = (p.project_id + " " + p.shard + " " + p.gitops_repo + " " + p.quotas.breach_action + " " + p.peak_metric).toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });
    list.sort(function(a, b) {
      let cmp = 0;
      if (SORT_BY === "health") cmp = (rank[a.health] - rank[b.health]) || (b.peak_util_pct - a.peak_util_pct);
      else if (SORT_BY === "project_id") cmp = a.project_id.localeCompare(b.project_id);
      else if (SORT_BY === "shard") cmp = a.shard.localeCompare(b.shard) || a.project_id.localeCompare(b.project_id);
      else if (SORT_BY === "peak_util_pct") cmp = b.peak_util_pct - a.peak_util_pct;
      else if (SORT_BY === "findings") cmp = (b.findings.length - a.findings.length);
      return cmp * SORT_DIR;
    });
    return list;
  }

  function render() {
    if (!STATE) return;
    document.getElementById("auth-gate").classList.add("hidden");
    document.getElementById("app-shell").classList.remove("hidden");

    const v = STATE.viewer || {};
    document.getElementById("pill-storage").textContent = "storage: " + STATE.storage_mode + " (" + (STATE.read_backend || "wal") + ")";
    document.getElementById("pill-shards").textContent = "shards: " + (STATE.kpi.shards_active || 0);
    document.getElementById("pill-user").textContent = (v.principal || "user") + " (" + (v.persona || "PA") + ")";
    document.getElementById("btn-logout").classList.toggle("hidden", !REQUIRE_OIDC);
    document.getElementById("btn-onboard").classList.toggle("hidden", !v.is_pa_admin);

    document.getElementById("kpi-projects").textContent = String(STATE.kpi.projects_total);
    document.getElementById("kpi-projects-sub").textContent = "IAM Scope: " + (v.is_pa_admin ? "Org-wide (*)" : (v.allowed_projects || []).join(", "));
    document.getElementById("kpi-breach-proj").textContent = String(STATE.kpi.projects_breach);
    document.getElementById("kpi-breach-metrics").textContent = STATE.kpi.metrics_breach + " metric(s) >100%";
    document.getElementById("kpi-attn-proj").textContent = String(STATE.kpi.projects_attention);
    document.getElementById("kpi-warn-metrics").textContent = STATE.kpi.metrics_warn + " warning metric(s)";
    document.getElementById("kpi-ok-proj").textContent = String(STATE.kpi.projects_healthy);
    document.getElementById("kpi-ok-metrics").textContent = STATE.kpi.metrics_ok + " healthy metric(s)";
    document.getElementById("kpi-findings").textContent = String(STATE.kpi.findings_total);
    document.getElementById("kpi-mrs-sub").textContent = STATE.kpi.gitops_mrs_total + " GitOps MR export(s)";

    document.querySelectorAll("#health-chips .chip").forEach(function(ch) {
      const h = ch.getAttribute("data-health");
      if (h === "") ch.textContent = "All (" + STATE.kpi.projects_total + ")";
      else if (h === "breach") ch.textContent = "Breach (" + STATE.kpi.projects_breach + ")";
      else if (h === "attention") ch.textContent = "Attention (" + STATE.kpi.projects_attention + ")";
      else if (h === "healthy") ch.textContent = "Healthy (" + STATE.kpi.projects_healthy + ")";
      ch.classList.toggle("active", h === HEALTH_FILTER);
    });

    const shardSel = document.getElementById("shard-filter");
    const curShard = shardSel.value;
    const shards = Array.from(new Set(STATE.projects.map(function(p) { return p.shard; }))).sort();
    shardSel.textContent = "";
    shardSel.appendChild(el("option", { value: "" }, "All Shards (" + shards.length + ")"));
    shards.forEach(function(s) { shardSel.appendChild(el("option", { value: s }, s)); });
    shardSel.value = curShard;

    if (!STATE.latest_run) {
      showBanner("Showing PA canonical caps from " + STATE.registry_source + ". Trigger '" + STATE.job_id + "' in Pattern 15 (:8080) to populate live utilisation.", false);
    } else {
      showBanner("", false);
    }

    const effectiveMode = VIEW_MODE === "auto" ? (STATE.projects.length > 6 ? "table" : "cards") : VIEW_MODE;
    document.getElementById("btn-view-toggle").textContent = effectiveMode === "table" ? "Switch to Card View" : "Switch to Portfolio Table";
    document.getElementById("portfolio-table-card").classList.toggle("hidden", effectiveMode !== "table");
    document.getElementById("cards-container").classList.toggle("hidden", effectiveMode === "table");

    const list = filteredProjects();
    const pageSize = Number(document.getElementById("page-size").value) || 25;
    const totalPages = Math.max(1, Math.ceil(list.length / pageSize));
    if (PAGE > totalPages) PAGE = totalPages;
    const startIdx = (PAGE - 1) * pageSize;
    const pageItems = list.slice(startIdx, startIdx + pageSize);

    if (effectiveMode === "table") {
      document.getElementById("table-title").textContent = "Project Quota Portfolio (" + list.length + " matching of " + STATE.projects.length + ")";
      const tbody = document.getElementById("portfolio-tbody");
      tbody.textContent = "";
      if (pageItems.length === 0) {
        const tr = el("tr");
        const td = el("td", { colspan: "10", className: "muted" }, "No projects match the current filter.");
        tr.appendChild(td); tbody.appendChild(tr);
      } else {
        pageItems.forEach(function(p) {
          const tr = el("tr");
          tr.appendChild(el("td", { className: "mono", style: "font-weight:600;" }, p.project_id));
          tr.appendChild(el("td", { className: "mono" }, p.shard));
          const tdH = el("td");
          tdH.appendChild(el("span", { className: "badge badge-" + p.health }, p.health));
          if (p.ci_freeze_recommended) tdH.appendChild(el("span", { className: "badge badge-breach", style: "margin-left:4px;" }, "CI FREEZE"));
          tr.appendChild(tdH);

          const tdBA = el("td");
          tdBA.appendChild(el("span", { className: "badge badge-info" }, p.quotas.breach_action));
          tr.appendChild(tdBA);

          const tdPeak = el("td", { className: "mono" });
          const mb = el("span", { className: "mini-bar" });
          const mf = el("span", { className: "bar-fill " + (p.health === "breach" ? "bar-breach" : (p.peak_util_pct >= p.quotas.warn_pct ? "bar-warn" : "bar-ok")) });
          mf.style.display = "block";
          mf.style.width = Math.min(100, Math.max(0, p.peak_util_pct)) + "%";
          mb.appendChild(mf);
          tdPeak.appendChild(mb);
          tdPeak.appendChild(document.createTextNode(p.peak_util_pct + "%"));
          if (p.peak_metric) tdPeak.appendChild(el("div", { className: "muted", style: "font-size:10.5px;" }, p.peak_metric));
          tr.appendChild(tdPeak);

          const p1 = p.quotas.plane1_k8s_resource_quota || {};
          tr.appendChild(el("td", { className: "mono" }, (p1["requests.cpu"] || "-") + " / " + (p1["requests.memory"] || "-") + " / " + (p1["pods"] || "-")));
          const p2 = p.quotas.plane2_caps || {};
          tr.appendChild(el("td", { className: "mono" }, (p2.max_vm_vcpu ?? "-") + "c / " + (p2.max_vm_ram_gi ?? "-") + "G / " + (p2.max_db_clusters ?? "-") + "db"));

          const tdU = el("td");
          tdU.appendChild(el("span", { className: "badge " + (p.unlimited_count > 0 ? "badge-breach" : "badge-ok") }, p.unlimited_count > 0 ? (p.unlimited_count + " UNLIMITED") : "CAPPED"));
          tr.appendChild(tdU);

          tr.appendChild(el("td", { className: "mono" }, String((p.findings || []).length)));

          const tdAct = el("td", { style: "white-space:nowrap;" });
          const btnI = el("button", { className: "btn btn-sm", type: "button" }, "Inspect");
          btnI.addEventListener("click", function() { openInspect(p); });
          tdAct.appendChild(btnI);
          if (v.is_pa_admin) {
            const btnP = el("button", { className: "btn btn-sm", type: "button", style: "margin-left:4px;" }, "Plan GitOps");
            btnP.addEventListener("click", function() { openPlanner(p); });
            tdAct.appendChild(btnP);
          }
          tr.appendChild(tdAct);
          tbody.appendChild(tr);
        });
      }
      document.getElementById("pager-info").textContent =
        "Showing " + (list.length ? (startIdx + 1) : 0) + "–" + Math.min(list.length, startIdx + pageSize) +
        " of " + list.length + " projects (Page " + PAGE + " / " + totalPages + ")";
      document.getElementById("btn-prev").disabled = PAGE <= 1;
      document.getElementById("btn-next").disabled = PAGE >= totalPages;
    } else {
      const cardsWrap = document.getElementById("cards-container");
      cardsWrap.textContent = "";
      pageItems.forEach(function(p) {
        const card = el("article", { className: "card" });
        const hdr = el("div", { className: "card-hdr" });
        const left = el("div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" });
        left.appendChild(el("h2", null, p.project_id));
        left.appendChild(el("span", { className: "badge badge-" + p.health }, p.health));
        left.appendChild(el("span", { className: "badge badge-info" }, p.quotas.breach_action));
        if (p.ci_freeze_recommended) left.appendChild(el("span", { className: "badge badge-breach" }, "CI FREEZE"));
        hdr.appendChild(left);
        if (v.is_pa_admin) {
          const btnP = el("button", { className: "btn btn-sm", type: "button" }, "Plan Quota Adjustment (GitOps)");
          btnP.addEventListener("click", function() { openPlanner(p); });
          hdr.appendChild(btnP);
        }
        card.appendChild(hdr);
        const body = el("div", { className: "card-body" });
        body.appendChild(renderProjectDetailDOM(p));
        card.appendChild(body);
        cardsWrap.appendChild(card);
      });
    }

    const sBody = document.getElementById("shard-status-body");
    sBody.textContent = "";
    document.getElementById("history-meta").textContent =
      "job=" + STATE.job_id + " | bucket=" + STATE.bucket_name + " | refreshed=" + STATE.generated_at_utc;
    const sList = STATE.shard_status || [];
    if (sList.length === 0) {
      sBody.appendChild(el("div", { className: "muted" }, "No WAL audit runs archived in Object Storage yet."));
    } else {
      const tbl = el("table");
      const htr = el("tr");
      ["Shard Key", "Latest Run ID", "Captured At (UTC)", "Projects", "Findings", "Data Source"].forEach(function(h) { htr.appendChild(el("th", null, h)); });
      const thead = el("thead"); thead.appendChild(htr); tbl.appendChild(thead);
      const tbody = el("tbody");
      sList.forEach(function(s) {
        const tr = el("tr");
        tr.appendChild(el("td", { className: "mono" }, s.shard_key));
        tr.appendChild(el("td", { className: "mono" }, s.run_id));
        tr.appendChild(el("td", { className: "mono" }, s.captured_at_utc));
        tr.appendChild(el("td", { className: "mono" }, String(s.projects_count)));
        tr.appendChild(el("td", { className: "mono" }, String(s.finding_count)));
        tr.appendChild(el("td", { className: "mono" }, s.data_source));
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      sBody.appendChild(tbl);
    }
  }

  function applyTierPreset(tierKey) {
    const t = TIERS[tierKey];
    if (!t) return;
    document.getElementById("f-tier").value = t.tier;
    document.getElementById("f-breach-action").value = t.breach;
    document.getElementById("f-warn").value = t.warn;
    document.getElementById("f-crit").value = t.crit;
    document.getElementById("f-p1-cpu").value = t.p1Cpu;
    document.getElementById("f-p1-mem").value = t.p1Mem;
    document.getElementById("f-p1-pods").value = t.p1Pods;
    document.getElementById("f-p2-vcpu").value = t.vcpu;
    document.getElementById("f-p2-ram").value = t.ram;
    document.getElementById("f-p2-disk").value = t.disk;
    document.getElementById("f-p2-dbc").value = t.dbc;
    document.getElementById("f-p2-dbv").value = t.dbv;
    document.getElementById("f-p2-nodes").value = t.nodes;
    document.getElementById("f-p2-bkt").value = t.bkt;
    document.getElementById("f-gemini").value = t.gemini;
    document.getElementById("f-harbor").value = t.harbor;
    updatePlannerOutput();
  }

  function openPlanner(proj) {
    closeInspect();
    ACTIVE_PLAN_PROJECT = proj || null;
    document.getElementById("planner-title").textContent = proj
      ? "Plan Quota Adjustment: " + proj.project_id
      : "Onboard New Project Quotas (GitOps)";
    if (proj) {
      const q = proj.quotas || {};
      const p1 = q.plane1_k8s_resource_quota || {};
      const p2 = q.plane2_caps || {};
      document.getElementById("f-project-id").value = proj.project_id;
      document.getElementById("f-shard").value = proj.shard || "shard-00";
      document.getElementById("f-tier").value = q.enforcement_tier || "prod-mr-only";
      document.getElementById("f-breach-action").value = q.breach_action || "gitops-mr-export";
      document.getElementById("f-repo").value = proj.gitops_repo || ("gitlab.gdc.local/platform/" + proj.project_id + "-iac");
      document.getElementById("f-warn").value = q.warn_pct ?? 80;
      document.getElementById("f-crit").value = q.critical_pct ?? 95;
      document.getElementById("f-p1-cpu").value = p1["requests.cpu"] || "4";
      document.getElementById("f-p1-mem").value = p1["requests.memory"] || "4Gi";
      document.getElementById("f-p1-pods").value = p1["pods"] || "20";
      document.getElementById("f-p2-vcpu").value = p2.max_vm_vcpu ?? 16;
      document.getElementById("f-p2-ram").value = p2.max_vm_ram_gi ?? 64;
      document.getElementById("f-p2-disk").value = p2.max_disk_gib ?? 1024;
      document.getElementById("f-p2-dbc").value = p2.max_db_clusters ?? 2;
      document.getElementById("f-p2-dbv").value = p2.max_db_vcpu ?? 8;
      document.getElementById("f-p2-nodes").value = p2.max_cluster_nodes ?? 6;
      document.getElementById("f-p2-bkt").value = p2.max_buckets ?? 4;
      document.getElementById("f-gemini").value = q.gemini_rpm_cap ?? 120;
      document.getElementById("f-harbor").value = q.harbor_storage_gb ?? 250;
    } else {
      document.getElementById("f-project-id").value = "proj-new-workload";
      document.getElementById("f-shard").value = "shard-09";
      document.getElementById("f-repo").value = "gitlab.gdc.local/team/proj-new-workload-iac";
      applyTierPreset("medium");
    }
    updatePlannerOutput();
    const bd = document.getElementById("planner-backdrop");
    bd.className = "drawer-backdrop open";
    bd.setAttribute("aria-hidden", "false");
  }

  function closePlanner() {
    const bd = document.getElementById("planner-backdrop");
    bd.className = "drawer-backdrop";
    bd.setAttribute("aria-hidden", "true");
  }

  function updatePlannerOutput() {
    const pid = (document.getElementById("f-project-id").value || "proj-example").trim();
    const safeName = pid.toLowerCase().replace(/[^a-z0-9-]+/g, "-");
    const shard = (document.getElementById("f-shard").value || "shard-00").trim();
    const tier = document.getElementById("f-tier").value;
    let breachAction = document.getElementById("f-breach-action").value;
    let safetyNote = "";
    if (tier.indexOf("prod") === 0 && breachAction === "hitl-scale-down") {
      breachAction = "gitops-mr-export";
      safetyNote = " [SAFETY GUARD: hitl-scale-down auto-downgraded to gitops-mr-export on prod tier]";
    }
    const repo = (document.getElementById("f-repo").value || ("gitlab.gdc.local/platform/" + pid + "-iac")).trim();
    const warn = Number(document.getElementById("f-warn").value) || 80;
    const crit = Number(document.getElementById("f-crit").value) || 95;
    const p1Cpu = (document.getElementById("f-p1-cpu").value || "4").trim();
    const p1Mem = (document.getElementById("f-p1-mem").value || "4Gi").trim();
    const p1Pods = (document.getElementById("f-p1-pods").value || "20").trim();
    const p2 = {
      max_vm_vcpu: Number(document.getElementById("f-p2-vcpu").value) || 0,
      max_vm_ram_gi: Number(document.getElementById("f-p2-ram").value) || 0,
      max_disk_gib: Number(document.getElementById("f-p2-disk").value) || 0,
      max_db_clusters: Number(document.getElementById("f-p2-dbc").value) || 0,
      max_db_vcpu: Number(document.getElementById("f-p2-dbv").value) || 0,
      max_cluster_nodes: Number(document.getElementById("f-p2-nodes").value) || 0,
      max_buckets: Number(document.getElementById("f-p2-bkt").value) || 0
    };
    const gemini = Number(document.getElementById("f-gemini").value) || 60;
    const harbor = Number(document.getElementById("f-harbor").value) || 100;

    const impactEl = document.getElementById("planner-impact");
    if (ACTIVE_PLAN_PROJECT && ACTIVE_PLAN_PROJECT.headroom && ACTIVE_PLAN_PROJECT.headroom.length > 0) {
      const notes = [];
      ACTIVE_PLAN_PROJECT.headroom.forEach(function(r) {
        if (String(r.metric || "").startsWith("plane2:")) {
          const k = r.metric.slice(7);
          const used = Number(r.used) || 0;
          const newLim = Number(p2[k]) || 0;
          if (used > 0 && newLim > 0) {
            const pct = ((used / newLim) * 100).toFixed(1);
            const st = used > newLim ? "BREACH" : (Number(pct) >= crit ? "CRITICAL-WARN" : (Number(pct) >= warn ? "WARN" : "OK"));
            notes.push(k + ": " + used + "/" + newLim + " (" + pct + "% -> " + st + ")");
          }
        }
      });
      impactEl.textContent = (notes.length > 0 ? "Live Impact Preview: " + notes.join(" | ") : "No non-zero Plane 2 usage recorded yet for " + pid + ".") + safetyNote;
    } else {
      impactEl.textContent = "New project profile ready — commit both blocks below to your PA Platform GitOps repository." + safetyNote;
    }

    const entryObj = {
      project_id: pid,
      shard: shard,
      gitops_repo: repo,
      plane1_clusters: [{ name: "local-cluster", namespaces: [pid] }],
      quotas: {
        enforcement_tier: tier,
        breach_action: breachAction,
        warn_pct: warn,
        critical_pct: crit,
        plane1_k8s_resource_quota: { "requests.cpu": p1Cpu, "requests.memory": p1Mem, "pods": p1Pods },
        plane2_caps: p2,
        gemini_rpm_cap: gemini,
        harbor_storage_gb: harbor
      }
    };
    const indentedJson = JSON.stringify(entryObj, null, 2).split("\n").map(function(ln) { return "    " + ln; }).join("\n");

    const yamlText =
      "# 1. Standalone Per-Project Policy ConfigMap (manifests/quotas-gitops/projects/" + safeName + ".yaml)\n" +
      "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: p15-quota-" + safeName + "\n  namespace: platform-jobs\n  labels:\n" +
      "    app.kubernetes.io/part-of: p15-job-orchestrator\n" +
      "    p15.gdc.goog/quota-managed: \"true\"\n" +
      "    p15.gdc.goog/quota-policy: \"true\"\n" +
      "    p15.gdc.goog/project: \"" + pid + "\"\n" +
      "    p15.gdc.goog/shard: \"" + shard + "\"\n" +
      "data:\n  policy.json: |\n" + indentedJson +
      "\n---\n# 2. Matching PA-locked Plane 1 Namespace & ResourceQuota (apply via Argo CD / Flux)\n" +
      "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: " + pid + "\n  labels:\n    p15.gdc.goog/quota-enforced: \"true\"\n---\n" +
      "apiVersion: v1\nkind: ResourceQuota\nmetadata:\n  name: " + pid + "-quota\n  namespace: " + pid + "\nspec:\n  hard:\n" +
      "    requests.cpu: \"" + p1Cpu + "\"\n" +
      "    requests.memory: \"" + p1Mem + "\"\n" +
      "    pods: \"" + p1Pods + "\"\n";
    document.getElementById("planner-yaml").textContent = yamlText;
  }

  async function signInWithJwt() {
    const raw = (document.getElementById("oidc-jwt-input").value || "").trim();
    if (!raw) { showAuthGate("Paste a Keycloak RS256 Bearer JWT first."); return; }
    try {
      const r = await fetch("/auth/oidc/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: raw })
      });
      const d = await r.json().catch(function() { return {}; });
      if (!r.ok) {
        showAuthGate("HTTP " + r.status + ": " + (d.error || "Keycloak JWT verification failed"));
        return;
      }
      CSRF_TOKEN = d.csrf_token || "";
      document.getElementById("oidc-jwt-input").value = "";
      await refresh(true);
    } catch (err) {
      showAuthGate("Sign-in request failed: " + err.message);
    }
  }

  async function hydrateSessionCsrf() {
    if (!REQUIRE_OIDC || CSRF_TOKEN) return;
    try {
      const r = await fetch("/auth/me", { headers: { "Accept": "application/json" } });
      if (r.ok) {
        const d = await r.json().catch(function() { return {}; });
        if (d && d.csrf_token) CSRF_TOKEN = d.csrf_token;
      }
    } catch (_e) {}
  }

  async function signOut() {
    try {
      if (!CSRF_TOKEN) await hydrateSessionCsrf();
      await fetch("/auth/logout", {
        method: "POST",
        headers: CSRF_TOKEN ? { "X-CSRF-Token": CSRF_TOKEN } : {}
      });
    } catch (_e) {}
    STATE = null;
    CSRF_TOKEN = "";
    showAuthGate("");
  }

  async function refresh(force) {
    try {
      const url = force ? "/api/v1/quotas/overview?refresh=1" : "/api/v1/quotas/overview";
      const resp = await fetch(url, { headers: { "Accept": "application/json" } });
      if (resp.status === 401) {
        showAuthGate("");
        return;
      }
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      STATE = await resp.json();
      await hydrateSessionCsrf();
      render();
    } catch (err) {
      showBanner("Failed to load live quota overview: " + err.message, true);
    }
  }

  document.getElementById("btn-oidc-login").addEventListener("click", signInWithJwt);
  document.getElementById("btn-logout").addEventListener("click", signOut);
  document.getElementById("btn-refresh").addEventListener("click", function() { refresh(true); });
  document.getElementById("search-input").addEventListener("input", function() { PAGE = 1; render(); });
  document.getElementById("shard-filter").addEventListener("change", function() { PAGE = 1; render(); });
  document.getElementById("page-size").addEventListener("change", function() { PAGE = 1; render(); });
  document.getElementById("btn-prev").addEventListener("click", function() { if (PAGE > 1) { PAGE -= 1; render(); } });
  document.getElementById("btn-next").addEventListener("click", function() { PAGE += 1; render(); });
  document.getElementById("btn-view-toggle").addEventListener("click", function() {
    const cur = VIEW_MODE === "auto" ? (STATE && STATE.projects.length > 6 ? "table" : "cards") : VIEW_MODE;
    VIEW_MODE = cur === "table" ? "cards" : "table";
    render();
  });
  document.querySelectorAll("#health-chips .chip").forEach(function(ch) {
    ch.addEventListener("click", function() {
      HEALTH_FILTER = ch.getAttribute("data-health") || "";
      PAGE = 1;
      render();
    });
  });
  document.querySelectorAll("th.sortable").forEach(function(th) {
    th.addEventListener("click", function() {
      const col = th.getAttribute("data-sort");
      if (SORT_BY === col) SORT_DIR *= -1;
      else { SORT_BY = col; SORT_DIR = 1; }
      render();
    });
  });
  document.getElementById("btn-onboard").addEventListener("click", function() { openPlanner(null); });
  document.getElementById("btn-close-inspect").addEventListener("click", closeInspect);
  document.getElementById("btn-inspect-plan").addEventListener("click", function() {
    if (ACTIVE_INSPECT_PROJECT) openPlanner(ACTIVE_INSPECT_PROJECT);
  });
  document.getElementById("inspect-backdrop").addEventListener("click", function(e) { if (e.target === this) closeInspect(); });
  document.getElementById("btn-close-planner").addEventListener("click", closePlanner);
  document.getElementById("planner-backdrop").addEventListener("click", function(e) { if (e.target === this) closePlanner(); });
  document.querySelectorAll("[data-tier]").forEach(function(btn) {
    btn.addEventListener("click", function() { applyTierPreset(btn.getAttribute("data-tier")); });
  });
  document.querySelectorAll(".drawer input, .drawer select").forEach(function(inp) {
    inp.addEventListener("input", updatePlannerOutput);
    inp.addEventListener("change", updatePlannerOutput);
  });
  document.getElementById("btn-copy-yaml").addEventListener("click", function() {
    const txt = document.getElementById("planner-yaml").textContent || "";
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(function() {
        document.getElementById("btn-copy-yaml").textContent = "Copied!";
        setTimeout(function() { document.getElementById("btn-copy-yaml").textContent = "Copy GitOps Snippet"; }, 1600);
      });
    }
  });

  refresh(false);
})();
</script>
</body>
</html>
"""
    return template.replace("__REQUIRE_OIDC_AUTH__", auth_flag).replace("__PKCE_ENABLED__", pkce_flag)
