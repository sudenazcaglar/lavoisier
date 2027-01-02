"""Workspace-scoped SQL catalog editor; only called after access authentication.

This internal service is deliberately not mounted on HTTP until the session
access layer is connected. Never derive its workspace from a request body.
"""

import json
from dataclasses import replace
from uuid import UUID, uuid4

from .product_review import MAX_BULK, ReviewError, ReviewProduct, edit_product, editor_view, ready
from .review_assets import ReviewVariant, edit_variants, photo_selection, review_photos, variant_links, variant_view
from .catalog_sources import prepare_source, SourceValidationError
from .private_storage import StorageError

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
    def __init__(self, database, *, storage=None):
        self._db = database
        self._storage = storage

    def list_products(self, workspace_id, *, limit=100, offset=0):
        _ids(workspace_id)
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ReviewError("Invalid catalog page.")
        with self._db.session() as cursor:
            cursor.execute(f"""
                SELECT {",".join("p."+column for column in _COLUMNS.split(","))}, cover.source_id
                FROM app.products p
                OUTER APPLY (
                    SELECT TOP (1) m.source_id FROM app.product_media m
                    JOIN app.sources s ON s.id=m.source_id AND s.workspace_id=m.workspace_id
                    WHERE m.workspace_id=p.workspace_id AND m.product_id=p.id
                      AND s.deleted_at IS NULL
                    ORDER BY m.sort_order,m.id
                ) cover
                WHERE p.workspace_id=? AND p.review_state<>'archived'
                ORDER BY p.created_at,p.id OFFSET ? ROWS FETCH NEXT ? ROWS ONLY;
                """, str(workspace_id), offset, limit)
            return [{**editor_view(_product(row)), "cover_source_id": str(row[11]) if row[11] is not None else None}
                    for row in cursor.fetchall()]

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
            variants = self._variants(cursor, workspace, pid)
            links = self._variant_links(cursor, workspace, pid, product)
            result["variants"] = [variant_view(v, links) for v in variants]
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

    @staticmethod
    def _editable(cursor, workspace, pid, revision):
        product = SqlReviewStore._load(cursor, UUID(workspace), UUID(pid), lock=True)
        if product is None or product.state == "archived":
            raise ReviewError("Product not found.")
        if product.revision != revision:
            raise ReviewError("This product has changed. Reload before saving.")
        return product

    @staticmethod
    def _update_asset_revision(cursor, workspace, pid, product, previous_revision):
        cursor.execute("""
            UPDATE app.products SET review_payload_json=?,review_state='needs_review',updated_at=SYSUTCDATETIME()
            OUTPUT inserted.revision WHERE workspace_id=? AND id=? AND revision=?;
            """, _json(product.payload), workspace, pid, previous_revision)
        row = cursor.fetchone()
        if row is None:
            raise ReviewError("This product has changed. Reload before saving.")
        return replace(product, revision=bytes(row[0]), state="needs_review")

    @staticmethod
    def _variants(cursor, workspace, pid):
        cursor.execute("""
            SELECT id,title,sku,price_amount,currency,attributes_json FROM app.product_variants
            WHERE workspace_id=? AND product_id=? AND archived_at IS NULL ORDER BY id;
            """, workspace, pid)
        return [ReviewVariant(UUID(str(r[0])), *r[1:5], json.loads(r[5])) for r in cursor.fetchall()]

    @staticmethod
    def _variant_links(cursor, workspace, pid, product):
        # Include rejected evidence: it still identifies the original variant,
        # but must never be displayed as evidence of an edited value.
        cursor.execute("""
            SELECT field_path,locator_json FROM app.product_evidence
            WHERE workspace_id=? AND product_id=? AND field_path LIKE 'variants.%.title';
            """, workspace, pid)
        return variant_links(product, [(r[0], json.loads(r[1]) if r[1] else {}) for r in cursor.fetchall()])

    @staticmethod
    def _invalidate_variant(cursor, workspace, pid, previous, updated):
        vid = str(previous.id)
        if updated is None:
            cursor.execute("""
                UPDATE app.product_evidence SET evidence_state='rejected'
                WHERE workspace_id=? AND product_id=? AND field_path LIKE 'variants.%'
                  AND JSON_VALUE(locator_json,'$.variant_id')=? AND evidence_state<>'rejected';
                """, workspace, pid, vid)
            return
        fields = {name for name in ("title","sku","price_amount","currency")
                  if getattr(previous,name) != getattr(updated,name)}
        if fields & {"price_amount","currency"}:
            fields.update(("price_amount","currency"))
        for name in sorted(fields):
            cursor.execute("""
                UPDATE app.product_evidence SET evidence_state='rejected'
                WHERE workspace_id=? AND product_id=? AND field_path LIKE ?
                  AND JSON_VALUE(locator_json,'$.variant_id')=? AND evidence_state<>'rejected';
                """, workspace, pid, f"variants.%.{name}", vid)
        changed = {name for name in previous.attributes.keys() | updated.attributes.keys()
                   if previous.attributes.get(name) != updated.attributes.get(name)}
        for name in sorted(changed):
            cursor.execute("""
                UPDATE app.product_evidence SET evidence_state='rejected'
                WHERE workspace_id=? AND product_id=? AND field_path LIKE 'variants.%.attributes.%.value'
                  AND JSON_VALUE(locator_json,'$.variant_id')=?
                  AND JSON_VALUE(locator_json,'$.attribute_name') COLLATE Latin1_General_100_BIN2=?
                  AND evidence_state<>'rejected';
                """, workspace, pid, vid, name)

    def save_variants(self, workspace_id, product_id, expected_revision, variants, *, review_proposals=None):
        _ids(workspace_id, product_id)
        _revision(expected_revision)
        workspace, pid = str(workspace_id), str(product_id)
        with self._db.session(transactional=True) as cursor:
            old = self._editable(cursor, workspace, pid, expected_revision)
            current = self._variants(cursor, workspace, pid)
            links = self._variant_links(cursor, workspace, pid, old)
            new, desired, links = edit_variants(old, current, links, variants, review_proposals)
            if new is not old:
                existing = {v.id: v for v in current}
                for vid, prior in existing.items():
                    changed = desired.get(vid)
                    if changed is None:
                        cursor.execute("""
                            UPDATE app.product_variants SET archived_at=SYSUTCDATETIME()
                            WHERE workspace_id=? AND product_id=? AND id=? AND archived_at IS NULL;
                            """, workspace, pid, str(vid))
                    elif changed != prior:
                        cursor.execute("""
                            UPDATE app.product_variants SET title=?,sku=?,price_amount=?,currency=?,attributes_json=?
                            WHERE workspace_id=? AND product_id=? AND id=? AND archived_at IS NULL;
                            """, changed.title,changed.sku,changed.price_amount,changed.currency,
                            _json(changed.attributes),workspace,pid,str(vid))
                    if changed != prior:
                        self._invalidate_variant(cursor,workspace,pid,prior,changed)
                for vid, value in desired.items():
                    if vid not in existing:
                        cursor.execute("""
                            INSERT app.product_variants(workspace_id,id,product_id,title,sku,price_amount,currency,attributes_json)
                            VALUES (?,?,?,?,?,?,?,?);
                            """, workspace,str(vid),pid,value.title,value.sku,value.price_amount,value.currency,_json(value.attributes))
                new = self._update_asset_revision(cursor,workspace,pid,new,expected_revision)
            return {**editor_view(new), "variants": [variant_view(v,links) for v in desired.values()]}

    @staticmethod
    def _photo_sources_query(*, lock=False):
        # Only successfully uploaded original files may be previewed/attached,
        # including files from a run whose analysis later failed.
        hint = "WITH (UPDLOCK,HOLDLOCK)" if lock else ""
        return f"""
            FROM app.sources s {hint} WHERE s.workspace_id=? AND s.source_kind='photo' AND s.deleted_at IS NULL
              AND EXISTS (SELECT 1 FROM app.ingestion_sources i JOIN app.ingestion_runs r
                  ON r.workspace_id=i.workspace_id AND r.id=i.run_id
                  WHERE i.workspace_id=s.workspace_id AND i.source_id=s.id AND r.uploads_ready_at IS NOT NULL)
        """

    def list_photo_sources(self, workspace_id, *, limit=100, offset=0):
        _ids(workspace_id)
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ReviewError("Invalid photo page.")
        with self._db.session() as cursor:
            cursor.execute("SELECT s.id,s.original_name " + self._photo_sources_query() +
                           " ORDER BY s.created_at,s.id OFFSET ? ROWS FETCH NEXT ? ROWS ONLY;",
                           str(workspace_id),offset,limit)
            return [{"source_id":str(r[0]),"original_name":r[1]} for r in cursor.fetchall()]

    def _photo_metadata(self, cursor, workspace, source, *, lock=False):
        cursor.execute("SELECT s.original_name,s.byte_size,s.sha256 " + self._photo_sources_query(lock=lock) +
                       " AND s.id=?;", workspace,str(source))
        row = cursor.fetchone()
        if row is None:
            raise ReviewError("Photo not found.")
        return row[0], int(row[1]), bytes(row[2]).hex()

    def _prepare_photo(self, workspace_id, source_id, metadata):
        if self._storage is None:
            raise ReviewError("Private photo storage is unavailable.")
        name, size, digest = metadata
        try:
            original = self._storage.get_source(workspace_id,source_id,expected_size=size,expected_hash=digest)
            prepared = prepare_source(source_id,name,original)
            if prepared.kind != "photo" or prepared.image is None or prepared.sha256 != digest:
                raise ReviewError("The photo could not be verified.")
            return prepared.image
        except (StorageError, SourceValidationError):
            raise ReviewError("The photo could not be verified.") from None

    def preview_photo(self, workspace_id, source_id):
        _ids(workspace_id, source_id)
        with self._db.session() as cursor:
            metadata = self._photo_metadata(cursor,str(workspace_id),source_id)
        return self._prepare_photo(workspace_id,source_id,metadata)

    @staticmethod
    def _media(cursor, workspace, pid):
        cursor.execute("""
            SELECT id,source_id,blob_key,sort_order FROM app.product_media
            WHERE workspace_id=? AND product_id=? ORDER BY sort_order,id;
            """, workspace,pid)
        return [(UUID(str(r[0])),UUID(str(r[1])) if r[1] is not None else None,r[2],r[3])
                for r in cursor.fetchall()]

    def save_photos(self, workspace_id, product_id, expected_revision, source_ids, *, dismiss=()):
        """Save a complete ordered selection; the first image is the cover."""
        _ids(workspace_id,product_id)
        _revision(expected_revision)
        selected = photo_selection(source_ids)
        workspace,pid = str(workspace_id),str(product_id)
        # No network storage I/O while holding product locks. Validate first;
        # the second transaction rechecks source metadata and the same revision.
        with self._db.session(transactional=True) as cursor:
            old = self._editable(cursor,workspace,pid,expected_revision)
            new = review_photos(old,selected,dismiss)
            current = self._media(cursor,workspace,pid)
            metadata = {s:self._photo_metadata(cursor,workspace,s) for s in selected}
        kept = {}
        for row in current:
            if row[1] in selected:
                kept.setdefault(row[1],row)
        keys = {}
        for source in selected:
            if source not in kept:
                jpeg = self._prepare_photo(workspace_id,source,metadata[source])
                try:
                    keys[source] = self._storage.put_review_photo(workspace_id,source,jpeg)
                except StorageError:
                    raise ReviewError("The photo could not be saved.") from None
        with self._db.session(transactional=True) as cursor:
            old = self._editable(cursor,workspace,pid,expected_revision)
            new = review_photos(old,selected,dismiss)
            if any(self._photo_metadata(cursor,workspace,s,lock=True) != metadata[s]
                   for s in sorted(selected,key=str)):
                raise ReviewError("A selected photo has changed. Reload before saving.")
            # The parent revision guards every writer to this child collection.
            latest = self._media(cursor,workspace,pid)
            if latest != current:
                raise ReviewError("The photo selection has changed. Reload before saving.")
            changed = (tuple(r[1] for r in latest) != selected or
                       any(r[3] != i for i,r in enumerate(latest)))
            if changed or new is not old:
                keep_ids = {row[0] for row in kept.values()}
                for mid,source,_,_ in latest:
                    if mid not in keep_ids:
                        cursor.execute("""
                            DELETE FROM app.product_media WHERE workspace_id=? AND product_id=? AND id=?;
                            """, workspace,pid,str(mid))
                        # Historic visual evidence is not a claim about a photo
                        # that was removed from this draft.
                        if source is not None and source not in selected:
                            cursor.execute("""
                                UPDATE app.product_evidence SET evidence_state='rejected'
                                WHERE workspace_id=? AND product_id=? AND source_id=?
                                  AND JSON_VALUE(locator_json,'$.evidence_type')='visual_observation'
                                  AND evidence_state<>'rejected';
                                """, workspace,pid,str(source))
                for order,source in enumerate(selected):
                    if source in kept:
                        mid,_,_,old_order = kept[source]
                        if order != old_order:
                            cursor.execute("""
                                UPDATE app.product_media SET sort_order=? WHERE workspace_id=? AND product_id=? AND id=?;
                                """, order,workspace,pid,str(mid))
                    else:
                        mid = uuid4()
                        cursor.execute("""
                            INSERT app.product_media(workspace_id,id,product_id,source_id,blob_key,sort_order)
                            VALUES (?,?,?,?,?,?);
                            """, workspace,str(mid),pid,str(source),keys[source],order)
                        kept[source] = (mid,source,keys[source],order)
                new = self._update_asset_revision(cursor,workspace,pid,new,expected_revision)
            return {**editor_view(new), "media":[
                {"id":str(kept[s][0]),"source_id":str(s),"sort_order":i,"original_name":metadata[s][0]}
                for i,s in enumerate(selected)]}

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
