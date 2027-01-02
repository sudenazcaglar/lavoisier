"""Check the real browser entry point without cloud credentials or model calls."""
import unittest
from fastapi.testclient import TestClient
from backend.app.config import Settings
from backend.app.main import create_app


class WebTests(unittest.TestCase):
    def test_public_shell_does_not_unlock_private_routes(self):
        with TestClient(create_app(settings=Settings(environment="test"))) as client:
            result = client.get("/")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertEqual(result.headers["referrer-policy"], "no-referrer")
            self.assertIn("frame-ancestors 'none'", result.headers["content-security-policy"])
            self.assertIn("script-src 'self'", result.headers["content-security-policy"])
            self.assertIn('src="/assets/app.js"', result.text)
            self.assertIn('href="/assets/app.css"', result.text)
            for name in ("app.js", "app.css"):
                self.assertEqual(client.get("/assets/" + name).status_code, 200)
            self.assertEqual(client.get("/api/access/session").status_code, 503)
            self.assertEqual(client.get("/api/products").status_code, 503)
            self.assertEqual(client.get("/api/photos").status_code, 503)

    def test_no_server_side_invitation_redemption(self):
        with TestClient(create_app(settings=Settings(environment="test"))) as client:
            result = client.get("/?invite=synthetic-test-code")
            self.assertEqual(result.status_code, 200)
            self.assertNotIn("synthetic-test-code", result.text)
            self.assertEqual(client.get("/api/access/invite").status_code, 405)
