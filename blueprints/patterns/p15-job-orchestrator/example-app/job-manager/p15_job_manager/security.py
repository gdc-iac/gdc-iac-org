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
"""Identity (Keycloak OIDC RS256 + PKCE), Dual-Port Cookie/CSRF, Template Allowlist & SSRF Guard."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import time
import threading
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import jwt

from .config import ControlPlaneConfig


class AuthenticationError(Exception):
    """Raised when a caller is unauthenticated (`401`)."""


class AuthorizationError(Exception):
    """Raised when an authenticated caller lacks persona/namespace permission (`403`)."""


class SecurityValidationError(ValueError):
    """Raised when an input fails SSRF, CSRF, template, or image allowlist checks (`400`)."""


class TOCTOUConflictError(Exception):
    """Raised (`409 Conflict`) when a target mutated between enforcement planning and remediation/HITL."""


FORBIDDEN_POD_SPEC_KEYS = frozenset(
    {
        "podSpec",
        "podspec",
        "command",
        "args",
        "volumes",
        "volumeMounts",
        "hostNetwork",
        "hostPID",
        "hostIPC",
        "securityContext",
        "serviceAccountName",
        "containers",
        "initContainers",
        "ephemeralContainers",
        "privileged",
    }
)

BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata",
        "kubernetes",
        "kubernetes.default",
        "kubernetes.default.svc",
        "kubernetes.default.svc.cluster.local",
    }
)

_IMAGE_TAG_OR_DIGEST_RE = re.compile(
    r"^[a-z0-9._-]+(?::[0-9]+)?/[a-z0-9._/-]+(?::(?!latest$)[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})$"
)


@dataclass(frozen=True)
class AuthPrincipal:
    """Verified OIDC caller identity and per-namespace read/write boundaries."""

    subject: str
    email: str
    persona: str  # "PA" or "AO"
    roles: tuple[str, ...] = field(default_factory=tuple)
    allowed_namespaces: tuple[str, ...] = field(default_factory=tuple)
    can_mutate: bool = True
    writable_namespaces: tuple[str, ...] = field(default_factory=tuple)
    viewer_namespaces: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.is_pa_admin:
            if not self.writable_namespaces:
                object.__setattr__(self, "writable_namespaces", ("*",))
            if not self.allowed_namespaces:
                object.__setattr__(self, "allowed_namespaces", ("*",))
            return
        # Backwards compatibility when constructed directly without explicit writable_namespaces
        if not self.writable_namespaces and not self.viewer_namespaces and self.allowed_namespaces:
            if self.can_mutate:
                object.__setattr__(self, "writable_namespaces", self.allowed_namespaces)
            else:
                object.__setattr__(self, "viewer_namespaces", self.allowed_namespaces)

    @property
    def is_pa_admin(self) -> bool:
        return self.persona == "PA" and "pa-job-admin" in self.roles

    def check_namespace_access(self, namespace: str, require_write: bool = False) -> None:
        if self.is_pa_admin:
            return
        if require_write:
            if not self.can_mutate or (
                "*" not in self.writable_namespaces and namespace not in self.writable_namespaces
            ):
                raise AuthorizationError(
                    f"Principal '{self.subject}' does not have operator write access for namespace '{namespace}'"
                )
            return
        if "*" not in self.allowed_namespaces and namespace not in self.allowed_namespaces:
            raise AuthorizationError(
                f"Principal '{self.subject}' is not authorised for namespace '{namespace}'"
            )


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE `S256` `(code_verifier, code_challenge)`."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def derive_principal_from_claims(claims: dict[str, Any], default_namespace: str) -> AuthPrincipal:
    """Map Keycloak OIDC JWT claims (`roles`, `realm_access.roles`, `groups`) to `AuthPrincipal`."""
    subject = str(claims.get("preferred_username") or claims.get("sub") or "").strip()
    if not subject:
        raise AuthenticationError("OIDC token missing 'sub' / 'preferred_username'")
    email = str(claims.get("email") or f"{subject}@gdc.local").strip()

    raw_roles: list[str] = []
    for src in (
        claims.get("roles"),
        (claims.get("realm_access") or {}).get("roles")
        if isinstance(claims.get("realm_access"), dict)
        else None,
        claims.get("groups"),
    ):
        if isinstance(src, list):
            raw_roles.extend(str(r).lstrip("/") for r in src)

    roles = tuple(sorted(set(raw_roles)))
    if "pa-job-admin" in roles:
        return AuthPrincipal(
            subject=subject,
            email=email,
            persona="PA",
            roles=roles,
            allowed_namespaces=("*",),
            can_mutate=True,
            writable_namespaces=("*",),
            viewer_namespaces=(),
        )

    operator_ns: list[str] = []
    viewer_ns: list[str] = []
    for r in roles:
        if r.startswith("ao-job-operator-"):
            ns = r[len("ao-job-operator-") :].strip()
            if ns:
                operator_ns.append(ns)
        elif r.startswith("job-viewer-"):
            ns = r[len("job-viewer-") :].strip()
            if ns:
                viewer_ns.append(ns)
        elif r == "ao-job-operator":
            operator_ns.append(default_namespace)
        elif r == "job-viewer":
            viewer_ns.append(default_namespace)

    writable = tuple(sorted(set(operator_ns)))
    viewer_only = tuple(sorted(set(viewer_ns) - set(writable)))
    allowed = tuple(sorted(set(operator_ns + viewer_ns)))
    if not allowed:
        raise AuthorizationError(f"Principal '{subject}' has no assigned GDC job roles")
    return AuthPrincipal(
        subject=subject,
        email=email,
        persona="AO",
        roles=roles,
        allowed_namespaces=allowed,
        can_mutate=bool(writable),
        writable_namespaces=writable,
        viewer_namespaces=viewer_only,
    )


class OIDCAuthenticator:
    """Verifies RS256 Keycloak JWTs via JWKS and issues dual-port HMAC-SHA256 session & PKCE cookies."""

    USER_COOKIE_NAME = "jobs_user_session"
    ADMIN_COOKIE_NAME = "jobs_admin_session"
    USER_PKCE_COOKIE_NAME = "jobs_user_pkce"
    ADMIN_PKCE_COOKIE_NAME = "jobs_admin_pkce"
    JWKS_TTL_SECONDS = 300.0
    JWKS_FORCE_REFRESH_MIN_INTERVAL_SECONDS = 15.0

    def __init__(
        self,
        config: ControlPlaneConfig,
        jwks_provider: Callable[[], dict[str, Any]] | None = None,
        public_key_pem: str | bytes | None = None,
        token_exchanger: Callable[[str, str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self._jwks_provider = jwks_provider
        self._public_key_pem = public_key_pem
        self._token_exchanger = token_exchanger
        self._jwks_lock = threading.Lock()
        self._jwks_fetch_lock = threading.Lock()
        self._http_client_lock = threading.Lock()
        self._cached_jwks: tuple[float, jwt.PyJWKSet] | None = None
        self._last_force_refresh_mono: float = 0.0
        self._http_client: Any = None

    def _ca_verify(self) -> str | bool:
        if self.config.ca_bundle_path and os.path.exists(self.config.ca_bundle_path):
            return self.config.ca_bundle_path
        return True

    def _get_http_client(self) -> Any:
        import httpx

        with self._http_client_lock:
            if self._http_client is None or getattr(self._http_client, "is_closed", False):
                self._http_client = httpx.Client(
                    timeout=5.0,
                    follow_redirects=False,
                    trust_env=False,
                    verify=self._ca_verify(),
                    limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                )
            return self._http_client

    def close(self) -> None:
        """Close the pooled OIDC HTTP client cleanly on shutdown."""
        with self._http_client_lock:
            if self._http_client is not None and not getattr(self._http_client, "is_closed", True):
                try:
                    self._http_client.close()
                except Exception:
                    pass
            self._http_client = None

    def _fetch_jwks_set(self, force_refresh: bool = False) -> jwt.PyJWKSet:
        with self._jwks_lock:
            now = time.time()
            mono_now = time.monotonic()
            if (
                not force_refresh
                and self._cached_jwks is not None
                and (now - self._cached_jwks[0]) <= self.JWKS_TTL_SECONDS
            ):
                return self._cached_jwks[1]
            if (
                force_refresh
                and self._cached_jwks is not None
                and (mono_now - self._last_force_refresh_mono) < self.JWKS_FORCE_REFRESH_MIN_INTERVAL_SECONDS
            ):
                return self._cached_jwks[1]

        # Single-flight JWKS network fetch using a dedicated lock so `_http_client_lock`
        # (used by `exchange_authorization_code`) and `_jwks_lock` are never held across I/O.
        with self._jwks_fetch_lock:
            with self._jwks_lock:
                now = time.time()
                mono_now = time.monotonic()
                if (
                    not force_refresh
                    and self._cached_jwks is not None
                    and (now - self._cached_jwks[0]) <= self.JWKS_TTL_SECONDS
                ):
                    return self._cached_jwks[1]
                if (
                    force_refresh
                    and self._cached_jwks is not None
                    and (mono_now - self._last_force_refresh_mono) < self.JWKS_FORCE_REFRESH_MIN_INTERVAL_SECONDS
                ):
                    return self._cached_jwks[1]
                if force_refresh:
                    self._last_force_refresh_mono = mono_now

            if self._jwks_provider is not None:
                jwks_dict = self._jwks_provider()
            else:
                client = self._get_http_client()
                resp = client.get(self.config.oidc_jwks_url)
                resp.raise_for_status()
                jwks_dict = resp.json()
            jwk_set = jwt.PyJWKSet.from_dict(jwks_dict)
            with self._jwks_lock:
                self._cached_jwks = (time.time(), jwk_set)
            return jwk_set

    def _resolve_signing_key(self, token: str) -> Any:
        if self._public_key_pem is not None:
            return self._public_key_pem
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256":
            raise AuthenticationError(f"Disallowed JWT signing algorithm: {header.get('alg')!r}")
        kid = header.get("kid")
        jwk_set = self._fetch_jwks_set(force_refresh=False)
        for jwk_key in jwk_set.keys:
            if kid is None or jwk_key.key_id == kid:
                return jwk_key.key
        # Unknown `kid`: perform a single throttled refresh to handle Keycloak key rotation seamlessly
        if kid is not None:
            jwk_set = self._fetch_jwks_set(force_refresh=True)
            for jwk_key in jwk_set.keys:
                if jwk_key.key_id == kid:
                    return jwk_key.key
        raise AuthenticationError(f"Unknown JWKS key ID: {kid!r}")

    def _expected_audiences(self, require_admin_surface: bool) -> list[str]:
        surface_client = (
            self.config.oidc_admin_client_id if require_admin_surface else self.config.oidc_client_id
        )
        audiences = [surface_client]
        for extra in self.config.oidc_audience:
            if extra and extra not in audiences:
                audiences.append(extra)
        return audiences

    def verify_bearer_token(
        self,
        token: str,
        require_admin_surface: bool = False,
        expected_nonce: str | None = None,
    ) -> AuthPrincipal:
        expected_audiences = self._expected_audiences(require_admin_surface)
        try:
            key = self._resolve_signing_key(token)
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                issuer=self.config.oidc_issuer,
                audience=expected_audiences,
                options={"verify_aud": True, "require": ["exp", "iss", "sub"]},
                leeway=60,
            )
        except AuthenticationError:
            raise
        except Exception as exc:
            raise AuthenticationError("Invalid, expired, or wrong-audience OIDC JWT") from exc

        azp = claims.get("azp")
        if azp is not None and str(azp) not in expected_audiences:
            raise AuthenticationError(f"OIDC token azp {azp!r} is not authorised for this surface")
        if expected_nonce is not None:
            got_nonce = str(claims.get("nonce") or "")
            if not got_nonce or not hmac.compare_digest(got_nonce, expected_nonce):
                raise AuthenticationError("OIDC ID token nonce mismatch")

        principal = derive_principal_from_claims(claims, self.config.namespace)
        if require_admin_surface and not principal.is_pa_admin:
            raise AuthorizationError("Port 8081 PA Admin Console requires role 'pa-job-admin'")
        return principal

    def verify_id_token_nonce(
        self,
        id_token: str,
        expected_nonce: str,
        require_admin_surface: bool = False,
    ) -> dict[str, Any]:
        """Verify RS256 signature, issuer, audience, expiry, and `nonce` of an OIDC `id_token`."""
        expected_audiences = self._expected_audiences(require_admin_surface)
        try:
            key = self._resolve_signing_key(id_token)
            claims = jwt.decode(
                id_token,
                key=key,
                algorithms=["RS256"],
                issuer=self.config.oidc_issuer,
                audience=expected_audiences,
                options={"verify_aud": True, "require": ["exp", "iss", "sub"]},
                leeway=60,
            )
        except AuthenticationError:
            raise
        except Exception as exc:
            raise AuthenticationError("Invalid, expired, or wrong-audience OIDC ID token") from exc
        got_nonce = str(claims.get("nonce") or "")
        if not expected_nonce or not got_nonce or not hmac.compare_digest(got_nonce, expected_nonce):
            raise AuthenticationError("OIDC ID token nonce mismatch")
        return claims

    def exchange_authorization_code(
        self,
        code: str,
        code_verifier: str,
        redirect_uri: str,
        admin_surface: bool = False,
    ) -> dict[str, Any]:
        """Exchange an OIDC Authorization Code + PKCE `code_verifier` at Keycloak's token endpoint."""
        client_id = (
            self.config.oidc_admin_client_id if admin_surface else self.config.oidc_client_id
        )
        if self._token_exchanger is not None:
            return self._token_exchanger(code, code_verifier, redirect_uri, client_id)

        token_url = self.config.oidc_token_url or (
            f"{self.config.oidc_issuer.rstrip('/')}/protocol/openid-connect/token"
        )
        client = self._get_http_client()
        resp = client.post(
            token_url,
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
            },
            headers={"Accept": "application/json"},
        )
        if resp.status_code >= 400:
            raise AuthenticationError(f"OIDC token exchange failed (HTTP {resp.status_code})")
        data = resp.json()
        if not isinstance(data, dict) or not (data.get("id_token") or data.get("access_token")):
            raise AuthenticationError("OIDC token endpoint response missing tokens")
        return data

    def issue_pkce_state_cookie(
        self,
        code_verifier: str,
        state: str,
        nonce: str,
        redirect_uri: str,
        admin_surface: bool = False,
        ttl_seconds: int = 300,
    ) -> tuple[str, str]:
        """Mint a short-lived HMAC-signed cookie binding PKCE `code_verifier`, `state`, and `nonce`."""
        secret = (
            self.config.admin_cookie_secret if admin_surface else self.config.user_cookie_secret
        )
        cookie_name = self.ADMIN_PKCE_COOKIE_NAME if admin_surface else self.USER_PKCE_COOKIE_NAME
        payload = {
            "v": code_verifier,
            "st": state,
            "n": nonce,
            "ru": redirect_uri,
            "surface": "admin" if admin_surface else "portal",
            "exp": int(time.time()) + ttl_seconds,
        }
        raw_b64 = (
            base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            .rstrip(b"=")
            .decode("ascii")
        )
        sig = hmac.new(secret.encode("utf-8"), f"pkce:{raw_b64}".encode("ascii"), hashlib.sha256).hexdigest()
        return cookie_name, f"{raw_b64}.{sig}"

    def verify_pkce_state_cookie(
        self, cookie_value: str, expected_state: str, admin_surface: bool = False
    ) -> dict[str, Any]:
        """Verify HMAC signature, TTL, surface, and OIDC `state` inside the PKCE transaction cookie."""
        if not cookie_value or "." not in cookie_value:
            raise AuthenticationError("Missing or malformed OIDC PKCE state cookie")
        raw_b64, got_sig = cookie_value.rsplit(".", 1)
        secret = (
            self.config.admin_cookie_secret if admin_surface else self.config.user_cookie_secret
        )
        exp_sig = hmac.new(
            secret.encode("utf-8"), f"pkce:{raw_b64}".encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(got_sig, exp_sig):
            raise AuthenticationError("OIDC PKCE state cookie signature invalid")

        pad = "=" * (-len(raw_b64) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw_b64 + pad).decode("utf-8"))
        except Exception as exc:
            raise AuthenticationError("Corrupted OIDC PKCE state payload") from exc

        if int(payload.get("exp", 0)) < int(time.time()):
            raise AuthenticationError("OIDC login state expired; restart login")
        expected_surface = "admin" if admin_surface else "portal"
        if payload.get("surface") != expected_surface:
            raise AuthenticationError("Cross-port OIDC PKCE state mismatch")
        if not expected_state or not hmac.compare_digest(str(payload.get("st", "")), expected_state):
            raise AuthenticationError("OIDC state mismatch (possible CSRF)")
        return payload

    def issue_session_cookie(
        self, principal: AuthPrincipal, admin_surface: bool = False, ttl_seconds: int = 28800
    ) -> tuple[str, str, str]:
        """Return `(cookie_name, signed_cookie_value, csrf_token)`."""
        if admin_surface and not principal.is_pa_admin:
            raise AuthorizationError("Cannot mint Port 8081 admin session for non-PA principal")
        secret = (
            self.config.admin_cookie_secret if admin_surface else self.config.user_cookie_secret
        )
        cookie_name = self.ADMIN_COOKIE_NAME if admin_surface else self.USER_COOKIE_NAME
        csrf_nonce = secrets.token_hex(16)
        payload = {
            "sub": principal.subject,
            "email": principal.email,
            "persona": principal.persona,
            "roles": list(principal.roles),
            "ns": list(principal.allowed_namespaces),
            "wns": list(principal.writable_namespaces),
            "vns": list(principal.viewer_namespaces),
            "mut": principal.can_mutate,
            "surface": "admin" if admin_surface else "portal",
            "csrf": csrf_nonce,
            "exp": int(time.time()) + ttl_seconds,
        }
        raw_b64 = (
            base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            .rstrip(b"=")
            .decode("ascii")
        )
        sig = hmac.new(secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        csrf_token = hmac.new(
            secret.encode("utf-8"), f"csrf:{csrf_nonce}:{principal.subject}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return cookie_name, f"{raw_b64}.{sig}", csrf_token

    def derive_csrf_token_from_cookie(
        self, cookie_value: str, admin_surface: bool = False
    ) -> str | None:
        """Derive the session-bound `X-CSRF-Token` from a verified session cookie (for `GET /auth/me`)."""
        if not cookie_value or "." not in cookie_value:
            return None
        raw_b64, got_sig = cookie_value.rsplit(".", 1)
        secret = (
            self.config.admin_cookie_secret if admin_surface else self.config.user_cookie_secret
        )
        exp_sig = hmac.new(
            secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(got_sig, exp_sig):
            return None
        pad = "=" * (-len(raw_b64) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw_b64 + pad).decode("utf-8"))
        except Exception:
            return None
        expected_surface = "admin" if admin_surface else "portal"
        if payload.get("surface") != expected_surface or int(payload.get("exp", 0)) < int(time.time()):
            return None
        csrf_nonce = str(payload.get("csrf") or "")
        sub = str(payload.get("sub") or "")
        if not csrf_nonce or not sub:
            return None
        return hmac.new(
            secret.encode("utf-8"), f"csrf:{csrf_nonce}:{sub}".encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def verify_session_cookie(
        self,
        cookie_value: str,
        admin_surface: bool = False,
        csrf_header: str | None = None,
        require_csrf: bool = False,
    ) -> AuthPrincipal:
        if not cookie_value or "." not in cookie_value:
            raise AuthenticationError("Missing or malformed session cookie")
        raw_b64, got_sig = cookie_value.rsplit(".", 1)
        secret = (
            self.config.admin_cookie_secret if admin_surface else self.config.user_cookie_secret
        )
        exp_sig = hmac.new(
            secret.encode("utf-8"), raw_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(got_sig, exp_sig):
            raise AuthenticationError("Session cookie HMAC verification failed")

        pad = "=" * (-len(raw_b64) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw_b64 + pad).decode("utf-8"))
        except Exception as exc:
            raise AuthenticationError("Corrupted session payload") from exc

        if int(payload.get("exp", 0)) < int(time.time()):
            raise AuthenticationError("Session cookie expired")
        expected_surface = "admin" if admin_surface else "portal"
        if payload.get("surface") != expected_surface:
            raise AuthenticationError("Cross-port session surface mismatch")

        principal = AuthPrincipal(
            subject=payload["sub"],
            email=payload["email"],
            persona=payload["persona"],
            roles=tuple(payload.get("roles", [])),
            allowed_namespaces=tuple(payload.get("ns", [])),
            can_mutate=bool(payload.get("mut", True)),
            writable_namespaces=tuple(payload.get("wns", [])),
            viewer_namespaces=tuple(payload.get("vns", [])),
        )
        if admin_surface and not principal.is_pa_admin:
            raise AuthorizationError("Port 8081 PA Admin Console requires role 'pa-job-admin'")

        if require_csrf:
            expected_csrf = hmac.new(
                secret.encode("utf-8"),
                f"csrf:{payload.get('csrf', '')}:{principal.subject}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not csrf_header or not hmac.compare_digest(csrf_header, expected_csrf):
                raise SecurityValidationError("CSRF token missing or invalid")

        return principal

    def format_set_cookie_header(
        self, cookie_name: str, cookie_value: str, max_age: int = 28800, same_site: str = "Lax"
    ) -> str:
        attrs = [
            f"{cookie_name}={cookie_value}",
            "Path=/",
            f"Max-Age={max_age}",
            "HttpOnly",
            f"SameSite={same_site}",
        ]
        if self.config.cookie_secure:
            attrs.append("Secure")
        return "; ".join(attrs)


def validate_job_security_spec(
    payload: dict[str, Any],
    approved_templates: Iterable[str],
    allowed_registry_prefixes: Iterable[str],
) -> None:
    """Enforce `REQ-SEC-005`: ban raw PodSpec overrides & enforce Harbor registry + pinned tags."""

    def _scan_forbidden_keys(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k) in FORBIDDEN_POD_SPEC_KEYS:
                    raise SecurityValidationError(
                        f"Raw Kubernetes PodSpec field '{k}' is forbidden on the API; "
                        "jobs must bind to an approved template and typed parameters."
                    )
                _scan_forbidden_keys(v)
        elif isinstance(node, list):
            for item in node:
                _scan_forbidden_keys(item)

    _scan_forbidden_keys(payload)

    template_name = str(payload.get("template_name") or "gdc-standard-job-runner-v1").strip()
    if template_name not in set(approved_templates):
        raise SecurityValidationError(
            f"Unapproved job template {template_name!r}; allowed templates: {sorted(approved_templates)}"
        )

    worker_image = str(payload.get("worker_image") or "").strip()
    if not worker_image:
        raise SecurityValidationError("worker_image is required")
    if worker_image.endswith(":latest") or (":" not in worker_image.split("/")[-1] and "@sha256:" not in worker_image):
        raise SecurityValidationError(
            f"worker_image {worker_image!r} must specify an immutable pinned tag or @sha256 digest (':latest' is prohibited)"
        )
    if not _IMAGE_TAG_OR_DIGEST_RE.match(worker_image):
        raise SecurityValidationError(f"Invalid container image reference syntax: {worker_image!r}")

    prefixes = [p for p in allowed_registry_prefixes if p]
    if not any(worker_image.startswith(prefix) for prefix in prefixes):
        raise SecurityValidationError(
            f"worker_image {worker_image!r} is not from an allowlisted GDC Harbor registry ({prefixes})"
        )


def validate_notification_target(
    target_url: str,
    allowed_hosts: Iterable[str],
    sink_type: str = "generic-webhook",
    allow_http_emulation: bool = False,
    resolver: Callable[..., Any] | None = None,
) -> str:
    """Enforce `REQ-SEC-006`: SSRF validation, DNS rebinding protection & PA host allowlist."""
    if sink_type == "portal-feed":
        return "internal://portal-feed"
    if not target_url or not isinstance(target_url, str):
        raise SecurityValidationError("Notification target URL is required")

    parsed = urlparse(target_url.strip())
    if parsed.username or parsed.password:
        raise SecurityValidationError("Credentials embedded in notification URLs are forbidden; use Secret refs")

    if sink_type == "smtp-relay":
        allowed_schemes = {"smtps", "smtp"}
    else:
        allowed_schemes = {"https", "http"} if allow_http_emulation else {"https"}

    if parsed.scheme.lower() not in allowed_schemes:
        raise SecurityValidationError(
            f"Disallowed URL scheme {parsed.scheme!r} for sink type {sink_type!r} (expected {sorted(allowed_schemes)})"
        )

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SecurityValidationError("Notification URL missing hostname")
    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(".google.internal"):
        raise SecurityValidationError(f"Blocked internal/metadata hostname: {hostname!r}")

    # Check literal IP before DNS resolution
    try:
        literal_ip = ipaddress.ip_address(hostname)
        _reject_unsafe_ip(literal_ip, hostname)
    except ValueError:
        pass

    normalized_allowlist = {h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip()}
    if not _host_matches_allowlist(hostname, normalized_allowlist):
        raise SecurityValidationError(
            f"Destination host {hostname!r} is not in PA-governed ALLOWED_NOTIFICATION_HOSTS"
        )

    # Pre-connect DNS resolution check to prevent DNS rebinding to loopback / 169.254.169.254
    res_fn = resolver or socket.getaddrinfo
    port = parsed.port or (
        465
        if (sink_type == "smtp-relay" and parsed.scheme.lower() == "smtps")
        else (587 if sink_type == "smtp-relay" else (443 if parsed.scheme.lower() == "https" else 80))
    )
    try:
        infos = res_fn(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SecurityValidationError(f"DNS resolution failed for {hostname!r}: {exc}") from exc

    for info in infos:
        sockaddr = info[4]
        ip_obj = ipaddress.ip_address(sockaddr[0])
        _reject_unsafe_ip(ip_obj, hostname)

    return target_url.strip()


def _host_matches_allowlist(hostname: str, allowlist: set[str]) -> bool:
    if hostname in allowlist:
        return True
    for pattern in allowlist:
        if pattern.startswith("*.") and hostname.endswith(pattern[1:]):
            return True
    return False


def _reject_unsafe_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> None:
    if (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or str(ip_obj).startswith("169.254.")
    ):
        raise SecurityValidationError(
            f"SSRF blocked: {host!r} resolved to restricted loopback/link-local/metadata address {ip_obj}"
        )
