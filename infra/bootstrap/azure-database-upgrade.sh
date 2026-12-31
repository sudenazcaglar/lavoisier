#!/usr/bin/env bash
# Apply migration 0002 or 0003 as resource owner, then close temporary SQL access.
(
  set -euo pipefail
  umask 077
  group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  mode=ingestion
  filename=0002_ingestion_lifecycle.sql
  checksum=78e013812d67a08b8a3ed544d92e2162b06d340bf95c5248f096240f570acef4
  if [[ "${1:-}" == --review && $# == 1 ]]; then
    mode=review
    filename=0003_catalog_review_payload.sql
    checksum=b62390df8674a73dce2c763713f7837ec63f1dbe5e82e90a8c01f6f84df43506
  elif (( $# != 0 )); then
    echo 'Usage: azure-database-upgrade.sh [--review]' >&2
    exit 1
  fi
  local_migration="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/data/migrations/$filename"
  default_migration="$HOME/$filename"
  if [[ -f "$local_migration" ]]; then default_migration="$local_migration"; fi
  migration="${LAVOISIER_MIGRATION_FILE:-$default_migration}"
  if [[ ! "$group" =~ ^[a-zA-Z0-9._-]{1,90}$ || ! -f "$migration" ]]; then
    echo "Invalid resource group or missing $filename." >&2
    exit 1
  fi
  if [[ "$(sha256sum "$migration" | cut -d ' ' -f 1)" != "$checksum" ]]; then
    echo 'Migration checksum mismatch. Download the exact migration from GitHub.' >&2
    exit 1
  fi
  # Cloud Shell includes ODBC sqlcmd, but some images omit it from PATH.
  if ! command -v sqlcmd >/dev/null; then
    export PATH="$PATH:/opt/mssql-tools18/bin:/opt/mssql-tools/bin"
  fi
  if ! command -v sqlcmd >/dev/null; then
    echo 'sqlcmd is required. Run in Azure Cloud Shell (Bash).' >&2
    exit 1
  fi
  if [[ "$(az group show --name "$group" --query tags.project -o tsv)" != Lavoisier ]]; then
    echo 'Unexpected resource group.' >&2
    exit 1
  fi
  deployment=$(az deployment group show --resource-group "$group" --name lavoisier-database \
    --query '{state:properties.provisioningState,outputs:properties.outputs}' -o json)
  names=$(python3 -c '
import json, re, sys
d = json.load(sys.stdin)
if d.get("state") != "Succeeded":
    sys.exit("Database deployment has not succeeded.")
o = d["outputs"]
server = o["sqlServerName"]["value"]
database = o["databaseName"]["value"]
if not re.fullmatch(r"sql-lav-[a-z0-9]{13}", server) or database != "lavoisier":
    sys.exit("Unexpected database resource names.")
if o["sqlServerFqdn"]["value"] != server + ".database.windows.net":
    sys.exit("Unexpected server endpoint.")
print(server, database)
' <<< "$deployment")
  read -r server database <<< "$names"
  server_id=$(az sql server show --resource-group "$group" --name "$server" --query id -o tsv)
  free=$(az rest --method get \
    --url "https://management.azure.com${server_id}/databases/${database}?api-version=2023-08-01" \
    --query '{free:properties.useFreeLimit,exhaustion:properties.freeLimitExhaustionBehavior}' -o json)
  python3 -c '
import json,sys
if json.load(sys.stdin) != {"free": True, "exhaustion": "AutoPause"}:
    sys.exit("Free tier and hard free-limit pause are required.")
' <<< "$free"
  if [[ "$(az sql server show --resource-group "$group" --name "$server" --query publicNetworkAccess -o tsv)" != Disabled ]]; then
    echo 'SQL public networking is not in the expected disabled initial state. Stopping.' >&2
    exit 1
  fi
  if [[ "$(az sql server firewall-rule list --resource-group "$group" --server "$server" --query 'length(@)' -o tsv)" != 0 ]]; then
    echo 'Existing firewall rules detected. Stopping without modifying them.' >&2
    exit 1
  fi
  if [[ "$(az rest --method get --url "https://management.azure.com${server_id}/azureADOnlyAuthentications/Default?api-version=2023-08-01" \
    --query properties.azureADOnlyAuthentication -o tsv)" != true ]]; then
    echo 'Entra-only authentication is required.' >&2
    exit 1
  fi
  # The temporary rule is limited to this Cloud Shell session's observed IPv4
  # address. No Azure-wide rule, wildcard rule, or private endpoint is created.
  client_ip=$(curl -4 --fail --silent --show-error --max-time 10 https://api.ipify.org)
  python3 -c 'import ipaddress,sys; sys.exit(0 if ipaddress.IPv4Address(sys.argv[1]).is_global else 1)' "$client_ip"
  echo "SQL server: $server"
  echo "Temporarily allow this Cloud Shell IPv4 address, apply $filename, verify it, and close access."
  echo 'No paid resources, model calls, or changes to the free-tier settings.'
  read -r -p 'Type UPGRADE to continue: ' confirmation
  if [[ "$confirmation" != UPGRADE ]]; then
    echo 'Cancelled. No changes made.'
    exit 0
  fi

  work=$(mktemp -d)
  rule="lavoisier-bootstrap-$(date +%s)-$$"
  network_attempted=0
  rule_attempted=0
  cleanup() {
    local rc=$? cleanup_failed=0
    trap - EXIT INT TERM
    if [[ "$rule_attempted" == 1 ]]; then
      az sql server firewall-rule delete --resource-group "$group" --server "$server" --name "$rule" --output none || cleanup_failed=1
    fi
    if [[ "$network_attempted" == 1 ]]; then
      az sql server update --resource-group "$group" --name "$server" --enable-public-network false --output none || cleanup_failed=1
      if [[ "$(az sql server show --resource-group "$group" --name "$server" --query publicNetworkAccess -o tsv)" != Disabled ]] ||\n         [[ "$(az sql server firewall-rule list --resource-group "$group" --server "$server" --query "length([?name=='$rule'])" -o tsv)" != 0 ]]; then
        cleanup_failed=1
      fi
    fi
    rm -rf "$work"
    if [[ "$cleanup_failed" == 1 ]]; then
      echo 'IMPORTANT: temporary firewall cleanup could not be confirmed. Disable public SQL networking in Azure immediately.' >&2
      exit 1
    fi
    if [[ "$network_attempted" == 1 ]]; then
      echo 'PASS: temporary SQL access closed; public network disabled.'
    fi
    exit "$rc"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  # Use Go sqlcmd Entra credential discovery or the ODBC token-file mode.
  # Access tokens never appear in command output; the token file is private.
  help_text=$( (sqlcmd --help || true) 2>&1)
  sqlargs=(-S "tcp:$server.database.windows.net,1433" -d "$database" -b -l 90 -t 120)
  if [[ "$help_text" == *--authentication-method* ]]; then
    sqlargs+=(--authentication-method=ActiveDirectoryDefault)
  else
    az account get-access-token --resource https://database.windows.net --query accessToken -o tsv \
      | tr -d '\n' | iconv -f UTF-8 -t UTF-16LE > "$work/sql-token"
    sqlargs+=(-G -P "$work/sql-token")
  fi
  cat "$migration" > "$work/upgrade.sql"
  printf '\nGO\n' >> "$work/upgrade.sql"
  if [[ "$mode" == review ]]; then
    cat >> "$work/upgrade.sql" <<'REVIEW_SQL'
SET NOCOUNT ON;
SET XACT_ABORT ON;
IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=3)
    THROW 51091, 'Review migration missing.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.policy WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
 OR NOT EXISTS (SELECT 1 FROM app.runtime_settings WHERE id=1 AND github_trial_enabled=0)
    THROW 51091, 'AI access must remain disabled.', 1;
DECLARE @w uniqueidentifier=NEWID(), @p uniqueidentifier=NEWID();
BEGIN TRY
    BEGIN TRANSACTION;
    INSERT app.workspaces(id,name,workspace_kind) VALUES(@w,N'Rollback-only review check','owner');
    INSERT app.products(workspace_id,id,title,review_payload_json)
      VALUES(@w,@p,N'Rollback-only product',N'{"fields":{"price_amount":{"value":"99","status":"review_required"}}}');
    IF NOT EXISTS (SELECT 1 FROM app.products WHERE workspace_id=@w AND id=@p
        AND price_amount IS NULL AND review_state='needs_review'
        AND JSON_VALUE(review_payload_json,'$.fields.price_amount.value')='99')
        THROW 51092, 'Review proposal must remain separate from canonical data.', 1;
    ROLLBACK;
END TRY
BEGIN CATCH
    IF @@TRANCOUNT>0 ROLLBACK;
    THROW;
END CATCH;
IF EXISTS (SELECT 1 FROM app.workspaces WHERE id=@w)
    THROW 51093, 'Rollback check left data behind.', 1;
PRINT 'PASS: review payload remains separate from canonical data; test rows rolled back.';
PRINT 'PASS: sponsored AI and public trials remain disabled.';
GO
REVIEW_SQL
  else
    cat >> "$work/upgrade.sql" <<'SQL'
SET NOCOUNT ON;
SET XACT_ABORT ON;
IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version=2)
    THROW 51061, 'Expected ingestion migration missing.', 1;
IF NOT EXISTS (SELECT 1 FROM sys.database_permissions
    WHERE grantee_principal_id=DATABASE_PRINCIPAL_ID(N'lavoisier_application')
      AND class=1 AND major_id=OBJECT_ID(N'app.ingestion_runs')
      AND permission_name=N'DELETE' AND state='D')
    THROW 51062, 'The application must retain ingestion history.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.policy WHERE id=1 AND sponsored_ai_enabled=0 AND monthly_cap_microusd=0)
    THROW 51063, 'Sponsored AI must still be disabled.', 1;
IF NOT EXISTS (SELECT 1 FROM app.runtime_settings WHERE id=1 AND github_trial_enabled=0)
    THROW 51064, 'Public GitHub trials must still be disabled.', 1;
DECLARE @w uniqueidentifier=NEWID(), @g uniqueidentifier=NEWID(), @r uniqueidentifier=NEWID(),
        @s uniqueidentifier=NEWID(), @p uniqueidentifier=NEWID();
BEGIN TRY
    BEGIN TRANSACTION;
    INSERT app.workspaces(id,name,workspace_kind) VALUES(@w,N'Rollback-only ingestion check','owner');
    INSERT app.access_grants(workspace_id,id,grant_kind,max_ai_products) VALUES(@w,@g,'owner',1);
    INSERT app.ingestion_runs(workspace_id,id,grant_id) VALUES(@w,@r,@g);
    INSERT app.sources(workspace_id,id,source_kind,original_name,blob_key,content_type,byte_size,sha256)
      VALUES(@w,@s,'text',N'check.txt',N'rollback-only','text/plain',1,CONVERT(binary(32),0x00));
    INSERT app.ingestion_sources(workspace_id,run_id,source_id) VALUES(@w,@r,@s);
    UPDATE app.ingestion_runs SET status='running' WHERE workspace_id=@w AND id=@r
      AND status='queued' AND uploads_ready_at IS NOT NULL;
    IF @@ROWCOUNT <> 0 THROW 51065, 'An incomplete upload was claimable.', 1;
    UPDATE app.ingestion_runs SET uploads_ready_at=SYSUTCDATETIME() WHERE workspace_id=@w AND id=@r AND status='queued';
    UPDATE app.ingestion_runs SET status='running' WHERE workspace_id=@w AND id=@r
      AND status='queued' AND uploads_ready_at IS NOT NULL;
    IF @@ROWCOUNT <> 1 THROW 51066, 'Ready run was not claimed.', 1;
    UPDATE app.ingestion_runs SET status='running' WHERE workspace_id=@w AND id=@r
      AND status='queued' AND uploads_ready_at IS NOT NULL;
    IF @@ROWCOUNT <> 0 THROW 51067, 'Duplicate run was claimable.', 1;
    INSERT app.products(workspace_id,id,ingestion_run_id,title,review_notes_json)
      VALUES(@w,@p,@r,N'Rollback-only product',N'["Review required"]');
    INSERT app.product_evidence(workspace_id,product_id,source_id,field_path,source_excerpt)
      VALUES(@w,@p,@s,N'title',N'Rollback-only product');
    UPDATE app.ingestion_runs SET status='needs_review',created_product_count=1 WHERE workspace_id=@w AND id=@r AND status='running';
    IF NOT EXISTS (SELECT 1 FROM app.products p JOIN app.ingestion_runs r
         ON p.workspace_id=r.workspace_id AND p.ingestion_run_id=r.id
         WHERE p.workspace_id=@w AND p.id=@p AND r.created_product_count=1
           AND p.review_state='needs_review' AND p.price_amount IS NULL
           AND JSON_VALUE(p.review_notes_json,'$[0]')=N'Review required')
        THROW 51068, 'Draft linkage or review state did not match.', 1;
    ROLLBACK;
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0 ROLLBACK;
    THROW;
END CATCH;
IF EXISTS (SELECT 1 FROM app.workspaces WHERE id=@w)
    THROW 51069, 'Rollback check left data behind.', 1;
PRINT 'PASS: upload gate, duplicate claim prevention, draft linkage and lifetime product count validated; all test rows rolled back.';
PRINT 'PASS: sponsored AI and public trials remain disabled.';
GO
SQL
  fi

  network_attempted=1
  az sql server update --resource-group "$group" --name "$server" --enable-public-network true --output none
  rule_attempted=1
  az sql server firewall-rule create --resource-group "$group" --server "$server" --name "$rule" \
    --start-ip-address "$client_ip" --end-ip-address "$client_ip" --output none

  # A paused free database or new firewall rule may need time to resume.
  # Retry only a read-only connection check, never a failed migration.
  connected=0
  for attempt in 1 2 3; do
    if sqlcmd "${sqlargs[@]}" -Q "SET NOCOUNT ON; SELECT DB_NAME() AS database_name;"; then
      connected=1
      break
    fi
    if [[ "$attempt" != 3 ]]; then sleep 15; fi
  done
  if [[ "$connected" != 1 ]]; then
    echo 'SQL connection could not be verified. No migration was submitted.' >&2
    exit 1
  fi
  sqlcmd "${sqlargs[@]}" -i "$work/upgrade.sql"
  echo "Database $mode upgrade finished."
)
