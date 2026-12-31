import io
import json
import unittest
from dataclasses import replace
from uuid import uuid4
from PIL import Image
from pypdf import PdfWriter

from backend.app.catalog_extraction import build_catalog_request, CatalogValidationError
from backend.app.catalog_generation import GenerationArchive, GenerationQuote, generate_catalog, replay_proposal
from backend.app.catalog_proposals import CatalogProposal, evaluate_proposal
from backend.app.catalog_sources import prepare_source, attach_pdf_layout
from test_catalog_generation import ArchiveStorage, Ledger, Model


def section(start,end,start_ref="S1:layout-1",end_ref=None):
    return dict(start_ref=start_ref,end_ref=end_ref or start_ref,start_anchor=start,end_anchor=end)


def product(title,sku,start,end,amount,currency="TRY",attributes=(),photos=()):
    return dict(title=title,sku=sku,category=None,description=None,price_amount=amount,currency=currency,
                attributes=[dict(name=n,value=v) for n,v in attributes],variants=[],
                source_sections=[section(start,end)],photo_matches=list(photos),review_notes=[])


def proposal(*products):
    return CatalogProposal.model_validate(dict(products=list(products),more_products=False,notice=None))


class ProposalTests(unittest.TestCase):
    def setUp(self):
        w=PdfWriter(); w.add_blank_page(100,100); b=io.BytesIO(); w.write(b)
        raw=prepare_source(uuid4(),"sample.pdf",b.getvalue())
        markdown="""# SAMPLE CATALOG
## Headset H
Bluetooth 5.3
Black
899 TL
Code: H-01
## Charger C
20W
White
449 TL
Code: C-02
## Cable L
1,5 m
60 W
249 TL
Code: L-03
"""
        self.pdf=attach_pdf_layout(raw,({"kind":"document","markdown":markdown,"startPageNumber":1,"endPageNumber":1},))
        b=io.BytesIO();Image.new("RGB",(40,40),"black").save(b,"PNG")
        self.photo=prepare_source(uuid4(),"sample.png",b.getvalue())
        self.request=build_catalog_request([self.pdf,self.photo],product_limit=3)
        self.p1=product("Headset H","H-01","Headset H","Code: H-01","899","TL",
                        [("Connection","Bluetooth 5.3"),("Color","Black")],
                        [dict(source_ref="S2:photo",observation="Black headset shape")])
        self.p2=product("Charger C","C-02","Charger C","Code: C-02","449",attributes=[("Power","20 W"),("Color","White")])
        self.p3=product("Cable L","L-03","Cable L","Code: L-03","249",attributes=[("Length","1,5 m"),("Power","60 W")])

    def test_three_product_sections_keep_prices_attributes_and_separate_photo(self):
        draft=evaluate_proposal(self.request,proposal(self.p1,self.p2,self.p3))
        self.assertEqual([(d.product.sku,d.product.price_amount,d.product.currency) for d in draft.products],
                         [("H-01","899","TRY"),("C-02","449","TRY"),("L-03","249","TRY")])
        self.assertEqual([a.value for a in draft.products[1].product.attributes],["20 W","White"])
        self.assertEqual(draft.products[2].product.attributes[0].value,"1.5 m")
        self.assertEqual(draft.products[0].review_payload["photo_suggestions"][0]["source_id"],str(self.photo.source_id))
        self.assertEqual(draft.products[0].review_payload["photo_suggestions"][0]["status"],"review_required")
        self.assertFalse(any(e.evidence_type=="visual_observation" for d in draft.products for e in d.evidence))
        self.assertEqual(draft.products[1].review_payload["photo_suggestions"],[])
        self.assertTrue(all(d.review_state=="needs_review" for d in draft.products))

    def test_wrong_neighbor_price_and_inferred_description_stay_as_proposals(self):
        wrong=dict(self.p1,price_amount="449",description="A luxurious premium headset")
        draft=evaluate_proposal(self.request,proposal(wrong,self.p2,self.p3))
        p=draft.products[0]
        self.assertIsNone(p.product.price_amount)
        self.assertIsNone(p.product.description)
        self.assertEqual(p.review_payload["fields"]["price_amount"]["value"],"449")
        self.assertEqual(p.review_payload["fields"]["price_amount"]["reason"],"price_pair_not_found")
        self.assertEqual(p.review_payload["fields"]["description"]["status"],"review_required")
        self.assertEqual(p.review_payload["fields"]["category"]["status"],"unknown")
        self.assertEqual(draft.products[1].product.price_amount,"449")

    def test_cross_product_scope_and_ambiguous_photo_not_accepted_as_certainty(self):
        bad=dict(self.p1,source_sections=[section("Headset H","Code: C-02")])
        p2=dict(self.p2,photo_matches=self.p1["photo_matches"])
        draft=evaluate_proposal(self.request,proposal(bad,p2,self.p3))
        self.assertEqual({d.product.sku for d in draft.products},{"C-02","L-03"})
        r=next(p for p in draft.validation_report["products"] if p["proposal_index"]==0)
        self.assertIn("section_contains_other_product",r["section_issues"])
        self.assertEqual(r["photo_suggestions"][0]["reason"],"ambiguous_photo_match")

    def test_conflicting_price_requires_review(self):
        source=prepare_source(uuid4(),"catalog.txt",b"Headset H\n899 TL\n799 TL\nCode: H-01")
        request=build_catalog_request([source])
        p=dict(self.p1,source_sections=[section("Headset H","Code: H-01","S1:line-1","S1:line-4")],photo_matches=[])
        d=evaluate_proposal(request,proposal(p)).products[0]
        self.assertIsNone(d.product.price_amount)
        self.assertEqual(d.review_payload["fields"]["price_amount"]["reason"],"ambiguous_value")

    def test_spreadsheet_atomic_row_and_text_multi_line(self):
        source=prepare_source(uuid4(),"catalog.csv",b"SKU,Title,Price,Currency,Color\nM-01,Mug,12.5,USD,Blue")
        request=build_catalog_request([source])
        p=product("Mug","M-01","M-01","Blue","12.5","USD",[("Color","Blue")])
        p["source_sections"]=[section("M-01","Blue","S1:row-2")]
        d=evaluate_proposal(request,proposal(p)).products[0]
        self.assertEqual(d.product.price_amount,"12.5")
        self.assertEqual(d.product.attributes[0].value,"Blue")

    def test_archive_then_local_replay_and_changed_manifest_denied(self):
        events=[]; storage=ArchiveStorage(events); w,run=uuid4(),uuid4()
        result=proposal(self.p1,self.p2,self.p3)
        draft=generate_catalog(self.request,workspace_id=w,grant_id=uuid4(),request_key=uuid4(),
                               ledger=Ledger(events),model=Model(events,result=result),archive=GenerationArchive(storage,w,run),
                               approved_quote=GenerationQuote(100,100,10000))
        self.assertEqual([e[0] for e in events],["reserve","generate","archive_proposal","finalize","archive_validation"])
        saved=json.loads(storage.saved["proposal"])
        self.assertEqual(saved["proposal"],result.model_dump(mode="json"))
        self.assertNotIn("data:image",storage.saved["proposal"].decode())
        self.assertEqual(replay_proposal(storage.saved["proposal"],self.request),draft)
        changed=build_catalog_request([replace(self.pdf,sha256="0"*64),self.photo],product_limit=3)
        with self.assertRaises(CatalogValidationError):
            replay_proposal(storage.saved["proposal"],changed)

    def test_schema_with_required_fields_only(self):
        schema=CatalogProposal.model_json_schema()
        for definition in [schema,*schema["$defs"].values()]:
            self.assertFalse(definition["additionalProperties"])
            self.assertEqual(set(definition["required"]),set(definition["properties"]))


if __name__=="__main__":
    unittest.main()
