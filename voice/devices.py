"""Pairing Alexa devices with IBC users (see AlexaDevice)."""

import secrets
from datetime import timedelta

from django.utils import timezone

from .models import AlexaDevice, AlexaPairingFailure

PAIRING_TTL = timedelta(minutes=10)
MAX_FAILED_PAIRS = 5  # per user per 15 minutes, so codes cannot be guessed
INVOCATION = "i. b. c. kitchen"


class PairingError(Exception):
    pass


def device_user(device):
    """The active user this device acts as, or None."""
    user = device.user
    return user if user is not None and user.is_active else None


def pairing_code_for(device):
    """A current pairing code for an unlinked device (a new one once the old one expired)."""
    now = timezone.now()
    if device.pairing_code and device.pairing_expires_at and device.pairing_expires_at > now:
        return device.pairing_code
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        if not AlexaDevice.objects.filter(pairing_code=code, pairing_expires_at__gt=now).exists():
            break
    device.pairing_code = code
    device.pairing_expires_at = now + PAIRING_TTL
    device.save(update_fields=["pairing_code", "pairing_expires_at"])
    return code


def pair_device(user, code, name=""):
    code = (code or "").replace(" ", "").strip()
    now = timezone.now()
    if AlexaPairingFailure.objects.filter(user=user, created_at__gt=now - timedelta(minutes=15)).count() >= MAX_FAILED_PAIRS:
        raise PairingError("Too many wrong codes. Try again in 15 minutes.")
    device = None
    if len(code) == 6 and code.isdigit():
        device = AlexaDevice.objects.filter(pairing_code=code, pairing_expires_at__gt=now, user__isnull=True).first()
    if device is None:
        AlexaPairingFailure.objects.create(user=user)
        raise PairingError(f'That code is wrong or expired. Say "Alexa, open {INVOCATION}" to hear a new one.')
    device.user = user
    device.name = (name or "").strip()[:100] or "Alexa"
    device.linked_at = now
    device.pairing_code = None
    device.pairing_expires_at = None
    device.save()
    return device


def unlink_device(user, device_pk):
    updated = AlexaDevice.objects.filter(pk=device_pk, user=user).update(user=None, linked_at=None)
    if not updated:
        raise PairingError("Alexa device not found.")
