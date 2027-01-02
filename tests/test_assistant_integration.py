"""Critical private assistant route and ledger wiring checks, no Azure requests."""
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from backend.app.access import SessionIdentity
from backend.app.api import Services
from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.sql_data import SqlQuotaLedger, QuotaDenied
from test_api import FakeAccess, FakeReview
import test_sql_data


class AssistantService:
    def __init__(self):
        self.calls=[]
        self.denied=False
    def available(self, identity):
        return not self.denied
    def ask(self,*args):
        self.calls.append(args)
        if self.denied:
            raise QuotaDenied("Private detail")
        return {"release_id":str(args[2]),"action":"none","message":"Choose products."}


class AssistantIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.origin="https://lavoisier.example.test"
        self.session=SessionIdentity(uuid4(),uuid4(),uuid4(),"private_link")
        self.assistant=AssistantService()
        self.room=uuid4()
        self.release=uuid4()
        self.request=uuid4()
        self.url=f"/api/showrooms/{self.room}/assistant"
        self.body={"release_id":str(self.release),"question":"Find a cable","request_key":str(self.request),"focus_ids":[]}
        self.headers={"Origin":self.origin}
        self.cookies={"__Host-lavoisier-session":"valid"}

    def config(self, enabled):
        return Settings(environment="test",public_origin=self.origin,session_signing_key="x"*32,
            showroom_assistant_enabled=enabled,azure_sql_server="example.database.windows.net",
            azure_openai_endpoint="https://example.openai.azure.com",
            assistant_input_rate_microusd_per_million=1,assistant_output_rate_microusd_per_million=2,
            assistant_input_token_ceiling=80000)

    def client(self, enabled, identity=None):
        service=Services(FakeAccess(identity or self.session),FakeReview(),assistant=self.assistant)
        return TestClient(create_app(settings=self.config(enabled),services=service),base_url=self.origin)

    def test_default_off_and_no_anonymous_route(self):
        self.assertFalse(Settings().showroom_assistant_enabled)
        with self.assertRaises(ValueError):
            Settings(showroom_assistant_enabled=True)
        with self.client(False) as c:
            c.cookies.update(self.cookies)
            self.assertFalse(c.get("/api/access/session").json()["assistant_enabled"])
            self.assertEqual(c.post(self.url,headers=self.headers,json=self.body).status_code,404)
            self.assertEqual(c.post("/api/public/showrooms/anything/assistant",json=self.body).status_code,404)
        self.assertEqual(self.assistant.calls,[])

    def test_auth_origin_and_release_scoped_request(self):
        with self.client(True) as c:
            self.assertEqual(c.post(self.url,headers=self.headers,json=self.body).status_code,401)
            c.cookies.update(self.cookies)
            self.assertTrue(c.get("/api/access/session").json()["assistant_enabled"])
            self.assertEqual(c.post(self.url,json=self.body).status_code,403)
            self.assertEqual(c.post(self.url,headers=self.headers,json={**self.body,"grant_id":str(uuid4())}).status_code,422)
            self.assertEqual(self.assistant.calls,[])
            response=c.post(self.url,headers=self.headers,json=self.body)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers["cache-control"],"no-store")
            self.assertEqual(self.assistant.calls[0],(self.session,self.room,self.release,"Find a cable",self.request,()))
            self.assistant.denied=True
            self.assertFalse(c.get("/api/access/session").json()["assistant_enabled"])
            response=c.post(self.url,headers=self.headers,json=self.body)
            self.assertEqual(response.status_code,429)
            self.assertNotIn("Private detail",response.text)

    def test_trial_cannot_use_private_assistant(self):
        trial=SessionIdentity(uuid4(),uuid4(),uuid4(),"github_trial")
        with self.client(True,trial) as c:
            c.cookies.update(self.cookies)
            self.assertFalse(c.get("/api/access/session").json()["assistant_enabled"])
            self.assertEqual(c.post(self.url,headers=self.headers,json=self.body).status_code,404)
        self.assertEqual(self.assistant.calls,[])

    def test_sql_adapter_never_uses_the_ingestion_reservation_for_assistant(self):
        reservation=uuid4()
        cursor=test_sql_data.Cursor((str(reservation),))
        db,_,_=test_sql_data.SqlTests().db(cursor)
        ledger=SqlQuotaLedger(db)
        ids={"workspace_id":uuid4(),"grant_id":uuid4(),"request_key":uuid4(),"upper_bound_microusd":123}
        self.assertEqual(ledger.reserve_assistant(**ids),reservation)
        self.assertIn("billing.reserve_assistant_usage",cursor.calls[-1][0])
        self.assertEqual(cursor.calls[-1][1],(*map(str,[ids["workspace_id"],ids["grant_id"],ids["request_key"]]),123))
        before=len(cursor.calls)
        with self.assertRaises(QuotaDenied):
            ledger.reserve(**ids,operation="catalog_assistant")
        self.assertEqual(len(cursor.calls),before)
