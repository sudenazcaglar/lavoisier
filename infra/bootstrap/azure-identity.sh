#!/usr/bin/env bash
# Run once in an authenticated Azure Cloud Shell. No model, compute, or storage is created.
(
  set -euo pipefail

  resource_group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  location="${LAVOISIER_LOCATION:-swedencentral}"
  identity_name="id-lavoisier-github-dev"
  credential_name="github-main"
  issuer="https://token.actions.githubusercontent.com"
  # Repositories using immutable GitHub OIDC subjects include owner and repository IDs.
  subject="repo:sudenazcaglar@169690738/lavoisier@1518080607:ref:refs/heads/main"
  audience="api://AzureADTokenExchange"

  subscription_id=$(az account show --query id -o tsv)
  tenant_id=$(az account show --query tenantId -o tsv)
  subscription_name=$(az account show --query name -o tsv)
  scope="/subscriptions/${subscription_id}/resourceGroups/${resource_group}"

  printf 'Active subscription: %s\nResource group: %s (%s)\nGitHub trust: %s\n' \
    "$subscription_name" "$resource_group" "$location" "$subject"
  printf 'The GitHub identity will receive Contributor on this resource group only.\n'
  read -r -p 'Type CREATE to continue: ' confirmation
  if [[ "$confirmation" != CREATE ]]; then
    printf 'Cancelled. No changes made.\n'
    exit 0
  fi

  if [[ "$(az group exists --name "$resource_group")" == true ]]; then
    existing_location=$(az group show --name "$resource_group" --query location -o tsv)
    existing_project=$(az group show --name "$resource_group" --query tags.project -o tsv)
    if [[ "$existing_location" != "$location" || "$existing_project" != Lavoisier ]]; then
      printf 'Existing resource group location or project tag does not match. Stopping.\n' >&2
      exit 1
    fi
  else
    az group create --name "$resource_group" --location "$location" \
      --tags project=Lavoisier environment=development --output none
  fi

  az provider register --namespace Microsoft.ManagedIdentity --wait --output none
  if ! az identity show --resource-group "$resource_group" --name "$identity_name" --output none 2>/dev/null; then
    az identity create --resource-group "$resource_group" --name "$identity_name" \
      --location "$location" --output none
  fi
  client_id=$(az identity show --resource-group "$resource_group" --name "$identity_name" --query clientId -o tsv)
  principal_id=$(az identity show --resource-group "$resource_group" --name "$identity_name" --query principalId -o tsv)

  if existing_credential=$(az identity federated-credential show --identity-name "$identity_name" \
    --resource-group "$resource_group" --name "$credential_name" --output json 2>/dev/null); then
    if ! python3 -c 'import json, sys; c=json.load(sys.stdin); sys.exit(0 if c.get("issuer")==sys.argv[1] and c.get("subject")==sys.argv[2] and c.get("audiences")==[sys.argv[3]] else 1)' \
         "$issuer" "$subject" "$audience" <<< "$existing_credential"; then
      printf 'An existing federated credential differs from the expected trust. Stopping.\n' >&2
      exit 1
    fi
  else
    az identity federated-credential create --identity-name "$identity_name" \
      --resource-group "$resource_group" --name "$credential_name" \
      --issuer "$issuer" --subject "$subject" --audiences "$audience" --output none
  fi

  matching_roles=$(az role assignment list --scope "$scope" \
    --query "length([?principalId=='${principal_id}' && roleDefinitionName=='Contributor'])" -o tsv)
  if [[ "$matching_roles" == 0 ]]; then
    az role assignment create --assignee-object-id "$principal_id" \
      --assignee-principal-type ServicePrincipal --role Contributor --scope "$scope" --output none
  fi

  printf '\nAdd these non-secret identifiers as GitHub Actions repository variables:\n'
  printf 'AZURE_CLIENT_ID=%s\nAZURE_TENANT_ID=%s\nAZURE_SUBSCRIPTION_ID=%s\nAZURE_RESOURCE_GROUP=%s\n' \
    "$client_id" "$tenant_id" "$subscription_id" "$resource_group"
  printf '\nNo client secret was created. Do not post these values in chat.\n'
)
