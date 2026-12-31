import io
import unittest
from uuid import uuid4

from PIL import Image
from pypdf import PdfWriter

from backend.app.catalog_extraction import (
    CatalogResponse, CatalogValidationError, build_catalog_request,
    reconcile_catalog_response, validate_catalog_response,
)
from backend.app.catalog_sources import prepare_source, attach_pdf_layout


def candidate(title, ref, excerpt, **changes):
    return dict(title=title, sku=None, category=None, description=None,
                price_amount=None, currency=None, attributes=[], variants=[],
                evidence=[dict(field_path="title", source_ref=ref, excerpt=excerpt)],
                review_notes=[]) | changes


def response(*products, more=False):
    return CatalogResponse.model_validate(dict(products=list(products), more_products=more, notice=None))


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        writer = PdfWriter()
        writer.add_blank_page(100, 100)
        buf = io.BytesIO()
        writer.write(buf)
        pdf = prepare_source(uuid4(), "catalog.pdf", buf.getvalue())
        self.pdf = attach_pdf_layout(pdf, (dict(kind="document", startPageNumber=1, endPageNumber=1,
                                                markdown="Headset A\n900 TL\nCode: AA-01\nBlue\nCable B\n300 TL\nAdapter C\n500 TL"),))
        img = io.BytesIO()
        Image.new("RGB", (40, 40), "blue").save(img, "PNG")
        self.photo = prepare_source(uuid4(), "photo.png", img.getvalue())
        self.request = build_catalog_request([self.pdf, self.photo], product_limit=3)

    def test_three_catalog_products_preferred_over_extra_photo_without_merging(self):
        r = response(candidate("Photo-only accessory", "S2:photo", "Blue product"),
                     candidate("Headset A", "S1:layout-1", "Headset A"),
                     candidate("Cable B", "S1:layout-1", "Cable B"),
                     candidate("Adapter C", "S1:layout-1", "Adapter C"), more=True)
        with self.assertRaises(CatalogValidationError):
            validate_catalog_response(self.request, r)
        repaired = reconcile_catalog_response(self.request, r)
        self.assertEqual([d.product.title for d in repaired.products], ["Headset A", "Cable B", "Adapter C"])
        self.assertIn("Product limit reached", repaired.notice)
        self.assertTrue(all(d.review_state == "needs_review" for d in repaired.products))

    def test_bad_optional_fields_do_not_destroy_good_draft_and_price_kept(self):
        p = candidate("Headset A", "S1:layout-1", "Headset A")
        p.update(sku="AA-01", price_amount="900", currency="TRY",
                 category="Unsupported category", attributes=[dict(name="Battery", value="30 hours"),
                                                              dict(name="Color", value="Blue")])
        p["evidence"].extend([
            dict(field_path="sku", source_ref="S1:layout-1", excerpt="AA-01"),
            dict(field_path="price_amount", source_ref="S1:layout-1", excerpt="900 TL"),
            dict(field_path="currency", source_ref="S1:layout-1", excerpt="900 TL"),
            dict(field_path="attributes.0.value", source_ref="S1:layout-1", excerpt="30 hours"),
            dict(field_path="attributes.1.value", source_ref="S1:layout-1", excerpt="Blue"),
        ])
        result = reconcile_catalog_response(self.request, response(p)).products[0]
        self.assertEqual(result.product.sku, "AA-01")
        self.assertEqual((result.product.price_amount, result.product.currency), ("900", "TRY"))
        self.assertIsNone(result.product.category)
        self.assertEqual([a.value for a in result.product.attributes], ["Blue"])
        self.assertIn("attributes.0.value", [e.field_path for e in result.evidence])
        self.assertNotIn("attributes.1.value", [e.field_path for e in result.evidence])
        self.assertTrue(result.product.review_notes)

    def test_unsupported_price_pair_removed_without_inventing_currency(self):
        p = candidate("Headset A", "S1:layout-1", "Headset A")
        p.update(price_amount="900", currency="EUR")
        p["evidence"].extend([dict(field_path="price_amount", source_ref="S1:layout-1", excerpt="900 TL"),
                              dict(field_path="currency", source_ref="S1:layout-1", excerpt="900 TL")])
        result = reconcile_catalog_response(self.request, response(p)).products[0]
        self.assertIsNone(result.product.price_amount)
        self.assertIsNone(result.product.currency)
        self.assertEqual([e.field_path for e in result.evidence], ["title"])

    def test_missing_title_drops_candidate_and_all_invalid_still_rejected(self):
        invalid = candidate("Fabricated", "S99:fake", "Fabricated")
        good = candidate("Cable B", "S1:layout-1", "Cable B")
        result = reconcile_catalog_response(self.request, response(invalid, good))
        self.assertEqual([p.product.title for p in result.products], ["Cable B"])
        with self.assertRaises(CatalogValidationError):
            reconcile_catalog_response(self.request, response(invalid))

    def test_metered_generation_reconciles_without_a_second_request(self):
        from backend.app.catalog_generation import GenerationArchive, GenerationQuote, generate_catalog
        from backend.app.catalog_proposals import CatalogProposal
        from test_catalog_generation import ArchiveStorage, Ledger, Model
        p = dict(title="Headset A",sku="UNSUPPORTED",category=None,description=None,price_amount=None,currency=None,
                 attributes=[],variants=[],source_sections=[dict(start_ref="S1:layout-1",end_ref="S1:layout-1",
                     start_anchor="Headset A",end_anchor="Blue")],photo_matches=[],review_notes=[])
        r=CatalogProposal.model_validate(dict(products=[p],more_products=False,notice=None))
        events=[]; w=uuid4()
        result=generate_catalog(self.request,workspace_id=w,grant_id=uuid4(),request_key=uuid4(),
                                archive=GenerationArchive(ArchiveStorage(events),w,uuid4()),
                                ledger=Ledger(events),model=Model(events,result=r),
                                approved_quote=GenerationQuote(100,100,2000))
        self.assertEqual(len(result.products),1)
        self.assertIsNone(result.products[0].product.sku)
        self.assertEqual([e[0] for e in events],["reserve","generate","archive_proposal","finalize","archive_validation"])
        self.assertEqual(events[3][1]["outcome"],"settled")

    def test_variant_indices_repaired_and_visual_observation_stays_proposed(self):
        p = candidate("Headset A", "S1:layout-1", "Headset A")
        p["variants"] = [dict(title="Unsupported variant", sku=None, price_amount=None, currency=None, attributes=[]),
                         dict(title="Blue variant", sku=None, price_amount=None, currency=None,
                              attributes=[dict(name="Color", value="Blue")])]
        p["evidence"].extend([
            dict(field_path="variants.1.title", source_ref="S2:photo", excerpt="Blue product"),
            dict(field_path="variants.1.attributes.0.value", source_ref="S2:photo", excerpt="Blue product")])
        result = reconcile_catalog_response(self.request, response(p)).products[0]
        self.assertEqual([v.title for v in result.product.variants], ["Blue variant"])
        self.assertEqual([e.field_path for e in result.evidence if e.evidence_type=="visual_observation"],
                         ["variants.0.title","variants.0.attributes.0.value"])
        self.assertTrue(all(e.evidence_state=="proposed" for e in result.evidence))


if __name__ == "__main__":
    unittest.main()
