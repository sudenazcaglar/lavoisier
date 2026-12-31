"""Track explicit source identities independently of model recall.

A conservative fallback handles clearly bounded, code-terminated Markdown
records. Ambiguous layouts are reported, never converted to invented products.
The original structured model proposal remains immutable.
"""
from dataclasses import dataclass, replace
import re

from .catalog_extraction import CatalogDraft, CatalogRequest, _normalized
from .catalog_proposals import (
    CatalogProposal, ProductProposal, SourceSection, SCHEMA_VERSION,
    _anchor_matches, _currency, _decimal, _valid, evaluate_proposal,
)

COVERAGE_VALIDATOR_VERSION = 2
# Only standalone, expressly labelled identifiers; no guessing model names,
# embedded compatibility codes, generic numbers, or arbitrary mentions.
_CODE = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]+)?"
    r"(?:SKU|product[ \t]+(?:code|id)|item[ \t]+code|ürün[ \t]+kodu|ürün[ \t]+kod|artikelnummer)"
    r"[ \t]*:[ \t]*([\w][\w.-]{0,99})[ \t]*$"
)
_HEADING = re.compile(r"^#{1,6}\s+(.+)$")
_PRICE = re.compile(
    r"^(?:#{1,6}\s+)?(?:price\s*:\s*|fiyat\s*:\s*)?"
    r"(?:(\d+(?:[.,]\d+)?)\s*([A-Za-z]{2,3}|₺|€|US\$|CA\$|A\$)"
    r"|([A-Za-z]{2,3}|₺|€|US\$|CA\$|A\$)\s*(\d+(?:[.,]\d+)?))$",
    re.IGNORECASE,
)
MAX_HINTS = 40


@dataclass(frozen=True)
class ExplicitRecord:
    source_ref: str
    sku: str
    code_start: int
    code_end: int
    candidate: ProductProposal | None = None

    def marker(self):
        return self.source_ref, self.sku, self.code_start, self.code_end


def _heading(line):
    match = _HEADING.fullmatch(line)
    return match.group(1).strip() if match else None


def _price(line):
    match = _PRICE.fullmatch(line)
    if not match:
        return None
    amount, currency = (match.group(1), match.group(2)) if match.group(1) else (match.group(4), match.group(3))
    return (amount, currency) if _decimal(amount) is not None and _currency(currency) else None


def _candidate(ref, text, start, code, sku):
    # The fallback is intentionally restricted to an explicit end-of-record
    # code, preceded by a stand-alone price AND a recognizable title line.
    # Do not infer product boundaries in arbitrary prose or joined pages.
    region = text[start:code.start()]
    lines = [(m.start(), m.end(), m.group().strip())
             for m in re.finditer(r"[^\r\n]+", region)
             if m.group().strip()]
    while lines and (lines[0][2].startswith("<!--") and lines[0][2].endswith("-->")
                     or lines[0][2].startswith("![")):
        lines.pop(0)
    if len(lines) < 2 or len(region) > 6000:
        return None
    # Internal comments/images/tables or layout separators are not an
    # unambiguous sequential record. A price-heading is accepted.
    if any(line.startswith(("<!--", "![", "|", "---")) for _, _, line in lines):
        return None
    price = _price(lines[-1][2])
    if price is None:
        return None
    first = lines[0][2]
    title = _heading(first)
    category = None
    body_index = 1
    second = _heading(lines[1][2]) if len(lines) > 2 else None
    if second is not None and _price(lines[1][2]) is None:
        if start == 0:
            # Opening catalog/group headings can look like a model name.
            return None
        # The original naming line can be a model label followed by an
        # explicit product-type heading. Keep the source model name as title.
        title = title or first
        category = second
        body_index = 2
    if not _valid(title, 250) or _price(first) or not any(ch.isalpha() for ch in title):
        return None
    if category is not None and not _valid(category, 120):
        return None
    # A second heading within the body is a possible additional record.
    if any(_heading(line) is not None for _, _, line in lines[body_index:-1]):
        return None
    description = None
    if body_index < len(lines) - 1:
        description = region[lines[body_index][0]:lines[-2][1]].strip()
        if not _valid(description, 2000):
            return None
    begin, end = first, code.group().strip()
    if len(_anchor_matches(begin, text)) != 1 or len(_anchor_matches(end, text)) != 1:
        return None
    return ProductProposal(
        title=title, sku=sku, category=category, description=description,
        price_amount=price[0], currency=price[1], attributes=[], variants=[],
        source_sections=[SourceSection(start_ref=ref, end_ref=ref, start_anchor=begin, end_anchor=end)],
        photo_matches=[], review_notes=["Recovered from an explicit source record omitted by the model. Review the source, including any unstructured specifications."],
    )


def explicit_records(references):
    items = []
    for ref, source in references.items():
        text = source.text
        if text is None or "row" in source.locator:
            continue
        previous_end = 0
        matches = list(_CODE.finditer(text))
        # Do not apply an end-of-record fallback to a code-first layout.
        # A prior standalone price before the first labelled code is required.
        code_terminated = bool(matches and text[:matches[0].start()].strip()
                               and _price(text[:matches[0].start()].strip().splitlines()[-1].strip()))
        for match in matches:
            sku = match.group(1)
            candidate = None
            if code_terminated and source.locator.get("start_page") == source.locator.get("end_page") and "start_page" in source.locator:
                candidate = _candidate(ref, text, previous_end, match, sku)
            items.append(ExplicitRecord(ref, sku, match.start(), match.end(), candidate))
            previous_end = match.end()
    return tuple(items)


def coverage_hints(references):
    records = explicit_records(references)
    distinct = {}
    for record in records:
        distinct.setdefault(_normalized(record.sku), {"source_ref": record.source_ref, "sku": record.sku})
    return list(distinct.values())[:MAX_HINTS], len(distinct)


def evaluate_with_coverage(request: CatalogRequest, proposal: CatalogProposal) -> CatalogDraft:
    records = explicit_records(request.references)
    markers = tuple(record.marker() for record in records)
    model_draft = evaluate_proposal(request, proposal, explicit_markers=markers)
    groups = {}
    for record in records:
        groups.setdefault(_normalized(record.sku), []).append(record)
    # A photo-only display title from a failed textual proposal is not a
    # second product if the proposal explicitly refers to a catalog code.
    # Preserve its original model report (including photo suggestions) but
    # free the slot for a source-grounded identity.
    drafts = []
    superseded = set()
    for item in model_draft.products:
        index = item.review_payload["proposal_index"]
        original = proposal.products[index]
        has_text_title = any(e.field_path == "title" for e in item.evidence)
        matches_explicit_code = bool(original.sku and _normalized(original.sku) in groups)
        matches_explicit_title = any(r.candidate and _normalized(r.candidate.title)==_normalized(item.product.title)
                                     for r in records)
        if not item.product.sku and not has_text_title and (matches_explicit_code or matches_explicit_title):
            superseded.add(index)
        else:
            drafts.append(item)
    model_skus = {_normalized(sku) for item in drafts
                  for sku in (item.product.sku, *(v.sku for v in item.product.variants)) if sku}
    # An accepted title with matching source evidence but no SKU may already
    # identify the record. Surface its missing code rather than duplicating it.
    def possibly_same(record):
        candidate = record.candidate
        if candidate is None:
            return False
        for item in drafts:
            if item.product.sku or _normalized(item.product.title) != _normalized(candidate.title):
                continue
            if any(e.field_path == "title" and e.source_id == request.references[record.source_ref].source_id
                   for e in item.evidence):
                return True
        return False

    coverage = []
    recovered_reports = []
    for code, group in groups.items():
        record = group[0]
        status = {"sku":record.sku, "source_ref":record.source_ref,
                  "locations":[{"source_ref":r.source_ref,"start":r.code_start,"end":r.code_end} for r in group]}
        if code in model_skus:
            status["status"] = "model_covered"
        elif len(group) != 1 or record.candidate is None or possibly_same(record):
            status.update(status="review_required", reason="ambiguous_or_unbounded_record")
        elif len(drafts) >= request.product_limit:
            status.update(status="outside_product_limit", reason="product_limit")
        else:
            # Same field validator and explicit identity guards apply to local
            # recovery. No price, attribute, or photo is guessed.
            recovered = evaluate_proposal(replace(request,product_limit=1),
                CatalogProposal(products=[record.candidate],more_products=False,notice=None),
                explicit_markers=markers)
            if not recovered.products or _normalized(recovered.products[0].product.sku or "") != code:
                status.update(status="review_required", reason="source_record_validation_failed")
            else:
                item = recovered.products[0]
                index = len(proposal.products) + len(recovered_reports)
                payload = {**item.review_payload, "version":COVERAGE_VALIDATOR_VERSION,
                           "proposal_index":index,"origin":"explicit_source_record",
                           "source_ref":record.source_ref}
                drafts.append(replace(item,review_payload=payload))
                recovered_reports.append({**payload,"draft_created":True})
                status.update(status="recovered_from_source",draft_index=index)
        coverage.append(status)

    # Keep the model's proposal indexing and archive unchanged. Report local
    # recoveries separately, with stable, disjoint draft indexes.
    unresolved = sum(r["status"] in ("review_required","outside_product_limit") for r in coverage)
    recovered_count = len(recovered_reports)
    notices = [model_draft.notice] if model_draft.notice else []
    if recovered_count:
        notices.append(f"{recovered_count} explicit source record(s) omitted by the model were recovered for review.")
    if unresolved:
        notices.append(f"{unresolved} explicit product code(s) need review or exceed the product limit.")
    original_reports=[{**r,"draft_created":False,"reason":"explicit_source_identity_requires_review"}
                      if r["proposal_index"] in superseded else r for r in model_draft.validation_report["products"]]
    report = {**model_draft.validation_report,"version":COVERAGE_VALIDATOR_VERSION,
              "products":original_reports,
              "model_more_products":proposal.more_products,
              "more_products":proposal.more_products or any(r["status"]=="outside_product_limit" for r in coverage),
              "coverage":{"explicit_product_code_count":len(groups),
                          "recovered_count":recovered_count,"unresolved_count":unresolved,
                          "records":coverage,"recovered_drafts":recovered_reports}}
    # Original model drafts retain their v1 review metadata; local additions
    # carry a v2 origin. Both remain unpublished, needs-review drafts.
    return CatalogDraft(tuple(drafts)," ".join(notices)[:500] or None,report)
