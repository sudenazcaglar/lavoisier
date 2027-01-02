"""Critical visitor boundary tests; no Azure, model use or real personal data."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from backend.app.access import SessionIdentity
from backend.app.api import Services
from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.product_review import ReviewError
from backend.app.showrooms import SqlShowroomStore, ShareUnavailable, active_sharing, valid_slug
from test_api import FakeAccess, FakeReview
from test_product_review import Database


class VisitorTests(unittest.TestCase):
    def setUp(self):
        self.w, self.room, self.release, self.item, self.request = [uuid4() for _ in range(5)]
        self.slug = "a" * 48
        self.sharing = {"release_id": str(self.release),
                        "expires_at": (datetime.now(timezone.utc)+timedelta(days=7)).isoformat()}
        self.settings = {"title": "Collection", "description": "Items"}
        self.product = {"title":"Earbuds","price_amount":"899","currency":"TRY",
                        "private_debug":"secret","photos":[{"blob_key":"private-key"}]}

    def shared_rows(self):
        return [(str(self.w),str(self.room),json.dumps({"sharing":self.sharing})), (json.dumps(self.settings),)]

    def test_gates_default_off_and_inquiry_requires_sharing(self):
        settings = Settings(public_origin="https://example.test", session_signing_key="x"*32)
        self.assertFalse(settings.public_showrooms_enabled)
        self.assertFalse(settings.public_inquiries_enabled)
        with self.assertRaises(ValueError):
            Settings(public_inquiries_enabled=True)
        with TestClient(create_app(settings=settings,services=Services(FakeAccess(None),FakeReview(),showrooms=object()))) as client:
            self.assertEqual(client.get(f"/api/public/showrooms/{self.slug}").status_code,404)
            self.assertEqual(client.get(f"/api/public/showrooms/{self.slug}/items/{self.item}/photos/0").status_code,404)
            self.assertEqual(client.post(f"/api/public/showrooms/{self.slug}/inquiries",json={}).status_code,404)

    def test_expired_missing_and_revoked_links_never_fetch_release(self):
        self.assertTrue(valid_slug(self.slug))
        self.assertFalse(valid_slug("a"*32))
        now = datetime.now(timezone.utc)
        self.assertEqual(active_sharing(self.sharing, now=now)["release_id"],str(self.release))
        for invalid in (None, {}, {"release_id":str(self.release),"expires_at":now.isoformat()},
                        {"release_id":"not-an-id","expires_at":self.sharing["expires_at"]}):
            db=Database([(str(self.w),str(self.room),json.dumps({"sharing":invalid}))])
            with self.assertRaises(ShareUnavailable):
                SqlShowroomStore(db).public_release(self.slug)
            self.assertEqual(len(db.cursor.calls),1)

    def test_public_release_is_pinned_and_allowlisted(self):
        db=Database(self.shared_rows()+[[(str(self.item),json.dumps(self.product))]])
        result=SqlShowroomStore(db).public_release(self.slug)
        self.assertEqual(result["release_id"],str(self.release))
        self.assertEqual(result["products"][0]["id"],str(self.item))
        self.assertNotIn("private-key",json.dumps(result))
        self.assertNotIn("private_debug",json.dumps(result))
        self.assertEqual(db.cursor.calls[1][1],(str(self.w),str(self.room),str(self.release)))
        self.assertEqual(db.cursor.calls[2][1],(str(self.w),str(self.release)))
        db=Database(self.shared_rows()+[None])
        with self.assertRaises(ShareUnavailable):
            SqlShowroomStore(db).public_photo(self.slug,uuid4(),0)

    def test_sharing_rotates_slug_and_pins_saved_release(self):
        roomrow=(str(self.room),"Collection",'{}',str(self.release),b"12345678")
        db=Database([roomrow])
        shared=SqlShowroomStore(db).set_sharing(self.w,self.room,self.release)
        self.assertTrue(valid_slug(shared["slug"]))
        sql,args=db.cursor.calls[-1]
        self.assertEqual(args[-2:],(str(self.w),str(self.room)))
        self.assertEqual(json.loads(args[1])["sharing"]["release_id"],str(self.release))
        db=Database([roomrow])
        with self.assertRaises(ReviewError):
            SqlShowroomStore(db).set_sharing(self.w,self.room,uuid4())
        self.assertEqual(len(db.cursor.calls),1)
        db=Database([roomrow])
        self.assertEqual(SqlShowroomStore(db).set_sharing(self.w,self.room,None),{"active":False})
        self.assertNotEqual(db.cursor.calls[-1][1][0],shared["slug"])
        self.assertNotIn("sharing",json.loads(db.cursor.calls[-1][1][1]))

    def test_inquiry_scoped_atomic_idempotent_and_capped(self):
        def submit(db, items=None):
            return SqlShowroomStore(db).submit_inquiry(self.slug,self.release,self.request,"Test Buyer",
                "buyer@example.test",None,None,items or [(self.item,2)])
        base=self.shared_rows()+[(str(self.w),),None]
        db=Database(base+[(0,None),[(str(self.item),)]])
        self.assertEqual(submit(db),{"received":True})
        self.assertTrue(db.committed)
        writes=[(sql,args) for sql,args in db.cursor.calls if sql.startswith("INSERT")]
        self.assertEqual(len(writes),2)
        self.assertEqual(writes[-1][1],(str(self.w),str(self.release),str(self.request),str(self.item),2))
        db=Database(self.shared_rows()+[(str(self.w),),(str(self.request),)])
        self.assertEqual(submit(db),{"received":True})
        self.assertFalse(any(sql.startswith("INSERT") for sql,_ in db.cursor.calls))
        for rows,items in [(base+[(100,1)],None),(base+[(1,25)],None),
                            (base+[(0,None),[(str(self.item),)]],[(uuid4(),2)])]:
            db=Database(rows)
            with self.assertRaises(ReviewError):
                submit(db,items)
            self.assertFalse(db.committed)
            self.assertFalse(any(sql.startswith("INSERT") for sql,_ in db.cursor.calls))

    def test_route_inquiry_requires_origin_consent_and_separate_switch(self):
        class Store:
            def public_release(self,slug):
                return {"products":[]}
            def submit_inquiry(self,*args):
                self.args=args
                return {"received":True}
        store=Store()
        origin="https://example.test"
        body={"request_id":str(self.request),"release_id":str(self.release),"name":"Buyer",
              "email":"buyer@example.test","consent":True,"items":[{"item_id":str(self.item),"quantity":2}]}
        for enabled in (False,True):
            config=Settings(public_origin=origin,session_signing_key="x"*32,
                            public_showrooms_enabled=True,public_inquiries_enabled=enabled)
            with TestClient(create_app(settings=config,services=Services(FakeAccess(None),FakeReview(),showrooms=store))) as c:
                url=f"/api/public/showrooms/{self.slug}"
                response=c.get(url)
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.json()["inquiries_enabled"],enabled)
                self.assertEqual(response.headers["cache-control"],"no-store")
                self.assertEqual(c.post(url+"/inquiries",json=body).status_code,403 if enabled else 404)
                if enabled:
                    self.assertEqual(c.post(url+"/inquiries",headers={"Origin":origin},json={**body,"consent":False}).status_code,422)
                    self.assertEqual(c.post(url+"/inquiries",headers={"Origin":origin},json=body).status_code,201)
                    self.assertEqual(store.args[-1],[(self.item,2)])
                else:
                    self.assertEqual(c.post(url+"/inquiries",headers={"Origin":origin},json=body).status_code,404)
                self.assertEqual(c.get(f"/api/showrooms/{self.room}/inquiries").status_code,401)
