"""Critical configuration and secret-handling checks."""

import asyncio
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from backend.app.config import load_settings
from backend.app.main import create_app


class ConfigurationTests(unittest.TestCase):
    def test_production_ignores_dotenv_and_requires_a_key(self):
        with tempfile.TemporaryDirectory() as directory:
            local_file = Path(directory) / ".env"
            local_file.write_text(f"LAVOISIER_SESSION_SIGNING_KEY={secrets.token_urlsafe(32)}\n")
            with patch.dict(os.environ, {"LAVOISIER_ENVIRONMENT": "production"}, clear=True):
                with self.assertRaises(ValidationError):
                    load_settings(local_env_file=local_file)

    def test_environment_overrides_development_file(self):
        with tempfile.TemporaryDirectory() as directory:
            local_file = Path(directory) / ".env"
            local_file.write_text("LAVOISIER_GITHUB_OAUTH_CLIENT_ID=local-id\n")
            with patch.dict(os.environ, {
                "LAVOISIER_GITHUB_OAUTH_CLIENT_ID": "environment-id",
                "LAVOISIER_GITHUB_OAUTH_CLIENT_SECRET": secrets.token_urlsafe(32),
            }, clear=True):
                self.assertEqual(load_settings(local_env_file=local_file).github_oauth_client_id, "environment-id")

    def test_dotenv_cannot_choose_deployment_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            local_file = Path(directory) / ".env"
            local_file.write_text("LAVOISIER_ENVIRONMENT=production\n")
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(load_settings(local_env_file=local_file).environment, "development")

    def test_partial_oauth_configuration_is_rejected(self):
        with patch.dict(os.environ, {"LAVOISIER_ENVIRONMENT": "test", "LAVOISIER_GITHUB_OAUTH_CLIENT_ID": "example-id"}, clear=True):
            with self.assertRaises(ValidationError):
                load_settings()

    def test_short_key_is_rejected_without_echoing_secret(self):
        short_key = secrets.token_urlsafe(8)
        with patch.dict(os.environ, {"LAVOISIER_ENVIRONMENT": "production", "LAVOISIER_SESSION_SIGNING_KEY": short_key}, clear=True):
            with self.assertRaises(ValidationError) as caught:
                load_settings()
            self.assertNotIn(short_key, str(caught.exception))

    def test_secret_is_masked_and_not_returned_by_health_endpoint(self):
        key = secrets.token_urlsafe(32)
        with patch.dict(os.environ, {"LAVOISIER_ENVIRONMENT": "production", "LAVOISIER_SESSION_SIGNING_KEY": key}, clear=True):
            settings = load_settings()
            self.assertNotIn(key, repr(settings))
            self.assertNotIn(key, settings.model_dump_json())
            async def check_health():
                app = create_app()
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        response = await client.get("/health")
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json(), {"status": "ok"})
                        self.assertNotIn(key, response.text)

            asyncio.run(check_health())


if __name__ == "__main__":
    unittest.main()
