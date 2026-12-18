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

"""Dual-Mode Object Storage Adapter for gemma-client (GDC-ag Native S3 v4 <-> optional GCP Stepping-Stone GCS)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import HTTPException, UploadFile

try:
    from botocore.exceptions import (
        BotoCoreError,
        ClientError,
        EndpointConnectionError,
        NoCredentialsError,
    )
except ImportError:  # pragma: no cover - botocore is installed alongside boto3
    BotoCoreError = ClientError = EndpointConnectionError = NoCredentialsError = Exception  # type: ignore

MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))
_UPLOAD_CHUNK_SIZE = 1024 * 1024


def _normalize_bucket_name(raw_bucket: str) -> str:
    """Strip scheme prefixes (gs://, s3://) and any trailing subpaths from a bucket setting."""
    val = (raw_bucket or "").strip()
    while val.startswith(("gs://", "s3://")):
        val = val[5:].strip()
    val = val.strip("/")
    if "/" in val:
        val = val.split("/", 1)[0]
    return val.strip()


def _resolve_ca_bundle(
    ca_bundle: str | bool | None = None,
    *,
    require_ca: bool = False,
) -> str | bool:
    """Resolve CA bundle path; fail fast when require_ca=True (GDC-ag S3 requires org Root CA)."""
    if isinstance(ca_bundle, bool):
        return ca_bundle
    candidate = (
        ca_bundle
        if isinstance(ca_bundle, str) and ca_bundle.strip()
        else (os.getenv("AWS_CA_BUNDLE") or os.getenv("REQUESTS_CA_BUNDLE") or "")
    ).strip()
    if not candidate:
        if require_ca:
            raise ValueError(
                "GDC Root CA bundle is required when S3_ENDPOINT is set: "
                "configure AWS_CA_BUNDLE (or REQUESTS_CA_BUNDLE) pointing to a readable CA certificate file."
            )
        return True
    try:
        path = Path(candidate)
        if not path.is_file():
            if require_ca:
                raise ValueError(
                    f"GDC Root CA bundle path '{candidate}' does not exist or is not a regular file."
                )
            return True
        with path.open("rb"):
            pass
        return candidate
    except OSError as exc:
        if require_ca:
            raise ValueError(
                f"Cannot read GDC Root CA bundle at '{candidate}': {exc}"
            ) from exc
        print(f"Warning: Cannot access CA bundle path '{candidate}': {exc}")
        return True


def _build_s3_client(
    endpoint: str,
    region: str,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    ca_bundle: str | bool | None = None,
) -> Any:
    """Construct a GDC-ag compatible boto3 S3 v4 client (path-style + when_required checksums)."""
    clean_endpoint = (endpoint or "").strip()
    clean_region = (region or "").strip()
    if not clean_endpoint:
        raise ValueError("S3_ENDPOINT must be configured to build an S3 client")
    if not clean_region:
        raise ValueError(
            "S3_REGION (or REGION) must be explicitly configured when S3_ENDPOINT is set "
            "(for example, your GDC zone such as 'us-virginia1-a')."
        )

    import boto3
    from botocore.config import Config

    cfg_kwargs: dict[str, Any] = {
        "signature_version": "s3v4",
        "connect_timeout": 5,
        "read_timeout": 10,
        "s3": {"addressing_style": "path"},
        "request_checksum_calculation": "when_required",
        "response_checksum_validation": "when_required",
    }
    try:
        boto_cfg = Config(**cfg_kwargs)
    except TypeError:
        cfg_kwargs.pop("request_checksum_calculation", None)
        cfg_kwargs.pop("response_checksum_validation", None)
        boto_cfg = Config(**cfg_kwargs)

    return boto3.client(
        "s3",
        endpoint_url=clean_endpoint,
        aws_access_key_id=(access_key_id or "").strip() or None,
        aws_secret_access_key=(secret_access_key or "").strip() or None,
        verify=_resolve_ca_bundle(ca_bundle, require_ca=True),
        config=boto_cfg,
        region_name=clean_region,
    )


def _map_s3_error(exc: Exception, operation: str) -> HTTPException:
    """Translate botocore/S3 exceptions into structured HTTPException responses."""
    if isinstance(exc, (NoCredentialsError, EndpointConnectionError)):
        return HTTPException(
            status_code=503,
            detail=f"Object storage service unavailable during {operation}",
        )
    if isinstance(exc, ClientError):
        err_info = (getattr(exc, "response", None) or {}).get("Error", {})
        code = str(err_info.get("Code") or "")
        if operation == "download" and code in ("NoSuchKey", "404", "NotFound"):
            return HTTPException(status_code=404, detail="Object not found in storage")
        if code in ("ServiceUnavailable", "SlowDown", "RequestTimeout"):
            return HTTPException(
                status_code=503,
                detail=f"Object storage temporarily unavailable during {operation}",
            )
        return HTTPException(
            status_code=502,
            detail=f"Upstream object storage request failed during {operation}",
        )
    return HTTPException(
        status_code=502,
        detail=f"Upstream object storage error during {operation}",
    )


INPUT_BUCKET = _normalize_bucket_name(
    os.getenv("INPUT_BUCKET", "gemma-client-files-test-project")
)

LOCAL_STORAGE_ROOT = Path(os.getenv("LOCAL_STORAGE_DIR", "/tmp/gemma-uploads"))
LOCAL_STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
ENABLE_GCS_UPLOAD = os.getenv("ENABLE_GCS_UPLOAD", "true").lower() == "true"

# GDC-ag Native Object Storage S3-compatible endpoint configuration (object.gdc.goog/v1 Bucket)
S3_ENDPOINT = (
    os.getenv("S3_ENDPOINT")
    or os.getenv("OBJECT_STORAGE_ENDPOINT")
    or ""
).strip()
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "").strip()
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "").strip()
# No hardcoded "zone1" default: real GDC air-gapped zones must be configured explicitly
S3_REGION = (os.getenv("S3_REGION") or os.getenv("REGION") or "").strip()
S3_CA_BUNDLE: str | bool = True

s3_client = None
if ENABLE_GCS_UPLOAD and S3_ENDPOINT:
    try:
        S3_CA_BUNDLE = _resolve_ca_bundle(require_ca=True)
        s3_client = _build_s3_client(
            endpoint=S3_ENDPOINT,
            region=S3_REGION,
            access_key_id=AWS_ACCESS_KEY_ID,
            secret_access_key=AWS_SECRET_ACCESS_KEY,
            ca_bundle=S3_CA_BUNDLE,
        )
    except Exception as e:
        print(f"Warning: Could not initialize GDC S3 Object Storage Client: {e}")
        S3_CA_BUNDLE = False
        s3_client = None
else:
    S3_CA_BUNDLE = _resolve_ca_bundle(require_ca=False)

# Initialize optional GCS Client ONLY when S3_ENDPOINT is NOT configured (GCP Stepping-Stone).
# When S3_ENDPOINT is set on GDC-ag, skip GCS fallback so pods fail closed rather than attempting GCP ADC.
storage_client = None
if ENABLE_GCS_UPLOAD and not S3_ENDPOINT:
    try:
        from google.cloud import storage as gcs_storage  # type: ignore

        storage_client = gcs_storage.Client()
    except ImportError:
        storage_client = None
    except Exception as e:
        print(f"Warning: Could not initialize GCS Storage Client: {e}")
        storage_client = None


def _sanitize_segment(name: str) -> str:
    safe = os.path.basename((name or "").replace("\\", "/")).strip()
    decoded = unquote(unquote(safe))
    if not safe or safe in (".", "..") or "/" in decoded or _has_unsafe_path_tokens(safe):
        raise HTTPException(status_code=400, detail="Invalid file or user path segment")
    return safe


def _has_unsafe_path_tokens(raw_path: str) -> bool:
    """Detect backslashes, NUL bytes, or raw/percent-encoded traversal segments."""
    if not raw_path or "\x00" in raw_path or "\\" in raw_path:
        return True
    current = raw_path
    for _ in range(3):
        if "\\" in current or "\x00" in current:
            return True
        if current.startswith("/") or current.endswith("/"):
            return True
        segments = current.split("/")
        if any(seg in ("", ".", "..") for seg in segments):
            return True
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return False


def _parse_object_uri(
    object_uri: str,
    allowed_bucket: str | None = None,
) -> tuple[str, str]:
    """Parse and strictly validate a gs:// or s3:// URI against traversal and cross-bucket access."""
    if not isinstance(object_uri, str) or not object_uri.startswith(("gs://", "s3://")):
        raise ValueError(f"Unsupported storage URI: {object_uri}")

    remainder = object_uri[5:]
    if "://" in remainder or "\\" in remainder or "\x00" in remainder:
        raise ValueError("Invalid storage path")

    parts = remainder.split("/", 1)
    if len(parts) != 2:
        raise ValueError("Invalid storage path")

    bucket_name, blob_name = parts[0].strip(), parts[1]
    if not bucket_name or not blob_name or not blob_name.strip():
        raise ValueError("Invalid storage path")
    if _has_unsafe_path_tokens(bucket_name) or _has_unsafe_path_tokens(blob_name):
        raise ValueError("Invalid storage path")

    expected_bucket = (
        _normalize_bucket_name(allowed_bucket)
        if allowed_bucket is not None
        else INPUT_BUCKET
    )
    if (
        expected_bucket
        and "PLACEHOLDER" not in expected_bucket
        and bucket_name != expected_bucket
    ):
        raise ValueError(
            f"Cross-bucket access denied: bucket '{bucket_name}' is not allowed"
        )

    return bucket_name, blob_name


def _local_file_path(rel_path: str) -> Path:
    if _has_unsafe_path_tokens(rel_path):
        raise HTTPException(status_code=400, detail="Invalid storage path")
    parts = rel_path.split("/")
    root_resolved = LOCAL_STORAGE_ROOT.resolve()
    target = (root_resolved / Path(*parts)).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid storage path") from exc
    return target


async def _read_upload_bounded(
    file: UploadFile,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> bytes:
    """Read an UploadFile in bounded chunks to prevent unbounded memory exhaustion."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds maximum allowed size of {max_bytes} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _write_local_file(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _unlink_local_file(target: Path) -> None:
    if target.exists():
        target.unlink()


async def upload_file_to_gcs(file: UploadFile, user_id: str, is_shared: bool) -> str:
    safe_filename = _sanitize_segment(file.filename or "upload.bin")
    safe_user = _sanitize_segment(user_id) if not is_shared else ""

    prefix = "shared" if is_shared else f"users/{safe_user}"
    blob_name = f"{prefix}/{safe_filename}"

    data = await _read_upload_bounded(file)

    # Always persist to shared pod/PVC storage for low-latency retrieval & air-gap resilience
    local_target = _local_file_path(blob_name)
    await asyncio.to_thread(_write_local_file, local_target, data)

    if INPUT_BUCKET and "PLACEHOLDER" not in INPUT_BUCKET:
        if s3_client:
            try:
                await asyncio.to_thread(
                    s3_client.put_object,
                    Bucket=INPUT_BUCKET,
                    Key=blob_name,
                    Body=data,
                    ContentType=file.content_type or "application/octet-stream",
                )
                return f"s3://{INPUT_BUCKET}/{blob_name}"
            except Exception as e:
                print(
                    f"Notice: GDC S3 Object Storage upload failed ({e}); using local storage for {blob_name}"
                )

        if storage_client and not S3_ENDPOINT:
            try:
                bucket = storage_client.bucket(INPUT_BUCKET)
                blob = bucket.blob(blob_name)
                await asyncio.to_thread(
                    blob.upload_from_string,
                    data,
                    content_type=file.content_type,
                    timeout=10,
                )
                return f"gs://{INPUT_BUCKET}/{blob_name}"
            except Exception as e:
                print(
                    f"Notice: GCS upload failed ({e}); using local pod storage for {blob_name}"
                )

    return f"local://{blob_name}"


async def delete_file_from_gcs(gcs_path: str):
    if gcs_path.startswith("local://"):
        rel_path = gcs_path[len("local://") :]
        local_target = _local_file_path(rel_path)
        await asyncio.to_thread(_unlink_local_file, local_target)
        return

    if not gcs_path.startswith(("gs://", "s3://")):
        return

    try:
        bucket_name, blob_name = _parse_object_uri(gcs_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    local_target = _local_file_path(blob_name)
    await asyncio.to_thread(_unlink_local_file, local_target)

    if s3_client:
        try:
            await asyncio.to_thread(
                s3_client.delete_object, Bucket=bucket_name, Key=blob_name
            )
        except Exception as e:
            print(f"Notice: GDC S3 delete skipped ({e})")
    elif storage_client and not S3_ENDPOINT:
        try:
            bucket = storage_client.bucket(bucket_name)
            blob = bucket.blob(blob_name)
            await asyncio.to_thread(blob.delete, timeout=10)
        except Exception as e:
            print(f"Notice: GCS delete skipped ({e})")


def get_blob_content(gcs_path: str) -> bytes:
    if gcs_path.startswith("local://"):
        rel_path = gcs_path[len("local://") :]
        local_target = _local_file_path(rel_path)
        if not local_target.exists():
            raise FileNotFoundError(f"Local file not found: {rel_path}")
        return local_target.read_bytes()

    if gcs_path.startswith(("gs://", "s3://")):
        bucket_name, blob_name = _parse_object_uri(gcs_path)

        local_target = _local_file_path(blob_name)
        if local_target.exists():
            return local_target.read_bytes()

        if s3_client:
            body = None
            try:
                resp = s3_client.get_object(Bucket=bucket_name, Key=blob_name)
                body = resp.get("Body")
                return body.read() if body is not None else b""
            except (BotoCoreError, ClientError) as exc:
                raise _map_s3_error(exc, "download") from exc
            finally:
                if body is not None:
                    close_fn = getattr(body, "close", None)
                    if callable(close_fn):
                        close_fn()

        if S3_ENDPOINT:
            raise HTTPException(
                status_code=503,
                detail="GDC S3 Object Storage client is not initialized",
            )

        if not storage_client:
            raise HTTPException(status_code=503, detail="Storage service unavailable")
        bucket = storage_client.bucket(bucket_name)
        blob = bucket.blob(blob_name)
        return blob.download_as_bytes(timeout=10)

    raise ValueError(f"Unsupported storage path: {gcs_path}")
