import io
import unittest
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

from pypdf import PdfWriter

from backend.app.catalog_extraction import build_catalog_request
from backend.app.catalog_generation import CatalogGenerationError
from backend.app.catalog_sources import prepare_source, SourceValidationError
from backend.app.ingestion_data import IngestionDenied
from backend.app.ingestion_service import Upload, submit_ingestion, process_ingestion
from backend.app.owner_test_access import open_owner_test, close_owner_test
from backend.app.owner_test_plan import OwnerTestPlan, WORKSPACE_ID, GRANT_ID
from backend.app.private_storage import IngestionMessage
from test_ingestion_service import MemoryStore, MemoryStorage, Ledger, Model, Documents, product, pdf_file


class OwnerTest(unittest.TestCase):
    def setUp(self):
        # Indicative rates for arithmetic only; not a live pricing assertion.
        self.plan = OwnerTestPlan(400_000, 1_600_000, 5_000)
        self.events = []
        self.store = MemoryStore(self.events)
        self.storage = MemoryStorage(self.events)

    def submit(self, files, workspace=WORKSPACE_ID, grant=GRANT_ID, enqueue_job=False):
        submission = submit_ingestion(workspace_id=workspace, grant_id=grant, uploads=files,
                                      store=self.store, storage=self.storage, enqueue_job=enqueue_job)
        return IngestionMessage(workspace, submission.run_id)

    def process(self, msg, **kwargs):
        return process_ingestion(msg, store=self.store, storage=self.storage,
                                 ledger=Ledger(self.events), model=Model(self.events, product("S1:layout-1")),
                                 documents=Documents(self.events), sleep=lambda _: None, **kwargs)

    def test_conservative_reservation_and_unaffordable_price(self):
        self.assertEqual(self.plan.upper_bound_microusd, 75_554)
        with self.assertRaises(CatalogGenerationError):
            OwnerTestPlan(2_000_000, 1_600_000, 5_000)
        with self.assertRaises(CatalogGenerationError):
            OwnerTestPlan(400_000, 1_600_000, None)

    def test_one_pdf_two_calls_and_no_queue_or_duplicate(self):
        msg = self.submit([Upload("catalog.pdf", pdf_file())])
        self.assertNotIn("enqueue", self.events)
        self.assertEqual(len(self.process(msg, owner_test=self.plan)), 1)
        self.assertIsNone(self.process(msg, owner_test=self.plan))
        self.assertEqual(self.events.count("pdf_submit"), 1)
        self.assertEqual(self.events.count("generate"), 1)

    def test_normal_workspace_cannot_use_owner_plan_or_bypass_queue(self):
        with self.assertRaises(IngestionDenied):
            self.submit([Upload("catalog.pdf", pdf_file())], workspace=uuid4())
        msg = self.submit([Upload("catalog.pdf", pdf_file())], workspace=uuid4(), grant=uuid4(), enqueue_job=True)
        with self.assertRaises(IngestionDenied):
            self.process(msg, owner_test=self.plan)
        self.assertNotIn("claim", self.events)

    def test_owner_workspace_requires_plan_and_only_exact_grant(self):
        msg = self.submit([Upload("catalog.pdf", pdf_file())])
        with self.assertRaises(IngestionDenied):
            self.process(msg)
        self.store.job = replace(self.store.job, grant_id=uuid4())
        with self.assertRaises(IngestionDenied):
            self.process(msg, owner_test=self.plan)
        self.assertNotIn("pdf_submit", self.events)

    def test_too_many_pages_denied_before_metered_requests(self):
        writer = PdfWriter()
        for _ in range(2):
            writer.add_blank_page(100, 100)
        out = io.BytesIO()
        writer.write(out)
        msg = self.submit([Upload("catalog.pdf", out.getvalue())])
        with self.assertRaises(SourceValidationError):
            self.process(msg, owner_test=self.plan)
        self.assertNotIn("pdf_submit", self.events)
        self.assertNotIn("generate", self.events)

    def test_product_and_input_boundary(self):
        source = prepare_source(uuid4(), "catalog.txt", b"Blue mug")
        request = build_catalog_request([source], product_limit=4)
        with self.assertRaises(CatalogGenerationError):
            self.plan.check_request(request)
        request = build_catalog_request([source], product_limit=3)
        self.plan.check_request(request)
        request.messages[0]["content"] = "x" * 150_000
        with self.assertRaises(CatalogGenerationError):
            self.plan.check_request(request)

    def test_database_authorization_uses_fixed_lifetime_limits(self):
        events = []

        class Database:
            @contextmanager
            def session(self, *, transactional):
                self.assert_transactional = transactional
                yield self

            def execute(self, sql, *params):
                events.append((sql, params))

        db = Database()
        open_owner_test(db)
        close_owner_test(db)
        self.assertTrue(db.assert_transactional)
        self.assertEqual(events[0][1], (str(WORKSPACE_ID), str(GRANT_ID), 100_000, 2, 3))
        self.assertIn("EXISTS (SELECT 1 FROM app.workspaces WHERE id=@workspace)", events[0][0])
        self.assertIn("DATEADD(minute,30", events[0][0])
        self.assertIn("github_trial_enabled=0", events[0][0])
        self.assertIn("sponsored_ai_enabled=0,monthly_cap_microusd=0", events[1][0])
        self.assertNotIn("DELETE", events[1][0])


if __name__ == "__main__":
    unittest.main()
