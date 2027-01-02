"""Bounded showroom lifecycle checks without Azure or paid requests."""
import json
from dataclasses import replace
from decimal import Decimal
from uuid import uuid4
import unittest

from fastapi.testclient import TestClient
from backend.app.access import SessionIdentity
from backend.app.api import Services
from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.private_storage import PrivateStorage, StorageError
from backend.app.product_review import ReviewError
from backend.app.showrooms import SqlShowroomStore, snapshot_product, visible_item, selection_ids
from test_product_review import draft, row, Database
from test_api import FakeAccess, FakeReview
from test_private_storage import BlobService, Queue


class ShowroomTests(unittest.TestCase):
    def test_snapshot_uses_approved_canonical_fields_only(self):
        p = draft(state="ready", title="Earbuds", price_amount=Decimal("899.0000"), currency="TRY",
                  attributes={"Color":"Black"})
        p.payload["private_debug"] = "never expose"
        media = [(uuid4(),uuid4(),"private-key",0)]
        result = snapshot_product(p, [], media)
        self.assertEqual(result["price_amount"], "899.0000")
        self.assertNotIn("payload", result)
        self.assertNotIn("revision", result)
        self.assertNotIn("private-key", json.dumps(visible_item(result, ["/photo"])))
        p.attributes["Color"]="White"
        self.assertEqual(result["attributes"]["Color"],"Black")
        with self.assertRaises(ReviewError):
            snapshot_product(replace(p,state="needs_review"), [], media)
        with self.assertRaises(ReviewError):
            selection_ids([p.id,p.id])

    def test_release_checks_preview_revision_before_any_writes(self):
        workspace, room = uuid4(), uuid4()
        p = draft(state="ready")
        def responses():
            return [(str(room),"Showroom",'{}',None,b"room1234"),
                    [(str(p.id),)],row(p),[],[],(b"room5678",)]
        db=Database(responses())
        with self.assertRaises(ReviewError):
            SqlShowroomStore(db).release(workspace,room,b"room1234",{str(p.id):"stale"})
        self.assertFalse(db.committed)
        self.assertFalse(any(sql.startswith("INSERT") or sql.startswith("UPDATE app.showrooms") for sql,_ in db.cursor.calls))
        db=Database(responses())
        result=SqlShowroomStore(db).release(workspace,room,b"room1234",{str(p.id):p.revision.hex()})
        self.assertTrue(db.committed)
        inserts=[(sql,args) for sql,args in db.cursor.calls if sql.startswith("INSERT")]
        self.assertEqual(len(inserts),2)
        self.assertEqual(inserts[1][1][1],result["release_id"])
        self.assertEqual(json.loads(inserts[1][1][-1])["title"],p.title)
        self.assertNotIn("embedding",inserts[1][0])

    def test_release_photo_scope_and_immutable_key_integrity(self):
        w,room,release,item,source=uuid4(),uuid4(),uuid4(),uuid4(),uuid4()
        blob=BlobService()
        storage=PrivateStorage(Settings(azure_storage_account="example"),credential=object(),blob_service=blob,queue_client=Queue())
        key=storage.put_review_photo(w,source,b"normalized photo")
        db=Database([(json.dumps({"photos":[{"blob_key":key}]}),)])
        self.assertEqual(SqlShowroomStore(db,storage=storage).release_photo(w,room,release,item,0),b"normalized photo")
        sql,args=db.cursor.calls[0]
        self.assertIn("r.workspace_id=?",sql)
        self.assertEqual(args,(str(w),str(room),str(release),str(item)))
        with self.assertRaises(StorageError):
            storage.get_catalog_photo(uuid4(),key)
        with self.assertRaises(StorageError):
            storage.get_catalog_photo(w,f"workspaces/{w}/sources/{source}/original")
        blob.files["catalog-media",key].data=b"corrupted content"
        with self.assertRaises(StorageError):
            storage.get_catalog_photo(w,key)

    def test_showroom_routes_use_session_and_origin(self):
        w,room=uuid4(),uuid4()
        identity=SessionIdentity(uuid4(),w,uuid4(),"private_link")
        access=FakeAccess(identity)
        class Store:
            def get_room(self, workspace, room_id):
                self.scope=(workspace,room_id)
                return {"id":str(room_id)}
            def create_room(self,workspace,title,description):
                self.scope=(workspace,title,description)
                return {"title":title}
        store=Store()
        origin="https://example.test"
        settings=Settings(public_origin=origin,session_signing_key="x"*32)
        with TestClient(create_app(settings=settings,services=Services(access,FakeReview(),showrooms=store)),base_url=origin) as c:
            self.assertEqual(c.get(f"/api/showrooms/{room}").status_code,401)
            c.cookies.set("__Host-lavoisier-session","valid")
            self.assertEqual(c.get(f"/api/showrooms/{room}").status_code,200)
            self.assertEqual(store.scope,(identity.workspace_id,room))
            self.assertEqual(c.post("/api/showrooms",json={"title":"Collection"}).status_code,403)
            self.assertEqual(c.post("/api/showrooms",headers={"Origin":origin},
                                    json={"title":"Collection","workspace_id":str(uuid4())}).status_code,422)
            self.assertEqual(c.post("/api/showrooms",headers={"Origin":origin},json={"title":"Collection"}).status_code,201)
            self.assertEqual(c.get("/api/public/showrooms/anything").status_code,404)
