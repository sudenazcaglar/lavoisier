from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
import json
import unittest
from uuid import uuid4

from backend.app.product_review import ReviewError, ReviewProduct, edit_product, pending, ready, editor_view
from backend.app.review_data import SqlReviewStore


def draft(**kwargs):
    data = dict(id=uuid4(), revision=b"12345678", state="needs_review",
                title="NOVA AIR 01", sku=None, category=None, description=None,
                price_amount=None, currency=None, attributes={},
                payload={"version": 2, "fields": {"title": {"value": "NOVA AIR 01", "status": "source_matched"},
                    "category": {"value": None, "status": "unknown"}}, "section_issues": [], "photo_suggestions": []})
    return ReviewProduct(**{**data, **kwargs})


def row(p):
    return (str(p.id), p.revision, p.state, p.title,p.sku,p.category,p.description,
            p.price_amount,p.currency,json.dumps(p.attributes),json.dumps(p.payload))


class Cursor:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def execute(self, sql, *params):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return next(self.responses)

    def fetchall(self):
        return next(self.responses)


class Database:
    def __init__(self, responses):
        self.cursor = Cursor(responses)
        self.committed = False

    @contextmanager
    def session(self, *, transactional=False):
        yield self.cursor
        self.committed = transactional


class ReviewTests(unittest.TestCase):
    def test_catalog_cover_is_workspace_scoped_and_optional(self):
        workspace, source = uuid4(), uuid4()
        first, second = draft(), draft()
        db = Database([[row(first)+(str(source),), row(second)+(None,)]])
        result = SqlReviewStore(db).list_products(workspace)
        self.assertEqual(result[0]["cover_source_id"], str(source))
        self.assertIsNone(result[1]["cover_source_id"])
        sql, params = db.cursor.calls[0]
        self.assertIn("m.workspace_id=p.workspace_id", sql)
        self.assertIn("s.workspace_id=m.workspace_id", sql)
        self.assertIn("p.workspace_id=?", sql)
        self.assertEqual(params, (str(workspace), 0, 100))

    def test_optional_fields_and_noop(self):
        p = draft()
        self.assertTrue(ready(p))
        self.assertIs(edit_product(p, fields={"title": p.title}), p)
        with self.assertRaises(ReviewError):
            edit_product(p, fields={"title": " "})

    def test_price_pair_no_float_or_implicit_currency(self):
        p = draft()
        for fields in ({"price_amount": "99"}, {"price_amount": "1,000", "currency": "TRY"},
                       {"price_amount": "-1", "currency": "TRY"}, {"price_amount": "1.12345", "currency": "TRY"},
                       {"price_amount": "99", "currency": "XYZ"}, {"price_amount": 1.5, "currency": "TRY"}):
            with self.subTest(fields=fields), self.assertRaises(ReviewError):
                edit_product(p, fields=fields)
        result = edit_product(p, fields={"price_amount": "899.0000", "currency": "TRY"})
        self.assertEqual(result.price_amount, Decimal("899"))
        self.assertTrue(ready(result))
        self.assertIsNone(edit_product(result, fields={"price_amount": None, "currency": None}).price_amount)

    def test_source_proposal_preserved_until_explicit_confirmation(self):
        p = draft()
        p.payload["fields"]["attributes.1.value"] = {"name":"Battery", "value":"24 hours", "status":"review_required"}
        p.payload["photo_suggestions"] = [{"status":"review_required","source_id":str(uuid4())}]
        self.assertFalse(ready(p))
        edited = edit_product(p, attributes={"Battery":"Up to 24 hours"})
        self.assertFalse(ready(edited))
        self.assertEqual(edited.payload["fields"], p.payload["fields"])
        with self.assertRaises(ReviewError):
            edit_product(edited, decisions={"photo:0":"confirm"})
        outcome = edit_product(edited, decisions={"field:attributes.1.value":"confirm","photo:0":"dismiss"})
        self.assertTrue(ready(outcome))
        self.assertEqual(editor_view(outcome)["field_statuses"]["attribute:Battery"],"manual")
        self.assertEqual(outcome.attributes["Battery"],"Up to 24 hours")
        self.assertNotIn("editor",p.payload)

    def test_optional_unverified_suggestion_can_be_omitted(self):
        p = draft()
        p.payload["fields"]["category"] = {"status":"review_required","value":"Electronics"}
        self.assertFalse(ready(p))
        with self.assertRaises(ReviewError):
            edit_product(p, decisions={"field:category":"confirm"})
        outcome = edit_product(p, decisions={"field:category":"dismiss"})
        self.assertTrue(ready(outcome))
        self.assertIsNone(outcome.category)
        self.assertEqual(editor_view(outcome)["field_statuses"]["category"],"unknown")

    def test_legacy_and_section_issues_not_silently_approved(self):
        legacy=draft(payload={})
        self.assertIn("legacy",pending(legacy))
        self.assertFalse(ready(legacy))
        self.assertTrue(ready(edit_product(legacy,decisions={"legacy":"confirm"})))
        p=draft()
        p.payload["section_issues"]=["ambiguous_section"]
        self.assertFalse(ready(p))
        self.assertTrue(ready(edit_product(p,decisions={"sections":"confirm"})))

    def test_approved_product_changes_require_reapproval(self):
        p=draft(state="ready")
        self.assertEqual(edit_product(p,fields={"description":"New"}).state,"needs_review")
        self.assertEqual(edit_product(p,fields={"title":p.title}).state,"ready")
        with self.assertRaises(ReviewError):
            edit_product(replace(p,state="archived"),fields={"title":"Other"})
        with self.assertRaises(ReviewError):
            edit_product(p,attributes={"Color":"Black","color":"Grey"})

    def test_save_scopes_revision_and_invalidates_stale_evidence(self):
        workspace=uuid4()
        product=draft(attributes={"Color":"Black"})
        db=Database([row(product),(b"abcdefgh",)])
        result=SqlReviewStore(db).save(workspace,product.id,product.revision,
            fields={"title":"New title"},attributes={"Color":"Gray"})
        self.assertTrue(db.committed)
        self.assertEqual(result["revision"],b"abcdefgh".hex())
        self.assertEqual(result["field_statuses"]["title"],"manual")
        for sql,params in db.cursor.calls:
            self.assertIn("workspace_id=?",sql)
            self.assertIn(str(workspace),params)
            self.assertIn(str(product.id),params)
        self.assertTrue(any("attribute_name" in q for q,_ in db.cursor.calls))
        self.assertFalse(any("release_items" in q or "showroom_releases" in q for q,_ in db.cursor.calls))

    def test_details_read_workspace_scoped_metadata_without_blob_keys(self):
        w=uuid4()
        p=draft()
        sid,vid,mid,eid=[uuid4() for _ in range(4)]
        db=Database([row(p),[(vid,"Black",None,None,None,"{}")],[],
            [(mid,sid,None,0,"product.jpg")],
            [(eid,"title","NOVA AIR 01",1,"{}","proposed",sid,"catalog.pdf","pdf")]])
        result=SqlReviewStore(db).get_product(w,p.id)
        self.assertEqual(result["media"][0]["id"],str(mid))
        self.assertEqual(result["variants"][0]["title"],"Black")
        self.assertEqual(result["evidence"][0]["excerpt"],"NOVA AIR 01")
        for query,params in db.cursor.calls:
            self.assertIn(str(w),params)
            self.assertIn(str(p.id),params)
            self.assertNotIn("blob_key",query)
        self.assertTrue(db.committed)

    def test_stale_update_cannot_write(self):
        p=draft()
        db=Database([row(p)])
        with self.assertRaises(ReviewError):
            SqlReviewStore(db).save(uuid4(),p.id,b"abcdefgh",fields={"title":"Overwritten"})
        self.assertEqual(len(db.cursor.calls),1)
        self.assertFalse(db.committed)

    def test_bulk_approval_skips_stale_unresolved_or_other_workspace(self):
        products=[draft(),draft(payload={}),draft(revision=b"abcdefgh"),draft(state="ready"),draft()]
        pairs={p.id:b"12345678" for p in products}
        expected=["approved","needs_review","changed","already_approved","not_found"]
        responses=[]
        for p in sorted(products,key=lambda p:str(p.id)):
            responses.append(None if p.id==products[-1].id else row(p))
            if p.id==products[0].id:
                responses.append((b"abcdefgh",))
        db=Database(responses)
        result=SqlReviewStore(db).approve_ready(uuid4(),pairs)
        self.assertEqual(result,{str(p.id):status for p,status in zip(products,expected)})
        self.assertEqual(sum("UPDATE app.products" in sql for sql,_ in db.cursor.calls),1)
        self.assertTrue(db.committed)


if __name__ == "__main__":
    unittest.main()
