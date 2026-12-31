#!/usr/bin/env bash
# Run in Azure Cloud Shell after the Foundry deployment succeeds.
(
  set -euo pipefail
  resource_group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  if [[ ! "$resource_group" =~ ^[a-zA-Z0-9._-]{1,90}$ ]]; then
    echo 'Invalid resource group.' >&2
    exit 1
  fi
  if [[ "$(az group show --name "$resource_group" --query tags.project -o tsv)" != Lavoisier ]]; then
    echo 'Resource group is not tagged as Lavoisier.' >&2
    exit 1
  fi

  deployment=$(az deployment group show --resource-group "$resource_group" \
    --name lavoisier-foundry \
    --query '{state:properties.provisioningState,outputs:properties.outputs}' -o json)
  account=$(python3 -c '
import json, re, sys
d = json.load(sys.stdin)
if d.get("state") != "Succeeded":
    sys.exit("Foundry deployment has not succeeded.")
o = d["outputs"]
account = o["foundryAccountName"]["value"]
if not (
    re.fullmatch(r"ai-lav-[a-z0-9]{13}", account)
    and o["foundryProjectName"]["value"] == "lavoisier"
    and o["generationDeploymentName"]["value"] == "catalog-generation"
    and o["embeddingDeploymentName"]["value"] == "catalog-embedding"
    and o["openAiEndpoint"]["value"] == f"https://{account}.openai.azure.com/"
):
    sys.exit("Unexpected Foundry deployment outputs.")
print(account)
' <<< "$deployment")
  scope=$(az cognitiveservices account show --resource-group "$resource_group" \
    --name "$account" --query id -o tsv)
  account_state=$(az cognitiveservices account show --resource-group "$resource_group" \
    --name "$account" --query '[kind,properties.provisioningState,properties.disableLocalAuth]' -o json)
  python3 -c '
import json, sys
if json.load(sys.stdin) != ["AIServices", "Succeeded", True]:
    sys.exit("Foundry account is not ready or key-based authentication is enabled.")
' <<< "$account_state"
  runtime_id=$(az identity show --resource-group "$resource_group" \
    --name id-lavoisier-runtime --query principalId -o tsv)
  owner_id=$(az ad signed-in-user show --query id -o tsv)
  if [[ -z "$scope" || ! "$runtime_id" =~ ^[a-fA-F0-9-]{36}$ || ! "$owner_id" =~ ^[a-fA-F0-9-]{36}$ || "$runtime_id" == "$owner_id" ]]; then
    echo 'Could not verify the account scope and principals.' >&2
    exit 1
  fi

  echo "Foundry account: $account"
  echo 'Grant only model inference access to the runtime identity and signed-in user.'
  echo 'Then make one small structured generation call and one embedding call using the signed-in user.'
  echo 'These two model requests are metered; no resources will be created.'
  read -r -p 'Type GRANT to continue: ' confirmation
  if [[ "$confirmation" != GRANT ]]; then
    echo 'Cancelled. No changes made.'
    exit 0
  fi

  grant_role() {
    local principal="$1" principal_type="$2" label="$3" existing
    existing=$(az role assignment list --scope "$scope" \
      --query "length([?principalId=='${principal}' && roleDefinitionName=='Cognitive Services OpenAI User'])" -o tsv)
    if [[ "$existing" == 0 ]]; then
      az role assignment create --assignee-object-id "$principal" \
        --assignee-principal-type "$principal_type" \
        --role 'Cognitive Services OpenAI User' --scope "$scope" --output none
    fi
    echo "Ready: Cognitive Services OpenAI User ($label)"
  }
  grant_role "$runtime_id" ServicePrincipal runtime
  grant_role "$owner_id" User owner

  python3 - "$account" <<'PY'
import json
import math
import subprocess
import sys
import time
import urllib.error
import urllib.request

base = f"https://{sys.argv[1]}.openai.azure.com/openai/v1/"
def invoke(path, payload, allow_propagation=False):
    attempts = 11 if allow_propagation else 1
    for attempt in range(attempts):
        token = subprocess.check_output(
            ["az", "account", "get-access-token", "--resource",
             "https://ai.azure.com", "--query", "accessToken", "-o", "tsv"],
            text=True,
        ).strip()
        request = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            # Only print a safe provider code, never the token or response body.
            try:
                detail = json.loads(error.read(4096)).get("error", {})
                provider_code = str(detail.get("code", "unknown"))
                if not provider_code.isascii() or not provider_code.replace("_", "").replace("-", "").isalnum() or len(provider_code) > 80:
                    provider_code = "unknown"
                message = str(detail.get("message", "")).lower()
            except (ValueError, AttributeError, TypeError):
                provider_code, message = "unknown", ""
            audience_error = "audience" in message or "token scope" in message
            if error.code in (401, 403) and not audience_error and attempt + 1 < attempts:
                print("Waiting for inference role propagation (30 seconds).", flush=True)
                time.sleep(30)
                continue
            hint = " Check the token audience." if audience_error else ""
            sys.exit(f"Foundry {path} failed: HTTP {error.code} ({provider_code}).{hint} No automatic billing retries.")
        except urllib.error.URLError:
            sys.exit(f"Foundry {path} connection failed. No automatic retries.")

generation = invoke("chat/completions", {
    "model": "catalog-generation",
    "messages": [
        {"role": "system", "content": "Extract the color explicitly stated in the product text."},
        {"role": "user", "content": "A blue ceramic mug."},
    ],
    "max_completion_tokens": 64,
    "response_format": {
        "type": "json_schema",
        "json_schema": {
            "name": "product_color",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"color": {"type": "string"}},
                "required": ["color"],
                "additionalProperties": False,
            },
        },
    },
}, allow_propagation=True)
choice = generation["choices"][0]
if choice["finish_reason"] != "stop" or json.loads(choice["message"]["content"]) != {"color": "blue"}:
    sys.exit("Generation did not return the expected structured result.")
print("PASS: structured product extraction; usage:", generation.get("usage"))

embedding = invoke("embeddings", {
    "model": "catalog-embedding",
    "input": "Blue ceramic mug",
    "encoding_format": "float",
})
vector = embedding["data"][0]["embedding"]
if len(vector) != 1536 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vector):
    sys.exit("Embedding returned an invalid vector.")
print("PASS: embedding (1536 dimensions); usage:", embedding.get("usage"))
print("Foundry inference is verified with the signed-in user. Runtime identity inference will be verified when hosted.")
PY
)
