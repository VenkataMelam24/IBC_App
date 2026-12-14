"""Run on every deploy: apply migrations, then make sure the first login exists.

The first login comes from two environment variables, so no password lives in code:
  INITIAL_USER_EMAIL, INITIAL_USER_PASSWORD
The user is created only when it does not exist yet. An existing user (and a
password changed later in the app) is never touched.
"""
import os

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Apply migrations and create the first login from env vars if missing."

    def handle(self, *args, **options):
        call_command("migrate", interactive=False)

        email = (os.getenv("INITIAL_USER_EMAIL") or "").strip().lower()
        password = os.getenv("INITIAL_USER_PASSWORD") or ""
        if not email or not password:
            self.stdout.write("No INITIAL_USER_EMAIL / INITIAL_USER_PASSWORD set; skipping first login.")
            return

        User = get_user_model()
        if User.objects.filter(email__iexact=email).exists():
            self.stdout.write(f"Login {email} already exists; left unchanged.")
            return

        user = User(username=email, email=email, is_active=True)
        user.set_password(password)
        user.save()
        self.stdout.write(self.style.SUCCESS(f"Created login {email}."))
