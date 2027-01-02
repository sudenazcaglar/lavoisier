import hashlib
import io
import json
import unittest
from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

from PIL import Image

from backend.app.config import Settings
from backend.app.private_storage import PrivateStorage, source_blob_key
from backend.app.product_review import ReviewError, pending, ready
from backend.app.review_assets import ReviewVariant, edit_variants, variant_links, review_photos
from backend.app.review_data import SqlReviewStore
from test_product_review import Database, draft, row
from test_private_storage import BlobService, Queue


def proposed_variant(p, index, canonical=None):
    path = f"variants.{index}."
    fields = p.payload["fields"]
    fields[path + "title"] = {"value":"Black", "status":"review_required"} if canonical is None else {
        "value":"Black","status":"source_matched","canonical_path":f"variants.{canonical}.title"}
    fields[path + "price_amount"] = {"status":"review_required","value":"449"}
    fields[path + "currency"] = {"status":"review_required","value":"TRY"}
    fields[path + "attributes.0.value"] = {"status":"review_required","name":"Color","value":"Black"}


def variant_row(v):
    return (str(v.id),v.title,v.sku,v.price_amount,v.currency,json.dumps(v.attributes))


def image():
    data = io.BytesIO()
    Image.new("RGB",(800,600),(20,30,40)).save(data,"JPEG",exif=b"Exif\x00\x00")
    return data.getvalue()


class AssetReviewTests(unittest.TestCase):
    def test_source_index_uses_durable_title_evidence_not_display_order(self):
        p=draft()
        proposed_variant(p,3,0)
        v=ReviewVariant(uuid4(),"Black",None,None,None,{})
        links=variant_links(p,[("variants.0.title",{"variant_id":str(v.id)})])
        self.assertEqual(links,{"3":str(v.id)})
        changed,desired,_=edit_variants(p,[v],links,[{"id":v.id,"title":"Black","price_amount":"449","currency":"TRY",
                          "attributes":{"Color":"Black"}}],{3:"confirm"})
        self.assertTrue(ready(changed))
        self.assertEqual(desired[v.id].price_amount,Decimal("449"))
        self.assertEqual(p.payload["fields"]["variants.3.price_amount"]["status"],"review_required")

    def test_unpersisted_variant_can_be_added_or_dismissed_without_filling_optional_values(self):
        p=draft()
        proposed_variant(p,2)
        added,desired,links=edit_variants(p,[],{},[{"title":"Black","proposal_index":2}],{2:"confirm"})
        self.assertTrue(ready(added))
        self.assertEqual(len(desired),1)
        self.assertEqual(links,{"2":str(next(iter(desired)))})
        self.assertEqual(added.payload["editor"]["decisions"]["field:variants.2.price_amount"],"dismiss")
        dismissed,desired,_=edit_variants(p,[],{},[],{2:"dismiss"})
        self.assertTrue(ready(dismissed))
        self.assertEqual(desired,{})
        with self.assertRaises(ReviewError):
            edit_variants(p,[],{},[],{2:"confirm"})

    def test_variant_foreign_id_and_invalid_values_rejected(self):
        p=draft()
        v=ReviewVariant(uuid4(),"Black",None,None,None,{})
        for record in ({"id":uuid4(),"title":"Other"},{"id":v.id,"title":" "},
                       {"id":v.id,"title":"Black","price_amount":"3","currency":None},
                       {"id":v.id,"title":"Black","attributes":{"Color":"Black","color":"Red"}}):
            with self.subTest(record=record),self.assertRaises(ReviewError):
                edit_variants(p,[v],{},[record])
        with self.assertRaises(ReviewError):
            edit_variants(p,[v],{},[{"id":v.id,"title":"Black"}]*2)

    def test_variant_store_archives_removed_variant_and_preserves_other_id(self):
        p=draft(state="ready")
        proposed_variant(p,0,0)
        v1=ReviewVariant(uuid4(),"Black",None,None,None,{"Color":"Black"})
        v2=ReviewVariant(uuid4(),"White",None,None,None,{})
        workspace=uuid4()
        db=Database([row(p),[variant_row(v1),variant_row(v2)],
                     [("variants.0.title",json.dumps({"variant_id":str(v1.id)}))],(b"abcdefgh",)])
        result=SqlReviewStore(db).save_variants(workspace,p.id,p.revision,[{"id":v2.id,"title":"Ivory"}])
        self.assertEqual(result["state"],"needs_review")
        self.assertTrue(result["can_approve"])
        self.assertEqual(result["variants"][0]["id"],str(v2.id))
        self.assertTrue(db.committed)
        calls=db.cursor.calls
        self.assertTrue(any("archived_at=SYSUTCDATETIME()" in q and str(v1.id) in args for q,args in calls))
        self.assertTrue(any("evidence_state='rejected'" in q and str(v1.id) in args for q,args in calls))
        self.assertTrue(any("evidence_state='rejected'" in q and str(v2.id) in args for q,args in calls))
        self.assertFalse(any("release_items" in q or "DELETE FROM app.product_variants" in q for q,_ in calls))

    def test_photo_selection_resolves_only_selected_suggestions(self):
        a,b=uuid4(),uuid4()
        p=draft()
        p.payload["photo_suggestions"]=[{"status":"review_required","source_id":str(s)} for s in (a,b)]
        updated=review_photos(p,[a])
        self.assertIn("photo:1",pending(updated))
        self.assertNotIn("photo:0",pending(updated))
        self.assertTrue(ready(review_photos(updated,[a],["photo:1"])))
        with self.assertRaises(ReviewError):
            review_photos(p,[a],["photo:0"])

    def test_photo_promotion_uses_original_digest_and_sanitized_private_jpeg(self):
        p=draft()
        w,s=uuid4(),uuid4()
        p.payload["photo_suggestions"]=[{"status":"review_required","source_id":str(s)}]
        raw=image()
        digest=hashlib.sha256(raw).digest()
        meta=("original.jpg",len(raw),digest)
        service=BlobService()
        storage=PrivateStorage(Settings(azure_storage_account="example"),credential=object(),
                               blob_service=service,queue_client=Queue())
        storage.put_source(w,s,raw)
        db=Database([row(p),[],meta,row(p),meta,[],(b"abcdefgh",)])
        result=SqlReviewStore(db,storage=storage).save_photos(w,p.id,p.revision,[s])
        self.assertTrue(result["can_approve"])
        self.assertEqual(result["media"][0]["source_id"],str(s))
        self.assertNotIn("blob_key",result["media"][0])
        copies=[(key,blob) for (container,key),blob in service.files.items() if container=="catalog-media"]
        self.assertEqual(len(copies),1)
        key,blob=copies[0]
        self.assertTrue(key.startswith(f"workspaces/{w}/sources/{s}/catalog/"))
        self.assertEqual(key.rsplit("/",1)[-1],hashlib.sha256(blob.data).hexdigest()+".jpg")
        with Image.open(io.BytesIO(blob.data)) as im:
            self.assertEqual(im.format,"JPEG")
            self.assertNotIn("exif",im.info)
        self.assertEqual(service.files["source-files",source_blob_key(w,s)].data,raw)
        self.assertTrue(any("INSERT app.product_media" in q and key in args for q,args in db.cursor.calls))

    def test_missing_or_unauthorized_photo_cannot_be_read_or_written(self):
        p=draft()
        w,s=uuid4(),uuid4()
        db=Database([row(p),[],None])
        with self.assertRaises(ReviewError):
            SqlReviewStore(db).save_photos(w,p.id,p.revision,[s])
        self.assertFalse(any("INSERT app.product_media" in q for q,_ in db.cursor.calls))
        self.assertIn(str(w),db.cursor.calls[-1][1])
        db=Database([None])
        with self.assertRaises(ReviewError):
            SqlReviewStore(db).preview_photo(w,s)

    def test_reorder_and_remove_existing_media_without_blob_io(self):
        p=draft(state="ready")
        w,a,b,c=uuid4(),uuid4(),uuid4(),uuid4()
        ma,mb,mc=uuid4(),uuid4(),uuid4()
        existing=[(ma,a,"old-a",0),(mb,b,"old-b",1),(mc,c,"old-c",2)]
        meta=("file.jpg",100,b"x"*32)
        db=Database([row(p),existing,meta,meta,row(p),meta,meta,existing,(b"abcdefgh",)])
        result=SqlReviewStore(db).save_photos(w,p.id,p.revision,[b,a])
        self.assertEqual([m["id"] for m in result["media"]],[str(mb),str(ma)])
        self.assertEqual(result["state"],"needs_review")
        self.assertTrue(any("DELETE FROM app.product_media" in q and str(mc) in args for q,args in db.cursor.calls))
        self.assertFalse(any("INSERT app.product_media" in q for q,_ in db.cursor.calls))

    def test_photo_integrity_failure_does_not_attach_blob(self):
        p=draft()
        w,s=uuid4(),uuid4()
        raw=image()
        meta=("original.jpg",len(raw),b"x"*32)
        service=BlobService()
        storage=PrivateStorage(Settings(azure_storage_account="example"),credential=object(),
                               blob_service=service,queue_client=Queue())
        storage.put_source(w,s,raw)
        db=Database([row(p),[],meta])
        with self.assertRaises(ReviewError):
            SqlReviewStore(db,storage=storage).save_photos(w,p.id,p.revision,[s])
        self.assertFalse(any(container=="catalog-media" for container,_ in service.files))
        self.assertFalse(any("INSERT app.product_media" in q for q,_ in db.cursor.calls))

    def test_revision_change_during_photo_preparation_cannot_attach_stale_selection(self):
        p=draft()
        w,s=uuid4(),uuid4()
        raw=image()
        meta=("original.jpg",len(raw),hashlib.sha256(raw).digest())
        service=BlobService()
        storage=PrivateStorage(Settings(azure_storage_account="example"),credential=object(),
                               blob_service=service,queue_client=Queue())
        storage.put_source(w,s,raw)
        db=Database([row(p),[],meta,row(replace(p,revision=b"abcdefgh"))])
        with self.assertRaises(ReviewError):
            SqlReviewStore(db,storage=storage).save_photos(w,p.id,p.revision,[s])
        self.assertFalse(any("INSERT app.product_media" in q for q,_ in db.cursor.calls))
        # The immutable, content-addressed copy is reusable on a fresh save.
        self.assertEqual(sum(container=="catalog-media" for container,_ in service.files),1)

    def test_stale_revision_prevents_photo_and_variant_edits(self):
        p=draft()
        for action in ("save_photos","save_variants"):
            db=Database([row(p)])
            with self.assertRaises(ReviewError):
                getattr(SqlReviewStore(db),action)(uuid4(),p.id,b"abcdefgh",[])
            self.assertEqual(len(db.cursor.calls),1)


if __name__ == "__main__":
    unittest.main()
