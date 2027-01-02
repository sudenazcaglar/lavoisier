"""Durable, scoped access with signed opaque tokens. No external identity calls."""

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import re
import secrets
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from .sql_data import SqlDataError


class AccessDenied(SqlDataError):
    """Absent, invalid, expired or revoked access."""


class AccessInputError(SqlDataError):
    """Invalid access management request."""


SESSION_SECONDS = 7 * 24 * 60 * 60
BOOTSTRAP_SECONDS = 600
OWNER_WORKSPACE = uuid5(NAMESPACE_URL, "lavoisier:management-owner-workspace:v1")
OWNER_GRANT = uuid5(NAMESPACE_URL, "lavoisier:management-owner-grant:v1")


class Tokens:
    """Reject fabricated tokens before querying SQL; persist digests only."""

    def __init__(self, key: str):
        if not isinstance(key, str) or len(key.encode()) < 32:
            raise AccessInputError("A configured session signing key is required.")
        self._key = key.encode()

    def _mac(self, purpose, value):
        return hmac.digest(self._key, f"lavoisier:{purpose}:{value}".encode(), "sha256")

    def issue(self, kind):
        if kind not in ("session", "invite", "bootstrap"):
            raise AccessInputError("Invalid access token kind.")
        payload = secrets.token_urlsafe(32)
        signature = self._mac(kind,payload).hex()
        return f"{payload}.{signature}"

    def digest(self, token, kind):
        if not isinstance(token,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}\.[a-f0-9]{64}",token):
            raise AccessDenied("Access is unavailable or expired.")
        payload,signature=token.split(".")
        if not hmac.compare_digest(signature,self._mac(kind,payload).hex()):
            raise AccessDenied("Access is unavailable or expired.")
        return self._mac("stored-"+kind,payload)

    def email_digest(self, email):
        return self._mac("email", normalize_email(email))

    def code_digest(self, challenge_id, code):
        return self._mac("email-code",f"{challenge_id}:{code}")


def normalize_email(value):
    if not isinstance(value,str):
        raise AccessInputError("Enter a valid email address.")
    value = value.strip().casefold()
    if len(value)>254 or not re.fullmatch(r"[^\s@\x00-\x1f]+@[^\s@\x00-\x1f]+\.[^\s@\x00-\x1f]+",value):
        raise AccessInputError("Enter a valid email address.")
    return value


@dataclass(frozen=True)
class SessionIdentity:
    workspace_id: UUID
    grant_id: UUID
    session_id: UUID
    kind: str


_ACTIVE = """
FROM app.sessions s JOIN app.access_grants g ON g.workspace_id=s.workspace_id AND g.id=s.grant_id
JOIN app.workspaces w ON w.id=s.workspace_id
JOIN app.runtime_settings policy ON policy.id=1
WHERE s.revoked_at IS NULL AND s.expires_at>SYSUTCDATETIME()
  AND w.archived_at IS NULL AND g.revoked_at IS NULL
  AND (g.expires_at IS NULL OR g.expires_at>SYSUTCDATETIME())
  AND (g.redeemed_at IS NOT NULL OR g.grant_kind='owner')
  AND (g.grant_kind<>'github_trial' OR policy.github_trial_enabled=1)
  AND ((g.grant_kind='owner' AND w.workspace_kind='owner')
    OR (g.grant_kind IN ('private_link','private_email') AND w.workspace_kind='private')
    OR (g.grant_kind='github_trial' AND w.workspace_kind='trial'))
"""


class SqlAccessStore:
    def __init__(self, database, tokens: Tokens):
        self._db = database
        self._tokens = tokens

    def authenticate(self, token):
        digest = self._tokens.digest(token,"session")
        with self._db.session() as cursor:
            cursor.execute("SELECT s.workspace_id,s.grant_id,s.id,g.grant_kind "+_ACTIVE+" AND s.token_digest=?;",digest)
            row = cursor.fetchone()
            if row is None:
                raise AccessDenied("Access is unavailable or expired.")
            return SessionIdentity(UUID(str(row[0])),UUID(str(row[1])),UUID(str(row[2])),row[3])

    def _session(self,cursor,workspace,grant):
        token=self._tokens.issue("session")
        digest=self._tokens.digest(token,"session")
        cursor.execute("""
            INSERT app.sessions(workspace_id,id,grant_id,token_digest,expires_at)
            OUTPUT inserted.id
            SELECT workspace_id,?,id,?,
                CASE WHEN expires_at<DATEADD(second,?,SYSUTCDATETIME()) THEN expires_at
                     ELSE DATEADD(second,?,SYSUTCDATETIME()) END
            FROM app.access_grants WHERE workspace_id=? AND id=?;
            """,str(uuid4()),digest,SESSION_SECONDS,SESSION_SECONDS,str(workspace),str(grant))
        if cursor.fetchone() is None:
            raise AccessDenied("Access is unavailable or expired.")
        return token

    @staticmethod
    def _owner(cursor, identity):
        if not isinstance(identity,SessionIdentity) or identity.kind!="owner":
            raise AccessDenied("Owner access is required.")
        cursor.execute("SELECT s.id "+_ACTIVE.replace("app.sessions s JOIN", "app.sessions s WITH (UPDLOCK,HOLDLOCK) JOIN").replace("app.access_grants g ON", "app.access_grants g WITH (UPDLOCK,HOLDLOCK) ON")+"""
            AND s.workspace_id=? AND s.grant_id=? AND s.id=? AND g.grant_kind='owner';
            """,str(identity.workspace_id),str(identity.grant_id),str(identity.session_id))
        if cursor.fetchone() is None:
            raise AccessDenied("Owner access is required.")

    def create_private_invite(self, identity, label, *, days=7, email=None):
        if not isinstance(label,str) or not 1<=len(label.strip())<=160 or "\x00" in label or type(days) is not int or not 1<=days<=30:
            raise AccessInputError("Enter a workspace name and an access duration from 1 to 30 days.")
        email_digest=self._tokens.email_digest(email) if email is not None else None
        token=self._tokens.issue("invite") if email is None else None
        digest=self._tokens.digest(token,"invite") if token else None
        w,g=uuid4(),uuid4()
        with self._db.session(transactional=True) as cursor:
            self._owner(cursor,identity)
            if email_digest is not None:
                cursor.execute("""
                    SELECT TOP(1) id FROM app.access_grants WITH (UPDLOCK,HOLDLOCK)
                    WHERE email_digest=? AND grant_kind='private_email' AND revoked_at IS NULL
                      AND expires_at>SYSUTCDATETIME() AND redeemed_at IS NULL;
                    """,email_digest)
                if cursor.fetchone() is not None:
                    raise AccessInputError("An active invitation already exists for this email.")
            cursor.execute("INSERT app.workspaces(id,name,workspace_kind) VALUES (?,?,'private');",str(w),label.strip())
            # No requests or AI budget are granted by access creation. Billing
            # authorization remains an explicit, separate owner operation.
            cursor.execute("""
                INSERT app.access_grants(workspace_id,id,grant_kind,label,invite_token_digest,email_digest,expires_at)
                VALUES (?,?,?,?,?,?,DATEADD(day,?,SYSUTCDATETIME()));
                """,str(w),str(g),"private_email" if email_digest else "private_link",label.strip(),digest,email_digest,days)
        return {"workspace_id":str(w),"grant_id":str(g),"invite_token":token,"expires_in_days":days}

    def redeem_invite(self, token):
        digest=self._tokens.digest(token,"invite")
        with self._db.session(transactional=True) as cursor:
            # Single atomic consumption; a second request cannot create another
            # session. A GET request never visits this mutating path.
            cursor.execute("""
                UPDATE g SET redeemed_at=SYSUTCDATETIME()
                OUTPUT inserted.workspace_id,inserted.id
                FROM app.access_grants g JOIN app.workspaces w ON w.id=g.workspace_id
                WHERE g.invite_token_digest=? AND g.grant_kind='private_link'
                  AND g.email_digest IS NULL AND g.redeemed_at IS NULL AND g.revoked_at IS NULL
                  AND g.expires_at>SYSUTCDATETIME() AND w.workspace_kind='private' AND w.archived_at IS NULL;
                """,digest)
            row=cursor.fetchone()
            if row is None:
                raise AccessDenied("Access is unavailable or expired.")
            return self._session(cursor,row[0],row[1])

    def revoke(self, identity,workspace,grant):
        if not isinstance(workspace,UUID) or not isinstance(grant,UUID):
            raise AccessInputError("Invalid invitation.")
        with self._db.session(transactional=True) as cursor:
            self._owner(cursor,identity)
            cursor.execute("""
                UPDATE app.access_grants SET revoked_at=COALESCE(revoked_at,SYSUTCDATETIME())
                OUTPUT inserted.id WHERE workspace_id=? AND id=? AND grant_kind<>'owner';
                """,str(workspace),str(grant))
            if cursor.fetchone() is None:
                raise AccessDenied("Invitation not found.")
            cursor.execute("""
                UPDATE app.sessions SET revoked_at=COALESCE(revoked_at,SYSUTCDATETIME())
                WHERE workspace_id=? AND grant_id=?;
                """,str(workspace),str(grant))

    def logout(self, identity):
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                UPDATE app.sessions SET revoked_at=COALESCE(revoked_at,SYSUTCDATETIME())
                WHERE workspace_id=? AND grant_id=? AND id=?;
                """,str(identity.workspace_id),str(identity.grant_id),str(identity.session_id))

    def owner_bootstrap(self):
        """Database-owner CLI only. Existing test grants are never reused."""
        token=self._tokens.issue("bootstrap")
        digest=self._tokens.digest(token,"bootstrap")
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                IF USER_NAME()<>'dbo' AND ISNULL(IS_ROLEMEMBER('db_owner'),0)<>1
                    THROW 51070,'Database owner required.',1;
                IF @@TRANCOUNT=0 BEGIN TRANSACTION;
                DECLARE @lock int;
                EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:owner-bootstrap',
                    @LockMode='Exclusive',@LockOwner='Transaction',@LockTimeout=5000;
                IF @lock<0 THROW 51070,'Owner bootstrap lock unavailable.',1;
                DECLARE @w uniqueidentifier=?,@g uniqueidentifier=?;
                IF NOT EXISTS(SELECT 1 FROM app.workspaces WHERE id=@w)
                    INSERT app.workspaces(id,name,workspace_kind) VALUES(@w,N'Lavoisier owner','owner');
                IF NOT EXISTS(SELECT 1 FROM app.access_grants WHERE workspace_id=@w AND id=@g)
                    INSERT app.access_grants(workspace_id,id,grant_kind,label) VALUES(@w,@g,'owner',N'Owner');
                IF NOT EXISTS(SELECT 1 FROM app.workspaces w JOIN app.access_grants g ON g.workspace_id=w.id
                    WHERE w.id=@w AND w.workspace_kind='owner' AND w.archived_at IS NULL
                    AND g.id=@g AND g.grant_kind='owner' AND g.revoked_at IS NULL
                    AND (g.expires_at IS NULL OR g.expires_at>SYSUTCDATETIME()))
                    THROW 51070,'Owner access unavailable.',1;
                INSERT app.sessions(workspace_id,id,grant_id,token_digest,expires_at)
                    VALUES(@w,?,@g,?,DATEADD(second,?,SYSUTCDATETIME()));
                """,str(OWNER_WORKSPACE),str(OWNER_GRANT),str(uuid4()),digest,BOOTSTRAP_SECONDS)
        return token

    def redeem_owner(self, token):
        digest=self._tokens.digest(token,"bootstrap")
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                UPDATE s SET revoked_at=SYSUTCDATETIME()
                OUTPUT inserted.workspace_id,inserted.grant_id
                FROM app.sessions s JOIN app.access_grants g ON g.workspace_id=s.workspace_id AND g.id=s.grant_id
                JOIN app.workspaces w ON w.id=s.workspace_id
                WHERE s.workspace_id=? AND s.grant_id=? AND s.token_digest=? AND s.revoked_at IS NULL
                  AND s.expires_at>SYSUTCDATETIME() AND g.grant_kind='owner' AND g.revoked_at IS NULL
                  AND (g.expires_at IS NULL OR g.expires_at>SYSUTCDATETIME())
                  AND w.workspace_kind='owner' AND w.archived_at IS NULL;
                """,str(OWNER_WORKSPACE),str(OWNER_GRANT),digest)
            row=cursor.fetchone()
            if row is None:
                raise AccessDenied("Access is unavailable or expired.")
            return self._session(cursor,row[0],row[1])

    def begin_email_challenge(self,email):
        """Return a challenge ID and optional code to a trusted delivery adapter.

        Non-allowlisted addresses get indistinguishable opaque identifiers.
        At most one message per minute and five per hour per invitation.
        """
        digest=self._tokens.email_digest(email)
        cid=uuid4()
        code=f"{secrets.randbelow(1_000_000):06d}"
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                SELECT TOP(1) g.workspace_id,g.id FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
                JOIN app.workspaces w ON w.id=g.workspace_id
                WHERE g.email_digest=? AND g.grant_kind='private_email' AND g.revoked_at IS NULL
                  AND g.redeemed_at IS NULL AND g.expires_at>SYSUTCDATETIME() AND w.archived_at IS NULL
                  AND w.workspace_kind='private' ORDER BY g.created_at,g.id;
                """,digest)
            row=cursor.fetchone()
            if row is None:
                return cid,None
            w,g=str(row[0]),str(row[1])
            cursor.execute("""
                SELECT COUNT(*),COALESCE(SUM(CASE WHEN created_at>DATEADD(second,-60,SYSUTCDATETIME()) THEN 1 ELSE 0 END),0)
                FROM app.email_challenges WHERE workspace_id=? AND grant_id=?
                  AND created_at>DATEADD(hour,-1,SYSUTCDATETIME());
                """,w,g)
            count,recent=cursor.fetchone()
            if count>=5 or recent:
                return cid,None
            cursor.execute("""
                UPDATE app.email_challenges SET consumed_at=SYSUTCDATETIME()
                WHERE workspace_id=? AND grant_id=? AND consumed_at IS NULL;
                """,w,g)
            cursor.execute("""
                INSERT app.email_challenges(workspace_id,id,grant_id,code_digest,expires_at)
                VALUES (?,?,?,?,DATEADD(minute,10,SYSUTCDATETIME()));
                """,w,str(cid),g,self._tokens.code_digest(cid,code))
        return cid,code

    def verify_email(self,email,challenge_id,code):
        if not isinstance(challenge_id,UUID) or not isinstance(code,str) or not re.fullmatch(r"[0-9]{6}",code):
            raise AccessDenied("Access is unavailable or expired.")
        digest=self._tokens.email_digest(email)
        result=None
        with self._db.session(transactional=True) as cursor:
            # Lock the grant first, in the same order as challenge creation.
            cursor.execute("""
                SELECT g.workspace_id,g.id FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
                JOIN app.workspaces w ON w.id=g.workspace_id
                JOIN app.email_challenges c ON c.workspace_id=g.workspace_id AND c.grant_id=g.id
                WHERE g.email_digest=? AND c.id=? AND g.grant_kind='private_email'
                  AND g.revoked_at IS NULL AND g.redeemed_at IS NULL AND g.expires_at>SYSUTCDATETIME()
                  AND w.workspace_kind='private' AND w.archived_at IS NULL;
                """,digest,str(challenge_id))
            grant=cursor.fetchone()
            if grant is not None:
                w,g=str(grant[0]),str(grant[1])
                cursor.execute("""
                    SELECT code_digest FROM app.email_challenges WITH (UPDLOCK,HOLDLOCK)
                    WHERE workspace_id=? AND grant_id=? AND id=? AND consumed_at IS NULL
                      AND expires_at>SYSUTCDATETIME() AND failed_attempts<5;
                    """,w,g,str(challenge_id))
                row=cursor.fetchone()
                if row is not None:
                    if hmac.compare_digest(bytes(row[0]),self._tokens.code_digest(challenge_id,code)):
                        cursor.execute("""
                            UPDATE app.email_challenges SET consumed_at=SYSUTCDATETIME()
                            WHERE workspace_id=? AND grant_id=? AND id=?;
                            """,w,g,str(challenge_id))
                        cursor.execute("""
                            UPDATE app.access_grants SET redeemed_at=SYSUTCDATETIME()
                            WHERE workspace_id=? AND id=?;
                            """,w,g)
                        result=self._session(cursor,w,g)
                    else:
                        cursor.execute("""
                            UPDATE app.email_challenges SET failed_attempts=failed_attempts+1
                            WHERE workspace_id=? AND grant_id=? AND id=? AND failed_attempts<5;
                            """,w,g,str(challenge_id))
        # Raise only after commit: wrong attempts must remain counted.
        if result is None:
            raise AccessDenied("Access is unavailable or expired.")
        return result

    def github_trial_state(self, identity):
        with self._db.session(transactional=True) as cursor:
            self._owner(cursor,identity)
            cursor.execute("SELECT github_trial_enabled FROM app.runtime_settings WHERE id=1;")
            row=cursor.fetchone()
            return bool(row and row[0])

    def set_github_trial(self,identity,enabled,*,oauth_ready=False):
        """Management capability, not enabled by deployment or by default.

        Only a trusted, configured OAuth integration may allow activation.
        Revocation/disable is always available to the owner.
        """
        if type(enabled) is not bool or (enabled and oauth_ready is not True):
            raise AccessInputError("GitHub OAuth must be configured before enabling trials.")
        with self._db.session(transactional=True) as cursor:
            self._owner(cursor,identity)
            cursor.execute("UPDATE app.runtime_settings SET github_trial_enabled=? OUTPUT inserted.id WHERE id=1;",int(enabled))
            if cursor.fetchone() is None:
                raise AccessDenied("Trial settings are unavailable.")
        return enabled

    def redeem_verified_github(self, account_id, created_at, *, minimum_age_days):
        """Internal only: a future OAuth adapter must supply verified identity."""
        if (type(account_id) is not int or not 1<=account_id<=2**63-1
                or not isinstance(created_at,datetime) or created_at.tzinfo is None
                or type(minimum_age_days) is not int or not 1<=minimum_age_days<=3650
                or created_at>datetime.now(timezone.utc)-timedelta(days=minimum_age_days)):
            raise AccessDenied("GitHub trial access is unavailable.")
        with self._db.session(transactional=True) as cursor:
            cursor.execute("SELECT github_trial_enabled FROM app.runtime_settings WITH (UPDLOCK,HOLDLOCK) WHERE id=1;")
            enabled=cursor.fetchone()
            if enabled is None or not enabled[0]:
                raise AccessDenied("GitHub trial access is unavailable.")
            cursor.execute("SELECT id FROM app.access_grants WITH (UPDLOCK,HOLDLOCK) WHERE github_account_id=?;",account_id)
            if cursor.fetchone() is not None:
                raise AccessDenied("GitHub trial access is unavailable.")
            w,g=uuid4(),uuid4()
            cursor.execute("INSERT app.workspaces(id,name,workspace_kind) VALUES (?,N'GitHub trial','trial');",str(w))
            cursor.execute("""
                INSERT app.access_grants(workspace_id,id,grant_kind,github_account_id,github_account_created_at,redeemed_at,expires_at)
                VALUES (?,?,'github_trial',?,CONVERT(datetimeoffset(0),?),SYSUTCDATETIME(),DATEADD(day,7,SYSUTCDATETIME()));
                """,str(w),str(g),account_id,created_at.astimezone(timezone.utc).isoformat())
            return self._session(cursor,w,g)
