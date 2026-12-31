-- Extend the existing database; no new tables or Azure resources.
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
    DECLARE @migration_lock int;
    EXEC @migration_lock = sys.sp_getapplock
        @Resource = N'lavoisier:schema-migrations', @LockMode = 'Exclusive',
        @LockOwner = 'Transaction', @LockTimeout = 10000;
    IF @migration_lock < 0 THROW 51000, 'Could not acquire migration lock.', 1;
    IF OBJECT_ID(N'dbo.schema_migrations', N'U') IS NULL
        THROW 51060, 'Migration 0001 is required.', 1;
    IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version = 1)
        THROW 51060, 'Migration 0001 is required.', 1;
    IF EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version = 2)
    BEGIN
        COMMIT;
        PRINT 'Migration 0002 already applied.';
        RETURN;
    END;

    -- Track completion of uploads and retain a lifetime product count even
    -- when individual products are edited, archived, or removed later.
    ALTER TABLE app.ingestion_runs ADD
        uploads_ready_at datetime2(3) NULL,
        created_product_count int NOT NULL CONSTRAINT DF_ingestion_product_count DEFAULT 0,
        result_notice nvarchar(500) NULL;
    EXEC(N'ALTER TABLE app.ingestion_runs ADD CONSTRAINT CK_ingestion_product_count
        CHECK (created_product_count >= 0);');
    CREATE INDEX IX_ingestion_grant ON app.ingestion_runs(workspace_id,grant_id,status);

    ALTER TABLE app.products ADD
        ingestion_run_id uniqueidentifier NULL,
        review_notes_json nvarchar(max) NOT NULL CONSTRAINT DF_product_review_notes DEFAULT N'[]';
    EXEC(N'ALTER TABLE app.products ADD CONSTRAINT CK_product_review_notes
        CHECK (ISJSON(review_notes_json, ARRAY) = 1);');
    EXEC(N'ALTER TABLE app.products ADD CONSTRAINT FK_product_ingestion_run
        FOREIGN KEY (workspace_id,ingestion_run_id) REFERENCES app.ingestion_runs(workspace_id,id);');
    EXEC(N'CREATE INDEX IX_product_ingestion_run ON app.products(workspace_id,ingestion_run_id)
        WHERE ingestion_run_id IS NOT NULL;');
    DENY DELETE ON app.ingestion_runs TO lavoisier_application;
    INSERT INTO dbo.schema_migrations (version) VALUES (2);
    COMMIT;
    PRINT 'PASS: Lavoisier schema migration 0002 applied.';
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0 ROLLBACK;
    THROW;
END CATCH;
