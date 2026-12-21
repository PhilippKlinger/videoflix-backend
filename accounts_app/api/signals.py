"""
Signal handlers for account deletion.
"""

from django.db.models.signals import pre_delete
from django.dispatch import receiver
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from accounts_app.models import CustomUser


@receiver(pre_delete, sender=CustomUser)
def delete_refresh_tokens(sender, instance, **kwargs):
    """
    Delete the token list of an account with it; the library would only detach the rows and
    keep them until they expire. Refreshing stays impossible, it needs an existing account.
    """
    # Wait for a refresh or logout of this account, see tokens._lock_account().
    CustomUser.objects.select_for_update().filter(pk=instance.pk).first()
    OutstandingToken.objects.filter(user=instance).delete()
