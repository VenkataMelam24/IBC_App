from datetime import timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

from carting.models import Cart
from inventory.models import Product, Vendor, VendorProductPrice
from purchases.models import PurchaseOrder

from . import oauth
from .models import ConnectorToken, OAuthAuthorization

BASE = "http://testserver"


@override_settings(MCP_PUBLIC_BASE_URL=BASE)
class ConnectorOAuthTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        self.client.force_login(self.user)
        self.oauth_client = OAuthClientInformationFull(
            client_id="claude-test", client_name="Claude", redirect_uris=["https://claude.ai/api/mcp/auth_callback"],
            token_endpoint_auth_method="none",
        )
        oauth._register_client(self.oauth_client)

    def start(self):
        params = AuthorizationParams(
            state="s1", scopes=["inventera"], code_challenge="c" * 43,
            redirect_uri="https://claude.ai/api/mcp/auth_callback", redirect_uri_provided_explicitly=True,
            resource=f"{BASE}/mcp",
        )
        url = oauth._start_authorization(self.oauth_client, params)
        return parse_qs(urlparse(url).query)["request"][0]

    def test_allow_gives_code_that_trades_for_working_tokens(self):
        request_id = self.start()
        page = self.client.get("/connector/consent/", {"request": request_id})
        self.assertContains(page, "Claude")
        response = self.client.post("/connector/consent/", {"request": request_id, "decision": "allow"})
        redirect = urlparse(response["Location"])
        self.assertEqual(redirect.netloc, "claude.ai")
        query = parse_qs(redirect.query)
        self.assertEqual(query["state"], ["s1"])

        code = oauth._load_code(self.oauth_client, query["code"][0])
        tokens = oauth._exchange_code(self.oauth_client, code)
        self.assertEqual(oauth.user_for_access_token(tokens.access_token), self.user)
        with self.assertRaises(Exception):  # one-time code
            oauth._exchange_code(self.oauth_client, code)

        refreshed = oauth._exchange_refresh(self.oauth_client, oauth._load_refresh(self.oauth_client, tokens.refresh_token), [])
        self.assertIsNone(oauth.user_for_access_token(tokens.access_token))  # rotated out
        self.assertEqual(oauth.user_for_access_token(refreshed.access_token), self.user)

    def test_deny_and_expired_requests(self):
        request_id = self.start()
        response = self.client.post("/connector/consent/", {"request": request_id, "decision": "deny"})
        self.assertIn("error=access_denied", response["Location"])
        self.assertEqual(self.client.get("/connector/consent/", {"request": request_id}).status_code, 400)

        expired = self.start()
        OAuthAuthorization.objects.filter(pk=expired).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get("/connector/consent/", {"request": expired}).status_code, 400)
        self.assertEqual(self.client.get("/connector/consent/", {"request": "not-a-uuid"}).status_code, 400)

    def test_consent_needs_login_and_inactive_users_lose_access(self):
        request_id = self.start()
        self.client.logout()
        response = self.client.get("/connector/consent/", {"request": request_id})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

        self.client.force_login(self.user)
        response = self.client.post("/connector/consent/", {"request": request_id, "decision": "allow"})
        code = oauth._load_code(self.oauth_client, parse_qs(urlparse(response["Location"]).query)["code"][0])
        tokens = oauth._exchange_code(self.oauth_client, code)
        self.user.is_active = False
        self.user.save()
        self.assertIsNone(oauth.user_for_access_token(tokens.access_token))

    def test_admin_revoke_stops_token(self):
        token = oauth._issue_tokens(self.user, "claude-test", ["inventera"], None)
        ConnectorToken.objects.update(revoked_at=timezone.now())
        self.assertIsNone(oauth.user_for_access_token(token.access_token))


class ConnectorToolTests(TestCase):
    def setUp(self):
        from . import server

        self.server = server
        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        vendor = Vendor.objects.create(name="kittu", email="v@example.com", whatsapp_number="1")
        product = Product.objects.create(product_name="rice", display_name="Rice bag 10kg", pack_type="bag", quantity_per_pack=Decimal("10"), quantity_unit="kg")
        VendorProductPrice.objects.create(vendor=vendor, product=product, price=Decimal("10.00"))
        server._current_user = lambda: self.user

    def call(self, name, **arguments):
        # The sync function behind the async tool (the async wrapper runs it in Django's sync thread).
        tool = self.server.mcp._tool_manager.get_tool(name)
        return tool.fn.__wrapped__(**arguments)

    def test_cart_to_purchase_order(self):
        added = self.call("add_to_cart", product="rice", vendor="kittu", packs=3)
        self.assertEqual(added["packs_in_cart"], 3)
        self.call("set_cart_quantity", product="Rice bag 10kg", vendor="kittu", packs=2)
        created = self.call("create_purchase_order", vendor="kittu")
        self.assertEqual(created["created"]["total"], "20.00")
        self.assertEqual(PurchaseOrder.objects.get().items.get().quantity, 2)
        self.assertTrue(self.call("get_cart")["empty"])
        self.assertFalse(Cart.objects.get().items.exists())

    def test_unknown_product_is_a_clear_error(self):
        from mcp.server.fastmcp.exceptions import ToolError

        with self.assertRaisesRegex(ToolError, "No product matches"):
            self.call("add_to_cart", product="chicken", vendor="kittu")


@override_settings(MCP_PUBLIC_BASE_URL="https://inventera.example.com")
class ConnectorPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        self.other = get_user_model().objects.create_user("other@inventera.test", "other@inventera.test", "pw-12345!")
        client_info = OAuthClientInformationFull(
            client_id="claude-ai", client_name="Claude", redirect_uris=["https://claude.ai/api/mcp/auth_callback"],
            token_endpoint_auth_method="none",
        )
        oauth._register_client(client_info)
        self.mine = oauth._issue_tokens(self.user, "claude-ai", ["inventera"], None)
        self.theirs = oauth._issue_tokens(self.other, "claude-ai", ["inventera"], None)
        self.client.force_login(self.user)

    def test_page_shows_url_and_connected_apps(self):
        page = self.client.get("/connector/")
        self.assertContains(page, "https://inventera.example.com/mcp")
        self.assertNotContains(page, "only works on this computer")
        self.assertContains(page, "Disconnect")

    def test_disconnect_only_affects_own_tokens(self):
        self.client.post("/connector/disconnect/claude-ai/")
        self.assertIsNone(oauth.user_for_access_token(self.mine.access_token))
        self.assertEqual(oauth.user_for_access_token(self.theirs.access_token), self.other)
        self.assertContains(self.client.get("/connector/"), "No app is connected yet.")

    @override_settings(MCP_PUBLIC_BASE_URL="http://localhost:8010")
    def test_local_address_warning(self):
        self.assertContains(self.client.get("/connector/"), "only works on this computer")


class ProductSearchTests(TestCase):
    def test_plurals_and_word_order(self):
        from . import server

        Product.objects.create(product_name="rice", display_name="Rice bag 10kg", pack_type="bag", quantity_per_pack=Decimal("10"), quantity_unit="kg")
        search = server.mcp._tool_manager.get_tool("search_products").fn.__wrapped__
        for query in ["rice bags", "bags of rice", "10kg rice", "Rice bag"]:
            self.assertEqual([p["name"] for p in search(query=query)["products"]], ["Rice bag 10kg"], query)
        self.assertEqual(server._find_product("rice bags").display_name, "Rice bag 10kg")
        self.assertEqual(search(query="chicken")["products"], [])
