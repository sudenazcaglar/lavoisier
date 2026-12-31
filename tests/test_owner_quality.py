import io
import json
import unittest
from contextlib import contextmanager, redirect_stdout
from decimal import Decimal
from uuid import uuid4

from PIL import Image
from backend.app.catalog_sources import prepare_source
from backend.app.ingestion_data import ClaimedRun, SourceRecord, IngestionDenied
from backend.app.owner_test_plan import OwnerTestPlan, WORKSPACE_ID, GRANT_ID
from backend.app.owner_recovery import ORIGINAL_RUN, RECOVERY_GRANT, prepare_recovery
from backend.app.owner_quality import (QUALITY_RUN, QUALITY_GRANT, quality_bound,
                                       complete_quality, audit_quality, open_quality, close_quality)
from test_ingestion_service import MemoryStore, MemoryStorage, Ledger, Model, product, pdf_file


class FakeDatabase:
    def __init__(self):
        self.calls = []
        self.rows = []
        self.row = (0, 0, 0, 0)
        self.result = ("needs_review", 1, None)

    @contextmanager
    def session(self, *, transactional=False):
        yield self

    def execute(self, sql, *params):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.result if "result_notice FROM" in self.calls[-1][0] else self.row


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.plan = OwnerTestPlan(400000, 1600000, 5000)
        self.events = []
        self.storage = MemoryStorage(self.events)
        self.store = MemoryStore(self.events)
        image = io.BytesIO()
        Image.new("RGB", (40, 40), "blue").save(image, "JPEG")
        records = []
        for name, data in [("catalog.pdf", pdf_file()), ("photo.jpg", image.getvalue())]:
            source = prepare_source(uuid4(), name, data)
            records.append(SourceRecord.from_prepared(source, name))
            self.storage.files[source.source_id] = data
        self.records = tuple(records)
        self.storage.get_layout = lambda *args: json.dumps({
            "contents": [{"kind": "document", "markdown": "Ceramic mug",
                          "startPageNumber": 1, "endPageNumber": 1}],
            "usage": {"documentPagesStandard": 1}}).encode()
        self.storage.get_generation_record = lambda w, r, k: self.storage.records[(w, r, k)]
        self.request, _ = prepare_recovery(self.records, self.storage, self.plan)
        self.job = ClaimedRun(WORKSPACE_ID, QUALITY_RUN, QUALITY_GRANT, 3, self.records)

    def test_one_request_and_persisted_replay(self):
        kwargs = dict(store=self.store, storage=self.storage, ledger=Ledger(self.events),
                      model=Model(self.events, product("S1:layout-1")), plan=self.plan)
        self.assertEqual(len(complete_quality(self.job, self.records, self.request, **kwargs)), 1)
        self.assertEqual(self.events, ["reserve_catalog_generation", "generate", "archive_proposal",
                                      "settled", "archive_validation", "saved"])
        with self.assertRaises(IngestionDenied):
            complete_quality(None, self.records, self.request, **kwargs)
        self.assertEqual(self.events.count("generate"), 1)
        item = self.store.draft.products[0]
        p = item.product
        db = FakeDatabase()
        db.result = ("needs_review", 1, self.store.draft.notice)
        db.rows = [(uuid4(), p.title, p.sku, p.category, p.description,
                    Decimal(p.price_amount) if p.price_amount is not None else None, p.currency,
                    json.dumps({a.name: a.value for a in p.attributes}), "needs_review",
                    json.dumps(item.review_payload), len(item.evidence), 0, len(p.variants))]
        with redirect_stdout(io.StringIO()) as report:
            audit_quality(db, self.storage, self.request)
        self.assertIn("PASS: SQL drafts", report.getvalue())
        tampered = list(db.rows[0])
        tampered[5] = Decimal("9999")
        db.rows = [tuple(tampered)]
        with redirect_stdout(io.StringIO()), self.assertRaises(IngestionDenied):
            audit_quality(db, self.storage, self.request)

    def test_fixed_grant_only_and_fail_closed(self):
        db = FakeDatabase()
        self.assertNotIn(QUALITY_GRANT, (GRANT_ID, RECOVERY_GRANT))
        self.assertNotEqual(QUALITY_RUN, ORIGINAL_RUN)
        self.assertEqual(quality_bound(self.plan), 70554)
        with self.assertRaises(IngestionDenied):
            open_quality(db, 70555)
        self.assertEqual(db.calls, [])
        open_quality(db, 70554)
        sql, args = db.calls[0]
        self.assertEqual(args[-5:], (6464, 2206, 70554, 79224, 3))
        self.assertIn("@bound,1,@products", sql)
        self.assertIn("already authorized; never repeat", sql)
        self.assertIn("revoked_at IS NOT NULL", sql)
        close_quality(db)
        self.assertEqual(db.calls[1][1], (str(WORKSPACE_ID), str(QUALITY_GRANT), 79224))
        db.row = (1, 79224, 0, 0)
        with self.assertRaises(IngestionDenied):
            close_quality(db)


if __name__ == "__main__":
    unittest.main()
