"""Alexa: the skill endpoint Amazon calls (/alexa/skill) and the page to pair a device."""

import json
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import brain
from .devices import INVOCATION, PairingError, device_user, pair_device, pairing_code_for, unlink_device
from stock.briefing import spoken_briefing
from stock.recon import recon_status

from .models import AlexaConversation, AlexaDevice
from .verify import AlexaRequestInvalid, verify_alexa_request

log = logging.getLogger(__name__)

HELP = "Ask me about prices, your cart, purchase orders or spend, or say: add two rice bags from kittu to the cart."


def _say(text, end=False, reprompt="Anything else?"):
    response = {"outputSpeech": {"type": "PlainText", "text": text}, "shouldEndSession": end}
    if not end and reprompt:
        response["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": reprompt}}
    return {"version": "1.0", "response": response}


def handle_alexa(payload):
    request = payload.get("request", {})
    kind = request.get("type", "")
    if kind == "SessionEndedRequest":
        return {"version": "1.0", "response": {}}
    device_id = payload.get("context", {}).get("System", {}).get("device", {}).get("deviceId")
    session_id = payload.get("session", {}).get("sessionId") or ""
    if not device_id:
        return _say("Sorry, I can't tell which Alexa this is.", end=True)

    device, _ = AlexaDevice.objects.get_or_create(device_id=device_id)
    alexa_user_id = payload.get("context", {}).get("System", {}).get("user", {}).get("userId") or ""
    if alexa_user_id and alexa_user_id != device.alexa_user_id:
        AlexaDevice.objects.filter(pk=device.pk).update(alexa_user_id=alexa_user_id)
        device.alexa_user_id = alexa_user_id
    user = device_user(device)
    if user is None:
        spoken = " ".join(pairing_code_for(device))
        return _say(
            "This Alexa is not connected to Inventera yet. In Inventera, open Alexa in the menu "
            f"and enter this code: {spoken}. Again: {spoken}.",
            end=True,
        )
    AlexaDevice.objects.filter(pk=device.pk).update(last_used_at=timezone.now())

    if kind == "LaunchRequest":
        # Voice-first: say what needs attention before asking what they need.
        first = (user.first_name or "").strip()
        greeting = f"Hi {first}." if first else "Hi."
        news = spoken_briefing()
        if news and recon_status()["due"]:
            speech = f"{greeting} {news} Shall we start the recon, or what do you need?"
        elif news:
            speech = f"{greeting} {news} What do you need?"
        else:
            speech = f"{greeting} All good. What do you need?"
        AlexaConversation.objects.filter(session_id=session_id).delete()
        AlexaConversation.objects.create(
            session_id=session_id, device=device, user=user, messages=[{"role": "assistant", "content": speech}]
        )
        return _say(speech, reprompt=HELP)
    if kind != "IntentRequest":
        return _say("Sorry, I didn't get that.", end=True)

    intent = request.get("intent", {})
    name = intent.get("name", "")
    if name in ("AMAZON.StopIntent", "AMAZON.CancelIntent", "AMAZON.NavigateHomeIntent"):
        return _say("Okay. Bye.", end=True)
    if name == "AMAZON.HelpIntent":
        return _say(HELP, reprompt=HELP)
    heard = {"AMAZON.YesIntent": "yes", "AMAZON.NoIntent": "no"}.get(name)
    if heard is None:
        heard = ((intent.get("slots") or {}).get("utterance") or {}).get("value") or ""
    if not heard.strip():
        return _say("Sorry, I didn't catch that. Please say it again.")

    with transaction.atomic():
        convo = AlexaConversation.objects.select_for_update().filter(session_id=session_id).first()
        if convo is None or convo.user_id != user.pk:
            if convo is not None:
                convo.delete()
            convo = AlexaConversation.objects.create(session_id=session_id, device=device, user=user, messages=[])
    try:
        speech, history, used = brain.run_turn(user, convo.messages, heard)
    except brain.BrainUnavailable:
        return _say("The voice brain is not set up yet. Please ask your admin.", end=True)
    log.info("Alexa turn for %s answered by %s", user.pk, "+".join(used) or "none")
    AlexaConversation.objects.filter(pk=convo.pk).update(messages=history, updated_at=timezone.now())
    return _say(speech)


@csrf_exempt
@require_POST
def alexa_skill(request):
    body = request.body
    try:
        payload = json.loads(body)
        verify_alexa_request({k.lower(): v for k, v in request.headers.items()}, body, payload)
    except (ValueError, AlexaRequestInvalid) as exc:
        log.warning("Refused Alexa request: %s", exc)
        return JsonResponse({"detail": "Not a valid Alexa request."}, status=400)
    return JsonResponse(handle_alexa(payload))


@login_required
def alexa_page(request):
    if request.method == "POST":
        try:
            device = pair_device(request.user, request.POST.get("code", ""), request.POST.get("name", ""))
        except PairingError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f"{device.name} is connected. Say \"Alexa, open {INVOCATION}\".")
        return redirect("voice:alexa_page")
    devices = AlexaDevice.objects.filter(user=request.user).order_by("-linked_at")
    return render(request, "voice/alexa_page.html", {"devices": devices, "invocation": INVOCATION})


@login_required
@require_POST
def unlink(request, device_pk):
    try:
        unlink_device(request.user, device_pk)
    except PairingError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Alexa disconnected.")
    return redirect("voice:alexa_page")


def cron_recon_reminders(request):
    """Vercel cron (GET, Authorization: Bearer CRON_SECRET): recon reminder on recon days."""
    import hmac

    from django.conf import settings
    from django.http import HttpResponse, HttpResponseForbidden

    from .reminders import send_recon_reminders

    secret = getattr(settings, "CRON_SECRET", "")
    given = request.headers.get("Authorization", "")
    if not secret or not hmac.compare_digest(given, f"Bearer {secret}"):
        return HttpResponseForbidden("Not allowed.")
    return HttpResponse(send_recon_reminders(any_time_on_recon_day=True), content_type="text/plain")
