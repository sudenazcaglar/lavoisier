import io
import json
import unittest
from dataclasses import replace
from uuid import uuid4

from PIL import Image
from pypdf import PdfWriter

from backend.app.catalog_coverage import evaluate_with_coverage, explicit_records
from backend.app.catalog_extraction import build_catalog_request
from backend.app.catalog_generation import GenerationArchive, GenerationQuote, generate_catalog, replay_proposal
from backend.app.catalog_proposals import CatalogProposal
from backend.app.catalog_sources import attach_pdf_layout, prepare_source
from test_catalog_generation import ArchiveStorage, Ledger, Model

# Exact cached layout and structured model proposal reported in the owner test,
# rather than hypothetical fully populated model output. The image fixture is
# synthetic; offline reconciliation uses only the saved photo reference.
LAYOUT = """<!-- PageHeader: ÜRÜN KATALOĞU -->
<!-- PageHeader: NOVA Günlük teknoloji. Hayatı kolaylaştıran üç pratik aksesuar. -->

![](figures/1.1)

# NOVA AIR 01 Kablosuz kulaklık

Bluetooth 5.3 bağlantı
Şarj kutusuyla 24 saate kadar
Dokunmatik kontrol . Siyah

899 TL

Ürün kodu: NV-001

NOVA CHARGE 02

## Hızlı şarj adaptörü

USB-C Power Delivery

20 W çıkış gücü

Beyaz . Kompakt tasarım

# 449 TL

Ürün kodu: NV-002

## NOVA LINK 03

### USB-C şarj kablosu

USB-C - USB-C bağlantı

1,5 m uzunluk . 60 W

Örgülü dış yüzey · Siyah

249 TL

Ürün kodu: NV-003

<!-- PageFooter: Örnek katalog: Marka, ürün bilgileri ve fiyatlar kurgusaldır. Kulaklık görseli yapay zekâ ile oluşturulmuştur. -->
<!-- PageNumber: 01/01 -->"""

PRODUCT = {
    "title":"NOVA AIR 01 Kablosuz kulaklık","sku":"NV-001","category":None,
    "description":"Bluetooth 5.3 bağlantı\nŞarj kutusuyla 24 saate kadar\nDokunmatik kontrol . Siyah",
    "price_amount":"899","currency":"TL",
    "attributes":[{"name":"Bluetooth","value":"5.3"},{"name":"Şarj süresi","value":"24 saat"},
                  {"name":"Kontrol","value":"Dokunmatik"},{"name":"Renk","value":"Siyah"}],
    "variants":[],"source_sections":[{"start_ref":"S1:layout-1","end_ref":"S1:layout-1",
        "start_anchor":"# NOVA AIR 01 Kablosuz kulaklık","end_anchor":"Ürün kodu: NV-001"}],
    "photo_matches":[{"source_ref":"S2:photo","observation":"Fotoğrafta siyah renkli, şarj kutusuyla birlikte kablosuz kulaklık görülüyor, katalogdaki NOVA AIR 01 ile uyumlu."}],
    "review_notes":["Ürün görseli katalogda belirtilen siyah renkli kablosuz kulaklıkla uyumlu."]
}

def make_request(layout=LAYOUT, limit=3):
    b=io.BytesIO(); w=PdfWriter(); w.add_blank_page(100,100); w.write(b)
    pdf=attach_pdf_layout(prepare_source(uuid4(),"catalog.pdf",b.getvalue()),
                          ({"kind":"document","markdown":layout,"startPageNumber":1,"endPageNumber":1},))
    image=io.BytesIO(); Image.new("RGB",(40,40),"black").save(image,"PNG")
    photo=prepare_source(uuid4(),"photo.png",image.getvalue())
    return build_catalog_request([pdf,photo],product_limit=limit)

def model_proposal(products=(PRODUCT,)):
    return CatalogProposal.model_validate({"products":list(products),"more_products":False,"notice":None})


class CoverageTests(unittest.TestCase):
    def test_actual_omission_recovers_two_explicit_records_without_model_call(self):
        req=make_request()
        draft=evaluate_with_coverage(req,model_proposal())
        self.assertEqual([(d.product.sku,d.product.price_amount,d.product.currency) for d in draft.products],
                         [("NV-001","899","TRY"),("NV-002","449","TRY"),("NV-003","249","TRY")])
        self.assertEqual([d.product.category for d in draft.products],[None,"Hızlı şarj adaptörü","USB-C şarj kablosu"])
        self.assertIn("20 W",draft.products[1].product.description)
        self.assertIn("1,5 m",draft.products[2].product.description)
        self.assertIn("60 W",draft.products[2].product.description)
        self.assertEqual([len(d.review_payload["photo_suggestions"]) for d in draft.products],[1,0,0])
        self.assertEqual([d.review_payload["proposal_index"] for d in draft.products],[0,1,2])
        self.assertEqual(draft.products[0].review_payload["fields"]["attributes.1.value"]["status"],"review_required")
        self.assertTrue(all(d.review_state=="needs_review" for d in draft.products))
        self.assertTrue(all(d.evidence for d in draft.products))
        self.assertEqual(draft.validation_report["coverage"]["recovered_count"],2)
        self.assertEqual(draft.validation_report["coverage"]["unresolved_count"],0)
        self.assertIn("no photo",req.messages[0]["content"])
        hints=json.loads(req.messages[-1]["content"][-1]["text"])
        self.assertEqual(hints["distinct_code_count"],3)

    def test_scope_cannot_use_price_from_omitted_record(self):
        req=make_request()
        bad={**PRODUCT,"price_amount":"449","source_sections":[{**PRODUCT["source_sections"][0],"end_anchor":"Ürün kodu: NV-002"}]}
        draft=evaluate_with_coverage(req,model_proposal((bad,)))
        report=draft.validation_report["products"][0]
        self.assertIn("section_contains_other_explicit_product_code",report["section_issues"])
        self.assertEqual([(d.product.sku,d.product.price_amount) for d in draft.products],
                         [("NV-001","899"),("NV-002","449"),("NV-003","249")])
        self.assertFalse(report["draft_created"])
        self.assertEqual(report["reason"],"explicit_source_identity_requires_review")

    def test_explicit_quota_is_preserved_even_if_source_has_more(self):
        draft=evaluate_with_coverage(make_request(limit=2),model_proposal())
        self.assertEqual(len(draft.products),2)
        self.assertEqual(draft.validation_report["coverage"]["unresolved_count"],1)
        self.assertIn("outside_product_limit",[x["status"] for x in draft.validation_report["coverage"]["records"]])
        self.assertTrue(draft.validation_report["more_products"])

    def test_code_first_or_repeated_identifiers_are_not_inferred(self):
        layout="SKU: A1\n# Product A\n10 USD\nSKU: B2\n# Product B\n20 USD"
        req=make_request(layout)
        self.assertTrue(all(r.candidate is None for r in explicit_records(req.references)))
        draft=evaluate_with_coverage(req,model_proposal(()))
        self.assertEqual(len(draft.products),0)
        self.assertEqual(draft.validation_report["coverage"]["unresolved_count"],2)
        duplicate=make_request("# Item A\n10 USD\nSKU: A1\n# Item B\n20 USD\nSKU: A1")
        draft=evaluate_with_coverage(duplicate,model_proposal(()))
        self.assertEqual(len(draft.products),0)
        self.assertEqual(draft.validation_report["coverage"]["unresolved_count"],1)

    def test_existing_text_product_without_sku_is_not_duplicated(self):
        req=make_request()
        result=model_proposal(({**PRODUCT,"sku":None},))
        draft=evaluate_with_coverage(req,result)
        self.assertEqual(len(draft.products),3)
        self.assertEqual(sum(d.product.title==PRODUCT["title"] for d in draft.products),1)
        self.assertEqual(draft.validation_report["coverage"]["unresolved_count"],1)

    def test_old_archived_report_replays_unchanged_and_upgrade_is_explicit(self):
        req=make_request()
        events=[]; storage=ArchiveStorage(events); workspace,run=uuid4(),uuid4()
        draft=generate_catalog(req,workspace_id=workspace,grant_id=uuid4(),request_key=uuid4(),ledger=Ledger(events),
            model=Model(events,result=model_proposal()),archive=GenerationArchive(storage,workspace,run),
            approved_quote=GenerationQuote(100,100,10000))
        self.assertEqual([e[0] for e in events].count("generate"),1)
        self.assertEqual(replay_proposal(storage.saved["proposal"],req),draft)
        new=json.loads(storage.saved["proposal"])
        self.assertEqual(len(new["proposal"]["products"]),1)
        self.assertEqual(new["validator_version"],2)
        del new["validator_version"]
        old=json.dumps(new).encode()
        self.assertEqual(len(replay_proposal(old,req).products),1)
        self.assertEqual(replay_proposal(old,req).validation_report["version"],1)
        self.assertEqual(replay_proposal(old,req,use_current_validator=True),draft)


if __name__=="__main__":
    unittest.main()
