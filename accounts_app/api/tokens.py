"""
Issue, rotation and revocation of refresh tokens (VFX-45).
"""

import logging
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django_redis.exceptions import ConnectionInterrupted
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.utils import datetime_from_epoch

logger = logging.getLogger(__name__)

# Browser tabs share one cookie and can refresh at the same moment, and a closed page can
# miss its new cookie. For this long a replaced token still leads to its successor.
GRACE_PERIOD = timedelta(seconds=60)
# Younger tokens are kept, so repeated requests do not fill the token list. Must be longer
# than the grace period: then a successor is never replaced while its predecessor leads to it.
MIN_AGE = timedelta(minutes=5)


class PresentedRefreshToken(RefreshToken):
    """
    Refresh token as sent by a client: signature, type and expiry are checked, the
    blacklist is not. renew() and revoke() decide what a revoked token still may do.
    """

    def check_blacklist(self):
        pass


def issue(user, lifetime=None):
    """
    Return a new refresh token for a login, by default with the lifetime from the settings.
    """
    token = RefreshToken()
    token[api_settings.USER_ID_CLAIM] = str(user.pk)
    if lifetime:
        token.set_exp(lifetime=lifetime)
    _record(token)
    return token


def renew(presented):
    """
    Return the refresh token to go on with, or None if the presented one is revoked.
    It keeps the expiry, so a session ends 7 days after the login at the latest.
    """
    if timezone.now() - datetime_from_epoch(presented["iat"]) < MIN_AGE:
        return _unless_revoked(str(presented))

    successor = RefreshToken(str(presented), verify=False)
    successor.set_jti()
    successor.set_iat()
    with transaction.atomic():
        # The unique row decides between parallel requests: only one creates it, the others
        # wait for the commit and then find the successor in the cache.
        _, revoked_now = presented.blacklist()
        if revoked_now:
            _record(successor)
            _remember_successor(presented, successor)
            return successor
    return _recent_successor(presented)


def revoke(presented):
    """
    Revoke a presented token, and its successor if a parallel refresh has just replaced it.
    """
    _, revoked_now = presented.blacklist()
    if not revoked_now:
        successor = _recent_successor(presented)
        if successor:
            successor.blacklist()


def _record(token):
    # Revoking needs only the id. The token itself stays out of the database and its backups.
    OutstandingToken.objects.create(
        user_id=token[api_settings.USER_ID_CLAIM],
        jti=token[api_settings.JTI_CLAIM],
        token="",
        created_at=token.current_time,
        expires_at=datetime_from_epoch(token["exp"]),
    )


def _unless_revoked(token):
    try:
        return RefreshToken(token)
    except TokenError:
        return None


def _remember_successor(presented, successor):
    try:
        cache.set(_successor_key(presented), str(successor), GRACE_PERIOD.total_seconds())
    except ConnectionInterrupted:
        # Only parallel requests need the entry; this one must not fail with the cache.
        logger.warning("Cache not reachable, refresh without grace period.")


def _recent_successor(presented):
    try:
        token = cache.get(_successor_key(presented))
    except ConnectionInterrupted:
        logger.warning("Cache not reachable, refresh without grace period.")
        return None
    return _unless_revoked(token) if token else None


def _successor_key(presented):
    return f"refresh-successor:{presented[api_settings.JTI_CLAIM]}"
