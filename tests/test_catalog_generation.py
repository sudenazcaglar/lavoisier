import unittest
from dataclasses import dataclass
from uuid import uuid4

from backend.app.catalog_extraction import CatalogValidationError, build_catalog_request
from backend.app.catalog_proposals import CatalogProposal
from backend.app.catalog_generation import CatalogGenerationError, GenerationArchive, GenerationQuote, generate_catalog
from backend.app.catalog_sources import prepare_source


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int


class Ledger:
    def __init__(self, events, denied=False):
        self.events = events
        self.denied = denied
        self.reservation_id = uuid4()

    def reserve(self, **kwargs):
        self.events.append(("reserve", kwargs))
        if self.denied:
            raise PermissionError("No allowance")
        return self.reservation_id

    def finalize(self, **kwargs):
        self.events.append(("finalize", kwargs))


class Model:
    def __init__(self, events, result=None, failed=False):
        self.events = events
        self.result = result or CatalogProposal(products=[], more_products=False, notice="No product")
        self.failed = failed

    def generate_structured(self, messages, response_model, *, max_completion_tokens):
        self.events.append(("generate", max_completion_tokens))
        if self.failed:
            raise TimeoutError("Provider unavailable")
        return self.result, Usage(20, 4)


class ArchiveStorage:
    def __init__(self,events,fail=False):
        self.events=events
        self.fail=fail
        self.saved={}
    def put_generation_record(self,workspace,run,kind,data):
        self.events.append(("archive_"+kind,kind))
        if self.fail:
            raise RuntimeError("Storage unavailable")
        self.saved[kind]=data


class MeteredTests(unittest.TestCase):
    def setUp(self):
        self.request = build_catalog_request([prepare_source(uuid4(), "notes.txt", b"Mug")])
        self.ids = {"workspace_id": uuid4(), "grant_id": uuid4(), "request_key": uuid4()}
        # Fictitious unit-test rates, never a deployed price policy.
        self.quote = GenerationQuote(1_000_000, 2_000_000, 2000)
        self.events = []
        self.storage = ArchiveStorage(self.events)
        self.archive = GenerationArchive(self.storage,self.ids["workspace_id"],uuid4())

    def test_unapproved_pricing_and_denied_reservation_never_call_model(self):
        with self.assertRaises(CatalogGenerationError):
            generate_catalog(self.request, **self.ids, archive=self.archive, ledger=Ledger(self.events),
                             model=Model(self.events))
        self.assertEqual(self.events, [])
        with self.assertRaises(PermissionError):
            generate_catalog(self.request, **self.ids, archive=self.archive, ledger=Ledger(self.events, denied=True),
                             model=Model(self.events), approved_quote=self.quote)
        self.assertEqual([e[0] for e in self.events], ["reserve"])

    def test_reserve_then_generate_once_and_settle_actual_usage(self):
        ledger = Ledger(self.events)
        draft = generate_catalog(self.request, **self.ids, archive=self.archive, ledger=ledger,
                                 model=Model(self.events), approved_quote=self.quote)
        self.assertEqual(draft.products, ())
        self.assertEqual([e[0] for e in self.events], ["reserve", "generate", "archive_proposal", "finalize", "archive_validation"])
        self.assertEqual(self.events[0][1]["upper_bound_microusd"], 2000 + 4096 * 2)
        self.assertEqual(self.events[0][1]["request_key"], self.ids["request_key"])
        self.assertEqual(self.events[3][1]["reservation_id"], ledger.reservation_id)
        self.assertEqual(self.events[3][1]["actual_microusd"], 28)
        self.assertEqual(self.events[3][1]["outcome"], "settled")

    def test_provider_failure_keeps_uncertain_reservation_no_retry(self):
        with self.assertRaises(CatalogGenerationError):
            generate_catalog(self.request, **self.ids, archive=self.archive, ledger=Ledger(self.events),
                             model=Model(self.events, failed=True), approved_quote=self.quote)
        self.assertEqual([e[0] for e in self.events], ["reserve", "generate", "finalize"])
        self.assertEqual(self.events[2][1]["outcome"], "uncertain")
        self.assertIsNone(self.events[2][1]["actual_microusd"])

    def test_archive_failure_still_settles_without_a_retry(self):
        self.storage.fail=True
        with self.assertRaises(CatalogGenerationError):
            generate_catalog(self.request,**self.ids,archive=self.archive,ledger=Ledger(self.events),
                             model=Model(self.events),approved_quote=self.quote)
        self.assertEqual([e[0] for e in self.events],["reserve","generate","archive_proposal","finalize"])
        self.assertEqual(self.events[-1][1]["outcome"],"settled")

    def test_invalid_draft_still_settles_cost(self):
        result = CatalogProposal(products=[], more_products=True, notice=None)
        with self.assertRaises(CatalogValidationError):
            generate_catalog(self.request, **self.ids, archive=self.archive, ledger=Ledger(self.events),
                             model=Model(self.events, result=result), approved_quote=self.quote)
        self.assertEqual(self.events[3][1]["outcome"], "settled")
        self.assertEqual(self.events[3][1]["actual_microusd"], 28)
