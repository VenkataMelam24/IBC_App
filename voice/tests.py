import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from . import brain
from .models import AlexaConversation, AlexaDevice

SKILL = "amzn1.ask.skill.test"


def alexa(kind="LaunchRequest", intent=None, slot=None, device="dev-1", session="s-1", skill=SKILL, age=0):
    request = {"type": kind, "timestamp": (datetime.now(UTC) - timedelta(seconds=age)).isoformat().replace("+00:00", "Z")}
    if intent:
        request["intent"] = {"name": intent, "slots": {"utterance": {"name": "utterance", "value": slot}} if slot else {}}
    return {
        "session": {"sessionId": session, "application": {"applicationId": skill}},
        "context": {"System": {"application": {"applicationId": skill}, "device": {"deviceId": device}}},
        "request": request,
    }


def speech(response):
    return response.json()["response"]["outputSpeech"]["text"]


@override_settings(ALEXA_SKILL_ID=SKILL, ALEXA_VERIFY_SIGNATURE=False)
class AlexaSkillTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!", first_name="Ravi")

    def post(self, payload):
        return self.client.post("/alexa/skill", data=json.dumps(payload), content_type="application/json")

    def pair(self):
        code = speech(self.post(alexa())).split("this code: ")[1].split(".")[0].replace(" ", "")
        self.client.force_login(self.user)
        self.client.post("/alexa/", {"code": code, "name": "Kitchen Echo"})
        return code

    def test_unknown_device_gets_code_and_pairs_on_the_alexa_page(self):
        first = speech(self.post(alexa()))
        self.assertIn("not connected to Inventera", first)
        self.assertEqual(first, speech(self.post(alexa())))  # same code while it is valid
        self.pair()
        device = AlexaDevice.objects.get()
        self.assertEqual((device.user, device.name, device.pairing_code), (self.user, "Kitchen Echo", None))
        self.assertEqual(speech(self.post(alexa())), "Hi Ravi. All good. What do you need?")
        self.assertContains(self.client.get("/alexa/"), "Kitchen Echo")

    def test_talk_goes_to_the_brain_and_keeps_the_conversation(self):
        self.pair()
        seen = []

        def fake_turn(user, history, heard):
            seen.append((user, list(history), heard))
            return f"You said {heard}.", [*history, {"role": "user", "content": heard}], ["groq"]

        with patch.object(brain, "run_turn", side_effect=fake_turn):
            self.assertEqual(speech(self.post(alexa("IntentRequest", "TalkIntent", "what's in my cart"))), "You said what's in my cart.")
            self.assertEqual(speech(self.post(alexa("IntentRequest", "AMAZON.YesIntent"))), "You said yes.")
        self.assertEqual(seen[1][1], [{"role": "user", "content": "what's in my cart"}])
        self.assertEqual(seen[1][0], self.user)
        self.assertEqual(AlexaConversation.objects.get().messages[-1]["content"], "yes")

    def test_wrong_codes_are_limited_and_unlink_stops_the_device(self):
        self.client.force_login(self.user)
        for _ in range(5):
            self.client.post("/alexa/", {"code": "000000"})
        response = self.client.post("/alexa/", {"code": "000000"}, follow=True)
        self.assertContains(response, "Too many wrong codes")

    def test_unlink(self):
        self.pair()
        device = AlexaDevice.objects.get()
        self.client.post(f"/alexa/devices/{device.pk}/unlink/")
        self.assertIn("not connected to Inventera", speech(self.post(alexa())))

    def test_rejects_wrong_skill_and_old_requests(self):
        self.assertEqual(self.post(alexa(skill="amzn1.ask.skill.other")).status_code, 400)
        self.assertEqual(self.post(alexa(age=600)).status_code, 400)
        self.assertEqual(self.client.get("/alexa/skill").status_code, 405)

    @override_settings(ALEXA_VERIFY_SIGNATURE=True)
    def test_signature_is_required(self):
        self.assertEqual(self.post(alexa()).status_code, 400)


class BrainTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")

    @override_settings(GROQ_API_KEY="g", ANTHROPIC_API_KEY="a")
    def test_groq_failure_hands_the_turn_to_claude(self):
        def groq(system, messages, timeout):
            raise brain._ProviderFailed("groq rate limited")

        def claude(system, messages, timeout):
            if messages[-1]["role"] == "user":
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "get_cart", "arguments": "{}"}}]}
            return {"role": "assistant", "content": "Your cart is empty."}

        with patch.object(brain, "_call_groq", side_effect=groq), patch.object(brain, "_call_claude", side_effect=claude):
            text, history, used = brain.run_turn(self.user, [], "what's in my cart")
        self.assertEqual(text, "Your cart is empty.")
        self.assertEqual(used, ["claude", "claude"])
        self.assertEqual(history[2]["role"], "tool")
        self.assertIn('"empty": true', history[2]["content"])

    def test_history_converts_to_claude_format(self):
        history = [
            {"role": "user", "content": "cart?"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_cart", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        ]
        converted = brain._to_claude(history)
        self.assertEqual([m["role"] for m in converted], ["user", "assistant", "user"])
        self.assertEqual(converted[1]["content"][0]["type"], "tool_use")
        self.assertEqual(converted[2]["content"][0]["type"], "tool_result")

    @override_settings(GROQ_API_KEY="", ANTHROPIC_API_KEY="")
    def test_no_model_configured(self):
        with self.assertRaises(brain.BrainUnavailable):
            brain.run_turn(self.user, [], "hi")


class ConfirmationTests(TestCase):
    """The brain cannot change data unless the user just said yes to a question."""

    def setUp(self):
        from decimal import Decimal

        from inventory.models import Product

        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        self.rice = Product.objects.create(product_name="rice", display_name="Rice bag 10kg", pack_type="bag", quantity_per_pack=Decimal("10"), quantity_unit="kg")
        from stock.services import record_count

        record_count(self.rice, 3)

    def eager_model(self, system, messages, timeout):
        # A model that records usage at once, then answers.
        if messages[-1]["role"] == "user":
            return {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{len(messages)}", "type": "function", "function": {"name": "record_stock_used", "arguments": '{"product": "rice", "amount": 15, "unit": "kg"}'}}]}
        return {"role": "assistant", "content": "Shall I go ahead?" if "Not done" in messages[-1]["content"] else "Done."}

    @override_settings(GROQ_API_KEY="g", ANTHROPIC_API_KEY="")
    def test_change_needs_a_yes(self):
        from stock.services import stock_level

        with patch.object(brain, "_call_groq", side_effect=self.eager_model):
            text, history, _ = brain.run_turn(self.user, [], "we used fifteen kilos of rice")
            self.assertEqual(text, "Shall I go ahead?")
            self.assertEqual(stock_level(self.rice), 3)  # nothing recorded yet
            text, history, _ = brain.run_turn(self.user, history, "yes")
        self.assertEqual(text, "Done.")
        self.assertEqual(float(stock_level(self.rice)), 1.5)

    def test_yes_words(self):
        for heard in ["yes", "Yes please", "ok go ahead", "avunu", "haan cheyyi", "sure"]:
            self.assertTrue(brain.is_yes(heard), heard)
        for heard in ["no", "we used two kilos", "yes, no wait", "not yet"]:
            self.assertFalse(brain.is_yes(heard), heard)


class SaidNumberTests(TestCase):
    def test_numbers_said(self):
        self.assertEqual(brain.numbers_said("there are four bags"), {4})
        self.assertIn(1.5, brain.numbers_said("one and a half bags"))
        self.assertIn(25, brain.numbers_said("twenty five kilos"))
        self.assertIn(3.5, brain.numbers_said("3.5 bags"))
        self.assertEqual(brain.numbers_said("yes start the recon"), set())

    def test_count_with_a_number_nobody_said_is_refused(self):
        from decimal import Decimal

        from inventory.models import Product
        from stock.services import record_count, stock_level

        user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        rice = Product.objects.create(product_name="rice", display_name="Rice bag 10kg", pack_type="bag", quantity_per_pack=Decimal("10"), quantity_unit="kg")
        record_count(rice, 3)
        result = brain.run_tool(user, "record_stock_count", {"product": "rice", "amount": 10}, confirmed=True, said_numbers=set())
        self.assertIn("never guess", result)
        self.assertEqual(stock_level(rice), 3)
        result = brain.run_tool(user, "record_stock_count", {"product": "rice", "amount": 4}, confirmed=True, said_numbers={4.0})
        self.assertIn("The system had 3 bags (30 kg), so 1 bag (10 kg) more.", result)


class UnitGuardTests(TestCase):
    def setUp(self):
        from decimal import Decimal

        from inventory.models import Product
        from stock.services import record_count

        self.user = get_user_model().objects.create_user("chef@inventera.test", "chef@inventera.test", "pw-12345!")
        self.rice = Product.objects.create(product_name="rice", display_name="Rice bag 10kg", pack_type="bag", quantity_per_pack=Decimal("10"), quantity_unit="kg")
        record_count(self.rice, 3)

    def count(self, unit, text):
        return brain.run_tool(self.user, "record_stock_count", {"product": "rice", "amount": 4, "unit": unit}, confirmed=True, said_numbers={4.0}, said_text=text)

    def test_unit_must_be_said_or_confirmed(self):
        from stock.services import stock_level

        self.assertIn("unit is not clear", self.count("pack", "we have 4 rice"))
        self.assertEqual(stock_level(self.rice), 3)
        self.assertIn("unit is not clear", self.count("kg", "we have 4 bags of rice"))  # said bags, model chose kg
        self.assertIn("Saved", self.count("pack", "we have 4 rice Four bags or four kilos? bags"))
        self.assertIn("Saved", self.count("kg", "four kilos"))

    def test_recon_question_names_the_unit(self):
        # "How many bags of rice are there?" -> "four" means four bags.
        self.assertIn("Saved", self.count("pack", "four How many bags of Rice bag 10kg are there?"))
