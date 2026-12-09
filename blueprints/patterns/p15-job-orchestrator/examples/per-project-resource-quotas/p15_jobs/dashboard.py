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
"""OIDC-Authenticated, 100% Offline, Scalable Quotas Dashboard (`p15-project-quota-dashboard`).

Modular entrypoint served from the hardened non-root worker container image
(`python3 -m p15_jobs.dashboard`) combining:
  - `auth_oidc.py`: Thread-safe Keycloak RS256 JWKS, OIDC Authorization Code + PKCE (`S256`),
    `roles` + `groups` GDC project IAM mapping, and HMAC `HttpOnly` session cookies.
  - `aggregator.py`: O(shards) `latest.json` pointer reads, 20s thread-safe TTL cache,
    optional PostgreSQL `project_quota_index` read path, and strict AO metadata scoping.
  - `ui_assets.py`: 100% offline CDN-free, XSS-safe Portfolio Table & Per-Project GitOps Planner.
"""

from __future__ import annotations

from http.cookies import SimpleCookie
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import signal
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from .aggregator import QuotaDashboardService
from .auth_oidc import (
    DashboardAuthError,
    DashboardOIDCAuthenticator,
    DashboardPrincipal,
    DashboardSecurityError,
    PKCE_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    _b64url_decode,
    _b64url_encode,
    derive_dashboard_principal,
    generate_pkce_pair,
    parse_cors_allowed_origins,
)
from .ui_assets import render_dashboard_html

__all__ = [
    "DashboardAuthError",
    "DashboardOIDCAuthenticator",
    "DashboardPrincipal",
    "DashboardSecurityError",
    "PKCE_COOKIE_NAME",
    "QuotaDashboardMetrics",
    "QuotaDashboardService",
    "SECURITY_HEADERS",
    "SESSION_COOKIE_NAME",
    "_b64url_decode",
    "_b64url_encode",
    "derive_dashboard_principal",
    "generate_pkce_pair",
    "make_handler",
    "make_metrics_handler",
    "parse_cors_allowed_origins",
    "render_dashboard_html",
    "start_metrics_server",
]

OVERVIEW_DURATION_BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)
_ALLOWED_DENIAL_REASONS: frozenset[str] = frozenset(
    {
        "missing_credentials",
        "invalid_jwt",
        "invalid_cookie",
        "pkce_error",
        "csrf_error",
        "cross_origin",
        "invalid_content_type",
        "other",
    }
)


def _escape_prom_label(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class QuotaDashboardMetrics:
    """Thread-safe Prometheus text-format (0.0.4) registry for `:9091/metrics`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._auth_denials: dict[str, int] = {}
        self._overview_buckets: list[int] = [0 for _ in OVERVIEW_DURATION_BUCKETS]
        self._overview_count: int = 0
        self._overview_sum: float = 0.0

    def record_auth_denial(self, reason: str) -> None:
        key = reason if reason in _ALLOWED_DENIAL_REASONS else "other"
        with self._lock:
            self._auth_denials[key] = self._auth_denials.get(key, 0) + 1

    def observe_overview_duration(self, duration_seconds: float) -> None:
        dur = max(0.0, float(duration_seconds))
        with self._lock:
            for idx, bound in enumerate(OVERVIEW_DURATION_BUCKETS):
                if dur <= bound:
                    self._overview_buckets[idx] += 1
            self._overview_count += 1
            self._overview_sum += dur

    def render_prometheus(self, service: QuotaDashboardService, now_epoch: float | None = None) -> str:
        stats = service.get_cache_and_shard_stats()
        now = time.time() if now_epoch is None else float(now_epoch)
        with self._lock:
            denials = sorted(self._auth_denials.items())
            buckets = list(self._overview_buckets)
            ov_count = self._overview_count
            ov_sum = self._overview_sum

        lines = [
            "# HELP p15_quota_dashboard_cache_hits_total Total TTL cache hits while serving quota views.",
            "# TYPE p15_quota_dashboard_cache_hits_total counter",
            f"p15_quota_dashboard_cache_hits_total {int(stats['cache_hits'])}",
            "# HELP p15_quota_dashboard_cache_misses_total Total TTL cache misses reloading quota snapshots.",
            "# TYPE p15_quota_dashboard_cache_misses_total counter",
            f"p15_quota_dashboard_cache_misses_total {int(stats['cache_misses'])}",
            "# HELP p15_quota_dashboard_shard_age_seconds Age in seconds since each shard's latest captured snapshot.",
            "# TYPE p15_quota_dashboard_shard_age_seconds gauge",
        ]
        for shard_key, captured_epoch in sorted(stats["shard_captured_epoch"].items()):
            age = max(0.0, now - float(captured_epoch))
            lines.append(f'p15_quota_dashboard_shard_age_seconds{{shard="{_escape_prom_label(shard_key)}"}} {age:.3f}')

        lines.extend(
            [
                "# HELP p15_quota_dashboard_auth_denials_total Total authentication, CSRF, and cross-origin denials.",
                "# TYPE p15_quota_dashboard_auth_denials_total counter",
            ]
        )
        for reason, count in denials:
            lines.append(f'p15_quota_dashboard_auth_denials_total{{reason="{_escape_prom_label(reason)}"}} {count}')

        lines.extend(
            [
                "# HELP p15_quota_dashboard_overview_duration_seconds Latency building /api/v1/quotas/overview responses.",
                "# TYPE p15_quota_dashboard_overview_duration_seconds histogram",
            ]
        )
        for bound, count in zip(OVERVIEW_DURATION_BUCKETS, buckets):
            lines.append(f'p15_quota_dashboard_overview_duration_seconds_bucket{{le="{bound:g}"}} {count}')
        lines.append(f'p15_quota_dashboard_overview_duration_seconds_bucket{{le="+Inf"}} {ov_count}')
        lines.append(f"p15_quota_dashboard_overview_duration_seconds_sum {ov_sum:.6f}")
        lines.append(f"p15_quota_dashboard_overview_duration_seconds_count {ov_count}")
        return "\n".join(lines) + "\n"

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class HardenedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with bounded worker pool (`max_workers=32`) & fast port reuse."""

    daemon_threads = True
    allow_reuse_address = True
    max_workers = 32

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers, thread_name_prefix="p15-dash-http"
        )
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        self._executor.submit(self.process_request_thread, request, client_address)

    def server_close(self) -> None:
        super().server_close()
        self._executor.shutdown(wait=False)


def make_metrics_handler(
    service: QuotaDashboardService,
    metrics: QuotaDashboardMetrics,
) -> type[BaseHTTPRequestHandler]:
    """Create isolated internal HTTP handler serving strictly `/metrics` and `/healthz` (`:9091`)."""

    class MetricsHandler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/metrics":
                payload = metrics.render_prometheus(service).encode("utf-8")
                self._send(200, payload, "text/plain; version=0.0.4; charset=utf-8")
                return
            if path in ("/healthz", "/readyz"):
                self._send(
                    200,
                    b'{"status":"ok","service":"p15-project-quota-dashboard-metrics"}',
                    "application/json; charset=utf-8",
                )
                return
            self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8")

    return MetricsHandler


def start_metrics_server(
    service: QuotaDashboardService,
    metrics: QuotaDashboardMetrics,
    host: str = "0.0.0.0",
    port: int = 9091,
) -> tuple[HardenedThreadingHTTPServer, threading.Thread]:
    """Start the isolated Prometheus `/metrics` listener on a background daemon thread."""
    server = HardenedThreadingHTTPServer((host, port), make_metrics_handler(service, metrics))
    thread = threading.Thread(target=server.serve_forever, name="p15-quota-metrics", daemon=True)
    thread.start()
    return server, thread


def make_handler(
    service: QuotaDashboardService,
    authenticator: DashboardOIDCAuthenticator | None = None,
    metrics: QuotaDashboardMetrics | None = None,
) -> type[BaseHTTPRequestHandler]:
    auth = authenticator or DashboardOIDCAuthenticator(default_namespace=service.namespace)
    reg = metrics or QuotaDashboardMetrics()
    html_bytes = render_dashboard_html(
        require_oidc_auth=auth.require_auth,
        pkce_enabled=auth.pkce_enabled,
    ).encode("utf-8")

    class DashboardHandler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_redirect(self, location: str, extra_cookies: list[str] | None = None) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            for ck in extra_cookies or []:
                self.send_header("Set-Cookie", ck)
            self.end_headers()

        def _read_cookie(self, name: str) -> str:
            cookie_hdr = self.headers.get("Cookie") or ""
            if not cookie_hdr:
                return ""
            jar = SimpleCookie()
            jar.load(cookie_hdr)
            morsel = jar.get(name)
            return str(morsel.value) if morsel is not None and morsel.value else ""

        def _enforce_same_origin(self) -> None:
            has_origin = "Origin" in self.headers
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            req_host = (self.headers.get("Host") or "").strip().lower()
            allowed_origins = set(auth.cors_allowed_origins)
            if auth.oidc_redirect_uri:
                rp = urlparse(auth.oidc_redirect_uri)
                if rp.scheme.lower() in ("http", "https") and rp.netloc:
                    allowed_origins.add(f"{rp.scheme.lower()}://{rp.netloc.lower()}")

            if has_origin:
                parsed = urlparse(origin)
                scheme = parsed.scheme.lower()
                netloc = parsed.netloc.lower()
                if not origin or scheme not in ("http", "https") or not netloc or "*" in origin:
                    reg.record_auth_denial("cross_origin")
                    raise DashboardSecurityError(f"Cross-origin request blocked for Origin {origin!r}")
                if parsed.username or parsed.password or parsed.path or parsed.params or parsed.query or parsed.fragment:
                    reg.record_auth_denial("cross_origin")
                    raise DashboardSecurityError(f"Cross-origin request blocked for Origin {origin!r}")
                if req_host and netloc == req_host:
                    return
                origin_norm = f"{scheme}://{netloc}"
                if origin_norm not in allowed_origins:
                    reg.record_auth_denial("cross_origin")
                    raise DashboardSecurityError(f"Cross-origin request blocked for Origin {origin!r}")
                return

            # When `Origin` is omitted (e.g., stripped by a browser redirect), still block explicit
            # cross-site browser metadata headers while keeping non-browser CLI callers functional.
            sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                reg.record_auth_denial("cross_origin")
                raise DashboardSecurityError("Cross-site browser request blocked (Sec-Fetch-Site: cross-site)")

            referer = (self.headers.get("Referer") or "").strip()
            if referer:
                ref_parsed = urlparse(referer)
                ref_scheme = ref_parsed.scheme.lower()
                ref_netloc = ref_parsed.netloc.lower()
                if ref_scheme not in ("http", "https") or not ref_netloc or ref_parsed.username or ref_parsed.password:
                    reg.record_auth_denial("cross_origin")
                    raise DashboardSecurityError(f"Cross-origin request blocked for Referer {referer!r}")
                if req_host and ref_netloc == req_host:
                    return
                if f"{ref_scheme}://{ref_netloc}" not in allowed_origins:
                    reg.record_auth_denial("cross_origin")
                    raise DashboardSecurityError(f"Cross-origin request blocked for Referer {referer!r}")

        def _authenticate(self, require_csrf: bool = False) -> DashboardPrincipal | None:
            if not auth.require_auth:
                return None
            authz = (self.headers.get("Authorization") or "").strip()
            if authz.lower().startswith("bearer "):
                try:
                    return auth.verify_bearer_jwt(authz[7:].strip())
                except DashboardAuthError:
                    reg.record_auth_denial("invalid_jwt")
                    raise
            sess_val = self._read_cookie(SESSION_COOKIE_NAME)
            if sess_val:
                try:
                    return auth.verify_session_cookie(
                        sess_val,
                        csrf_header=self.headers.get("X-CSRF-Token"),
                        require_csrf=require_csrf,
                    )
                except DashboardAuthError:
                    reg.record_auth_denial("invalid_cookie")
                    raise
                except DashboardSecurityError:
                    reg.record_auth_denial("csrf_error")
                    raise
            reg.record_auth_denial("missing_credentials")
            raise DashboardAuthError("Authentication required: provide a Keycloak RS256 Bearer JWT or session cookie")

        def do_GET(self) -> None:  # noqa: N802
            parsed_url = urlparse(self.path)
            path = parsed_url.path
            qs = parse_qs(parsed_url.query)
            force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")

            if path in ("/healthz", "/readyz"):
                payload = json.dumps(
                    {
                        "status": "ok",
                        "service": "p15-project-quota-dashboard",
                        "storage_mode": service.storage.mode,
                        "pg_index_enabled": service.index_store.enabled,
                        "require_oidc_auth": auth.require_auth,
                        "pkce_enabled": auth.pkce_enabled,
                        "namespace": service.namespace,
                        "job_id": service.job_id,
                    }
                ).encode("utf-8")
                self._send(200, payload, "application/json; charset=utf-8")
                return

            if path in ("/", "/index.html"):
                self._send(200, html_bytes, "text/html; charset=utf-8")
                return

            if path == "/auth/login":
                try:
                    if auth.oidc_redirect_uri:
                        redirect_uri = auth.oidc_redirect_uri
                    else:
                        scheme = "https" if auth.cookie_secure else "http"
                        host_hdr = (self.headers.get("Host") or "127.0.0.1:8088").strip()
                        redirect_uri = f"{scheme}://{host_hdr}/auth/callback"
                    auth_url, pkce_cookie = auth.build_pkce_login(redirect_uri=redirect_uri)
                    self._send_redirect(
                        auth_url,
                        extra_cookies=[auth.format_set_cookie(pkce_cookie, max_age=300, cookie_name=PKCE_COOKIE_NAME)],
                    )
                except DashboardAuthError as exc:
                    self._send(400, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
                return

            if path == "/auth/callback":
                try:
                    code = (qs.get("code") or [""])[0].strip()
                    state = (qs.get("state") or [""])[0].strip()
                    if not code or not state:
                        raise DashboardAuthError("Missing OIDC PKCE callback 'code' or 'state' parameter")
                    principal = auth.complete_pkce_callback(
                        code=code,
                        state=state,
                        pkce_cookie=self._read_cookie(PKCE_COOKIE_NAME),
                    )
                    cookie_val, _ = auth.issue_session_cookie(principal)
                    self._send_redirect(
                        "/",
                        extra_cookies=[
                            auth.format_set_cookie(cookie_val, cookie_name=SESSION_COOKIE_NAME),
                            auth.format_set_cookie("", max_age=0, cookie_name=PKCE_COOKIE_NAME),
                        ],
                    )
                except DashboardAuthError as exc:
                    reg.record_auth_denial("pkce_error")
                    self._send(401, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
                return

            try:
                principal = self._authenticate(require_csrf=False)
            except DashboardAuthError as exc:
                self._send(401, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
                return

            if path == "/auth/me":
                sess_val = self._read_cookie(SESSION_COOKIE_NAME)
                csrf_tok = auth.derive_session_csrf(sess_val) if sess_val else ""
                info = (
                    {
                        "authenticated": True,
                        "principal": principal.subject,
                        "email": principal.email,
                        "persona": principal.persona,
                        "is_pa_admin": principal.is_pa_admin,
                        "allowed_projects": list(principal.allowed_projects),
                        "csrf_token": csrf_tok,
                    }
                    if principal is not None
                    else {"authenticated": False, "require_oidc_auth": False}
                )
                self._send(200, json.dumps(info).encode("utf-8"), "application/json; charset=utf-8")
                return

            if path == "/api/v1/quotas/overview":
                t0 = time.monotonic()
                try:
                    data = service.build_overview(principal=principal, force_refresh=force_refresh)
                    self._send(
                        200,
                        json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                except Exception as exc:
                    self._send(
                        500,
                        json.dumps({"error": f"Overview query failed: {type(exc).__name__}"}).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                finally:
                    reg.observe_overview_duration(time.monotonic() - t0)
                return

            if path == "/api/v1/quotas/headroom.csv":
                csv_bytes = service.get_latest_csv(principal=principal, force_refresh=force_refresh).encode("utf-8")
                self._send(
                    200,
                    csv_bytes,
                    "text/csv; charset=utf-8",
                    extra={"Content-Disposition": 'attachment; filename="project-quota-headroom.csv"'},
                )
                return

            self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8")

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            content_len = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(min(content_len, 65536)) if content_len > 0 else b""

            if path == "/auth/oidc/session":
                try:
                    self._enforce_same_origin()
                    authz = (self.headers.get("Authorization") or "").strip()
                    raw_jwt = ""
                    if authz.lower().startswith("bearer "):
                        raw_jwt = authz[7:].strip()
                    elif body:
                        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                        if ctype != "application/json":
                            reg.record_auth_denial("invalid_content_type")
                            raise DashboardSecurityError(
                                "POST /auth/oidc/session JSON token exchange requires Content-Type: application/json"
                            )
                        parsed = json.loads(body.decode("utf-8") or "{}")
                        if isinstance(parsed, dict):
                            raw_jwt = str(parsed.get("token") or parsed.get("access_token") or "")
                    raw_jwt = re.sub(r"\s+", "", raw_jwt)
                    if not raw_jwt:
                        raise DashboardAuthError("POST /auth/oidc/session requires a Keycloak RS256 Bearer JWT")
                    principal = auth.verify_bearer_jwt(raw_jwt)
                    cookie_val, csrf = auth.issue_session_cookie(principal)
                    self._send(
                        200,
                        json.dumps(
                            {
                                "authenticated": True,
                                "principal": principal.subject,
                                "persona": principal.persona,
                                "is_pa_admin": principal.is_pa_admin,
                                "allowed_projects": list(principal.allowed_projects),
                                "csrf_token": csrf,
                            }
                        ).encode("utf-8"),
                        "application/json; charset=utf-8",
                        extra={"Set-Cookie": auth.format_set_cookie(cookie_val)},
                    )
                except DashboardSecurityError as exc:
                    self._send(400, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
                except DashboardAuthError as exc:
                    reg.record_auth_denial("invalid_jwt")
                    self._send(401, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
                except Exception:
                    self._send(400, b'{"error":"Invalid JSON request body"}', "application/json; charset=utf-8")
                return

            if path == "/auth/logout":
                try:
                    self._enforce_same_origin()
                    if auth.require_auth and self._read_cookie(SESSION_COOKIE_NAME):
                        self._authenticate(require_csrf=True)
                    self._send(
                        200,
                        b'{"authenticated":false}',
                        "application/json; charset=utf-8",
                        extra={"Set-Cookie": auth.format_set_cookie("", max_age=0)},
                    )
                except (DashboardAuthError, DashboardSecurityError) as exc:
                    self._send(403, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
                return

            self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8")

    return DashboardHandler


def main() -> int:
    port = int(os.getenv("PORT", "8080"))
    host = os.getenv("BIND_HOST", "0.0.0.0")
    metrics_port = int(os.getenv("METRICS_PORT", "9091"))
    metrics_host = os.getenv("METRICS_BIND_HOST", host)
    svc = QuotaDashboardService()
    auth = DashboardOIDCAuthenticator(default_namespace=svc.namespace)
    metrics = QuotaDashboardMetrics()
    server = HardenedThreadingHTTPServer((host, port), make_handler(svc, authenticator=auth, metrics=metrics))
    metrics_server: HardenedThreadingHTTPServer | None = None
    if metrics_port > 0:
        metrics_server, _ = start_metrics_server(svc, metrics, host=metrics_host, port=metrics_port)

    def _graceful_shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()
        if metrics_server is not None:
            threading.Thread(target=metrics_server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _graceful_shutdown)
    signal.signal(signal.SIGINT, _graceful_shutdown)

    print(
        json.dumps(
            {
                "event": "p15-project-quota-dashboard-started",
                "host": host,
                "port": port,
                "metrics_port": metrics_port if metrics_server is not None else 0,
                "storage_mode": svc.storage.mode,
                "pg_index_enabled": svc.index_store.enabled,
                "bucket_name": svc.storage.bucket_name,
                "require_oidc_auth": auth.require_auth,
                "pkce_enabled": auth.pkce_enabled,
                "cors_allowed_origins_count": len(auth.cors_allowed_origins),
                "oidc_issuer": auth.oidc_issuer,
                "cache_ttl_seconds": svc.cache_ttl_seconds,
                "namespace": svc.namespace,
                "job_id": svc.job_id,
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if metrics_server is not None:
            metrics_server.shutdown()
            metrics_server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
