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

"""Gemini chat inference module.

- GDC air-gapped mode (when `GEMINI_ENDPOINT` is configured): calls the documented
  `google.cloud.aiplatform_v1.services.prediction_service.PredictionServiceClient` over gRPC
  with custom GDC Root CA trust and Bearer identity-token metadata, avoiding `vertexai.init()`
  public GCP region allowlist checks.
  Ref: https://docs.cloud.google.com/distributed-cloud/hosted/docs/latest/gdcag/gemini/format-api-requests
- GCP Stepping-Stone mode (when `GEMINI_ENDPOINT` is empty): lazily initializes `vertexai`
  using the decoupled `VERTEX_LOCATION` (or `REGION`) setting (no hardcoded `"zone1"` default).
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
from pathlib import Path
from typing import Any, List, Tuple

from database import db
from models import Message
from storage import get_blob_content

PROJECT_ID = os.getenv("PROJECT_ID", "test-project").strip()
# Decoupled from S3_REGION with no hardcoded "zone1" default.
# On GDC-ag set VERTEX_LOCATION (or GDC_ZONE / REGION) to your zone (e.g. "us-virginia1-a");
# on GCP Stepping-Stone set VERTEX_LOCATION to a GCP region (e.g. "us-central1").
VERTEX_LOCATION = (
    os.getenv("VERTEX_LOCATION")
    or os.getenv("GDC_ZONE")
    or os.getenv("REGION")
    or ""
).strip()
GEMINI_ENDPOINT = os.getenv("GEMINI_ENDPOINT", "").strip()
GEMINI_API_TOKEN = os.getenv("GEMINI_API_TOKEN", "").strip()
GEMINI_AUTH_AUDIENCE = os.getenv("GEMINI_AUTH_AUDIENCE", "").strip()
GEMINI_GRPC_TIMEOUT_SECONDS = float(os.getenv("GEMINI_GRPC_TIMEOUT_SECONDS", "120.0"))

_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")

_gdc_client_lock = threading.Lock()
_gdc_prediction_client: Any = None
_gdc_prediction_channel: Any = None
_vertexai_initialized: bool = False
_gdc_adc_lock = threading.Lock()
_gdc_adc_creds: Any = None
_gdc_adc_cache_key: tuple[str, str] | None = None


def _resolve_grpc_ca_bundle() -> str | None:
    """Return a validated CA bundle path for gRPC/HTTPS TLS if mounted, else None (system roots)."""
    for env_key in (
        "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
        "AWS_CA_BUNDLE",
        "REQUESTS_CA_BUNDLE",
    ):
        candidate = (os.getenv(env_key) or "").strip()
        if not candidate:
            continue
        try:
            if Path(candidate).is_file():
                return candidate
        except OSError as exc:
            print(
                f"Warning: Cannot access CA bundle path '{candidate}' ({env_key}): {exc}"
            )
    return None


def _parse_endpoint_host_port(raw_endpoint: str) -> Tuple[str, int]:
    """Normalize a GDC-ag Gemini endpoint string into (host, port)."""
    cleaned = (raw_endpoint or "").strip()
    for prefix in ("https://", "http://"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    cleaned = cleaned.split("/", 1)[0].strip()
    if not cleaned:
        raise ValueError("GEMINI_ENDPOINT is empty")
    if ":" in cleaned:
        host, port_str = cleaned.rsplit(":", 1)
        return host.strip(), int(port_str)
    return cleaned, 443


def _build_gdc_prediction_client(endpoint: str) -> Tuple[Any, Any]:
    """Build a GDC-ag PredictionServiceClient over gRPC with optional GDC Root CA trust."""
    import grpc
    from google.cloud.aiplatform_v1.services import prediction_service

    host, port = _parse_endpoint_host_port(endpoint)
    ca_path = _resolve_grpc_ca_bundle()
    if ca_path:
        root_certs = Path(ca_path).read_bytes()
        creds = grpc.ssl_channel_credentials(root_certificates=root_certs)
    else:
        creds = grpc.ssl_channel_credentials()

    channel = grpc.secure_channel(
        target=f"{host}:{port}",
        credentials=creds,
        options=(
            ("grpc.ssl_target_name_override", host),
            ("grpc.max_send_message_length", -1),
            ("grpc.max_receive_message_length", -1),
        ),
    )
    transport = prediction_service.transports.grpc.PredictionServiceGrpcTransport(
        channel=channel
    )
    return prediction_service.PredictionServiceClient(transport=transport), channel


def _get_gdc_prediction_client() -> Any:
    global _gdc_prediction_client, _gdc_prediction_channel
    if _gdc_prediction_client is not None:
        return _gdc_prediction_client
    with _gdc_client_lock:
        if _gdc_prediction_client is None:
            client, channel = _build_gdc_prediction_client(GEMINI_ENDPOINT)
            _gdc_prediction_client = client
            _gdc_prediction_channel = channel
        return _gdc_prediction_client


def close_gdc_prediction_client() -> None:
    """Close the cached gRPC channel cleanly on application shutdown."""
    global _gdc_prediction_client, _gdc_prediction_channel
    with _gdc_client_lock:
        channel = _gdc_prediction_channel
        _gdc_prediction_client = None
        _gdc_prediction_channel = None
    if channel is not None:
        close_fn = getattr(channel, "close", None)
        if callable(close_fn):
            close_fn()


def _normalize_gdch_ca_cert_path(creds: Any, ca_path: str | None) -> None:
    """Align gdch_credentials._ca_cert_path with in-pod CA path so stale workstation paths do not override verify."""
    if not hasattr(creds, "_ca_cert_path"):
        return
    if ca_path:
        creds._ca_cert_path = ca_path
        return
    existing = getattr(creds, "_ca_cert_path", None)
    if isinstance(existing, str) and existing.strip():
        try:
            if not Path(existing.strip()).is_file():
                creds._ca_cert_path = None
        except OSError:
            creds._ca_cert_path = None


def _get_gdc_auth_metadata(endpoint: str) -> List[Tuple[str, str]]:
    """Resolve cached Bearer authorization metadata for GDC-ag Gemini gRPC calls (fail closed)."""
    global _gdc_adc_creds, _gdc_adc_cache_key

    token = (os.getenv("GEMINI_API_TOKEN") or GEMINI_API_TOKEN or "").strip()
    if token:
        return [("authorization", f"Bearer {token}")]

    host, _ = _parse_endpoint_host_port(endpoint)
    audience = (
        os.getenv("GEMINI_AUTH_AUDIENCE") or GEMINI_AUTH_AUDIENCE or f"https://{host}"
    ).strip()
    creds_file = (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    cache_key = (audience, creds_file)

    with _gdc_adc_lock:
        cached_creds = _gdc_adc_creds if _gdc_adc_cache_key == cache_key else None
        if cached_creds is not None:
            is_valid = bool(getattr(cached_creds, "valid", False))
            is_expired = bool(getattr(cached_creds, "expired", True))
            current_token = (getattr(cached_creds, "token", None) or "").strip()
            if is_valid and not is_expired and current_token:
                return [("authorization", f"Bearer {current_token}")]

    try:
        import google.auth
        from google.auth.transport import requests as google_auth_requests
        import requests as reqs

        creds = cached_creds
        if creds is None:
            creds, _ = google.auth.default()
            if hasattr(creds, "with_gdch_audience"):
                creds = creds.with_gdch_audience(audience)

        ca_path = _resolve_grpc_ca_bundle()
        _normalize_gdch_ca_cert_path(creds, ca_path)

        session = reqs.Session()
        try:
            session.trust_env = False
            session.verify = ca_path or True
            creds.refresh(google_auth_requests.Request(session=session))
        finally:
            session.close()
        current_token = (getattr(creds, "token", None) or "").strip()
    except Exception as exc:
        with _gdc_adc_lock:
            if _gdc_adc_cache_key == cache_key:
                _gdc_adc_creds = None
                _gdc_adc_cache_key = None
        raise RuntimeError(
            f"GDC-ag Gemini authentication failed: {exc}. "
            "Configure GOOGLE_APPLICATION_CREDENTIALS (mounted ProjectServiceAccount key) "
            "or GEMINI_API_TOKEN."
        ) from exc

    if not current_token:
        with _gdc_adc_lock:
            if _gdc_adc_cache_key == cache_key:
                _gdc_adc_creds = None
                _gdc_adc_cache_key = None
        raise RuntimeError(
            "GDC-ag Gemini authentication failed: ADC refresh returned an empty token. "
            "Configure GOOGLE_APPLICATION_CREDENTIALS (mounted ProjectServiceAccount key) "
            "or GEMINI_API_TOKEN."
        )

    with _gdc_adc_lock:
        _gdc_adc_creds = creds
        _gdc_adc_cache_key = cache_key

    return [("authorization", f"Bearer {current_token}")]


def validate_model_name(
    model_name: str,
    *,
    project_id: str | None = None,
    location: str | None = None,
) -> str:
    """Validate user-supplied model ID or scoped resource path against path injection."""
    clean_model = (model_name or "").strip() or os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    if clean_model.startswith("projects/"):
        proj = (project_id if project_id is not None else PROJECT_ID).strip()
        loc = (location if location is not None else VERTEX_LOCATION).strip()
        if not proj or not loc:
            raise ValueError(
                "Full model resource paths require PROJECT_ID and VERTEX_LOCATION to be configured."
            )
        scoped_re = re.compile(
            rf"^projects/{re.escape(proj)}/locations/{re.escape(loc)}"
            r"/(?:endpoints|publishers/google/models)/([a-zA-Z0-9][a-zA-Z0-9._-]{0,127})$"
        )
        if not scoped_re.fullmatch(clean_model):
            raise ValueError(
                f"Invalid model resource path: '{clean_model}' must stay within "
                f"projects/{proj}/locations/{loc}/endpoints/<id>."
            )
        return clean_model
    if not _MODEL_ID_RE.fullmatch(clean_model):
        raise ValueError(
            f"Invalid model identifier '{clean_model}': expected an endpoint ID matching "
            "^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$."
        )
    return clean_model


def _format_gdc_model_resource(
    project_id: str,
    location: str,
    model_name: str,
) -> str:
    """Format and strictly validate the GDC-ag GenerateContentRequest model resource path."""
    clean_loc = (location or "").strip()
    if not clean_loc:
        raise ValueError(
            "VERTEX_LOCATION (or REGION) must be explicitly configured for GDC-ag Gemini inference "
            "(for example, your GDC zone such as 'us-virginia1-a')."
        )
    clean_model = validate_model_name(
        model_name, project_id=project_id, location=clean_loc
    )
    if clean_model.startswith("projects/"):
        return clean_model
    return f"projects/{project_id}/locations/{clean_loc}/endpoints/{clean_model}"


def _extract_grpc_response_text(response: Any) -> str:
    """Extract concatenated non-thought text parts from a GenerateContentResponse."""
    candidates = getattr(response, "candidates", None) or []
    texts: list[str] = []
    for candidate in candidates:
        cand_content = getattr(candidate, "content", None)
        for part in getattr(cand_content, "parts", None) or []:
            if getattr(part, "thought", False):
                continue
            part_text = getattr(part, "text", None)
            if part_text:
                texts.append(part_text)
        if texts:
            break
    return "".join(texts).strip()


def _generate_via_gdc_grpc(
    system_instruction: str,
    loaded_files: List[Tuple[str, str, bytes]],
    history: List[Message],
    message: str,
    model_name: str,
) -> str:
    """Invoke GDC-ag Gemini GenerateContent via aiplatform_v1.PredictionServiceClient."""
    from google.cloud.aiplatform_v1.types import content
    from google.cloud.aiplatform_v1.types import (
        prediction_service as prediction_service_types,
    )

    grpc_parts = []
    for filename, content_type, file_bytes in loaded_files:
        if content_type.startswith("text/"):
            text_content = file_bytes.decode("utf-8", errors="ignore")
            grpc_parts.append(
                content.Part(
                    text=f"--- Document: {filename} ---\n{text_content}\n--- End Document ---\n"
                )
            )
        elif content_type.startswith("image/") or content_type == "application/pdf":
            grpc_parts.append(
                content.Part(
                    inline_data=content.Blob(mime_type=content_type, data=file_bytes)
                )
            )
        else:
            try:
                text_content = file_bytes.decode("utf-8")
                grpc_parts.append(
                    content.Part(
                        text=f"--- Document: {filename} ---\n{text_content}\n--- End Document ---\n"
                    )
                )
            except UnicodeDecodeError:
                print(f"DEBUG: File {filename} is binary and unsupported format.")

    if history:
        history_text = "\nChat History:\n"
        for msg in history[-10:]:
            history_text += f"{msg.role}: {msg.content}\n"
        grpc_parts.append(content.Part(text=history_text))

    grpc_parts.append(content.Part(text=f"User: {message}"))

    model_resource = _format_gdc_model_resource(PROJECT_ID, VERTEX_LOCATION, model_name)
    request = prediction_service_types.GenerateContentRequest(
        model=model_resource,
        system_instruction=content.Content(parts=[content.Part(text=system_instruction)]),
        contents=[content.Content(role="user", parts=grpc_parts)],
    )
    metadata = _get_gdc_auth_metadata(GEMINI_ENDPOINT)
    client = _get_gdc_prediction_client()
    response = client.generate_content(
        request=request,
        metadata=metadata,
        timeout=GEMINI_GRPC_TIMEOUT_SECONDS,
    )
    text = _extract_grpc_response_text(response)
    return text or "No response text was generated by Gemini."


def _ensure_vertexai_initialized() -> None:
    """Lazily initialize vertexai for GCP Stepping-Stone mode (never called when GEMINI_ENDPOINT is set)."""
    global _vertexai_initialized
    if _vertexai_initialized:
        return
    if not VERTEX_LOCATION:
        raise ValueError(
            "VERTEX_LOCATION (or REGION) must be explicitly configured for Vertex AI inference "
            "(for example, 'us-central1' on GCP Stepping-Stone)."
        )
    import vertexai

    vertexai.init(project=PROJECT_ID, location=VERTEX_LOCATION)
    _vertexai_initialized = True


async def _generate_via_vertexai_sdk(
    system_instruction: str,
    loaded_files: List[Tuple[str, str, bytes]],
    history: List[Message],
    message: str,
    model_name: str,
) -> str:
    """Invoke public GCP Vertex AI GenerativeModel (GCP Stepping-Stone mode)."""
    from vertexai.generative_models import GenerativeModel, Part

    _ensure_vertexai_initialized()

    request_parts = []
    for filename, content_type, file_bytes in loaded_files:
        if content_type.startswith("text/"):
            text_content = file_bytes.decode("utf-8", errors="ignore")
            request_parts.append(
                Part.from_text(
                    f"--- Document: {filename} ---\n{text_content}\n--- End Document ---\n"
                )
            )
        elif content_type.startswith("image/") or content_type == "application/pdf":
            request_parts.append(Part.from_data(data=file_bytes, mime_type=content_type))
        else:
            try:
                text_content = file_bytes.decode("utf-8")
                request_parts.append(
                    Part.from_text(
                        f"--- Document: {filename} ---\n{text_content}\n--- End Document ---\n"
                    )
                )
            except UnicodeDecodeError:
                print(f"DEBUG: File {filename} is binary and unsupported format.")

    if history:
        history_text = "\nChat History:\n"
        for msg in history[-10:]:
            history_text += f"{msg.role}: {msg.content}\n"
        request_parts.append(Part.from_text(history_text))

    request_parts.append(Part.from_text(f"User: {message}"))

    model = GenerativeModel(
        model_name=model_name,
        system_instruction=[system_instruction],
    )
    response = await model.generate_content_async(request_parts, stream=False)
    return response.text


async def generate_chat_response(
    message: str,
    history: List[Message],
    file_ids: List[str],
    model_name: str,
    only_use_sources: bool,
) -> str:
    print(f"DEBUG: generate_chat_response called with only_use_sources={only_use_sources}")

    system_instruction = "You are a helpful AI assistant."
    if only_use_sources:
        system_instruction += (
            " You must answer the user's question STRICTLY based on the provided documents and images. "
            "If the answer is not in the provided content, say 'I cannot answer this based on the provided sources.'"
        )

    # 1. Load Files (offloading sync object storage reads to a worker thread)
    loaded_files: List[Tuple[str, str, bytes]] = []
    for file_id in file_ids or []:
        row = await db.fetch_one(
            "SELECT filename, gcs_path, content_type FROM files WHERE id = $1", file_id
        )
        if row:
            filename = row["filename"]
            gcs_path = row["gcs_path"]
            content_type = row["content_type"] or "application/octet-stream"
            try:
                file_bytes = await asyncio.to_thread(get_blob_content, gcs_path)
                loaded_files.append((filename, content_type, file_bytes))
            except Exception as e:
                print(f"Error loading file {filename}: {e}")
                loaded_files.append(
                    (filename, "text/plain", f"[Error loading file {filename}]".encode("utf-8"))
                )

    validated_model = validate_model_name(model_name)

    # 2. Generate using GDC-ag PredictionServiceClient (when GEMINI_ENDPOINT is set)
    #    or GCP Stepping-Stone Vertex AI SDK (when GEMINI_ENDPOINT is unset).
    try:
        if GEMINI_ENDPOINT:
            return await asyncio.to_thread(
                _generate_via_gdc_grpc,
                system_instruction,
                loaded_files,
                history,
                message,
                validated_model,
            )
        return await _generate_via_vertexai_sdk(
            system_instruction,
            loaded_files,
            history,
            message,
            validated_model,
        )
    except Exception as e:
        print(f"Gemini Error: {e}")
        return "I encountered an error processing your request."
