import io
import json
import unittest
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

from PIL import Image
from backend.app.catalog_sources import prepare_source
from backend.app.ingestion_data import ClaimedRun, SourceRecord, IngestionDenied
from backend.app.owner_test_plan import OwnerTestPlan, WORKSPACE_ID, GRANT_ID
from backend.app.owner_recovery import (ORIGINAL_RUN, RECOVERY_RUN, RECOVERY_GRANT, recovery_bound,
                                        prepare_recovery, complete_recovery, open_recovery, close_recovery)
from test_ingestion_service import MemoryStore, MemoryStorage, Ledger, Model, product, pdf_file


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.plan = OwnerTestPlan(400000, 1600000, 5000)
        self.events = []
        self.storage = MemoryStorage(self.events)
        self.store = MemoryStore(self.events)
        image = io.BytesIO()
        Image.new("RGB", (100,100), "blue").save(image, "JPEG")
        entries = [("catalog.pdf",pdf_file()),("photo.jpg",image.getvalue())]
        self.records = []
        for name,data in entries:
            source = prepare_source(uuid4(),name,data)
            self.records.append(SourceRecord.from_prepared(source,name))
            self.storage.files[source.source_id] = data
        self.records=tuple(self.records)
        self.saved={"contents":[{"kind":"document","markdown":"Ceramic mug","startPageNumber":1,"endPageNumber":1}],
                    "usage":{"documentPagesStandard":1}}
        def layout(w,r,s):
            self.assertEqual((w,r,s),(WORKSPACE_ID,ORIGINAL_RUN,self.records[0].source_id))
            self.events.append("cached_layout")
            return json.dumps(self.saved).encode()
        self.storage.get_layout=layout
        self.job=ClaimedRun(WORKSPACE_ID,RECOVERY_RUN,RECOVERY_GRANT,3,self.records)

    def test_only_generation_and_original_pdf_reused(self):
        request,photos=prepare_recovery(self.records,self.storage,self.plan)
        self.assertEqual(self.events,["cached_layout"])
        self.assertEqual(recovery_bound(self.plan),70554)
        result=complete_recovery(self.job,self.records,request,photos,store=self.store,storage=self.storage,
                                 ledger=Ledger(self.events), model=Model(self.events,product("S1:layout-1")),plan=self.plan)
        self.assertEqual(len(result),1)
        self.assertEqual(self.events,["cached_layout","reserve_catalog_generation","generate","archive_proposal","settled","archive_validation","saved"])
        with self.assertRaises(IngestionDenied):
            complete_recovery(None,self.records,request,photos,store=self.store,storage=self.storage,
                              ledger=Ledger(self.events),model=Model(self.events),plan=self.plan)
        self.assertEqual(self.events.count("generate"),1)

    def test_reject_cached_meter_mismatch_and_wrong_claim(self):
        self.saved["usage"]["documentPagesStandard"]=2
        with self.assertRaises(IngestionDenied):
            prepare_recovery(self.records,self.storage,self.plan)
        self.saved["usage"]["documentPagesStandard"]=1
        req,photos=prepare_recovery(self.records,self.storage,self.plan)
        with self.assertRaises(IngestionDenied):
            complete_recovery(replace(self.job,grant_id=GRANT_ID),self.records,req,photos,store=self.store,
                              storage=self.storage,ledger=Ledger(self.events),model=Model(self.events),plan=self.plan)
        self.assertNotIn("generate",self.events)

    def test_separate_fixed_grant_and_cap(self):
        events=[]
        class DB:
            @contextmanager
            def session(self,*,transactional):
                assert transactional
                yield self
            def execute(self,sql,*params):
                events.append((sql,params))
        db=DB()
        with self.assertRaises(IngestionDenied):
            open_recovery(db,70555)
        open_recovery(db,70554)
        close_recovery(db)
        self.assertNotEqual(RECOVERY_GRANT,GRANT_ID)
        self.assertEqual(events[0][1][-4:],(6464,70554,100000,3))
        self.assertIn("@bound,1,@products",events[0][0])
        self.assertIn("Recovery already authorized",events[0][0])
        self.assertIn("revoked_at IS NOT NULL",events[0][0])
        self.assertEqual(events[1][1],(str(WORKSPACE_ID),str(RECOVERY_GRANT),100000))


if __name__=="__main__":
    unittest.main()
