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

"""Mocked-boto3 and PredictionServiceClient unit tests for p10-gemini-gui backend.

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
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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
    "S3_ENDPOINT",
    "OBJECT_STORAGE_ENDPOINT",
    "S3_REGION",
    "REGION",
    "VERTEX_LOCATION",
    "GDC_ZONE",
    "PROJECT_ID",
    "GEMINI_ENDPOINT",
    "GEMINI_API_TOKEN",
    "GEMINI_AUTH_AUDIENCE",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
    "MAX_UPLOAD_BYTES",
)


class TestP10StorageAndChat(unittest.TestCase):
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
        sys.modules.pop("chat", None)
        self._tmp.cleanup()

    def _reset_env(self, env: dict[str, str]):
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        os.environ.update(env)

    def _load_storage(self, env: dict[str, str]):
        self._reset_env(env)
        sys.modules.pop("storage", None)
        return importlib.import_module("storage")

    def test_build_s3_client_path_style_and_when_required_checksums(self):
        storage = self._load_storage({"INPUT_BUCKET": "s3://gemini-bucket/nested/prefix"})
        self.assertEqual(storage.INPUT_BUCKET, "gemini-bucket")

        ca_file = self.tmp_path / "gdc-root-ca.crt"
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
                access_key_id="ak-demo",
                secret_access_key="sk-demo",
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

    def test_build_s3_client_typeerror_fallback(self):
        storage = self._load_storage({})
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

    def test_s3_endpoint_without_region_fails_closed_without_gcs_fallback(self):
        mock_gcs_client = MagicMock()
        fake_gcs_mod = MagicMock(Client=mock_gcs_client)
        with patch.dict(sys.modules, {"google.cloud.storage": fake_gcs_mod}):
            storage = self._load_storage(
                {
                    "S3_ENDPOINT": "https://objectstorage.gdc.goog",
                    "INPUT_BUCKET": "gemini-bucket",
                }
            )

        self.assertEqual(storage.S3_REGION, "")
        self.assertIsNone(storage.s3_client)
        self.assertIsNone(storage.storage_client)
        mock_gcs_client.assert_not_called()

        upload = UploadFile(filename="doc.txt", file=io.BytesIO(b"hello"))
        with self.assertRaises(HTTPException) as ctx_503:
            asyncio.run(storage.upload_file_to_gcs(upload, "u1", False))
        self.assertEqual(ctx_503.exception.status_code, 503)

    def test_resolve_ca_bundle_missing_file_fails_fast_when_required(self):
        missing_ca = self.tmp_path / "missing-ca.crt"
        storage = self._load_storage({"AWS_CA_BUNDLE": f" {missing_ca} "})
        # Optional mode falls back to True
        self.assertIs(storage._resolve_ca_bundle(), True)
        self.assertIs(storage._resolve_ca_bundle("  "), True)
        # Required mode (GDC-ag S3) fails fast on unset or missing CA bundle
        with self.assertRaisesRegex(ValueError, "does not exist"):
            storage._resolve_ca_bundle(require_ca=True)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            storage._build_s3_client(
                endpoint="https://objectstorage.gdc.goog",
                region="us-virginia1-a",
            )
        with self.assertRaisesRegex(ValueError, "GDC Root CA bundle is required"):
            self._load_storage({})._resolve_ca_bundle(require_ca=True)

    def test_resolve_ca_bundle_fails_fast_on_permission_error_when_s3_enabled(self):
        with patch.object(
            Path, "is_file", side_effect=PermissionError(13, "Permission denied")
        ):
            storage = self._load_storage(
                {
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
        storage = self._load_storage({})
        self.assertEqual(storage._sanitize_segment("brief.pdf"), "brief.pdf")
        for bad_seg in ("", ".", "..", "%2e%2e", "%252e%252e", "a%2fb", "file\x00.txt"):
            with self.subTest(seg=bad_seg):
                with self.assertRaises(HTTPException) as ctx:
                    storage._sanitize_segment(bad_seg)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_parse_object_uri_validation(self):
        storage = self._load_storage({"INPUT_BUCKET": "s3://p10-bucket/extra/subpath"})
        self.assertEqual(
            storage._parse_object_uri("s3://p10-bucket/shared/brief.pdf"),
            ("p10-bucket", "shared/brief.pdf"),
        )

        for bad_uri in (
            "https://p10-bucket/a.pdf",
            "s3:///shared/a.pdf",
            "s3://p10-bucket/",
            "s3://p10-bucket/   ",
            "s3://p10-bucket/users/../etc/passwd",
            "s3://p10-bucket/users/%2e%2e/secret.txt",
            "s3://p10-bucket/users/%252e%252e/secret.txt",
            "s3://p10-bucket/users\\secret.txt",
            "s3://p10-bucket/users/%5csecret.txt",
            "s3://wrong-bucket/shared/brief.pdf",
            "s3://gs://p10-bucket/a.txt",
        ):
            with self.subTest(uri=bad_uri):
                with self.assertRaises(ValueError):
                    storage._parse_object_uri(bad_uri)

    def test_storage_crud_bounded_upload_error_mapping_and_body_close(self):
        storage = self._load_storage(
            {
                "S3_ENDPOINT": "https://objectstorage.gdc.goog",
                "S3_REGION": "us-virginia1-a",
                "INPUT_BUCKET": "p10-bucket",
                "MAX_UPLOAD_BYTES": "10",
            }
        )
        fake_s3 = MagicMock()
        storage.s3_client = fake_s3

        # Upload size cap -> 413
        too_big = UploadFile(filename="large.pdf", file=io.BytesIO(b"01234567890"))
        with self.assertRaises(HTTPException) as ctx_413:
            asyncio.run(storage.upload_file_to_gcs(too_big, "u1", False))
        self.assertEqual(ctx_413.exception.status_code, 413)

        # Normal upload -> s3:// URI
        ok_file = UploadFile(
            filename="brief.txt",
            file=io.BytesIO(b"gdc-doc"),
            headers={"content-type": "text/plain"},
        )
        uri = asyncio.run(storage.upload_file_to_gcs(ok_file, "u1", False))
        self.assertEqual(uri, "s3://p10-bucket/users/u1/brief.txt")
        fake_s3.put_object.assert_called_once_with(
            Bucket="p10-bucket",
            Key="users/u1/brief.txt",
            Body=b"gdc-doc",
            ContentType="text/plain",
        )

        # put_object NoCredentialsError -> 503
        fake_s3.put_object.side_effect = NoCredentialsError()
        retry_file = UploadFile(filename="brief.txt", file=io.BytesIO(b"gdc-doc"))
        with self.assertRaises(HTTPException) as ctx_503:
            asyncio.run(storage.upload_file_to_gcs(retry_file, "u1", False))
        self.assertEqual(ctx_503.exception.status_code, 503)

        # delete_object ClientError -> 502
        fake_s3.delete_object.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "DeleteObject"
        )
        with self.assertRaises(HTTPException) as ctx_502:
            asyncio.run(storage.delete_file_from_gcs(uri))
        self.assertEqual(ctx_502.exception.status_code, 502)

        # get_object closes Body in finally
        body_mock = MagicMock()
        body_mock.read.return_value = b"payload"
        fake_s3.get_object.return_value = {"Body": body_mock}
        self.assertEqual(storage.get_blob_content(uri), b"payload")
        body_mock.close.assert_called_once()

        # get_object Body.read() BotoCoreError -> 502 and Body is still closed
        failing_body = MagicMock()
        failing_body.read.side_effect = BotoCoreError()
        fake_s3.get_object.return_value = {"Body": failing_body}
        with self.assertRaises(HTTPException) as read_502:
            storage.get_blob_content(uri)
        self.assertEqual(read_502.exception.status_code, 502)
        failing_body.close.assert_called_once()

        # get_object BotoCoreError -> 502
        fake_s3.get_object.side_effect = BotoCoreError()
        with self.assertRaises(HTTPException) as get_502:
            storage.get_blob_content(uri)
        self.assertEqual(get_502.exception.status_code, 502)

    def test_chat_gdc_mode_uses_prediction_service_client_without_vertexai_init(self):
        ca_file = self.tmp_path / "ca.crt"
        ca_file.write_bytes(b"FAKE-CA-PEM")

        self._reset_env(
            {
                "PROJECT_ID": "sovereign-proj",
                "VERTEX_LOCATION": "us-virginia1-a",
                "GEMINI_ENDPOINT": "https://vertexai-endpoint.org-1.gdc.local",
                "GEMINI_API_TOKEN": "test-identity-token",
                "AWS_CA_BUNDLE": str(ca_file),
            }
        )

        fake_db = SimpleNamespace(fetch_one=AsyncMock(return_value=None))
        fake_storage = SimpleNamespace(get_blob_content=MagicMock(return_value=b"doc-body"))
        fake_models = SimpleNamespace(Message=SimpleNamespace)
        fake_vertexai = MagicMock()
        fake_vertexai.init.side_effect = AssertionError(
            "vertexai.init() must NOT be called when GEMINI_ENDPOINT is configured!"
        )

        fake_grpc = MagicMock()
        fake_client = MagicMock()
        fake_client.generate_content.return_value = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[SimpleNamespace(text="GDC Gemini answer")]
                    )
                )
            ]
        )
        fake_pred_svc = MagicMock()
        fake_pred_svc.PredictionServiceClient.return_value = fake_client

        class _FakeProto:
            def __init__(self, **kwargs):
                for k, v in kwargs.items():
                    setattr(self, k, v)

        fake_content_types = SimpleNamespace(
            Content=_FakeProto, Part=_FakeProto, Blob=_FakeProto
        )
        fake_pred_types = SimpleNamespace(GenerateContentRequest=_FakeProto)

        fake_aiplatform_v1 = types.ModuleType("google.cloud.aiplatform_v1")
        fake_services = types.ModuleType("google.cloud.aiplatform_v1.services")
        fake_services.prediction_service = fake_pred_svc  # type: ignore[attr-defined]
        fake_types = types.ModuleType("google.cloud.aiplatform_v1.types")
        fake_types.content = fake_content_types  # type: ignore[attr-defined]
        fake_types.prediction_service = fake_pred_types  # type: ignore[attr-defined]

        fake_channel = MagicMock()
        fake_grpc.secure_channel.return_value = fake_channel
        sys.modules.pop("chat", None)
        with patch.dict(
            sys.modules,
            {
                "database": SimpleNamespace(db=fake_db),
                "storage": fake_storage,
                "models": fake_models,
                "vertexai": fake_vertexai,
                "grpc": fake_grpc,
                "google.cloud.aiplatform_v1": fake_aiplatform_v1,
                "google.cloud.aiplatform_v1.services": fake_services,
                "google.cloud.aiplatform_v1.types": fake_types,
            },
        ):
            chat = importlib.import_module("chat")
            self.assertEqual(chat.VERTEX_LOCATION, "us-virginia1-a")
            reply = asyncio.run(
                chat.generate_chat_response(
                    message="Summarise status",
                    history=[],
                    file_ids=[],
                    model_name="gemini-2.5-flash",
                    only_use_sources=False,
                )
            )
            chat.close_gdc_prediction_client()

        self.assertEqual(reply, "GDC Gemini answer")
        fake_vertexai.init.assert_not_called()
        fake_grpc.ssl_channel_credentials.assert_called_once_with(
            root_certificates=b"FAKE-CA-PEM"
        )
        fake_grpc.secure_channel.assert_called_once()
        chan_kwargs = fake_grpc.secure_channel.call_args.kwargs
        self.assertEqual(chan_kwargs["target"], "vertexai-endpoint.org-1.gdc.local:443")
        self.assertEqual(
            chan_kwargs["options"],
            (
                ("grpc.ssl_target_name_override", "vertexai-endpoint.org-1.gdc.local"),
                ("grpc.max_send_message_length", -1),
                ("grpc.max_receive_message_length", -1),
            ),
        )
        fake_channel.close.assert_called_once()
        gen_call = fake_client.generate_content.call_args.kwargs
        self.assertEqual(
            gen_call["request"].model,
            "projects/sovereign-proj/locations/us-virginia1-a/endpoints/gemini-2.5-flash",
        )
        self.assertEqual(
            gen_call["metadata"], [("authorization", "Bearer test-identity-token")]
        )
        self.assertEqual(gen_call["timeout"], 120.0)

    def test_chat_has_no_zone1_default_and_decouples_from_s3_region(self):
        self._reset_env({"S3_REGION": "us-virginia1-a"})

        sys.modules.pop("chat", None)
        with patch.dict(
            sys.modules,
            {
                "database": SimpleNamespace(db=SimpleNamespace(fetch_one=AsyncMock())),
                "storage": SimpleNamespace(get_blob_content=MagicMock()),
                "models": SimpleNamespace(Message=SimpleNamespace),
            },
        ):
            chat = importlib.import_module("chat")

        self.assertEqual(chat.VERTEX_LOCATION, "")
        with self.assertRaisesRegex(ValueError, "VERTEX_LOCATION"):
            chat._format_gdc_model_resource("proj", chat.VERTEX_LOCATION, "gemini-2.5-flash")
        with self.assertRaisesRegex(ValueError, "VERTEX_LOCATION"):
            chat._ensure_vertexai_initialized()

    def test_chat_resolve_grpc_ca_bundle_handles_permission_error(self):
        self._reset_env(
            {
                "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH": "/restricted/ca.crt",
                "AWS_CA_BUNDLE": "/restricted/aws-ca.crt",
            }
        )
        sys.modules.pop("chat", None)
        with patch.dict(
            sys.modules,
            {
                "database": SimpleNamespace(db=SimpleNamespace(fetch_one=AsyncMock())),
                "storage": SimpleNamespace(get_blob_content=MagicMock()),
                "models": SimpleNamespace(Message=SimpleNamespace),
            },
        ), patch.object(
            Path, "is_file", side_effect=PermissionError(13, "Permission denied")
        ):
            chat = importlib.import_module("chat")
            self.assertIsNone(chat._resolve_grpc_ca_bundle())

    def test_chat_caches_adc_credentials_and_refreshes_only_when_expired(self):
        sa_file = self.tmp_path / "service-account.json"
        sa_file.write_text("{}")
        self._reset_env(
            {
                "PROJECT_ID": "sovereign-proj",
                "VERTEX_LOCATION": "us-virginia1-a",
                "GEMINI_ENDPOINT": "https://vertexai-endpoint.org-1.gdc.local",
                "GOOGLE_APPLICATION_CREDENTIALS": str(sa_file),
            }
        )

        class _FakeCreds:
            def __init__(self):
                self.valid = False
                self.expired = True
                self.token = None
                self.audience = None
                self._ca_cert_path = "/nonexistent/workstation/ca.crt"
                self.refresh_calls = 0
                self.lock_held_during_refresh = None

            def with_gdch_audience(self, audience: str):
                self.audience = audience
                return self

            def refresh(self, request):
                self.lock_held_during_refresh = chat_ref["mod"]._gdc_adc_lock.locked()
                self.refresh_calls += 1
                self.token = f"adc-token-{self.refresh_calls}"
                self.valid = True
                self.expired = False

        chat_ref: dict[str, types.ModuleType] = {}
        fake_creds = _FakeCreds()
        default_mock = MagicMock(return_value=(fake_creds, "sovereign-proj"))

        fake_google = types.ModuleType("google")
        fake_auth = types.ModuleType("google.auth")
        fake_auth.default = default_mock  # type: ignore[attr-defined]
        fake_transport = types.ModuleType("google.auth.transport")
        fake_auth_req = types.ModuleType("google.auth.transport.requests")
        fake_auth_req.Request = MagicMock(side_effect=lambda session=None: session)  # type: ignore[attr-defined]
        fake_transport.requests = fake_auth_req  # type: ignore[attr-defined]
        fake_auth.transport = fake_transport  # type: ignore[attr-defined]
        fake_google.auth = fake_auth  # type: ignore[attr-defined]

        sessions_created = []

        class _FakeSession:
            def __init__(self):
                self.verify = True
                self.trust_env = True
                self.closed = False
                sessions_created.append(self)

            def close(self):
                self.closed = True

        fake_requests = types.ModuleType("requests")
        fake_requests.Session = _FakeSession  # type: ignore[attr-defined]

        sys.modules.pop("chat", None)
        with patch.dict(
            sys.modules,
            {
                "database": SimpleNamespace(db=SimpleNamespace(fetch_one=AsyncMock())),
                "storage": SimpleNamespace(get_blob_content=MagicMock()),
                "models": SimpleNamespace(Message=SimpleNamespace),
                "google": fake_google,
                "google.auth": fake_auth,
                "google.auth.transport": fake_transport,
                "google.auth.transport.requests": fake_auth_req,
                "requests": fake_requests,
            },
        ):
            chat = importlib.import_module("chat")
            chat_ref["mod"] = chat

            # 1st call: acquires ADC, clears stale _ca_cert_path, sets trust_env=False, refreshes outside lock
            meta1 = chat._get_gdc_auth_metadata("https://vertexai-endpoint.org-1.gdc.local")
            self.assertEqual(meta1, [("authorization", "Bearer adc-token-1")])
            self.assertEqual(default_mock.call_count, 1)
            self.assertEqual(fake_creds.audience, "https://vertexai-endpoint.org-1.gdc.local")
            self.assertIsNone(fake_creds._ca_cert_path)
            self.assertFalse(fake_creds.lock_held_during_refresh)
            self.assertEqual(fake_creds.refresh_calls, 1)
            self.assertEqual(len(sessions_created), 1)
            self.assertFalse(sessions_created[0].trust_env)
            self.assertTrue(sessions_created[0].closed)

            # 2nd call while valid and not expired: reuses cached token without refresh
            meta2 = chat._get_gdc_auth_metadata("https://vertexai-endpoint.org-1.gdc.local")
            self.assertEqual(meta2, [("authorization", "Bearer adc-token-1")])
            self.assertEqual(default_mock.call_count, 1)
            self.assertEqual(fake_creds.refresh_calls, 1)
            self.assertEqual(len(sessions_created), 1)

            # 3rd call once expired: refreshes cached credential without re-loading ADC
            fake_creds.expired = True
            meta3 = chat._get_gdc_auth_metadata("https://vertexai-endpoint.org-1.gdc.local")
            self.assertEqual(meta3, [("authorization", "Bearer adc-token-2")])
            self.assertEqual(default_mock.call_count, 1)
            self.assertEqual(fake_creds.refresh_calls, 2)
            self.assertEqual(len(sessions_created), 2)
            self.assertTrue(sessions_created[1].closed)

    def test_chat_gdc_auth_fails_closed_without_unauthenticated_rpc(self):
        self._reset_env(
            {
                "PROJECT_ID": "sovereign-proj",
                "VERTEX_LOCATION": "us-virginia1-a",
                "GEMINI_ENDPOINT": "https://vertexai-endpoint.org-1.gdc.local",
            }
        )

        class _DefaultCredentialsError(Exception):
            pass

        fake_google = types.ModuleType("google")
        fake_auth = types.ModuleType("google.auth")
        fake_auth.default = MagicMock(  # type: ignore[attr-defined]
            side_effect=_DefaultCredentialsError("Could not automatically determine credentials")
        )
        fake_transport = types.ModuleType("google.auth.transport")
        fake_auth_req = types.ModuleType("google.auth.transport.requests")
        fake_auth_req.Request = MagicMock()  # type: ignore[attr-defined]
        fake_transport.requests = fake_auth_req  # type: ignore[attr-defined]
        fake_auth.transport = fake_transport  # type: ignore[attr-defined]
        fake_google.auth = fake_auth  # type: ignore[attr-defined]

        fake_requests = types.ModuleType("requests")
        fake_requests.Session = MagicMock()  # type: ignore[attr-defined]

        fake_client = MagicMock()

        class _FakeProto:
            def __init__(self, **kwargs):
                for k, v in kwargs.items():
                    setattr(self, k, v)

        fake_content_types = SimpleNamespace(
            Content=_FakeProto, Part=_FakeProto, Blob=_FakeProto
        )
        fake_pred_types = SimpleNamespace(GenerateContentRequest=_FakeProto)
        fake_aiplatform_v1 = types.ModuleType("google.cloud.aiplatform_v1")
        fake_types = types.ModuleType("google.cloud.aiplatform_v1.types")
        fake_types.content = fake_content_types  # type: ignore[attr-defined]
        fake_types.prediction_service = fake_pred_types  # type: ignore[attr-defined]
        fake_aiplatform_v1.types = fake_types  # type: ignore[attr-defined]
        fake_cloud = types.ModuleType("google.cloud")
        fake_cloud.aiplatform_v1 = fake_aiplatform_v1  # type: ignore[attr-defined]
        fake_google.cloud = fake_cloud  # type: ignore[attr-defined]

        sys.modules.pop("chat", None)
        with patch.dict(
            sys.modules,
            {
                "database": SimpleNamespace(db=SimpleNamespace(fetch_one=AsyncMock())),
                "storage": SimpleNamespace(get_blob_content=MagicMock()),
                "models": SimpleNamespace(Message=SimpleNamespace),
                "google": fake_google,
                "google.auth": fake_auth,
                "google.auth.transport": fake_transport,
                "google.auth.transport.requests": fake_auth_req,
                "requests": fake_requests,
                "google.cloud": fake_cloud,
                "google.cloud.aiplatform_v1": fake_aiplatform_v1,
                "google.cloud.aiplatform_v1.types": fake_types,
            },
        ):
            chat = importlib.import_module("chat")
            chat._gdc_prediction_client = fake_client

            with self.assertRaisesRegex(RuntimeError, "GDC-ag Gemini authentication failed"):
                chat._generate_via_gdc_grpc(
                    system_instruction="sys",
                    loaded_files=[],
                    history=[],
                    message="hello",
                    model_name="gemini-2.5-flash",
                )

            fake_client.generate_content.assert_not_called()

            # Empty token after ADC refresh also fails closed and clears cache
            empty_creds = SimpleNamespace(
                valid=False,
                expired=True,
                token="",
                refresh=MagicMock(),
            )
            fake_auth.default = MagicMock(return_value=(empty_creds, "sovereign-proj"))  # type: ignore[attr-defined]
            with self.assertRaisesRegex(RuntimeError, "empty token"):
                chat._get_gdc_auth_metadata("https://vertexai-endpoint.org-1.gdc.local")
            self.assertIsNone(chat._gdc_adc_creds)

    def test_chat_validates_model_name_and_skips_thought_parts(self):
        self._reset_env(
            {
                "PROJECT_ID": "sovereign-proj",
                "VERTEX_LOCATION": "us-virginia1-a",
            }
        )
        sys.modules.pop("chat", None)
        with patch.dict(
            sys.modules,
            {
                "database": SimpleNamespace(db=SimpleNamespace(fetch_one=AsyncMock())),
                "storage": SimpleNamespace(get_blob_content=MagicMock()),
                "models": SimpleNamespace(Message=SimpleNamespace),
            },
        ):
            chat = importlib.import_module("chat")

        self.assertEqual(
            chat._format_gdc_model_resource(
                "sovereign-proj", "us-virginia1-a", "gemini-2.5-flash"
            ),
            "projects/sovereign-proj/locations/us-virginia1-a/endpoints/gemini-2.5-flash",
        )
        valid_full = (
            "projects/sovereign-proj/locations/us-virginia1-a/endpoints/gemini-2.5-pro"
        )
        self.assertEqual(
            chat._format_gdc_model_resource(
                "sovereign-proj", "us-virginia1-a", valid_full
            ),
            valid_full,
        )

        for bad_model in (
            "projects/other-proj/locations/us-virginia1-a/endpoints/gemini-2.5-flash",
            "projects/sovereign-proj/locations/other-zone/endpoints/gemini-2.5-flash",
            "projects/sovereign-proj/locations/us-virginia1-a/endpoints/a/b",
            "../evil",
            "gemini/flash",
            "gemini?foo=bar",
            "-leading-dash",
        ):
            with self.subTest(model=bad_model):
                with self.assertRaises(ValueError):
                    chat._format_gdc_model_resource(
                        "sovereign-proj", "us-virginia1-a", bad_model
                    )

        response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            SimpleNamespace(text="internal reasoning", thought=True),
                            SimpleNamespace(text="Final answer", thought=False),
                            SimpleNamespace(text="."),
                        ]
                    )
                )
            ]
        )
        self.assertEqual(chat._extract_grpc_response_text(response), "Final answer.")


if __name__ == "__main__":
    unittest.main()
