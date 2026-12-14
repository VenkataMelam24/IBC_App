import json
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from inventory.models import Product

from . import recon, services
from .briefing import briefing_topics
from .models import StockMovement

BERLIN = ZoneInfo("Europe/Berlin")
MONDAY = datetime(2026, 12, 14, 10, 0, tzinfo=BERLIN)  # a Monday


def product(name, **limits):
    return Product.objects.create(product_name=name, display_name=name, pack_type="bag", quantity_per_pack=Decimal("10"), quantity_unit="kg", **limits)


def at(movement, when):
    StockMovement.objects.filter(pk=movement.pk).update(created_at=when)


@override_settings(RECON_STALE_DAYS=7, RECON_ITEMS_PER_SESSION=3)
class ReconListTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        self.never = product("Never counted")
        self.old = product("Counted long ago")
        self.busy = product("Used a lot")
        self.low = product("Near minimum", stock_min=Decimal("2"), stock_reorder_point=Decimal("4"))
        self.quiet = product("Counted and quiet")
        friday = MONDAY - timedelta(days=3)
        at(services.record_count(self.old, 5), MONDAY - timedelta(days=12))
        at(services.record_count(self.busy, 9), friday)
        at(services.record_usage(self.busy, 4), friday + timedelta(hours=2))
        at(services.record_count(self.low, 3), friday)
        at(services.record_count(self.quiet, 5), friday)

    def test_priority_order_and_reasons(self):
        items = recon.recon_items(now=MONDAY)
        self.assertEqual([i["product"].display_name for i in items], ["Never counted", "Counted long ago", "Used a lot", "Near minimum"])
        self.assertEqual(items[1]["reason"], "Not counted for 12 days")
        self.assertEqual(items[2]["reason"], "4 bags (40 kg) used since the last count")

    def test_counted_this_period_leaves_the_list_and_recon_gets_done(self):
        self.assertTrue(recon.recon_status(MONDAY)["due"])
        for p in (self.never, self.old, self.busy):
            at(services.record_count(p, 1), MONDAY)
        self.assertEqual([i["product"] for i in recon.recon_items(now=MONDAY)], [self.low])
        status = recon.recon_status(MONDAY)
        self.assertEqual((status["counted"], status["due"]), (3, False))  # target of 3 reached

    def test_periods_start_monday_and_friday(self):
        self.assertEqual(recon.period_start(MONDAY + timedelta(days=2)).date(), MONDAY.date())  # Wednesday -> Monday
        self.assertEqual(recon.period_start(MONDAY + timedelta(days=5)).date(), (MONDAY + timedelta(days=4)).date())  # Saturday -> Friday
        self.assertTrue(recon.is_recon_day(MONDAY))
        self.assertFalse(recon.is_recon_day(MONDAY + timedelta(days=1)))


class ReconScreensTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!", first_name="Ravi")
        self.rice = product("Rice bag 10kg", stock_min=Decimal("2"), stock_reorder_point=Decimal("4"), stock_max=Decimal("10"))
        self.client.force_login(self.user)

    def test_recon_page_banner_and_difference_message(self):
        self.assertContains(self.client.get("/stock/"), "Start recon")  # banner on other pages
        page = self.client.get("/stock/recon/")
        self.assertContains(page, "Never counted")
        self.assertNotContains(page, "Start recon")
        services.record_count(self.rice, 5)
        response = self.client.post(f"/stock/{self.rice.pk}/record/", {"action": "count", "amount": "3", "unit": "pack", "next": "/stock/recon/"}, follow=True)
        self.assertContains(response, "system had 5 bags (50 kg), so 2 bags (20 kg) less")

    def test_briefing_and_alexa_greeting(self):
        texts = [t["text"] for t in briefing_topics()]
        self.assertTrue(any("to count" in t for t in texts))
        services.record_count(self.rice, 1)
        topics = briefing_topics()
        self.assertTrue(any("Rice bag 10kg needs ordering" in t["text"] for t in topics), topics)

    @override_settings(ALEXA_SKILL_ID="skill", ALEXA_VERIFY_SIGNATURE=False)
    def test_alexa_says_the_important_topics_when_opened(self):
        from voice.models import AlexaDevice

        AlexaDevice.objects.create(device_id="dev", user=self.user)
        payload = {
            "session": {"sessionId": "s1", "application": {"applicationId": "skill"}},
            "context": {"System": {"application": {"applicationId": "skill"}, "device": {"deviceId": "dev"}, "user": {"userId": "amzn1.ask.account.X"}}},
            "request": {"type": "LaunchRequest", "timestamp": timezone.now().isoformat().replace("+00:00", "Z")},
        }
        speech = self.client.post("/alexa/skill", data=json.dumps(payload), content_type="application/json").json()["response"]["outputSpeech"]["text"]
        self.assertIn("Hi Ravi.", speech)
        self.assertIn("to count", speech)
        self.assertIn("start the recon", speech)
        self.assertEqual(AlexaDevice.objects.get().alexa_user_id, "amzn1.ask.account.X")

    def test_recon_tool_does_not_reveal_expected_stock(self):
        from connector import server

        services.record_count(self.rice, 7)
        StockMovement.objects.update(created_at=timezone.now() - timedelta(days=30))
        server_tool = server.mcp._tool_manager.get_tool("get_recon_items").fn.__wrapped__
        result = server_tool(count=5)
        self.assertEqual(result["items"][0]["product"], "Rice bag 10kg")
        self.assertNotIn("7", json.dumps(result["items"]))


@override_settings(ALEXA_CLIENT_ID="cid", ALEXA_CLIENT_SECRET="secret")
class ReconReminderTests(TestCase):
    def test_command_notifies_linked_alexa_accounts(self):
        from voice.models import AlexaDevice

        user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        AlexaDevice.objects.create(device_id="d1", user=user, alexa_user_id="amzn1.ask.account.A")
        AlexaDevice.objects.create(device_id="d2", user=None, alexa_user_id="amzn1.ask.account.B")  # not linked
        product("Never counted")
        calls = []

        class Response:
            def __init__(self, status, body):
                self.status_code, self._body, self.text = status, body, ""

            def json(self):
                return self._body

        def fake_post(url, **kwargs):
            calls.append((url, kwargs))
            return Response(200, {"access_token": "tok"}) if "o2/token" in url else Response(202, {})

        out = StringIO()
        with patch("voice.notify.httpx.post", side_effect=fake_post):
            call_command("send_recon_reminders", "--force", stdout=out)
        self.assertIn("sent to 1 of 1", out.getvalue())
        event = calls[1][1]["json"]
        self.assertEqual(event["event"]["name"], "AMAZON.MessageAlert.Activated")
        self.assertEqual(event["relevantAudience"]["payload"]["user"], "amzn1.ask.account.A")
        self.assertIn("/stages/development", calls[1][0])


@override_settings(RECON_TIME="18:30")
class ReconTimeTests(TestCase):
    def test_recon_time_is_monday_and_friday_evening(self):
        self.assertEqual(recon.recon_time_text(), "6:30 pm")
        self.assertFalse(recon.is_recon_time(MONDAY))  # 10:00
        self.assertTrue(recon.is_recon_time(MONDAY.replace(hour=18, minute=30)))
        self.assertFalse(recon.is_recon_time((MONDAY + timedelta(days=1)).replace(hour=19)))  # Tuesday
        product("Never counted")
        with patch("stock.recon.timezone.now", return_value=MONDAY):
            self.assertIn("Recon is today at 6:30 pm", briefing_topics()[0]["text"])
        with patch("stock.recon.timezone.now", return_value=MONDAY.replace(hour=19)):
            self.assertIn("It's recon time", briefing_topics()[0]["text"])

    @override_settings(ALEXA_CLIENT_ID="cid", ALEXA_CLIENT_SECRET="secret")
    def test_reminder_goes_once_after_six_thirty(self):
        from voice.models import AlexaDevice

        user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        AlexaDevice.objects.create(device_id="d1", user=user, alexa_user_id="amzn1.ask.account.A")
        product("Never counted")

        class Response:
            def __init__(self, url, **kwargs):
                self.status_code, self.text = (200 if "o2/token" in url else 202), ""

            def json(self):
                return {"access_token": "tok"}

        def run(when):
            out = StringIO()
            with patch("stock.recon.timezone.now", return_value=when), patch(
                "voice.management.commands.send_recon_reminders.timezone.now", return_value=when
            ), patch("voice.notify.httpx.post", side_effect=Response):
                call_command("send_recon_reminders", stdout=out)
            return out.getvalue()

        self.assertIn("not recon time", run(MONDAY))  # 10:00
        self.assertIn("sent to 1 of 1", run(MONDAY.replace(hour=18, minute=45)))
        self.assertIn("already sent today", run(MONDAY.replace(hour=19)))
