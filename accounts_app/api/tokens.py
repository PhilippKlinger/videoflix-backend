"""
Issue, rotation and revocation of refresh tokens (VFX-45).
"""

import logging
from datetime import timedelta

from django.contrib.auth.models import update_last_login
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from redis.exceptions import RedisError
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.utils import datetime_from_epoch

from accounts_app.models import CustomUser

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


def issue_after_login(user):
    """
    Return a refresh token for an account whose password was just checked, or None if the
    password was reset meanwhile. Without this check a login with the old password could
    overtake revoke_all().
    """
    with transaction.atomic():
        unchanged = CustomUser.objects.select_for_update().filter(
            pk=user.pk, password=user.password, is_active=True
        )
        if unchanged.first() is None:
            return None
        update_last_login(None, user)
        return issue(user)


def renew(presented):
    """
    Return the refresh token to go on with, or None if the presented one is revoked
    or its account is gone.
    It keeps the expiry, so a session ends 7 days after the login at the latest.
    """
    if timezone.now() - datetime_from_epoch(presented["iat"]) < MIN_AGE:
        return _unless_revoked(str(presented))

    successor = RefreshToken(str(presented), verify=False)
    successor.set_jti()
    successor.set_iat()
    with transaction.atomic():
        if not _lock_account(presented):
            return None
        # Only one of several parallel requests revokes the token, the others find the
        # successor in the cache.
        if _blacklist(presented):
            _record(successor)
            _remember_successor(presented, successor)
            return successor
    return _recent_successor(presented)


def revoke(presented):
    """
    Revoke a presented token, and its successor if a parallel refresh has just replaced it.
    """
    with transaction.atomic():
        if _lock_account(presented) and not _blacklist(presented):
            successor = _recent_successor(presented)
            if successor:
                _blacklist(successor)


def revoke_all(user):
    """
    Revoke every refresh token of an account, after a password reset. Call it in a transaction
    that holds the lock on the account row, so no refresh adds a successor meanwhile.
    Not covered: an access token stays valid for up to 25 minutes, and a session from before
    the token list has no row until its first refresh.
    """
    active = OutstandingToken.objects.filter(
        user=user, blacklistedtoken=None, expires_at__gt=timezone.now()
    )
    BlacklistedToken.objects.bulk_create([BlacklistedToken(token=row) for row in active])


def _lock_account(token):
    """
    Return whether the account of a token exists, and lock it until the transaction ends.
    Refresh, logout, password reset and account deletion take turns this way: a deletion
    neither fails on a row added meanwhile nor leaves one behind.
    """
    accounts = CustomUser.objects.select_for_update().filter(pk=token[api_settings.USER_ID_CLAIM])
    return accounts.first() is not None


def _record(token):
    # Revoking needs only the id. The token itself stays out of the database and its backups.
    row, _ = OutstandingToken.objects.get_or_create(
        jti=token[api_settings.JTI_CLAIM],
        defaults={
            "user_id": token[api_settings.USER_ID_CLAIM],
            "token": "",
            "created_at": token.current_time,
            "expires_at": datetime_from_epoch(token["exp"]),
        },
    )
    return row


def _blacklist(token):
    """
    Revoke a token and return whether it was still valid. Replaces blacklist() of the library,
    which stores the whole token if it has no row yet (sessions from before the token list).
    """
    _, revoked_now = BlacklistedToken.objects.get_or_create(token=_record(token))
    return revoked_now


def _unless_revoked(token):
    try:
        return RefreshToken(token)
    except TokenError:
        return None


def _remember_successor(presented, successor):
    try:
        cache.set(_successor_key(presented), str(successor), GRACE_PERIOD.total_seconds())
    except RedisError:
        # Only parallel requests need the entry; this one must not fail with the cache.
        logger.warning("Cache not reachable, refresh without grace period.")


def _recent_successor(presented):
    try:
        token = cache.get(_successor_key(presented))
    except RedisError:
        logger.warning("Cache not reachable, refresh without grace period.")
        return None
    return _unless_revoked(token) if token else None


def _successor_key(presented):
    return f"refresh-successor:{presented[api_settings.JTI_CLAIM]}"
