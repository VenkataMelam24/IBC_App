"""Recon reminders on the Echo: shared by the management command and the Vercel cron endpoint."""

from django.utils import timezone

from stock.recon import _tz, recon_status

from .models import AlexaDevice, ReconReminderSent
from .notify import NotifyError, send_message_alert


def send_recon_reminders(force=False, any_time_on_recon_day=False):
    """Send at most one reminder per recon day while recon is due. Returns a short report.

    any_time_on_recon_day: for schedulers that can't hit 18:30 exactly (Vercel Hobby crons run
    somewhere within the hour), send on a recon day whatever the time.
    """
    status = recon_status()
    today = timezone.localtime(timezone.now(), _tz()).date()
    if not force:
        on_time = status["recon_day"] if any_time_on_recon_day else status["recon_time"]
        if not on_time:
            return f"No reminder: it is not recon time ({status['time_text']} on Mondays and Fridays)."
        if not status["due"]:
            return "No reminder: recon is already done."
        if ReconReminderSent.objects.filter(day=today).exists():
            return "No reminder: already sent today."
    user_ids = sorted(
        set(
            AlexaDevice.objects.filter(user__isnull=False, user__is_active=True)
            .exclude(alexa_user_id="")
            .values_list("alexa_user_id", flat=True)
        )
    )
    if not user_ids:
        return "No linked Alexa to notify."
    try:
        results = send_message_alert(user_ids, sender="Inventera recon", count=1)
    except NotifyError as exc:
        return f"Could not send Alexa reminders: {exc}"
    if not force:
        ReconReminderSent.objects.get_or_create(day=today, defaults={"results": {k[:24]: v for k, v in results.items()}})
    sent = sum(1 for result in results.values() if result == "sent")
    return f"Recon reminder sent to {sent} of {len(results)} Alexa account(s)."
