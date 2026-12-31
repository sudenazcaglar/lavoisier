"""Read-only Azure public retail pricing lookup; never authorizes AI spending.

Print candidates for manual verification of the exact meters and billing units.
Retail prices are not necessarily the subscription's negotiated invoice rates.
"""
import json
import urllib.parse
import urllib.request

REGION = "swedencentral"
BASE = "https://prices.azure.com/api/retail/prices"
seen = set()
rows = []
for condition in (
    "serviceName eq 'Cognitive Services'",
    "contains(productName, 'Content Understanding')",
):
    query = {
        "api-version": "2023-01-01-preview",
        "currencyCode": "'USD'",
        "$filter": f"armRegionName eq '{REGION}' and priceType eq 'Consumption' and ({condition})",
    }
    url = BASE + "?" + urllib.parse.urlencode(query)
    for _ in range(50):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "prices.azure.com":
            raise SystemExit("Unexpected retail price pagination host.")
        with urllib.request.urlopen(url, timeout=30) as response:
            page = json.load(response)
        for item in page.get("Items", []):
            names = " ".join(str(item.get(k, "")) for k in ("productName", "skuName", "meterName")).lower()
            compact = names.replace("-", "").replace(" ", "").replace(".", "")
            model_match = "gpt41mini" in compact and "global" in compact and "batch" not in compact
            document_match = "contentunderstanding" in compact and "document" in names
            if not (model_match or document_match):
                continue
            key = (item.get("meterId"), item.get("skuId"), item.get("effectiveStartDate"), item.get("tierMinimumUnits"))
            if key in seen:
                continue
            seen.add(key)
            rows.append({k: item.get(k) for k in ("productName", "skuName", "meterName", "unitOfMeasure",
                                                  "retailPrice", "currencyCode", "effectiveStartDate", "tierMinimumUnits")})
        url = page.get("NextPageLink")
        if not url:
            break
    else:
        raise SystemExit("Price lookup page limit reached; do not infer missing rates.")
print(json.dumps(rows, indent=2, ensure_ascii=False))
if not rows:
    print("No matching retail meters returned; verify pricing in Azure before enabling the test.")
