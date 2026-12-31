"""Critical document analysis request limits and polling behavior."""

import unittest
import httpx
from azure.core.credentials import AccessToken

from backend.app.config import Settings
from backend.app.content_understanding import ContentUnderstandingClient, DocumentAnalysisError

_OPERATION = "ae2df219-6502-4fca-b274-b312cb57ba63"


class Credential:
    def get_token(self, *scopes, **kwargs):
        assert scopes == ("https://cognitiveservices.azure.com/.default",)
        return AccessToken("test-token", 9999999999)

    def close(self):
        pass


class ContentUnderstandingTests(unittest.TestCase):
    def client(self, handler):
        settings = Settings(environment="test", azure_openai_endpoint="https://example.openai.azure.com/")
        return ContentUnderstandingClient(settings, credential=Credential(), transport=httpx.MockTransport(handler))

    def test_submit_once_and_poll_existing_operation(self):
        requests = []
        def handler(request):
            requests.append(request)
            self.assertEqual(request.url.host, "example.cognitiveservices.azure.com")
            self.assertEqual(request.headers["authorization"], "Bearer test-token")
            self.assertEqual(request.url.params["api-version"], "2025-11-01")
            if request.method == "POST":
                self.assertEqual(request.url.path, "/contentunderstanding/analyzers/prebuilt-layout:analyzeBinary")
                self.assertEqual(request.url.params["range"], "1-2")
                self.assertEqual(request.content, b"%PDF-test")
                return httpx.Response(202, json={"id": _OPERATION, "status": "NotStarted"})
            self.assertEqual(request.url.path, f"/contentunderstanding/analyzerResults/{_OPERATION}")
            if len(requests) == 2:
                return httpx.Response(200, json={"status": "Running"})
            return httpx.Response(200, json={
                "status": "Succeeded",
                "result": {"contents": [
                    {"kind": "document", "markdown": "SKU: MUG-001", "startPageNumber": 1, "endPageNumber": 2}
                ], "usage": {"documentPagesStandard": 2}},
            })
        with self.client(handler) as client:
            operation = client.submit_pdf(b"%PDF-test", page_count=2)
            self.assertEqual(operation, _OPERATION)
            self.assertIsNone(client.get_result(operation))
            result = client.get_result(operation)
            self.assertEqual(result.markdown, "SKU: MUG-001")
            self.assertEqual(result.contents[0]["startPageNumber"], 1)
            self.assertEqual(result.usage["documentPagesStandard"], 2)
        self.assertEqual([r.method for r in requests], ["POST", "GET", "GET"])

    def test_reject_invalid_pdf_and_page_count_before_network_access(self):
        def handler(_):
            self.fail("Invalid input must not reach Azure.")
        with self.client(handler) as client:
            with self.assertRaises(ValueError):
                client.submit_pdf(b"not a PDF", page_count=1)
            with self.assertRaises(ValueError):
                client.submit_pdf(b"%PDF-test", page_count=21)

    def test_failed_submission_is_not_retried(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(503, json={"error": "private document text"})
        with self.client(handler) as client:
            with self.assertRaises(DocumentAnalysisError) as caught:
                client.submit_pdf(b"%PDF-test", page_count=1)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("private document text", str(caught.exception))
