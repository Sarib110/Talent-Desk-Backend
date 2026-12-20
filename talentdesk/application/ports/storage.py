from __future__ import annotations

from datetime import timedelta
from typing import Any, Iterator, Optional, Protocol, TypedDict, runtime_checkable

from talentdesk.application.ports.port import Port


class BlobInfo(TypedDict, total=False):
    name: str
    size: int
    content_type: str


@runtime_checkable
class StorageProvider(Protocol):
    def upload_bytes(
        self,
        bucket_name: str,
        blob_key: str,
        data: bytes,
        content_type: Optional[str] = None,
    ) -> Optional[str]: ...

    def download_bytes(self, uri: str) -> Optional[bytes]: ...

    def stream_download(self, uri: str) -> Optional[Iterator[bytes]]: ...

    def signed_url(
        self,
        bucket_name: str,
        blob_key: str,
        *,
        method: str = "GET",
        content_type: Optional[str] = None,
        expiration: timedelta | None = None,
        expires_in_seconds: int = 3600,
    ) -> Optional[str]: ...

    def list_blobs(self, bucket_name: str, prefix: str = "") -> list[BlobInfo]: ...

    def object_exists(self, bucket_name: str, blob_key: str) -> bool: ...

    def get_client(self) -> Any: ...


files = Port("file storage")
