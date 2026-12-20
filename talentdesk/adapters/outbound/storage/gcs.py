from __future__ import annotations

import logging
import os
from datetime import timedelta
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

try:
    from google.cloud import storage
except Exception:
    storage = None

_s3_client = None
_gcs_client = None


def _local_path_for_key(blob_key: str) -> str:
    return os.path.join("uploads", blob_key)


def _write_local(blob_key: str, data: bytes) -> str:
    local_path = _local_path_for_key(blob_key)
    os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
    with open(local_path, "wb") as f:
        f.write(data)
    logger.debug("Stored %d bytes at %s", len(data), local_path)
    return local_path


def _read_local(blob_key: str) -> Optional[bytes]:
    local_path = _local_path_for_key(blob_key)
    if not os.path.exists(local_path):
        return None
    try:
        with open(local_path, "rb") as f:
            return f.read()
    except Exception as e:
        logger.error("Failed to read local storage %s: %s", local_path, e)
        return None


def _adc_storage_client():
    from talentdesk.adapters.outbound.gcp_auth import get_credentials

    creds, proj = get_credentials()
    return storage.Client(credentials=creds, project=proj)


def _get_bucket_name() -> Optional[str]:
    return (
        os.getenv("GCP_BUCKET_NAME")
        or os.getenv("GCS_BUCKET")
        or os.getenv("STORAGE_BUCKET")
        or os.getenv("SUPPLIER_EVALUATION_GCS_BUCKET")
    )


def is_local_storage_forced() -> bool:
    flag = (os.getenv("FORCE_LOCAL_STORAGE") or os.getenv("USE_LOCAL_STORAGE") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def get_gcp_s3_client():
    global _s3_client
    if _s3_client is not None:
        return _s3_client
    access_key = os.getenv("GCP_S3_ACCESS_KEY")
    secret_key = os.getenv("GCP_S3_SECRET_KEY")
    if not access_key or not secret_key:
        return None
    try:
        import boto3
        from botocore.config import Config

        endpoint = os.getenv("GCP_S3_ENDPOINT", "https://storage.googleapis.com")
        _s3_client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=Config(signature_version="s3v4"),
            region_name="auto",
        )
        return _s3_client
    except Exception as e:
        print(f"Failed to initialize GCP S3 client: {e}")
        return None


class GCPStorageProvider:
    def get_client(self) -> Any:
        global _gcs_client
        if _gcs_client is not None:
            return _gcs_client
        if storage is None:
            return None
        if not _get_bucket_name():
            return None
        try:
            from talentdesk.adapters.outbound.gcp_auth import get_credentials

            credentials, project = get_credentials()
            _gcs_client = storage.Client(credentials=credentials, project=project)
            return _gcs_client
        except Exception as e:
            print(f"Failed to initialize GCP Storage Client: {e}")
            return None

    def upload_bytes(
        self,
        bucket_name: str,
        blob_key: str,
        data: bytes,
        content_type: Optional[str] = None,
    ) -> Optional[str]:
        gcs_uri = f"gs://{bucket_name}/{blob_key}"
        if is_local_storage_forced():
            try:
                _write_local(blob_key, data)
                return gcs_uri
            except Exception as e:
                logger.error("Local upload failed for %s: %s", gcs_uri, e)
                return None

        if storage is not None:
            try:
                client = self.get_client() or _adc_storage_client()
                bucket = client.bucket(bucket_name)
                blob = bucket.blob(blob_key)
                blob.upload_from_string(
                    data,
                    content_type=content_type or "application/octet-stream",
                )
                return gcs_uri
            except Exception as e:
                logger.warning("GCS upload failed for %s: %s", gcs_uri, e)

        try:
            _write_local(blob_key, data)
            return gcs_uri
        except Exception as e:
            logger.error("Local upload fallback failed for %s: %s", gcs_uri, e)
            return None

    def download_bytes(self, uri: str) -> Optional[bytes]:
        if uri.startswith("az://"):
            logger.warning("GCP storage cannot download Azure URI: %s", uri)
            return None

        if not uri.startswith("gs://"):
            if os.path.exists(uri):
                try:
                    with open(uri, "rb") as f:
                        return f.read()
                except Exception as e:
                    logger.error("Failed to read local file %s: %s", uri, e)
            return None

        parts = uri[5:].split("/", 1)
        if len(parts) != 2:
            return None
        bucket_name, key = parts[0], parts[1]

        if is_local_storage_forced():
            return _read_local(key)

        if storage is not None:
            try:
                client = self.get_client() or _adc_storage_client()
                bucket = client.bucket(bucket_name)
                blob = bucket.blob(key)
                return blob.download_as_bytes()
            except Exception as e:
                logger.warning("GCS download failed for %s: %s", uri, e)

        return _read_local(key)

    def stream_download(self, uri: str) -> Optional[Iterator[bytes]]:
        if not uri.startswith("gs://"):
            if os.path.exists(uri):

                def _chunks_local_direct():
                    try:
                        with open(uri, "rb") as f:
                            while True:
                                chunk = f.read(256 * 1024)
                                if not chunk:
                                    break
                                yield chunk
                    except Exception as e:
                        logger.error("Local direct streaming failed %s: %s", uri, e)

                return _chunks_local_direct()
            return None

        parts = uri[5:].split("/", 1)
        if len(parts) != 2:
            return None
        bucket_name, key = parts[0], parts[1]

        if is_local_storage_forced():
            local_data = _read_local(key)
            if local_data is None:
                return None

            def _chunks_local():
                chunk_size = 256 * 1024
                for i in range(0, len(local_data), chunk_size):
                    yield local_data[i : i + chunk_size]

            return _chunks_local()

        s3_client = get_gcp_s3_client()
        if s3_client and bucket_name:
            try:
                response = s3_client.get_object(Bucket=bucket_name, Key=key)
                return response["Body"].iter_chunks()
            except Exception as e:
                logger.warning("[gcp_storage] S3 stream failed: %s", e)

        if storage is not None:
            try:
                client = self.get_client() or _adc_storage_client()
                bucket = client.bucket(bucket_name)
                blob = bucket.blob(key)
                f = blob.open("rb")

                def _chunks():
                    try:
                        while True:
                            chunk = f.read(256 * 1024)
                            if not chunk:
                                break
                            yield chunk
                    finally:
                        f.close()

                return _chunks()
            except Exception as e:
                logger.warning("[gcp_storage] GCS stream failed: %s", e)

        local_data = _read_local(key)
        if local_data is not None:

            def _chunks_fallback():
                chunk_size = 256 * 1024
                for i in range(0, len(local_data), chunk_size):
                    yield local_data[i : i + chunk_size]

            return _chunks_fallback()

        return None

    def signed_url(
        self,
        bucket_name: str,
        blob_key: str,
        *,
        method: str = "GET",
        content_type: Optional[str] = None,
        expiration: timedelta | None = None,
        expires_in_seconds: int = 3600,
    ) -> Optional[str]:
        if is_local_storage_forced() or not bucket_name:
            return None
        client = self.get_client()
        if client is None:
            return None
        from talentdesk.adapters.outbound.storage.signed_urls import generate_v4_signed_url

        blob = client.bucket(bucket_name).blob(blob_key)
        exp = expiration or timedelta(seconds=expires_in_seconds)
        return generate_v4_signed_url(
            blob,
            method=method,
            content_type=content_type,
            expiration=exp,
        )

    def list_blobs(self, bucket_name: str, prefix: str = "") -> list[dict]:
        if not bucket_name:
            return []
        if is_local_storage_forced():
            return _list_local(prefix)
        client = self.get_client()
        if client is None:
            return _list_local(prefix)
        try:
            out: list[dict] = []
            for blob in client.bucket(bucket_name).list_blobs(prefix=prefix or None):
                name = getattr(blob, "name", None) or ""
                if not name or name.endswith("/"):
                    continue
                out.append(
                    {
                        "name": name,
                        "size": int(getattr(blob, "size", 0) or 0),
                        "content_type": getattr(blob, "content_type", None) or "",
                    }
                )
            return out
        except Exception as e:
            logger.warning("GCS list_blobs failed bucket=%s prefix=%s: %s", bucket_name, prefix, e)
            return _list_local(prefix)

    def object_exists(self, bucket_name: str, blob_key: str) -> bool:
        if not bucket_name or not blob_key:
            return False
        if is_local_storage_forced():
            return os.path.exists(_local_path_for_key(blob_key))
        client = self.get_client()
        if client is None:
            return os.path.exists(_local_path_for_key(blob_key))
        try:
            return bool(client.bucket(bucket_name).blob(blob_key).exists())
        except Exception as e:
            logger.warning("GCS object_exists failed %s/%s: %s", bucket_name, blob_key, e)
            return os.path.exists(_local_path_for_key(blob_key))


def _list_local(prefix: str = "") -> list[dict]:
    root = "uploads"
    if not os.path.isdir(root):
        return []
    out: list[dict] = []
    prefix = prefix or ""
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if prefix and not rel.startswith(prefix):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            out.append({"name": rel, "size": int(size), "content_type": ""})
    return out
