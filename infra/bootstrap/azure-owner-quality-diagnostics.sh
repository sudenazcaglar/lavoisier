#!/usr/bin/env bash
# Read the archived proposal, validation report, and cached PDF of the approved
# quality test. No SQL access, model requests, source changes, or paid tiers.
(
  set -euo pipefail
  umask 077
  group="${LAVOISIER_RESOURCE_GROUP:-rg-lavoisier-dev}"
  [[ "$group" =~ ^[a-zA-Z0-9._-]{1,90}$ ]]
  workspace=39bb48ed-0145-4fc5-bdb8-ebb1d23594c7
  original_run=2eeb7a5c-54c6-432e-a884-0fe543e1ff8e
  quality_run=e721688c-8fb0-5aa2-a513-0644b9c289f7
  container=source-files
  prefix="workspaces/$workspace/runs/$quality_run/generation"
  [[ "$(az group show -g "$group" --query tags.project -o tsv)" == Lavoisier ]]
  storage="$(az deployment group show -g "$group" -n lavoisier-foundation \
    --query properties.outputs.storageAccountName.value -o tsv)"
  [[ "$storage" =~ ^stlavoisier[a-z0-9]{13}$ ]]
  storage_scope="$(az storage account show -g "$group" -n "$storage" --query id -o tsv)"
  [[ "$storage_scope" == */storageAccounts/"$storage" ]]
  [[ "$(az storage account show -g "$group" -n "$storage" --query allowBlobPublicAccess -o tsv)" == false ]]
  scope="$storage_scope/blobServices/default/containers/$container"
  work="$(mktemp -d)"
  role_url=""
  role_id=""
  cleanup() {
    local rc=$? remaining
    trap - EXIT INT TERM
    set +e
    rm -rf -- "$work"
    if [[ -n "$role_url" ]]; then
      az rest --method delete --url "$role_url" --only-show-errors -o none
      remaining="$(az role assignment list --scope "$scope" \
        --query "length([?name=='$role_id'])" --only-show-errors -o tsv)"
      if [[ "$remaining" != 0 ]]; then
        echo "IMPORTANT: temporary read role removal not confirmed: $role_id" >&2
        exit 1
      fi
      echo 'PASS: temporary diagnostic Blob Reader role removed.'
    fi
    exit "$rc"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  echo 'Read three existing private JSON records only. No SQL access or AI requests.'
  echo 'If necessary, temporarily grant the signed-in owner Blob Reader on source-files.'

  blob_args=(--account-name "$storage" --container-name "$container" --auth-mode login --only-show-errors)
  # Require a complete, digest-verified read, not just permission to inspect a
  # blob's metadata. During RBAC propagation, the metadata and content reads
  # can succeed at different times. Retry only existing, immutable blob reads.
  fetch_once() {
    local key="$1" output="$2" digest
    if ! digest="$(az storage blob show "${blob_args[@]}" --name "$key" --query metadata.sha256 -o tsv 2>"$work/read-error")"; then
      return 75
    fi
    [[ "$digest" =~ ^[a-f0-9]{64}$ ]] || { echo 'Invalid archived digest.' >&2; return 1; }
    rm -f -- "$output"
    if ! az storage blob download "${blob_args[@]}" --name "$key" --file "$output" --no-progress -o none 2>"$work/read-error"; then
      return 75
    fi
    python3 - "$output" "$digest" <<'PY_CHECK'
import hashlib, pathlib, sys
data = pathlib.Path(sys.argv[1]).read_bytes()
if not 1 <= len(data) <= 2 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != sys.argv[2]:
    raise SystemExit("Archive digest or size mismatch.")
PY_CHECK
  }
  fetch_with_wait() {
    local key="$1" output="$2" attempt rc
    for attempt in {1..12}; do
      if fetch_once "$key" "$output"; then
        echo "PASS: read and verified ${key##*/}."
        return 0
      else
        rc=$?
      fi
      [[ "$rc" == 75 ]] || return "$rc"
      if [[ "$attempt" == 12 ]]; then
        echo "Could not read ${key##*/} after waiting for Blob Reader access." >&2
        cat "$work/read-error" >&2
        return 1
      fi
      echo "Waiting for read access to ${key##*/} (15 seconds); no AI requests."
      sleep 15
    done
  }

  if fetch_once "$prefix/proposal.json" "$work/proposal.json"; then
    echo 'PASS: read and verified proposal.json with existing access.'
  else
    rc=$?
    [[ "$rc" == 75 ]] || exit "$rc"
    # An authorization failure is the only reason to request a temporary role.
    # Preserve the existing access level on missing/corrupt records or other failures.
    if ! grep -Eiq 'required permissions|authorizationpermissionmismatch|authorizationfailure|forbidden|(^|[^0-9])403([^0-9]|$)|not authorized' "$work/read-error"; then
      cat "$work/read-error" >&2
      exit 1
    fi
    owner="$(az ad signed-in-user show --query id -o tsv)"
    [[ "$owner" =~ ^[a-fA-F0-9-]{36}$ ]]
    role_definition="$(az role definition list --name 'Storage Blob Data Reader' --query '[0].id' -o tsv)"
    [[ "$role_definition" == */roleDefinitions/2a2b9908-6ea1-4ae2-8e65-a410df84e7d1 ]]
    role_id="$(python3 -c 'import uuid; print(uuid.uuid4())')"
    role_url="https://management.azure.com$scope/providers/Microsoft.Authorization/roleAssignments/$role_id?api-version=2022-04-01"
    body="$(python3 -c 'import json,sys; print(json.dumps({"properties":{"principalId":sys.argv[1],"roleDefinitionId":sys.argv[2],"principalType":"User"}}))' "$owner" "$role_definition")"
    az rest --method put --url "$role_url" --body "$body" --only-show-errors -o none
    echo 'Temporary Blob Reader assigned; waiting for complete data access.'
    fetch_with_wait "$prefix/proposal.json" "$work/proposal.json"
  fi
  fetch_with_wait "$prefix/validation.json" "$work/validation.json"
  pdf_source="$(python3 - "$work/proposal.json" <<'PY'
import json, sys, uuid
with open(sys.argv[1], encoding="utf-8") as f:
    record = json.load(f)
if record["schema_version"] != 2 or record["product_limit"] != 3:
    raise SystemExit("Unexpected quality proposal schema or quota.")
sources = {str(uuid.UUID(r["source_id"])) for r in record["references"] if "start_page" in r["locator"]}
if len(sources) != 1:
    raise SystemExit("Exactly one cached PDF must be referenced.")
print(sources.pop())
PY
)"
  fetch_with_wait "workspaces/$workspace/runs/$original_run/sources/$pdf_source/layout.json" "$work/layout.json"
  python3 - "$work" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
def load(name):
    return json.loads((root / name).read_text(encoding="utf-8"))
snapshot, report, layout = (load(name) for name in ("proposal.json", "validation.json", "layout.json"))
proposal = snapshot["proposal"]
if len(report["products"]) + report["omitted_proposal_count"] != len(proposal["products"]):
    raise SystemExit("Proposal and report counts disagree.")
print("PROPOSED PRODUCT COUNT:", len(proposal["products"]))
print("CREATED DRAFT COUNT:", sum(p["draft_created"] for p in report["products"]))
for item in report["products"]:
    p = proposal["products"][item["proposal_index"]]
    print("CANDIDATE:", json.dumps({"sku":p["sku"], "title":p["title"], "draft_created":item["draft_created"],
                                  "section_issues":item["section_issues"], "reason":item.get("reason")},ensure_ascii=False))
print("ORIGINAL STRUCTURED PROPOSAL")
print(json.dumps(proposal, ensure_ascii=False, indent=2))
print("VALIDATION REPORT")
print(json.dumps(report, ensure_ascii=False, indent=2))
print("CACHED PDF LAYOUT")
for content in layout["contents"]:
    if content.get("kind") == "document":
        print(content["markdown"])
print("PASS: private record digests verified and diagnostics read; no model or SQL requests.")
PY
)
