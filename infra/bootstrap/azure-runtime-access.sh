#!/usr/bin/env bash
# Run after the Azure foundation deployment, as the subscription owner.
(
  set -euo pipefail

  resource_group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  if [[ ! "$resource_group" =~ ^[a-zA-Z0-9._-]{1,90}$ ]]; then
    printf 'Invalid resource group.\n' >&2
    exit 1
  fi
  group_id=$(az group show --name "$resource_group" --query id -o tsv)
  project=$(az group show --name "$resource_group" --query tags.project -o tsv)
  if [[ "$project" != Lavoisier ]]; then
    printf 'Resource group is not tagged as Lavoisier. Stopping.\n' >&2
    exit 1
  fi

  deployment=$(az deployment group show --resource-group "$resource_group" \
    --name lavoisier-foundation \
    --query '{state:properties.provisioningState,outputs:properties.outputs}' -o json)
  names=$(python3 -c '
import json, re, sys
deployment = json.load(sys.stdin)
if deployment.get("state") != "Succeeded":
    sys.exit("Foundation deployment has not succeeded.")
outputs = deployment["outputs"]
vault = outputs["keyVaultName"]["value"]
storage = outputs["storageAccountName"]["value"]
runtime = outputs["runtimeIdentityName"]["value"]
queue = outputs["ingestionQueueName"]["value"]
if not (
    re.fullmatch(r"kv-lav-[a-z0-9]{13}", vault)
    and re.fullmatch(r"stlavoisier[a-z0-9]{13}", storage)
    and runtime == "id-lavoisier-runtime"
    and queue == "ingestion-jobs"
):
    sys.exit("Unexpected foundation resource names. Stopping.")
print(vault, storage, runtime, queue)
' <<< "$deployment")
  read -r vault storage runtime queue <<< "$names"

  vault_scope="${group_id}/providers/Microsoft.KeyVault/vaults/${vault}"
  storage_scope="${group_id}/providers/Microsoft.Storage/storageAccounts/${storage}"
  queue_scope="${storage_scope}/queueServices/default/queues/${queue}"
  runtime_id=$(az identity show --resource-group "$resource_group" \
    --name "$runtime" --query principalId -o tsv)
  owner_id=$(az ad signed-in-user show --query id -o tsv)
  if [[ ! "$runtime_id" =~ ^[a-fA-F0-9-]{36}$ || ! "$owner_id" =~ ^[a-fA-F0-9-]{36}$ || "$runtime_id" == "$owner_id" ]]; then
    printf 'Could not verify the runtime identity and signed-in user. Stopping.\n' >&2
    exit 1
  fi

  printf 'Resource group: %s\n' "$resource_group"
  printf 'Runtime identity: %s\n' "$runtime"
  printf 'Runtime grants: read secrets in %s; manage blobs in %s; process messages in %s.\n' "$vault" "$storage" "$queue"
  printf 'Signed-in user grant: manage secrets in %s only.\n' "$vault"
  printf 'No new subscription or resource group permissions will be granted.\n'
  read -r -p 'Type GRANT to continue: ' confirmation
  if [[ "$confirmation" != GRANT ]]; then
    printf 'Cancelled. No changes made.\n'
    exit 0
  fi

  grant_role() {
    local principal="$1" principal_type="$2" role="$3" scope="$4" existing
    existing=$(az role assignment list --scope "$scope" \
      --query "length([?principalId=='${principal}' && roleDefinitionName=='${role}'])" -o tsv)
    if [[ "$existing" == 0 ]]; then
      az role assignment create --assignee-object-id "$principal" \
        --assignee-principal-type "$principal_type" --role "$role" --scope "$scope" \
        --output none
    fi
    printf 'Ready: %s\n' "$role"
  }

  grant_role "$runtime_id" ServicePrincipal 'Key Vault Secrets User' "$vault_scope"
  grant_role "$runtime_id" ServicePrincipal 'Storage Blob Data Contributor' "$storage_scope"
  grant_role "$runtime_id" ServicePrincipal 'Storage Queue Data Contributor' "$queue_scope"
  grant_role "$owner_id" User 'Key Vault Secrets Officer' "$vault_scope"
  printf '\nScoped access configured. Azure role propagation may take a few minutes.\n'
)
