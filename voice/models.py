"""Alexa devices linked to Inventera users, and the conversation of each Alexa session."""

from django.conf import settings
from django.db import models


class AlexaDevice(models.Model):
    """An Echo device. Unlinked devices get a 6-digit pairing code that Alexa reads out; the user
    enters it on the Alexa page and from then on the device acts as that user."""

    device_id = models.CharField(max_length=512, unique=True)
    # The Alexa account behind the device: proactive notifications are sent to this.
    alexa_user_id = models.CharField(max_length=512, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True, related_name="alexa_devices")
    name = models.CharField(max_length=100, blank=True)
    pairing_code = models.CharField(max_length=6, blank=True, null=True, db_index=True)
    pairing_expires_at = models.DateTimeField(blank=True, null=True)
    linked_at = models.DateTimeField(blank=True, null=True)
    last_used_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name or 'Alexa'} ({self.user or 'not linked'})"


class AlexaConversation(models.Model):
    """What was said in one Alexa session, so a follow-up like "yes" or "five" makes sense."""

    session_id = models.CharField(max_length=255, unique=True)
    device = models.ForeignKey(AlexaDevice, on_delete=models.CASCADE, related_name="conversations")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    messages = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)


class AlexaPairingFailure(models.Model):
    """A wrong pairing code, to stop codes being guessed (5 per user per 15 minutes)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)


class ReconReminderSent(models.Model):
    """One Alexa recon reminder per recon day (the scheduler may run the command many times)."""

    day = models.DateField(unique=True)
    sent_at = models.DateTimeField(auto_now_add=True)
    results = models.JSONField(default=dict)
