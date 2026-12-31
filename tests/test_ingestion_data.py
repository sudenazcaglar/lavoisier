import unittest
from contextlib import contextmanager
from uuid import uuid4

from backend.app.catalog_extraction import CatalogResponse, build_catalog_request, validate_catalog_response
from backend.app.catalog_sources import prepare_source
from backend.app.ingestion_data import ClaimedRun, IngestionDenied, SourceRecord, SqlIngestionStore


class Cursor:
    def __init__(self, *, single=(), multi=()):
        self.single, self.multi = iter(single), iter(multi)
        self.calls = []

    def execute(self, query, *args):
        self.calls.append((" ".join(query.split()), args))

    def fetchone(self):
        return next(self.single)

    def fetchall(self):
        return next(self.multi)


class Database:
    def __init__(self, cursor):
        self.cursor = cursor
        self.committed = False
        self.rolled_back = False

    @contextmanager
    def session(self, *, transactional=False):
        assert transactional
        try:
            yield self.cursor
            self.committed = True
        except Exception:
            self.rolled_back = True
            raise


class IngestionDataTests(unittest.TestCase):
    def setUp(self):
        self.w, self.g, self.r = uuid4(), uuid4(), uuid4()
        self.source = prepare_source(uuid4(), "products.txt", b"Blue mug")
        self.record = SourceRecord.from_prepared(self.source, "products.txt")
        self.job = ClaimedRun(self.w, self.r, self.g, 1, (self.record,))

    def test_claim_already_claimed_no_source_read(self):
        cursor = Cursor(single=[None])
        self.assertIsNone(SqlIngestionStore(Database(cursor)).claim(self.w, self.r))
        self.assertEqual(len(cursor.calls), 1)
        self.assertIn("uploads_ready_at IS NOT NULL", cursor.calls[0][0])
        self.assertEqual(cursor.calls[0][1], (str(self.w), str(self.r)))

    def test_product_limit_denies_new_job_before_inserts(self):
        cursor = Cursor(single=[(1,), (1,)])
        db = Database(cursor)
        with self.assertRaises(IngestionDenied):
            SqlIngestionStore(db).create_run(self.w, self.g, self.r, (self.record,))
        self.assertTrue(db.rolled_back)
        self.assertFalse(any("INSERT" in q for q, _ in cursor.calls))

    def test_draft_atomically_persists_notes_evidence_and_terminal_count(self):
        request = build_catalog_request([self.source])
        response = CatalogResponse.model_validate({
            "products": [{"title": "Blue mug", "sku": None, "category": None, "description": None,
                          "price_amount": None, "currency": None, "attributes": [], "variants": [],
                          "evidence": [{"field_path": "title", "source_ref": "S1:line-1", "excerpt": "Blue mug"}],
                          "review_notes": ["Price not supplied"]}],
            "more_products": False, "notice": None,
        })
        draft = validate_catalog_response(request, response)
        cursor = Cursor(single=[(1,), (0,), ("running",), (str(self.r),)],
                        multi=[[(str(self.source.source_id), "text", "queued")]])
        db = Database(cursor)
        result = SqlIngestionStore(db).save_draft(self.job, draft)
        self.assertTrue(db.committed)
        self.assertEqual(len(result), 1)
        record = next((q, args) for q, args in cursor.calls if "INSERT INTO app.products(" in q)
        self.assertEqual(record[1][0:3], (str(self.w), str(result[0]), str(self.r)))
        self.assertIn("needs_review", record[0])
        self.assertEqual(record[1][-2], '["Price not supplied"]')
        self.assertEqual(record[1][-1], "{}")
        evidence = next(args for q, args in cursor.calls if "INSERT INTO app.product_evidence" in q)
        self.assertEqual(evidence[3], str(self.source.source_id))
        self.assertEqual(cursor.calls[-1][1], ("needs_review", 1, None, str(self.w), str(self.r), str(self.g)))

    def test_actual_sources_must_match_claimed_workspace_run(self):
        request = build_catalog_request([self.source])
        draft = validate_catalog_response(request, CatalogResponse(products=[], more_products=False, notice=None))
        cursor = Cursor(single=[(1,), (0,), ("running",)], multi=[[(str(uuid4()), "text", "queued")]])
        db = Database(cursor)
        with self.assertRaises(IngestionDenied):
            SqlIngestionStore(db).save_draft(self.job, draft)
        self.assertTrue(db.rolled_back)
        self.assertFalse(any("INSERT INTO app.products" in q for q, _ in cursor.calls))
