"""Deterministic editing of ordered photos and optional product variants."""

from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import Decimal
import re
from uuid import UUID, uuid4

from .product_review import ReviewError, MAX_ATTRIBUTES, _editor, _text, pending, price_pair

MAX_PHOTOS = 10
MAX_VARIANTS = 12


def photo_selection(source_ids):
    if (not isinstance(source_ids, (tuple, list)) or len(source_ids) > MAX_PHOTOS
            or any(not isinstance(s, UUID) for s in source_ids)
            or len(set(source_ids)) != len(source_ids)):
        raise ReviewError("Choose up to ten distinct photos.")
    return tuple(source_ids)


def review_photos(product, source_ids, dismiss=()):
    """Selecting a suggested source explicitly confirms the actual photo."""
    if product.state == "archived":
        raise ReviewError("Archived products cannot be edited.")
    selected = {str(s) for s in photo_selection(source_ids)}
    tasks = {k: v for k, v in pending(product).items() if v["kind"] == "photo"}
    if (not isinstance(dismiss, (list, tuple)) or any(not isinstance(k, str) or k not in tasks for k in dismiss)
            or len(set(dismiss)) != len(dismiss)):
        raise ReviewError("Invalid photo review decision.")
    if any(tasks[k].get("source_id") in selected for k in dismiss):
        raise ReviewError("Remove a suggested photo before dismissing it.")
    choices = {k: "confirm" for k, v in tasks.items() if v.get("source_id") in selected}
    choices.update({k: "dismiss" for k in dismiss})
    if not choices:
        return product
    payload = deepcopy(product.payload)
    editor = deepcopy(_editor(payload))
    editor["version"] = 1
    editor.setdefault("decisions", {}).update(choices)
    payload["editor"] = editor
    return replace(product, payload=payload, state="needs_review")


@dataclass(frozen=True)
class ReviewVariant:
    id: UUID
    title: str
    sku: str | None
    price_amount: Decimal | None
    currency: str | None
    attributes: dict


def variant_view(v, links):
    return {"id": str(v.id), "title": v.title, "sku": v.sku,
            "price_amount": format(v.price_amount, "f") if v.price_amount is not None else None,
            "currency": v.currency, "attributes": v.attributes,
            "proposal_index": next((int(k) for k, val in links.items() if val == str(v.id)), None)}


def variant_links(product, evidence):
    """Recover original proposal-to-UUID mappings from durable title evidence.

    Original proposal indexes can differ from the compact persisted indexes.
    Never infer the mapping from displayed order, title or SKU.
    """
    links = dict(_editor(product.payload).get("variant_links", {}))
    by_path = {}
    for path, locator in evidence:
        if re.fullmatch(r"variants\.\d+\.title", path) and locator.get("variant_id"):
            value = str(UUID(locator["variant_id"]))
            if path in by_path and by_path[path] != value:
                raise ReviewError("The variant source links are inconsistent.")
            by_path[path] = value
    for path, field in product.payload.get("fields", {}).items():
        match = re.fullmatch(r"variants\.(\d+)\.title", path)
        if match and field.get("canonical_path") in by_path:
            idx = match[1]
            value = by_path[field["canonical_path"]]
            if idx in links and links[idx] != value:
                raise ReviewError("The variant source links are inconsistent.")
            links[idx] = value
    if len(set(links.values())) != len(links):
        raise ReviewError("The variant source links are inconsistent.")
    return links


def _attributes(data):
    if not isinstance(data, dict) or len(data) > MAX_ATTRIBUTES:
        raise ReviewError("Too many variant attributes.")
    clean = {}
    names = set()
    for name, value in data.items():
        name = _text(name, 100, required=True)
        value = _text(value, 400, required=True)
        if name.casefold() in names:
            raise ReviewError("Attribute names must be unique.")
        names.add(name.casefold())
        clean[name] = value
    return clean


def edit_variants(product, current, links, variants, review_proposals=None):
    """Replace the active variant set, preserving stable identifiers.

    Explicitly reviewed proposal groups can be confirmed using the supplied
    canonical values, or dismissed by omitting the entire variant. Unknown
    optional values do not need filling. Unreviewed groups remain pending.
    """
    if product.state == "archived":
        raise ReviewError("Archived products cannot be edited.")
    if not isinstance(variants, (list, tuple)) or len(variants) > MAX_VARIANTS:
        raise ReviewError("Choose up to twelve variants.")
    review_proposals = {} if review_proposals is None else review_proposals
    if not isinstance(review_proposals, dict):
        raise ReviewError("Invalid variant review decisions.")
    groups = {}
    for key, task in pending(product).items():
        match = re.fullmatch(r"variants\.(\d+)\.(.+)", task.get("path", ""))
        if match:
            groups.setdefault(int(match[1]), {})[key] = (match[2], task)
    if any(type(k) is not int or k not in groups or v not in ("confirm", "dismiss")
           for k, v in review_proposals.items()):
        raise ReviewError("Invalid variant review decisions.")
    links = dict(links)
    current = {v.id: v for v in current}
    desired = {}
    for record in variants:
        if (not isinstance(record, dict) or not {"title"} <= record.keys()
                or set(record) - {"id", "title", "sku", "price_amount", "currency", "attributes", "proposal_index"}):
            raise ReviewError("Invalid variant.")
        vid = record.get("id")
        index = record.get("proposal_index")
        if vid is not None:
            if not isinstance(vid, UUID) or vid not in current or vid in desired:
                raise ReviewError("Variant not found.")
            if index is not None and (type(index) is not int or links.get(str(index)) != str(vid)):
                raise ReviewError("Invalid variant source link.")
        else:
            vid = uuid4()
            if index is not None:
                if (type(index) is not int or index not in groups or str(index) in links
                        or review_proposals.get(index) != "confirm"):
                    raise ReviewError("Invalid variant source link.")
                links[str(index)] = str(vid)
        title = _text(record["title"], 160, required=True)
        sku = _text(record.get("sku"), 100)
        amount, currency = price_pair(record.get("price_amount"), record.get("currency"))
        desired[vid] = ReviewVariant(vid, title, sku, amount, currency, _attributes(record.get("attributes", {})))

    payload = deepcopy(product.payload)
    editor = deepcopy(_editor(payload))
    editor["version"] = 1
    decisions = editor.setdefault("decisions", {})
    # Removing an existing variant is an explicit dismissal of that group.
    for index, tasks in groups.items():
        linked = links.get(str(index))
        vid = UUID(linked) if linked else None
        action = review_proposals.get(index)
        if vid in current and vid not in desired:
            if action == "confirm":
                raise ReviewError("A removed variant cannot be confirmed.")
            action = "dismiss"
        if action is None:
            continue
        if action == "dismiss" and vid in desired:
            raise ReviewError("Remove the variant before dismissing it.")
        if action == "confirm" and vid not in desired:
            raise ReviewError("Add the variant before confirming it.")
        for key, (path, task) in tasks.items():
            if action == "dismiss":
                decisions[key] = "dismiss"
                continue
            variant = desired[vid]
            if path in ("title", "sku", "price_amount", "currency"):
                value = getattr(variant, path)
            elif re.fullmatch(r"attributes\.\d+\.value", path):
                value = variant.attributes.get(task.get("name"))
            else:
                raise ReviewError("Unsupported variant proposal field.")
            decisions[key] = "confirm" if value is not None else "dismiss"
    changed = current != desired or decisions != _editor(product.payload).get("decisions", {})
    if not changed:
        return product, desired, links
    editor["variant_links"] = links
    payload["editor"] = editor
    return replace(product, payload=payload, state="needs_review"), desired, links
