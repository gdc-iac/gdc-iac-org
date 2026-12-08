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

"""Dual-Mode Object Storage Adapter (GDC-ag Native S3 v4 <-> optional GCP Stepping-Stone GCS)."""

import os
from fastapi import UploadFile, HTTPException

INPUT_BUCKET = os.getenv("INPUT_BUCKET", "gemini-gui-files-test-project").strip()
while INPUT_BUCKET.startswith(("gs://", "s3://")):
    INPUT_BUCKET = INPUT_BUCKET[5:].strip("/")

# GDC-ag Native Object Storage S3-compatible endpoint configuration (object.gdc.goog/v1 Bucket)
S3_ENDPOINT = (
    os.getenv("S3_ENDPOINT")
    or os.getenv("OBJECT_STORAGE_ENDPOINT")
    or ""
).strip()
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "").strip()
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "").strip()
S3_REGION = os.getenv("S3_REGION", os.getenv("REGION", "zone1")).strip()
S3_CA_BUNDLE = os.getenv("AWS_CA_BUNDLE") or os.getenv("REQUESTS_CA_BUNDLE") or True

s3_client = None
if S3_ENDPOINT:
    try:
        import boto3
        from botocore.client import Config

        s3_client = boto3.client(
            "s3",
            endpoint_url=S3_ENDPOINT,
            aws_access_key_id=AWS_ACCESS_KEY_ID or None,
            aws_secret_access_key=AWS_SECRET_ACCESS_KEY or None,
            verify=S3_CA_BUNDLE,
            config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=10),
            region_name=S3_REGION,
        )
    except Exception as e:
        print(f"Warning: Could not initialize GDC S3 Object Storage Client: {e}")
        s3_client = None

# Initialize optional GCS Client (lazy import — GCP Stepping-Stone only; omitted in GDC-ag production images)
storage_client = None
if not s3_client:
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
    if not safe or safe in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid file or user path segment")
    return safe


def _parse_object_uri(object_uri: str) -> tuple[str, str]:
    if not object_uri.startswith(("gs://", "s3://")):
        raise ValueError(f"Unsupported storage URI: {object_uri}")
    stripped = object_uri[5:]
    while stripped.startswith(("gs://", "s3://")):
        stripped = stripped[5:]
    parts = stripped.split("/", 1)
    if len(parts) != 2:
        raise ValueError("Invalid storage path")
    bucket_name, blob_name = parts
    if ".." in blob_name.split("/"):
        raise ValueError("Invalid storage path")
    return bucket_name, blob_name


async def upload_file_to_gcs(file: UploadFile, user_id: str, is_shared: bool) -> str:
    if not s3_client and not storage_client:
        raise HTTPException(
            status_code=500,
            detail="Storage service unavailable (configure S3_ENDPOINT for GDC-ag Object Storage)",
        )

    safe_filename = _sanitize_segment(file.filename or "upload.bin")
    safe_user = _sanitize_segment(user_id) if not is_shared else ""
    prefix = "shared" if is_shared else f"users/{safe_user}"
    blob_name = f"{prefix}/{safe_filename}"

    data = await file.read()

    if s3_client:
        s3_client.put_object(
            Bucket=INPUT_BUCKET,
            Key=blob_name,
            Body=data,
            ContentType=file.content_type or "application/octet-stream",
        )
        return f"s3://{INPUT_BUCKET}/{blob_name}"

    bucket = storage_client.bucket(INPUT_BUCKET)
    blob = bucket.blob(blob_name)
    blob.upload_from_string(data, content_type=file.content_type)
    return f"gs://{INPUT_BUCKET}/{blob_name}"


async def delete_file_from_gcs(gcs_path: str):
    if not s3_client and not storage_client:
        raise HTTPException(status_code=500, detail="Storage service unavailable")

    if not gcs_path.startswith(("gs://", "s3://")):
        return

    try:
        bucket_name, blob_name = _parse_object_uri(gcs_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if s3_client:
        s3_client.delete_object(Bucket=bucket_name, Key=blob_name)
        return

    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(blob_name)
    blob.delete()


def get_blob_content(gcs_path: str) -> bytes:
    if not s3_client and not storage_client:
        raise Exception("Storage service unavailable")

    bucket_name, blob_name = _parse_object_uri(gcs_path)

    if s3_client:
        resp = s3_client.get_object(Bucket=bucket_name, Key=blob_name)
        return resp["Body"].read()

    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(blob_name)
    return blob.download_as_bytes()
