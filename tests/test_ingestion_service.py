import hashlib
import io
import unittest
from types import SimpleNamespace
from uuid import uuid4

from pypdf import PdfWriter

from backend.app.catalog_proposals import CatalogProposal
from backend.app.catalog_generation import CatalogGenerationError, GenerationQuote
from backend.app.ingestion_data import ClaimedRun, SourceRecord, IngestionDenied
from backend.app.ingestion_service import Upload, PdfQuote, submit_ingestion, process_ingestion
from backend.app.private_storage import IngestionMessage, StorageError, source_blob_key
from backend.app.catalog_sources import SourceValidationError, prepare_source


class MemoryStore:
    def __init__(self, events):
        self.events = events
        self.job = None
        self.claimed = False

    def require_review_schema(self):
        pass

    def create_run(self, workspace, grant, run, records):
        self.events.append("record")
        self.job = ClaimedRun(workspace, run, grant, 1, records)

    def mark_uploads_ready(self, *args):
        self.events.append("ready")

    def fail_upload(self, *args):
        self.events.append("upload_failed")

    def claim(self, *_):
        self.events.append("claim")
        if self.claimed:
            return None
        self.claimed = True
        return self.job

    def record_pdf_submission(self, *_):
        self.events.append("pdf_recorded")

    def record_pdf_layout(self, *_):
        self.events.append("layout_recorded")

    def fail_run(self, job, code):
        self.events.append(code)

    def save_draft(self, job, draft, *, photo_keys):
        self.events.append("saved")
        self.draft = draft
        return tuple(uuid4() for _ in draft.products)


class MemoryStorage:
    def __init__(self, events, *, queue_fails=False):
        self.events = events
        self.files = {}
        self.queue_fails = queue_fails
        self.records = {}

    def put_source(self, workspace, source, data):
        self.events.append("upload")
        self.files[source] = data

    def get_source(self, workspace, source, **kwargs):
        value = self.files[source]
        assert len(value) == kwargs["expected_size"]
        assert hashlib.sha256(value).hexdigest() == kwargs["expected_hash"]
        return value

    def enqueue(self, msg):
        self.events.append("enqueue")
        if self.queue_fails:
            raise StorageError("Uncertain")

    def put_generation_record(self, workspace, run, kind, data):
        self.events.append("archive_"+kind)
        self.records[(workspace,run,kind)] = data

    def put_layout(self, *_):
        self.events.append("layout_blob")


class Ledger:
    def __init__(self, events):
        self.events = events

    def reserve(self, **kwargs):
        self.events.append("reserve_" + kwargs["operation"])
        return uuid4()

    def finalize(self, **kwargs):
        self.events.append(kwargs["outcome"])


class Model:
    def __init__(self, events, product=None):
        self.events = events
        self.product = product

    def generate_structured(self, messages, response_model, *, max_completion_tokens):
        self.events.append("generate")
        products = [] if self.product is None else [self.product]
        return CatalogProposal.model_validate({"products": products, "more_products": False, "notice": None}), SimpleNamespace(input_tokens=10, output_tokens=10)


class Documents:
    def __init__(self, events, fail=False):
        self.events = events
        self.fail = fail

    def submit_pdf(self, data, *, page_count):
        self.events.append("pdf_submit")
        assert page_count == 1
        return str(uuid4())

    def get_result(self, operation):
        self.events.append("pdf_poll")
        if self.fail:
            raise TimeoutError
        return SimpleNamespace(contents=({"kind": "document", "markdown": "Ceramic mug",
                                          "startPageNumber": 1, "endPageNumber": 1},),
                               usage={"documentPagesStandard": 1})


def pdf_file():
    w = PdfWriter()
    w.add_blank_page(100, 100)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


def product(ref):
    return {"title": "Ceramic mug", "sku": None, "category": None, "description": None,
            "price_amount": None, "currency": None, "attributes": [], "variants": [],
            "source_sections": [{"start_ref": ref, "end_ref": ref, "start_anchor": "Ceramic mug", "end_anchor":"Ceramic mug"}],
            "photo_matches": [], "review_notes": []}


class IngestionTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.workspace, self.grant = uuid4(), uuid4()
        self.store = MemoryStore(self.events)
        self.storage = MemoryStorage(self.events)
        self.ledger = Ledger(self.events)
        self.quote = GenerationQuote(100, 100, 2000) # fictitious test rates
        self.pdf_quote = PdfQuote(100)

    def submit(self, upload):
        result = submit_ingestion(workspace_id=self.workspace, grant_id=self.grant, uploads=[upload],
                                  store=self.store, storage=self.storage)
        return IngestionMessage(self.workspace, result.run_id), result

    def process(self, message, ref, **kw):
        return process_ingestion(message, store=self.store, storage=self.storage, ledger=self.ledger,
                                 model=Model(self.events, product(ref)), documents=Documents(self.events, kw.get("fail", False)),
                                 generation_quote=self.quote, pdf_quote=self.pdf_quote, sleep=lambda _: None)

    def test_invalid_upload_no_storage_or_sql_and_queue_message_has_only_ids(self):
        with self.assertRaises(SourceValidationError):
            self.submit(Upload("fake.pdf", b"not a pdf"))
        self.assertEqual(self.events, [])
        message, result = self.submit(Upload("catalog.txt", b"Ceramic mug"))
        self.assertTrue(result.enqueue_confirmed)
        self.assertEqual(self.events, ["record", "upload", "ready", "enqueue"])
        self.assertEqual(IngestionMessage.decode(message.encode()), message)
        self.assertNotIn("Ceramic", message.encode())

    def test_missing_approval_no_claim_and_duplicate_job_no_second_model_request(self):
        message, _ = self.submit(Upload("catalog.txt", b"Ceramic mug"))
        with self.assertRaises(IngestionDenied):
            process_ingestion(message, store=self.store, storage=self.storage, ledger=self.ledger,
                              model=Model(self.events), documents=Documents(self.events))
        self.assertNotIn("claim", self.events)
        self.assertEqual(len(self.process(message, "S1:line-1")), 1)
        self.assertIsNone(self.process(message, "S1:line-1"))
        self.assertEqual(self.events.count("generate"), 1)
        self.assertEqual(self.events.count("saved"), 1)
        self.assertLess(self.events.index("reserve_catalog_generation"), self.events.index("generate"))

    def test_missing_review_migration_stops_before_claim_or_model(self):
        msg,_=self.submit(Upload("catalog.txt",b"Ceramic mug"))
        def missing():
            raise IngestionDenied("Missing review migration")
        self.store.require_review_schema=missing
        with self.assertRaises(IngestionDenied):
            self.process(msg,"S1:line-1")
        self.assertNotIn("claim",self.events)
        self.assertNotIn("generate",self.events)

    def test_queue_uncertainty_preserves_ready_record_without_new_job(self):
        self.storage.queue_fails = True
        _, result = self.submit(Upload("catalog.txt", b"Ceramic mug"))
        self.assertFalse(result.enqueue_confirmed)
        self.assertEqual(self.events, ["record", "upload", "ready", "enqueue"])

    def test_pdf_reservation_before_submit_and_persist_operation_before_poll(self):
        msg, _ = self.submit(Upload("catalog.pdf", pdf_file()))
        self.assertEqual(len(self.process(msg, "S1:layout-1")), 1)
        self.assertLess(self.events.index("reserve_pdf_layout"), self.events.index("pdf_submit"))
        self.assertLess(self.events.index("pdf_recorded"), self.events.index("pdf_poll"))
        self.assertLess(self.events.index("layout_recorded"), self.events.index("reserve_catalog_generation"))
        self.assertEqual(self.store.draft.products[0].evidence[0].page_number, 1)

    def test_pdf_failure_preserves_reservation_and_never_generates(self):
        msg, _ = self.submit(Upload("catalog.pdf", pdf_file()))
        with self.assertRaises(CatalogGenerationError):
            self.process(msg, "S1:layout-1", fail=True)
        self.assertEqual(self.events.count("pdf_submit"), 1)
        self.assertIn("uncertain", self.events)
        self.assertNotIn("generate", self.events)
        self.assertIn("model_or_usage_uncertain", self.events)
