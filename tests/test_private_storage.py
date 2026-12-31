import hashlib
import unittest
from types import SimpleNamespace
from uuid import uuid4

from backend.app.config import Settings
from backend.app.private_storage import PrivateStorage, IngestionMessage, StorageError, source_blob_key


class Blob:
    def __init__(self):
        self.data = None

    def upload_blob(self, data, **kwargs):
        assert kwargs["overwrite"] is False
        if self.data is not None:
            error = RuntimeError("exists")
            error.status_code = 409
            raise error
        self.data = data
        self.metadata = kwargs["metadata"]

    def get_blob_properties(self):
        return SimpleNamespace(size=len(self.data), metadata=self.metadata)

    def download_blob(self, **kwargs):
        return SimpleNamespace(readall=lambda: self.data)


class BlobService:
    def __init__(self):
        self.files = {}

    def get_blob_client(self, *, container, blob):
        return self.files.setdefault((container, blob), Blob())


class Queue:
    def __init__(self):
        self.messages = []

    def send_message(self, message, **kwargs):
        self.messages.append(message)


class StorageTests(unittest.TestCase):
    def test_private_blob_integrity_and_idempotency(self):
        service, queue = BlobService(), Queue()
        storage = PrivateStorage(Settings(azure_storage_account="example"), credential=object(), blob_service=service, queue_client=queue)
        w, s = uuid4(), uuid4()
        original = b"actual content"
        key = storage.put_source(w, s, original)
        self.assertEqual(key, source_blob_key(w, s))
        self.assertEqual(storage.put_source(w, s, original), key)
        with self.assertRaises(StorageError):
            storage.put_source(w, s, b"other content!")
        self.assertEqual(storage.get_source(w, s, expected_size=len(original), expected_hash=hashlib.sha256(original).hexdigest()), original)
        with self.assertRaises(StorageError):
            storage.get_source(w, s, expected_size=len(original), expected_hash="0" * 64)
        message = IngestionMessage(w, uuid4())
        storage.enqueue(message)
        self.assertEqual(IngestionMessage.decode(queue.messages[0]), message)

    def test_cached_layout_digest_is_checked(self):
        service = BlobService()
        storage = PrivateStorage(Settings(azure_storage_account="example"), credential=object(), blob_service=service, queue_client=Queue())
        w, r, s = uuid4(), uuid4(), uuid4()
        data = b'{"contents":[],"usage":{}}'
        key = storage.put_layout(w, r, s, data)
        self.assertEqual(storage.get_layout(w, r, s), data)
        service.files["source-files", key].data = b"x" * len(data)
        with self.assertRaises(StorageError):
            storage.get_layout(w, r, s)

    def test_generation_snapshot_is_private_immutable_and_digest_checked(self):
        service=BlobService()
        storage=PrivateStorage(Settings(azure_storage_account="example"),credential=object(),blob_service=service,queue_client=Queue())
        w,r=uuid4(),uuid4()
        data=b'{"proposal":{"products":[]}}'
        key=storage.put_generation_record(w,r,"proposal",data)
        self.assertIn(("source-files",key),service.files)
        self.assertEqual(storage.get_generation_record(w,r,"proposal"),data)
        with self.assertRaises(StorageError):
            storage.put_generation_record(w,r,"proposal",b"other data")
        service.files["source-files",key].data=b"x"*len(data)
        with self.assertRaises(StorageError):
            storage.get_generation_record(w,r,"proposal")
