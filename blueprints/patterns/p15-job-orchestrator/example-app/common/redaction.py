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
"""Pre-archive secret redaction, safe subprocess env scrubbing, and object key validation."""

from __future__ import annotations

import os
import re
from typing import Any

_OBJECT_KEY_RE = re.compile(r"^[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)*$")

_PEM_BEGIN_MARKER = "-----BEGIN "
_PEM_HEADER_SUFFIX = "PRIVATE KEY-----"
_PEM_END_PREFIX = "-----END "

_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_BARE_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_URI_CREDS_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@\"']+:[^/\s@\"']+)@"
)
_QUOTED_SECRET_RE = re.compile(
    r'(?i)(["\']?[A-Za-z0-9_.-]*(?:password|passwd|secret|client_secret|api_key|apikey|'
    r'access_token|refresh_token|auth_token|private_key|cookie_secret|hmac_secret|'
    r'secret_access_key)["\']?\s*[:=]\s*)(["\'])([^"\'\r\n]+)\2'
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:password|passwd|secret|client_secret|api_key|apikey|"
    r"access_token|refresh_token|auth_token|aws_secret_access_key|secret_access_key|"
    r"smtp_password|hmac_secret|cookie_secret))\s*([:=])\s*([^\s,\"'&;}\]]+)"
)
_JSON_SECRET_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|api_key|apikey|private_key|cookie_secret)"
)
_AWS_KEY_ID_RE = re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")

_SAFE_ENV_ALLOWLIST = {
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "PYTHONPATH",
    "PYTHONUNBUFFERED",
    "AWS_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "SSL_CERT_FILE",
    "S3_ENDPOINT",
    "S3_REGION",
    "BUCKET_NAME",
    "PROJECT_ID",
    "NAMESPACE",
}


def _redact_pem_blocks_linear(text: str) -> str:
    """Redact PEM private key blocks in O(N) linear time (no regex backtracking on unclosed headers)."""
    if _PEM_BEGIN_MARKER not in text:
        return text
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        start = text.find(_PEM_BEGIN_MARKER, pos)
        if start == -1:
            out.append(text[pos:])
            break
        line_end = text.find("\n", start)
        header_end = length if line_end == -1 else line_end
        header_line = text[start:header_end].strip()
        if not header_line.endswith(_PEM_HEADER_SUFFIX):
            out.append(text[pos : start + len(_PEM_BEGIN_MARKER)])
            pos = start + len(_PEM_BEGIN_MARKER)
            continue
        label = header_line[len(_PEM_BEGIN_MARKER) : -len("-----")]
        end_marker = f"{_PEM_END_PREFIX}{label}-----"
        end_idx = text.find(end_marker, header_end)
        if end_idx == -1:
            # Unclosed PEM private key header: scrub through end of text safely in O(N)
            out.append(text[pos:start])
            out.append("[REDACTED_PRIVATE_KEY]")
            break
        out.append(text[pos:start])
        out.append("[REDACTED_PRIVATE_KEY]")
        pos = end_idx + len(end_marker)
    return "".join(out)


def redact_secrets(text: str) -> str:
    """Scrub credentials, bearer tokens, URI creds, bare JWTs, and PEM keys before Bucket archival."""
    if not text:
        return text
    scrubbed = _redact_pem_blocks_linear(text)
    scrubbed = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED_TOKEN]", scrubbed)
    scrubbed = _BARE_JWT_RE.sub("[REDACTED_JWT]", scrubbed)
    scrubbed = _URI_CREDS_RE.sub(r"\1[REDACTED_CREDENTIALS]@", scrubbed)
    scrubbed = _QUOTED_SECRET_RE.sub(r"\1\2[REDACTED_SECRET]\2", scrubbed)
    scrubbed = _KV_SECRET_RE.sub(r"\1\2[REDACTED_SECRET]", scrubbed)
    scrubbed = _AWS_KEY_ID_RE.sub("[REDACTED_ACCESS_KEY_ID]", scrubbed)
    return scrubbed


def redact_payload(value: Any) -> Any:
    """Recursively scrub sensitive dictionary keys and string values in structured JSON payloads."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if _JSON_SECRET_KEY_RE.search(str(k)):
                out[k] = "[REDACTED_SECRET]"
            else:
                out[k] = redact_payload(v)
        return out
    return value


def validate_object_key(object_key: str) -> str:
    """Validate canonical object storage keys and reject path traversal ('..') or absolute paths."""
    if not object_key or not isinstance(object_key, str):
        raise ValueError("Object key must be a non-empty string")
    cleaned = object_key.strip()
    if "\x00" in cleaned or cleaned.startswith("/") or cleaned.endswith("/"):
        raise ValueError(f"Invalid object key boundary: {object_key!r}")
    segments = cleaned.split("/")
    for seg in segments:
        if seg in ("", ".", "..") or ".." in seg:
            raise ValueError(f"Path traversal rejected in object key: {object_key!r}")
    if not _OBJECT_KEY_RE.match(cleaned):
        raise ValueError(f"Object key contains disallowed characters: {object_key!r}")
    return cleaned


def build_safe_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal, secret-scrubbed environment dictionary for child worker processes."""
    safe_env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_ALLOWLIST}
    if extra:
        for k, v in extra.items():
            if not _JSON_SECRET_KEY_RE.search(k):
                safe_env[k] = str(v)
    return safe_env
