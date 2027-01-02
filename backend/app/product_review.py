"""User-driven catalog review. No model, document or storage calls."""

from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import Decimal
import re
from uuid import UUID

from .catalog_proposals import _currency
from .sql_data import SqlDataError


class ReviewError(SqlDataError):
    """Safe, actionable review error."""


SCALARS = {"title": 250, "sku": 100, "category": 120, "description": 2000}
MAX_ATTRIBUTES = 20
MAX_BULK = 100


def _text(value, maximum, *, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise ReviewError("Invalid product text.")
    value = value.strip()
    if not value and required:
        raise ReviewError("A product name is required.")
    return value or None


def price_pair(amount, currency):
    """The editor uses ungrouped decimal notation, independent of display locale."""
    if amount is None and currency is None:
        return None, None
    if isinstance(amount, Decimal):
        amount = format(amount, "f")
    if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,4})?", amount):
        raise ReviewError("Enter a non-negative price with up to four decimal places.")
    if not isinstance(currency, str) or len(currency) != 3 or _currency(currency) != currency.upper():
        raise ReviewError("Choose a currency for the price.")
    return Decimal(amount), currency.upper()


@dataclass(frozen=True)
class ReviewProduct:
    id: UUID
    revision: bytes
    state: str
    title: str
    sku: str | None
    category: str | None
    description: str | None
    price_amount: Decimal | None
    currency: str | None
    attributes: dict
    payload: dict


def _editor(payload):
    editor = payload.get("editor", {})
    if not isinstance(editor, dict) or editor.get("version", 1) != 1:
        raise ReviewError("This product uses an unsupported review version.")
    return editor


def pending(product):
    """Stable proposal IDs; unknown optional values never create review work."""
    payload = product.payload
    editor = _editor(payload)
    tasks = {}
    if payload.get("version") not in (1, 2):
        tasks["legacy"] = {"kind": "legacy"}
    for path, item in payload.get("fields", {}).items():
        if item["status"] == "review_required":
            tasks[f"field:{path}"] = {"kind": "field", "path": path, **item}
    for i, item in enumerate(payload.get("photo_suggestions", [])):
        if item["status"] == "review_required":
            tasks[f"photo:{i}"] = {"kind": "photo", **item}
    if payload.get("section_issues"):
        tasks["sections"] = {"kind": "sections", "issues": payload["section_issues"]}
    return {key: task for key, task in tasks.items() if key not in editor.get("decisions", {})}


def ready(product):
    if product.state == "archived":
        return False
    try:
        _text(product.title, 250, required=True)
        price_pair(product.price_amount, product.currency)
        return not pending(product)
    except ReviewError:
        return False


def _field_value(product, task):
    path = task["path"]
    if path in SCALARS or path in ("price_amount", "currency"):
        return getattr(product, path)
    if re.fullmatch(r"attributes\.\d+\.value", path):
        return product.attributes.get(task.get("name"))
    raise ReviewError("Review variant information in the variant editor.")


def edit_product(product, *, fields=None, attributes=None, decisions=None):
    """Apply an explicit edit and resolve selected proposals atomically.

    The source proposal remains unchanged. A decision refers to the exact
    original proposal, never a mutable attribute-list index. The value used in
    the catalog lives in canonical data, not in the original proposal.
    Photos can be dismissed here, but accepting them needs verified media.
    """
    if product.state == "archived":
        raise ReviewError("Archived products cannot be edited.")
    fields = fields if fields is not None else {}
    decisions = decisions if decisions is not None else {}
    if not isinstance(fields, dict) or set(fields) - (set(SCALARS) | {"price_amount", "currency"}):
        raise ReviewError("Unknown product field.")
    if not isinstance(decisions, dict) or len(decisions) > 200:
        raise ReviewError("Invalid review decisions.")
    changes = {key: _text(value, SCALARS[key], required=key == "title")
               for key, value in fields.items() if key in SCALARS}
    if "price_amount" in fields or "currency" in fields:
        # Both values must be supplied together to avoid an accidental mixed price.
        if not {"price_amount", "currency"} <= fields.keys():
            raise ReviewError("Update the price and currency together.")
        changes["price_amount"], changes["currency"] = price_pair(fields["price_amount"], fields["currency"])
    if attributes is not None:
        if not isinstance(attributes, dict) or len(attributes) > MAX_ATTRIBUTES:
            raise ReviewError("Too many product attributes.")
        clean = {}
        seen = set()
        for name, value in attributes.items():
            name = _text(name, 100, required=True)
            value = _text(value, 400, required=True)
            folded = name.casefold()
            if folded in seen:
                raise ReviewError("Attribute names must be unique.")
            seen.add(folded)
            clean[name] = value
        changes["attributes"] = clean
    updated = replace(product, **changes)
    tasks = pending(product)
    payload = deepcopy(product.payload)
    editor = deepcopy(_editor(payload))
    editor["version"] = 1
    resolved = editor.setdefault("decisions", {})
    for key, action in decisions.items():
        if key not in tasks or action not in ("confirm", "dismiss"):
            raise ReviewError("This review item is no longer pending.")
        task = tasks[key]
        if task["kind"] == "field":
            path = task["path"]
            if path.startswith("variants."):
                raise ReviewError("Review variant information in the variant editor.")
            value = _field_value(updated, task)
            if action == "confirm" and value is None:
                raise ReviewError("Enter a value before confirming it.")
            if action == "dismiss" and value is not None:
                raise ReviewError("Clear the proposed value before dismissing it.")
        elif task["kind"] == "photo" and action != "dismiss":
            raise ReviewError("Choose the actual photo before confirming it.")
        elif task["kind"] in ("legacy", "sections") and action != "confirm":
            raise ReviewError("Review the source before confirming this item.")
        resolved[key] = action
    actual_changes = {k for k in changes if getattr(updated, k) != getattr(product, k)}
    # Price provenance is a pair; neither half stays source-matched if edited.
    if actual_changes & {"price_amount", "currency"}:
        actual_changes.update(("price_amount", "currency"))
    changed_attributes = {k for k in product.attributes.keys() | updated.attributes.keys()
                          if product.attributes.get(k) != updated.attributes.get(k)}
    manual = set(editor.get("manual_fields", []))
    manual.update(actual_changes - {"attributes"})
    manual_attributes = set(editor.get("manual_attributes", []))
    manual_attributes.update(changed_attributes)
    for key, action in decisions.items():
        task = tasks[key]
        if action == "confirm" and task["kind"] == "field":
            path = task["path"]
            if path.startswith("attributes."):
                manual_attributes.add(task["name"])
            else:
                manual.add(path)
    if manual & {"price_amount", "currency"}:
        manual.update(("price_amount", "currency"))
    editor["manual_fields"] = sorted(manual)
    editor["manual_attributes"] = sorted(manual_attributes)
    if not actual_changes and not decisions:
        return product
    payload["editor"] = editor
    # Approval is separate from editing, and any edit invalidates approval.
    return replace(updated, payload=payload, state="needs_review")


def editor_view(product):
    """Private editor response (not a public showroom representation)."""
    editor = _editor(product.payload)
    manual = set(editor.get("manual_fields", []))
    manual_attributes = set(editor.get("manual_attributes", []))
    statuses = {}
    for path, field in product.payload.get("fields", {}).items():
        if path in SCALARS or path in ("price_amount", "currency"):
            statuses[path] = "manual" if path in manual else field["status"]
        elif re.fullmatch(r"attributes\.\d+\.value", path) and field.get("name") in product.attributes:
            name = field["name"]
            statuses[f"attribute:{name}"] = "manual" if name in manual_attributes else field["status"]
    for name in manual:
        statuses[name] = "manual"
    for name in manual_attributes & product.attributes.keys():
        statuses[f"attribute:{name}"] = "manual"
    # An omitted optional suggestion is now empty, not an outstanding warning.
    for key, decision in editor.get("decisions", {}).items():
        if decision == "dismiss" and key.startswith("field:"):
            path = key[6:]
            if path in SCALARS or path in ("price_amount", "currency"):
                statuses[path] = "unknown"
    return {
        "id": str(product.id), "revision": product.revision.hex(), "state": product.state,
        "title": product.title, "sku": product.sku, "category": product.category,
        "description": product.description,
        "price_amount": format(product.price_amount, "f") if product.price_amount is not None else None,
        "currency": product.currency, "attributes": product.attributes,
        "pending": pending(product), "field_statuses": statuses, "can_approve": ready(product),
    }
