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
"""Thread-Safe Keycloak OIDC RS256 JWKS, PKCE S256 & GDC Project-IAM RBAC Scoping.

Maps Keycloak / enterprise IdP realm roles AND OIDC `groups` claims directly aligned with
GDC Air-Gapped project IAM bindings (`ProjectRoleBinding`):
  - `pa-job-admin` -> Platform Administrator (`allowed_projects=("*",)`).
  - `{OIDC_AO_ROLE_PREFIX}<project_id>` (default `ao-job-operator-<project_id>`) -> AO scoped
    strictly to `<project_id>`.
  - `{OIDC_VIEWER_ROLE_PREFIX}<project_id>` (default `job-viewer-<project_id>`) -> Viewer
    scoped strictly to `<project_id>`.
  - Bare unscoped roles (`ao-job-operator`, `job-viewer`) are rejected by default unless
    `ALLOW_UNSCOPED_DEFAULT_NS_ROLES="true"` is explicitly set for legacy single-namespace labs.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import threading
import time
from typing import Any, Callable
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding
from cryptography.hazmat.primitives.asymmetric import rsa

SESSION_COOKIE_NAME = "p15_quota_dash_session"
PKCE_COOKIE_NAME = "p15_quota_dash_pkce"
_DNS1123_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
JWKS_FORCE_REFRESH_MIN_INTERVAL_SECONDS = 15.0


class DashboardAuthError(Exception):
    """Raised when OIDC JWT, PKCE state, or session cookie verification fails (HTTP 401)."""


class DashboardSecurityError(Exception):
    """Raised on CSRF or cross-origin policy violations (HTTP 400/403)."""


def parse_cors_allowed_origins(raw: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """Parse `CORS_ALLOWED_ORIGINS` into normalised exact `scheme://netloc` origins.

    Strictly rejects wildcard entries (`*`, `https://*.example`), `null`, non-HTTP(S)
    schemes, and origins with embedded paths, queries, fragments, or userinfo so callers
    match `p15-job-manager` exact-origin allowlist semantics with fail-closed posture.
    """
    if raw is None:
        return ()
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    origins: list[str] = []
    for entry in items:
        candidate = str(entry or "").strip().rstrip("/")
        if not candidate or "*" in candidate or candidate.lower() == "null":
            continue
        parsed = urllib.parse.urlparse(candidate)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        if scheme not in ("http", "https") or not netloc:
            continue
        if parsed.username or parsed.password or parsed.path or parsed.params or parsed.query or parsed.fragment:
            continue
        normalised = f"{scheme}://{netloc}"
        if normalised not in origins:
            origins.append(normalised)
    return tuple(origins)


@dataclass(frozen=True)
class DashboardPrincipal:
    subject: str
    email: str
    persona: str  # "PA" | "AO" | "Viewer"
    roles: tuple[str, ...]
    allowed_projects: tuple[str, ...]  # ("*",) for PA, or explicit DNS-1123 project_id list

    @property
    def is_pa_admin(self) -> bool:
        return "pa-job-admin" in self.roles

    def can_view_project(self, project_id: str) -> bool:
        return self.is_pa_admin or project_id in self.allowed_projects


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE `S256` `(code_verifier, code_challenge)`."""
    verifier = _b64url_encode(secrets.token_bytes(32))
    challenge = _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _extract_roles_from_claims(claims: dict[str, Any]) -> list[str]:
    """Collect role/group identifiers from `roles`, `realm_access.roles`, and `groups`."""
    roles: list[str] = []
    sources = (
        claims.get("roles"),
        (claims.get("realm_access") or {}).get("roles") if isinstance(claims.get("realm_access"), dict) else None,
        claims.get("groups"),
    )
    for src in sources:
        if not isinstance(src, list):
            continue
        for item in src:
            if not isinstance(item, str):
                continue
            cleaned = item.strip().lstrip("/")
            if cleaned and cleaned not in roles:
                roles.append(cleaned)
    return roles


def derive_dashboard_principal(
    claims: dict[str, Any],
    default_namespace: str,
    allow_unscoped_default_ns: bool | None = None,
    ao_role_prefix: str | None = None,
    viewer_role_prefix: str | None = None,
) -> DashboardPrincipal:
    """Derive least-privilege PA/AO/Viewer identity & project scope from verified OIDC claims."""
    roles = _extract_roles_from_claims(claims)
    sub = str(claims.get("preferred_username") or claims.get("sub") or "unknown")
    email = str(claims.get("email") or f"{sub}@gdc.local")

    if "pa-job-admin" in roles:
        return DashboardPrincipal(
            subject=sub,
            email=email,
            persona="PA",
            roles=tuple(roles),
            allowed_projects=("*",),
        )

    ao_pref = (ao_role_prefix or os.getenv("OIDC_AO_ROLE_PREFIX", "ao-job-operator-")).strip()
    vw_pref = (viewer_role_prefix or os.getenv("OIDC_VIEWER_ROLE_PREFIX", "job-viewer-")).strip()
    if allow_unscoped_default_ns is None:
        raw_unscoped = os.getenv("ALLOW_UNSCOPED_DEFAULT_NS_ROLES", "false").strip().lower()
        allow_unscoped = raw_unscoped in ("1", "true", "yes", "on")
    else:
        allow_unscoped = allow_unscoped_default_ns

    projects: list[str] = []
    has_ao = False
    for role in roles:
        if ao_pref and role.startswith(ao_pref):
            ns = role[len(ao_pref) :].strip()
            if ns and _DNS1123_LABEL_RE.match(ns):
                has_ao = True
                if ns not in projects:
                    projects.append(ns)
        elif vw_pref and role.startswith(vw_pref):
            ns = role[len(vw_pref) :].strip()
            if ns and _DNS1123_LABEL_RE.match(ns):
                if ns not in projects:
                    projects.append(ns)
        elif allow_unscoped and role in ("ao-job-operator", "job-viewer"):
            if role == "ao-job-operator":
                has_ao = True
            if default_namespace and _DNS1123_LABEL_RE.match(default_namespace) and default_namespace not in projects:
                projects.append(default_namespace)

    if not projects:
        raise DashboardAuthError(
            "OIDC token carries no authorised GDC project role "
            f"(pa-job-admin, {ao_pref}<project>, or {vw_pref}<project>)"
        )

    return DashboardPrincipal(
        subject=sub,
        email=email,
        persona="AO" if has_ao else "Viewer",
        roles=tuple(roles),
        allowed_projects=tuple(projects),
    )


class DashboardOIDCAuthenticator:
    """Thread-safe Keycloak RS256 JWKS verifier, PKCE S256 handler & HMAC session cookies."""

    def __init__(
        self,
        require_auth: bool | None = None,
        oidc_issuer: str | None = None,
        oidc_jwks_url: str | None = None,
        oidc_authorize_url: str | None = None,
        oidc_token_url: str | None = None,
        oidc_client_id: str | None = None,
        oidc_redirect_uri: str | None = None,
        cors_allowed_origins: str | list[str] | tuple[str, ...] | None = None,
        allowed_audiences: list[str] | None = None,
        cookie_secret: str | None = None,
        cookie_secure: bool | None = None,
        default_namespace: str = "test-project",
        allow_unscoped_default_ns: bool | None = None,
        jwks_fetcher: Callable[[], dict[str, Any]] | None = None,
        token_exchanger: Callable[[str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        raw_req = os.getenv("REQUIRE_OIDC_AUTH", "true").strip().lower()
        self.require_auth = require_auth if require_auth is not None else (raw_req in ("1", "true", "yes", "on"))
        self.oidc_issuer = (
            oidc_issuer
            if oidc_issuer is not None
            else os.getenv("OIDC_ISSUER", "https://keycloak.gdc.local/realms/gdc-jobs-realm")
        ).strip()
        self.oidc_jwks_url = (
            oidc_jwks_url
            if oidc_jwks_url is not None
            else os.getenv(
                "OIDC_JWKS_URL",
                f"{self.oidc_issuer.rstrip('/')}/protocol/openid-connect/certs",
            )
        ).strip()
        self.oidc_client_id = (
            oidc_client_id
            if oidc_client_id is not None
            else os.getenv("OIDC_CLIENT_ID", "p15-job-portal")
        ).strip()
        self.oidc_authorize_url = (
            oidc_authorize_url
            if oidc_authorize_url is not None
            else os.getenv("OIDC_PUBLIC_AUTHORIZE_URL", "")
        ).strip()
        self.oidc_token_url = (
            oidc_token_url
            if oidc_token_url is not None
            else os.getenv(
                "OIDC_TOKEN_URL",
                f"{self.oidc_issuer.rstrip('/')}/protocol/openid-connect/token",
            )
        ).strip()
        self.oidc_redirect_uri = (
            oidc_redirect_uri
            if oidc_redirect_uri is not None
            else os.getenv("OIDC_REDIRECT_URI", "")
        ).strip()
        raw_cors = (
            cors_allowed_origins
            if cors_allowed_origins is not None
            else os.getenv("CORS_ALLOWED_ORIGINS", "")
        )
        self.cors_allowed_origins: tuple[str, ...] = parse_cors_allowed_origins(raw_cors)

        env_auds = [a.strip() for a in os.getenv("OIDC_AUDIENCE", "").split(",") if a.strip()]
        base_auds = [
            self.oidc_client_id,
            os.getenv("OIDC_ADMIN_CLIENT_ID", "p15-job-admin").strip(),
        ]
        self.allowed_audiences = (
            list(allowed_audiences)
            if allowed_audiences is not None
            else list(dict.fromkeys([a for a in (*base_auds, *env_auds) if a]))
        )
        self.cookie_secret = (
            cookie_secret
            or os.getenv("DASHBOARD_COOKIE_SECRET")
            or os.getenv("USER_COOKIE_SECRET")
            or secrets.token_hex(32)
        )
        raw_sec = os.getenv("COOKIE_SECURE", "false").strip().lower()
        self.cookie_secure = cookie_secure if cookie_secure is not None else (raw_sec in ("1", "true", "yes", "on"))
        self.default_namespace = default_namespace
        self.allow_unscoped_default_ns = allow_unscoped_default_ns
        self._jwks_fetcher = jwks_fetcher
        self._token_exchanger = token_exchanger
        self._jwks_lock = threading.Lock()
        self._cached_jwks: tuple[float, dict[str, rsa.RSAPublicKey]] | None = None
        self._last_force_refresh_mono: float = 0.0
        self._tls_ctx_cache: tuple[str, float, ssl.SSLContext] | None = None

    @property
    def pkce_enabled(self) -> bool:
        return bool(self.oidc_authorize_url)

    def _tls_context(self) -> ssl.SSLContext:
        ca_bundle = os.getenv("GDC_CA_BUNDLE", "/etc/gdc-certs/ca.crt")
        ca_path = Path(ca_bundle) if ca_bundle else None
        if ca_path is not None and ca_path.is_file():
            mtime = ca_path.stat().st_mtime
            if self._tls_ctx_cache and self._tls_ctx_cache[0] == ca_bundle and self._tls_ctx_cache[1] == mtime:
                return self._tls_ctx_cache[2]
            ctx = ssl.create_default_context(cafile=ca_bundle)
            self._tls_ctx_cache = (ca_bundle, mtime, ctx)
            return ctx
        if self._tls_ctx_cache and self._tls_ctx_cache[0] == "":
            return self._tls_ctx_cache[2]
        ctx = ssl.create_default_context()
        self._tls_ctx_cache = ("", 0.0, ctx)
        return ctx

    def _fetch_jwks_keys(self, force_refresh: bool = False) -> dict[str, rsa.RSAPublicKey]:
        with self._jwks_lock:
            now = time.time()
            mono_now = time.monotonic()
            if not force_refresh and self._cached_jwks is not None and (now - self._cached_jwks[0]) < 300:
                return self._cached_jwks[1]
            if (
                force_refresh
                and self._cached_jwks is not None
                and (mono_now - self._last_force_refresh_mono) < JWKS_FORCE_REFRESH_MIN_INTERVAL_SECONDS
            ):
                return self._cached_jwks[1]
            if force_refresh:
                self._last_force_refresh_mono = mono_now

            if self._jwks_fetcher is not None:
                jwks_doc = self._jwks_fetcher()
            else:
                req = urllib.request.Request(
                    self.oidc_jwks_url, headers={"Accept": "application/json"}, method="GET"
                )
                try:
                    with urllib.request.urlopen(req, context=self._tls_context(), timeout=5) as resp:
                        jwks_doc = json.loads(resp.read().decode("utf-8"))
                except Exception as exc:
                    raise DashboardAuthError(f"Failed to fetch OIDC JWKS from issuer: {type(exc).__name__}") from exc

            if not isinstance(jwks_doc, dict):
                raise DashboardAuthError("OIDC JWKS endpoint returned malformed JSON payload")
            keys: dict[str, rsa.RSAPublicKey] = {}
            for jwk in jwks_doc.get("keys") or []:
                if not isinstance(jwk, dict):
                    continue
                if jwk.get("kty") != "RSA" or not jwk.get("n") or not jwk.get("e"):
                    continue
                jwk_use = jwk.get("use")
                if jwk_use is not None and str(jwk_use).strip() != "sig":
                    continue
                kid = str(jwk.get("kid") or "").strip()
                if not kid:
                    continue
                n_int = int.from_bytes(_b64url_decode(str(jwk["n"])), "big")
                e_int = int.from_bytes(_b64url_decode(str(jwk["e"])), "big")
                pub_key = rsa.RSAPublicNumbers(e_int, n_int).public_key()
                keys[kid] = pub_key

            if not keys:
                raise DashboardAuthError("OIDC JWKS endpoint returned no RSA signing keys with 'kid'")
            self._cached_jwks = (now, keys)
            return keys

    def _verify_jwt_claims(self, token: str, expected_nonce: str | None = None) -> dict[str, Any]:
        """Verify RS256 signature, required `kid`, issuer, expiry, audience/azp, and optional nonce."""
        parts = token.strip().split(".")
        if len(parts) != 3:
            raise DashboardAuthError("Malformed OIDC JWT (expected 3 dot-separated segments)")
        try:
            header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
            claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
            signature = _b64url_decode(parts[2])
        except Exception as exc:
            raise DashboardAuthError("Corrupted base64url OIDC JWT payload") from exc

        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise DashboardAuthError("Malformed OIDC JWT header or claims object")
        if header.get("alg") != "RS256":
            raise DashboardAuthError(f"Disallowed JWT signing algorithm: {header.get('alg')!r}")

        kid = header.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise DashboardAuthError("OIDC JWT header missing required 'kid'")
        kid = kid.strip()
        keys = self._fetch_jwks_keys(force_refresh=False)
        pub_key = keys.get(kid)
        if pub_key is None:
            keys = self._fetch_jwks_keys(force_refresh=True)
            pub_key = keys.get(kid)
        if pub_key is None:
            raise DashboardAuthError(f"Unknown OIDC JWKS key ID: {kid!r}")

        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        try:
            pub_key.verify(signature, signing_input, rsa_padding.PKCS1v15(), hashes.SHA256())
        except Exception as exc:
            raise DashboardAuthError("Invalid OIDC JWT RS256 signature") from exc

        now = int(time.time())
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or int(exp) + 60 < now:
            raise DashboardAuthError("Expired OIDC JWT")
        nbf = claims.get("nbf")
        if isinstance(nbf, (int, float)) and int(nbf) - 60 > now:
            raise DashboardAuthError("OIDC JWT not yet valid")
        if str(claims.get("iss") or "").rstrip("/") != self.oidc_issuer.rstrip("/"):
            raise DashboardAuthError("OIDC JWT issuer mismatch")
        if not claims.get("sub"):
            raise DashboardAuthError("OIDC JWT missing subject ('sub')")

        aud_raw = claims.get("aud")
        aud_list = [aud_raw] if isinstance(aud_raw, str) else (list(aud_raw) if isinstance(aud_raw, list) else [])
        if not any(str(a) in self.allowed_audiences for a in aud_list):
            raise DashboardAuthError("Invalid, missing, or wrong-audience OIDC JWT")
        azp = claims.get("azp")
        if azp is not None and str(azp) not in self.allowed_audiences:
            raise DashboardAuthError(f"OIDC JWT azp {azp!r} is not authorised for this dashboard")
        if expected_nonce is not None:
            got_nonce = claims.get("nonce")
            if not isinstance(got_nonce, str) or not hmac.compare_digest(got_nonce, expected_nonce):
                raise DashboardAuthError("OIDC PKCE nonce mismatch")
        return claims

    def verify_bearer_jwt(self, token: str, expected_nonce: str | None = None) -> DashboardPrincipal:
        """Verify RS256 signature, issuer, expiry, and audience/azp claims of a Keycloak JWT."""
        claims = self._verify_jwt_claims(token, expected_nonce=expected_nonce)
        return derive_dashboard_principal(
            claims,
            self.default_namespace,
            allow_unscoped_default_ns=self.allow_unscoped_default_ns,
        )

    def build_pkce_login(self, redirect_uri: str) -> tuple[str, str]:
        """Create Keycloak OIDC Authorization Code + PKCE (`S256`) redirect URL & HMAC state/nonce cookie."""
        if not self.oidc_authorize_url:
            raise DashboardAuthError("OIDC_PUBLIC_AUTHORIZE_URL is not configured for browser PKCE redirect")
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        eff_redirect = self.oidc_redirect_uri or redirect_uri
        pkce_payload = {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "redirect_uri": eff_redirect,
            "exp": int(time.time()) + 300,
        }
        raw_b64 = _b64url_encode(json.dumps(pkce_payload, separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(self.cookie_secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        params = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": self.oidc_client_id,
                "redirect_uri": eff_redirect,
                "scope": "openid profile email",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        sep = "&" if "?" in self.oidc_authorize_url else "?"
        return f"{self.oidc_authorize_url}{sep}{params}", f"{raw_b64}.{sig}"

    def complete_pkce_callback(self, code: str, state: str, pkce_cookie: str) -> DashboardPrincipal:
        """Validate HMAC PKCE state/nonce cookie, exchange authorization code, and verify RS256 JWT."""
        if not pkce_cookie or "." not in pkce_cookie:
            raise DashboardAuthError("Missing PKCE login state cookie")
        raw_b64, got_sig = pkce_cookie.rsplit(".", 1)
        exp_sig = hmac.new(self.cookie_secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(got_sig, exp_sig):
            raise DashboardAuthError("Invalid PKCE state cookie signature")
        payload = json.loads(_b64url_decode(raw_b64).decode("utf-8"))
        if not isinstance(payload, dict) or int(payload.get("exp", 0)) < int(time.time()):
            raise DashboardAuthError("PKCE login state expired")
        if not state or not hmac.compare_digest(str(payload.get("state") or ""), state):
            raise DashboardAuthError("OIDC PKCE state mismatch")

        expected_nonce = str(payload.get("nonce") or "")
        if not expected_nonce:
            raise DashboardAuthError("PKCE login state missing nonce")
        verifier = str(payload.get("verifier") or "")
        redirect_uri = str(payload.get("redirect_uri") or "")
        if self._token_exchanger is not None:
            token_doc = self._token_exchanger(code, verifier, redirect_uri)
        else:
            form = urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "client_id": self.oidc_client_id,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": verifier,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                self.oidc_token_url,
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, context=self._tls_context(), timeout=10) as resp:
                    token_doc = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:
                raise DashboardAuthError(f"OIDC PKCE token exchange failed: {type(exc).__name__}") from exc

        id_tok = str(token_doc.get("id_token") or "").strip()
        access_tok = str(token_doc.get("access_token") or "").strip()
        if not id_tok and not access_tok:
            raise DashboardAuthError("OIDC token endpoint returned neither id_token nor access_token")
        if id_tok:
            # Always cryptographically verify id_token + nonce binding
            id_claims = self._verify_jwt_claims(id_tok, expected_nonce=expected_nonce)
            if access_tok:
                return self.verify_bearer_jwt(access_tok)
            return derive_dashboard_principal(
                id_claims,
                self.default_namespace,
                allow_unscoped_default_ns=self.allow_unscoped_default_ns,
            )
        return self.verify_bearer_jwt(access_tok, expected_nonce=expected_nonce)

    def issue_session_cookie(self, principal: DashboardPrincipal, ttl_seconds: int = 28800) -> tuple[str, str]:
        nonce = secrets.token_hex(16)
        payload = {
            "sub": principal.subject,
            "email": principal.email,
            "persona": principal.persona,
            "roles": list(principal.roles),
            "projects": list(principal.allowed_projects),
            "csrf": nonce,
            "surface": "quota-dashboard",
            "exp": int(time.time()) + ttl_seconds,
        }
        raw_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(self.cookie_secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        csrf_tok = hmac.new(
            self.cookie_secret.encode("utf-8"),
            f"csrf:{nonce}:{principal.subject}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{raw_b64}.{sig}", csrf_tok

    def verify_session_cookie(
        self,
        cookie_val: str,
        csrf_header: str | None = None,
        require_csrf: bool = False,
    ) -> DashboardPrincipal:
        if not cookie_val or "." not in cookie_val:
            raise DashboardAuthError("Missing or malformed session cookie")
        raw_b64, got_sig = cookie_val.rsplit(".", 1)
        exp_sig = hmac.new(self.cookie_secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(got_sig, exp_sig):
            raise DashboardAuthError("Session cookie signature verification failed")
        try:
            payload = json.loads(_b64url_decode(raw_b64).decode("utf-8"))
        except Exception as exc:
            raise DashboardAuthError("Corrupted session cookie payload") from exc
        if int(payload.get("exp", 0)) < int(time.time()):
            raise DashboardAuthError("Session cookie expired")
        if payload.get("surface") != "quota-dashboard":
            raise DashboardAuthError("Cross-surface session cookie rejected")

        principal = DashboardPrincipal(
            subject=str(payload["sub"]),
            email=str(payload["email"]),
            persona=str(payload["persona"]),
            roles=tuple(payload.get("roles") or []),
            allowed_projects=tuple(payload.get("projects") or []),
        )
        if require_csrf:
            exp_csrf = hmac.new(
                self.cookie_secret.encode("utf-8"),
                f"csrf:{payload.get('csrf', '')}:{principal.subject}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not csrf_header or not hmac.compare_digest(csrf_header, exp_csrf):
                raise DashboardSecurityError("Missing or invalid X-CSRF-Token")
        return principal

    def derive_session_csrf(self, cookie_val: str) -> str:
        """Return the CSRF token bound to an already-verified session cookie (for `/auth/me` hydration)."""
        if not cookie_val or "." not in cookie_val:
            return ""
        raw_b64, got_sig = cookie_val.rsplit(".", 1)
        exp_sig = hmac.new(self.cookie_secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(got_sig, exp_sig):
            return ""
        try:
            payload = json.loads(_b64url_decode(raw_b64).decode("utf-8"))
        except Exception:
            return ""
        if not isinstance(payload, dict) or payload.get("surface") != "quota-dashboard":
            return ""
        return hmac.new(
            self.cookie_secret.encode("utf-8"),
            f"csrf:{payload.get('csrf', '')}:{payload.get('sub', '')}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def format_set_cookie(self, value: str, max_age: int = 28800, cookie_name: str = SESSION_COOKIE_NAME) -> str:
        attrs = [
            f"{cookie_name}={value}",
            "Path=/",
            f"Max-Age={max_age}",
            "HttpOnly",
            "SameSite=Lax",
        ]
        if self.cookie_secure:
            attrs.append("Secure")
        return "; ".join(attrs)
