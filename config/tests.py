import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings

from config import blob_storage


class BlobStorageTests(SimpleTestCase):
    def test_save_open_delete_go_to_private_blob(self):
        calls = {}

        def put_blob(name, data, **kwargs):
            calls["put"] = (name, data, kwargs)
            return SimpleNamespace(pathname=name.replace(".pdf", "-AbC123.pdf"))

        storage = blob_storage.VercelBlobStorage()
        with patch.object(blob_storage.blob_sync, "put_blob", side_effect=put_blob), \
                patch.object(blob_storage.blob_sync, "get_blob", return_value=SimpleNamespace(body=b"%PDF")), \
                patch.object(blob_storage.blob_sync, "delete_blob") as delete_blob:
            name = storage.save("invoices/PO-1/invoice.pdf", ContentFile(b"%PDF data"))
            self.assertEqual(name, "invoices/PO-1/invoice-AbC123.pdf")
            self.assertEqual(calls["put"][2]["access"], "private")
            self.assertTrue(calls["put"][2]["add_random_suffix"])
            self.assertEqual(storage.open(name).read(), b"%PDF")
            storage.delete(name)
            delete_blob.assert_called_once_with(name)


class AsgiWithoutLifespanTests(SimpleTestCase):
    """Vercel may not send lifespan events: /mcp must still work, started on first request."""

    def test_mcp_starts_on_first_request(self):
        from config.asgi import application

        async def run():
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                unauthorized = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                metadata = await client.get("/.well-known/oauth-authorization-server")
                return unauthorized, metadata

        unauthorized, metadata = asyncio.run(run())
        self.assertEqual(unauthorized.status_code, 401)
        self.assertIn("resource_metadata", unauthorized.headers.get("www-authenticate", ""))
        self.assertEqual(metadata.status_code, 200)
        self.assertIn("token_endpoint", metadata.json())


@override_settings(CRON_SECRET="s3cret-value-123456")
class CronEndpointTests(TestCase):
    def test_needs_the_cron_secret(self):
        self.assertEqual(self.client.get("/cron/recon-reminders").status_code, 403)
        self.assertEqual(self.client.get("/cron/recon-reminders", HTTP_AUTHORIZATION="Bearer wrong").status_code, 403)
        response = self.client.get("/cron/recon-reminders", HTTP_AUTHORIZATION="Bearer s3cret-value-123456")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"No"))  # nothing to remind in an empty test DB
