#!/usr/bin/env bash
# Run from the tracked repository in Azure Cloud Shell (Bash).
# Only the explicitly approved initial or recovery requests may be submitted.
(
  set -euo pipefail
  umask 077
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  cd "$root"
  group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  [[ "$group" =~ ^[a-zA-Z0-9._-]{1,90}$ ]] || { echo 'Invalid resource group.' >&2; exit 1; }
  mode=initial
  module=backend.app.owner_test
  prepare_confirmation="PREPARE OWNER TEST"
  if [[ "${1:-}" == --recover && $# == 1 ]]; then
    mode=recover
    module=backend.app.owner_recovery
    prepare_confirmation="PREPARE OWNER RECOVERY"
    shift
  elif (( $# < 1 || $# > 3 )); then
    echo 'Usage: bash infra/bootstrap/azure-owner-test.sh /path/catalog.pdf [photo.jpg] [data.csv] | --recover' >&2
    exit 1
  fi
  files=("$@")
  python_bin=""
  for candidate in python3.12 python3; do
    if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info[:2] != (3,12))'; then
      python_bin="$candidate"
      break
    fi
  done
  if [[ -z "$python_bin" ]]; then
    echo 'Python 3.12 is required. No Azure changes were made.' >&2
    python3 --version || true
    exit 1
  fi
  work="$(mktemp -d)"
  network_attempted=0
  rule_attempted=0
  execute_attempted=0
  role_urls=()
  role_ids=()
  role_scopes=()
  probe_paths=()
  probe_containers=()
  py="$work/venv/bin/python"
  cleanup() {
    local rc=$? failed=0 i remaining
    trap - EXIT INT TERM
    set +e
    # Never rerun the metered operation, including after an uncertain result.
    if [[ "$execute_attempted" == 1 ]]; then
      if ! "$py" -m "$module" --close; then
        echo 'IMPORTANT: owner test closure was not confirmed. Review the SQL grant and billing policy.' >&2
        failed=1
      fi
    fi
    for i in "${!probe_paths[@]}"; do
      # Exact, random temporary probes only; never delete a catalog or source.
      az storage blob delete --auth-mode login --account-name "$storage" \
        --container-name "${probe_containers[$i]}" --name "${probe_paths[$i]}" \
        --only-show-errors --output none >/dev/null 2>&1 || true
    done
    for i in "${!role_urls[@]}"; do
      az rest --method delete --url "${role_urls[$i]}" --only-show-errors --output none || true
      remaining=$(az role assignment list --scope "${role_scopes[$i]}" \
        --query "length([?name=='${role_ids[$i]}'])" --only-show-errors -o tsv)
      if [[ "$remaining" != 0 ]]; then
        echo "IMPORTANT: temporary storage role not confirmed removed: ${role_urls[$i]}" >&2
        failed=1
      fi
    done
    if [[ "$rule_attempted" == 1 ]]; then
      az sql server firewall-rule delete --resource-group "$group" --server "$server" \
        --name "$rule" --only-show-errors --output none || true
    fi
    if [[ "$network_attempted" == 1 ]]; then
      az sql server update --resource-group "$group" --name "$server" \
        --enable-public-network false --only-show-errors --output none || failed=1
      if [[ "$(az sql server show --resource-group "$group" --name "$server" --query publicNetworkAccess -o tsv)" != Disabled ]] ||
         [[ "$(az sql server firewall-rule list --resource-group "$group" --server "$server" --query "length([?name=='$rule'])" -o tsv)" != 0 ]]; then
        echo 'IMPORTANT: SQL network cleanup not confirmed; inspect the server immediately.' >&2
        failed=1
      fi
    fi
    rm -rf -- "$work"
    if [[ "$failed" == 1 ]]; then exit 1; fi
    if [[ "$network_attempted" == 1 ]]; then
      echo 'PASS: temporary SQL access closed; temporary storage role assignments removed.'
    fi
    exit "$rc"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  echo 'Preparing an isolated, temporary Python environment (no Azure resources)...'
  "$python_bin" -m venv "$work/venv"
  "$py" -m pip install --disable-pip-version-check -q --only-binary=:all: -r backend/requirements.txt
  "$py" -c 'import pyodbc; assert "ODBC Driver 18 for SQL Server" in pyodbc.drivers(), "ODBC Driver 18 is required."'
  # Check the current public meter prices against the owner's verified quote.
  # Any price change requires a new review; do not silently assume the old rate.
  prices=$("$py" infra/cost/inspect-owner-test-prices.py)
  "$py" -c 'import json,sys; from decimal import Decimal
rows=json.load(sys.stdin)
expected={"gpt 4.1 mini Inp glbl":Decimal("0.0004"),"gpt 4.1 mini Outp glbl":Decimal("0.0016"),"Doc Content Extraction Standard":Decimal("5")}
actual={r["skuName"]:Decimal(str(r["retailPrice"])) for r in rows}
if actual!=expected: sys.exit("Retail rates changed. Stop and review before running the test.")
print("PASS: verified retail rates still match the owner test quote.")' <<< "$prices"
  # Verified Sweden Central retail rates: $0.40/$1.60 per million tokens,
  # $5.00 per thousand Standard document pages. Integer micro USD.
  rates=(--input-rate 400000 --output-rate 1600000 --pdf-rate 5000)
  "$py" -m "$module" --plan "${rates[@]}" "${files[@]}"

  [[ "$(az group show --name "$group" --query tags.project -o tsv)" == Lavoisier ]] ||
    { echo 'Unexpected project resource group.' >&2; exit 1; }
  # Names are discovered from the existing, successful deployments, never from
  # a user-provided connection secret or from a newly provisioned resource.
  outputs() {
    az deployment group show --resource-group "$group" --name "$1" \
      --query '{state:properties.provisioningState,outputs:properties.outputs}' -o json
  }
  database_outputs="$(outputs lavoisier-database)"
  foundation_outputs="$(outputs lavoisier-foundation)"
  foundry_outputs="$(outputs lavoisier-foundry)"
  names=$(DATABASE_OUTPUTS="$database_outputs" FOUNDATION_OUTPUTS="$foundation_outputs" FOUNDRY_OUTPUTS="$foundry_outputs" "$py" - <<'PY'
import os, json, re
def read(name):
    deployment=json.loads(os.environ[name])
    assert deployment["state"]=="Succeeded"
    return {k:v["value"] for k,v in deployment["outputs"].items()}
d,f,a=map(read,("DATABASE_OUTPUTS","FOUNDATION_OUTPUTS","FOUNDRY_OUTPUTS"))
server=d["sqlServerName"]; storage=f["storageAccountName"]; foundry=a["foundryAccountName"]
assert re.fullmatch(r"sql-lav-[a-z0-9]{13}", server) and d["databaseName"]=="lavoisier"
assert d["sqlServerFqdn"]==server+".database.windows.net"
assert re.fullmatch(r"stlavoisier[a-z0-9]{13}", storage)
assert f["sourceContainerName"]=="source-files" and f["catalogMediaContainerName"]=="catalog-media"
assert re.fullmatch(r"ai-lav-[a-z0-9]{13}", foundry)
assert a["openAiEndpoint"]==f"https://{foundry}.openai.azure.com/" and a["generationDeploymentName"]=="catalog-generation"
print(server,storage,foundry)
PY
)
  read -r server storage foundry <<< "$names"
  export LAVOISIER_ENVIRONMENT=development
  export LAVOISIER_AZURE_SQL_SERVER="$server.database.windows.net"
  export LAVOISIER_AZURE_SQL_DATABASE=lavoisier
  export LAVOISIER_AZURE_STORAGE_ACCOUNT="$storage"
  export LAVOISIER_AZURE_OPENAI_ENDPOINT="https://$foundry.openai.azure.com/"
  export LAVOISIER_AZURE_GENERATION_DEPLOYMENT=catalog-generation
  export LAVOISIER_AZURE_EMBEDDING_DEPLOYMENT=catalog-embedding
  "$py" - "$group" <<'PY'
import sys
from backend.app.owner_test import verify_deployment
from backend.app.config import load_settings
verify_deployment(load_settings(), sys.argv[1])
print("PASS: expected model, region, SQL free-limit pause and private storage verified.")
PY
  server_id="$(az sql server show --resource-group "$group" --name "$server" --query id -o tsv)"
  storage_scope="$(az storage account show --resource-group "$group" --name "$storage" --query id -o tsv)"
  if [[ "$(az sql server show --resource-group "$group" --name "$server" --query publicNetworkAccess -o tsv)" != Disabled ]] ||
     [[ "$(az sql server firewall-rule list --resource-group "$group" --server "$server" --query 'length(@)' -o tsv)" != 0 ]]; then
    echo 'Unexpected SQL networking state; no changes made.' >&2
    exit 1
  fi
  [[ "$(az rest --method get --url "https://management.azure.com${server_id}/azureADOnlyAuthentications/Default?api-version=2023-08-01" \
    --query properties.azureADOnlyAuthentication -o tsv)" == true ]] ||
    { echo 'Entra-only SQL authentication is required.' >&2; exit 1; }
  [[ "$(az cognitiveservices account show --resource-group "$group" --name "$foundry" --query properties.disableLocalAuth -o tsv)" == true ]] ||
    { echo 'Keyless Foundry authentication is required.' >&2; exit 1; }

  owner="$(az ad signed-in-user show --query id -o tsv)"
  [[ "$owner" =~ ^[a-fA-F0-9-]{36}$ ]] ||
    { echo 'Could not verify owner and blob role.' >&2; exit 1; }
  client_ip="$(curl -4 --fail --silent --show-error --max-time 10 https://api.ipify.org)"
  "$py" -c 'import ipaddress,sys; sys.exit(0 if ipaddress.IPv4Address(sys.argv[1]).is_global else 1)' "$client_ip"
  rule="lavoisier-owner-test-$(date +%s)-$$"
  echo 'This uses existing Azure resources, with two temporary container-scoped owner roles'
  echo 'and SQL access restricted to this Cloud Shell IPv4 address.'
  if [[ "$mode" == recover ]]; then
    echo 'Recovery: one additional generation request; total conservative AI upper estimate $0.077018.'
    echo 'Original files and saved PDF analysis are reused. Small Blob transactions/storage are separate.'
  else
    echo 'The AI ceiling is $0.10 (two requests); small Blob transactions/storage are separate.'
  fi
  echo 'Public trials stay disabled; no new Azure service or paid tier is created.'
  read -r -p "Type $prepare_confirmation to continue: " confirmation
  if [[ "$confirmation" != "$prepare_confirmation" ]]; then
    echo 'Cancelled before any Azure changes.'
    exit 0
  fi

  # Grant only missing direct container permissions, and remove only the
  # uniquely named assignments this invocation attempted to create.
  for container in source-files catalog-media; do
    role="Storage Blob Data Contributor"
    role_suffix=ba92f5b4-2d11-453d-a403-e96b0029c9fe
    if [[ "$mode" == recover && "$container" == source-files ]]; then
      role="Storage Blob Data Reader"
      role_suffix=2a2b9908-6ea1-4ae2-8e65-a410df84e7d1
    fi
    role_definition="$(az role definition list --name "$role" --query '[0].id' -o tsv)"
    [[ "$role_definition" == */roleDefinitions/"$role_suffix" ]] || { echo 'Unexpected Blob role.' >&2; exit 1; }
    scope="$storage_scope/blobServices/default/containers/$container"
    existing="$(az role assignment list --scope "$scope" \
      --query "length([?principalId=='$owner' && roleDefinitionName=='$role' && scope=='$scope'])" -o tsv)"
    if [[ "$existing" == 0 ]]; then
      id=$("$py" -c 'import uuid; print(uuid.uuid4())')
      url="https://management.azure.com$scope/providers/Microsoft.Authorization/roleAssignments/$id?api-version=2022-04-01"
      body=$("$py" - "$owner" "$role_definition" <<'PY'
import json,sys
print(json.dumps({"properties":{"principalId":sys.argv[1],"roleDefinitionId":sys.argv[2],"principalType":"User"}}))
PY
)
      role_urls+=("$url")
      role_ids+=("$id")
      role_scopes+=("$scope")
      az rest --method put --url "$url" --body "$body" --only-show-errors --output none
    fi
    echo "Ready: owner $role on $container (only new grants are removed afterward)."
  done
  # Confirm actual write and delete access BEFORE consuming the one-shot grant.
  # Only these uniquely named one-byte temporary blobs are touched.
  printf 'x' > "$work/probe"
  for container in source-files catalog-media; do
    if [[ "$mode" == recover && "$container" == source-files ]]; then
      ready=0
      for attempt in {1..12}; do
        if az storage blob list --auth-mode login --account-name "$storage" --container-name "$container" \
          --num-results 1 --only-show-errors --output none >/dev/null 2>&1; then
          ready=1
          break
        fi
        echo "Waiting for source read access (20 seconds). No AI request submitted."
        sleep 20
      done
      [[ "$ready" == 1 ]] || { echo 'Source read access not ready.' >&2; exit 1; }
      continue
    fi
    probe="owner-test-preflight/$("$py" -c 'import uuid; print(uuid.uuid4())')"
    probe_index=${#probe_paths[@]}
    probe_paths+=("$probe")
    probe_containers+=("$container")
    ready=0
    for attempt in {1..12}; do
      if az storage blob upload --auth-mode login --account-name "$storage" --container-name "$container" \
        --name "$probe" --file "$work/probe" --overwrite true --only-show-errors --output none >/dev/null 2>&1; then
        az storage blob delete --auth-mode login --account-name "$storage" --container-name "$container" \
          --name "$probe" --only-show-errors --output none
        unset "probe_paths[$probe_index]" "probe_containers[$probe_index]"
        ready=1
        break
      fi
      echo "Waiting for $container access (20 seconds). No AI request submitted."
      sleep 20
    done
    [[ "$ready" == 1 ]] || { echo 'Blob access not ready. No AI test was started.' >&2; exit 1; }
  done

  network_attempted=1
  az sql server update --resource-group "$group" --name "$server" --enable-public-network true --only-show-errors --output none
  rule_attempted=1
  az sql server firewall-rule create --resource-group "$group" --server "$server" --name "$rule" \
    --start-ip-address "$client_ip" --end-ip-address "$client_ip" --only-show-errors --output none
  # Serverless SQL can be sleeping. Retry ONLY this read-only check before
  # granting any AI allowance; never retry a metered inference request.
  "$py" - "$mode" <<'PY'
import sys, time
from backend.app.config import load_settings
from backend.app.sql_data import SqlDatabase, SqlDataError
from backend.app.owner_test_plan import WORKSPACE_ID
db=SqlDatabase(load_settings())
try:
    for attempt in range(6):
        try:
            with db.session() as cursor:
                cursor.execute("""SELECT CASE WHEN USER_NAME()='dbo' OR ISNULL(IS_ROLEMEMBER('db_owner'),0)=1 THEN 1 ELSE 0 END,
                    (SELECT sponsored_ai_enabled FROM billing.policy WHERE id=1),
                    (SELECT monthly_cap_microusd FROM billing.policy WHERE id=1),
                    (SELECT github_trial_enabled FROM app.runtime_settings WHERE id=1),
                    (SELECT COUNT(*) FROM app.workspaces WHERE id=?)""",str(WORKSPACE_ID))
                result=tuple(cursor.fetchone())
            if result!=(1,0,0,0,1 if sys.argv[1]=="recover" else 0):
                raise SystemExit("Unexpected owner, policy, or existing test grant; no metered requests allowed.")
            print("PASS: SQL ready; no new allowance authorized; all trials remain disabled.")
            break
        except SqlDataError:
            if attempt==5:
                raise SystemExit("SQL readiness could not be established. No metered requests submitted.")
            print("Waiting for SQL to become available (15 seconds).",flush=True)
            time.sleep(15)
finally:
    db.close()
PY
  execute_attempted=1
  # The selected Python command asks for separate explicit metered-call confirmation.
  "$py" -m "$module" --execute --resource-group "$group" "${rates[@]}" "${files[@]}"
)
