"""Grounded action and metering contract tests; all providers are offline fakes."""
import json
from dataclasses import dataclass
import unittest
from uuid import UUID, uuid4

from backend.app.access import SessionIdentity
from backend.app.catalog_generation import GenerationQuote
from backend.app.showroom_assistant import (
    AssistantError, AssistantPlan, MAX_COMPLETION_TOKENS, MAX_CATALOG_BYTES,
    prepare_assistant_context, resolve_assistant_plan, run_assistant, ask_saved_showroom,
)


@dataclass
class ModelUsage:
    input_tokens: int
    output_tokens: int


def plan(**changes):
    return AssistantPlan.model_validate({
        "language":"en","intent":"find","scope":"all","selected_refs":[],"required_terms":[],
        "price":None,"order":"collection","facts":[],"quantities":[],"clarification":None,**changes
    })


def budget(maximum=None, currency=None, *, inclusive=True, minimum=None, min_inclusive=True):
    return {"minimum":minimum,"maximum":maximum,"include_minimum":min_inclusive,
            "include_maximum":inclusive,"currency":currency}


def product(title, sku, price=None, currency=None, **fields):
    return {"id":str(uuid4()),"title":title,"sku":sku,"category":None,"description":None,
            "price_amount":price,"currency":currency,"attributes":{},"variants":[],"photos":[],**fields}


class Ledger:
    def __init__(self,events,denied=False,finalize_fails=False):
        self.events=events;self.denied=denied;self.finalize_fails=finalize_fails
        self.reservation_id=uuid4();self.keys=set()

    def reserve_assistant(self,**kwargs):
        self.events.append(("reserve_assistant",kwargs))
        if self.denied or kwargs["request_key"] in self.keys:
            raise PermissionError("No assistant allowance")
        self.keys.add(kwargs["request_key"])
        return self.reservation_id

    def finalize(self,**kwargs):
        self.events.append(("finalize",kwargs))
        if self.finalize_fails:
            raise RuntimeError("Database unavailable")


class Model:
    def __init__(self,events,proposal,fail=False,usage=None):
        self.events=events;self.proposal=proposal;self.fail=fail;self.usage=usage or ModelUsage(200,40)

    def generate_structured(self,messages,response_model,*,max_completion_tokens):
        self.events.append(("generate",max_completion_tokens))
        assert response_model is AssistantPlan
        assert messages[0]["role"]=="system"
        if self.fail:
            raise TimeoutError("Provider unavailable")
        return self.proposal,self.usage


class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.release_id=uuid4()
        self.products=[
            product("Wireless earbuds","NV-001","899.0000","TRY",category="Audio",
                    description="Up to 24 hours with the charging case.",attributes={"Color":"Black","Bluetooth":"5.3"},
                    variants=[{"title":"White","sku":"NV-001-W","price_amount":"799.0000","currency":"TRY","attributes":{"Color":"White"}}]),
            product("USB-C power adapter","NV-002","449","TRY",category="Accessories",
                    attributes={"Power":"20 W","Color":"White"}),
            product("USB-C charging cable","NV-003","249","TRY",category="Accessories",
                    attributes={"Length":"1.5 m","Power":"60 W"}),
            product("USB-C cable premium","NV-004","500","TRY"),
            product("USB-C dock","NV-005","12","USD"),
            product("USB-C accessory","NV-006")
        ]
        self.release={"release_id":str(self.release_id),"products":self.products,
                      "workspace_id":"private-workspace", "internal_diagnostics":"private-debug"}
        self.ctx=self.prepare()
        self.ids={"workspace_id":uuid4(),"grant_id":uuid4(),"request_key":uuid4()}
        self.events=[]
        # Fictitious rates for unit tests, not a live pricing policy.
        self.quote=GenerationQuote(1_000_000,2_000_000,self.ctx.request_wire_bound+1000)

    def prepare(self,question="Find USB-C under 500 TRY",focus_ids=()):
        return prepare_assistant_context(self.release,expected_release_id=self.release_id,
                                         question=question,focus_ids=focus_ids)

    def resolve(self,**changes):
        return resolve_assistant_plan(self.ctx,plan(**changes))

    def fact(self,ref,label,value=None):
        p=next(p for p in self.ctx.products if p.ref==ref)
        f=next(f for f in p.facts if f.label==label and (value is None or f.value==value))
        return {"product_ref":ref,"fact_ref":f.ref}

    def test_exact_price_filter_evaluates_full_release_and_exclusive_maximum(self):
        result=self.resolve(required_terms=["USB-C"],price=budget("500","TRY",inclusive=False),order="price_asc")
        self.assertEqual(result["product_ids"],[self.products[2]["id"],self.products[1]["id"]])
        self.assertEqual(result["coverage"],"all_catalog")
        self.assertEqual(result["matched_count"],2)
        result=self.resolve(required_terms=["usb c"],price=budget("500","TRY",inclusive=True))
        self.assertEqual(result["matched_count"],3)
        result=self.resolve(required_terms=["USB-C"],price=budget("500","TRY",minimum="449",min_inclusive=False))
        self.assertEqual(result["product_ids"],[self.products[3]["id"]])

    def test_mixed_currency_has_no_implicit_conversion_or_price_ranking(self):
        result=self.resolve(required_terms=["USB-C"],price=budget("500"))
        self.assertEqual(result["message_code"],"currency")
        self.assertEqual(result["product_ids"],[])
        result=self.resolve(order="price_asc")
        self.assertEqual(result["message_code"],"currency")

    def test_no_private_data_or_media_paths_and_stale_or_foreign_focus(self):
        self.products[0]["photos"]=["/api/private-path"]
        self.products[0]["review_payload"]={"secret":"private-proposal"}
        ctx=self.prepare(focus_ids=(UUID(self.products[0]["id"]),))
        model_data=json.loads(ctx.messages[1]["content"])
        self.assertEqual(model_data["focus_refs"],["P1"])
        wire=json.dumps(ctx.messages)
        for secret in ("private-workspace","private-debug","private-path","private-proposal",self.products[0]["id"]):
            self.assertNotIn(secret,wire)
        with self.assertRaises(AssistantError):
            self.prepare(focus_ids=(uuid4(),))
        with self.assertRaises(AssistantError):
            prepare_assistant_context(self.release,expected_release_id=uuid4(),question="Find products")
        self.products.append(dict(self.products[0]))
        with self.assertRaises(AssistantError):
            self.prepare()

    def test_compare_returns_real_item_ids_and_rejects_invented_refs(self):
        result=self.resolve(intent="compare",scope="selected",selected_refs=["P1","P2"],
                            facts=[self.fact("P1","Bluetooth"),self.fact("P2","Power")])
        self.assertEqual(result["action"],"compare_products")
        self.assertEqual(result["product_ids"],[self.products[0]["id"],self.products[1]["id"]])
        self.assertEqual([f["value"] for f in result["facts"]],["5.3","20 W"])
        with self.assertRaises(AssistantError):
            self.resolve(intent="compare",scope="selected",selected_refs=["P1","P999"])
        with self.assertRaises(AssistantError):
            self.resolve(intent="details",scope="selected",selected_refs=["P1"],facts=[self.fact("P2","Power")])
        with self.assertRaises(AssistantError):
            self.resolve(intent="details",scope="selected",selected_refs=["P1"],
                         facts=[{"product_ref":"P1","fact_ref":"F999"}])
        self.assertEqual(self.resolve(intent="compare",scope="selected",selected_refs=["P1"])["message_code"],"product")

    def test_product_details_does_not_invent_a_single_charge_claim(self):
        result=self.resolve(language="tr",intent="not_confirmed",scope="selected",selected_refs=["P1"],
                            facts=[self.fact("P1","Description")])
        self.assertEqual(result["message_code"],"not_confirmed")
        self.assertEqual(result["facts"][0]["value"],"Up to 24 hours with the charging case.")
        result=self.resolve(intent="details",scope="selected",selected_refs=["P1"])
        self.assertEqual(result["message_code"],"not_confirmed")
        result=self.resolve(intent="recommend",scope="selected",selected_refs=["P1","P2"],
                            facts=[self.fact("P2","Power")])
        self.assertEqual(result["product_ids"],[self.products[1]["id"]])

    def test_variant_details_do_not_become_parent_price_or_attributes(self):
        result=self.resolve(intent="details",scope="selected",selected_refs=["P1"],
                            facts=[self.fact("P1","Color","White")])
        self.assertEqual(result["facts"][0]["variant"],"White")
        result=self.resolve(required_terms=["Wireless earbuds","White"],price=budget("850","TRY"))
        self.assertEqual(result["product_ids"],[])

    def test_prepare_request_is_inert_and_must_have_valid_quantities(self):
        result=self.resolve(intent="prepare_request",scope="selected",selected_refs=["P1","P2"],
                            quantities=[{"product_ref":"P1","quantity":10},{"product_ref":"P2","quantity":2}])
        self.assertEqual(result["action"],"prepare_request")
        self.assertEqual(result["request_items"],[{"item_id":self.products[0]["id"],"quantity":10},
                                                   {"item_id":self.products[1]["id"],"quantity":2}])
        self.assertNotIn("submitted",result)
        result=self.resolve(intent="prepare_request",scope="selected",selected_refs=["P1","P2"],
                            quantities=[{"product_ref":"P1","quantity":2}])
        self.assertEqual(result["message_code"],"quantity")
        with self.assertRaises(AssistantError):
            self.resolve(intent="prepare_request",scope="selected",selected_refs=["P1"],
                         quantities=[{"product_ref":"P1","quantity":1001}])

    def test_large_catalog_retains_every_product_and_limits_model_context(self):
        self.release["products"]=[product(f"Accessory {i}",f"SKU-{i}","100","TRY",
            description="Long source information. "*80,attributes={f"Spec {j}":"a"*300 for j in range(20)})
            for i in range(100)]
        focus=self.release["products"][-1]
        ctx=self.prepare(question="Compare SKU-99",focus_ids=(UUID(focus["id"]),))
        data=json.loads(ctx.messages[1]["content"])
        self.assertEqual(len(data["products"]),100)
        self.assertFalse(data["catalog_details_complete"])
        self.assertLessEqual(len(json.dumps(data["products"],ensure_ascii=True,separators=(",",":")).encode()),MAX_CATALOG_BYTES)
        self.assertTrue(data["products"][-1]["facts"])
        result=resolve_assistant_plan(ctx,plan(required_terms=["SKU-99"]))
        self.assertEqual(result["product_ids"],[focus["id"]])
        result=resolve_assistant_plan(ctx,plan(price=budget("100","TRY")))
        self.assertEqual(result["matched_count"],100)
        self.assertEqual(len(result["product_ids"]),10)
        # The model may not guess references to facts omitted from its context.
        omitted=next((p.ref,f.ref) for p in ctx.products for f in p.facts
                     if (p.ref,f.ref) not in ctx.supplied_facts)
        with self.assertRaises(AssistantError):
            resolve_assistant_plan(ctx,plan(intent="details",scope="selected",selected_refs=[omitted[0]],
                                          facts=[{"product_ref":omitted[0],"fact_ref":omitted[1]}]))

    def test_no_approved_quote_or_dedicated_reserve_means_no_provider_call(self):
        model=Model(self.events,plan())
        ledger=Ledger(self.events)
        with self.assertRaises(AssistantError):
            run_assistant(self.ctx,**self.ids,ledger=ledger,model=model)
        with self.assertRaises(AssistantError):
            run_assistant(self.ctx,**self.ids,ledger=object(),model=model,approved_quote=self.quote)
        with self.assertRaises(AssistantError):
            run_assistant(self.ctx,**self.ids,ledger=ledger,model=model,
                          approved_quote=GenerationQuote(1,1,1))
        self.assertEqual(self.events,[])
        with self.assertRaises(PermissionError):
            run_assistant(self.ctx,**self.ids,ledger=Ledger(self.events,denied=True),
                          model=model,approved_quote=self.quote)
        self.assertEqual([event[0] for event in self.events],["reserve_assistant"])

    def test_one_metered_call_settled_before_local_validation_and_duplicate_denied(self):
        ledger=Ledger(self.events)
        model=Model(self.events,plan(intent="details",scope="selected",selected_refs=["P999"]))
        with self.assertRaises(AssistantError):
            run_assistant(self.ctx,**self.ids,ledger=ledger,model=model,approved_quote=self.quote)
        self.assertEqual([e[0] for e in self.events],["reserve_assistant","generate","finalize"])
        self.assertEqual(self.events[0][1]["upper_bound_microusd"],self.quote.input_token_ceiling+2*MAX_COMPLETION_TOKENS)
        self.assertEqual(self.events[-1][1]["actual_microusd"],280)
        self.assertEqual(self.events[-1][1]["outcome"],"settled")
        with self.assertRaises(PermissionError):
            run_assistant(self.ctx,**self.ids,ledger=ledger,model=model,approved_quote=self.quote)
        self.assertEqual(sum(e[0]=="generate" for e in self.events),1)

    def test_provider_failure_preserves_reservation_no_retry(self):
        with self.assertRaises(AssistantError):
            run_assistant(self.ctx,**self.ids,ledger=Ledger(self.events),model=Model(self.events,plan(),fail=True),
                          approved_quote=self.quote)
        self.assertEqual([e[0] for e in self.events],["reserve_assistant","generate","finalize"])
        self.assertIsNone(self.events[-1][1]["actual_microusd"])
        self.assertEqual(self.events[-1][1]["outcome"],"uncertain")

    def test_authorized_saved_release_service_scopes_store_and_rejects_stale_release(self):
        room=uuid4()
        identity=SessionIdentity(self.ids["workspace_id"],self.ids["grant_id"],uuid4(),"owner")
        release=self.release
        events=self.events
        class Store:
            def get_release(self,workspace,room_id):
                events.append(("load",(workspace,room_id)))
                return release
        args={"store":Store(),"identity":identity,"room_id":room,"release_id":self.release_id,
              "question":"Find USB-C under 500 TRY","request_key":self.ids["request_key"],
              "ledger":Ledger(events),"model":Model(events,plan(required_terms=["USB-C"],price=budget("500","TRY",inclusive=False))),
              "approved_quote":self.quote}
        result=ask_saved_showroom(**args)
        self.assertEqual(events[0],("load",(identity.workspace_id,room)))
        self.assertEqual(events[1][1]["grant_id"],identity.grant_id)
        self.assertEqual(result["matched_count"],2)
        events.clear()
        with self.assertRaises(AssistantError):
            ask_saved_showroom(**{**args,"release_id":uuid4()})
        self.assertEqual([e[0] for e in events],["load"])
