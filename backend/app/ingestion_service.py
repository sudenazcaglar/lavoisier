"""Internal end-to-end catalog ingestion; no public route or polling daemon.

The future hosted API/worker supplies the authenticated access grant and the
owner-approved pricing plan. This service never enables billing policies.
"""

import json
import time
from dataclasses import dataclass
from uuid import UUID, uuid4, uuid5

from .catalog_extraction import CatalogValidationError, build_catalog_request
from .catalog_generation import CatalogGenerationError, GenerationQuote, generate_catalog
from .catalog_sources import SourceValidationError, attach_pdf_layout, prepare_source
from .ingestion_data import ClaimedRun, IngestionDenied, SourceRecord
from .private_storage import IngestionMessage, StorageError
from .sql_data import QuotaDenied
from .owner_test_plan import OwnerTestPlan, WORKSPACE_ID, GRANT_ID, PRODUCT_CAP

MAX_BATCH_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class Upload:
    filename: str
    data: bytes


@dataclass(frozen=True)
class Submission:
    run_id: UUID
    enqueue_confirmed: bool


def submit_ingestion(*, workspace_id: UUID, grant_id: UUID, uploads: list[Upload], store, storage, enqueue_job: bool = True) -> Submission:
    """Prepare all files before touching storage and track every uploaded blob."""
    if not enqueue_job and (workspace_id, grant_id) != (WORKSPACE_ID, GRANT_ID):
        raise IngestionDenied("Only the internal owner test may run without a hosted queue worker.")
    if not 1 <= len(uploads) <= 10 or sum(len(v.data) for v in uploads) > MAX_BATCH_BYTES:
        raise SourceValidationError("Upload one to ten files totaling at most 50 MiB.")
    prepared = [prepare_source(uuid4(), entry.filename, entry.data) for entry in uploads]
    run_id = uuid4()
    records = tuple(SourceRecord.from_prepared(source, entry.filename) for source, entry in zip(prepared, uploads))
    store.create_run(workspace_id, grant_id, run_id, records)
    try:
        for entry, source in zip(uploads, prepared):
            storage.put_source(workspace_id, source.source_id, entry.data)
    except Exception:
        # Records already exist, so even a partial/uncertain upload is tracked.
        # Don't blindly delete a blob or enqueue an incomplete source batch.
        store.fail_upload(workspace_id, run_id)
        raise StorageError("The upload did not finish; no AI work was submitted.") from None
    store.mark_uploads_ready(workspace_id, run_id)
    if not enqueue_job:
        return Submission(run_id, False)
    try:
        storage.enqueue(IngestionMessage(workspace_id, run_id))
    except StorageError:
        # Queue submission might have succeeded. Do not create a second run;
        # the ready record can be safely re-enqueued by a future dispatcher.
        return Submission(run_id, False)
    return Submission(run_id, True)


@dataclass(frozen=True)
class PdfQuote:
    """Owner-approved standard document-page rate in integer micro USD."""
    page_rate_microusd: int

    def __post_init__(self):
        if type(self.page_rate_microusd) is not int or self.page_rate_microusd <= 0:
            raise CatalogGenerationError("An approved PDF page rate is required.")


def _analyze_pdf(job: ClaimedRun, source, *, quote: PdfQuote, ledger, documents, store, storage,
                 sleep=time.sleep, polls: int = 40):
    pages = source.pdf_pages
    if type(pages) is not int or not 1 <= pages <= 20 or source.pdf is None:
        raise SourceValidationError("The PDF page count has not been verified.")
    bound = pages * quote.page_rate_microusd
    key = uuid5(job.run_id, f"pdf-layout:{source.source_id}")
    reservation = ledger.reserve(workspace_id=job.workspace_id, grant_id=job.grant_id, request_key=key,
                                 operation="pdf_layout", upper_bound_microusd=bound)
    if not isinstance(reservation, UUID):
        raise CatalogGenerationError("No durable PDF reservation was returned.")
    try:
        operation = documents.submit_pdf(source.pdf, page_count=pages)
        # An accepted provider operation is recorded before polling. Never
        # resubmit after a timeout, including a timeout saving its identifier.
        store.record_pdf_submission(job, source.source_id, operation)
        layout = None
        for attempt in range(polls):
            layout = documents.get_result(operation)
            if layout is not None:
                break
            if attempt < polls - 1:
                sleep(3)
        if layout is None:
            raise CatalogGenerationError("The PDF operation is still pending.")
        usage = layout.usage
        if not isinstance(usage, dict) or type(usage.get("documentPagesStandard")) is not int or usage["documentPagesStandard"] < 1:
            raise CatalogGenerationError("Document page usage could not be verified.")
        if any(k != "documentPagesStandard" and v not in (None, 0) for k, v in usage.items()):
            raise CatalogGenerationError("Unexpected document metering dimensions.")
        actual = usage["documentPagesStandard"] * quote.page_rate_microusd
    except Exception:
        try:
            ledger.finalize(workspace_id=job.workspace_id, reservation_id=reservation, outcome="uncertain", actual_microusd=None)
        except Exception:
            pass
        raise CatalogGenerationError("PDF analysis or its usage is uncertain; do not resubmit automatically.") from None
    ledger.finalize(workspace_id=job.workspace_id, reservation_id=reservation, outcome="settled", actual_microusd=actual)
    # Validation and storage occur after accounting for the already-billed PDF.
    ready = attach_pdf_layout(source, layout.contents)
    serialized = json.dumps({"contents": layout.contents, "usage": usage}, ensure_ascii=False,
                            separators=(",", ":"), allow_nan=False).encode()
    storage.put_layout(job.workspace_id, job.run_id, source.source_id, serialized)
    store.record_pdf_layout(job, source.source_id)
    return ready


def process_ingestion(message: IngestionMessage, *, store, storage, ledger, model, documents,
                      generation_quote: GenerationQuote | None = None, pdf_quote: PdfQuote | None = None,
                      owner_test: OwnerTestPlan | None = None,
                      sleep=time.sleep) -> tuple[UUID, ...] | None:
    """Process a claimed queue message once; store drafts, never publish them.

    Disabled by default. A real pricing planner/approved quotes are required.
    Duplicate deliveries return None when their durable job was already claimed.
    An uncertain operation keeps its reservation and is not automatically retried.
    """
    if owner_test is not None:
        if message.workspace_id != WORKSPACE_ID or generation_quote is not None or pdf_quote is not None:
            raise IngestionDenied("The owner test cannot authorize another workspace or override its quote.")
        generation_quote = owner_test.generation_quote
        pdf_quote = PdfQuote(owner_test.pdf_page_rate_microusd)
    elif message.workspace_id == WORKSPACE_ID:
        raise IngestionDenied("The test workspace requires the approved owner test plan.")
    if generation_quote is None or pdf_quote is None:
        raise IngestionDenied("Ingestion pricing has not been approved.")
    job = store.claim(message.workspace_id, message.run_id)
    if job is None:
        return None
    try:
        if owner_test is not None and (job.grant_id != GRANT_ID or not 1 <= job.product_limit <= PRODUCT_CAP):
            raise IngestionDenied("The claimed test grant or product allowance is invalid.")
        prepared = []
        photo_data = {}
        # Fully validate all originals before submitting any paid analysis.
        for record in job.sources:
            data = storage.get_source(job.workspace_id, record.source_id,
                                      expected_size=record.byte_size, expected_hash=record.sha256)
            source = prepare_source(record.source_id, record.original_name, data)
            if source.kind != record.kind or source.sha256 != record.sha256:
                raise SourceValidationError("The source does not match its registered metadata.")
            prepared.append(source)
            if source.image is not None:
                photo_data[source.source_id] = source.image
        if owner_test is not None:
            owner_test.check_sources(prepared)
        resolved = [_analyze_pdf(job, s, quote=pdf_quote, ledger=ledger, documents=documents,
                                 store=store, storage=storage, sleep=sleep) if s.pdf is not None else s
                    for s in prepared]
        request = build_catalog_request(resolved, product_limit=job.product_limit)
        if owner_test is not None:
            owner_test.check_request(request)
        draft = generate_catalog(request, workspace_id=job.workspace_id, grant_id=job.grant_id,
                                 request_key=uuid5(job.run_id, "catalog-generation"),
                                 ledger=ledger, model=model, approved_quote=generation_quote)
        # Save only sanitized previews linked by the proposed photo evidence.
        linked_photos = {e.source_id for item in draft.products for e in item.evidence
                         if e.evidence_type == "visual_observation"}
        keys = {sid: storage.put_catalog_photo(job.workspace_id, job.run_id, sid, photo_data[sid])
                for sid in linked_photos if sid in photo_data}
        return store.save_draft(job, draft, photo_keys=keys)
    except QuotaDenied:
        store.fail_run(job, "quota_denied")
        raise
    except CatalogGenerationError:
        store.fail_run(job, "model_or_usage_uncertain")
        raise
    except CatalogValidationError:
        store.fail_run(job, "catalog_validation_failed")
        raise
    except SourceValidationError:
        store.fail_run(job, "source_invalid")
        raise
    except Exception:
        # An already committed terminal run cannot be reverted by fail_run.
        store.fail_run(job, "processing_failed")
        raise
