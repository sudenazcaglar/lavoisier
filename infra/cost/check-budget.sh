#!/usr/bin/env bash
set -euo pipefail

if [[ ! "${AZURE_RESOURCE_GROUP:-}" =~ ^[a-zA-Z0-9._-]{1,90}$ ]]; then
  echo 'AZURE_RESOURCE_GROUP is missing or invalid.' >&2
  exit 1
fi

# An active budget is required before deploying. Reported costs may be delayed.
subscription_id=$(az account show --query id -o tsv)
budget_status=$(az rest --method get \
  --url "https://management.azure.com/subscriptions/${subscription_id}/resourcegroups/${AZURE_RESOURCE_GROUP}/providers/Microsoft.Consumption/budgets/lavoisier-monthly?api-version=2023-11-01" \
  --query '{amount:properties.amount,currency:properties.currentSpend.unit,period:properties.timeGrain,spent:properties.currentSpend.amount}' \
  --output json)
python3 - "$budget_status" <<'PY'
import json
import sys
from decimal import Decimal, InvalidOperation

try:
    budget = json.loads(sys.argv[1])
    amount = Decimal(str(budget["amount"]))
    spent = Decimal(str(budget["spent"]))
    if not amount.is_finite() or not spent.is_finite():
        raise ValueError("Non-finite amount")
    if (
        budget["currency"] != "USD"
        or budget["period"] != "Monthly"
        or not 0 < amount <= 10
        or spent < 0
        or spent >= amount * Decimal("0.8")
    ):
        sys.exit("Cost guard: an active monthly USD budget of at most 10, below 80% reported usage, is required.")
except (KeyError, TypeError, ValueError, InvalidOperation):
    sys.exit("Cost guard: budget or reported spend could not be verified.")
print("Azure budget guard passed (reported spend; not a hard cap).")
PY
