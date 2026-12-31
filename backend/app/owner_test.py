"""Local owner-only smoke command; no web endpoint, no resource provisioning."""
import argparse
import json
import subprocess
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .catalog_extraction import CatalogValidationError
from .catalog_sources import MAX_FILE_BYTES, prepare_source
from .config import Settings, load_settings
from .ingestion_service import Upload, submit_ingestion, process_ingestion
from .owner_test_access import open_owner_test, close_owner_test
from .owner_test_plan import OwnerTestPlan, WORKSPACE_ID, GRANT_ID
from .private_storage import IngestionMessage, PrivateStorage
from .sql_data import SqlDatabase, SqlQuotaLedger


def _az(*args):
    result = subprocess.run(["az", *args, "--output", "json", "--only-show-errors"],
                            capture_output=True, text=True, check=True, timeout=60)
    return json.loads(result.stdout)


def verify_deployment(settings: Settings, group: str) -> None:
    if settings.environment != "development" or not all(
        (settings.azure_openai_endpoint, settings.azure_sql_server, settings.azure_storage_account)
    ):
        raise RuntimeError("Use the owner CLI session and configure all three development Azure endpoints.")
    if settings.azure_generation_deployment != "catalog-generation":
        raise RuntimeError("Unexpected generation deployment.")
    # ARM read only: no model requests, no new resources.
    g = _az("group", "show", "--name", group)
    if g.get("tags", {}).get("project") != "Lavoisier":
        raise RuntimeError("Unexpected resource group.")
    account = urlsplit(settings.azure_openai_endpoint).hostname.split(".")[0]
    resource = _az("cognitiveservices", "account", "show", "--name", account, "--resource-group", group)
    if resource.get("location") != "swedencentral":
        raise RuntimeError("Verify pricing before using another region.")
    deployment = _az("cognitiveservices", "account", "deployment", "show", "--name", account,
                     "--resource-group", group, "--deployment-name", settings.azure_generation_deployment)
    model = deployment.get("properties", {}).get("model", {})
    if (model.get("name"), model.get("version"), deployment.get("sku", {}).get("name")) != (
            "gpt-4.1-mini", "2025-04-14", "GlobalStandard"):
        raise RuntimeError("Unexpected model version or pricing SKU; stop and re-check the quote.")
    if deployment.get("properties", {}).get("provisioningState") != "Succeeded":
        raise RuntimeError("The generation deployment is not ready.")
    server = settings.azure_sql_server.split(".")[0]
    sql = _az("sql", "server", "show", "--resource-group", group, "--name", server)
    if settings.azure_sql_database != "lavoisier" or sql.get("fullyQualifiedDomainName") != settings.azure_sql_server:
        raise RuntimeError("Unexpected SQL database.")
    db = _az("rest", "--method", "get", "--url",
             "https://management.azure.com" + sql["id"] + "/databases/lavoisier?api-version=2023-08-01")
    props = db["properties"]
    if props.get("useFreeLimit") is not True or props.get("freeLimitExhaustionBehavior") != "AutoPause":
        raise RuntimeError("Free SQL with the hard free-limit pause is required.")
    storage = _az("storage", "account", "show", "--resource-group", group,
                  "--name", settings.azure_storage_account)
    if storage.get("allowBlobPublicAccess") is not False or storage.get("allowSharedKeyAccess") is not False:
        raise RuntimeError("Private, keyless storage is required.")


def load_uploads(paths, plan):
    if not 1 <= len(paths) <= 3:
        raise ValueError("Supply one to three input files.")
    uploads = []
    for path in paths:
        with Path(path).open("rb") as file:
            data = file.read(MAX_FILE_BYTES + 1)
        uploads.append(Upload(Path(path).name, data))
    plan.check_sources([prepare_source(uuid4(), u.filename, u.data) for u in uploads])
    return uploads


def run_live(settings, plan, uploads):
    # Lazy imports keep the no-Azure preflight usable without Azure SDK modules.
    from .foundry import FoundryClient
    from .content_understanding import ContentUnderstandingClient

    with ExitStack() as stack:
        database = SqlDatabase(settings)
        stack.callback(database.close)
        storage = PrivateStorage(settings)
        stack.callback(storage.close)
        model = stack.enter_context(FoundryClient(settings))
        documents = stack.enter_context(ContentUnderstandingClient(settings))
        # Import here to keep the entrypoint straightforward and offline-safe.
        from .ingestion_data import SqlIngestionStore
        store = SqlIngestionStore(database)
        ledger = SqlQuotaLedger(database)
        store.require_review_schema()
        open_owner_test(database)
        try:
            submission = submit_ingestion(workspace_id=WORKSPACE_ID, grant_id=GRANT_ID,
                                          uploads=uploads, store=store, storage=storage, enqueue_job=False)
            print(f"Private test run: {submission.run_id}", flush=True)
            products = process_ingestion(IngestionMessage(WORKSPACE_ID, submission.run_id),
                                         store=store, storage=storage, ledger=ledger,
                                         model=model, documents=documents, owner_test=plan)
            if not products:
                raise RuntimeError("No reviewable product draft was created.")
            print(f"PASS: {len(products)} reviewable product draft(s) saved.", flush=True)
        finally:
            try:
                close_owner_test(database)
                print("PASS: owner test access revoked; sponsored AI disabled.", flush=True)
            except Exception:
                raise RuntimeError("IMPORTANT: owner test closure not confirmed. Run --close once; do not rerun AI.") from None
            # Usage is important even when validation/persistence fails.
            # Read it after closure, never resubmit a provider call.
            try:
                with database.session() as cursor:
                    cursor.execute("""SELECT spent_microusd,reserved_microusd,consumed_requests,reserved_requests
                                      FROM billing.grant_usage WHERE workspace_id=? AND grant_id=?""",
                                   str(WORKSPACE_ID), str(GRANT_ID))
                    row = cursor.fetchone()
                if row is None:
                    print("No AI usage reservation was recorded.", flush=True)
                else:
                    print(f"Metered spend estimate: ${row[0] / 1_000_000:.6f}; held reserve: ${row[1] / 1_000_000:.6f}; "
                          f"settled requests: {row[2]}; unresolved requests: {row[3]}", flush=True)
            except Exception:
                print("IMPORTANT: usage audit unavailable; inspect SQL before any further test.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="Validate files and quote without any Azure access.")
    mode.add_argument("--execute", action="store_true", help="Run the one-time live test.")
    mode.add_argument("--close", action="store_true", help="Revoke the test and switch sponsored AI off after interrupted execution.")
    parser.add_argument("--resource-group", default="rg-lavoisier-dev")
    parser.add_argument("--input-rate", type=int, help="Verified USD million-token input rate, in integer micro USD.")
    parser.add_argument("--output-rate", type=int, help="Verified USD million-token output rate, in integer micro USD.")
    parser.add_argument("--pdf-rate", type=int, help="Verified USD per document page, in integer micro USD.")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    try:
        if args.close:
            settings = load_settings()
            if settings.environment != "development":
                raise RuntimeError("Use the signed-in owner's development settings.")
            database = SqlDatabase(settings)
            try:
                close_owner_test(database)
                print("PASS: owner test closure checked.")
            finally:
                database.close()
            return 0
        plan = OwnerTestPlan(args.input_rate, args.output_rate, args.pdf_rate)
        uploads = load_uploads(args.files, plan)
        print(f"Maximum conservative AI reservation: ${plan.upper_bound_microusd / 1_000_000:.6f}")
        print("Limits: two metered requests; one PDF page; three draft products; no retries or embeddings.")
        if args.plan:
            print("PASS: offline preflight. No Azure requests.")
            return 0
        settings = load_settings()
        verify_deployment(settings, args.resource_group)
        if input("After checking current Azure rates, type RUN OWNER TEST to continue: ") != "RUN OWNER TEST":
            print("Cancelled. No metered calls or grants.")
            return 0
        run_live(settings, plan, uploads)
        return 0
    except CatalogValidationError as exc:
        # CatalogValidationError messages are fixed application messages,
        # never provider JSON, document excerpts, or authentication details.
        print(f"STOP: CatalogValidationError. {exc} Do not automatically rerun the live test.")
        return 1
    except (Exception, KeyboardInterrupt) as exc:
        # Never print raw provider, SQL, path or credential exception contents.
        print(f"STOP: {type(exc).__name__}. Do not automatically rerun the live test.")
        if args.execute:
            print("If authorization may have started, use --close before any further processing.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
