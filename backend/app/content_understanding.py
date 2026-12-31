"""Content Understanding document layout extraction on the existing Foundry account.

Submit once, persist the provider operation ID, then poll that operation. No
automatic analysis retries or separate Azure service/model provisioning.
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from azure.core.credentials import TokenCredential
from azure.identity import AzureCliCredential, ManagedIdentityCredential

from .config import Settings

_API_VERSION = "2025-11-01"
_SCOPE = "https://cognitiveservices.azure.com/.default"
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 20


class DocumentAnalysisError(RuntimeError):
    """Safe error without document contents, tokens, or provider response bodies."""


@dataclass(frozen=True)
class DocumentLayout:
    # Preserve the source pages and layout details for later evidence linking.
    contents: tuple[dict[str, Any], ...]
    usage: dict[str, Any] | None

    @property
    def markdown(self) -> str:
        return "\n\n".join(content["markdown"] for content in self.contents)


class ContentUnderstandingClient:
    def __init__(self, settings: Settings, *, credential: TokenCredential | None = None,
                 transport: httpx.BaseTransport | None = None):
        if not settings.azure_openai_endpoint:
            raise DocumentAnalysisError("Foundry is not configured.")
        # Both capabilities share the same Foundry account and custom subdomain.
        account = urlsplit(settings.azure_openai_endpoint).netloc.split(".")[0]
        self._credential = credential or (
            ManagedIdentityCredential(client_id=str(settings.azure_runtime_client_id))
            if settings.environment == "production" else AzureCliCredential()
        )
        self._http = httpx.Client(
            base_url=f"https://{account}.cognitiveservices.azure.com/contentunderstanding/",
            timeout=60.0, follow_redirects=False, transport=transport,
        )

    def __enter__(self) -> "ContentUnderstandingClient":
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()
        self._credential.close()

    def _request(self, method: str, path: str, *, expected: int,
                 params: dict[str, Any] | None = None, content: bytes | None = None) -> dict[str, Any]:
        try:
            token = self._credential.get_token(_SCOPE).token
            headers = {"Authorization": f"Bearer {token}"}
            if content is not None:
                headers["Content-Type"] = "application/pdf"
            response = self._http.request(
                method, path, params={"api-version": _API_VERSION, **(params or {})},
                headers=headers, content=content,
            )
        except Exception:
            raise DocumentAnalysisError("Could not authenticate or connect to Content Understanding.") from None
        if response.status_code != expected:
            raise DocumentAnalysisError(f"Document analysis request failed (HTTP {response.status_code}).")
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except ValueError:
            raise DocumentAnalysisError("Invalid Content Understanding response.") from None

    def submit_pdf(self, document: bytes, *, page_count: int) -> str:
        """Page count must be verified by the caller before reserving usage."""
        if not isinstance(document, bytes) or not document.startswith(b"%PDF-") or len(document) > MAX_PDF_BYTES:
            raise ValueError("A PDF of at most 10 MiB is required.")
        if type(page_count) is not int or not 1 <= page_count <= MAX_PDF_PAGES:
            raise ValueError("An explicitly bounded PDF page count is required.")
        result = self._request(
            "POST", "analyzers/prebuilt-layout:analyzeBinary", expected=202,
            params={"range": f"1-{page_count}" if page_count > 1 else "1"},
            content=document,
        )
        try:
            # Use the same trusted host for polling, not an arbitrary response URL.
            return str(UUID(result["id"]))
        except (KeyError, ValueError, TypeError, AttributeError):
            raise DocumentAnalysisError("Analysis accepted without a valid operation ID; do not resubmit automatically.") from None

    def get_result(self, operation_id: str) -> DocumentLayout | None:
        operation_id = str(UUID(operation_id))
        data = self._request("GET", f"analyzerResults/{operation_id}", expected=200)
        if data.get("status") in ("NotStarted", "Running"):
            return None
        if data.get("status") != "Succeeded":
            raise DocumentAnalysisError("The document analysis did not succeed.")
        try:
            result = data["result"]
            contents = result["contents"]
            if not isinstance(contents, list) or not contents:
                raise ValueError
            if any(c.get("kind") != "document" or not isinstance(c.get("markdown"), str) for c in contents):
                raise ValueError
            usage = result.get("usage", data.get("usage"))
            if usage is not None and not isinstance(usage, dict):
                raise ValueError
            return DocumentLayout(tuple(contents), usage)
        except (KeyError, ValueError, TypeError, AttributeError):
            raise DocumentAnalysisError("The document layout result was invalid.") from None
