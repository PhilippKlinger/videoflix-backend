"""
Rotation and revocation of refresh tokens (VFX-45).
"""

from django.core.cache import cache
from django.db import transaction
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

# Browser tabs share one cookie and can refresh at the same moment, and a closed page can
# miss its new cookie. For this long a replaced token still leads to its successor.
GRACE_SECONDS = 60


class PresentedRefreshToken(RefreshToken):
    """
    Refresh token as sent by a client: signature, type and expiry are checked, the
    blacklist is not. renew() and revoke() decide what a revoked token still may do.
    """

    def check_blacklist(self):
        pass


def renew(refresh):
    """
    Revoke a presented token and return its successor, or None if it was revoked before.
    The successor keeps the expiry, so a session ends 7 days after the login at the latest.
    """
    successor = RefreshToken(str(refresh), verify=False)
    successor.set_jti()
    successor.set_iat()
    with transaction.atomic():
        # The unique row decides between parallel requests: only one creates it, the others
        # wait for the commit and then find the successor in the cache.
        _, revoked_now = refresh.blacklist()
        if revoked_now:
            successor.outstand()
            cache.set(_successor_key(refresh), str(successor), GRACE_SECONDS)
            return successor
    return _recent_successor(refresh)


def revoke(refresh):
    """
    Revoke a presented token, and its successor if a parallel refresh has just replaced it.
    """
    _, revoked_now = refresh.blacklist()
    if not revoked_now:
        successor = _recent_successor(refresh)
        if successor:
            successor.blacklist()


def _recent_successor(refresh):
    token = cache.get(_successor_key(refresh))
    if token is None:
        return None
    try:
        return RefreshToken(token)
    except TokenError:
        return None


def _successor_key(refresh):
    return f"refresh-successor:{refresh['jti']}"
