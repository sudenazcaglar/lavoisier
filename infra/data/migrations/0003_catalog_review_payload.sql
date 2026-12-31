-- Preserve unresolved field and photo proposals separately from canonical data.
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
    IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=2)
        THROW 51090, 'Migration 0002 is required.', 1;
    IF EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=3)
    BEGIN
        COMMIT;
        PRINT 'Migration 0003 already applied.';
        RETURN;
    END;
    IF NOT EXISTS (SELECT 1 FROM billing.policy WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
       OR NOT EXISTS (SELECT 1 FROM app.runtime_settings WHERE id=1 AND github_trial_enabled=0)
        THROW 51090, 'Sponsored AI and public trials must remain disabled during migration.', 1;
    ALTER TABLE app.products ADD review_payload_json nvarchar(max) NOT NULL
        CONSTRAINT DF_products_review_payload DEFAULT N'{}';
    EXEC(N'ALTER TABLE app.products ADD CONSTRAINT CK_products_review_payload
          CHECK (ISJSON(review_payload_json, OBJECT)=1);');
    INSERT dbo.schema_migrations(version) VALUES(3);
    COMMIT;
    PRINT 'PASS: Lavoisier schema migration 0003 applied.';
END TRY
BEGIN CATCH
    IF @@TRANCOUNT>0 ROLLBACK;
    THROW;
END CATCH;
