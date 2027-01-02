"""Workspace-scoped showroom drafts and immutable, private releases.

The existing SQL tables are sufficient. No public endpoint, AI call or
additional storage resource is part of this stage.
"""
from copy import deepcopy
import json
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
        return {"id": str(row[0]), "title": row[1], "description": json.loads(row[2]).get("description"),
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
                "products": [visible_item(item, [f"/api/showrooms/{room}/preview/items/{pid}/photos/{i}"
                                                for i in range(len(item["photos"]))])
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
                "products": [visible_item(item, [base + id + f"/photos/{i}" for i in range(len(item.get("photos", [])))])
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
