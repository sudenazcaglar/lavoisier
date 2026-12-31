"""One approved live validation of the product-scoped proposal engine.

The original two runs and their grants remain unchanged. Reuse the original
source blobs and cached layout; allow only one new generation reservation.
"""
import argparse
import json
from contextlib import ExitStack
from decimal import Decimal
from uuid import uuid5

from .catalog_extraction import CatalogValidationError, MAX_COMPLETION_TOKENS
from .catalog_generation import GenerationArchive, generate_catalog, replay_proposal
from .config import load_settings
from .ingestion_data import IngestionDenied, SqlIngestionStore
from .owner_recovery import (ORIGINAL_RUN, RECOVERY_RUN, RECOVERY_GRANT, ORIGINAL_SPEND,
                             APPROVED_ADDITIONAL_CAP, read_original, prepare_recovery)
from .owner_test import verify_deployment
from .owner_test_access import _CLOSE
from .owner_test_plan import OwnerTestPlan, WORKSPACE_ID, GRANT_ID, COST_CAP_MICROUSD, PRODUCT_CAP
from .private_storage import PrivateStorage
from .sql_data import SqlDatabase, SqlQuotaLedger

QUALITY_GRANT = uuid5(GRANT_ID,"one-approved-quality-validation-v2")
QUALITY_RUN = uuid5(ORIGINAL_RUN,"one-approved-quality-validation-v2")
RECOVERY_SPEND = 2206
PRIOR_SPEND = ORIGINAL_SPEND + RECOVERY_SPEND
QUALITY_CAP = PRIOR_SPEND + APPROVED_ADDITIONAL_CAP

_BEGIN = """
IF USER_NAME() <> 'dbo' AND ISNULL(IS_ROLEMEMBER('db_owner'),0) <> 1
    THROW 51094, 'Database owner required.', 1;
IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
DECLARE @lock int;
EXEC @lock=sys.sp_getapplock @Resource=N'lavoisier:billing',
     @LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=5000;
IF @lock < 0 THROW 51094, 'Billing lock unavailable.', 1;
DECLARE @workspace uniqueidentifier=?, @oldgrant uniqueidentifier=?, @oldrun uniqueidentifier=?,
        @recoverygrant uniqueidentifier=?, @recoveryrun uniqueidentifier=?,
        @grant uniqueidentifier=?, @run uniqueidentifier=?, @oldspent bigint=?, @recoveryspent bigint=?,
        @bound bigint=?, @cap bigint=?, @products int=?;
IF @oldspent+@recoveryspent+@bound<>@cap OR @bound<=0 OR @cap>100000
    THROW 51094, 'Quality validation exceeds approved cumulative reservation.', 1;
IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=3)
    THROW 51094, 'Review migration is required.', 1;
IF NOT EXISTS (SELECT 1 FROM app.workspaces WHERE id=@workspace AND workspace_kind='owner' AND archived_at IS NULL)
    THROW 51094, 'Original owner workspace required.', 1;
IF (SELECT COUNT(*) FROM app.access_grants WHERE workspace_id=@workspace
        AND id IN (@oldgrant,@recoverygrant) AND grant_kind='owner' AND revoked_at IS NOT NULL)<>2
    THROW 51094, 'Previous grants must remain revoked.', 1;
IF NOT EXISTS (SELECT 1 FROM app.ingestion_runs WHERE workspace_id=@workspace AND id=@oldrun
        AND grant_id=@oldgrant AND status='failed' AND created_product_count=0)
 OR NOT EXISTS (SELECT 1 FROM app.ingestion_runs WHERE workspace_id=@workspace AND id=@recoveryrun
        AND grant_id=@recoverygrant AND status='needs_review' AND created_product_count=3)
    THROW 51094, 'The previous runs differ from the audited state.', 1;
IF EXISTS (SELECT 1 FROM app.access_grants WHERE workspace_id=@workspace AND id=@grant)
 OR EXISTS (SELECT 1 FROM app.ingestion_runs WHERE workspace_id=@workspace AND id=@run)
    THROW 51094, 'Quality validation was already authorized; never repeat.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.grant_usage WHERE workspace_id=@workspace AND grant_id=@oldgrant
        AND spent_microusd=@oldspent AND reserved_microusd=0 AND consumed_requests=2 AND reserved_requests=0)
 OR NOT EXISTS (SELECT 1 FROM billing.grant_usage WHERE workspace_id=@workspace AND grant_id=@recoverygrant
        AND spent_microusd=@recoveryspent AND reserved_microusd=0 AND consumed_requests=1 AND reserved_requests=0)
    THROW 51094, 'Previous usage differs from the approved audit.', 1;
IF EXISTS (SELECT 1 FROM billing.grant_usage WHERE workspace_id=@workspace
        AND grant_id NOT IN (@oldgrant,@recoverygrant)
        AND (spent_microusd>0 OR reserved_microusd>0 OR consumed_requests>0 OR reserved_requests>0))
    THROW 51094, 'Unexpected additional usage in owner workspace.', 1;
IF (SELECT COUNT(*) FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@oldgrant)<>2
 OR (SELECT COUNT(*) FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@recoverygrant)<>1
 OR NOT EXISTS (SELECT 1 FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@oldgrant
        AND operation_kind='pdf_layout' AND state='settled' AND actual_microusd=5000)
 OR NOT EXISTS (SELECT 1 FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@oldgrant
        AND operation_kind='catalog_generation' AND state='settled' AND actual_microusd=1464)
 OR NOT EXISTS (SELECT 1 FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@recoverygrant
        AND operation_kind='catalog_generation' AND state='settled' AND actual_microusd=@recoveryspent)
    THROW 51094, 'Previous requests were not settled as audited.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.policy WITH (UPDLOCK,HOLDLOCK)
              WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
 OR NOT EXISTS (SELECT 1 FROM app.runtime_settings WITH (UPDLOCK,HOLDLOCK) WHERE id=1 AND github_trial_enabled=0)
    THROW 51094, 'Sponsored AI and public trials must be disabled.', 1;
IF EXISTS (SELECT 1 FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
           JOIN app.workspaces w ON w.id=g.workspace_id
           WHERE g.revoked_at IS NULL AND w.archived_at IS NULL
             AND (g.expires_at IS NULL OR g.expires_at>SYSUTCDATETIME())
             AND g.max_ai_cost_microusd>0 AND g.max_ai_requests>0)
    THROW 51094, 'Another sponsored allowance exists.', 1;
DECLARE @period date=DATEFROMPARTS(YEAR(SYSUTCDATETIME()),MONTH(SYSUTCDATETIME()),1);
IF EXISTS (SELECT 1 FROM billing.monthly_usage WHERE period_start=@period
           AND (reserved_microusd<>0 OR spent_microusd>@oldspent+@recoveryspent OR spent_microusd+@bound>@cap))
    THROW 51094, 'Unexpected monthly usage.', 1;
IF (SELECT COUNT(*) FROM app.ingestion_sources WHERE workspace_id=@workspace AND run_id=@oldrun)<>2
 OR (SELECT COUNT(*) FROM app.ingestion_sources i JOIN app.sources s ON s.workspace_id=i.workspace_id AND s.id=i.source_id
     WHERE i.workspace_id=@workspace AND i.run_id=@oldrun AND s.deleted_at IS NULL
       AND ((s.source_kind='pdf' AND i.status='processed' AND i.extracted_blob_key IS NOT NULL
             AND i.provider_operation_id IS NOT NULL) OR (s.source_kind='photo' AND i.status='queued')) )<>2
    THROW 51094, 'Original source state differs from approved audit.', 1;
INSERT app.access_grants(workspace_id,id,grant_kind,label,expires_at,max_ai_cost_microusd,max_ai_requests,max_ai_products)
VALUES(@workspace,@grant,'owner',N'One approved proposal quality test',DATEADD(minute,30,SYSUTCDATETIME()),@bound,1,@products);
INSERT app.ingestion_runs(workspace_id,id,grant_id,uploads_ready_at)
VALUES(@workspace,@run,@grant,SYSUTCDATETIME());
INSERT app.ingestion_sources(workspace_id,run_id,source_id,status,provider_operation_id,extracted_blob_key)
SELECT workspace_id,@run,source_id,status,provider_operation_id,extracted_blob_key
FROM app.ingestion_sources WHERE workspace_id=@workspace AND run_id=@oldrun;
UPDATE billing.policy SET sponsored_ai_enabled=1,monthly_cap_microusd=@cap WHERE id=1;
"""


def quality_bound(plan):
    bound = plan.generation_quote.cost(plan.generation_quote.input_token_ceiling,MAX_COMPLETION_TOKENS)
    if bound != APPROVED_ADDITIONAL_CAP or PRIOR_SPEND+bound != QUALITY_CAP or QUALITY_CAP>COST_CAP_MICROUSD:
        raise IngestionDenied("The current quote differs from the approved quality validation.")
    return bound


def open_quality(database,bound):
    if bound != APPROVED_ADDITIONAL_CAP:
        raise IngestionDenied("The quality reservation was not approved.")
    with database.session(transactional=True) as cursor:
        cursor.execute(_BEGIN,str(WORKSPACE_ID),str(GRANT_ID),str(ORIGINAL_RUN),
                       str(RECOVERY_GRANT),str(RECOVERY_RUN),str(QUALITY_GRANT),str(QUALITY_RUN),
                       ORIGINAL_SPEND,RECOVERY_SPEND,bound,QUALITY_CAP,PRODUCT_CAP)


def close_quality(database):
    with database.session(transactional=True) as cursor:
        cursor.execute(_CLOSE,str(WORKSPACE_ID),str(QUALITY_GRANT),QUALITY_CAP)
    with database.session() as cursor:
        cursor.execute("""SELECT sponsored_ai_enabled,monthly_cap_microusd,
            (SELECT github_trial_enabled FROM app.runtime_settings WHERE id=1),
            (SELECT COUNT(*) FROM app.access_grants WHERE workspace_id=? AND id=? AND revoked_at IS NULL)
            FROM billing.policy WHERE id=1""",str(WORKSPACE_ID),str(QUALITY_GRANT))
        row=cursor.fetchone()
    if row is None or tuple(row)!=(0,0,0,0):
        raise IngestionDenied("Quality access closure or disabled policy could not be confirmed.")


def complete_quality(job,records,request,*,store,storage,ledger,model,plan):
    if (job is None or (job.workspace_id,job.run_id,job.grant_id)!=(WORKSPACE_ID,QUALITY_RUN,QUALITY_GRANT)
            or job.product_limit!=PRODUCT_CAP or job.sources!=records):
        raise IngestionDenied("The claimed quality test differs from the checked sources.")
    plan.check_request(request)
    quality_bound(plan)
    try:
        draft=generate_catalog(request,workspace_id=WORKSPACE_ID,grant_id=QUALITY_GRANT,
                               request_key=uuid5(QUALITY_RUN,"catalog-generation"),ledger=ledger,model=model,
                               approved_quote=plan.generation_quote,archive=GenerationArchive(storage,WORKSPACE_ID,QUALITY_RUN))
        return store.save_draft(job,draft,photo_keys={})
    except Exception:
        store.fail_run(job,"processing_failed")
        raise


def audit_quality(database,storage,request):
    """Read back immutable proposal/report and compare real SQL rows to offline replay."""
    proposal=storage.get_generation_record(WORKSPACE_ID,QUALITY_RUN,"proposal")
    saved_report=json.loads(storage.get_generation_record(WORKSPACE_ID,QUALITY_RUN,"validation"))
    replayed=replay_proposal(proposal,request)
    if saved_report!=replayed.validation_report:
        raise IngestionDenied("Archived validation differs from offline replay.")
    print("PASS: original structured proposal and validation report stored privately; offline replay agrees.",flush=True)
    with database.session() as cursor:
        cursor.execute("""SELECT p.id,p.title,p.sku,p.category,p.description,p.price_amount,p.currency,
                p.attributes_json,p.review_state,p.review_payload_json,
                (SELECT COUNT(*) FROM app.product_evidence e WHERE e.workspace_id=p.workspace_id AND e.product_id=p.id),
                (SELECT COUNT(*) FROM app.product_media m WHERE m.workspace_id=p.workspace_id AND m.product_id=p.id),
                (SELECT COUNT(*) FROM app.product_variants v WHERE v.workspace_id=p.workspace_id AND v.product_id=p.id)
            FROM app.products p WHERE p.workspace_id=? AND p.ingestion_run_id=? ORDER BY p.sku,p.title""",
            str(WORKSPACE_ID),str(QUALITY_RUN))
        rows=cursor.fetchall()
        cursor.execute("""SELECT status,created_product_count,result_notice FROM app.ingestion_runs
            WHERE workspace_id=? AND id=? AND grant_id=?""",str(WORKSPACE_ID),str(QUALITY_RUN),str(QUALITY_GRANT))
        run=cursor.fetchone()
    expected={d.review_payload["proposal_index"]:d for d in replayed.products}
    if run is None or run[0]!="needs_review" or run[1]!=len(expected) or len(rows)!=len(expected) or run[2]!=replayed.notice:
        raise IngestionDenied("Saved run or product count differs from replay.")
    print("PRODUCT QUALITY AUDIT",flush=True)
    for row in rows:
        payload=json.loads(row[9])
        item=expected.pop(payload["proposal_index"],None)
        if item is None:
            raise IngestionDenied("Unknown or duplicate persisted proposal index.")
        product=item.product
        price=Decimal(product.price_amount) if product.price_amount is not None else None
        attrs={a.name:a.value for a in product.attributes}
        if (tuple(row[1:7])!=(product.title,product.sku,product.category,product.description,price,product.currency)
                or json.loads(row[7])!=attrs or row[8]!="needs_review" or payload!=item.review_payload
                or row[10]!=len(item.evidence) or row[11]!=0 or row[12]!=len(product.variants)):
            raise IngestionDenied("Persisted product or review fields differ from the replay.")
        print(json.dumps({"sku":row[2],"title":row[1],"category":row[3],"description":row[4],
            "price_amount":str(row[5]) if row[5] is not None else None,"currency":row[6],
            "attributes":attrs,"evidence_count":row[10],"saved_media_count":row[11],
            "review_required":{k:v for k,v in payload["fields"].items() if v["status"]=="review_required"},
            "photo_suggestions":payload["photo_suggestions"],"section_issues":payload["section_issues"]},
            ensure_ascii=False,separators=(",",":")),flush=True)
    if expected:
        raise IngestionDenied("Missing persisted proposal.")
    print("PASS: SQL drafts, evidence counts, review metadata and unpublished photo proposals agree with offline replay.",flush=True)


def print_usage(database):
    with database.session() as cursor:
        cursor.execute("""SELECT spent_microusd,reserved_microusd,consumed_requests,reserved_requests
            FROM billing.grant_usage WHERE workspace_id=? AND grant_id=?""",str(WORKSPACE_ID),str(QUALITY_GRANT))
        row=cursor.fetchone()
    if row:
        print(f"Quality test spend estimate: ${row[0]/1_000_000:.6f}; held reserve: ${row[1]/1_000_000:.6f}; "
              f"total metered spend estimate: ${(PRIOR_SPEND+row[0])/1_000_000:.6f}; settled requests: {row[2]}; unresolved requests: {row[3]}",flush=True)
    else:
        print("No quality request reservation recorded.",flush=True)


def run(settings,plan):
    from .foundry import FoundryClient
    with ExitStack() as stack:
        database=SqlDatabase(settings); stack.callback(database.close)
        storage=PrivateStorage(settings); stack.callback(storage.close)
        store=SqlIngestionStore(database)
        store.require_review_schema()
        records=read_original(database)
        request,_=prepare_recovery(records,storage,plan)
        print("PASS: original source digests and cached single-page layout verified; no PDF analysis.",flush=True)
        if input("Type RUN OWNER QUALITY to authorize exactly one additional model request: ")!="RUN OWNER QUALITY":
            print("Cancelled without authorizing a metered request.")
            return
        model=stack.enter_context(FoundryClient(settings))
        try:
            open_quality(database,quality_bound(plan))
            print(f"Private quality validation run: {QUALITY_RUN}",flush=True)
            job=store.claim(WORKSPACE_ID,QUALITY_RUN)
            products=complete_quality(job,records,request,store=store,storage=storage,ledger=SqlQuotaLedger(database),model=model,plan=plan)
            if not products:
                raise IngestionDenied("No reviewable draft was created.")
            print(f"PASS: {len(products)} reviewable product draft(s) saved.",flush=True)
        finally:
            close_quality(database)
            print("PASS: quality access revoked; both earlier grants unchanged; public trials disabled.",flush=True)
            print_usage(database)
        # The audit is read-only and occurs after sponsored inference is closed.
        audit_quality(database,storage,request)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    for flag in ("plan","execute","close"):
        mode.add_argument("--"+flag,action="store_true")
    parser.add_argument("--resource-group",default="rg-lavoisier-dev")
    parser.add_argument("--input-rate",type=int)
    parser.add_argument("--output-rate",type=int)
    parser.add_argument("--pdf-rate",type=int)
    args=parser.parse_args()
    try:
        if args.close:
            settings=load_settings()
            if settings.environment!="development":
                raise IngestionDenied("Use the owner development session.")
            database=SqlDatabase(settings)
            try:
                close_quality(database)
                print("PASS: quality test closure checked.")
            finally:
                database.close()
            return 0
        plan=OwnerTestPlan(args.input_rate,args.output_rate,args.pdf_rate)
        bound=quality_bound(plan)
        print(f"Approved additional reservation: ${bound/1_000_000:.6f}; total conservative upper estimate: ${QUALITY_CAP/1_000_000:.6f}")
        print("Limits: one generation request; cached PDF; no retries, new source uploads, embeddings or approved media.")
        if args.plan:
            return 0
        settings=load_settings()
        verify_deployment(settings,args.resource_group)
        run(settings,plan)
        return 0
    except CatalogValidationError as exc:
        print(f"STOP: CatalogValidationError. {exc} Do not rerun this metered test.")
    except (Exception,KeyboardInterrupt) as exc:
        print(f"STOP: {type(exc).__name__}. Do not rerun this metered test. Check closure and saved diagnostics.")
    return 1


if __name__=="__main__":
    raise SystemExit(main())
