#!/usr/bin/env bash
# Read-only audit of the original owner ingestion and its one approved recovery.
# Requires Azure Cloud Shell (Bash), existing SQL owner login and sqlcmd.
(
  set -euo pipefail
  umask 077
  group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  run="${1:-}"
  [[ "$group" =~ ^[a-zA-Z0-9._-]{1,90}$ && "$run" =~ ^[a-fA-F0-9-]{36}$ ]] ||
    { echo 'Usage: bash azure-owner-test-audit.sh RUN_ID' >&2; exit 1; }
  case "$run" in
    2eeb7a5c-54c6-432e-a884-0fe543e1ff8e) grant=e1da1ef3-75d0-4bc1-abad-1452a9d78fe8 ;;
    cc075e06-2931-574c-aa2e-7b5083618eb3) grant=a25cc1cb-3fa9-5612-9659-d4f7198e5c1c ;;
    *) echo 'Only the two known private owner test runs can be audited.' >&2; exit 1 ;;
  esac
  export PATH="$PATH:/opt/mssql-tools18/bin:/opt/mssql-tools/bin"
  command -v sqlcmd >/dev/null || { echo 'sqlcmd is required.' >&2; exit 1; }
  [[ "$(az group show --name "$group" --query tags.project -o tsv)" == Lavoisier ]] ||
    { echo 'Unexpected project resource group.' >&2; exit 1; }
  server="$(az deployment group show --resource-group "$group" --name lavoisier-database --query properties.outputs.sqlServerName.value -o tsv)"
  [[ "$server" =~ ^sql-lav-[a-z0-9]{13}$ ]] || { echo 'Unexpected SQL server.' >&2; exit 1; }
  server_id="$(az sql server show --resource-group "$group" --name "$server" --query id -o tsv)"
  free="$(az rest --method get --url "https://management.azure.com${server_id}/databases/lavoisier?api-version=2023-08-01" \
    --query '{free:properties.useFreeLimit,exhaustion:properties.freeLimitExhaustionBehavior}' -o json)"
  python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)!={"free":True,"exhaustion":"AutoPause"})' <<< "$free"
  [[ "$(az rest --method get --url "https://management.azure.com${server_id}/azureADOnlyAuthentications/Default?api-version=2023-08-01" \
     --query properties.azureADOnlyAuthentication -o tsv)" == true ]] ||
    { echo 'Entra-only SQL authentication is required.' >&2; exit 1; }
  if [[ "$(az sql server show --resource-group "$group" --name "$server" --query publicNetworkAccess -o tsv)" != Disabled ]] ||
     [[ "$(az sql server firewall-rule list --resource-group "$group" --server "$server" --query 'length(@)' -o tsv)" != 0 ]]; then
    echo 'Unexpected SQL network state; review before making any changes.' >&2
    exit 1
  fi
  ip="$(curl -4 --fail --silent --show-error --max-time 10 https://api.ipify.org)"
  python3 -c 'import ipaddress,sys; sys.exit(not ipaddress.IPv4Address(sys.argv[1]).is_global)' "$ip"
  echo 'Read existing job, draft, evidence, media and usage records only. No AI calls, grants, or corrections.'
  read -r -p 'Type AUDIT to continue: ' confirmation
  [[ "$confirmation" == AUDIT ]] || { echo 'Cancelled.'; exit 0; }
  work="$(mktemp -d)"
  rule="lavoisier-audit-$(date +%s)-$$"
  network_attempted=0
  rule_attempted=0
  cleanup() {
    local rc=$? failed=0
    trap - EXIT INT TERM
    if [[ "$rule_attempted" == 1 ]]; then
      az sql server firewall-rule delete --resource-group "$group" --server "$server" --name "$rule" --output none || failed=1
    fi
    if [[ "$network_attempted" == 1 ]]; then
      az sql server update --resource-group "$group" --name "$server" --enable-public-network false --output none || failed=1
      if [[ "$(az sql server show --resource-group "$group" --name "$server" --query publicNetworkAccess -o tsv)" != Disabled ]] ||
         [[ "$(az sql server firewall-rule list --resource-group "$group" --server "$server" --query "length([?name=='$rule'])" -o tsv)" != 0 ]]; then
        failed=1
      fi
    fi
    rm -rf -- "$work"
    if [[ "$failed" == 1 ]]; then
      echo 'IMPORTANT: SQL network cleanup not confirmed; inspect the server immediately.' >&2
      exit 1
    fi
    if [[ "$network_attempted" == 1 ]]; then echo 'PASS: temporary SQL access closed; public network disabled.'; fi
    exit "$rc"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  # Exact owner test IDs are internal record identifiers, not credentials.
  cat > "$work/audit.sql" <<SQL
SET NOCOUNT ON;
DECLARE @workspace uniqueidentifier='39bb48ed-0145-4fc5-bdb8-ebb1d23594c7',
        @grant uniqueidentifier='$grant',
        @run uniqueidentifier='$run';
IF NOT EXISTS (SELECT 1 FROM app.ingestion_runs WHERE workspace_id=@workspace AND id=@run AND grant_id=@grant)
    THROW 51080, 'The specified owner run was not found.', 1;
SELECT status,error_code,created_product_count,result_notice FROM app.ingestion_runs
 WHERE workspace_id=@workspace AND id=@run AND grant_id=@grant;
SELECT s.source_kind,i.status FROM app.ingestion_sources i
 JOIN app.sources s ON s.workspace_id=i.workspace_id AND s.id=i.source_id
 WHERE i.workspace_id=@workspace AND i.run_id=@run ORDER BY s.source_kind;
PRINT 'PRODUCT DRAFTS';
SELECT p.sku,p.title,p.category,p.price_amount,p.currency,p.review_state,
       CAST(p.description AS nvarchar(2000)) AS description,
       (SELECT COUNT(*) FROM app.product_media m WHERE m.workspace_id=p.workspace_id AND m.product_id=p.id) AS photo_count
 FROM app.products p WHERE p.workspace_id=@workspace AND p.ingestion_run_id=@run
 ORDER BY p.sku,p.title;
PRINT 'PRODUCT ATTRIBUTES';
SELECT p.sku,p.title,a.[key] AS attribute,CAST(a.value AS nvarchar(400)) AS attribute_value
 FROM app.products p CROSS APPLY OPENJSON(p.attributes_json) a
 WHERE p.workspace_id=@workspace AND p.ingestion_run_id=@run
 ORDER BY p.sku,p.title,a.[key];
PRINT 'REVIEW NOTES';
SELECT p.sku,p.title,CAST(n.value AS nvarchar(500)) AS review_note
 FROM app.products p CROSS APPLY OPENJSON(p.review_notes_json) n
 WHERE p.workspace_id=@workspace AND p.ingestion_run_id=@run
 ORDER BY p.sku,p.title,n.[key];
PRINT 'PRODUCT VARIANTS';
SELECT p.sku AS parent_sku,p.title AS parent_title,v.title,v.sku,v.price_amount,v.currency
 FROM app.products p JOIN app.product_variants v ON v.workspace_id=p.workspace_id AND v.product_id=p.id
 WHERE p.workspace_id=@workspace AND p.ingestion_run_id=@run
 ORDER BY p.sku,p.title,v.title;
SELECT p.sku AS parent_sku,v.title AS variant,a.[key] AS attribute,CAST(a.value AS nvarchar(400)) AS attribute_value
 FROM app.products p JOIN app.product_variants v ON v.workspace_id=p.workspace_id AND v.product_id=p.id
 CROSS APPLY OPENJSON(v.attributes_json) a
 WHERE p.workspace_id=@workspace AND p.ingestion_run_id=@run
 ORDER BY p.sku,v.title,a.[key];
PRINT 'SAVED EVIDENCE';
SELECT p.sku,p.title,e.field_path,s.source_kind,s.original_name,e.page_number,
       CAST(JSON_VALUE(e.locator_json,'\$.evidence_type') AS nvarchar(40)) AS evidence_type,
       CAST(JSON_VALUE(e.locator_json,'\$.attribute_name') AS nvarchar(100)) AS attribute_name,
       e.evidence_state,e.source_excerpt
 FROM app.products p JOIN app.product_evidence e ON e.workspace_id=p.workspace_id AND e.product_id=p.id
 JOIN app.sources s ON s.workspace_id=e.workspace_id AND s.id=e.source_id
 WHERE p.workspace_id=@workspace AND p.ingestion_run_id=@run
 ORDER BY p.sku,p.title,e.field_path,s.source_kind;
PRINT 'SAVED MEDIA LINKS';
SELECT p.sku,p.title,s.source_kind,s.original_name,m.sort_order,
       CASE WHEN m.blob_key=CONCAT('workspaces/',LOWER(CONVERT(varchar(36),@workspace)),
          '/runs/',LOWER(CONVERT(varchar(36),@run)),'/sources/',
          LOWER(CONVERT(varchar(36),m.source_id)),'/photo.jpg') THEN 1 ELSE 0 END AS canonical_photo_path
 FROM app.products p JOIN app.product_media m ON m.workspace_id=p.workspace_id AND m.product_id=p.id
 LEFT JOIN app.sources s ON s.workspace_id=m.workspace_id AND s.id=m.source_id
 WHERE p.workspace_id=@workspace AND p.ingestion_run_id=@run
 ORDER BY p.sku,p.title,m.sort_order;
PRINT 'USAGE AND ACCESS';
SELECT operation_kind,state,reserved_microusd AS estimated_max_micro_usd,
       actual_microusd AS metered_cost_micro_usd
 FROM billing.reservations WHERE workspace_id=@workspace AND grant_id=@grant
 ORDER BY created_at;
SELECT CAST(spent_microusd/1000000.0 AS decimal(16,6)) AS metered_cost_usd,
       CAST(reserved_microusd/1000000.0 AS decimal(16,6)) AS held_reserve_usd,
       consumed_requests,reserved_requests
 FROM billing.grant_usage WHERE workspace_id=@workspace AND grant_id=@grant;
SELECT sponsored_ai_enabled, monthly_cap_microusd,
       (SELECT github_trial_enabled FROM app.runtime_settings WHERE id=1) AS github_trial_enabled,
       (SELECT CASE WHEN revoked_at IS NOT NULL THEN 1 ELSE 0 END
         FROM app.access_grants WHERE workspace_id=@workspace AND id=@grant) AS owner_grant_revoked
 FROM billing.policy WHERE id=1;
SQL
  help_text=$( (sqlcmd --help || true) 2>&1)
  args=(-S "tcp:$server.database.windows.net,1433" -d lavoisier -b -l 60 -t 60 -W -w 4096 -s '|')
  if [[ "$help_text" == *--authentication-method* ]]; then
    args+=(--authentication-method=ActiveDirectoryDefault)
  else
    az account get-access-token --resource https://database.windows.net --query accessToken -o tsv |
      tr -d '\n' | iconv -f UTF-8 -t UTF-16LE > "$work/sql-token"
    args+=(-G -P "$work/sql-token")
  fi
  network_attempted=1
  az sql server update --resource-group "$group" --name "$server" --enable-public-network true --output none
  rule_attempted=1
  az sql server firewall-rule create --resource-group "$group" --server "$server" --name "$rule" \
    --start-ip-address "$ip" --end-ip-address "$ip" --output none
  # Read-only retries are safe while the free serverless database wakes.
  for attempt in {1..5}; do
    if sqlcmd "${args[@]}" -i "$work/audit.sql"; then
      echo 'PASS: read-only draft and usage audit complete.'
      exit 0
    fi
    echo 'Waiting for SQL availability (15 seconds).'
    sleep 15
  done
  echo 'Audit could not be completed; no AI call submitted.' >&2
  exit 1
)
