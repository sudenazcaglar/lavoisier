"""Explicit, one-shot owner test limits. No Azure calls or embedded prices."""

import json
from dataclasses import dataclass
from uuid import UUID

from .catalog_extraction import CatalogRequest, MAX_COMPLETION_TOKENS
from .catalog_generation import GenerationQuote, CatalogGenerationError
from .catalog_proposals import CatalogProposal
from .catalog_sources import PreparedSource, SourceValidationError

# Stable IDs are deliberately not regenerated on retry or in a new month.
# They identify an internal test record, not a credential or access token.
WORKSPACE_ID = UUID("39bb48ed-0145-4fc5-bdb8-ebb1d23594c7")
GRANT_ID = UUID("e1da1ef3-75d0-4bc1-abad-1452a9d78fe8")
COST_CAP_MICROUSD = 100_000
REQUEST_CAP = 2
PRODUCT_CAP = 3
PDF_PAGE_CAP = 1

# For the pinned GPT-4.1-mini multimodal deployment only. Reserve far more than
# the bounded wire text/schema and one normalized (<=1600px edge) image need.
# Never count the image's base64 bytes as text tokens. The margin also covers
# message framing/schema handling. This is a conservative estimate, not an
# Azure invoice guarantee; actual usage is reconciled by the SQL ledger.
INPUT_TOKEN_CEILING = 160_000
MAX_TEXT_AND_SCHEMA_BYTES = 130_000


@dataclass(frozen=True)
class OwnerTestPlan:
    input_rate_microusd_per_million: int
    output_rate_microusd_per_million: int
    pdf_page_rate_microusd: int

    def __post_init__(self):
        if type(self.pdf_page_rate_microusd) is not int or self.pdf_page_rate_microusd <= 0:
            raise CatalogGenerationError("An explicitly checked PDF rate is required.")
        if self.upper_bound_microusd > COST_CAP_MICROUSD:
            raise CatalogGenerationError("The approved test budget cannot cover the conservative reservation.")

    @property
    def generation_quote(self):
        return GenerationQuote(self.input_rate_microusd_per_million,
                               self.output_rate_microusd_per_million, INPUT_TOKEN_CEILING)

    @property
    def upper_bound_microusd(self):
        return self.generation_quote.cost(INPUT_TOKEN_CEILING, MAX_COMPLETION_TOKENS) + self.pdf_page_rate_microusd

    def check_sources(self, sources: list[PreparedSource]):
        if not 1 <= len(sources) <= 3:
            raise SourceValidationError("The owner test accepts one to three files.")
        pdfs = [source for source in sources if source.kind == "pdf"]
        photos = [source for source in sources if source.kind == "photo"]
        texts = [source for source in sources if source.kind in ("text", "spreadsheet")]
        if (len(pdfs) != 1 or pdfs[0].pdf is None or pdfs[0].pdf_pages != PDF_PAGE_CAP
                or len(photos) > 1 or len(texts) > 1
                or len(pdfs) + len(photos) + len(texts) != len(sources)):
            raise SourceValidationError("Supply one single-page PDF, optionally one photo and one spreadsheet or text file.")

    def check_request(self, request: CatalogRequest):
        if not 1 <= request.product_limit <= PRODUCT_CAP or request.max_completion_tokens != MAX_COMPLETION_TOKENS:
            raise CatalogGenerationError("The owner test request exceeds its approved limits.")
        # Count UTF-8 bytes including JSON escapes and the complete schema; only
        # remove the image data URI from this byte bound. Allow a separate,
        # generous image/framing margin in the fixed token ceiling.
        image_count = 0
        messages = []
        for message in request.messages:
            if isinstance(message["content"], str):
                messages.append(message)
                continue
            parts = []
            for part in message["content"]:
                if part.get("type") == "image_url":
                    image_count += 1
                    parts.append({"type": "image_url", "image_url": {"detail": "high"}})
                elif part.get("type") == "text":
                    parts.append(part)
                else:
                    raise CatalogGenerationError("Unexpected test request content.")
            messages.append({**message, "content": parts})
        size = len(json.dumps({"messages": messages, "schema": CatalogProposal.model_json_schema()},
                              ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if image_count > 1 or size > MAX_TEXT_AND_SCHEMA_BYTES:
            raise CatalogGenerationError("The owner test request exceeds its conservative input bound.")
