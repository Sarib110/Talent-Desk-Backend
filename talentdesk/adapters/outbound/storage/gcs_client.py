from __future__ import annotations

import os
import uuid as _uuid
from datetime import timedelta
from typing import Iterator, Optional

from talentdesk.adapters.outbound.providers import storage_provider
from talentdesk.adapters.outbound.storage.gcs import get_gcp_s3_client, is_local_storage_forced
from talentdesk.cloud import is_azure


def build_storage_key(filename: str, subdir: str = "", prefix: str = "") -> str:
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in (filename or "file"))
    parts = [p.strip("/") for p in (prefix, subdir) if p and p.strip("/")]
    parts.append(f"{_uuid.uuid4().hex}_{safe}")
    return "/".join(parts)


def resolve_storage_bucket(*agent_env_names: str) -> Optional[str]:
    def _first(*names: str) -> Optional[str]:
        for name in names:
            val = (os.getenv(name) or "").strip()
            if val:
                return val
        return None

    if is_azure():
        return _first("AZURE_STORAGE_CONTAINER", *agent_env_names)
    return _first(*agent_env_names, "GCP_BUCKET_NAME", "GCS_BUCKET", "GCP_STORAGE_BUCKET")


def _default_bucket() -> Optional[str]:
    return resolve_storage_bucket()


def storage_uri(bucket_name: str, blob_key: str) -> str:
    scheme = "az" if is_azure() else "gs"
    return f"{scheme}://{bucket_name}/{blob_key}"


def blob_key_from_uri(uri: str, bucket_name: str) -> Optional[str]:
    path = (uri or "").strip()
    if not path or not bucket_name:
        return None
    for scheme in ("gs", "az"):
        prefix = f"{scheme}://{bucket_name}/"
        if path.startswith(prefix):
            return path[len(prefix) :]
    return None


def uri_matches_bucket(uri: str, bucket_name: str) -> bool:
    return blob_key_from_uri(uri, bucket_name) is not None


def generate_signed_url(
    storage_key: str,
    content_type: Optional[str] = None,
    expires_in_seconds: int = 3600,
    method: str = "PUT",
    bucket_name: Optional[str] = None,
) -> Optional[str]:
    name = bucket_name or _default_bucket()
    if not name:
        return None
    return storage_provider().signed_url(
        name,
        storage_key,
        method=method,
        content_type=content_type,
        expires_in_seconds=expires_in_seconds,
    )


def list_blobs(bucket_name: str, prefix: str = "") -> list[dict]:
    return storage_provider().list_blobs(bucket_name, prefix)


def object_exists(bucket_name: str, blob_key: str) -> bool:
    return storage_provider().object_exists(bucket_name, blob_key)


def get_gcp_storage_client():
    return storage_provider().get_client()


def gcp_upload_file_bytes(
    bucket_name: str,
    blob_key: str,
    data: bytes,
    content_type: Optional[str] = None,
) -> Optional[str]:
    return storage_provider().upload_bytes(bucket_name, blob_key, data, content_type)


upload_file_bytes = gcp_upload_file_bytes


def download_file_bytes(gcs_uri: str) -> Optional[bytes]:
    return storage_provider().download_bytes(gcs_uri)


def stream_download_from_gcs(gcs_uri: str) -> Optional[Iterator[bytes]]:
    return storage_provider().stream_download(gcs_uri)


__all__ = [
    "build_storage_key",
    "download_file_bytes",
    "generate_signed_url",
    "get_gcp_s3_client",
    "get_gcp_storage_client",
    "gcp_upload_file_bytes",
    "is_local_storage_forced",
    "list_blobs",
    "object_exists",
    "resolve_storage_bucket",
    "blob_key_from_uri",
    "uri_matches_bucket",
    "storage_uri",
    "stream_download_from_gcs",
    "upload_file_bytes",
    "timedelta",
]
