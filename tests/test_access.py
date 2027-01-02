import secrets
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from backend.app.access import AccessDenied, AccessInputError, SqlAccessStore, Tokens, SessionIdentity


class Cursor:
    def __init__(self,rows):
        self.rows=iter(rows)
        self.calls=[]
    def execute(self,sql,*params):
        self.calls.append((" ".join(sql.split()),params))
    def fetchone(self):
        return next(self.rows)


class Database:
    def __init__(self,rows=()):
        self.cursor=Cursor(rows)
        self.commits=0
        self.rollbacks=0
    @contextmanager
    def session(self,*,transactional=False):
        try:
            yield self.cursor
            if transactional:
                self.commits+=1
        except Exception:
            if transactional:
                self.rollbacks+=1
            raise


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.tokens=Tokens(secrets.token_urlsafe(32))
        self.workspace,self.grant,self.session=uuid4(),uuid4(),uuid4()

    def test_forged_or_wrong_purpose_token_rejected_without_database(self):
        db=Database()
        token=self.tokens.issue("invite")
        for wrong in (token,token[:-1]+("a" if token[-1]!="a" else "b"),""):
            with self.assertRaises(AccessDenied):
                SqlAccessStore(db,self.tokens).authenticate(wrong)
        self.assertEqual(db.cursor.calls,[])

    def test_single_use_invite_stores_digest_not_token(self):
        token=self.tokens.issue("invite")
        db=Database([(self.workspace,self.grant),(self.session,)])
        session=SqlAccessStore(db,self.tokens).redeem_invite(token)
        update,params=db.cursor.calls[0]
        self.assertIn("redeemed_at IS NULL",update)
        self.assertIn("expires_at>SYSUTCDATETIME()",update)
        self.assertEqual(params,(self.tokens.digest(token,"invite"),))
        self.assertEqual(db.commits,1)
        self.assertIn(self.tokens.digest(session,"session"),db.cursor.calls[1][1])
        self.assertNotIn(session,str(db.cursor.calls))
        with self.assertRaises(AccessDenied):
            SqlAccessStore(Database([None]),self.tokens).redeem_invite(token)

    def test_session_checks_access_expiration_revocation_and_disabled_trial(self):
        token=self.tokens.issue("session")
        db=Database([(self.workspace,self.grant,self.session,"private_link")])
        identity=SqlAccessStore(db,self.tokens).authenticate(token)
        self.assertEqual(identity.workspace_id,self.workspace)
        sql,args=db.cursor.calls[0]
        for predicate in ("s.revoked_at IS NULL","g.revoked_at IS NULL","s.expires_at>SYSUTCDATETIME()",
                          "g.expires_at>SYSUTCDATETIME()","w.archived_at IS NULL","github_trial_enabled=1"):
            self.assertIn(predicate,sql)
        self.assertNotIn(token,str(args))
        with self.assertRaises(AccessDenied):
            SqlAccessStore(Database([None]),self.tokens).authenticate(token)

    def test_invitation_requires_owner_and_does_not_authorize_ai(self):
        identity=SessionIdentity(self.workspace,self.grant,self.session,"private_link")
        db=Database()
        with self.assertRaises(AccessDenied):
            SqlAccessStore(db,self.tokens).create_private_invite(identity,"Example")
        self.assertEqual(db.cursor.calls,[])
        identity=SessionIdentity(self.workspace,self.grant,self.session,"owner")
        db=Database([(self.session,)])
        result=SqlAccessStore(db,self.tokens).create_private_invite(identity,"Example")
        self.assertIsNotNone(result["invite_token"])
        self.assertFalse(any("max_ai_" in sql or "billing.policy" in sql for sql,_ in db.cursor.calls))
        self.assertNotIn(result["invite_token"],str(db.cursor.calls))

    def test_revoke_grant_and_sessions_without_deleting_lifetime_identity(self):
        db=Database([(self.session,),(self.grant,)])
        identity=SessionIdentity(self.workspace,self.grant,self.session,"owner")
        SqlAccessStore(db,self.tokens).revoke(identity,self.workspace,self.grant)
        self.assertTrue(any("grant_kind<>'owner'" in q and "revoked_at" in q for q,_ in db.cursor.calls))
        self.assertTrue(any("UPDATE app.sessions" in q for q,_ in db.cursor.calls))
        self.assertFalse(any("DELETE" in q for q,_ in db.cursor.calls))
        self.assertEqual(db.commits,1)

    def test_bootstrap_is_database_owner_only_and_not_valid_session(self):
        db=Database()
        bootstrap=SqlAccessStore(db,self.tokens).owner_bootstrap()
        self.assertIn("IS_ROLEMEMBER('db_owner')",db.cursor.calls[0][0])
        self.assertNotIn(bootstrap,str(db.cursor.calls))
        with self.assertRaises(AccessDenied):
            SqlAccessStore(db,self.tokens).authenticate(bootstrap)
        db=Database([(self.workspace,self.grant),(self.session,)])
        session=SqlAccessStore(db,self.tokens).redeem_owner(bootstrap)
        self.assertNotEqual(session,bootstrap)
        self.assertIn("revoked_at=SYSUTCDATETIME()",db.cursor.calls[0][0])
        self.assertEqual(db.commits,1)

    def test_email_unknown_address_no_code_and_cooldown(self):
        email="person@example.test"
        db=Database([None])
        challenge,code=SqlAccessStore(db,self.tokens).begin_email_challenge(email)
        self.assertIsNone(code)
        self.assertNotIn(email,str(db.cursor.calls))
        db=Database([(self.workspace,self.grant),(1,1)])
        _,code=SqlAccessStore(db,self.tokens).begin_email_challenge(email)
        self.assertIsNone(code)
        self.assertEqual(len(db.cursor.calls),2)
        db=Database([(self.workspace,self.grant),(0,0)])
        cid,code=SqlAccessStore(db,self.tokens).begin_email_challenge(email)
        self.assertEqual(len(code),6)
        self.assertIn(self.tokens.code_digest(cid,code),db.cursor.calls[-1][1])
        self.assertNotIn(email,str(db.cursor.calls))

    def test_wrong_otp_attempt_commits_and_correct_code_consumes_grant(self):
        email,cid="person@example.test",uuid4()
        digest=self.tokens.code_digest(cid,"123456")
        db=Database([(self.workspace,self.grant),(digest,)])
        with self.assertRaises(AccessDenied):
            SqlAccessStore(db,self.tokens).verify_email(email,cid,"654321")
        self.assertEqual(db.commits,1)
        self.assertEqual(db.rollbacks,0)
        self.assertIn("failed_attempts=failed_attempts+1",db.cursor.calls[-1][0])
        db=Database([(self.workspace,self.grant),(digest,),(self.session,)])
        session=SqlAccessStore(db,self.tokens).verify_email(email,cid,"123456")
        self.assertIsNotNone(session)
        self.assertTrue(any("failed_attempts<5" in q for q,_ in db.cursor.calls))
        self.assertTrue(any("UPDATE app.access_grants SET redeemed_at" in q for q,_ in db.cursor.calls))

    def test_trial_enable_fails_closed_until_oauth_ready(self):
        identity=SessionIdentity(self.workspace,self.grant,self.session,"owner")
        db=Database()
        with self.assertRaises(AccessInputError):
            SqlAccessStore(db,self.tokens).set_github_trial(identity,True)
        self.assertEqual(db.cursor.calls,[])
        db=Database([(self.session,),(1,)])
        self.assertFalse(SqlAccessStore(db,self.tokens).set_github_trial(identity,False))
        self.assertIn("UPDATE app.runtime_settings",db.cursor.calls[-1][0])
        self.assertEqual(db.cursor.calls[-1][1],(0,))

    def test_github_trial_disabled_and_redeemed_account_never_reissued(self):
        age=datetime.now(timezone.utc)-timedelta(days=300)
        for rows in ([(False,)],[(True,),(self.grant,)]):
            db=Database(rows)
            with self.assertRaises(AccessDenied):
                SqlAccessStore(db,self.tokens).redeem_verified_github(99,age,minimum_age_days=90)
            self.assertFalse(any("INSERT app.workspaces" in q for q,_ in db.cursor.calls))
        db=Database()
        with self.assertRaises(AccessDenied):
            SqlAccessStore(db,self.tokens).redeem_verified_github(99,datetime.now(timezone.utc),minimum_age_days=90)
        self.assertEqual(db.cursor.calls,[])


if __name__=="__main__":
    unittest.main()
