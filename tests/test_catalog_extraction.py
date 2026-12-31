import io
import unittest
from uuid import uuid4

from PIL import Image
from pypdf import PdfWriter

from backend.app.catalog_extraction import (
    CatalogResponse, CatalogValidationError, build_catalog_request, validate_catalog_response,
)
from backend.app.catalog_sources import SourceValidationError, attach_pdf_layout, prepare_source


def candidate(**changes):
    return {
        "title": "Ceramic mug", "sku": "MUG-001", "category": None,
        "description": None, "price_amount": None, "currency": None,
        "attributes": [], "variants": [],
        "evidence": [
            {"field_path": "title", "source_ref": "S1:line-1", "excerpt": "Ceramic mug"},
            {"field_path": "sku", "source_ref": "S1:line-1", "excerpt": "MUG-001"},
        ], "review_notes": [], **changes,
    }


def response(product=None, *, more=False):
    return CatalogResponse.model_validate({
        "products": [] if product is None else [product], "more_products": more, "notice": None,
    })


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.source = prepare_source(uuid4(), "supplier.txt", b"MUG-001 Ceramic mug\nPrice: 12.50 USD\nColor: Blue")
        self.request = build_catalog_request([self.source])

    def test_known_fields_keep_exact_sources_and_unknowns_remain_null(self):
        product = candidate()
        product["attributes"] = [{"name": "Color", "value": "Blue"}]
        product["evidence"].append({"field_path": "attributes.0.value", "source_ref": "S1:line-3", "excerpt": "Blue"})
        draft = validate_catalog_response(self.request, response(product)).products[0]
        self.assertIsNone(draft.product.price_amount)
        self.assertEqual(draft.review_state, "needs_review")
        self.assertEqual(draft.evidence[-1].source_id, self.source.source_id)
        self.assertEqual(draft.evidence[-1].locator, {"line": 3})
        self.assertEqual(draft.evidence[-1].evidence_type, "source_text_match")
        self.assertEqual(draft.evidence[-1].evidence_state, "proposed")

    def test_price_requires_value_and_explicit_currency_evidence(self):
        product = candidate(price_amount="12.50", currency="USD")
        product["evidence"].extend([
            {"field_path": "price_amount", "source_ref": "S1:line-2", "excerpt": "12.50 USD"},
            {"field_path": "currency", "source_ref": "S1:line-2", "excerpt": "12.50 USD"},
        ])
        self.assertEqual(validate_catalog_response(self.request, response(product)).products[0].product.price_amount, "12.50")
        for price, currency in (("99.00", "USD"), ("12.50", "EUR"), ("12.50", None)):
            with self.subTest(price=price, currency=currency), self.assertRaises(CatalogValidationError):
                validate_catalog_response(self.request, response({**product, "price_amount": price, "currency": currency}))

    def test_reject_fabricated_reference_excerpt_or_fact_and_missing_evidence(self):
        for product in (
            candidate(sku="MUG-00"),
            candidate(sku="MUG-999"),
            candidate(evidence=[{"field_path": "title", "source_ref": "S2:line-1", "excerpt": "Ceramic mug"}]),
            candidate(evidence=[{"field_path": "title", "source_ref": "S1:line-1", "excerpt": "Nonexistent text"}]),
            candidate(evidence=[{"field_path": "title", "source_ref": "S1:line-1", "excerpt": "Ceramic mug"}]),
        ):
            with self.assertRaises(CatalogValidationError):
                validate_catalog_response(self.request, response(product))

    def test_image_observations_are_explicitly_unverified(self):
        image = io.BytesIO()
        Image.new("RGB", (32, 32), "blue").save(image, "PNG")
        source = prepare_source(uuid4(), "photo.png", image.getvalue())
        request = build_catalog_request([source])
        self.assertEqual(request.messages[1]["content"][1]["type"], "image_url")
        self.assertTrue(request.messages[1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        product = candidate(sku=None, evidence=[
            {"field_path": "title", "source_ref": "S1:photo", "excerpt": "A blue mug with a handle"},
        ])
        draft = validate_catalog_response(request, response(product)).products[0]
        self.assertEqual(draft.evidence[0].evidence_type, "visual_observation")
        self.assertEqual(draft.evidence[0].evidence_state, "proposed")

    def test_parallel_sources_preserve_id_and_pdf_page_range(self):
        writer = PdfWriter()
        writer.add_blank_page(100, 100)
        buffer = io.BytesIO()
        writer.write(buffer)
        pdf = prepare_source(uuid4(), "catalog.pdf", buffer.getvalue())
        with self.assertRaises(SourceValidationError):
            build_catalog_request([pdf])
        ready = attach_pdf_layout(pdf, ({"kind": "document", "markdown": "Material: ceramic",
                                         "startPageNumber": 1, "endPageNumber": 1},))
        req = build_catalog_request([self.source, ready])
        product = candidate(attributes=[{"name": "Material", "value": "ceramic"}])
        product["evidence"].append({"field_path": "attributes.0.value", "source_ref": "S2:layout-1", "excerpt": "ceramic"})
        evidence = validate_catalog_response(req, response(product)).products[0].evidence[-1]
        self.assertEqual(evidence.source_id, pdf.source_id)
        self.assertEqual(evidence.page_number, 1)

    def test_nonproduct_and_overflow_are_distinct(self):
        self.assertEqual(validate_catalog_response(self.request, response()).products, ())
        with self.assertRaises(CatalogValidationError):
            validate_catalog_response(self.request, response(more=True))

    def test_strict_provider_schema_uses_supported_required_fields(self):
        schema = CatalogResponse.model_json_schema()
        for definition in [schema, *schema["$defs"].values()]:
            self.assertFalse(definition["additionalProperties"])
            self.assertEqual(set(definition["required"]), set(definition["properties"]))


if __name__ == "__main__":
    unittest.main()
