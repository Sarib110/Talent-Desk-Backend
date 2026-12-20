from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlparse

from talentdesk.adapters.outbound.storage.gcs import _read_local, _write_local, is_local_storage_forced

logger = logging.getLogger(__name__)

try:
    from azure.storage.blob import (
        BlobSasPermissions,
        BlobServiceClient,
        ContentSettings,
        generate_blob_sas,
    )
except Exception:  # pragma: no cover
    BlobSasPermissions = None
    BlobServiceClient = None
    ContentSettings = None
    generate_blob_sas = None


def _connection_string() -> str:
    return (os.getenv("AZURE_STORAGE_CONNECTION_STRING") or os.getenv("AZURE_STORAGE_CONN_STR") or "").strip()


def _account_url() -> str:
    return (os.getenv("AZURE_STORAGE_ACCOUNT_URL") or "").strip().rstrip("/")


def _account_name() -> str:
    return (os.getenv("AZURE_STORAGE_ACCOUNT_NAME") or "").strip()


def _account_key() -> str:
    return (os.getenv("AZURE_STORAGE_ACCOUNT_KEY") or "").strip()


def _parse_az_uri(uri: str) -> tuple[str, str] | None:
    if uri.startswith("az://"):
        parts = uri[5:].split("/", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None
        return parts[0], parts[1]
    if "blob.core.windows.net" in uri:
        parsed = urlparse(uri)
        path = unquote(parsed.path.lstrip("/"))
        if "/" not in path:
            return None
        container, key = path.split("/", 1)
        return container, key
    return None


class AzureStorageProvider:
    def get_client(self) -> Any:
        if BlobServiceClient is None:
            return None
        conn = _connection_string()
        if conn:
            return BlobServiceClient.from_connection_string(conn)
        account_url = _account_url()
        account_key = _account_key()
        if account_url and account_key:
            from azure.core.credentials import AzureNamedKeyCredential

            name = _account_name() or account_url.split("//", 1)[-1].split(".", 1)[0]
            return BlobServiceClient(
                account_url=account_url,
                credential=AzureNamedKeyCredential(name, account_key),
            )
        return None

    def _require_client(self) -> Any:
        client = self.get_client()
        if client is None:
            raise RuntimeError(
                "CLOUD_PROVIDER=azure storage requires AZURE_STORAGE_CONNECTION_STRING "
                "(or AZURE_STORAGE_ACCOUNT_URL + AZURE_STORAGE_ACCOUNT_KEY). "
                "Ask DevOps for the Delve Blob Storage connection string."
            )
        return client

    def upload_bytes(
        self,
        bucket_name: str,
        blob_key: str,
        data: bytes,
        content_type: Optional[str] = None,
    ) -> Optional[str]:
        uri = f"az://{bucket_name}/{blob_key}"
        if is_local_storage_forced():
            try:
                _write_local(blob_key, data)
                return uri
            except Exception as e:
                logger.error("Local upload failed for %s: %s", uri, e)
                return None
        try:
            client = self._require_client()
            blob = client.get_blob_client(container=bucket_name, blob=blob_key)
            kwargs: dict[str, Any] = {}
            if content_type and ContentSettings is not None:
                kwargs["content_settings"] = ContentSettings(content_type=content_type)
            blob.upload_blob(data, overwrite=True, **kwargs)
            return uri
        except RuntimeError:
            raise
        except Exception as e:
            logger.warning("Azure Blob upload failed for %s: %s", uri, e)
            try:
                _write_local(blob_key, data)
                return uri
            except Exception as local_exc:
                logger.error("Local upload fallback failed for %s: %s", uri, local_exc)
                return None

    def download_bytes(self, uri: str) -> Optional[bytes]:
        if uri.startswith("gs://"):
            logger.warning("Azure storage cannot download GCS URI: %s", uri)
            return None
        if not uri.startswith("az://") and "blob.core.windows.net" not in uri:
            if os.path.exists(uri):
                try:
                    with open(uri, "rb") as f:
                        return f.read()
                except Exception as e:
                    logger.error("Failed to read local file %s: %s", uri, e)
            return None

        parsed = _parse_az_uri(uri)
        if not parsed:
            return None
        container, key = parsed

        if is_local_storage_forced():
            return _read_local(key)

        try:
            client = self._require_client()
            blob = client.get_blob_client(container=container, blob=key)
            return blob.download_blob().readall()
        except Exception as e:
            logger.warning("Azure Blob download failed for %s: %s", uri, e)
            return _read_local(key)

    def stream_download(self, uri: str) -> Optional[Iterator[bytes]]:
        if not uri.startswith("az://") and "blob.core.windows.net" not in uri:
            if os.path.exists(uri):

                def _chunks_local_direct():
                    with open(uri, "rb") as f:
                        while True:
                            chunk = f.read(256 * 1024)
                            if not chunk:
                                break
                            yield chunk

                return _chunks_local_direct()
            return None

        parsed = _parse_az_uri(uri)
        if not parsed:
            return None
        container, key = parsed

        if is_local_storage_forced():
            data = _read_local(key)
            if data is None:
                return None

            def _chunks_local():
                for i in range(0, len(data), 256 * 1024):
                    yield data[i : i + 256 * 1024]

            return _chunks_local()

        try:
            client = self._require_client()
            blob = client.get_blob_client(container=container, blob=key)
            downloader = blob.download_blob()

            def _chunks():
                for chunk in downloader.chunks():
                    yield chunk

            return _chunks()
        except Exception as e:
            logger.warning("Azure Blob stream failed for %s: %s", uri, e)
            data = _read_local(key)
            if data is None:
                return None

            def _chunks_fallback():
                for i in range(0, len(data), 256 * 1024):
                    yield data[i : i + 256 * 1024]

            return _chunks_fallback()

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
        if is_local_storage_forced():
            return None
        if generate_blob_sas is None or BlobSasPermissions is None:
            raise RuntimeError("azure-storage-blob is not installed. Run: uv add azure-storage-blob")
        account_name = _account_name()
        account_key = _account_key()
        conn = _connection_string()
        if (not account_name or not account_key) and conn:
            parts = dict(p.split("=", 1) for p in conn.split(";") if "=" in p and p.strip())
            account_name = account_name or parts.get("AccountName", "")
            account_key = account_key or parts.get("AccountKey", "")
        if not account_name or not account_key:
            raise RuntimeError(
                "Azure SAS URLs require AZURE_STORAGE_ACCOUNT_NAME + AZURE_STORAGE_ACCOUNT_KEY "
                "or a connection string containing AccountName/AccountKey"
            )

        exp = expiration or timedelta(seconds=expires_in_seconds)
        starts = datetime.now(timezone.utc) - timedelta(minutes=5)
        expires = datetime.now(timezone.utc) + exp
        method_u = (method or "GET").upper()
        perms = BlobSasPermissions(read=True) if method_u == "GET" else BlobSasPermissions(write=True, create=True)
        sas = generate_blob_sas(
            account_name=account_name,
            container_name=bucket_name,
            blob_name=blob_key,
            account_key=account_key,
            permission=perms,
            start=starts,
            expiry=expires,
            content_type=content_type if method_u == "PUT" else None,
        )
        base = _account_url() or f"https://{account_name}.blob.core.windows.net"
        return f"{base}/{bucket_name}/{blob_key}?{sas}"

    def list_blobs(self, bucket_name: str, prefix: str = "") -> list[dict]:
        if not bucket_name:
            return []
        if is_local_storage_forced():
            from talentdesk.adapters.outbound.storage.gcs import _list_local

            return _list_local(prefix)
        try:
            client = self._require_client()
            container = client.get_container_client(bucket_name)
            out: list[dict] = []
            for blob in container.list_blobs(name_starts_with=prefix or None):
                name = getattr(blob, "name", None) or ""
                if not name or name.endswith("/"):
                    continue
                ct = ""
                settings = getattr(blob, "content_settings", None)
                if settings is not None:
                    ct = getattr(settings, "content_type", None) or ""
                out.append(
                    {
                        "name": name,
                        "size": int(getattr(blob, "size", 0) or 0),
                        "content_type": ct,
                    }
                )
            return out
        except RuntimeError:
            raise
        except Exception as e:
            logger.warning(
                "Azure list_blobs failed container=%s prefix=%s: %s",
                bucket_name,
                prefix,
                e,
            )
            from talentdesk.adapters.outbound.storage.gcs import _list_local

            return _list_local(prefix)

    def object_exists(self, bucket_name: str, blob_key: str) -> bool:
        if not bucket_name or not blob_key:
            return False
        if is_local_storage_forced():
            from talentdesk.adapters.outbound.storage.gcs import _local_path_for_key

            return os.path.exists(_local_path_for_key(blob_key))
        try:
            client = self._require_client()
            blob = client.get_blob_client(container=bucket_name, blob=blob_key)
            return bool(blob.exists())
        except Exception as e:
            logger.warning("Azure object_exists failed %s/%s: %s", bucket_name, blob_key, e)
            from talentdesk.adapters.outbound.storage.gcs import _local_path_for_key

            return os.path.exists(_local_path_for_key(blob_key))
