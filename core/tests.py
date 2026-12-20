import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from unittest.mock import patch

from django.db.utils import OperationalError
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient, APITestCase

from core.json_logging import JsonFormatter
from video_app.models import Video

BASE_DIR = Path(__file__).resolve().parent.parent


def load_settings(code="import core.settings", **overrides):
    """Import core.settings in a fresh interpreter with the given environment.

    Empty strings are passed on purpose: load_dotenv() never overrides existing
    variables, so a local .env cannot mask a missing value.
    """
    env = {**os.environ, "SECRET_KEY": "test-only-key", "DB_PASSWORD": "test-only-password"}
    env.update(overrides)
    # Runs this interpreter with code from the tests only.
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        cwd=BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
    )


class SecretSettingsTests(SimpleTestCase):
    def test_settings_load_when_secrets_are_set(self):
        result = load_settings()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_db_password_aborts_startup(self):
        result = load_settings(DB_PASSWORD="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DB_PASSWORD must be set", result.stderr)


class ThrottleRateSettingsTests(SimpleTestCase):
    """Throttle rates can be raised per environment, e.g. for repeated E2E runs in dev (VFX-35)."""

    SCOPES = ("LOGIN", "AUTH_MAIL", "UPLOAD", "DEMO")

    def load_rates(self, **overrides):
        # Empty values stand for "not set": load_dotenv() never overrides them.
        env = {f"THROTTLE_RATE_{scope}": "" for scope in self.SCOPES}
        env.update(overrides)
        result = load_settings(
            code="import json, core.settings as s; "
            "print(json.dumps(s.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']))",
            **env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_defaults_stay_strict(self):
        self.assertEqual(
            self.load_rates(),
            {"login": "5/min", "auth_mail": "5/hour", "upload": "10/hour", "demo": "5/hour"},
        )

    def test_rates_come_from_the_environment(self):
        rates = self.load_rates(THROTTLE_RATE_DEMO="100/hour", THROTTLE_RATE_UPLOAD="100/hour")
        self.assertEqual(rates["demo"], "100/hour")
        self.assertEqual(rates["upload"], "100/hour")
        self.assertEqual(rates["login"], "5/min")


class MailEncryptionSettingsTests(SimpleTestCase):
    """EMAIL_USE_TLS and EMAIL_USE_SSL are read like every other switch, not only as "True"."""

    def load_switches(self, value):
        result = load_settings(
            code="import json, core.settings as s; print(json.dumps([s.EMAIL_USE_TLS, s.EMAIL_USE_SSL]))",
            EMAIL_USE_TLS=value,
            EMAIL_USE_SSL=value,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_true_is_accepted_in_the_usual_spellings(self):
        for value in ["True", "true", "1"]:
            with self.subTest(value=value):
                self.assertEqual(self.load_switches(value), [True, True])

    def test_other_values_stay_off(self):
        for value in ["False", "0", ""]:
            with self.subTest(value=value):
                self.assertEqual(self.load_switches(value), [False, False])


class RendererSettingsTests(SimpleTestCase):
    """The browsable API is a development tool: outside of debug mode the API answers with JSON only."""

    def load_renderers(self, debug):
        result = load_settings(
            code="import json, core.settings as s; "
            "print(json.dumps(s.REST_FRAMEWORK.get('DEFAULT_RENDERER_CLASSES')))",
            DEBUG=debug,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_production_renders_json_only(self):
        self.assertEqual(self.load_renderers("False"), ["rest_framework.renderers.JSONRenderer"])

    def test_debug_mode_keeps_the_browsable_api(self):
        self.assertIsNone(self.load_renderers("True"))


class HealthEndpointTests(APITestCase):
    """
    /api/health/ for Docker and the edge proxy (VFX-31).

    No login, no throttling, no redirect to HTTPS; failures are reported
    without technical details (those go to the log).
    """

    url = "/api/health/"

    def test_reports_ok_without_login(self):
        response = APIClient().get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "database": "ok", "cache": "ok"})

    def test_database_failure_returns_503_without_details(self):
        with patch("core.health.connection.cursor", side_effect=OperationalError("db host secret")):
            with self.assertLogs("core.health", level="ERROR"):
                response = APIClient().get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["database"], "error")
        self.assertNotIn("secret", response.content.decode())

    def test_cache_failure_returns_503_without_details(self):
        with patch("core.health.cache.set", side_effect=ConnectionError("redis host secret")):
            with self.assertLogs("core.health", level="ERROR"):
                response = APIClient().get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["cache"], "error")
        self.assertNotIn("secret", response.content.decode())

    def test_is_not_redirected_to_https(self):
        with override_settings(SECURE_SSL_REDIRECT=True):
            client = APIClient()
            self.assertEqual(client.get(self.url).status_code, 200)
            self.assertEqual(client.get("/api/video/").status_code, 301)

    def test_is_not_throttled(self):
        client = APIClient()
        for _ in range(30):
            self.assertEqual(client.get(self.url).status_code, 200)


class VersionEndpointTests(APITestCase):
    """
    Public build information, nothing else (VFX-50).
    """

    @override_settings(GIT_SHA="abc1234", BUILD_TIME="2026-11-05T12:00:00Z")
    def test_returns_sha_and_built_at_without_login(self):
        response = self.client.get("/api/version/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"sha": "abc1234", "builtAt": "2026-11-05T12:00:00Z"})

    def test_path_without_slash_redirects_to_it(self):
        response = self.client.get("/api/version")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/api/version/")


class JsonLogFormatterTests(SimpleTestCase):
    """
    One JSON object per log line, without personal data or secrets (VFX-31).
    """

    def _format(self, msg, *args, exc_info=None):
        record = logging.LogRecord("video_app", logging.INFO, __file__, 1, msg, args, exc_info)
        return json.loads(JsonFormatter().format(record))

    def test_writes_one_json_object(self):
        entry = self._format("Video %s saved", 7)
        self.assertEqual(entry["level"], "INFO")
        self.assertEqual(entry["logger"], "video_app")
        self.assertEqual(entry["message"], "Video 7 saved")
        self.assertIn("time", entry)

    def test_includes_exception(self):
        try:
            raise ValueError("boom")
        except ValueError:
            entry = self._format("failed", exc_info=sys.exc_info())
        self.assertIn("ValueError: boom", entry["exception"])

    def test_redacts_tokens_in_account_links(self):
        for path in [
            "Bad Request: /api/activate/MTI/abc-123token/",
            "Bad Request: /api/password_confirm/MTI/abc-123token/",
        ]:
            with self.subTest(path=path):
                message = self._format(path)["message"]
                self.assertNotIn("abc-123token", message)
                self.assertNotIn("MTI", message)


class VideoLogPrivacyTests(APITestCase):
    """
    Video logs name the ID, never the title or file name (VFX-31, /secure S4).
    """

    def test_saving_a_video_logs_no_title(self):
        with patch("video_app.api.signals.django_rq.get_queue"):
            with self.assertLogs("video_app.api.signals", level="INFO") as logs:
                video = Video.objects.create(
                    title="Private Holiday", description="d", category="Comedy"
                )
        output = "\n".join(logs.output)
        self.assertIn(str(video.pk), output)
        self.assertNotIn("Private Holiday", output)


class AdminTunnelTests(SimpleTestCase):
    """
    The admin is closed at the edge proxy and reached through an SSH tunnel over plain HTTP,
    so Django must not redirect it (or its static files) to HTTPS; the API still is.
    """

    def test_admin_and_static_are_not_redirected_to_https(self):
        with override_settings(SECURE_SSL_REDIRECT=True):
            client = APIClient()
            # Anonymous: the admin answers with its own login redirect, not with HTTPS
            response = client.get("/admin/")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response["Location"], "/admin/login/?next=/admin/")
            self.assertNotEqual(client.get("/static/admin/css/base.css").status_code, 301)
            self.assertEqual(client.get("/api/video/").status_code, 301)
