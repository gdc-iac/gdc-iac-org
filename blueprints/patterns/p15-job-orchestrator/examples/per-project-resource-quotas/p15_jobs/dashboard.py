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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import signal
import threading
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
)
from .ui_assets import render_dashboard_html

__all__ = [
    "DashboardAuthError",
    "DashboardOIDCAuthenticator",
    "DashboardPrincipal",
    "DashboardSecurityError",
    "PKCE_COOKIE_NAME",
    "QuotaDashboardService",
    "SECURITY_HEADERS",
    "SESSION_COOKIE_NAME",
    "_b64url_decode",
    "_b64url_encode",
    "derive_dashboard_principal",
    "generate_pkce_pair",
    "make_handler",
    "render_dashboard_html",
]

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
    """ThreadingHTTPServer configured for container HA (`daemon_threads`, fast port reuse)."""

    daemon_threads = True
    allow_reuse_address = True


def make_handler(
    service: QuotaDashboardService,
    authenticator: DashboardOIDCAuthenticator | None = None,
) -> type[BaseHTTPRequestHandler]:
    auth = authenticator or DashboardOIDCAuthenticator(default_namespace=service.namespace)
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
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return
            parsed = urlparse(origin)
            if not parsed.scheme or not parsed.netloc:
                raise DashboardSecurityError(f"Cross-origin request blocked for Origin {origin!r}")
            req_host = (self.headers.get("Host") or "").strip().lower()
            allowed_hosts = {h for h in (req_host,) if h}
            if auth.oidc_redirect_uri:
                redir_netloc = urlparse(auth.oidc_redirect_uri).netloc.lower()
                if redir_netloc:
                    allowed_hosts.add(redir_netloc)
            if parsed.netloc.lower() not in allowed_hosts:
                raise DashboardSecurityError(f"Cross-origin request blocked for Origin {origin!r}")

        def _authenticate(self, require_csrf: bool = False) -> DashboardPrincipal | None:
            if not auth.require_auth:
                return None
            authz = (self.headers.get("Authorization") or "").strip()
            if authz.lower().startswith("bearer "):
                return auth.verify_bearer_jwt(authz[7:].strip())
            sess_val = self._read_cookie(SESSION_COOKIE_NAME)
            if sess_val:
                return auth.verify_session_cookie(
                    sess_val,
                    csrf_header=self.headers.get("X-CSRF-Token"),
                    require_csrf=require_csrf,
                )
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
                try:
                    data = service.build_overview(principal=principal, force_refresh=force_refresh)
                    self._send(
                        200,
                        json.dumps(data, indent=2, sort_keys=True).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                except Exception as exc:
                    self._send(
                        500,
                        json.dumps({"error": f"Overview query failed: {type(exc).__name__}"}).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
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
    svc = QuotaDashboardService()
    auth = DashboardOIDCAuthenticator(default_namespace=svc.namespace)
    server = HardenedThreadingHTTPServer((host, port), make_handler(svc, authenticator=auth))

    def _graceful_shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _graceful_shutdown)
    signal.signal(signal.SIGINT, _graceful_shutdown)

    print(
        json.dumps(
            {
                "event": "p15-project-quota-dashboard-started",
                "host": host,
                "port": port,
                "storage_mode": svc.storage.mode,
                "pg_index_enabled": svc.index_store.enabled,
                "bucket_name": svc.storage.bucket_name,
                "require_oidc_auth": auth.require_auth,
                "pkce_enabled": auth.pkce_enabled,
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
