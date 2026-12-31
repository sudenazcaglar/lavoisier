"""Internal metered generation boundary, not an HTTP endpoint.

A trusted worker will supply an Azure SQL-backed ledger and an owner-approved
quote. No provider request is allowed without a durable reservation. No live
pricing assumptions, trial approvals, or automatic retries are defined here.
"""

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from .catalog_extraction import (
    CatalogDraft, CatalogRequest, CatalogResponse, reconcile_catalog_response,
)

_MICROUSD_DIVISOR = 1_000_000


class CatalogGenerationError(RuntimeError):
    """Safe error for a denied or uncertain metered operation."""


class Usage(Protocol):
    input_tokens: int
    output_tokens: int


class CatalogModel(Protocol):
    def generate_structured(self, messages: list[dict[str, Any]], response_model: type[CatalogResponse],
                            *, max_completion_tokens: int) -> tuple[CatalogResponse, Usage]: ...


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


def generate_catalog(
    request: CatalogRequest, *, workspace_id: UUID, grant_id: UUID, request_key: UUID,
    ledger: QuotaLedger, model: CatalogModel, approved_quote: GenerationQuote | None = None,
) -> CatalogDraft:
    """Produce catalog review drafts, with one metered model request at most."""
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
        result, usage = model.generate_structured(request.messages, CatalogResponse,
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
    try:
        # Record the actual cost even when it exceeded the reserve. The real
        # SQL procedure then disables future sponsored submissions.
        ledger.finalize(workspace_id=workspace_id, reservation_id=reservation_id,
                        outcome="settled", actual_microusd=actual)
    except Exception:
        raise CatalogGenerationError("Generation completed but usage reconciliation failed; do not retry.") from None
    # Evidence validation can reject the result, but never erase its cost.
    return reconcile_catalog_response(request, result)
