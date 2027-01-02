"""Transactional, workspace-scoped persistence for catalog ingestion."""

import json
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID, uuid4

from .catalog_extraction import CatalogDraft, MAX_PRODUCTS, MAX_SOURCES
from .catalog_sources import MAX_FILE_BYTES, PreparedSource
from .private_storage import layout_blob_key, photo_blob_key, source_blob_key
from .sql_data import SqlDatabase, SqlDataError


class IngestionDenied(SqlDataError):
    """Inactive access, a duplicate active job, or exhausted product allowance."""


@dataclass(frozen=True)
class SourceRecord:
    source_id: UUID
    original_name: str
    kind: str
    content_type: str
    byte_size: int
    sha256: str

    @classmethod
    def from_prepared(cls, source: PreparedSource, original_name: str):
        return cls(source.source_id, original_name, source.kind, source.content_type, source.original_size, source.sha256)


@dataclass(frozen=True)
class ClaimedRun:
    workspace_id: UUID
    run_id: UUID
    grant_id: UUID
    product_limit: int
    sources: tuple[SourceRecord, ...]


_ACTIVE_GRANT = """
SELECT g.max_ai_products
FROM app.access_grants g WITH (UPDLOCK,HOLDLOCK)
JOIN app.workspaces w ON w.id=g.workspace_id
JOIN app.runtime_settings s ON s.id=1
WHERE g.workspace_id=? AND g.id=?
AND w.archived_at IS NULL AND g.revoked_at IS NULL
AND (g.expires_at IS NULL OR g.expires_at > SYSUTCDATETIME())
AND (g.redeemed_at IS NOT NULL OR g.grant_kind='owner')
AND (g.grant_kind <> 'github_trial' OR s.github_trial_enabled=1);
"""


def _ids(*values):
    if any(not isinstance(v, UUID) for v in values):
        raise IngestionDenied("Valid workspace and ingestion identifiers are required.")


def _remaining(cursor, workspace_id: UUID, grant_id: UUID) -> int:
    # Hold the grant row until the enclosing transaction finishes: all job
    # creation, claiming and completion for this grant are serialized.
    cursor.execute(_ACTIVE_GRANT, str(workspace_id), str(grant_id))
    grant = cursor.fetchone()
    if grant is None:
        raise IngestionDenied("The workspace access grant is no longer active.")
    cursor.execute("""
        SELECT COALESCE(SUM(CONVERT(bigint,created_product_count)),0)
        FROM app.ingestion_runs WHERE workspace_id=? AND grant_id=?;
        """, str(workspace_id), str(grant_id))
    used = cursor.fetchone()
    return max(0, int(grant[0]) - int(used[0]))


def _check_sources(sources: tuple[SourceRecord, ...]):
    if not 1 <= len(sources) <= MAX_SOURCES or len({s.source_id for s in sources}) != len(sources):
        raise IngestionDenied("One to ten distinct prepared sources are required.")
    for source in sources:
        _ids(source.source_id)
        if (type(source.byte_size) is not int or not 1 <= source.byte_size <= MAX_FILE_BYTES
                or source.kind not in ("photo", "pdf", "spreadsheet", "text")
                or not 1 <= len(source.original_name) <= 255 or not 1 <= len(source.content_type) <= 120):
            raise IngestionDenied("Invalid prepared source metadata.")
        try:
            if len(source.sha256) != 64 or len(bytes.fromhex(source.sha256)) != 32:
                raise ValueError
        except (TypeError, ValueError):
            raise IngestionDenied("Invalid source digest.") from None


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class SqlIngestionStore:
    def __init__(self, database: SqlDatabase):
        self._db = database

    def require_submission_allowance(self, workspace_id, grant_id):
        """Unpaid HTTP preflight; provider requests still need atomic reservations."""
        _ids(workspace_id,grant_id)
        with self._db.session(transactional=True) as cursor:
            if _remaining(cursor,workspace_id,grant_id)<1:
                raise IngestionDenied("No product allowance remains.")
            cursor.execute("""
                SELECT p.sponsored_ai_enabled,p.monthly_cap_microusd,
                       COALESCE(m.spent_microusd,0)+COALESCE(m.reserved_microusd,0),
                       g.max_ai_cost_microusd,g.max_ai_requests,
                       COALESCE(u.spent_microusd,0)+COALESCE(u.reserved_microusd,0),
                       COALESCE(u.consumed_requests,0)+COALESCE(u.reserved_requests,0)
                FROM billing.policy p
                JOIN app.access_grants g ON g.workspace_id=? AND g.id=?
                LEFT JOIN billing.grant_usage u ON u.workspace_id=g.workspace_id AND u.grant_id=g.id
                LEFT JOIN billing.monthly_usage m ON m.period_start=DATEFROMPARTS(YEAR(SYSUTCDATETIME()),MONTH(SYSUTCDATETIME()),1)
                WHERE p.id=1;
                """,str(workspace_id),str(grant_id))
            row=cursor.fetchone()
            if row is None or not row[0] or row[1]<=row[2] or row[3]<=row[5] or row[4]<=row[6]:
                raise IngestionDenied("AI processing is not authorized for this access grant.")

    def run_status(self,workspace_id,grant_id,run_id):
        _ids(workspace_id,grant_id,run_id)
        with self._db.session() as cursor:
            cursor.execute("""
                SELECT status,created_product_count,result_notice,error_code,uploads_ready_at
                FROM app.ingestion_runs WHERE workspace_id=? AND grant_id=? AND id=?;
                """,str(workspace_id),str(grant_id),str(run_id))
            row=cursor.fetchone()
            if row is None:
                raise IngestionDenied("Ingestion run not found.")
            return {"run_id":str(run_id),"status":row[0],"created_product_count":row[1],
                    "notice":row[2],"error_code":row[3],"uploads_ready":row[4] is not None}

    def require_review_schema(self) -> None:
        """Stop before metered processing if the review migration is missing."""
        with self._db.session() as cursor:
            cursor.execute("SELECT version FROM dbo.schema_migrations WHERE version=3")
            if cursor.fetchone() is None:
                raise IngestionDenied("Review migration 0003 is required before generating a catalog.")

    def create_run(self, workspace_id: UUID, grant_id: UUID, run_id: UUID, sources: tuple[SourceRecord, ...]) -> None:
        """Record the run before uploading; the queue cannot claim it yet."""
        _ids(workspace_id, grant_id, run_id)
        _check_sources(sources)
        with self._db.session(transactional=True) as cursor:
            if _remaining(cursor, workspace_id, grant_id) < 1:
                raise IngestionDenied("No product allowance remains for this access grant.")
            cursor.execute("""
                SELECT TOP (1) id FROM app.ingestion_runs
                WHERE workspace_id=? AND grant_id=? AND status IN ('queued','running');
                """, str(workspace_id), str(grant_id))
            if cursor.fetchone() is not None:
                raise IngestionDenied("An ingestion job is already active for this access grant.")
            cursor.execute("""
                INSERT INTO app.ingestion_runs(workspace_id,id,grant_id)
                VALUES (?,?,?);
                """, str(workspace_id), str(run_id), str(grant_id))
            for source in sources:
                cursor.execute("""
                    INSERT INTO app.sources(workspace_id,id,source_kind,original_name,blob_key,content_type,byte_size,sha256)
                    VALUES (?,?,?,?,?,?,?,?);
                    """, str(workspace_id), str(source.source_id), source.kind, source.original_name,
                               source_blob_key(workspace_id, source.source_id), source.content_type,
                               source.byte_size, bytes.fromhex(source.sha256))
                cursor.execute("""
                    INSERT INTO app.ingestion_sources(workspace_id,run_id,source_id) VALUES (?,?,?);
                    """, str(workspace_id), str(run_id), str(source.source_id))

    def mark_uploads_ready(self, workspace_id: UUID, run_id: UUID) -> None:
        _ids(workspace_id, run_id)
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                UPDATE app.ingestion_runs SET uploads_ready_at=COALESCE(uploads_ready_at,SYSUTCDATETIME())
                OUTPUT inserted.id
                WHERE workspace_id=? AND id=? AND status='queued';
                """, str(workspace_id), str(run_id))
            if cursor.fetchone() is None:
                raise IngestionDenied("The run is not awaiting source upload.")

    def fail_upload(self, workspace_id: UUID, run_id: UUID) -> None:
        _ids(workspace_id, run_id)
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                UPDATE app.ingestion_runs SET status='failed',error_code='upload_failed',finished_at=SYSUTCDATETIME()
                WHERE workspace_id=? AND id=? AND status='queued' AND uploads_ready_at IS NULL;
                """, str(workspace_id), str(run_id))

    def claim(self, workspace_id: UUID, run_id: UUID) -> ClaimedRun | None:
        """Atomically claim a fully uploaded queued job once, even on duplicate delivery."""
        _ids(workspace_id, run_id)
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                SELECT grant_id FROM app.ingestion_runs
                WHERE workspace_id=? AND id=? AND status='queued' AND uploads_ready_at IS NOT NULL;
                """, str(workspace_id), str(run_id))
            row = cursor.fetchone()
            if row is None:
                return None
            grant_id = UUID(str(row[0]))
            limit = min(MAX_PRODUCTS, _remaining(cursor, workspace_id, grant_id))
            if limit < 1:
                raise IngestionDenied("No product allowance remains for this access grant.")
            cursor.execute("""
                UPDATE app.ingestion_runs SET status='running',started_at=SYSUTCDATETIME()
                OUTPUT inserted.id
                WHERE workspace_id=? AND id=? AND grant_id=? AND status='queued' AND uploads_ready_at IS NOT NULL;
                """, str(workspace_id), str(run_id), str(grant_id))
            if cursor.fetchone() is None:
                return None
            cursor.execute("""
                SELECT s.id,s.original_name,s.source_kind,s.content_type,s.byte_size,s.sha256,s.deleted_at
                FROM app.ingestion_sources i JOIN app.sources s
                  ON s.workspace_id=i.workspace_id AND s.id=i.source_id
                WHERE i.workspace_id=? AND i.run_id=?
                ORDER BY s.id;
                """, str(workspace_id), str(run_id))
            rows = cursor.fetchall()
            if any(r[6] is not None for r in rows):
                raise IngestionDenied("A registered source was deleted before processing.")
            sources = tuple(SourceRecord(UUID(str(r[0])), r[1], r[2], r[3], int(r[4]), bytes(r[5]).hex())
                            for r in rows)
            _check_sources(sources)
            return ClaimedRun(workspace_id, run_id, grant_id, limit, sources)

    def record_pdf_submission(self, job: ClaimedRun, source_id: UUID, operation_id: str) -> None:
        _ids(job.workspace_id, job.run_id, source_id)
        operation = str(UUID(operation_id))
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                UPDATE i SET status='submitted',provider_operation_id=?
                OUTPUT inserted.source_id
                FROM app.ingestion_sources i JOIN app.ingestion_runs r
                  ON r.workspace_id=i.workspace_id AND r.id=i.run_id
                JOIN app.sources s ON s.workspace_id=i.workspace_id AND s.id=i.source_id
                WHERE i.workspace_id=? AND i.run_id=? AND i.source_id=? AND r.status='running'
                  AND i.status='queued' AND s.source_kind='pdf';
                """, operation, str(job.workspace_id), str(job.run_id), str(source_id))
            if cursor.fetchone() is None:
                raise IngestionDenied("The PDF submission could not be recorded.")

    def record_pdf_layout(self, job: ClaimedRun, source_id: UUID) -> None:
        _ids(job.workspace_id, job.run_id, source_id)
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                UPDATE app.ingestion_sources SET status='processed',extracted_blob_key=?
                OUTPUT inserted.source_id
                WHERE workspace_id=? AND run_id=? AND source_id=? AND status='submitted'
                AND EXISTS (SELECT 1 FROM app.ingestion_runs r WHERE r.workspace_id=? AND r.id=? AND r.status='running');
                """, layout_blob_key(job.workspace_id, job.run_id, source_id), str(job.workspace_id),
                           str(job.run_id), str(source_id), str(job.workspace_id), str(job.run_id))
            if cursor.fetchone() is None:
                raise IngestionDenied("The PDF result could not be recorded.")

    def fail_run(self, job: ClaimedRun, code: str) -> None:
        if code not in ("source_invalid", "model_or_usage_uncertain", "processing_failed", "quota_denied", "catalog_validation_failed"):
            raise SqlDataError("Invalid ingestion failure code.")
        with self._db.session(transactional=True) as cursor:
            cursor.execute("""
                UPDATE app.ingestion_runs SET status='failed',error_code=?,finished_at=SYSUTCDATETIME()
                WHERE workspace_id=? AND id=? AND grant_id=? AND status='running';
                """, code, str(job.workspace_id), str(job.run_id), str(job.grant_id))

    def save_draft(self, job: ClaimedRun, draft: CatalogDraft, *, photo_keys: dict[UUID, str] | None = None) -> tuple[UUID, ...]:
        """Persist the whole draft and terminal job status in one SQL transaction."""
        _ids(job.workspace_id, job.run_id, job.grant_id)
        if len(draft.products) > job.product_limit:
            raise IngestionDenied("The draft exceeds the reserved product allowance.")
        workspace, run, grant = map(str, (job.workspace_id, job.run_id, job.grant_id))
        with self._db.session(transactional=True) as cursor:
            if len(draft.products) > _remaining(cursor, job.workspace_id, job.grant_id):
                raise IngestionDenied("The draft exceeds the remaining product allowance.")
            cursor.execute("""
                SELECT status FROM app.ingestion_runs WITH (UPDLOCK,HOLDLOCK)
                WHERE workspace_id=? AND id=? AND grant_id=?;
                """, workspace, run, grant)
            row = cursor.fetchone()
            if row is None or row[0] != "running":
                raise IngestionDenied("The run is not available for draft persistence.")
            cursor.execute("""
                SELECT i.source_id,s.source_kind,i.status
                FROM app.ingestion_sources i JOIN app.sources s
                  ON s.workspace_id=i.workspace_id AND s.id=i.source_id
                WHERE i.workspace_id=? AND i.run_id=? AND s.deleted_at IS NULL;
                """, workspace, run)
            rows = cursor.fetchall()
            source_ids = {UUID(str(r[0])) for r in rows}
            photo_ids = {UUID(str(r[0])) for r in rows if r[1] == "photo"}
            photos = photo_keys or {}
            if any(s not in photo_ids or k != photo_blob_key(job.workspace_id, job.run_id, s) for s, k in photos.items()):
                raise IngestionDenied("The photo does not belong to this ingestion job.")
            if source_ids != {s.source_id for s in job.sources} or any(
                r[2] != "processed" if r[1] == "pdf" else r[2] not in ("queued", "processed") for r in rows
            ):
                raise IngestionDenied("One or more sources are not ready or no longer belong to this run.")
            created = []
            for item in draft.products:
                product = item.product
                product_id = uuid4()
                cursor.execute("""
                    INSERT INTO app.products(workspace_id,id,ingestion_run_id,title,sku,category,description,
                                             price_amount,currency,attributes_json,review_state,review_notes_json,review_payload_json)
                    VALUES (?,?,?,?,?,?,?,?,?,?,'needs_review',?,?);
                    """, workspace, str(product_id), run, product.title, product.sku, product.category, product.description,
                               Decimal(product.price_amount) if product.price_amount is not None else None, product.currency,
                               _json({a.name: a.value for a in product.attributes}), _json(product.review_notes),
                               _json(item.review_payload))
                variant_ids = []
                for variant in product.variants:
                    variant_id = uuid4()
                    variant_ids.append(variant_id)
                    cursor.execute("""
                        INSERT INTO app.product_variants(workspace_id,id,product_id,title,sku,price_amount,currency,attributes_json)
                        VALUES (?,?,?,?,?,?,?,?);
                        """, workspace, str(variant_id), str(product_id), variant.title, variant.sku,
                                   Decimal(variant.price_amount) if variant.price_amount is not None else None,
                                   variant.currency, _json({a.name: a.value for a in variant.attributes}))
                for evidence in item.evidence:
                    if evidence.source_id not in source_ids or evidence.evidence_state != "proposed":
                        raise IngestionDenied("Evidence is not linked to this ingestion job.")
                    locator = {**evidence.locator, "evidence_type": evidence.evidence_type}
                    parts = evidence.field_path.split(".")
                    attrs = product.attributes
                    if parts[0] == "variants":
                        index = int(parts[1])
                        locator["variant_id"] = str(variant_ids[index])
                        attrs = product.variants[index].attributes
                        parts = parts[2:]
                    if parts[0] == "attributes":
                        locator["attribute_name"] = attrs[int(parts[1])].name
                    cursor.execute("""
                        INSERT INTO app.product_evidence(workspace_id,id,product_id,source_id,field_path,source_excerpt,
                                                         page_number,locator_json,evidence_state)
                        VALUES (?,?,?,?,?,?,?,?,'proposed');
                        """, workspace, str(uuid4()), str(product_id), str(evidence.source_id), evidence.field_path,
                                   evidence.source_excerpt, evidence.page_number, _json(locator))
                used_images = tuple(dict.fromkeys(e.source_id for e in item.evidence
                                                   if e.evidence_type == "visual_observation" and e.source_id in photos))
                for order, source_id in enumerate(used_images):
                    cursor.execute("""
                        INSERT INTO app.product_media(workspace_id,id,product_id,source_id,blob_key,sort_order)
                        VALUES (?,?,?,?,?,?);
                        """, workspace, str(uuid4()), str(product_id), str(source_id), photos[source_id], order)
                created.append(product_id)
            cursor.execute("""
                UPDATE app.ingestion_sources SET status='processed'
                WHERE workspace_id=? AND run_id=? AND status='queued';
                """, workspace, run)
            cursor.execute("""
                UPDATE app.ingestion_runs SET status=?,created_product_count=?,result_notice=?,finished_at=SYSUTCDATETIME()
                OUTPUT inserted.id
                WHERE workspace_id=? AND id=? AND grant_id=? AND status='running';
                """, "needs_review" if created else "completed", len(created), draft.notice, workspace, run, grant)
            if cursor.fetchone() is None:
                raise IngestionDenied("The ingestion run could not be finalized.")
            return tuple(created)
