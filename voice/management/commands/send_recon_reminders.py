"""Remind everyone with a linked Alexa that recon is due, at 18:30 (Berlin) on Mondays and Fridays.

Run it often (e.g. every 15 minutes) from the host's scheduler; it sends once per recon day,
from RECON_TIME onwards, and only while recon is still due:
    python manage.py send_recon_reminders
The app shows the reminder too, and Alexa says it when the skill is opened.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from stock.recon import _tz, recon_status
from voice.models import AlexaDevice, ReconReminderSent
from voice.notify import NotifyError, send_message_alert


class Command(BaseCommand):
    help = "Send an Alexa notification to every linked Alexa when it is recon time and recon is due."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Send now, whatever the day or time (for testing).")

    def handle(self, *args, force=False, **options):
        status = recon_status()
        today = timezone.localtime(timezone.now(), _tz()).date()
        if not force:
            if not status["recon_time"]:
                self.stdout.write(f"No reminder: it is not recon time ({status['time_text']} on Mondays and Fridays).")
                return
            if not status["due"]:
                self.stdout.write("No reminder: recon is already done.")
                return
            if ReconReminderSent.objects.filter(day=today).exists():
                self.stdout.write("No reminder: already sent today.")
                return
        user_ids = sorted(
            set(
                AlexaDevice.objects.filter(user__isnull=False, user__is_active=True)
                .exclude(alexa_user_id="")
                .values_list("alexa_user_id", flat=True)
            )
        )
        if not user_ids:
            self.stdout.write("No linked Alexa to notify.")
            return
        try:
            results = send_message_alert(user_ids, sender="IBC Kitchen recon", count=1)
        except NotifyError as exc:
            self.stderr.write(f"Could not send Alexa reminders: {exc}")
            return
        if not force:
            ReconReminderSent.objects.create(day=today, results={k[:24]: v for k, v in results.items()})
        sent = sum(1 for result in results.values() if result == "sent")
        self.stdout.write(f"Recon reminder sent to {sent} of {len(results)} Alexa account(s).")
        for user_id, result in results.items():
            if result != "sent":
                self.stderr.write(f"  {user_id[:24]}...: {result}")
