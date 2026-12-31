#!/usr/bin/env bash
# Apply migration 0001 as the resource owner, then close temporary SQL access.
# Upload the repository's 0001_initial.sql to Cloud Shell before running.
(
  set -euo pipefail
  umask 077
  group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  migration="${LAVOISIER_MIGRATION_FILE:-$HOME/0001_initial.sql}"
  if [[ ! "$group" =~ ^[a-zA-Z0-9._-]{1,90}$ || ! -f "$migration" ]]; then
    echo 'Invalid resource group or missing 0001_initial.sql.' >&2
    exit 1
  fi
  if [[ "$(sha256sum "$migration" | cut -d ' ' -f 1)" != "d911e3c25bfbddabc416f0663e5c632a267af49a07d5439367c82bcf432338ec" ]]; then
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
  runtime_client_id=$(az identity show --resource-group "$group" --name id-lavoisier-runtime --query clientId -o tsv)
  if [[ ! "$runtime_client_id" =~ ^[a-fA-F0-9]{8}(-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$ ]]; then
    echo 'Invalid runtime managed identity client ID.' >&2
    exit 1
  fi

  # The temporary rule is limited to this Cloud Shell session's observed IPv4
  # address. No Azure-wide rule, wildcard rule, or private endpoint is created.
  client_ip=$(curl -4 --fail --silent --show-error --max-time 10 https://api.ipify.org)
  python3 -c 'import ipaddress,sys; sys.exit(0 if ipaddress.IPv4Address(sys.argv[1]).is_global else 1)' "$client_ip"
  echo "SQL server: $server"
  echo 'Temporarily allow this Cloud Shell IPv4 address, apply the schema, grant the runtime its limited database role, and close access.'
  echo 'No paid resources, model calls, or changes to the free-tier settings.'
  read -r -p 'Type INITIALIZE to continue: ' confirmation
  if [[ "$confirmation" != INITIALIZE ]]; then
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
      if [[ "$(az sql server show --resource-group "$group" --name "$server" --query publicNetworkAccess -o tsv)" != Disabled ]]; then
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
  cat "$migration" > "$work/initialize.sql"
  printf '\nGO\n' >> "$work/initialize.sql"
  cat >> "$work/initialize.sql" <<SQL
SET NOCOUNT ON;
SET XACT_ABORT ON;
BEGIN TRY
    BEGIN TRANSACTION;
    DECLARE @client_id uniqueidentifier = '$runtime_client_id';
    DECLARE @sid binary(16) = CONVERT(binary(16), @client_id);
    IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'lavoisier-runtime')
    BEGIN
        DECLARE @sql nvarchar(max) = N'CREATE USER [lavoisier-runtime] WITH SID = '
            + CONVERT(varchar(34), @sid, 1) + N', TYPE = E;';
        EXEC(@sql);
    END;
    IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'lavoisier-runtime' AND sid = @sid AND type = 'E')
        THROW 51040, 'Existing runtime user does not match the managed identity.', 1;
    IF ISNULL(IS_ROLEMEMBER(N'lavoisier_application', N'lavoisier-runtime'),0) <> 1
        ALTER ROLE lavoisier_application ADD MEMBER [lavoisier-runtime];
    IF ISNULL(IS_ROLEMEMBER(N'db_owner', N'lavoisier-runtime'), 1) <> 0
        THROW 51041, 'Runtime must not be a database owner.', 1;
    COMMIT;
    PRINT 'PASS: contained managed identity and restricted database role configured.';
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0 ROLLBACK;
    THROW;
END CATCH;
GO
SQL
  cat >> "$work/initialize.sql" <<'SQL'
SET NOCOUNT ON;
IF NOT EXISTS (SELECT 1 FROM dbo.schema_migrations WHERE version = 1)
    THROW 51042, 'Expected schema migration missing.', 1;
IF NOT EXISTS (SELECT 1 FROM app.runtime_settings WHERE id = 1 AND github_trial_enabled = 0)
    THROW 51043, 'Public trials must be disabled at initialization.', 1;
IF NOT EXISTS (SELECT 1 FROM billing.policy WHERE id = 1 AND sponsored_ai_enabled = 0 AND monthly_cap_microusd = 0)
    THROW 51044, 'Sponsored AI must be disabled at initialization.', 1;

-- Exercise the actual reservation procedure. It must fail before writing
-- usage or contacting a provider when the owner has not set an allowance.
BEGIN TRY
    DECLARE @w uniqueidentifier = NEWID(), @g uniqueidentifier = NEWID(), @request uniqueidentifier = NEWID();
    EXEC billing.reserve_ai_usage @w,@g,@request,'initialization_check',1;
    THROW 51045, 'Unexpected sponsored AI approval.', 1;
END TRY
BEGIN CATCH
    IF ERROR_NUMBER() <> 51010 THROW;
    PRINT 'PASS: sponsored AI reservations fail closed.';
END CATCH;

-- Exercise reservation, reconciliation, and the monthly cap inside a
-- transaction that is always rolled back. This makes no Azure model calls.
IF EXISTS (SELECT 1 FROM billing.monthly_usage) OR EXISTS (SELECT 1 FROM billing.reservations)
    THROW 51047, 'The initialization quota test requires an unused ledger.', 1;
DECLARE @test_workspace uniqueidentifier = NEWID(), @test_grant uniqueidentifier = NEWID(),
        @test_key uniqueidentifier = NEWID(), @test_second_key uniqueidentifier = NEWID(),
        @test_reservation uniqueidentifier;
BEGIN TRY
    BEGIN TRANSACTION;
    INSERT INTO app.workspaces (id,name,workspace_kind) VALUES (@test_workspace,N'Rollback-only check','owner');
    INSERT INTO app.access_grants (workspace_id,id,grant_kind,max_ai_cost_microusd,max_ai_requests,max_ai_products)
        VALUES (@test_workspace,@test_grant,'owner',100,2,1);
    UPDATE billing.policy SET sponsored_ai_enabled = 1, monthly_cap_microusd = 100 WHERE id = 1;
    EXEC billing.reserve_ai_usage @test_workspace,@test_grant,@test_key,'initialization_check',60;
    SELECT @test_reservation = id FROM billing.reservations WHERE workspace_id = @test_workspace AND request_key = @test_key;
    IF @test_reservation IS NULL THROW 51048, 'Usage reservation was not created.', 1;
    EXEC billing.finalize_ai_usage @test_workspace,@test_reservation,'settled',20;
    IF NOT EXISTS (SELECT 1 FROM billing.grant_usage WHERE workspace_id = @test_workspace AND grant_id = @test_grant
        AND reserved_microusd = 0 AND spent_microusd = 20 AND consumed_requests = 1 AND reserved_requests = 0)
        THROW 51049, 'Usage reconciliation did not match.', 1;
    BEGIN TRY
        EXEC billing.reserve_ai_usage @test_workspace,@test_grant,@test_second_key,'initialization_check',81;
        THROW 51050, 'Monthly cap unexpectedly allowed overage.', 1;
    END TRY
    BEGIN CATCH
        IF ERROR_NUMBER() <> 51014 THROW;
    END CATCH;
    IF @@TRANCOUNT > 0 ROLLBACK;
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0 ROLLBACK;
    THROW;
END CATCH;
IF EXISTS (SELECT 1 FROM app.workspaces WHERE id = @test_workspace)
    OR EXISTS (SELECT 1 FROM billing.monthly_usage)
    OR NOT EXISTS (SELECT 1 FROM billing.policy WHERE id = 1 AND sponsored_ai_enabled = 0 AND monthly_cap_microusd = 0)
    THROW 51051, 'Quota verification did not roll back cleanly.', 1;
PRINT 'PASS: reservation, reconciliation, and monthly cap verified; all test data rolled back.';

-- Verify the configured role permissions without impersonating an Entra
-- principal. The hosted runtime's actual login is verified after deployment.
DECLARE @role int = DATABASE_PRINCIPAL_ID(N'lavoisier_application');
IF ISNULL(IS_ROLEMEMBER(N'lavoisier_application', N'lavoisier-runtime'),0) <> 1
    OR ISNULL(IS_ROLEMEMBER(N'db_datawriter', N'lavoisier-runtime'),1) <> 0
    OR ISNULL(IS_ROLEMEMBER(N'db_ddladmin', N'lavoisier-runtime'),1) <> 0
    OR NOT EXISTS (SELECT 1 FROM sys.database_permissions WHERE grantee_principal_id = @role
        AND class = 3 AND major_id = SCHEMA_ID(N'app') AND permission_name = N'INSERT' AND state = 'G')
    OR NOT EXISTS (SELECT 1 FROM sys.database_permissions WHERE grantee_principal_id = @role
        AND class = 1 AND major_id = OBJECT_ID(N'billing.reserve_ai_usage') AND permission_name = N'EXECUTE' AND state = 'G')
    OR EXISTS (SELECT 1 FROM sys.database_permissions WHERE grantee_principal_id = @role
        AND permission_name = N'UPDATE' AND state IN ('G','W')
        AND ((class = 3 AND major_id = SCHEMA_ID(N'billing')) OR (class = 1 AND major_id = OBJECT_ID(N'billing.policy'))))
    OR NOT EXISTS (SELECT 1 FROM sys.database_permissions WHERE grantee_principal_id = @role
        AND class = 1 AND major_id = OBJECT_ID(N'app.release_items') AND permission_name = N'UPDATE' AND state = 'D')
    THROW 51046, 'Unexpected database runtime role permissions.', 1;
PRINT 'PASS: runtime role and immutable publication permissions configured.';
SELECT COUNT(*) AS application_table_count FROM sys.tables
WHERE schema_id IN (SCHEMA_ID('app'), SCHEMA_ID('billing'));
GO
SQL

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
  sqlcmd "${sqlargs[@]}" -i "$work/initialize.sql"
  echo 'Database initialization finished.'
)
