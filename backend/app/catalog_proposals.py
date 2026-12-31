"""Product-scoped structured proposals and deterministic review classification.

The model does not construct field paths. Only verified literal values in a
bounded, identity-linked record become canonical fields. Other suggestions
remain separate from publishable data. No network or provider calls here.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from .catalog_extraction import (
    Attribute, CandidateProduct, CatalogDraft, CatalogRequest, CatalogValidationError,
    ClosedModel, LinkedEvidence, ProductDraft, Variant, _normalized, MAX_PRODUCTS,
)

SCHEMA_VERSION = 2
VALIDATOR_VERSION = 1
MAX_SECTION_CHARS = 6000
MAX_SECTIONS = 6
MAX_PHOTOS = 10


class SourceSection(ClosedModel):
    start_ref: str
    end_ref: str
    start_anchor: str
    end_anchor: str


class PhotoMatch(ClosedModel):
    source_ref: str
    observation: str


class VariantProposal(Variant):
    source_sections: list[SourceSection]


class ProductProposal(ClosedModel):
    title: str
    sku: str | None
    category: str | None
    description: str | None
    price_amount: str | None
    currency: str | None
    attributes: list[Attribute]
    variants: list[VariantProposal]
    source_sections: list[SourceSection]
    photo_matches: list[PhotoMatch]
    review_notes: list[str]


class CatalogProposal(ClosedModel):
    products: list[ProductProposal]
    more_products: bool
    notice: str | None


@dataclass(frozen=True)
class Fragment:
    ref: str
    start: int
    end: int
    text: str


def _valid(value, limit):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and len(value) <= limit and "\x00" not in value


def _literal(value, text, *, sku=False):
    if not value:
        return False
    boundary = r"[\w.-]" if sku else r"\w"
    return re.search(rf"(?<!{boundary}){re.escape(_normalized(value))}(?!{boundary})", _normalized(text)) is not None


def _anchor_matches(anchor, text):
    # Preserve exact source characters and offsets. Only harmless whitespace
    # differences and case are accepted; no fuzzy guessing or invented quotes.
    if not _valid(anchor, 250):
        return []
    pattern = r"\s+".join(re.escape(part) for part in anchor.split())
    return list(re.finditer(pattern, text, re.IGNORECASE))


def _section(request, section):
    refs = list(request.references)
    if section.start_ref not in request.references or section.end_ref not in request.references:
        return (), "source_not_found"
    start = refs.index(section.start_ref)
    end = refs.index(section.end_ref)
    if not start <= end or end - start > 30:
        return (), "invalid_section_bounds"
    selected = refs[start:end+1]
    source = request.references[section.start_ref]
    if any(request.references[r].source_id != source.source_id or request.references[r].text is None for r in selected):
        return (), "invalid_section_bounds"
    first, last = request.references[selected[0]].text, request.references[selected[-1]].text
    starts = _anchor_matches(section.start_anchor, first)
    ends = _anchor_matches(section.end_anchor, last)
    if len(starts) != 1 or len(ends) != 1:
        return (), "ambiguous_section" if len(starts) > 1 or len(ends) > 1 else "anchor_not_found"
    # A parsed spreadsheet row is its own atomic record. Keep the complete
    # JSON cells after verifying the model's anchors inside that row.
    if len(selected)==1 and "row" in source.locator:
        return (Fragment(selected[0],0,len(first),first),),None
    fragments = []
    for i, ref in enumerate(selected):
        text = request.references[ref].text
        a = starts[0].start() if i == 0 else 0
        b = ends[0].end() if i == len(selected)-1 else len(text)
        if a >= b:
            return (), "invalid_section_bounds"
        fragments.append(Fragment(ref,a,b,text[a:b]))
    if sum(len(f.text) for f in fragments) > MAX_SECTION_CHARS:
        return (), "section_too_large"
    return tuple(fragments), None


def _identity(record, text):
    return (_valid(record.sku,100) and _literal(record.sku,text,sku=True)) or (
        _valid(record.title,250) and _literal(record.title,text))


def _scopes(request, record, others, *, within=None, explicit_markers=()):
    sections, issues = [], []
    if len(record.source_sections) > MAX_SECTIONS:
        issues.append("too_many_sections")
    for section in record.source_sections[:MAX_SECTIONS]:
        fragments, error = _section(request, section)
        if error:
            issues.append(error)
            continue
        combined = " ".join(f.text for f in fragments)
        if not _identity(record, combined):
            issues.append("product_identity_not_found")
            continue
        # Reject a section that contains another distinct proposed product's
        # full identity. Same titles with different SKUs rely on the SKU.
        if any((_valid(other.sku,100) and other.sku != record.sku and _literal(other.sku,combined,sku=True))
               or (_valid(other.title,250) and _normalized(other.title) != _normalized(record.title)
                   and _literal(other.title,combined)) for other in others):
            issues.append("section_contains_other_product")
            continue
        # In v2, independently discovered labelled codes also protect source
        # boundaries, even when the model omitted the neighboring products.
        marked={_normalized(sku) for ref,sku,start,end in explicit_markers
                if any(f.ref==ref and f.start<end and start<f.end for f in fragments)}
        known={_normalized(sku) for sku in (record.sku, *(v.sku for v in getattr(record,"variants",()))) if sku}
        other_codes=marked-known
        if (record.sku and other_codes) or (not record.sku and len(other_codes)>1):
            issues.append("section_contains_other_explicit_product_code")
            continue
        if within is not None and not all(any(f.ref==p.ref and p.start<=f.start and p.end>=f.end
                                             for p in within) for f in fragments):
            issues.append("variant_outside_product_section")
            continue
        sections.extend(fragments)
    # Ensure duplicate sections cannot multiply evidence or review data.
    return tuple(dict.fromkeys(sections)), list(dict.fromkeys(issues))


def _overlap(a,b):
    return a.ref==b.ref and max(a.start,b.start)<min(a.end,b.end)


def _windows(fragment):
    # Short genuine excerpts, never model paraphrases. Include neighboring
    # text so a number and a currency split across whitespace can be checked.
    text = fragment.text
    if len(text) <= 1000:
        yield text
    else:
        for i in range(0,len(text),800):
            yield text[i:i+1000]


def _find(fragments, predicate):
    for f in fragments:
        for excerpt in _windows(f):
            if predicate(excerpt):
                return f,excerpt
    return None


def _linked(request, path, found, evidence_type="source_text_match"):
    fragment, excerpt = found
    ref = request.references[fragment.ref]
    locator = dict(ref.locator)
    locator["section_start"] = fragment.start
    locator["section_end"] = fragment.end
    page = locator.get("start_page")
    if page != locator.get("end_page"):
        page = None
    return LinkedEvidence(path, ref.source_id, excerpt, locator, page, evidence_type)


_CURRENCY_ALIASES = {
    "TRY": ("TRY", "TL", "₺"), "USD": ("USD", "US$"), "EUR": ("EUR", "€"),
    "GBP": ("GBP",), "CAD": ("CAD","CA$"), "AUD": ("AUD","A$"),
}


def _currency(value):
    if not _valid(value,12):
        return None
    text=value.strip().upper()
    for code, aliases in _CURRENCY_ALIASES.items():
        if text in aliases:
            return code
    # Explicit recognized currencies only. Unknown identifiers are preserved
    # for review rather than treating a product code as a currency.
    other_codes={"JPY","CNY","CHF","SEK","NOK","DKK","PLN","AED","SAR","INR","BRL","MXN","KRW",
                 "ZAR","RUB","SGD","HKD","NZD","IDR","THB","MYR","PHP","VND","CZK","HUF","RON",
                 "ILS","EGP","QAR","KWD","BHD","OMR","JOD","PKR","BDT","ISK","UAH"}
    return text if text in other_codes else None


def _decimal(value):
    if not _valid(value,30):
        return None
    value=value.strip()
    if not re.fullmatch(r"[0-9]{1,15}(?:[.,][0-9]{1,4})?",value):
        return None
    if re.search(r"[.,][0-9]{3}$",value):
        # 1,500 or 1.500 might be a decimal or a grouping separator.
        return None
    try:
        return Decimal(value.replace(",","."))
    except InvalidOperation:
        return None


def _price_match(amount, currency, excerpt):
    aliases=_CURRENCY_ALIASES.get(currency,(currency,))
    c=r"(?<![A-Za-z])(?:"+ "|".join(re.escape(a) for a in aliases)+r")(?![A-Za-z])"
    n=r"(?<![\d.,])\d+(?:[.,]\d+)?(?![\d.,])"
    # Allow whitespace and column delimiters, not other intervening numbers or
    # words. A price and currency must form one explicit pair.
    sep=r"[\s|\x22\x27;:]*"
    for match in re.finditer(rf"({n}){sep}({c})|({c}){sep}({n})",excerpt,re.IGNORECASE):
        number=match.group(1) or match.group(4)
        if _decimal(number)==amount:
            return True
    # A spreadsheet row is serialized as JSON. Adjacent amount and currency
    # cells can be an explicit pair without guessing from disjoint columns.
    try:
        import json
        row=json.loads(excerpt)
    except (ValueError,TypeError):
        return False
    if isinstance(row,list):
        for a,b in zip(row,row[1:]):
            if any(_decimal(str(x))==amount and _currency(str(y))==currency for x,y in ((a,b),(b,a))):
                return True
    return False


def _explicit_prices(fragments, proposed_currency):
    pairs=set()
    currencies=set(_CURRENCY_ALIASES)|{proposed_currency}
    for fragment in fragments:
        for excerpt in _windows(fragment):
            amounts={_decimal(n) for n in re.findall(r"(?<![\d.,])\d+(?:[.,]\d+)?(?![\d.,])",excerpt)}
            for amount in amounts-{None}:
                for currency in currencies:
                    if currency and _price_match(amount,currency,excerpt):
                        pairs.add((amount,currency))
    return pairs


_MEASURE=re.compile(r"(?<![\w.,])([0-9]+(?:[.,][0-9]+)?)\s*(mAh|kWh|GHz|MHz|kHz|Wh|kg|mg|mm|cm|km|mL|ml|GB|TB|MB|W|V|A|g|m|L|h)(?![\w])")
def _measurement(value):
    if not isinstance(value,str):
        return None
    match=_MEASURE.fullmatch(value.strip())
    if not match:
        return None
    number=_decimal(match.group(1))
    return (number,match.group(2)) if number is not None else None


def _attribute_match(value,text):
    if _literal(value,text):
        return True
    measure=_measurement(value)
    if measure is None:
        return False
    return any((_decimal(m.group(1)),m.group(2))==measure for m in _MEASURE.finditer(text))


def _normalized_attribute(value):
    measure=_measurement(value)
    return f"{format(measure[0],'f')} {measure[1]}" if measure else value.strip()


def _photos(request, record, counts):
    matches=[]
    seen=set()
    for item in record.photo_matches[:MAX_PHOTOS]:
        ref=request.references.get(item.source_ref)
        if ref is None or ref.text is not None or ref.locator.get("kind")!="photo" or not _valid(item.observation,500):
            matches.append({"source_ref":item.source_ref[:100],"status":"review_required","reason":"invalid_photo_reference"})
            continue
        if ref.source_id in seen:
            continue
        seen.add(ref.source_id)
        matches.append({"source_ref":item.source_ref,"source_id":str(ref.source_id),"observation":item.observation,
                        "status":"review_required","reason":"ambiguous_photo_match" if counts[item.source_ref]>1 else "visual_match_proposed"})
    return matches


def _process_fields(request, record, fragments, fields, evidence, *, prefix="", canonical_prefix=""):
    def note(path,value,status,reason=None,**extra):
        fields[prefix+path]={"value":value,"status":status,**({"reason":reason} if reason else {}),**extra}

    def scalar(name,limit,*,sku=False):
        value=getattr(record,name)
        if value is None:
            note(name,None,"unknown")
            return None
        if not _valid(value,limit):
            note(name,value,"review_required","invalid_format")
            return None
        found=_find(fragments,lambda text:_literal(value,text,sku=sku))
        if not found:
            note(name,value,"review_required","value_not_found")
            return None
        canonical=value.strip()
        note(name,value,"source_matched",canonical_path=canonical_prefix+name,normalized_value=canonical)
        evidence.append(_linked(request,canonical_prefix+name,found))
        return canonical

    title=scalar("title",160 if prefix else 250)
    sku=scalar("sku",100,sku=True)
    category=scalar("category",120) if not prefix else None
    description=scalar("description",2000) if not prefix else None
    amount,currency=_decimal(record.price_amount),_currency(record.currency)
    price=code=None
    if record.price_amount is None and record.currency is None:
        note("price_amount",None,"unknown")
        note("currency",None,"unknown")
    else:
        found=_find(fragments,lambda text:_price_match(amount,currency,text)) if amount is not None and currency else None
        ambiguous=bool(found and len(_explicit_prices(fragments,currency))>1)
        if found and not ambiguous:
            price,code=format(amount,"f"),currency
            for name,value,normalized in (("price_amount",record.price_amount,price),("currency",record.currency,code)):
                note(name,value,"source_matched",canonical_path=canonical_prefix+name,normalized_value=normalized)
                evidence.append(_linked(request,canonical_prefix+name,found))
        else:
            reason="invalid_format" if amount is None or currency is None else "ambiguous_value" if ambiguous else "price_pair_not_found"
            note("price_amount",record.price_amount,"review_required",reason)
            note("currency",record.currency,"review_required",reason)
    attrs=[]
    names=set()
    for i,attr in enumerate(record.attributes):
        path=f"attributes.{i}.value"
        if i>=20 or not _valid(attr.name,100) or not _valid(attr.value,400) or _normalized(attr.name) in names:
            note(path,attr.value,"review_required","invalid_format",name=attr.name)
            continue
        found=_find(fragments,lambda text:_attribute_match(attr.value,text))
        if not found:
            note(path,attr.value,"review_required","value_not_found",name=attr.name)
            continue
        normalized=_normalized_attribute(attr.value)
        canonical_path=f"{canonical_prefix}attributes.{len(attrs)}.value"
        note(path,attr.value,"source_matched",canonical_path=canonical_path,normalized_value=normalized,name=attr.name)
        evidence.append(_linked(request,canonical_path,found))
        attrs.append(Attribute(name=attr.name,value=normalized))
        names.add(_normalized(attr.name))
    return dict(title=title,sku=sku,category=category,description=description,price_amount=price,currency=code,attributes=attrs)


def evaluate_proposal(request: CatalogRequest, proposal: CatalogProposal, *, explicit_markers=()) -> CatalogDraft:
    """Return safe drafts AND diagnostics, including candidates that cannot be saved."""
    # Model output is already bounded by the completion token limit; don't
    # process beyond the product quota and hard global limit.
    candidates=proposal.products[:MAX_PRODUCTS]
    scopes=[]
    for i,record in enumerate(candidates):
        fragments,issues=_scopes(request,record,[p for j,p in enumerate(candidates) if i!=j],explicit_markers=explicit_markers)
        scopes.append((fragments,issues))
    overlaps=set()
    for i,(a,_) in enumerate(scopes):
        for j,(b,_) in enumerate(scopes[:i]):
            if any(_overlap(x,y) for x in a for y in b):
                overlaps.update((i,j))
    counts={}
    for record in candidates:
        for ref in {p.source_ref for p in record.photo_matches}:
            counts[ref]=counts.get(ref,0)+1
    drafts=[]; reports=[]
    # Prefer valid text records before photo-only candidates at the quota.
    order=sorted(range(len(candidates)),key=lambda i:not bool(scopes[i][0]) or i in overlaps)
    for i in order:
        record=candidates[i]
        fragments,issues=scopes[i]
        if i in overlaps:
            fragments=()
            issues=issues+["overlapping_product_sections"]
        fields={}; evidence=[]
        matches=_photos(request,record,counts)
        values=_process_fields(request,record,fragments,fields,evidence)
        title=values["title"]
        if title is None and _valid(record.title,250) and (fragments or any(m.get("source_id") and m["reason"]=="visual_match_proposed" for m in matches)):
            # A required display title can remain a proposal, not a confirmed
            # identity. No unsupported SKU, price or attributes are promoted.
            title=record.title.strip()
            fields["title"]["reason"]="title_requires_review"
        variants=[]
        variant_scopes=[]
        for vi,v in enumerate(record.variants[:12]):
            vf,vissues=_scopes(request,v,[other for j,other in enumerate(record.variants[:12]) if j!=vi],within=fragments,explicit_markers=explicit_markers)
            variant_scopes.append((vf,vissues))
        variant_overlap=set()
        for vi,(a,_) in enumerate(variant_scopes):
            for vj,(b,_) in enumerate(variant_scopes[:vi]):
                if any(_overlap(x,y) for x in a for y in b):
                    variant_overlap.update((vi,vj))
        for vi,v in enumerate(record.variants):
            vf,vissues=variant_scopes[vi] if vi<12 else ((),["variant_limit"])
            if vi in variant_overlap:
                vf=()
                vissues=vissues+["overlapping_variant_sections"]
            temp_evidence=[]
            vv=_process_fields(request,v,vf,fields,temp_evidence,prefix=f"variants.{vi}.",canonical_prefix=f"variants.{len(variants)}.")
            if vf and vv["title"]:
                variants.append(Variant(title=vv["title"],sku=vv["sku"],price_amount=vv["price_amount"],
                                        currency=vv["currency"],attributes=vv["attributes"]))
                evidence.extend(temp_evidence)
            else:
                # Nothing from an unsaved variant can claim a canonical path.
                for key,status in fields.items():
                    if key.startswith(f"variants.{vi}.") and status["status"]=="source_matched":
                        status.pop("canonical_path",None)
                        status.pop("normalized_value",None)
                        status.update(status="review_required",reason="variant_identity_requires_review")
            issues.extend(vissues)
        payload={"version":VALIDATOR_VERSION,"proposal_index":i,"fields":fields,
                 "section_issues":list(dict.fromkeys(issues)),"photo_suggestions":matches}
        accepted=title is not None and len(drafts)<request.product_limit
        reports.append({**payload,"draft_created":accepted,
                        **({"reason":"product_limit" if title else "product_identity_not_found"} if not accepted else {})})
        if not accepted:
            continue
        notes=[n for n in record.review_notes[:20] if _valid(n,500)]
        candidate=CandidateProduct(**{**values,"title":title},variants=variants,evidence=[],review_notes=notes)
        drafts.append(ProductDraft(candidate,tuple(evidence),review_payload=payload))
    limited=proposal.more_products or len(proposal.products)>request.product_limit
    notices=[]
    if limited:
        notices.append("Product limit reached; additional products may be omitted.")
    if any(not r["draft_created"] or r["section_issues"] or any(f["status"]=="review_required" for f in r["fields"].values()) for r in reports):
        notices.append("Some proposed information requires review.")
    if _valid(proposal.notice,250):
        notices.append(proposal.notice)
    report={"version":VALIDATOR_VERSION,"schema_version":SCHEMA_VERSION,"products":reports,
            "product_limit":request.product_limit,"omitted_proposal_count":max(0,len(proposal.products)-len(candidates)),
            "more_products":proposal.more_products}
    return CatalogDraft(tuple(drafts),(" ".join(notices)[:500] or None),report)
