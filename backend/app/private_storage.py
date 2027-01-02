"""Private Azure Blob and Queue adapters for ingestion.

Paths are derived from server-generated identifiers. No SAS URLs, storage
keys, user-supplied blob paths, or document content in queue messages.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from uuid import UUID

from .catalog_sources import MAX_FILE_BYTES
from .config import Settings


class StorageError(RuntimeError):
    """Safe, bounded storage failure; an uncertain write is never overwritten."""


def source_blob_key(workspace_id: UUID, source_id: UUID) -> str:
    if not isinstance(workspace_id, UUID) or not isinstance(source_id, UUID):
        raise StorageError("Invalid source storage identifier.")
    return f"workspaces/{workspace_id}/sources/{source_id}/original"


def layout_blob_key(workspace_id: UUID, run_id: UUID, source_id: UUID) -> str:
    if any(not isinstance(v, UUID) for v in (workspace_id, run_id, source_id)):
        raise StorageError("Invalid layout storage identifier.")
    return f"workspaces/{workspace_id}/runs/{run_id}/sources/{source_id}/layout.json"


def photo_blob_key(workspace_id: UUID, run_id: UUID, source_id: UUID) -> str:
    if any(not isinstance(v, UUID) for v in (workspace_id, run_id, source_id)):
        raise StorageError("Invalid photo storage identifier.")
    return f"workspaces/{workspace_id}/runs/{run_id}/sources/{source_id}/photo.jpg"


def generation_record_key(workspace_id: UUID, run_id: UUID, kind: str) -> str:
    if not isinstance(workspace_id, UUID) or not isinstance(run_id, UUID) or kind not in ("proposal","validation"):
        raise StorageError("Invalid generation record identifier.")
    return f"workspaces/{workspace_id}/runs/{run_id}/generation/{kind}.json"


MAX_GENERATION_RECORD_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class IngestionMessage:
    workspace_id: UUID
    run_id: UUID

    def encode(self):
        if not isinstance(self.workspace_id, UUID) or not isinstance(self.run_id, UUID):
            raise StorageError("Invalid ingestion message identifier.")
        return json.dumps({"workspace_id": str(self.workspace_id), "run_id": str(self.run_id)}, separators=(",", ":"))

    @classmethod
    def decode(cls, content: str):
        try:
            if not isinstance(content, str) or len(content) > 256:
                raise ValueError
            data = json.loads(content)
            if not isinstance(data, dict) or set(data) != {"workspace_id", "run_id"}:
                raise ValueError
            return cls(UUID(data["workspace_id"]), UUID(data["run_id"]))
        except (TypeError, ValueError, AttributeError):
            raise StorageError("Invalid ingestion queue message.") from None


class PrivateStorage:
    def __init__(self, settings: Settings, *, credential=None, blob_service=None, queue_client=None):
        if not settings.azure_storage_account:
            raise StorageError("Azure Storage is not configured.")
        if credential is None:
            from azure.identity import AzureCliCredential, ManagedIdentityCredential
            credential = (ManagedIdentityCredential(client_id=str(settings.azure_runtime_client_id))
                          if settings.environment == "production" else AzureCliCredential())
        self._credential = credential
        account = settings.azure_storage_account
        if blob_service is None:
            from azure.storage.blob import BlobServiceClient
            blob_service = BlobServiceClient(account_url=f"https://{account}.blob.core.windows.net", credential=credential,
                                             retry_total=0, connection_timeout=20, read_timeout=45)
        if queue_client is None:
            from azure.storage.queue import QueueClient
            queue_client = QueueClient(account_url=f"https://{account}.queue.core.windows.net", queue_name="ingestion-jobs",
                                       credential=credential, retry_total=0, connection_timeout=20, read_timeout=45)
        self._blob = blob_service
        self._queue = queue_client

    def close(self):
        self._blob.close()
        self._queue.close()
        self._credential.close()

    def _put(self, key: str, data: bytes, *, container: str = "source-files"):
        if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_FILE_BYTES:
            raise StorageError("Storage payload size is outside the allowed bounds.")
        client = self._blob.get_blob_client(container=container, blob=key)
        try:
            client.upload_blob(data, overwrite=False, length=len(data), max_concurrency=1,
                               metadata={"sha256": hashlib.sha256(data).hexdigest()})
        except Exception as exc:
            # A duplicated upload is safe only if Azure already holds exactly
            # the same content. Other errors may have an uncertain outcome.
            if getattr(exc, "status_code", None) in (409, 412):
                if self._get(key, expected_size=len(data), expected_hash=hashlib.sha256(data).hexdigest(),
                             container=container) == data:
                    return
            raise StorageError("Private file upload failed or its outcome is uncertain.") from None

    def _get(self, key: str, *, expected_size: int, expected_hash: str, container: str = "source-files") -> bytes:
        if (type(expected_size) is not int or not 1 <= expected_size <= MAX_FILE_BYTES
                or not isinstance(expected_hash, str) or len(expected_hash) != 64):
            raise StorageError("Invalid private file integrity metadata.")
        client = self._blob.get_blob_client(container=container, blob=key)
        try:
            if client.get_blob_properties().size != expected_size:
                raise StorageError("The private file has an unexpected size.")
            result = client.download_blob(offset=0, length=expected_size, max_concurrency=1).readall()
        except StorageError:
            raise
        except Exception:
            raise StorageError("Private file download failed.") from None
        if len(result) != expected_size or hashlib.sha256(result).hexdigest() != expected_hash:
            raise StorageError("Private file integrity validation failed.")
        return result

    def put_source(self, workspace_id: UUID, source_id: UUID, data: bytes) -> str:
        key = source_blob_key(workspace_id, source_id)
        self._put(key, data)
        return key
    
    def get_source(self, workspace_id: UUID, source_id: UUID, *, expected_size: int, expected_hash: str) -> bytes:
        return self._get(source_blob_key(workspace_id, source_id), expected_size=expected_size, expected_hash=expected_hash)

    def put_layout(self, workspace_id: UUID, run_id: UUID, source_id: UUID, data: bytes) -> str:
        key = layout_blob_key(workspace_id, run_id, source_id)
        self._put(key, data)
        return key

    def get_layout(self, workspace_id: UUID, run_id: UUID, source_id: UUID) -> bytes:
        """Read a previously saved immutable layout and verify its stored digest."""
        key = layout_blob_key(workspace_id, run_id, source_id)
        try:
            props = self._blob.get_blob_client(container="source-files", blob=key).get_blob_properties()
            digest = (props.metadata or {}).get("sha256")
            return self._get(key, expected_size=props.size, expected_hash=digest)
        except StorageError:
            raise
        except Exception:
            raise StorageError("Saved PDF layout is unavailable.") from None

    def put_generation_record(self, workspace_id: UUID, run_id: UUID, kind: str, data: bytes) -> str:
        if not isinstance(data,bytes) or not 1 <= len(data) <= MAX_GENERATION_RECORD_BYTES:
            raise StorageError("Generation record exceeds the private snapshot limit.")
        key = generation_record_key(workspace_id,run_id,kind)
        self._put(key,data)
        return key

    def get_generation_record(self, workspace_id: UUID, run_id: UUID, kind: str) -> bytes:
        key = generation_record_key(workspace_id,run_id,kind)
        try:
            props = self._blob.get_blob_client(container="source-files",blob=key).get_blob_properties()
            if not 1 <= props.size <= MAX_GENERATION_RECORD_BYTES:
                raise StorageError("Invalid generation record size.")
            return self._get(key,expected_size=props.size,expected_hash=(props.metadata or {}).get("sha256"))
        except StorageError:
            raise
        except Exception:
            raise StorageError("Private generation record is unavailable.") from None

    def get_catalog_photo(self, workspace_id: UUID, key: str) -> bytes:
        """Read an immutable, sanitized catalog image in the specified workspace."""
        from .catalog_sources import MAX_IMAGE_BYTES
        if not isinstance(workspace_id, UUID) or not isinstance(key, str):
            raise StorageError("Invalid catalog photo reference.")
        identifier = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        pattern = rf"workspaces/{workspace_id}/(?:sources/{identifier}/catalog/([0-9a-f]{{64}})\.jpg|runs/{identifier}/sources/{identifier}/photo\.jpg)"
        match = re.fullmatch(pattern, key)
        if not match:
            raise StorageError("Invalid catalog photo reference.")
        try:
            props = self._blob.get_blob_client(container="catalog-media", blob=key).get_blob_properties()
            digest = (props.metadata or {}).get("sha256")
            if not 1 <= props.size <= MAX_IMAGE_BYTES or (match[1] and match[1] != digest):
                raise StorageError("Invalid catalog photo integrity metadata.")
            return self._get(key, expected_size=props.size, expected_hash=digest, container="catalog-media")
        except StorageError:
            raise
        except Exception:
            raise StorageError("Catalog photo is unavailable.") from None

    def put_catalog_photo(self, workspace_id: UUID, run_id: UUID, source_id: UUID, normalized_jpeg: bytes) -> str:
        key = photo_blob_key(workspace_id, run_id, source_id)
        # The worker supplies the sanitized JPEG, never the original image.
        self._put(key, normalized_jpeg, container="catalog-media")
        return key

    def put_review_photo(self, workspace_id: UUID, source_id: UUID, normalized_jpeg: bytes) -> str:
        """Immutable content-addressed copy; releases can retain older images."""
        from .catalog_sources import MAX_IMAGE_BYTES
        if (not isinstance(workspace_id, UUID) or not isinstance(source_id, UUID)
                or not isinstance(normalized_jpeg, bytes)
                or not 1 <= len(normalized_jpeg) <= MAX_IMAGE_BYTES):
            raise StorageError("Invalid catalog photo.")
        digest = hashlib.sha256(normalized_jpeg).hexdigest()
        key = f"workspaces/{workspace_id}/sources/{source_id}/catalog/{digest}.jpg"
        self._put(key, normalized_jpeg, container="catalog-media")
        return key

    def enqueue(self, message: IngestionMessage) -> None:
        try:
            # Only the durable run identifier crosses the queue. A duplicate
            # delivery is handled by the SQL claim, not by relying on Azure
            # Queue Storage to provide exactly-once delivery.
            self._queue.send_message(message.encode(), time_to_live=86400)
        except Exception:
            raise StorageError("Queue submission failed or its outcome is uncertain.") from None
