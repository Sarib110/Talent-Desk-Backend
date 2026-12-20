from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from talentdesk.adapters.outbound.providers import storage_provider
from talentdesk.adapters.outbound.storage.gcs_client import blob_key_from_uri, is_local_storage_forced, storage_uri
from talentdesk.cloud import is_azure

logger = logging.getLogger("talentdesk.adapters.outbound.storage.files")

LOCAL_UPLOAD_DIR = os.getenv("LOCAL_UPLOAD_DIR", "uploads")
SIGNED_UPLOAD_SECONDS = int(os.getenv("SIGNED_UPLOAD_SECONDS", "3600"))


def get_default_bucket() -> str:
    if is_azure():
        return os.getenv("AZURE_STORAGE_CONTAINER", "diyar-agents")
    return os.getenv("GCP_BUCKET_NAME") or os.getenv("GCS_BUCKET") or "diyar-agents"


def signed_put_url(
    blob_key: str, content_type: str, expires_in_seconds: int = SIGNED_UPLOAD_SECONDS
) -> Optional[tuple[str, str]]:
    if is_local_storage_forced():
        return None
    bucket = get_default_bucket()
    try:
        url = storage_provider().signed_url(
            bucket,
            blob_key,
            method="PUT",
            content_type=content_type,
            expires_in_seconds=expires_in_seconds,
        )
        return (url, storage_uri(bucket, blob_key)) if url else None
    except Exception as exc:
        logger.warning(f"Could not generate signed PUT URL: {exc}")
        return None


def upload_bytes(
    data: bytes,
    destination_path: str,
    content_type: str = "application/pdf",
) -> str:
    if is_local_storage_forced():
        target = Path(LOCAL_UPLOAD_DIR) / "cv_recruitment" / destination_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return str(target)

    bucket = get_default_bucket()
    try:
        key = f"cv_recruitment/{destination_path}"
        uri = storage_provider().upload_bytes(bucket, key, data, content_type=content_type)
        return uri or storage_uri(bucket, key)
    except Exception as exc:
        logger.warning(f"Cloud upload failed, falling back to local: {exc}")
        target = Path(LOCAL_UPLOAD_DIR) / "cv_recruitment" / destination_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return str(target)


def _delete_key(bucket: str, key: str) -> None:
    client = storage_provider().get_client()
    if client is None:
        return
    if is_azure():
        blob = client.get_container_client(bucket).get_blob_client(key)
        if blob.exists():
            blob.delete_blob()
    else:
        blob = client.bucket(bucket).blob(key)
        if blob.exists():
            blob.delete()


def delete_uri(uri_or_path: Optional[str]) -> None:
    if not uri_or_path:
        return
    try:
        p = Path(uri_or_path)
        if p.is_file():
            if p.resolve().is_relative_to((Path(LOCAL_UPLOAD_DIR) / "cv_recruitment").resolve()):
                p.unlink()
            return
        bucket = get_default_bucket()
        key = blob_key_from_uri(uri_or_path, bucket)
        if key:
            _delete_key(bucket, key)
    except Exception as exc:
        logger.warning(f"Could not delete {uri_or_path}: {exc}")


def delete_prefix(destination_prefix: str) -> None:
    prefix = destination_prefix.strip("/") + "/"
    if not prefix.strip("/"):
        raise ValueError("Refusing to delete an empty storage prefix")
    if not is_local_storage_forced():
        bucket = get_default_bucket()
        try:
            for blob in storage_provider().list_blobs(bucket, f"cv_recruitment/{prefix}"):
                _delete_key(bucket, blob["name"])
        except Exception as exc:
            logger.warning(f"Could not delete cloud prefix {prefix}: {exc}")
    local_dir = Path(LOCAL_UPLOAD_DIR) / "cv_recruitment" / prefix
    if local_dir.is_dir():
        shutil.rmtree(local_dir, ignore_errors=True)


def download_bytes(uri_or_path: str) -> Optional[bytes]:
    if not uri_or_path:
        return None
    p = Path(uri_or_path)
    if p.is_file():
        return p.read_bytes()

    try:
        return storage_provider().download_bytes(uri_or_path)
    except Exception as exc:
        logger.warning(f"Could not download {uri_or_path}: {exc}")
        return None
