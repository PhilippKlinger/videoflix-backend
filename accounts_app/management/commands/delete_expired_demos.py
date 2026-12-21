"""
Hard-delete demo accounts older than their lifetime (VFX-28, masterplan G5).

Uploads are deleted with the account (CASCADE); the video pre_delete signal
removes their files. Meant to run regularly, e.g. every 10 minutes, so expired
refresh tokens are cleared from the token list here as well (VFX-45).
"""

from django.core.management import call_command
from django.core.management.base import BaseCommand

from accounts_app.models import CustomUser


class Command(BaseCommand):
    help = "Delete expired demo accounts with their uploads and files, and expired refresh tokens."

    def handle(self, *args, **options):
        expired = CustomUser.objects.expired_demos()
        count = expired.count()
        try:
            expired.delete()
            self.stdout.write(f"Deleted {count} expired demo account(s).")
        finally:
            # A demo that cannot be deleted must not keep the token list growing.
            call_command("flushexpiredtokens")
