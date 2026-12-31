"""Read the three exact Sweden Central retail meters without authorizing spending."""
import json
import urllib.parse
import urllib.request
from decimal import Decimal

BASE = "https://prices.azure.com/api/retail/prices"
METERS = (
    ("Azure OpenAI", "gpt 4.1 mini Inp glbl"),
    ("Azure OpenAI", "gpt 4.1 mini Outp glbl"),
    ("Azure Content Understanding", "Doc Content Extraction Standard"),
)
results = []
for product, sku in METERS:
    product_filter = ("contains(productName, 'Content Understanding')" if product == "Azure Content Understanding"
                      else f"productName eq '{product}'")
    query = {
        "api-version": "2023-01-01-preview",
        "currencyCode": "'USD'",
        "$filter": (
            f"armRegionName eq 'swedencentral' and priceType eq 'Consumption' "
            f"and {product_filter} and skuName eq '{sku}'"
        ),
    }
    url = BASE + "?" + urllib.parse.urlencode(query)
    candidates = []
    for _ in range(20):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "prices.azure.com":
            raise SystemExit("Unexpected retail price pagination host.")
        with urllib.request.urlopen(url, timeout=30) as response:
            page = json.load(response)
        for item in page.get("Items", []):
            if (
                item.get("armRegionName") == "swedencentral"
                and item.get("skuName") == sku
                and item.get("currencyCode") == "USD"
                and item.get("unitOfMeasure") == "1K"
                and item.get("tierMinimumUnits") == 0
                and Decimal(str(item.get("retailPrice", 0))) > 0
            ):
                candidates.append(item)
        url = page.get("NextPageLink")
        if not url:
            break
    else:
        raise SystemExit("Price lookup page limit reached.")
    # Do not infer a missing or ambiguous price from a different meter.
    if not candidates:
        raise SystemExit(f"Missing exact meter: {sku}. Verify before spending.")
    latest_date = max(item.get("effectiveStartDate", "") for item in candidates)
    current = [item for item in candidates if item.get("effectiveStartDate", "") == latest_date]
    if len({Decimal(str(item["retailPrice"])) for item in current}) != 1:
        raise SystemExit(f"Ambiguous current rate for {sku}. Verify before spending.")
    results.append({k: current[0].get(k) for k in ("productName", "skuName", "meterName", "unitOfMeasure",
                                                 "retailPrice", "currencyCode", "effectiveStartDate")})
print(json.dumps(results, indent=2))
