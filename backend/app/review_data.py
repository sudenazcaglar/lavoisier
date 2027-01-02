"""Workspace-scoped SQL catalog editor; only called after access authentication.

This internal service is deliberately not mounted on HTTP until the session
access layer is connected. Never derive its workspace from a request body.
"""

import json
from dataclasses import replace
from uuid import UUID

from .product_review import MAX_BULK, ReviewError, ReviewProduct, edit_product, editor_view, ready

_COLUMNS = "id,revision,review_state,title,sku,category,description,price_amount,currency,attributes_json,review_payload_json"


def _product(row):
    return ReviewProduct(UUID(str(row[0])), bytes(row[1]), *row[2:9],
                         json.loads(row[9]), json.loads(row[10]))


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _ids(workspace_id, product_id=None):
    if not isinstance(workspace_id, UUID) or (product_id is not None and not isinstance(product_id, UUID)):
        raise ReviewError("Invalid catalog reference.")


def _revision(value):
    if not isinstance(value, bytes) or len(value) != 8:
        raise ReviewError("Invalid product revision.")
    return value


class SqlReviewStore:
    def __init__(self, database):
        self._db = database

    def list_products(self, workspace_id, *, limit=100, offset=0):
        _ids(workspace_id)
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ReviewError("Invalid catalog page.")
        with self._db.session() as cursor:
            cursor.execute(f"""
                SELECT {_COLUMNS} FROM app.products
                WHERE workspace_id=? AND review_state<>'archived'
                ORDER BY created_at,id OFFSET ? ROWS FETCH NEXT ? ROWS ONLY;
                """, str(workspace_id), offset, limit)
            return [editor_view(_product(row)) for row in cursor.fetchall()]

    @staticmethod
    def _load(cursor, workspace_id, product_id, *, lock=False):
        # Lock before checking revision; concurrent edits cannot silently win.
        hint = "WITH (UPDLOCK,HOLDLOCK)" if lock else ""
        cursor.execute(f"""
            SELECT {_COLUMNS} FROM app.products {hint}
            WHERE workspace_id=? AND id=?;
            """, str(workspace_id), str(product_id))
        row = cursor.fetchone()
        return _product(row) if row is not None else None

    def get_product(self, workspace_id, product_id):
        _ids(workspace_id, product_id)
        workspace, pid = str(workspace_id), str(product_id)
        with self._db.session(transactional=True) as cursor:
            product = self._load(cursor, workspace_id, product_id, lock=True)
            if product is None or product.state == "archived":
                raise ReviewError("Product not found.")
            result = editor_view(product)
            cursor.execute("""
                SELECT id,title,sku,price_amount,currency,attributes_json
                FROM app.product_variants
                WHERE workspace_id=? AND product_id=? AND archived_at IS NULL
                ORDER BY id;
                """, workspace, pid)
            result["variants"] = [
                {"id":str(r[0]),"title":r[1],"sku":r[2],
                 "price_amount":format(r[3],"f") if r[3] is not None else None,
                 "currency":r[4],"attributes":json.loads(r[5])}
                for r in cursor.fetchall()
            ]
            cursor.execute("""
                SELECT m.id,m.source_id,m.alt_text,m.sort_order,s.original_name
                FROM app.product_media m
                LEFT JOIN app.sources s ON s.workspace_id=m.workspace_id AND s.id=m.source_id
                WHERE m.workspace_id=? AND m.product_id=? ORDER BY m.sort_order,m.id;
                """, workspace, pid)
            result["media"] = [
                {"id":str(r[0]),"source_id":str(r[1]) if r[1] is not None else None,
                 "alt_text":r[2],"sort_order":r[3],"original_name":r[4]}
                for r in cursor.fetchall()
            ]
            cursor.execute("""
                SELECT e.id,e.field_path,e.source_excerpt,e.page_number,e.locator_json,e.evidence_state,
                       s.id,s.original_name,s.source_kind
                FROM app.product_evidence e
                JOIN app.sources s ON s.workspace_id=e.workspace_id AND s.id=e.source_id
                WHERE e.workspace_id=? AND e.product_id=? AND s.deleted_at IS NULL
                  AND e.evidence_state<>'rejected'
                ORDER BY e.field_path,e.id;
                """, workspace, pid)
            result["evidence"] = [
                {"id":str(r[0]),"field_path":r[1],"excerpt":r[2],"page":r[3],
                 "locator":json.loads(r[4]) if r[4] else {},
                 "state":r[5],"source_id":str(r[6]),"original_name":r[7],"source_kind":r[8]}
                for r in cursor.fetchall()
            ]
            return result

    def save(self, workspace_id, product_id, expected_revision, *, fields=None, attributes=None, decisions=None):
        _ids(workspace_id, product_id)
        _revision(expected_revision)
        with self._db.session(transactional=True) as cursor:
            old = self._load(cursor, workspace_id, product_id, lock=True)
            if old is None or old.state == "archived":
                raise ReviewError("Product not found.")
            if old.revision != expected_revision:
                raise ReviewError("This product has changed. Reload before saving.")
            new = edit_product(old, fields=fields, attributes=attributes, decisions=decisions)
            if new == old:
                return editor_view(old)
            cursor.execute("""
                UPDATE app.products SET title=?,sku=?,category=?,description=?,price_amount=?,currency=?,
                    attributes_json=?,review_payload_json=?,review_state='needs_review',updated_at=SYSUTCDATETIME()
                OUTPUT inserted.revision
                WHERE workspace_id=? AND id=? AND revision=?;
                """, new.title,new.sku,new.category,new.description,new.price_amount,new.currency,
                _json(new.attributes),_json(new.payload),str(workspace_id),str(product_id),expected_revision)
            row = cursor.fetchone()
            if row is None:
                raise ReviewError("This product has changed. Reload before saving.")
            # Keep original evidence intact, but reject outdated links to edited
            # values. Attribute evidence is keyed by its stored name, not index.
            editor = new.payload["editor"]
            for path in editor["manual_fields"]:
                cursor.execute("""
                    UPDATE app.product_evidence SET evidence_state='rejected'
                    WHERE workspace_id=? AND product_id=? AND field_path=? AND evidence_state<>'rejected';
                    """, str(workspace_id),str(product_id),path)
            for name in editor["manual_attributes"]:
                cursor.execute("""
                    UPDATE app.product_evidence SET evidence_state='rejected'
                    WHERE workspace_id=? AND product_id=? AND field_path LIKE 'attributes.%.value'
                      AND JSON_VALUE(locator_json,'$.attribute_name') COLLATE Latin1_General_100_BIN2 = ?
                      AND evidence_state<>'rejected';
                    """, str(workspace_id),str(product_id),name)
            return editor_view(replace(new, revision=bytes(row[0])))

    def approve_ready(self, workspace_id, selections):
        """Approve a bounded selection of current, eligible product revisions.

        Stale, missing or unresolved products are skipped, never published.
        All successful approvals commit together; a database error rolls back.
        """
        _ids(workspace_id)
        if not isinstance(selections, dict) or not 1 <= len(selections) <= MAX_BULK:
            raise ReviewError("Select up to 100 products.")
        for product_id, revision in selections.items():
            _ids(workspace_id, product_id)
            _revision(revision)
        result = {}
        with self._db.session(transactional=True) as cursor:
            # Stable lock ordering prevents two bulk actions deadlocking.
            for product_id in sorted(selections, key=str):
                revision = selections[product_id]
                product = self._load(cursor, workspace_id, product_id, lock=True)
                key = str(product_id)
                if product is None or product.state == "archived":
                    result[key] = "not_found"
                elif product.revision != revision:
                    result[key] = "changed"
                elif not ready(product):
                    result[key] = "needs_review"
                elif product.state == "ready":
                    result[key] = "already_approved"
                else:
                    cursor.execute("""
                        UPDATE app.products SET review_state='ready',updated_at=SYSUTCDATETIME()
                        OUTPUT inserted.revision
                        WHERE workspace_id=? AND id=? AND revision=? AND review_state='needs_review';
                        """, str(workspace_id),str(product_id),revision)
                    if cursor.fetchone() is None:
                        raise ReviewError("This product has changed. Reload before approving.")
                    result[key] = "approved"
        return result
