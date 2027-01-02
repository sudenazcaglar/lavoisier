"""Workspace-scoped showroom drafts, immutable releases and bounded sharing."""
from copy import deepcopy
import json
from datetime import datetime, timedelta, timezone
import re
import secrets

from .access import normalize_email
from uuid import UUID, uuid4

from .product_review import ReviewError, ready, _text
from .review_data import SqlReviewStore, _ids, _revision, _json

MAX_SHOWROOMS = 10
MAX_SHOWROOM_PRODUCTS = 100


def room_settings(title, description):
    title = _text(title, 200)
    if not title:
        raise ReviewError("Enter a showroom name.")
    return title, {"description": _text(description, 2000)}


def selection_ids(ids):
    if (not isinstance(ids, (list, tuple)) or len(ids) > MAX_SHOWROOM_PRODUCTS
            or any(not isinstance(pid, UUID) for pid in ids) or len(set(ids)) != len(ids)):
        raise ReviewError("Choose up to 100 distinct products.")
    return tuple(ids)


def require_approved(product):
    if product is None or product.state != "ready" or not ready(product):
        raise ReviewError("A selected product needs approval. Return to your catalog first.")


def price(value):
    return format(value, "f") if value is not None else None


def snapshot_product(product, variants, media):
    """Explicit public-field allowlist. Omit evidence, review payload and source metadata.

    The private snapshot stores only sanitized media keys and its immutable
    product values. The browser receives the media URLs, never those keys.
    """
    require_approved(product)
    return {
        "title": product.title, "sku": product.sku, "category": product.category,
        "description": product.description, "price_amount": price(product.price_amount),
        "currency": product.currency, "attributes": deepcopy(product.attributes),
        "variants": [{"title": v.title, "sku": v.sku, "price_amount": price(v.price_amount),
                      "currency": v.currency, "attributes": deepcopy(v.attributes)} for v in variants],
        "photos": [{"blob_key": m[2]} for m in media],
    }


def visible_item(item, photo_urls):
    """Return an explicit visitor view even when stored JSON gains private fields."""
    fields = ("title", "sku", "category", "description", "price_amount", "currency", "attributes")
    return {
        **{key: item.get(key) for key in fields},
        "variants": [{key: v.get(key) for key in ("title", "sku", "price_amount", "currency", "attributes")}
                     for v in item.get("variants", [])],
        "photos": list(photo_urls),
    }


def preview_revision(expected, actual):
    if expected != actual:
        raise ReviewError("The showroom or selected products changed. Open a fresh preview before saving a release.")


class SqlShowroomStore:
    def __init__(self, database, *, storage=None):
        self._db = database
        self._storage = storage

    @staticmethod
    def _room(cursor, workspace, room, *, lock=False):
        hint = "WITH (UPDLOCK,HOLDLOCK)" if lock else ""
        cursor.execute(f"""
            SELECT id,title,settings_json,current_release_id,revision
            FROM app.showrooms {hint} WHERE workspace_id=? AND id=?;
            """, str(workspace), str(room))
        row = cursor.fetchone()
        if row is None:
            raise ReviewError("Showroom not found.")
        settings = json.loads(row[2])
        return {"id": str(row[0]), "title": row[1], "description": settings.get("description"),
                "sharing": settings.get("sharing"),
                "release_id": str(row[3]) if row[3] else None, "revision": bytes(row[4]).hex()}

    @staticmethod
    def _members(cursor, workspace, room):
        cursor.execute("""
            SELECT product_id FROM app.showroom_products WHERE workspace_id=? AND showroom_id=?
            ORDER BY sort_order,product_id;
            """, str(workspace), str(room))
        return tuple(UUID(str(row[0])) for row in cursor.fetchall())

    @staticmethod
    def _products(cursor, workspace, ids):
        # Acquire parent locks in the same stable order as bulk approval.
        return {pid: SqlReviewStore._load(cursor, workspace, pid, lock=True) for pid in sorted(ids, key=str)}

    @staticmethod
    def _member_view(ids, products):
        return [{"id": str(pid), "title": products[pid].title if products[pid] else "Unavailable product",
                 "sku": products[pid].sku if products[pid] else None,
                 "approved": bool(products[pid] and products[pid].state == "ready" and ready(products[pid]))}
                for pid in ids]

    def list_rooms(self, workspace):
        _ids(workspace)
        with self._db.session() as cursor:
            cursor.execute("""
                SELECT s.id,s.title,s.current_release_id,
                  (SELECT COUNT(*) FROM app.showroom_products p
                   WHERE p.workspace_id=s.workspace_id AND p.showroom_id=s.id)
                FROM app.showrooms s WHERE s.workspace_id=? ORDER BY s.created_at,s.id;
                """, str(workspace))
            return [{"id": str(r[0]), "title": r[1], "release_id": str(r[2]) if r[2] else None,
                     "product_count": int(r[3])} for r in cursor.fetchall()]

    def create_room(self, workspace, title, description=None):
        _ids(workspace)
        title, settings = room_settings(title, description)
        room = uuid4()
        with self._db.session(transactional=True) as cursor:
            # Serialize creation per workspace; the cap remains effective with concurrent requests.
            cursor.execute("SELECT id FROM app.workspaces WITH (UPDLOCK,HOLDLOCK) WHERE id=?;", str(workspace))
            if cursor.fetchone() is None:
                raise ReviewError("Workspace not found.")
            cursor.execute("SELECT COUNT(*) FROM app.showrooms WHERE workspace_id=?;", str(workspace))
            if cursor.fetchone()[0] >= MAX_SHOWROOMS:
                raise ReviewError("This workspace can have up to 10 showrooms.")
            cursor.execute("""
                INSERT INTO app.showrooms(workspace_id,id,slug,title,settings_json)
                OUTPUT inserted.revision VALUES (?,?,?,?,?);
                """, str(workspace), str(room), room.hex, title, _json(settings))
            revision = bytes(cursor.fetchone()[0]).hex()
        return {"id": str(room), "title": title, **settings, "revision": revision, "release_id": None, "products": []}

    def get_room(self, workspace, room):
        _ids(workspace, room)
        with self._db.session(transactional=True) as cursor:
            result = self._room(cursor, workspace, room, lock=True)
            ids = self._members(cursor, workspace, room)
            result["products"] = self._member_view(ids, self._products(cursor, workspace, ids))
        return result

    def save_room(self, workspace, room, revision, title, description, product_ids):
        _ids(workspace, room)
        _revision(revision)
        title, settings = room_settings(title, description)
        ids = selection_ids(product_ids)
        with self._db.session(transactional=True) as cursor:
            current = self._room(cursor, workspace, room, lock=True)
            preview_revision(revision.hex(), current["revision"])
            if current.get("sharing"):
                settings["sharing"] = current["sharing"]
            products = self._products(cursor, workspace, ids)
            for product in products.values():
                require_approved(product)
            cursor.execute("""
                UPDATE app.showrooms SET title=?,settings_json=?,updated_at=SYSUTCDATETIME()
                OUTPUT inserted.revision WHERE workspace_id=? AND id=? AND revision=?;
                """, title, _json(settings), str(workspace), str(room), revision)
            row = cursor.fetchone()
            if row is None:
                raise ReviewError("The showroom changed. Reload before saving.")
            cursor.execute("DELETE FROM app.showroom_products WHERE workspace_id=? AND showroom_id=?;",
                           str(workspace), str(room))
            for index, pid in enumerate(ids):
                cursor.execute("""
                    INSERT INTO app.showroom_products(workspace_id,showroom_id,product_id,sort_order)
                    VALUES (?,?,?,?);
                    """, str(workspace), str(room), str(pid), index)
            return {**current, "title": title, **settings, "revision": bytes(row[0]).hex(),
                    "products": self._member_view(ids, products)}

    def _snapshot(self, cursor, workspace, room):
        current = self._room(cursor, workspace, room, lock=True)
        ids = selection_ids(self._members(cursor, workspace, room))
        if not ids:
            raise ReviewError("Add at least one approved product to the showroom.")
        products = self._products(cursor, workspace, ids)
        records, revisions = [], {}
        for pid in ids:
            product = products[pid]
            require_approved(product)
            revisions[str(pid)] = product.revision.hex()
            variants = SqlReviewStore._variants(cursor, str(workspace), str(pid))
            media = SqlReviewStore._media(cursor, str(workspace), str(pid))
            records.append((pid, snapshot_product(product, variants, media)))
        return current, revisions, records

    def preview(self, workspace, room):
        _ids(workspace, room)
        with self._db.session(transactional=True) as cursor:
            current, revisions, records = self._snapshot(cursor, workspace, room)
        return {"title": current["title"], "description": current["description"],
                "revision": current["revision"], "product_revisions": revisions,
                "products": [{"id": str(pid), **visible_item(item, [f"/api/showrooms/{room}/preview/items/{pid}/photos/{i}"
                                                for i in range(len(item["photos"]))])}
                             for pid, item in records]}

    def preview_photo(self, workspace, room, product_id, index):
        _ids(workspace, room)
        _ids(workspace, product_id)
        if type(index) is not int or not 0 <= index < 10:
            raise ReviewError("Photo not found.")
        with self._db.session(transactional=True) as cursor:
            self._room(cursor, workspace, room, lock=True)
            if product_id not in self._members(cursor, workspace, room):
                raise ReviewError("Photo not found.")
            require_approved(SqlReviewStore._load(cursor, workspace, product_id, lock=True))
            media = SqlReviewStore._media(cursor, str(workspace), str(product_id))
            if index >= len(media):
                raise ReviewError("Photo not found.")
            key = media[index][2]
        if self._storage is None:
            raise ReviewError("Photo storage is unavailable.")
        return self._storage.get_catalog_photo(workspace, key)

    def release(self, workspace, room, revision, product_revisions):
        _ids(workspace, room)
        _revision(revision)
        release = uuid4()
        with self._db.session(transactional=True) as cursor:
            current, revisions, records = self._snapshot(cursor, workspace, room)
            preview_revision(revision.hex(), current["revision"])
            preview_revision(product_revisions, revisions)
            settings = {"title": current["title"], "description": current["description"]}
            cursor.execute("""
                INSERT INTO app.showroom_releases(workspace_id,id,showroom_id,public_settings_json)
                VALUES (?,?,?,?);
                """, str(workspace), str(release), str(room), _json(settings))
            for order, (pid, item) in enumerate(records):
                cursor.execute("""
                    INSERT INTO app.release_items(workspace_id,release_id,id,product_id,sort_order,title,sku,category,public_product_json)
                    VALUES (?,?,?,?,?,?,?,?,?);
                    """, str(workspace), str(release), str(uuid4()), str(pid), order, item["title"],
                    item["sku"], item["category"], _json(item))
            cursor.execute("""
                UPDATE app.showrooms SET current_release_id=?,updated_at=SYSUTCDATETIME()
                OUTPUT inserted.revision WHERE workspace_id=? AND id=? AND revision=?;
                """, str(release), str(workspace), str(room), revision)
            if cursor.fetchone() is None:
                raise ReviewError("The showroom changed. Open a fresh preview.")
        return {"release_id": str(release)}

    def get_release(self, workspace, room):
        _ids(workspace, room)
        with self._db.session(transactional=True) as cursor:
            current = self._room(cursor, workspace, room, lock=True)
            release = current["release_id"]
            if not release:
                raise ReviewError("There is no saved release yet.")
            cursor.execute("""
                SELECT public_settings_json FROM app.showroom_releases WHERE workspace_id=? AND showroom_id=? AND id=?;
                """, str(workspace), str(room), release)
            row = cursor.fetchone()
            if row is None:
                raise ReviewError("Release not found.")
            settings = json.loads(row[0])
            cursor.execute("""
                SELECT id,public_product_json FROM app.release_items WHERE workspace_id=? AND release_id=?
                ORDER BY sort_order,id;
                """, str(workspace), release)
            items = [(str(r[0]), json.loads(r[1])) for r in cursor.fetchall()]
        base = f"/api/showrooms/{room}/releases/{release}/items/"
        return {"title": settings["title"], "description": settings.get("description"), "release_id": release,
                "products": [{"id": id, **visible_item(item, [base + id + f"/photos/{i}" for i in range(len(item.get("photos", [])))])}
                             for id, item in items]}

    def release_photo(self, workspace, room, release, item, index):
        _ids(workspace, room)
        if not isinstance(release, UUID) or not isinstance(item, UUID) or type(index) is not int or not 0 <= index < 10:
            raise ReviewError("Photo not found.")
        with self._db.session() as cursor:
            cursor.execute("""
                SELECT i.public_product_json FROM app.release_items i
                JOIN app.showroom_releases r ON r.workspace_id=i.workspace_id AND r.id=i.release_id
                WHERE r.workspace_id=? AND r.showroom_id=? AND r.id=? AND i.id=?;
                """, str(workspace), str(room), str(release), str(item))
            row = cursor.fetchone()
            if row is None:
                raise ReviewError("Photo not found.")
            photos = json.loads(row[0]).get("photos", [])
            if index >= len(photos):
                raise ReviewError("Photo not found.")
            key = photos[index]["blob_key"]
        if self._storage is None:
            raise ReviewError("Photo storage is unavailable.")
        return self._storage.get_catalog_photo(workspace, key)

    def sharing_status(self, workspace, room):
        _ids(workspace, room)
        with self._db.session() as cursor:
            cursor.execute("""
                SELECT slug,settings_json FROM app.showrooms WHERE workspace_id=? AND id=?;
                """, str(workspace), str(room))
            row = cursor.fetchone()
            if row is None:
                raise ReviewError("Showroom not found.")
            sharing = active_sharing(json.loads(row[1]).get("sharing"))
            if sharing is None or not valid_slug(row[0]):
                return {"active": False}
            return {"active": True, "slug": row[0], **sharing}

    def set_sharing(self, workspace, room, release, days=7):
        _ids(workspace, room)
        if release is not None and (not isinstance(release, UUID) or type(days) is not int or not 1 <= days <= 30):
            raise ReviewError("Choose a saved release and a valid link duration.")
        with self._db.session(transactional=True) as cursor:
            current = self._room(cursor, workspace, room, lock=True)
            settings = {"description": current["description"]}
            slug = secrets.token_hex(24)
            if release is not None:
                if current["release_id"] != str(release):
                    raise ReviewError("Open the current saved release before sharing.")
                settings["sharing"] = {
                    "release_id": str(release),
                    "expires_at": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(),
                }
            cursor.execute("""
                UPDATE app.showrooms SET slug=?,settings_json=?,updated_at=SYSUTCDATETIME()
                WHERE workspace_id=? AND id=?;
                """, slug, _json(settings), str(workspace), str(room))
        return {"active": True, "slug": slug, **settings["sharing"]} if release is not None else {"active": False}

    @staticmethod
    def _shared(cursor, slug, *, lock=False):
        if not valid_slug(slug):
            raise ShareUnavailable("Showroom not available.")
        hint = "WITH (UPDLOCK,HOLDLOCK)" if lock else "WITH (HOLDLOCK)"
        cursor.execute(f"""
            SELECT workspace_id,id,settings_json FROM app.showrooms {hint} WHERE slug=?;
            """, slug)
        row = cursor.fetchone()
        if row is None:
            raise ShareUnavailable("Showroom not available.")
        sharing = active_sharing(json.loads(row[2]).get("sharing"))
        if sharing is None:
            raise ShareUnavailable("Showroom not available.")
        workspace, room, release = UUID(str(row[0])), UUID(str(row[1])), sharing["release_id"]
        cursor.execute("""
            SELECT public_settings_json FROM app.showroom_releases
            WHERE workspace_id=? AND showroom_id=? AND id=?;
            """, str(workspace), str(room), release)
        record = cursor.fetchone()
        if record is None:
            raise ShareUnavailable("Showroom not available.")
        return workspace, room, release, json.loads(record[0])

    def public_release(self, slug):
        with self._db.session(transactional=True) as cursor:
            workspace, _, release, settings = self._shared(cursor, slug)
            cursor.execute("""
                SELECT id,public_product_json FROM app.release_items
                WHERE workspace_id=? AND release_id=? ORDER BY sort_order,id;
                """, str(workspace), release)
            items = [(str(r[0]), json.loads(r[1])) for r in cursor.fetchall()]
        base = f"/api/public/showrooms/{slug}/items/"
        return {"title": settings["title"], "description": settings.get("description"), "release_id": release,
                "products": [{"id": item_id, **visible_item(item,
                    [base + item_id + f"/photos/{i}" for i in range(len(item.get("photos", [])))])}
                    for item_id, item in items]}

    def public_photo(self, slug, item, index):
        if not isinstance(item, UUID) or type(index) is not int or not 0 <= index < 10:
            raise ShareUnavailable("Photo not available.")
        with self._db.session(transactional=True) as cursor:
            workspace, _, release, _ = self._shared(cursor, slug)
            cursor.execute("""
                SELECT public_product_json FROM app.release_items
                WHERE workspace_id=? AND release_id=? AND id=?;
                """, str(workspace), release, str(item))
            row = cursor.fetchone()
            if row is None:
                raise ShareUnavailable("Photo not available.")
            photos = json.loads(row[0]).get("photos", [])
            if index >= len(photos) or self._storage is None:
                raise ShareUnavailable("Photo not available.")
            key = photos[index]["blob_key"]
        return self._storage.get_catalog_photo(workspace, key)

    def submit_inquiry(self, slug, release, request_id, name, email, company, message, items):
        name = _text(name, 160)
        if not name:
            raise ReviewError("Enter your name.")
        email = normalize_email(email)
        company, message = _text(company, 160), _text(message, 2000)
        if (not isinstance(request_id, UUID) or not 1 <= len(items) <= 10
                or len({i for i, _ in items}) != len(items)
                or any(not isinstance(i, UUID) or type(q) is not int or not 1 <= q <= 1000 for i, q in items)):
            raise ReviewError("Choose 1–10 distinct products with valid quantities.")
        with self._db.session(transactional=True) as cursor:
            workspace, _, shared_release, _ = self._shared(cursor, slug, lock=True)
            if str(release) != shared_release:
                raise ShareUnavailable("Showroom changed. Reload before submitting.")
            w, r, k = str(workspace), shared_release, str(request_id)
            # A workspace lock serializes submissions across its showrooms.
            cursor.execute("SELECT id FROM app.workspaces WITH (UPDLOCK,HOLDLOCK) WHERE id=?;", w)
            if cursor.fetchone() is None:
                raise ShareUnavailable("Showroom not available.")
            cursor.execute("SELECT id FROM app.inquiries WHERE workspace_id=? AND release_id=? AND id=?;", w, r, k)
            if cursor.fetchone() is not None:
                return {"received": True}
            cursor.execute("""
                SELECT COUNT(*),SUM(CASE WHEN created_at>=DATEADD(day,-1,SYSUTCDATETIME()) THEN 1 ELSE 0 END)
                FROM app.inquiries WHERE workspace_id=?;
                """, w)
            total, recent = cursor.fetchone()
            if total >= 100 or (recent or 0) >= 25:
                raise ReviewError("This showroom cannot receive more requests at the moment.")
            cursor.execute("SELECT id FROM app.release_items WHERE workspace_id=? AND release_id=?;", w, r)
            available = {str(row[0]) for row in cursor.fetchall()}
            if any(str(i) not in available for i, _ in items):
                raise ReviewError("A selected product is no longer available.")
            cursor.execute("""
                INSERT INTO app.inquiries(workspace_id,release_id,id,buyer_name,buyer_email,company,message)
                VALUES (?,?,?,?,?,?,?);
                """, w, r, k, name, email, company, message)
            for item, quantity in items:
                cursor.execute("""
                    INSERT INTO app.inquiry_items(workspace_id,release_id,inquiry_id,release_item_id,quantity)
                    VALUES (?,?,?,?,?);
                    """, w, r, k, str(item), quantity)
        return {"received": True}

    def list_inquiries(self, workspace, room):
        _ids(workspace, room)
        with self._db.session() as cursor:
            self._room(cursor, workspace, room)
            cursor.execute("""
                SELECT q.id,q.buyer_name,q.buyer_email,q.company,q.message,q.status,q.created_at,
                       i.title,l.quantity,i.sku,r.id
                FROM app.inquiries q
                JOIN app.showroom_releases r ON r.workspace_id=q.workspace_id AND r.id=q.release_id
                JOIN app.inquiry_items l ON l.workspace_id=q.workspace_id AND l.release_id=q.release_id AND l.inquiry_id=q.id
                JOIN app.release_items i ON i.workspace_id=l.workspace_id AND i.release_id=l.release_id AND i.id=l.release_item_id
                WHERE r.workspace_id=? AND r.showroom_id=? ORDER BY q.created_at DESC,q.id,i.sort_order;
                """, str(workspace), str(room))
            result = {}
            for row in cursor.fetchall():
                record = result.setdefault((str(row[10]), str(row[0])), dict(zip(
                    ("id", "name", "email", "company", "message", "status", "created_at"),
                    (str(row[0]), *row[1:6], row[6].isoformat() + "Z"))))
                record.setdefault("items", []).append({"title": row[7], "quantity": row[8], "sku": row[9]})
        return list(result.values())


class ShareUnavailable(ReviewError):
    """Return the same not-found response for absent, expired and revoked links."""


def valid_slug(slug):
    return isinstance(slug, str) and re.fullmatch(r"[0-9a-f]{48}", slug) is not None


def active_sharing(sharing, *, now=None):
    if not isinstance(sharing, dict):
        return None
    try:
        release = str(UUID(sharing["release_id"]))
        expires = datetime.fromisoformat(sharing["expires_at"])
        if expires.tzinfo is None or expires <= (now or datetime.now(timezone.utc)):
            return None
        return {"release_id": release, "expires_at": expires.isoformat()}
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
