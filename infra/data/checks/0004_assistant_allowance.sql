-- Run only by the administrator after migration 0004, before enabling any hosted AI.
-- No provider calls. All temporary grants, allowances, reservations and policy changes are rolled back.
SET NOCOUNT ON;
SET XACT_ABORT ON;
SET QUOTED_IDENTIFIER ON;
SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET NUMERIC_ROUNDABORT OFF;
BEGIN TRY
    BEGIN TRANSACTION;
    DECLARE @lock int;
    EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:billing',@LockMode='Exclusive',
        @LockOwner='Transaction',@LockTimeout=10000;
    IF @lock<0 THROW 51090,'Billing lock unavailable.',1;
    IF NOT EXISTS(SELECT 1 FROM dbo.schema_migrations WHERE version=4)
        OR NOT EXISTS(SELECT 1 FROM billing.policy WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
        OR NOT EXISTS(SELECT 1 FROM app.runtime_settings WHERE id=1 AND github_trial_enabled=0)
        OR EXISTS(SELECT 1 FROM billing.assistant_allowances WHERE enabled=1)
        THROW 51090,'Migration and disabled live policy required before verification.',1;
    DECLARE @w uniqueidentifier=NEWID(),@g uniqueidentifier=NEWID(),@request1 uniqueidentifier=NEWID(),
        @request2 uniqueidentifier=NEWID(),@request3 uniqueidentifier=NEWID(),@reservation uniqueidentifier,
        @period date=DATEFROMPARTS(YEAR(SYSUTCDATETIME()),MONTH(SYSUTCDATETIME()),1),
        @spent bigint=0,@held bigint=0;
    SELECT @spent=spent_microusd,@held=reserved_microusd FROM billing.monthly_usage WHERE period_start=@period;
    IF @spent+@held+20000>10000000 THROW 51090,'Insufficient room for rolled-back verification.',1;
    INSERT app.workspaces(id,name,workspace_kind) VALUES(@w,N'Rollback verification','private');
    INSERT app.access_grants(workspace_id,id,grant_kind,invite_token_digest,expires_at,redeemed_at,max_ai_cost_microusd,max_ai_requests)
        VALUES(@w,@g,'private_link',HASHBYTES('SHA2_256',CONVERT(nvarchar(36),@g)),DATEADD(day,1,SYSUTCDATETIME()),SYSUTCDATETIME(),3000,1);
    INSERT billing.assistant_allowances(workspace_id,grant_id,enabled,max_cost_microusd,max_requests)
        VALUES(@w,@g,1,1000,2);
    UPDATE billing.policy SET sponsored_ai_enabled=1,monthly_cap_microusd=@spent+@held+20000 WHERE id=1;
    EXEC billing.reserve_ai_usage @workspace_id=@w,@grant_id=@g,@request_key=@request1,
        @operation_kind='catalog_generation',@upper_bound_microusd=1000;
    SELECT @reservation=id FROM billing.reservations WHERE workspace_id=@w AND request_key=@request1;
    EXEC billing.finalize_ai_usage @workspace_id=@w,@reservation_id=@reservation,@outcome='settled',@actual_microusd=300;
    EXEC billing.reserve_assistant_usage @workspace_id=@w,@grant_id=@g,@request_key=@request2,@upper_bound_microusd=1000;
    SELECT @reservation=id FROM billing.reservations WHERE workspace_id=@w AND request_key=@request2;
    EXEC billing.finalize_ai_usage @workspace_id=@w,@reservation_id=@reservation,@outcome='settled',@actual_microusd=50;
    -- Reconciliation is idempotent.
    EXEC billing.finalize_ai_usage @workspace_id=@w,@reservation_id=@reservation,@outcome='settled',@actual_microusd=50;
    EXEC billing.reserve_assistant_usage @workspace_id=@w,@grant_id=@g,@request_key=@request3,@upper_bound_microusd=500;
    SELECT @reservation=id FROM billing.reservations WHERE workspace_id=@w AND request_key=@request3;
    EXEC billing.finalize_ai_usage @workspace_id=@w,@reservation_id=@reservation,@outcome='uncertain';
    IF NOT EXISTS(SELECT 1 FROM billing.grant_usage WHERE workspace_id=@w AND grant_id=@g
        AND spent_microusd=300 AND reserved_microusd=0 AND consumed_requests=1 AND reserved_requests=0)
        THROW 51090,'Ingestion allowance was changed by assistant.',1;
    IF NOT EXISTS(SELECT 1 FROM billing.assistant_allowances WHERE workspace_id=@w AND grant_id=@g
        AND spent_microusd=50 AND reserved_microusd=500 AND consumed_requests=1 AND reserved_requests=1)
        THROW 51090,'Assistant allowance calculation failed.',1;
    IF NOT EXISTS(SELECT 1 FROM billing.monthly_usage WHERE period_start=@period
        AND spent_microusd=@spent+350 AND reserved_microusd=@held+500)
        THROW 51090,'Shared monthly accounting failed.',1;
    ROLLBACK;
    PRINT 'PASS: separate assistant and ingestion counters, shared monthly cap and uncertain reservation; all test data rolled back.';
END TRY
BEGIN CATCH
    IF @@TRANCOUNT>0 ROLLBACK;
    THROW;
END CATCH;
-- The old procedure cannot be used as a shortcut for assistant requests.
BEGIN TRY
    DECLARE @fake uniqueidentifier=NEWID();
    EXEC billing.reserve_ai_usage @workspace_id=@fake,@grant_id=@fake,@request_key=@fake,
        @operation_kind='catalog_assistant',@upper_bound_microusd=1;
    THROW 51090,'Generic reserve accepted assistant operation.',1;
END TRY
BEGIN CATCH
    IF ERROR_NUMBER()<>51002 THROW;
    PRINT 'PASS: generic reserve rejects assistant operations.';
END CATCH;
BEGIN TRY
    DECLARE @denied uniqueidentifier=NEWID();
    EXEC billing.reserve_assistant_usage @workspace_id=@denied,@grant_id=@denied,@request_key=@denied,@upper_bound_microusd=1;
    THROW 51090,'Disabled assistant accepted a reservation.',1;
END TRY
BEGIN CATCH
    IF ERROR_NUMBER()<>51010 THROW;
    PRINT 'PASS: sponsored AI remains disabled.';
END CATCH;
