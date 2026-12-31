"""Owner-only, expiring, non-renewable authorization for the first live test.

These statements require the database owner, not the application runtime role.
They reuse the existing billing lock, tables and reservation procedures.
"""
from .owner_test_plan import WORKSPACE_ID, GRANT_ID, COST_CAP_MICROUSD, REQUEST_CAP, PRODUCT_CAP
from .sql_data import SqlDatabase

_BEGIN = """
IF USER_NAME() <> 'dbo' AND ISNULL(IS_ROLEMEMBER('db_owner'),0) <> 1
    THROW 51070, 'Database owner required.', 1;
IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
DECLARE @lock int;
EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:billing',
     @LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=5000;
IF @lock < 0 THROW 51070, 'Billing lock unavailable.', 1;
DECLARE @workspace uniqueidentifier=?, @grant uniqueidentifier=?, @cap bigint=?,
        @requests int=?, @products int=?;
IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=2)
    THROW 51070, 'Ingestion migration required.', 1;
IF EXISTS (SELECT 1 FROM app.workspaces WHERE id=@workspace)
    THROW 51070, 'The one-time owner test has already been authorized.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.policy WITH (UPDLOCK,HOLDLOCK)
              WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
    THROW 51070, 'Sponsored AI must be disabled before the owner test.', 1;
IF NOT EXISTS (SELECT 1 FROM app.runtime_settings WITH (UPDLOCK,HOLDLOCK)
              WHERE id=1 AND github_trial_enabled=0)
    THROW 51070, 'Public trials must be disabled.', 1;
-- Never turn the global policy on in the presence of another live allowance.
IF EXISTS (SELECT 1 FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
           JOIN app.workspaces w ON w.id=g.workspace_id
           WHERE g.revoked_at IS NULL AND w.archived_at IS NULL
             AND (g.expires_at IS NULL OR g.expires_at>SYSUTCDATETIME())
             AND g.max_ai_cost_microusd>0 AND g.max_ai_requests>0)
    THROW 51070, 'Another sponsored allowance exists.', 1;
DECLARE @period date=DATEFROMPARTS(YEAR(SYSUTCDATETIME()),MONTH(SYSUTCDATETIME()),1);
IF EXISTS (SELECT 1 FROM billing.monthly_usage WHERE period_start=@period
           AND spent_microusd+reserved_microusd>0)
    THROW 51070, 'Existing monthly usage requires owner review.', 1;
INSERT app.workspaces(id,name,workspace_kind) VALUES(@workspace,N'First live ingestion test','owner');
INSERT app.access_grants(workspace_id,id,grant_kind,label,expires_at,
                         max_ai_cost_microusd,max_ai_requests,max_ai_products)
VALUES(@workspace,@grant,'owner',N'One-time owner test',DATEADD(minute,30,SYSUTCDATETIME()),
       @cap,@requests,@products);
UPDATE billing.policy SET sponsored_ai_enabled=1,monthly_cap_microusd=@cap WHERE id=1;
"""

_CLOSE = """
IF USER_NAME() <> 'dbo' AND ISNULL(IS_ROLEMEMBER('db_owner'),0) <> 1
    THROW 51070, 'Database owner required.', 1;
IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
DECLARE @lock int;
EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:billing',
     @LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=5000;
IF @lock < 0 THROW 51070, 'Billing lock unavailable.', 1;
DECLARE @workspace uniqueidentifier=?, @grant uniqueidentifier=?, @cap bigint=?;
IF EXISTS (SELECT 1 FROM app.access_grants WITH (UPDLOCK,HOLDLOCK)
           WHERE workspace_id=@workspace AND id=@grant AND grant_kind='owner' AND revoked_at IS NULL)
BEGIN
    IF NOT EXISTS (SELECT 1 FROM billing.policy WHERE id=1 AND monthly_cap_microusd=@cap)
        THROW 51070, 'Unexpected billing policy; review manually.', 1;
    UPDATE app.access_grants SET revoked_at=SYSUTCDATETIME()
      WHERE workspace_id=@workspace AND id=@grant;
    UPDATE billing.policy SET sponsored_ai_enabled=0,monthly_cap_microusd=0 WHERE id=1;
END;
"""


def open_owner_test(database: SqlDatabase) -> None:
    with database.session(transactional=True) as cursor:
        cursor.execute(_BEGIN, str(WORKSPACE_ID), str(GRANT_ID), COST_CAP_MICROUSD, REQUEST_CAP, PRODUCT_CAP)


def close_owner_test(database: SqlDatabase) -> None:
    # Preserve all usage history, uncertain reservations, and draft products.
    with database.session(transactional=True) as cursor:
        cursor.execute(_CLOSE, str(WORKSPACE_ID), str(GRANT_ID), COST_CAP_MICROUSD)
