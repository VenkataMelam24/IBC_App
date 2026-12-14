"""Remind everyone with a linked Alexa that recon is due (Mondays and Fridays at 18:30 Berlin).

Run it often (e.g. every 15 minutes) from a scheduler; it sends once per recon day, from
RECON_TIME onwards, while recon is due. On Vercel the cron endpoint /cron/recon-reminders does this.
"""

from django.core.management.base import BaseCommand

from voice.reminders import send_recon_reminders


class Command(BaseCommand):
    help = "Send an Alexa notification to every linked Alexa when it is recon time and recon is due."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Send now, whatever the day or time (for testing).")

    def handle(self, *args, force=False, **options):
        self.stdout.write(send_recon_reminders(force=force))
