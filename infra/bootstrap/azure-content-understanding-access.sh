#!/usr/bin/env bash
# Run in Azure Cloud Shell to enable document extraction on the existing Foundry resource.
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
  echo 'Grant only Content Understanding read/analyze access to the runtime and signed-in user.'
  echo 'One single-page sample PDF will be analyzed. No new resource or model will be created.'
  read -r -p 'Type GRANT to continue: ' confirmation
  if [[ "$confirmation" != GRANT ]]; then
    echo 'Cancelled. No changes made.'
    exit 0
  fi

  grant_role() {
    local principal="$1" principal_type="$2" label="$3" role existing
    role='Cognitive Services Content Understanding Reader'
    existing=$(az role assignment list --scope "$scope" \
      --query "length([?principalId=='${principal}' && roleDefinitionName=='${role}'])" -o tsv)
    if [[ "$existing" == 0 ]]; then
      az role assignment create --assignee-object-id "$principal" \
        --assignee-principal-type "$principal_type" --role "$role" --scope "$scope" --output none
    fi
    echo "Ready: $role ($label)"
  }
  grant_role "$runtime_id" ServicePrincipal runtime
  grant_role "$owner_id" User owner

  python3 - "$account" <<'PY'
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

endpoint = f"https://{sys.argv[1]}.cognitiveservices.azure.com"
api_version = "2025-11-01"
resource = "https://cognitiveservices.azure.com"
def get_token(audience):
    return subprocess.check_output(
        ["az", "account", "get-access-token", "--resource", audience,
         "--query", "accessToken", "-o", "tsv"], text=True
    ).strip()

def request(path, token, content=None):
    headers = {"Authorization": f"Bearer {token}"}
    if content is not None:
        headers["Content-Type"] = "application/pdf"
    req = urllib.request.Request(endpoint + path, data=content, headers=headers)
    with urllib.request.urlopen(req, timeout=45) as response:
        return response.status, json.load(response)

# Verify access using a nonbillable analyzer metadata read. Only the selected
# token audience is subsequently used for the single billable analyze call.
analyzer = f"/contentunderstanding/analyzers/prebuilt-layout?api-version={api_version}"
token = None
for attempt in range(11):
    for audience in (resource, "https://ai.azure.com"):
        candidate = get_token(audience)
        try:
            request(analyzer, candidate)
            token = candidate
            resource = audience
            break
        except urllib.error.HTTPError as error:
            if error.code not in (401, 403):
                sys.exit(f"Analyzer metadata request failed: HTTP {error.code}.")
    if token:
        break
    if attempt < 10:
        print("Waiting for Content Understanding role propagation (30 seconds).", flush=True)
        time.sleep(30)
if not token:
    sys.exit("Content Understanding access could not be verified (401/403). No analysis was submitted.")
print("PASS: analyzer access; token audience:", resource)

# Generate an original, single-page PDF containing a small product catalog.
stream = b"""BT /F1 18 Tf 60 730 Td (Product Catalog) Tj
/F1 12 Tf 0 -42 Td (SKU: MUG-001) Tj
0 -24 Td (Product: Ceramic mug) Tj
0 -24 Td (Color: Blue) Tj
0 -24 Td (Price: 12.50 USD) Tj ET
"""
objects = [
    b"<< /Type /Catalog /Pages 2 0 R >>",
    b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
    b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
]
pdf = bytearray(b"%PDF-1.4\n")
offsets = [0]
for index, obj in enumerate(objects, 1):
    offsets.append(len(pdf))
    pdf.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
xref = len(pdf)
pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
for offset in offsets[1:]:
    pdf.extend(f"{offset:010d} 00000 n \n".encode())
pdf.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())

try:
    code, operation = request(
        f"/contentunderstanding/analyzers/prebuilt-layout:analyzeBinary?api-version={api_version}&range=1",
        token, bytes(pdf),
    )
    if code != 202:
        sys.exit("Analyze operation was not accepted.")
    operation_id = str(uuid.UUID(operation["id"]))
    print("PDF analysis accepted. Waiting for extracted layout...", flush=True)
    for _ in range(60):
        _, data = request(
            f"/contentunderstanding/analyzerResults/{operation_id}?api-version={api_version}",
            token,
        )
        if data["status"] == "Succeeded":
            result = data["result"]
            markdown = "\n".join(c["markdown"] for c in result["contents"])
            if not re.search(r"MUG[\s-]*001", markdown, re.I) or "12.50" not in markdown:
                sys.exit("Content extraction did not preserve the expected product values.")
            print("PASS: PDF layout extraction")
            print(markdown)
            print("Usage:", result.get("usage", data.get("usage", "not returned")))
            break
        if data["status"] not in ("NotStarted", "Running"):
            sys.exit(f"Content Understanding operation did not succeed: {data['status']}.")
        time.sleep(2)
    else:
        sys.exit("Analysis is still pending. No second analysis was submitted.")
except urllib.error.HTTPError as error:
    sys.exit(f"Content Understanding request failed: HTTP {error.code}. No analysis retries.")
except urllib.error.URLError:
    sys.exit("Content Understanding connection failed. No analysis retries.")
PY
)
