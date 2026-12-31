"""Internal metered generation boundary, not an HTTP endpoint.

A trusted worker will supply an Azure SQL-backed ledger and an owner-approved
quote. No provider request is allowed without a durable reservation. No live
pricing assumptions, trial approvals, or automatic retries are defined here.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from .catalog_extraction import (
    CatalogDraft, CatalogRequest, CatalogValidationError,
)
from .catalog_proposals import CatalogProposal, SCHEMA_VERSION, evaluate_proposal
from .catalog_coverage import COVERAGE_VALIDATOR_VERSION, evaluate_with_coverage

_MICROUSD_DIVISOR = 1_000_000


class CatalogGenerationError(RuntimeError):
    """Safe error for a denied or uncertain metered operation."""


class Usage(Protocol):
    input_tokens: int
    output_tokens: int


class CatalogModel(Protocol):
    def generate_structured(self, messages: list[dict[str, Any]], response_model: type[CatalogProposal],
                            *, max_completion_tokens: int) -> tuple[CatalogProposal, Usage]: ...


class QuotaLedger(Protocol):
    def reserve(self, *, workspace_id: UUID, grant_id: UUID, request_key: UUID,
                operation: str, upper_bound_microusd: int) -> UUID: ...

    def finalize(self, *, workspace_id: UUID, reservation_id: UUID,
                 outcome: str, actual_microusd: int | None) -> None: ...


@dataclass(frozen=True)
class GenerationQuote:
    """Trusted server pricing snapshot, not a user-supplied budget or estimate.

    The eventual pricing planner must conservatively bound all input tokens,
    including images, system prompt, and structured response schema. Until
    rates and the pricing planner are approved, callers pass no quote.
    """

    input_rate_microusd_per_million: int
    output_rate_microusd_per_million: int
    input_token_ceiling: int

    def __post_init__(self) -> None:
        values = (self.input_rate_microusd_per_million, self.output_rate_microusd_per_million, self.input_token_ceiling)
        if any(type(value) is not int or value <= 0 for value in values):
            raise CatalogGenerationError("An approved bounded pricing quote is required.")

    def cost(self, input_tokens: int, output_tokens: int) -> int:
        if any(type(value) is not int or value < 0 for value in (input_tokens, output_tokens)):
            raise CatalogGenerationError("Actual model usage is invalid.")
        numerator = input_tokens * self.input_rate_microusd_per_million + output_tokens * self.output_rate_microusd_per_million
        return (numerator + _MICROUSD_DIVISOR - 1) // _MICROUSD_DIVISOR



def _manifest(request: CatalogRequest) -> list[dict]:
    # Store identifiers, positions and digests, not a second copy of the
    # entire input document or image. Original source/layout blobs are private.
    return [{"ref":key,"source_id":str(ref.source_id),"locator":ref.locator,
             "source_sha256":ref.source_sha256,"photo_sha256":ref.photo_sha256,
             "text_sha256":hashlib.sha256(ref.text.encode("utf-8")).hexdigest() if ref.text is not None else None}
            for key,ref in request.references.items()]


def _json_bytes(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class GenerationArchive:
    storage: Any
    workspace_id: UUID
    run_id: UUID

    def save_proposal(self, request, result, usage, request_key, deployment):
        self.storage.put_generation_record(self.workspace_id,self.run_id,"proposal",_json_bytes({
            "schema_version":SCHEMA_VERSION,"validator_version":COVERAGE_VALIDATOR_VERSION,"request_key":str(request_key),
            "deployment":deployment,"model":getattr(usage,"model_id",None),
            "product_limit":request.product_limit,"references":_manifest(request),
            "usage":{"input_tokens":usage.input_tokens,"output_tokens":usage.output_tokens},
            "proposal":result.model_dump(mode="json")
        }))

    def save_validation(self, report):
        self.storage.put_generation_record(self.workspace_id,self.run_id,"validation",_json_bytes(report))


def replay_proposal(snapshot: bytes, request: CatalogRequest, *, use_current_validator: bool = False) -> CatalogDraft:
    """Re-evaluate a saved proposal offline against the identical source manifest."""
    if not isinstance(snapshot,bytes) or not 1 <= len(snapshot) <= 2*1024*1024:
        raise CatalogValidationError("Invalid saved proposal size.")
    try:
        saved=json.loads(snapshot)
        if (saved["schema_version"]!=SCHEMA_VERSION or saved["product_limit"]!=request.product_limit
                or saved["references"]!=_manifest(request)):
            raise ValueError
        proposal=CatalogProposal.model_validate(saved["proposal"])
    except (ValueError,KeyError,TypeError):
        raise CatalogValidationError("Saved proposal does not match the original input references.") from None
    # Existing immutable snapshots without an explicit validator version
    # replay under their original rules. Upgraded offline comparison must
    # be expressly requested; no archived report is rewritten.
    version=saved.get("validator_version",1)
    if type(version) is not int or version not in (1,COVERAGE_VALIDATOR_VERSION):
        raise CatalogValidationError("Unsupported saved validator version.")
    if use_current_validator or version==COVERAGE_VALIDATOR_VERSION:
        return evaluate_with_coverage(request,proposal)
    return evaluate_proposal(request,proposal)

def generate_catalog(
    request: CatalogRequest, *, workspace_id: UUID, grant_id: UUID, request_key: UUID,
    ledger: QuotaLedger, model: CatalogModel, archive: GenerationArchive,
    approved_quote: GenerationQuote | None = None,
) -> CatalogDraft:
    """Produce catalog review drafts, with one metered model request at most."""
    if archive is None or archive.workspace_id != workspace_id:
        raise CatalogGenerationError("A workspace-scoped private generation archive is required.")
    if approved_quote is None:
        raise CatalogGenerationError("Sponsored catalog inference has not been approved.")
    if any(not isinstance(value, UUID) for value in (workspace_id, grant_id, request_key)):
        raise CatalogGenerationError("A valid workspace, grant, and request identifier are required.")
    if type(request.max_completion_tokens) is not int or not 1 <= request.max_completion_tokens <= 4096:
        raise CatalogGenerationError("The extraction must have a bounded completion limit.")
    upper_bound = max(1, approved_quote.cost(approved_quote.input_token_ceiling, request.max_completion_tokens))
    if upper_bound > 10_000_000:
        raise CatalogGenerationError("The request exceeds the maximum reservation size.")
    # The SQL implementation will enforce authorization, the global monthly
    # limit, grant lifetime limits, and idempotency atomically. If it denies
    # the reservation, nothing is submitted to the model.
    reservation_id = ledger.reserve(workspace_id=workspace_id, grant_id=grant_id,
                                    request_key=request_key, operation="catalog_generation",
                                    upper_bound_microusd=upper_bound)
    if not isinstance(reservation_id, UUID):
        raise CatalogGenerationError("A durable usage reservation was not returned.")
    try:
        result, usage = model.generate_structured(request.messages, CatalogProposal,
                                                  max_completion_tokens=request.max_completion_tokens)
        actual = approved_quote.cost(usage.input_tokens, usage.output_tokens)
    except Exception:
        # Submission might have reached Azure even when a response is invalid
        # or absent. Do not free the reservation or retry on this basis.
        try:
            ledger.finalize(workspace_id=workspace_id, reservation_id=reservation_id,
                            outcome="uncertain", actual_microusd=None)
        except Exception:
            raise CatalogGenerationError("Model outcome and usage reconciliation are uncertain; do not retry.") from None
        raise CatalogGenerationError("Model request or usage is uncertain; do not retry automatically.") from None
    # Checkpoint the original structured proposal before any field validation.
    # Even a storage failure must not prevent settlement of a billed request.
    archive_failed=False
    try:
        archive.save_proposal(request,result,usage,request_key,getattr(model,"generation_deployment",None))
    except Exception:
        archive_failed=True
    try:
        # Record the actual cost even when it exceeded the reserve. The real
        # SQL procedure then disables future sponsored submissions.
        ledger.finalize(workspace_id=workspace_id, reservation_id=reservation_id,
                        outcome="settled", actual_microusd=actual)
    except Exception:
        raise CatalogGenerationError("Generation completed but usage reconciliation failed; do not retry.") from None
    if archive_failed:
        raise CatalogGenerationError("Generation was billed but its private checkpoint failed; do not retry.")
    # Reconciliation is entirely local; save the diagnostics before returning
    # a draft, including the reason if an unsupported candidate was omitted.
    try:
        draft=evaluate_with_coverage(request,result)
    except Exception:
        try:
            archive.save_validation({"schema_version":SCHEMA_VERSION,"version":COVERAGE_VALIDATOR_VERSION,"error_code":"validation_failed"})
        except Exception:
            pass
        raise CatalogValidationError("Local validation failed; replay the saved proposal.") from None
    try:
        archive.save_validation(draft.validation_report)
    except Exception:
        raise CatalogGenerationError("The private validation report could not be saved; replay the saved proposal.") from None
    if not draft.products and (result.products or result.more_products):
        raise CatalogValidationError("No grounded product draft could be saved; inspect the private validation report.")
    return draft
