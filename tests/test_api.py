import secrets
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from backend.app.access import AccessDenied,SessionIdentity
from backend.app.api import Services, AuthThrottle
from backend.app.config import Settings
from backend.app.main import create_app


class FakeAccess:
    def __init__(self,identity):
        self.identity=identity
        self.calls=[]
    def authenticate(self,token):
        if token!="valid":
            raise AccessDenied("Invalid.")
        return self.identity
    def redeem_invite(self,token):
        self.calls.append(token)
        return "valid"
    def logout(self,identity):
        self.calls.append(("logout",identity))
    def create_private_invite(self,identity,label,**kwargs):
        return {"invite_token":"once","workspace_id":str(uuid4())}


class FakeReview:
    def __init__(self):
        self.calls=[]
    def get_product(self,w,p):
        self.calls.append(("get",w,p))
        return {"id":str(p)}
    def save(self,w,p,rev,**kwargs):
        self.calls.append(("save",w,p,rev,kwargs))
        return {"id":str(p)}
    def approve_ready(self,w,selections):
        self.calls.append(("approve",w,selections))
        return {str(p):"approved" for p in selections}
    def preview_photo(self,w,p):
        self.calls.append(("photo",w,p))
        return b"jpeg"


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.origin="https://lavoisier.example.test"
        self.settings=Settings(environment="test",public_origin=self.origin,session_signing_key=secrets.token_urlsafe(32))
        self.session=SessionIdentity(uuid4(),uuid4(),uuid4(),"private_link")
        self.access=FakeAccess(self.session)
        self.review=FakeReview()
        self.services=Services(self.access,self.review)
        self.app=create_app(settings=self.settings,services=self.services)
        self.pid=uuid4()
        self.headers={"origin":self.origin}
        self.cookies={"__Host-lavoisier-session":"valid"}

    def test_api_requires_auth_scope_and_no_cache(self):
        with TestClient(self.app,base_url=self.origin) as c:
            self.assertEqual(c.get(f"/api/products/{self.pid}").status_code,401)
            c.cookies.update(self.cookies)
            r=c.get(f"/api/products/{self.pid}?workspace_id={uuid4()}")
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.headers["cache-control"],"no-store")
            self.assertEqual(self.review.calls,[("get",self.session.workspace_id,self.pid)])

    def test_mutations_require_same_origin_and_reject_workspace_in_body(self):
        with TestClient(self.app,base_url=self.origin) as c:
            c.cookies.update(self.cookies)
            body={"revision":"0123456789abcdef","fields":{"title":"New"}}
            for headers in ({},{"origin":"https://other.example.test"}):
                self.assertEqual(c.patch(f"/api/products/{self.pid}",json=body,headers=headers).status_code,403)
            r=c.patch(f"/api/products/{self.pid}",json={**body,"workspace_id":str(uuid4())},headers=self.headers)
            self.assertEqual(r.status_code,422)
            self.assertEqual(self.review.calls,[])
            r=c.patch(f"/api/products/{self.pid}",json=body,headers=self.headers)
            self.assertEqual(r.status_code,200)
            self.assertEqual(self.review.calls[0][1:4],(self.session.workspace_id,self.pid,bytes.fromhex(body["revision"])))

    def test_invite_post_only_and_session_cookie_not_json(self):
        with TestClient(self.app,base_url=self.origin) as c:
            self.assertEqual(c.get("/api/access/invite?token=secret").status_code,405)
            r=c.post("/api/access/invite",json={"token":"provided"},headers=self.headers)
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.json(),{"signed_in":True})
            cookie=r.headers["set-cookie"]
            for flag in ("__Host-lavoisier-session=valid","HttpOnly","Secure","SameSite=lax","Path=/"):
                self.assertIn(flag,cookie)
            self.assertEqual(self.access.calls,["provided"])
            self.assertEqual(c.get("/api/access/session").status_code,200)
            self.assertEqual(c.post("/api/access/logout",headers=self.headers).status_code,200)

    def test_private_users_cannot_create_invites_and_github_email_unconfigured(self):
        with TestClient(self.app,base_url=self.origin) as c:
            c.cookies.update(self.cookies)
            self.assertEqual(c.post("/api/admin/invitations",json={"label":"Visitor"},headers=self.headers).status_code,403)
            self.assertEqual(c.post("/api/access/email/request",json={"email":"a@example.test"},headers=self.headers).status_code,503)
            self.assertEqual(c.post("/api/access/github",json={"account_id":1},headers=self.headers).status_code,404)
            self.assertEqual(c.post("/api/ingestion",headers=self.headers).status_code,503)

    def test_owner_link_uses_fragment_and_validation_does_not_echo_token(self):
        self.access.identity=SessionIdentity(uuid4(),uuid4(),uuid4(),"owner")
        with TestClient(self.app,base_url=self.origin) as c:
            c.cookies.update(self.cookies)
            r=c.post("/api/admin/invitations",headers=self.headers,json={"label":"Private guest"})
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.json()["invite_url"],self.origin+"/#invite=once")
            secret="secret"*100
            r=c.post("/api/access/invite",headers=self.headers,json={"token":secret})
            self.assertEqual(r.status_code,422)
            self.assertNotIn(secret,r.text)
            r=c.post("/api/access/invite",headers=self.headers,content=b"x"*270000)
            self.assertEqual(r.status_code,413)

    def test_auth_throttle_is_bounded_and_recovers(self):
        from fastapi import HTTPException
        now=[0]
        throttle=AuthThrottle(clock=lambda:now[0])
        for _ in range(15):
            throttle.check("peer")
        with self.assertRaises(HTTPException) as caught:
            throttle.check("peer")
        self.assertEqual(caught.exception.status_code,429)
        now[0]=61
        throttle.check("peer")

    def test_enabled_upload_uses_authenticated_grant_and_no_client_scope(self):
        class Ingestion:
            def __init__(self):
                self.calls=[]
            def require_submission_allowance(self,w,g):
                self.calls.append(("preflight",w,g))
            def create_run(self,w,g,r,sources):
                self.calls.append(("create",w,g,r,sources))
            def mark_uploads_ready(self,w,r):
                self.calls.append(("ready",w,r))
        class Storage:
            def __init__(self):
                self.calls=[]
            def put_source(self,w,s,data):
                self.calls.append(("source",w,s,data))
            def enqueue(self,message):
                self.calls.append(("queue",message))
        ingestion,storage=Ingestion(),Storage()
        settings=self.settings.model_copy(update={"hosted_ingestion_enabled":True})
        svc=Services(self.access,self.review,ingestion,storage)
        with TestClient(create_app(settings=settings,services=svc),base_url=self.origin) as c:
            c.cookies.update(self.cookies)
            response=c.post("/api/ingestion",headers=self.headers,files=[("files",("test.txt",b"One chair","text/plain"))])
            self.assertEqual(response.status_code,202,response.text)
            self.assertEqual(ingestion.calls[0],("preflight",self.session.workspace_id,self.session.grant_id))
            self.assertEqual(ingestion.calls[1][1:3],(self.session.workspace_id,self.session.grant_id))
            self.assertEqual(storage.calls[-1][1].workspace_id,self.session.workspace_id)

    def test_unconfigured_normal_app_keeps_private_routes_closed(self):
        with TestClient(create_app(settings=Settings(environment="test")),base_url=self.origin) as c:
            self.assertEqual(c.get("/health").status_code,200)
            self.assertEqual(c.get("/api/products").status_code,503)


if __name__=="__main__":
    unittest.main()
