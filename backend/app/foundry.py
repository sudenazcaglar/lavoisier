"""Server-side, keyless Azure OpenAI model access.

No inference route is exposed to clients. Callers must enforce trial and product
quotas before invoking these methods. No automatic model request retries.
"""

import math
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx
from azure.core.credentials import TokenCredential
from azure.identity import AzureCliCredential, ManagedIdentityCredential
from pydantic import BaseModel, ValidationError

from .config import Settings

T = TypeVar("T", bound=BaseModel)
# Verified against the Lavoisier Foundry account using Entra ID.
_SCOPE = "https://ai.azure.com/.default"
EMBEDDING_DIMENSIONS = 1536


class FoundryError(RuntimeError):
    """Safe error without prompts, credentials, or provider response bodies."""


@dataclass(frozen=True)
class ModelUsage:
    input_tokens: int
    output_tokens: int
    model_id: str | None = None

    @classmethod
    def from_response(cls, response: dict[str, Any]) -> "ModelUsage":
        try:
            usage = response["usage"]
            input_tokens = usage["prompt_tokens"]
            output_tokens = usage.get("completion_tokens", 0)
            if any(type(x) is not int or x < 0 for x in (input_tokens, output_tokens)):
                raise ValueError
            model_id = response.get("model")
            if not isinstance(model_id, str) or len(model_id) > 160:
                model_id = None
            return cls(input_tokens, output_tokens, model_id)
        except (KeyError, AttributeError, TypeError, ValueError):
            raise FoundryError("Model usage could not be verified.") from None


class FoundryClient:
    def __init__(self, settings: Settings, *, credential: TokenCredential | None = None,
                 transport: httpx.BaseTransport | None = None):
        if not settings.azure_openai_endpoint:
            raise FoundryError("Azure OpenAI is not configured.")
        self._generation = settings.azure_generation_deployment
        self._embedding = settings.azure_embedding_deployment
        # Local developers use their Azure CLI session; hosted code uses only its
        # explicit managed identity, never a developer credential fallback.
        self._credential = credential or (
            ManagedIdentityCredential(client_id=str(settings.azure_runtime_client_id))
            if settings.environment == "production" else AzureCliCredential()
        )
        self._http = httpx.Client(
            base_url=settings.azure_openai_endpoint.rstrip("/") + "/openai/v1/",
            timeout=60.0,
            follow_redirects=False,
            transport=transport,
        )

    @property
    def generation_deployment(self) -> str:
        return self._generation

    def __enter__(self) -> "FoundryClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()
        self._credential.close()

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            token = self._credential.get_token(_SCOPE).token
            response = self._http.post(path, json=payload, headers={"Authorization": f"Bearer {token}"})
        except Exception:
            raise FoundryError("Could not authenticate or connect to the model service.") from None
        if not response.is_success:
            raise FoundryError(f"Model request failed (HTTP {response.status_code}).")
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except ValueError:
            raise FoundryError("Invalid model service response.") from None

    def generate_structured(self, messages: list[dict[str, Any]], response_model: type[T],
                            *, max_completion_tokens: int) -> tuple[T, ModelUsage]:
        if not 1 <= max_completion_tokens <= 4096:
            raise ValueError("An explicit bounded output token limit is required.")
        data = self._post("chat/completions", {
            "model": self._generation,
            "messages": messages,
            "temperature": 0,
            "max_completion_tokens": max_completion_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": response_model.__name__,
                    "strict": True,
                    "schema": response_model.model_json_schema(),
                },
            },
        })
        usage = ModelUsage.from_response(data)
        try:
            choice = data["choices"][0]
            message = choice["message"]
            if choice["finish_reason"] != "stop" or message.get("refusal"):
                raise ValueError
            result = response_model.model_validate_json(message["content"], strict=True)
        except (KeyError, IndexError, AttributeError, TypeError, ValueError, ValidationError):
            raise FoundryError("A complete, valid structured model result was not returned.") from None
        return result, usage

    def embed(self, texts: list[str]) -> tuple[list[list[float]], ModelUsage]:
        if not 1 <= len(texts) <= 16 or any(not isinstance(t, str) or not 1 <= len(t) <= 8000 for t in texts):
            raise ValueError("Embedding inputs must be bounded nonempty text.")
        data = self._post("embeddings", {
            "model": self._embedding,
            "input": texts,
            "dimensions": EMBEDDING_DIMENSIONS,
            "encoding_format": "float",
        })
        usage = ModelUsage.from_response(data)
        try:
            entries = sorted(data["data"], key=lambda item: item["index"])
            if [entry["index"] for entry in entries] != list(range(len(texts))):
                raise ValueError
            vectors = [entry["embedding"] for entry in entries]
            if any(not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSIONS
                   or any(type(x) not in (int, float) or not math.isfinite(x) for x in vector)
                   for vector in vectors):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise FoundryError("Invalid embedding response.") from None
        return vectors, usage
