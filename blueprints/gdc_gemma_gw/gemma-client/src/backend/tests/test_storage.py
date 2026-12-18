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

"""Mocked-boto3 unit tests for gemma-client GDC-ag S3 storage adapter.

Runnable via either `pytest` (with requirements installed) or stdlib `python3 -m unittest`.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def _ensure_test_shims() -> tuple[type, type, type, type, type, type]:
    """Use real fastapi/botocore/boto3 when installed, or lightweight shims for stdlib unittest."""
    try:
        from fastapi import HTTPException, UploadFile
    except ImportError:
        fastapi_mod = types.ModuleType("fastapi")

        class HTTPException(Exception):  # type: ignore[no-redef]
            def __init__(self, status_code: int, detail: str = ""):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        class UploadFile:  # type: ignore[no-redef]
            def __init__(self, filename: str = "", file=None, headers=None):
                self.filename = filename
                self.file = file or io.BytesIO(b"")
                self.headers = headers or {}
                self.content_type = self.headers.get("content-type")

            async def read(self, size: int = -1) -> bytes:
                return self.file.read(size)

        fastapi_mod.HTTPException = HTTPException  # type: ignore[attr-defined]
        fastapi_mod.UploadFile = UploadFile  # type: ignore[attr-defined]
        sys.modules["fastapi"] = fastapi_mod

    try:
        import boto3  # noqa: F401
        from botocore.config import Config  # noqa: F401
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            EndpointConnectionError,
            NoCredentialsError,
        )
    except ImportError:
        boto3_mod = types.ModuleType("boto3")
        boto3_mod.client = MagicMock()  # type: ignore[attr-defined]
        sys.modules["boto3"] = boto3_mod

        botocore_mod = types.ModuleType("botocore")
        botocore_cfg_mod = types.ModuleType("botocore.config")
        botocore_exc_mod = types.ModuleType("botocore.exceptions")

        class Config:  # type: ignore[no-redef]
            def __init__(self, **kwargs):
                for k, v in kwargs.items():
                    setattr(self, k, v)

        class BotoCoreError(Exception):  # type: ignore[no-redef]
            pass

        class ClientError(Exception):  # type: ignore[no-redef]
            def __init__(self, error_response: dict, operation_name: str):
                super().__init__(f"{operation_name}: {error_response}")
                self.response = error_response
                self.operation_name = operation_name

        class EndpointConnectionError(BotoCoreError):  # type: ignore[no-redef]
            def __init__(self, endpoint_url: str = ""):
                super().__init__(f"Could not connect to {endpoint_url}")

        class NoCredentialsError(BotoCoreError):  # type: ignore[no-redef]
            pass

        botocore_cfg_mod.Config = Config  # type: ignore[attr-defined]
        botocore_exc_mod.BotoCoreError = BotoCoreError  # type: ignore[attr-defined]
        botocore_exc_mod.ClientError = ClientError  # type: ignore[attr-defined]
        botocore_exc_mod.EndpointConnectionError = EndpointConnectionError  # type: ignore[attr-defined]
        botocore_exc_mod.NoCredentialsError = NoCredentialsError  # type: ignore[attr-defined]
        sys.modules["botocore"] = botocore_mod
        sys.modules["botocore.config"] = botocore_cfg_mod
        sys.modules["botocore.exceptions"] = botocore_exc_mod

    return (
        HTTPException,
        UploadFile,
        BotoCoreError,
        ClientError,
        EndpointConnectionError,
        NoCredentialsError,
    )


(
    HTTPException,
    UploadFile,
    BotoCoreError,
    ClientError,
    EndpointConnectionError,
    NoCredentialsError,
) = _ensure_test_shims()

_ENV_KEYS = (
    "INPUT_BUCKET",
    "LOCAL_STORAGE_DIR",
    "ENABLE_GCS_UPLOAD",
    "S3_ENDPOINT",
    "OBJECT_STORAGE_ENDPOINT",
    "S3_REGION",
    "REGION",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "MAX_UPLOAD_BYTES",
)


class TestGemmaClientS3Storage(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sys.modules.pop("storage", None)
        self._tmp.cleanup()

    def _load_storage(self, env: dict[str, str]):
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["LOCAL_STORAGE_DIR"] = str(self.tmp_path / "uploads")
        os.environ.update(env)
        sys.modules.pop("storage", None)
        return importlib.import_module("storage")

    def test_build_s3_client_path_style_and_when_required_checksums(self):
        storage = self._load_storage(
            {"ENABLE_GCS_UPLOAD": "false", "INPUT_BUCKET": "s3://my-bucket/sub/path"}
        )
        self.assertEqual(storage.INPUT_BUCKET, "my-bucket")

        ca_file = self.tmp_path / "ca.crt"
        ca_file.write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n")

        captured = {}

        def fake_boto_client(service, **kwargs):
            captured["service"] = service
            captured["kwargs"] = kwargs
            return MagicMock()

        with patch("boto3.client", side_effect=fake_boto_client):
            storage._build_s3_client(
                endpoint="https://objectstorage.gdc.goog",
                region="us-virginia1-a",
                access_key_id="ak-test",
                secret_access_key="sk-test",
                ca_bundle=f"  {ca_file}  ",
            )

        self.assertEqual(captured["service"], "s3")
        kwargs = captured["kwargs"]
        self.assertEqual(kwargs["endpoint_url"], "https://objectstorage.gdc.goog")
        self.assertEqual(kwargs["region_name"], "us-virginia1-a")
        self.assertEqual(kwargs["verify"], str(ca_file))
        cfg = kwargs["config"]
        self.assertEqual(cfg.signature_version, "s3v4")
        self.assertEqual(cfg.s3, {"addressing_style": "path"})
        self.assertEqual(getattr(cfg, "request_checksum_calculation", None), "when_required")
        self.assertEqual(getattr(cfg, "response_checksum_validation", None), "when_required")

    def test_build_s3_client_typeerror_fallback_for_older_botocore(self):
        storage = self._load_storage({"ENABLE_GCS_UPLOAD": "false"})
        ca_file = self.tmp_path / "ca.crt"
        ca_file.write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n")
        calls = []

        def fake_config(**kwargs):
            calls.append(dict(kwargs))
            if "request_checksum_calculation" in kwargs:
                raise TypeError("unexpected keyword argument")
            return MagicMock(
                s3=kwargs.get("s3"),
                signature_version=kwargs.get("signature_version"),
            )

        with patch("botocore.config.Config", side_effect=fake_config), patch(
            "boto3.client", return_value=MagicMock()
        ):
            storage._build_s3_client(
                endpoint="https://objectstorage.gdc.goog",
                region="us-virginia1-a",
                ca_bundle=str(ca_file),
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["s3"], {"addressing_style": "path"})
        self.assertNotIn("request_checksum_calculation", calls[1])

    def test_missing_s3_region_has_no_zone1_default_and_skips_gcs_fallback(self):
        mock_gcs_client = MagicMock()
        fake_gcs_mod = MagicMock(Client=mock_gcs_client)
        with patch.dict(sys.modules, {"google.cloud.storage": fake_gcs_mod}):
            storage = self._load_storage(
                {
                    "ENABLE_GCS_UPLOAD": "true",
                    "S3_ENDPOINT": "https://objectstorage.gdc.goog",
                    "INPUT_BUCKET": "gemma-bucket",
                }
            )

        self.assertEqual(storage.S3_REGION, "")
        self.assertIsNone(storage.s3_client)
        self.assertIsNone(storage.storage_client)
        mock_gcs_client.assert_not_called()

        with self.assertRaisesRegex(ValueError, "S3_REGION"):
            storage._build_s3_client(endpoint="https://objectstorage.gdc.goog", region="")

    def test_resolve_ca_bundle_fails_fast_when_required(self):
        missing_ca = self.tmp_path / "missing-ca.crt"
        storage = self._load_storage(
            {
                "ENABLE_GCS_UPLOAD": "false",
                "AWS_CA_BUNDLE": f"  {missing_ca}  ",
            }
        )
        # Optional mode falls back to True
        self.assertIs(storage._resolve_ca_bundle(), True)
        self.assertIs(storage._resolve_ca_bundle("   "), True)
        # Required mode (GDC-ag S3) fails fast on unset or missing CA bundle
        with self.assertRaisesRegex(ValueError, "does not exist"):
            storage._resolve_ca_bundle(require_ca=True)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            storage._build_s3_client(
                endpoint="https://objectstorage.gdc.goog",
                region="us-virginia1-a",
            )
        with self.assertRaisesRegex(ValueError, "GDC Root CA bundle is required"):
            self._load_storage({"ENABLE_GCS_UPLOAD": "false"})._resolve_ca_bundle(
                require_ca=True
            )

    def test_resolve_ca_bundle_fails_fast_on_permission_error_when_s3_enabled(self):
        with patch.object(Path, "is_file", side_effect=PermissionError(13, "Permission denied")):
            storage = self._load_storage(
                {
                    "ENABLE_GCS_UPLOAD": "true",
                    "S3_ENDPOINT": "https://objectstorage.gdc.goog",
                    "S3_REGION": "us-virginia1-a",
                    "AWS_CA_BUNDLE": "/restricted/gdc-root-ca.crt",
                }
            )
            self.assertIs(storage.S3_CA_BUNDLE, False)
            self.assertIsNone(storage.s3_client)
            with self.assertRaisesRegex(ValueError, "Cannot read GDC Root CA bundle"):
                storage._resolve_ca_bundle("/restricted/gdc-root-ca.crt", require_ca=True)

    def test_sanitize_segment_rejects_unsafe_path_tokens(self):
        storage = self._load_storage({"ENABLE_GCS_UPLOAD": "false"})
        self.assertEqual(storage._sanitize_segment("note.txt"), "note.txt")
        for bad_seg in ("", ".", "..", "%2e%2e", "%252e%252e", "a%2fb", "file\x00.txt"):
            with self.subTest(seg=bad_seg):
                with self.assertRaises(HTTPException) as ctx:
                    storage._sanitize_segment(bad_seg)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_parse_object_uri_rejects_traversal_and_cross_bucket(self):
        storage = self._load_storage(
            {"ENABLE_GCS_UPLOAD": "false", "INPUT_BUCKET": "s3://allowed-bucket/ignored"}
        )
        self.assertEqual(
            storage._parse_object_uri("s3://allowed-bucket/users/u1/report.pdf"),
            ("allowed-bucket", "users/u1/report.pdf"),
        )

        bad_uris = [
            "http://allowed-bucket/a.txt",
            "s3:///users/u1/a.txt",
            "s3://allowed-bucket/",
            "s3://allowed-bucket/   ",
            "s3://allowed-bucket/users/../secret.txt",
            "s3://allowed-bucket/users/%2e%2e/secret.txt",
            "s3://allowed-bucket/users/%252e%252e/secret.txt",
            "s3://allowed-bucket/users\\secret.txt",
            "s3://allowed-bucket/users/%5csecret.txt",
            "s3://other-bucket/users/u1/a.txt",
            "s3://s3://allowed-bucket/a.txt",
        ]
        for uri in bad_uris:
            with self.subTest(uri=uri):
                with self.assertRaises(ValueError):
                    storage._parse_object_uri(uri)

    def test_upload_delete_get_and_close_body_with_mocked_s3(self):
        storage = self._load_storage(
            {
                "ENABLE_GCS_UPLOAD": "true",
                "S3_ENDPOINT": "https://objectstorage.gdc.goog",
                "S3_REGION": "us-virginia1-a",
                "INPUT_BUCKET": "gemma-bucket",
                "MAX_UPLOAD_BYTES": "16",
            }
        )
        fake_s3 = MagicMock()
        storage.s3_client = fake_s3

        # 1. Bounded upload size limit returns HTTP 413
        oversized = UploadFile(filename="big.txt", file=io.BytesIO(b"0123456789abcdefX"))
        with self.assertRaises(HTTPException) as ctx_413:
            asyncio.run(storage.upload_file_to_gcs(oversized, "user1", False))
        self.assertEqual(ctx_413.exception.status_code, 413)

        # 2. Normal upload calls put_object and returns s3:// URI
        small = UploadFile(
            filename="note.txt",
            file=io.BytesIO(b"hello-gdc"),
            headers={"content-type": "text/plain"},
        )
        uri = asyncio.run(storage.upload_file_to_gcs(small, "user1", False))
        self.assertEqual(uri, "s3://gemma-bucket/users/user1/note.txt")
        fake_s3.put_object.assert_called_once_with(
            Bucket="gemma-bucket",
            Key="users/user1/note.txt",
            Body=b"hello-gdc",
            ContentType="text/plain",
        )

        # 3. Delete removes local copy and calls delete_object
        asyncio.run(storage.delete_file_from_gcs(uri))
        fake_s3.delete_object.assert_called_once_with(
            Bucket="gemma-bucket", Key="users/user1/note.txt"
        )

        # 4. get_blob_content fetches from S3 when local cache is absent and closes Body in finally
        body_mock = MagicMock()
        body_mock.read.return_value = b"from-s3"
        fake_s3.get_object.return_value = {"Body": body_mock}
        self.assertEqual(storage.get_blob_content(uri), b"from-s3")
        body_mock.close.assert_called_once()

        # 4b. Body.read() BotoCoreError maps to HTTP 502 and still closes Body
        failing_body = MagicMock()
        failing_body.read.side_effect = BotoCoreError()
        fake_s3.get_object.return_value = {"Body": failing_body}
        with self.assertRaises(HTTPException) as read_502:
            storage.get_blob_content(uri)
        self.assertEqual(read_502.exception.status_code, 502)
        failing_body.close.assert_called_once()

        # 5. Structured error mapping on get_object failure
        fake_s3.get_object.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject"
        )
        with self.assertRaises(HTTPException) as ctx_404:
            storage.get_blob_content(uri)
        self.assertEqual(ctx_404.exception.status_code, 404)

        fake_s3.get_object.side_effect = EndpointConnectionError(
            endpoint_url="https://objectstorage.gdc.goog"
        )
        with self.assertRaises(HTTPException) as ctx_503:
            storage.get_blob_content(uri)
        self.assertEqual(ctx_503.exception.status_code, 503)

        fake_s3.get_object.side_effect = BotoCoreError()
        with self.assertRaises(HTTPException) as ctx_502:
            storage.get_blob_content(uri)
        self.assertEqual(ctx_502.exception.status_code, 502)


if __name__ == "__main__":
    unittest.main()
