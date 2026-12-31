"""Test request limits, keyless authentication, and model response validation."""

import json
import unittest

import httpx
from azure.core.credentials import AccessToken
from pydantic import BaseModel, ConfigDict, ValidationError

from backend.app.config import Settings
from backend.app.foundry import EMBEDDING_DIMENSIONS, FoundryClient, FoundryError


class Color(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color: str


class Credential:
    def get_token(self, *scopes, **kwargs):
        assert scopes == ("https://cognitiveservices.azure.com/.default",)
        return AccessToken("test-token", 9999999999)

    def close(self):
        pass


class FoundryTests(unittest.TestCase):
    def client(self, handler):
        settings = Settings(environment="test", azure_openai_endpoint="https://example.openai.azure.com/")
        return FoundryClient(settings, credential=Credential(), transport=httpx.MockTransport(handler))

    def test_structured_result_uses_stable_deployment_and_token_limit(self):
        def handler(request):
            self.assertEqual(request.url.path, "/openai/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer test-token")
            body = json.loads(request.content)
            self.assertEqual(body["model"], "catalog-generation")
            self.assertEqual(body["max_completion_tokens"], 64)
            self.assertTrue(body["response_format"]["json_schema"]["strict"])
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"color":"blue"}'}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            })
        with self.client(handler) as client:
            result, usage = client.generate_structured([{"role": "user", "content": "Blue mug"}],
                                                      Color, max_completion_tokens=64)
            self.assertEqual(result.color, "blue")
            self.assertEqual((usage.input_tokens, usage.output_tokens), (20, 5))
            with self.assertRaises(ValueError):
                client.generate_structured([], Color, max_completion_tokens=4097)

    def test_provider_errors_are_not_retried_or_exposed(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(429, json={"error": "sensitive prompt"})
        with self.client(handler) as client:
            with self.assertRaises(FoundryError) as caught:
                client.embed(["mug"])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("sensitive prompt", str(caught.exception))

    def test_embeddings_validate_order_and_dimensions(self):
        def handler(request):
            self.assertEqual(json.loads(request.content)["model"], "catalog-embedding")
            return httpx.Response(200, json={
                "data": [{"index": 1, "embedding": [0.5] * EMBEDDING_DIMENSIONS},
                         {"index": 0, "embedding": [0.25] * EMBEDDING_DIMENSIONS}],
                "usage": {"prompt_tokens": 8},
            })
        with self.client(handler) as client:
            vectors, usage = client.embed(["mug", "chair"])
            self.assertEqual([v[0] for v in vectors], [0.25, 0.5])
            self.assertEqual(usage.input_tokens, 8)

    def test_non_azure_endpoint_is_rejected(self):
        with self.assertRaises(ValidationError):
            Settings(environment="test", azure_openai_endpoint="https://example.com/")
