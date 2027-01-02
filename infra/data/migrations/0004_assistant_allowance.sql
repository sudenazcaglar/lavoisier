-- Separate assistant lifetime allowances; reuse the shared monthly hard gate and reservation audit.
-- No allowance is created or enabled by this migration.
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
    EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:schema-migrations',
         @LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=10000;
    IF @lock<0 THROW 51090, 'Schema lock unavailable.', 1;
    IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=3)
        THROW 51090, 'Migration 0003 is required.', 1;
    IF EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=4)
    BEGIN
        COMMIT;
        PRINT 'Migration 0004 already applied.';
        RETURN;
    END;
    EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:billing',
         @LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=10000;
    IF @lock<0 THROW 51090, 'Billing lock unavailable.', 1;
    IF NOT EXISTS (SELECT 1 FROM billing.policy WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
       OR NOT EXISTS (SELECT 1 FROM app.runtime_settings WHERE id=1 AND github_trial_enabled=0)
        THROW 51090, 'Sponsored AI and public trials must remain disabled during migration.', 1;
    IF EXISTS (SELECT 1 FROM billing.reservations WHERE operation_kind='catalog_assistant')
        THROW 51090, 'Review historical assistant reservations before migrating.', 1;

    CREATE TABLE billing.assistant_allowances (
        workspace_id uniqueidentifier NOT NULL,
        grant_id uniqueidentifier NOT NULL,
        enabled bit NOT NULL DEFAULT 0,
        max_cost_microusd bigint NOT NULL DEFAULT 0 CHECK (max_cost_microusd BETWEEN 0 AND 10000000),
        max_requests int NOT NULL DEFAULT 0 CHECK (max_requests >= 0),
        reserved_microusd bigint NOT NULL DEFAULT 0 CHECK (reserved_microusd >= 0),
        spent_microusd bigint NOT NULL DEFAULT 0 CHECK (spent_microusd >= 0),
        reserved_requests int NOT NULL DEFAULT 0 CHECK (reserved_requests >= 0),
        consumed_requests int NOT NULL DEFAULT 0 CHECK (consumed_requests >= 0),
        CONSTRAINT PK_assistant_allowances PRIMARY KEY (workspace_id,grant_id),
        CONSTRAINT FK_assistant_allowance_grant FOREIGN KEY (workspace_id,grant_id) REFERENCES app.access_grants(workspace_id,id),
        CONSTRAINT CK_assistant_allowance_enabled CHECK (enabled=0 OR (max_cost_microusd>0 AND max_requests>0))
    );

    EXEC(N'CREATE OR ALTER PROCEDURE billing.reserve_ai_usage
    @workspace_id uniqueidentifier,
    @grant_id uniqueidentifier,
    @request_key uniqueidentifier,
    @operation_kind varchar(40),
    @upper_bound_microusd bigint
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    IF @upper_bound_microusd IS NULL OR @upper_bound_microusd < 1 OR @upper_bound_microusd > 10000000
        THROW 51001, ''A positive, bounded cost reservation is required.'', 1;
    IF @operation_kind IS NULL OR @operation_kind NOT IN (''catalog_generation'',''pdf_layout'',''catalog_embedding'') OR @request_key IS NULL
        THROW 51002, ''An operation and idempotency key are required.'', 1;
    BEGIN TRY
        BEGIN TRANSACTION;
        DECLARE @lock int, @enabled bit, @cap bigint, @grant_cap bigint, @request_cap int, @kind varchar(20);
        EXEC @lock = sys.sp_getapplock @Resource = N''lavoisier:billing'', @LockMode = ''Exclusive'',
            @LockOwner = ''Transaction'', @LockTimeout = 5000;
        IF @lock < 0 THROW 51003, ''Unable to reserve usage safely.'', 1;

        SELECT @enabled = sponsored_ai_enabled, @cap = monthly_cap_microusd
            FROM billing.policy WITH (UPDLOCK,HOLDLOCK) WHERE id = 1;
        IF ISNULL(@enabled,0) = 0 OR ISNULL(@cap,0) = 0
            THROW 51010, ''Sponsored AI is disabled.'', 1;

        SELECT @grant_cap = g.max_ai_cost_microusd, @request_cap = g.max_ai_requests, @kind = g.grant_kind
            FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
            JOIN app.workspaces w ON w.id = g.workspace_id AND w.archived_at IS NULL
            WHERE g.workspace_id = @workspace_id AND g.id = @grant_id
                AND g.revoked_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > SYSUTCDATETIME())
                AND (g.redeemed_at IS NOT NULL OR g.grant_kind = ''owner'');
        IF @kind IS NULL THROW 51011, ''No active access grant.'', 1;
        IF @kind = ''github_trial'' AND NOT EXISTS (
            SELECT 1 FROM app.runtime_settings WITH (UPDLOCK,HOLDLOCK) WHERE id = 1 AND github_trial_enabled = 1
        ) THROW 51012, ''Public GitHub trials are disabled.'', 1;

        IF EXISTS (SELECT 1 FROM billing.reservations WHERE workspace_id = @workspace_id AND request_key = @request_key)
            THROW 51013, ''Request already reserved; do not submit another provider request.'', 1;

        DECLARE @now datetime2(3) = SYSUTCDATETIME();
        DECLARE @period date = DATEFROMPARTS(YEAR(@now), MONTH(@now), 1);
        IF NOT EXISTS (SELECT 1 FROM billing.monthly_usage WHERE period_start = @period)
            INSERT INTO billing.monthly_usage (period_start) VALUES (@period);
        IF NOT EXISTS (SELECT 1 FROM billing.grant_usage WHERE workspace_id = @workspace_id AND grant_id = @grant_id)
            INSERT INTO billing.grant_usage (workspace_id,grant_id) VALUES (@workspace_id,@grant_id);

        IF NOT EXISTS (
            SELECT 1 FROM billing.monthly_usage WHERE period_start = @period
                AND spent_microusd + reserved_microusd <= @cap - @upper_bound_microusd
        ) THROW 51014, ''Monthly sponsored AI allowance exhausted.'', 1;
        IF NOT EXISTS (
            SELECT 1 FROM billing.grant_usage WHERE workspace_id = @workspace_id AND grant_id = @grant_id
                AND spent_microusd + reserved_microusd <= @grant_cap - @upper_bound_microusd
                AND consumed_requests + reserved_requests < @request_cap
        ) THROW 51015, ''Grant AI allowance exhausted.'', 1;

        DECLARE @reservation_id uniqueidentifier = NEWID();
        UPDATE billing.monthly_usage SET reserved_microusd = reserved_microusd + @upper_bound_microusd WHERE period_start = @period;
        UPDATE billing.grant_usage SET reserved_microusd = reserved_microusd + @upper_bound_microusd,
            reserved_requests = reserved_requests + 1 WHERE workspace_id = @workspace_id AND grant_id = @grant_id;
        INSERT INTO billing.reservations (workspace_id,id,grant_id,period_start,request_key,operation_kind,reserved_microusd)
            VALUES (@workspace_id,@reservation_id,@grant_id,@period,@request_key,@operation_kind,@upper_bound_microusd);
        COMMIT;
        SELECT @reservation_id AS reservation_id, @period AS period_start;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0 ROLLBACK;
        THROW;
    END CATCH;
END;');
    EXEC(N'CREATE PROCEDURE billing.reserve_assistant_usage
    @workspace_id uniqueidentifier,
    @grant_id uniqueidentifier,
    @request_key uniqueidentifier,
    @upper_bound_microusd bigint
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    IF @upper_bound_microusd IS NULL OR @upper_bound_microusd < 1 OR @upper_bound_microusd > 10000000
        THROW 51001, ''A positive, bounded cost reservation is required.'', 1;
    IF @request_key IS NULL
        THROW 51002, ''An operation and idempotency key are required.'', 1;
    BEGIN TRY
        BEGIN TRANSACTION;
        DECLARE @lock int, @enabled bit, @cap bigint, @grant_cap bigint, @request_cap int, @kind varchar(20);
        EXEC @lock = sys.sp_getapplock @Resource = N''lavoisier:billing'', @LockMode = ''Exclusive'',
            @LockOwner = ''Transaction'', @LockTimeout = 5000;
        IF @lock < 0 THROW 51003, ''Unable to reserve usage safely.'', 1;

        SELECT @enabled = sponsored_ai_enabled, @cap = monthly_cap_microusd
            FROM billing.policy WITH (UPDLOCK,HOLDLOCK) WHERE id = 1;
        IF ISNULL(@enabled,0) = 0 OR ISNULL(@cap,0) = 0
            THROW 51010, ''Sponsored AI is disabled.'', 1;

        SELECT @kind = g.grant_kind
            FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
            JOIN app.workspaces w ON w.id = g.workspace_id AND w.archived_at IS NULL
            WHERE g.workspace_id = @workspace_id AND g.id = @grant_id
                AND g.revoked_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > SYSUTCDATETIME())
                AND (g.redeemed_at IS NOT NULL OR g.grant_kind = ''owner'');
        IF @kind IS NULL THROW 51011, ''No active access grant.'', 1;
        IF @kind NOT IN (''owner'',''private_link'',''private_email'')
            THROW 51012, ''Assistant access is private only.'', 1;

        SELECT @grant_cap = max_cost_microusd, @request_cap = max_requests
            FROM billing.assistant_allowances WITH (UPDLOCK,HOLDLOCK)
            WHERE workspace_id = @workspace_id AND grant_id = @grant_id AND enabled = 1;
        IF @grant_cap IS NULL OR @request_cap IS NULL
            THROW 51015, ''No dedicated assistant allowance.'', 1;

        IF EXISTS (SELECT 1 FROM billing.reservations WHERE workspace_id = @workspace_id AND request_key = @request_key)
            THROW 51013, ''Request already reserved; do not submit another provider request.'', 1;

        DECLARE @now datetime2(3) = SYSUTCDATETIME();
        DECLARE @period date = DATEFROMPARTS(YEAR(@now), MONTH(@now), 1);
        IF NOT EXISTS (SELECT 1 FROM billing.monthly_usage WHERE period_start = @period)
            INSERT INTO billing.monthly_usage (period_start) VALUES (@period);
        IF NOT EXISTS (SELECT 1 FROM billing.grant_usage WHERE workspace_id = @workspace_id AND grant_id = @grant_id)
            INSERT INTO billing.grant_usage (workspace_id,grant_id) VALUES (@workspace_id,@grant_id);

        IF NOT EXISTS (
            SELECT 1 FROM billing.monthly_usage WHERE period_start = @period
                AND spent_microusd + reserved_microusd <= @cap - @upper_bound_microusd
        ) THROW 51014, ''Monthly sponsored AI allowance exhausted.'', 1;
        IF NOT EXISTS (
            SELECT 1 FROM billing.assistant_allowances WHERE workspace_id = @workspace_id AND grant_id = @grant_id
                AND spent_microusd + reserved_microusd <= @grant_cap - @upper_bound_microusd
                AND consumed_requests + reserved_requests < @request_cap
        ) THROW 51015, ''Assistant allowance exhausted.'', 1;

        DECLARE @reservation_id uniqueidentifier = NEWID();
        UPDATE billing.monthly_usage SET reserved_microusd = reserved_microusd + @upper_bound_microusd WHERE period_start = @period;
        UPDATE billing.assistant_allowances SET reserved_microusd = reserved_microusd + @upper_bound_microusd,
            reserved_requests = reserved_requests + 1 WHERE workspace_id = @workspace_id AND grant_id = @grant_id;
        INSERT INTO billing.reservations (workspace_id,id,grant_id,period_start,request_key,operation_kind,reserved_microusd)
            VALUES (@workspace_id,@reservation_id,@grant_id,@period,@request_key,''catalog_assistant'',@upper_bound_microusd);
        COMMIT;
        SELECT @reservation_id AS reservation_id, @period AS period_start;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0 ROLLBACK;
        THROW;
    END CATCH;
END;');
    EXEC(N'CREATE OR ALTER PROCEDURE billing.finalize_ai_usage
    @workspace_id uniqueidentifier,
    @reservation_id uniqueidentifier,
    @outcome varchar(16),
    @actual_microusd bigint = NULL
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    IF @outcome IS NULL OR @outcome NOT IN (''settled'',''released'',''uncertain'')
        OR (@outcome = ''settled'' AND (@actual_microusd IS NULL OR @actual_microusd < 0))
        OR (@outcome <> ''settled'' AND @actual_microusd IS NOT NULL)
        THROW 51020, ''Invalid usage finalization.'', 1;
    BEGIN TRY
        BEGIN TRANSACTION;
        DECLARE @lock int, @state varchar(16), @grant_id uniqueidentifier, @period date,
            @reserved bigint, @previous_actual bigint, @operation varchar(40);
        EXEC @lock = sys.sp_getapplock @Resource = N''lavoisier:billing'', @LockMode = ''Exclusive'',
            @LockOwner = ''Transaction'', @LockTimeout = 5000;
        IF @lock < 0 THROW 51003, ''Unable to finalize usage safely.'', 1;

        SELECT @state = state, @grant_id = grant_id, @period = period_start,
            @reserved = reserved_microusd, @previous_actual = actual_microusd, @operation = operation_kind
            FROM billing.reservations WITH (UPDLOCK,HOLDLOCK)
            WHERE workspace_id = @workspace_id AND id = @reservation_id;
        IF @state IS NULL THROW 51021, ''Reservation not found.'', 1;
        IF @state IN (''settled'',''released'')
        BEGIN
            IF @state <> @outcome OR ISNULL(@previous_actual,-1) <> ISNULL(@actual_microusd,-1)
                THROW 51022, ''Reservation already finalized with a different outcome.'', 1;
            COMMIT;
            RETURN;
        END;

        IF @outcome = ''uncertain''
        BEGIN
            -- Keep the complete reservation when a provider may have charged.
            UPDATE billing.reservations SET state = ''uncertain''
                WHERE workspace_id = @workspace_id AND id = @reservation_id;
            COMMIT;
            RETURN;
        END;

        DECLARE @spent bigint = ISNULL(@actual_microusd,0);
        UPDATE billing.monthly_usage SET reserved_microusd = reserved_microusd - @reserved,
            spent_microusd = spent_microusd + @spent WHERE period_start = @period;
        IF @operation = ''catalog_assistant''
        BEGIN
            UPDATE billing.assistant_allowances SET reserved_microusd = reserved_microusd - @reserved,
            spent_microusd = spent_microusd + @spent,
            reserved_requests = reserved_requests - 1,
            consumed_requests = consumed_requests + CASE WHEN @outcome = ''settled'' THEN 1 ELSE 0 END
            WHERE workspace_id = @workspace_id AND grant_id = @grant_id;
            IF @@ROWCOUNT <> 1 THROW 51021, ''Assistant allowance unavailable for reconciliation.'', 1;
        END
        ELSE
        BEGIN
            UPDATE billing.grant_usage SET reserved_microusd = reserved_microusd - @reserved,
            spent_microusd = spent_microusd + @spent,
            reserved_requests = reserved_requests - 1,
            consumed_requests = consumed_requests + CASE WHEN @outcome = ''settled'' THEN 1 ELSE 0 END
            WHERE workspace_id = @workspace_id AND grant_id = @grant_id;
        END;
        UPDATE billing.reservations SET state = @outcome, actual_microusd = @actual_microusd,
            finalized_at = SYSUTCDATETIME() WHERE workspace_id = @workspace_id AND id = @reservation_id;

        -- Record the actual cost even when an estimate was wrong; stop all
        -- new sponsored requests until the owner reviews the cost assumptions.
        IF @spent > @reserved UPDATE billing.policy SET sponsored_ai_enabled = 0 WHERE id = 1;
        COMMIT;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0 ROLLBACK;
        THROW;
    END CATCH;
END;');
    GRANT EXECUTE ON billing.reserve_assistant_usage TO lavoisier_application;
    DENY INSERT,UPDATE,DELETE ON billing.assistant_allowances TO lavoisier_application;
    INSERT dbo.schema_migrations(version) VALUES(4);
    COMMIT;
    PRINT 'PASS: Lavoisier schema migration 0004 applied; assistant has no enabled allowances.';
END TRY
BEGIN CATCH
    IF @@TRANCOUNT>0 ROLLBACK;
    THROW;
END CATCH;

