from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings

from carting.models import Cart, CartItem
from inventory.models import Product, Vendor, VendorProductPrice
from purchases.cart_orders import create_po_from_cart
from purchases.models import PurchaseOrder
from purchases.workflows import finish_closed_po

from . import services
from .models import StockMovement


class StockTestBase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chef@ibc.test", "chef@ibc.test", "pw-12345!")
        self.vendor = Vendor.objects.create(name="kittu", email="orders@kittu.example", whatsapp_number="1")
        self.rice = Product.objects.create(
            product_name="rice", display_name="Rice bag 10kg", pack_type="bag", quantity_per_pack=Decimal("10"), quantity_unit="kg",
            stock_min=Decimal("2"), stock_reorder_point=Decimal("4"), stock_max=Decimal("10"),
        )
        VendorProductPrice.objects.create(vendor=self.vendor, product=self.rice, price=Decimal("20.00"))


class StockTrackingTests(StockTestBase):
    def test_count_usage_waste_and_units_from_the_product(self):
        self.assertEqual(services.stock_status(self.rice, services.stock_level(self.rice)), services.NOT_COUNTED)
        opening = services.record_count(self.rice, 6, "pack", user=self.user)
        self.assertEqual(opening.kind, StockMovement.OPENING)
        services.record_usage(self.rice, 15, "kg", user=self.user)  # 1.5 bags
        services.record_usage(self.rice, "0.5", "bag", user=self.user, waste=True)
        self.assertEqual(services.stock_level(self.rice), Decimal("4.00"))
        self.assertEqual(services.describe_packs(self.rice, Decimal("4")), "4 bags (40 kg)")
        self.assertEqual(services.stock_status(self.rice, Decimal("4")), services.REORDER)
        self.assertEqual(services.suggested_packs(self.rice, Decimal("4")), 6)  # up to the max of 10
        corrected = services.record_count(self.rice, 30, "kg", user=self.user)
        self.assertEqual((corrected.kind, corrected.quantity, corrected.balance_after), (StockMovement.COUNT, Decimal("-1.00"), Decimal("3.00")))
        with self.assertRaises(services.StockError):
            services.record_usage(self.rice, 1, "litre")

    def test_limits_are_set_with_the_product(self):
        from inventory.forms import ProductForm
        from inventory.stock_limits import stock_limits_error

        self.assertIsNotNone(stock_limits_error(Decimal("5"), Decimal("3"), Decimal("10")))  # reorder below minimum
        self.assertIsNotNone(stock_limits_error(Decimal("2"), Decimal("4"), Decimal("3")))  # max below reorder
        self.assertIsNone(stock_limits_error(None, None, None))
        data = {"product_name": "oil", "pack_type": "tin", "quantity_per_pack": "15", "quantity_unit": "l",
                "display_name": "Oil tin 15l", "stock_min": "1", "stock_reorder_point": "2", "stock_max": "1", "is_active": "on"}
        form = ProductForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn("stock_max", form.errors)
        data["stock_max"] = "6"
        form = ProductForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        oil = form.save()
        self.assertEqual((oil.stock_min, oil.stock_reorder_point, oil.stock_max), (Decimal("1.00"), Decimal("2.00"), Decimal("6.00")))

    def test_low_stock_goes_into_the_cart(self):
        services.record_count(self.rice, 1, user=self.user)
        added, skipped = services.add_suggestions_to_cart(self.user)
        self.assertEqual((added[0]["packs"], skipped), (9, []))
        services.add_suggestions_to_cart(self.user)  # never doubles up
        self.assertEqual(CartItem.objects.get().quantity, 9)

    def test_closed_po_adds_stock_once(self):
        services.record_count(self.rice, 1, user=self.user)
        cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(cart=cart, product=self.rice, vendor=self.vendor, quantity=5, unit_price=Decimal("20.00"))
        po = create_po_from_cart(self.user, self.vendor.pk)
        po.status = PurchaseOrder.STATUS_CLOSED
        po.save()
        finish_closed_po(po)
        finish_closed_po(po)
        self.assertEqual(services.stock_level(self.rice), Decimal("6.00"))
        self.assertEqual(StockMovement.objects.filter(kind=StockMovement.DELIVERY).count(), 1)

    def test_stock_page_and_actions(self):
        self.client.force_login(self.user)
        page = self.client.get("/stock/")
        self.assertContains(page, "Not counted yet")
        self.client.post(f"/stock/{self.rice.pk}/record/", {"action": "count", "amount": "3", "unit": "pack"})
        self.client.post(f"/stock/{self.rice.pk}/record/", {"action": "usage", "amount": "10", "unit": "kg"})
        self.assertContains(self.client.get("/stock/?show=order"), "Order now")  # 2 bags left, reorder at 4
        self.assertContains(self.client.get(f"/stock/{self.rice.pk}/"), "Opening stock")
        response = self.client.post("/stock/order/")
        self.assertRedirects(response, "/cart/", fetch_redirect_response=False)


@override_settings(PO_EMAIL_CC=["theindianbiryanicompany@gmail.com"], PO_EMAIL_REDIRECT_TO="")
class PurchaseOrderEmailTests(StockTestBase):
    def make_po(self):
        cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(cart=cart, product=self.rice, vendor=self.vendor, quantity=3, unit_price=Decimal("20.00"))
        return create_po_from_cart(self.user, self.vendor.pk)

    def test_new_po_is_emailed_to_vendor_with_copy_to_ibc_and_no_prices(self):
        po = self.make_po()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual((message.to, message.cc), (["orders@kittu.example"], ["theindianbiryanicompany@gmail.com"]))
        self.assertIn("Rice bag 10kg: 3 bags of 10 kg", message.body)
        for price_text in ("20.00", "60.00", "eur", "€", "price", "total"):
            self.assertNotIn(price_text, message.body.lower())
        name, pdf, kind = message.attachments[0]
        self.assertEqual((name, kind), (f"{po.po_number}.pdf", "application/pdf"))
        self.assertNotIn(b"20.00", pdf)
        self.assertNotIn(b"60.00", pdf)
        po.refresh_from_db()
        self.assertIsNotNone(po.vendor_emailed_at)

    def test_failed_email_keeps_the_po_and_can_be_resent(self):
        self.vendor.email = ""
        self.vendor.save()
        po = self.make_po()
        self.assertEqual(len(mail.outbox), 0)
        po.refresh_from_db()
        self.assertIn("no email address", po.vendor_email_error)
        self.vendor.email = "orders@kittu.example"
        self.vendor.save()
        self.client.force_login(self.user)
        self.client.post(f"/po/{po.pk}/email/")
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(PO_EMAIL_REDIRECT_TO="theindianbiryanicompany@gmail.com")
    def test_local_redirect_never_emails_the_vendor(self):
        self.make_po()
        message = mail.outbox[0]
        self.assertEqual((message.to, message.cc), (["theindianbiryanicompany@gmail.com"], []))
        self.assertIn("[TEST, for orders@kittu.example]", message.subject)


class OrderListTests(StockTestBase):
    def test_order_list_uses_ticked_products_and_edited_amounts(self):
        services.record_count(self.rice, 1, user=self.user)
        self.client.force_login(self.user)
        page = self.client.get("/stock/?show=order")
        self.assertContains(page, "Add selected to cart")
        self.assertContains(page, 'value="9"')  # suggestion up to max 10
        self.assertContains(page, "kittu")
        self.assertNotContains(self.client.get("/stock/"), "Add selected to cart")
        self.client.post("/stock/order/", {"selected": "1", "product": [str(self.rice.pk)], f"packs_{self.rice.pk}": "4"})
        self.assertEqual(CartItem.objects.get().quantity, 4)
        response = self.client.post("/stock/order/", {"selected": "1"}, follow=True)
        self.assertContains(response, "Tick at least one product")


class NoNegativeStockTests(StockTestBase):
    def test_usage_cannot_take_more_than_is_in_stock(self):
        with self.assertRaisesRegex(services.StockError, "not counted yet"):
            services.record_usage(self.rice, 1)
        services.record_count(self.rice, 2)
        services.record_usage(self.rice, 2)  # exactly what is there: fine, now 0
        with self.assertRaisesRegex(services.StockError, r"only 0 bags \(0 kg\) in stock"):
            services.record_usage(self.rice, 5, "kg", waste=True)
        self.assertEqual(services.stock_level(self.rice), Decimal("0.00"))

    def test_stock_page_shows_why(self):
        services.record_count(self.rice, 1)
        self.client.force_login(self.user)
        response = self.client.post(f"/stock/{self.rice.pk}/record/", {"action": "usage", "amount": "2", "unit": "pack"}, follow=True)
        self.assertContains(response, "Rice bag 10kg: only 1 bag (10 kg) in stock")
        self.assertEqual(services.stock_level(self.rice), Decimal("1.00"))


class UndoTests(StockTestBase):
    def test_undo_keeps_history_and_restores_stock(self):
        services.record_count(self.rice, 5, user=self.user)
        used = services.record_usage(self.rice, 2, user=self.user)
        undo = services.undo_movement(used, user=self.user)
        self.assertEqual((undo.kind, undo.quantity, undo.balance_after), (StockMovement.REVERSAL, Decimal("2.00"), Decimal("5.00")))
        self.assertEqual(StockMovement.objects.count(), 3)  # nothing deleted
        with self.assertRaisesRegex(services.StockError, "Already undone"):
            services.undo_movement(used)
        with self.assertRaisesRegex(services.StockError, "cannot be undone"):
            services.undo_movement(undo)

    def test_a_later_count_blocks_undo_of_earlier_entries(self):
        services.record_count(self.rice, 5, user=self.user)
        used = services.record_usage(self.rice, 1, user=self.user)
        services.record_count(self.rice, 4, user=self.user)
        self.assertIn("later count", services.undo_problem(used))

    def test_undo_cannot_make_stock_negative(self):
        count = services.record_count(self.rice, 3, user=self.user)
        services.record_usage(self.rice, 3, user=self.user)
        self.assertIn("negative", services.undo_problem(count))

    def test_screens_show_recent_changes_log_and_undo(self):
        services.record_count(self.rice, 5, user=self.user)
        used = services.record_usage(self.rice, 2, user=self.user)
        self.client.force_login(self.user)
        page = self.client.get("/stock/")
        self.assertContains(page, "Recent changes")
        self.assertContains(page, "Took out")
        self.assertContains(page, "Undo")
        self.assertContains(self.client.get("/stock/log/"), "Rice bag 10kg")
        response = self.client.post(f"/stock/movement/{used.pk}/undo/", {"next": "/stock/log/"}, follow=True)
        self.assertContains(response, "undone (used)")
        self.assertEqual(services.stock_level(self.rice), Decimal("5.00"))

    def test_voice_undo_last_change(self):
        from connector import server

        services.record_count(self.rice, 5, user=self.user)
        services.record_usage(self.rice, 2, user=self.user)
        tool = server.mcp._tool_manager.get_tool("undo_last_stock_change").fn.__wrapped__
        server_user = server._current_user
        server._current_user = lambda: self.user
        try:
            result = tool(product="rice")
        finally:
            server._current_user = server_user
        self.assertIn("Undone: used of 2 bags (20 kg)", result["say"])
        self.assertEqual(services.stock_level(self.rice), Decimal("5.00"))
