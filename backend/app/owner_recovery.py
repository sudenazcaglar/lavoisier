"""One owner-approved recovery of the first ingestion run; never reanalyze the PDF."""
import argparse
import json
from contextlib import ExitStack
from uuid import UUID, uuid5

from .catalog_extraction import CatalogValidationError, build_catalog_request, MAX_COMPLETION_TOKENS
from .catalog_generation import generate_catalog
from .catalog_sources import attach_pdf_layout, prepare_source
from .config import load_settings
from .ingestion_data import IngestionDenied, SourceRecord, SqlIngestionStore
from .owner_test import verify_deployment
from .owner_test_access import _CLOSE
from .owner_test_plan import OwnerTestPlan, WORKSPACE_ID, GRANT_ID, COST_CAP_MICROUSD, PRODUCT_CAP
from .private_storage import PrivateStorage, source_blob_key, layout_blob_key
from .sql_data import SqlDatabase, SqlQuotaLedger

ORIGINAL_RUN = UUID("2eeb7a5c-54c6-432e-a884-0fe543e1ff8e")
RECOVERY_GRANT = uuid5(GRANT_ID, "one-approved-recovery")
RECOVERY_RUN = uuid5(ORIGINAL_RUN, "one-approved-recovery")
ORIGINAL_SPEND = 6464
APPROVED_ADDITIONAL_CAP = 70554

_BEGIN = """
IF USER_NAME() <> 'dbo' AND ISNULL(IS_ROLEMEMBER('db_owner'),0) <> 1
    THROW 51071, 'Database owner required.', 1;
IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
DECLARE @lock int;
EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:billing',
     @LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=5000;
IF @lock < 0 THROW 51071, 'Billing lock unavailable.', 1;
DECLARE @workspace uniqueidentifier=?, @oldgrant uniqueidentifier=?, @oldrun uniqueidentifier=?,
        @grant uniqueidentifier=?, @run uniqueidentifier=?, @spent bigint=?, @bound bigint=?, @cap bigint=?, @products int=?;
IF @spent+@bound>@cap OR @bound<=0 THROW 51071, 'Recovery exceeds approved cap.', 1;
IF NOT EXISTS (SELECT 1 FROM app.workspaces WHERE id=@workspace AND workspace_kind='owner' AND archived_at IS NULL)
    THROW 51071, 'Original owner workspace required.', 1;
IF NOT EXISTS (SELECT 1 FROM app.access_grants WHERE workspace_id=@workspace AND id=@oldgrant
               AND grant_kind='owner' AND revoked_at IS NOT NULL)
    THROW 51071, 'Original grant must remain revoked.', 1;
IF NOT EXISTS (SELECT 1 FROM app.ingestion_runs WHERE workspace_id=@workspace AND id=@oldrun
               AND grant_id=@oldgrant AND status='failed' AND created_product_count=0)
    THROW 51071, 'Original failed run required.', 1;
IF EXISTS (SELECT 1 FROM app.access_grants WHERE workspace_id=@workspace AND id=@grant)
 OR EXISTS (SELECT 1 FROM app.ingestion_runs WHERE workspace_id=@workspace AND id=@run)
    THROW 51071, 'Recovery already authorized; never repeat.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.grant_usage WHERE workspace_id=@workspace AND grant_id=@oldgrant
               AND spent_microusd=@spent AND reserved_microusd=0 AND consumed_requests=2 AND reserved_requests=0)
    THROW 51071, 'Original usage differs from approved audit.', 1;
IF (SELECT COUNT(*) FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@oldgrant)<>2
 OR NOT EXISTS (SELECT 1 FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@oldgrant
                AND operation_kind='pdf_layout' AND state='settled' AND actual_microusd=5000)
 OR NOT EXISTS (SELECT 1 FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@oldgrant
                AND operation_kind='catalog_generation' AND state='settled' AND actual_microusd=1464)
    THROW 51071, 'Original request settlement differs from approved audit.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.policy WITH (UPDLOCK,HOLDLOCK)
              WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
 OR NOT EXISTS (SELECT 1 FROM app.runtime_settings WITH (UPDLOCK,HOLDLOCK) WHERE id=1 AND github_trial_enabled=0)
    THROW 51071, 'Sponsored AI and public trials must be disabled.', 1;
IF EXISTS (SELECT 1 FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
           JOIN app.workspaces w ON w.id=g.workspace_id
           WHERE g.revoked_at IS NULL AND w.archived_at IS NULL
             AND (g.expires_at IS NULL OR g.expires_at>SYSUTCDATETIME())
             AND g.max_ai_cost_microusd>0 AND g.max_ai_requests>0)
    THROW 51071, 'Another sponsored allowance exists.', 1;
DECLARE @period date=DATEFROMPARTS(YEAR(SYSUTCDATETIME()),MONTH(SYSUTCDATETIME()),1);
IF EXISTS (SELECT 1 FROM billing.monthly_usage WHERE period_start=@period
           AND (reserved_microusd<>0 OR spent_microusd>@spent OR spent_microusd+@bound>@cap))
    THROW 51071, 'Unexpected monthly usage.', 1;
IF (SELECT COUNT(*) FROM app.ingestion_sources WHERE workspace_id=@workspace AND run_id=@oldrun)<>2
 OR (SELECT COUNT(*) FROM app.ingestion_sources i JOIN app.sources s ON s.workspace_id=i.workspace_id AND s.id=i.source_id
     WHERE i.workspace_id=@workspace AND i.run_id=@oldrun AND s.deleted_at IS NULL
       AND ((s.source_kind='pdf' AND i.status='processed' AND i.extracted_blob_key IS NOT NULL
             AND i.provider_operation_id IS NOT NULL) OR (s.source_kind='photo' AND i.status='queued')) )<>2
    THROW 51071, 'Original source state differs from approved audit.', 1;
INSERT app.access_grants(workspace_id,id,grant_kind,label,expires_at,max_ai_cost_microusd,max_ai_requests,max_ai_products)
VALUES(@workspace,@grant,'owner',N'One approved recovery request',DATEADD(minute,30,SYSUTCDATETIME()),@bound,1,@products);
INSERT app.ingestion_runs(workspace_id,id,grant_id,uploads_ready_at)
VALUES(@workspace,@run,@grant,SYSUTCDATETIME());
INSERT app.ingestion_sources(workspace_id,run_id,source_id,status,provider_operation_id,extracted_blob_key)
SELECT workspace_id,@run,source_id,status,provider_operation_id,extracted_blob_key
FROM app.ingestion_sources WHERE workspace_id=@workspace AND run_id=@oldrun;
UPDATE billing.policy SET sponsored_ai_enabled=1,monthly_cap_microusd=@cap WHERE id=1;
"""


def recovery_bound(plan):
    bound = plan.generation_quote.cost(plan.generation_quote.input_token_ceiling, MAX_COMPLETION_TOKENS)
    if bound != APPROVED_ADDITIONAL_CAP or ORIGINAL_SPEND + bound > COST_CAP_MICROUSD:
        raise IngestionDenied("The current quote differs from the approved recovery.")
    return bound


def open_recovery(database, bound):
    if bound != APPROVED_ADDITIONAL_CAP:
        raise IngestionDenied("The recovery reservation was not approved.")
    with database.session(transactional=True) as cursor:
        cursor.execute(_BEGIN, str(WORKSPACE_ID), str(GRANT_ID), str(ORIGINAL_RUN),
                       str(RECOVERY_GRANT), str(RECOVERY_RUN), ORIGINAL_SPEND, bound,
                       COST_CAP_MICROUSD, PRODUCT_CAP)


def close_recovery(database):
    with database.session(transactional=True) as cursor:
        cursor.execute(_CLOSE, str(WORKSPACE_ID), str(RECOVERY_GRANT), COST_CAP_MICROUSD)


def read_original(database):
    with database.session() as cursor:
        cursor.execute("""SELECT s.id,s.original_name,s.source_kind,s.content_type,s.byte_size,s.sha256,
                                 s.blob_key,s.deleted_at,i.status,i.extracted_blob_key,i.provider_operation_id
                          FROM app.ingestion_sources i JOIN app.sources s ON s.workspace_id=i.workspace_id AND s.id=i.source_id
                          WHERE i.workspace_id=? AND i.run_id=? ORDER BY s.id""", str(WORKSPACE_ID), str(ORIGINAL_RUN))
        rows = cursor.fetchall()
    if len(rows) != 2 or {r[2] for r in rows} != {"pdf", "photo"}:
        raise IngestionDenied("Exactly the two original sources are required.")
    records = []
    for r in rows:
        sid = UUID(str(r[0]))
        if r[7] is not None or r[6] != source_blob_key(WORKSPACE_ID, sid):
            raise IngestionDenied("Original source is unavailable.")
        if r[2] == "pdf":
            if r[8] != "processed" or r[9] != layout_blob_key(WORKSPACE_ID, ORIGINAL_RUN, sid) or not r[10]:
                raise IngestionDenied("The recorded original PDF layout is unavailable.")
        elif r[8] != "queued":
            raise IngestionDenied("Unexpected original photo state.")
        records.append(SourceRecord(sid,r[1],r[2],r[3],int(r[4]),bytes(r[5]).hex()))
    return tuple(records)


def prepare_recovery(records, storage, plan):
    if len(records) != 2 or {r.kind for r in records} != {"pdf", "photo"}:
        raise IngestionDenied("Exactly the original PDF and photo are required.")
    prepared = []
    photos = {}
    for record in records:
        data = storage.get_source(WORKSPACE_ID, record.source_id, expected_size=record.byte_size, expected_hash=record.sha256)
        source = prepare_source(record.source_id, record.original_name, data)
        if source.kind != record.kind or source.sha256 != record.sha256:
            raise IngestionDenied("Original source metadata differs.")
        prepared.append(source)
        if source.image is not None:
            photos[source.source_id] = source.image
    plan.check_sources(prepared)
    resolved = []
    for source in prepared:
        if source.kind == "pdf":
            saved = json.loads(storage.get_layout(WORKSPACE_ID, ORIGINAL_RUN, source.source_id))
            if not isinstance(saved, dict) or set(saved) != {"contents", "usage"}:
                raise IngestionDenied("Invalid cached PDF layout.")
            usage = saved["usage"]
            if (not isinstance(usage, dict) or type(usage.get("documentPagesStandard")) is not int
                    or usage["documentPagesStandard"] != 1
                    or any(k != "documentPagesStandard" and v not in (None, 0) for k,v in usage.items())):
                raise IngestionDenied("Cached layout usage differs from the original audit.")
            source = attach_pdf_layout(source, saved["contents"])
        resolved.append(source)
    request = build_catalog_request(resolved, product_limit=PRODUCT_CAP)
    plan.check_request(request)
    return request, photos


def complete_recovery(job, records, request, photos, *, store, storage, ledger, model, plan):
    if (job is None or (job.workspace_id,job.run_id,job.grant_id) != (WORKSPACE_ID,RECOVERY_RUN,RECOVERY_GRANT)
            or job.product_limit != PRODUCT_CAP or job.sources != records):
        raise IngestionDenied("The claimed recovery differs from the checked originals.")
    plan.check_request(request)
    recovery_bound(plan)
    try:
        draft = generate_catalog(request, workspace_id=WORKSPACE_ID, grant_id=RECOVERY_GRANT,
                                 request_key=uuid5(RECOVERY_RUN, "catalog-generation"),
                                 ledger=ledger, model=model, approved_quote=plan.generation_quote)
        linked = {e.source_id for item in draft.products for e in item.evidence
                  if e.evidence_type == "visual_observation"}
        keys = {sid: storage.put_catalog_photo(WORKSPACE_ID, RECOVERY_RUN, sid, photos[sid])
                for sid in linked if sid in photos}
        return store.save_draft(job, draft, photo_keys=keys)
    except Exception:
        store.fail_run(job, "processing_failed")
        raise


def run(settings, plan):
    from .foundry import FoundryClient
    with ExitStack() as stack:
        database = SqlDatabase(settings)
        stack.callback(database.close)
        storage = PrivateStorage(settings)
        stack.callback(storage.close)
        records = read_original(database)
        request, photos = prepare_recovery(records, storage, plan)
        print("PASS: original files and stored single-page PDF layout validated; no PDF analysis call.")
        if input("Type RUN OWNER RECOVERY to authorize exactly one additional model request: ") != "RUN OWNER RECOVERY":
            print("Cancelled without authorizing a metered request.")
            return
        model = stack.enter_context(FoundryClient(settings))
        store = SqlIngestionStore(database)
        try:
            open_recovery(database, recovery_bound(plan))
            print(f"Private recovery run: {RECOVERY_RUN}", flush=True)
            job = store.claim(WORKSPACE_ID, RECOVERY_RUN)
            products = complete_recovery(job, records, request, photos, store=store, storage=storage,
                                         ledger=SqlQuotaLedger(database), model=model, plan=plan)
            if not products:
                raise IngestionDenied("No reviewable draft was created.")
            print(f"PASS: {len(products)} reviewable product draft(s) saved.", flush=True)
        finally:
            close_recovery(database)
            print("PASS: recovery access revoked; original grant unchanged.", flush=True)
            try:
                with database.session() as cursor:
                    cursor.execute("""SELECT spent_microusd,reserved_microusd,consumed_requests,reserved_requests
                                      FROM billing.grant_usage WHERE workspace_id=? AND grant_id=?""",
                                   str(WORKSPACE_ID),str(RECOVERY_GRANT))
                    row = cursor.fetchone()
                if row:
                    print(f"Recovery spend estimate: ${row[0]/1_000_000:.6f}; held reserve: ${row[1]/1_000_000:.6f}; "
                          f"total metered spend estimate: ${(ORIGINAL_SPEND+row[0])/1_000_000:.6f}; "
                          f"settled requests: {row[2]}; unresolved requests: {row[3]}", flush=True)
                else:
                    print("No recovery request reservation recorded.")
            except Exception:
                print("IMPORTANT: usage audit unavailable; inspect SQL before any further processing.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("plan", "execute", "close"):
        mode.add_argument("--"+name, action="store_true")
    parser.add_argument("--resource-group",default="rg-lavoisier-dev")
    parser.add_argument("--input-rate",type=int)
    parser.add_argument("--output-rate",type=int)
    parser.add_argument("--pdf-rate",type=int)
    args = parser.parse_args()
    try:
        if args.close:
            settings = load_settings()
            if settings.environment != "development":
                raise IngestionDenied("Use the owner development session.")
            database = SqlDatabase(settings)
            try:
                close_recovery(database)
                print("PASS: recovery closure checked.")
            finally:
                database.close()
            return 0
        plan = OwnerTestPlan(args.input_rate,args.output_rate,args.pdf_rate)
        bound = recovery_bound(plan)
        print(f"Approved additional reservation: ${bound/1_000_000:.6f}; total upper estimate: ${(ORIGINAL_SPEND+bound)/1_000_000:.6f}")
        print("Limits: one generation request; cached PDF layout; no retries, new source uploads or embeddings.")
        if args.plan:
            return 0
        settings = load_settings()
        verify_deployment(settings,args.resource_group)
        run(settings,plan)
        return 0
    except CatalogValidationError as exc:
        print(f"STOP: CatalogValidationError. {exc} Do not rerun recovery.")
    except (Exception,KeyboardInterrupt) as exc:
        print(f"STOP: {type(exc).__name__}. Do not rerun recovery. Check closure and usage.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
