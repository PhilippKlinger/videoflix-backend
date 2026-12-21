import base64
import os
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from io import StringIO
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from django.core import mail
from django.core.management import call_command
from django.conf import settings
from django.core.cache import cache
from django.db import InterfaceError, OperationalError, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework import status
from accounts_app.models import CustomUser
from django.utils import timezone
from django.contrib.auth import authenticate
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from accounts_app.api.tasks import deliver_activation_email, deliver_password_reset_email
from accounts_app.api.tokens import issue
from accounts_app.api.utils import generate_activation_code, is_admin
from core.admin_login import AdminLoginThrottle
from video_app.models import Video, VideoProgress, VideoResolution


# The real cache backend: its errors differ from those of a mock.
UNREACHABLE_REDIS = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": "redis://127.0.0.1:1/0",
        "OPTIONS": {"SOCKET_CONNECT_TIMEOUT": 0.2},
    }
}


def older_session(user, **lifetime):
    """
    Refresh token of a session that started 25 minutes ago, when the access token runs out.
    """
    token = issue(user, **lifetime)
    token.set_iat(at_time=timezone.now() - timedelta(minutes=25))
    return token


def give_reset_code(user, expires_in=timedelta(hours=1)):
    CustomUser.objects.filter(pk=user.pk).update(
        activation_code="resetcode", activation_code_expiry=timezone.now() + expires_in
    )


def confirm_password_reset(user, password="NewPw123!"):
    """
    Send the form behind the reset link from the mail.
    """
    uid = base64.urlsafe_b64encode(str(user.pk).encode()).decode()
    return APIClient().post(
        f"/api/password_confirm/{uid}/resetcode/",
        {"new_password": password, "confirm_password": password},
        format="json",
    )


def run_mail_jobs_inline(test_case):
    """
    Run queued mail jobs right away; tests need neither Redis nor a worker.
    """
    patcher = patch("accounts_app.api.tasks.django_rq.get_queue")
    get_queue = patcher.start()
    test_case.addCleanup(patcher.stop)
    get_queue.return_value.enqueue.side_effect = lambda task, *args: task(*args)
    return get_queue


class AccountsIntegrationTests(APITestCase):
    """
    Integration tests for the accounts_app.

    Covers registration, login, activation, password reset, deletion, and admin operations.
    """

    def setUp(self):
        # Throttle counters live in the cache (VFX-29); each test starts fresh.
        cache.clear()
        run_mail_jobs_inline(self)
        # Create admin
        self.admin = CustomUser.objects.create_user(
            username="admin",
            email="admin@test.de",
            password="Admin123!",
            is_staff=True,
            is_active=True,
        )

        # Create regular user (activated)
        self.user = CustomUser.objects.create_user(
            username="testuser",
            email="user@test.de",
            password="User123!",
            is_active=True,
        )

        # Create inactive user (not activated yet)
        self.inactive_user = CustomUser.objects.create_user(
            username="inactive",
            email="inactive@test.de",
            password="Inactive123!",
            is_active=False,
        )

        # Create a user for the admin to delete
        self.target_user = CustomUser.objects.create_user(
            username="target",
            email="target@test.de",
            password="Target123!",
            is_active=True,
        )

    def authenticate_with_cookies(self, email, password):
        response = self.client.post(
            "/api/login/", {"email": email, "password": password}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.client.cookies["access_token"] = response.cookies.get("access_token").value
        self.client.cookies["refresh_token"] = response.cookies.get(
            "refresh_token"
        ).value

    # --- REGISTRATION ---
    def test_registration_success(self):
        url = "/api/register/"
        data = {
            "email": "neu@example.com",
            "password": "NeuUser123!",
            "confirmed_password": "NeuUser123!",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(CustomUser.objects.filter(email="neu@example.com").exists())

    @override_settings(FRONTEND_URL="http://frontend.test")
    def test_activation_mail_links_to_frontend_route(self):
        data = {
            "email": "neu@example.com",
            "password": "NeuUser123!",
            "confirmed_password": "NeuUser123!",
        }
        self.client.post("/api/register/", data)
        user = CustomUser.objects.get(email="neu@example.com")
        uid = base64.urlsafe_b64encode(str(user.pk).encode()).decode()
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn(f'href="http://frontend.test/activate/{uid}/{user.activation_code}"', html)

    @override_settings(FRONTEND_URL="http://frontend.test")
    def test_mail_logo_is_served_from_the_public_domain(self):
        data = {
            "email": "neu@example.com",
            "password": "NeuUser123!",
            "confirmed_password": "NeuUser123!",
        }
        self.client.post("/api/register/", data)
        html = mail.outbox[0].alternatives[0][0]
        # Gmail and Outlook do not show SVG images in mails (VFX-69).
        self.assertIn('src="http://frontend.test/static/img/logo.png"', html)
        self.assertNotIn("127.0.0.1", html)

    def test_registration_passwords_do_not_match(self):
        url = "/api/register/"
        data = {
            "email": "fail@example.com",
            "username": "failuser",
            "password": "pw1",
            "confirmed_password": "pw2",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Passwords do not match.", str(response.data))

    def test_registration_duplicate_email(self):
        url = "/api/register/"
        data = {
            "email": "user@test.de",
            "username": "anotheruser",
            "password": "Password123!",
            "confirmed_password": "Password123!",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", str(response.data).lower())

    # --- LOGIN ---
    def test_login_success(self):
        url = "/api/login/"
        data = {"email": "user@test.de", "password": "User123!"}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("access_token", response.cookies)

    def test_login_records_the_login_time(self):
        self.assertIsNone(self.user.last_login)
        data = {"email": "user@test.de", "password": "User123!"}
        self.assertEqual(self.client.post("/api/login/", data, format="json").status_code, 200)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.last_login)

    def test_login_checks_the_password_once(self):
        # Every check hashes the password again, which is slow on purpose.
        data = {"email": "user@test.de", "password": "User123!"}
        with patch.object(
            CustomUser, "check_password", autospec=True, side_effect=CustomUser.check_password
        ) as check_password:
            response = self.client.post("/api/login/", data, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(check_password.call_count, 1)

    def test_login_wrong_password(self):
        url = "/api/login/"
        data = {"email": "user@test.de", "password": "falsch"}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_login_missing_fields(self):
        url = "/api/login/"
        data = {"email": "user@test.de"}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_login_inactive_user(self):
        url = "/api/login/"
        data = {"email": "inactive@test.de", "password": "Inactive123!"}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 400)

    # --- ACTIVATION ---
    def get_uid_token(self, user):
        uid = base64.urlsafe_b64encode(str(user.pk).encode()).decode()
        return uid, user.activation_code
    
    def test_activation_success(self):
        user = CustomUser.objects.create_user(
            username="activateuser",
            email="activate@test.de",
            password="Pw123456!",
            is_active=False,
        )
        user.activation_code = "testcode"
        user.activation_code_expiry = timezone.now() + timezone.timedelta(hours=1)
        user.save()
        uid, token = self.get_uid_token(user)
        url = f"/api/activate/{uid}/{token}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.get("detail") or response.data.get("message"), "Account successfully activated.")
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertIsNone(user.activation_code)

    def test_activation_expired(self):
        user = CustomUser.objects.create_user(
            username="expireduser",
            email="expired@test.de",
            password="Pw123456!",
            is_active=False,
        )
        user.activation_code = "expiredcode"
        user.activation_code_expiry = timezone.now() - timezone.timedelta(hours=1)
        user.save()
        uid, token = self.get_uid_token(user)
        url = f"/api/activate/{uid}/{token}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 400)
        self.assertIn("expired", response.data.get("detail", "").lower() or response.data.get("message", "").lower())
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_activation_invalid_code(self):
        user = CustomUser.objects.create_user(
            username="testuser_invalidcode",
            email="testuser_invalidcode@test.de",
            password="Pw123456!",
            is_active=False,
        )
        user.activation_code = "validcode"
        user.activation_code_expiry = timezone.now() + timezone.timedelta(hours=1)
        user.save()
        uid = base64.urlsafe_b64encode(str(user.pk).encode()).decode()
        invalid_token = "thiscodedoesnotexist"
        url = f"/api/activate/{uid}/{invalid_token}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 400)
        self.assertIn("invalid", response.data.get("detail", "").lower() or response.data.get("message", "").lower())


    # --- REQUEST NEW ACTIVATION LINK ---
    def test_request_new_activation_link_success(self):
        CustomUser.objects.create_user(
            username="newactivation",
            email="newactivation@test.de",
            password="pw",
            is_active=False,
        )
        url = "/api/request-new-activation-link/"
        data = {"email": "newactivation@test.de"}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("detail", response.data)

    def test_request_new_activation_link_nonexistent(self):
        url = "/api/request-new-activation-link/"
        data = {"email": "notfound@test.de"}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)

    # --- PASSWORD RESET ---
    def test_password_reset_request_success(self):
        url = "/api/password_reset/"
        data = {"email": "user@test.de"}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)

    @override_settings(FRONTEND_URL="http://frontend.test")
    def test_password_reset_mail_links_to_frontend_route(self):
        self.client.post("/api/password_reset/", {"email": "user@test.de"})
        self.user.refresh_from_db()
        uid = base64.urlsafe_b64encode(str(self.user.pk).encode()).decode()
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn(f'href="http://frontend.test/reset-password/{uid}/{self.user.activation_code}"', html)

    def test_password_reset_request_nonexistent(self):
        url = "/api/password_reset/"
        data = {"email": "idontexist@test.de"}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)

    # --- PASSWORD RESET CONFIRM ---
    def test_password_reset_confirm_success(self):
        user = CustomUser.objects.create_user(
            username="pwreset",
            email="pwreset@test.de",
            password="OldPw123!",
            is_active=True,
        )
        user.activation_code = "resetcode"
        user.activation_code_expiry = timezone.now() + timezone.timedelta(hours=1)
        user.save()
        uid = base64.urlsafe_b64encode(str(user.pk).encode()).decode()
        url = f"/api/password_confirm/{uid}/resetcode/"
        data = {"new_password": "NewPw123!", "confirm_password": "NewPw123!"}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_password("NewPw123!"))
        self.assertIsNone(user.activation_code)

    def test_password_reset_confirm_expired(self):
        user = CustomUser.objects.create_user(
            username="pwexpired",
            email="pwexpired@test.de",
            password="OldPw123!",
            is_active=True,
        )
        user.activation_code = "expiredpwcode"
        user.activation_code_expiry = timezone.now() - timezone.timedelta(hours=1)
        user.save()
        uid = user.pk
        url = f"/api/password_confirm/{uid}/expiredpwcode/"
        data = {"new_password": "NewPw123!", "confirm_password": "NewPw123!"}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)

    def test_password_reset_confirm_invalid_code(self):
        url = "/api/password_confirm/9999/invalidcode/"
        data = {"new_password": "NewPw123!", "confirm_password": "NewPw123!"}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)

    # --- HARD DELETE (ADMIN) ---
    def test_hard_delete_success(self):
        self.authenticate_with_cookies("admin@test.de", "Admin123!")
        url = f"/api/admin/delete-account/{self.target_user.pk}/"
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(CustomUser.objects.filter(pk=self.target_user.pk).exists())

    def test_hard_delete_not_admin(self):
        self.authenticate_with_cookies("user@test.de", "User123!")
        url = f"/api/admin/delete-account/{self.target_user.pk}/"
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 403)

    def test_hard_delete_no_auth(self):
        url = f"/api/admin/delete-account/{self.target_user.pk}/"
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 401)

    def test_hard_delete_invalid_user(self):
        self.authenticate_with_cookies("admin@test.de", "Admin123!")
        url = "/api/admin/delete-account/99999/"
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 404)

    def test_restore_route_is_gone(self):
        self.authenticate_with_cookies("admin@test.de", "Admin123!")
        response = self.client.post(f"/api/admin/restore-account/{self.target_user.pk}/")
        self.assertEqual(response.status_code, 404)


class DeleteOwnAccountTests(APITestCase):
    """
    DELETE /api/delete-account/ deletes at once and for good, as the privacy policy promises
    (X5 finding 6, decision F2): rows and files go, and no way brings the account back.
    """

    url = "/api/delete-account/"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        run_mail_jobs_inline(self)
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        media_settings = override_settings(MEDIA_ROOT=self.media)
        media_settings.enable()
        self.addCleanup(media_settings.disable)
        queue = patch("video_app.api.signals.django_rq.get_queue")
        queue.start()
        self.addCleanup(queue.stop)
        self.user = CustomUser.objects.create_user(
            username="user", email="user@test.de", password="User123!", is_active=True
        )
        response = self.client.post(
            "/api/login/", {"email": "user@test.de", "password": "User123!"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.old_access = response.cookies["access_token"].value
        self.old_refresh = response.cookies["refresh_token"].value

    def _write(self, relative_path):
        path = os.path.join(self.media, relative_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"data")
        return relative_path

    def _delete(self):
        response = self.client.delete(self.url, {"confirm": True}, format="json")
        self.assertEqual(response.status_code, 204)
        return response

    def test_rows_and_files_are_gone(self):
        video = Video.objects.create(
            title="Mine", description="d", category="Comedy", owner=self.user,
            video_file=self._write("videos/mine.mp4"),
            thumbnail_url=self._write("thumbnails/mine.jpg"),
        )
        VideoResolution.objects.create(
            original_video=video, resolution="480p",
            converted_file=self._write(f"hls/{video.pk}/480p/index.m3u8"),
        )
        VideoProgress.objects.create(user=self.user, video=video, progress_seconds=5)
        self._delete()
        self.assertFalse(CustomUser.objects.filter(pk=self.user.pk).exists())
        self.assertFalse(Video.objects.filter(pk=video.pk).exists())
        self.assertFalse(VideoResolution.objects.exists())
        self.assertFalse(VideoProgress.objects.exists())
        for folder in ["videos", "thumbnails", "hls"]:
            with self.subTest(folder=folder):
                folder_path = os.path.join(self.media, folder)
                self.assertEqual(os.listdir(folder_path) if os.path.isdir(folder_path) else [], [])

    def test_other_accounts_keep_their_videos(self):
        other = CustomUser.objects.create_user(
            username="other", email="other@test.de", password="Other123!", is_active=True
        )
        path = self._write("videos/other.mp4")
        video = Video.objects.create(
            title="Theirs", description="d", category="Comedy", owner=other, video_file=path
        )
        self._delete()
        self.assertTrue(Video.objects.filter(pk=video.pk).exists())
        self.assertTrue(os.path.exists(os.path.join(self.media, path)))

    def test_auth_cookies_are_cleared(self):
        response = self._delete()
        for name in ["access_token", "refresh_token"]:
            with self.subTest(cookie=name):
                self.assertEqual(response.cookies[name].value, "")
                self.assertEqual(response.cookies[name]["max-age"], 0)

    def test_old_tokens_stop_working(self):
        self._delete()
        # The old soft delete also answered 401 here (inactive account), so the row must be gone.
        self.assertFalse(CustomUser.objects.filter(pk=self.user.pk).exists())
        client = APIClient()
        client.cookies["refresh_token"] = self.old_refresh
        self.assertEqual(client.post("/api/token/refresh/").status_code, 401)
        client = APIClient()
        client.cookies["access_token"] = self.old_access
        self.assertEqual(client.get("/api/me/").status_code, 401)

    def test_old_activation_link_does_not_revive_the_account(self):
        self.user.activation_code = "oldcode"
        self.user.activation_code_expiry = timezone.now() + timedelta(hours=1)
        self.user.save()
        uid = base64.urlsafe_b64encode(str(self.user.pk).encode()).decode()
        self._delete()
        response = APIClient().get(f"/api/activate/{uid}/oldcode/")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(CustomUser.objects.filter(email="user@test.de").exists())

    def test_new_link_and_reset_requests_send_nothing(self):
        self._delete()
        for url in ["/api/request-new-activation-link/", "/api/password_reset/"]:
            with self.subTest(url=url):
                response = APIClient().post(url, {"email": "user@test.de"}, format="json")
                self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(CustomUser.objects.filter(email="user@test.de").exists())

    def test_address_is_free_again(self):
        self._delete()
        response = APIClient().post(
            "/api/register/",
            {"email": "user@test.de", "password": "NeuUser123!", "confirmed_password": "NeuUser123!"},
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(CustomUser.objects.get(email="user@test.de").is_active)

    def test_without_confirmation_nothing_happens(self):
        response = self.client.delete(self.url, {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Please confirm account deletion.")
        self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_only_the_json_boolean_true_confirms(self):
        for value in ["false", "true", "no", 1, 0, None, []]:
            with self.subTest(json=value):
                response = self.client.delete(self.url, {"confirm": value}, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["detail"], "Please confirm account deletion.")
                self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())
        for body in ["confirm=false", "confirm=true", "confirm=1"]:
            with self.subTest(form=body):
                response = self.client.delete(
                    self.url, body, content_type="application/x-www-form-urlencoded"
                )
                self.assertEqual(response.status_code, 400)
                self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_a_body_that_is_no_json_object_does_not_confirm(self):
        for body in [[], [True], [{"confirm": True}], "true", True, 1]:
            with self.subTest(body=body):
                response = self.client.delete(self.url, body, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["detail"], "Please confirm account deletion.")
                self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_without_login_nothing_happens(self):
        response = APIClient().delete(self.url, {"confirm": True}, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_swagger_describes_the_real_behaviour(self):
        response = self.client.get("/swagger/?format=openapi")
        self.assertEqual(response.status_code, 200)
        paths = response.json()["paths"]
        self.assertIn("permanently", paths["/delete-account/"]["delete"]["description"])
        self.assertNotIn("soft", str(paths["/delete-account/"]).lower())
        self.assertFalse([path for path in paths if "restore" in path])


@override_settings(
    # Admin pages need static files; the manifest only exists after collectstatic (prod image).
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class SoftDeletedLeftoverTests(APITestCase):
    """
    Rows deleted by the old soft delete still have is_soft_deleted=True; the field stays for a
    rollback and no migration removes them. They must stay dead on every way in (review I3).
    """

    password = "Gone123!x"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        run_mail_jobs_inline(self)

    def _leftover(self, email="gone@test.de", is_active=True, **extra):
        return CustomUser.objects.create_user(
            username=email, email=email, password=self.password,
            is_active=is_active, is_soft_deleted=True, **extra
        )

    def _uid(self, user):
        return base64.urlsafe_b64encode(str(user.pk).encode()).decode()

    def _give_code(self, user):
        user.activation_code = "leftovercode"
        user.activation_code_expiry = timezone.now() + timedelta(hours=1)
        user.save()

    def test_login_is_rejected(self):
        for is_active in [True, False]:
            email = f"gone-{str(is_active).lower()}@test.de"
            self._leftover(email=email, is_active=is_active)
            for spelling in [email, email.upper()]:
                with self.subTest(is_active=is_active, email=spelling):
                    response = self.client.post(
                        "/api/login/", {"email": spelling, "password": self.password}, format="json"
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn("access_token", response.cookies)

    def test_activation_link_does_not_revive_the_row(self):
        user = self._leftover(is_active=False)
        self._give_code(user)
        response = self.client.get(f"/api/activate/{self._uid(user)}/leftovercode/")
        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_new_activation_link_stays_neutral_and_sends_nothing(self):
        user = self._leftover(is_active=False)
        url = "/api/request-new-activation-link/"
        response = self.client.post(url, {"email": user.email}, format="json")
        unknown = self.client.post(url, {"email": "nobody@test.de"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, unknown.data)
        self.assertEqual(len(mail.outbox), 0)
        user.refresh_from_db()
        self.assertIsNone(user.activation_code)

    def test_password_reset_request_sends_nothing(self):
        user = self._leftover()
        response = self.client.post("/api/password_reset/", {"email": user.email}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        user.refresh_from_db()
        self.assertIsNone(user.activation_code)

    def test_password_reset_confirm_is_rejected(self):
        user = self._leftover()
        self._give_code(user)
        response = self.client.post(
            f"/api/password_confirm/{self._uid(user)}/leftovercode/",
            {"new_password": "NewPw123!x", "confirm_password": "NewPw123!x"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertTrue(user.check_password(self.password))

    def test_refresh_token_gets_no_access_token(self):
        user = self._leftover()
        self.client.cookies["refresh_token"] = str(RefreshToken.for_user(user))
        response = self.client.post("/api/token/refresh/")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("access_token", response.cookies)

    def test_existing_access_token_is_rejected(self):
        token = str(AccessToken.for_user(self._leftover()))
        cookie_client = APIClient()
        cookie_client.cookies["access_token"] = token
        header_client = APIClient()
        header_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        for name, client in [("cookie", cookie_client), ("header", header_client)]:
            with self.subTest(way=name):
                self.assertEqual(client.get("/api/me/").status_code, 401)

    def test_django_admin_login_is_rejected(self):
        self._leftover(email="root@test.de", is_staff=True, is_superuser=True)
        response = self.client.post(
            "/admin/login/", {"username": "root@test.de", "password": self.password}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)


class EmailCaseTests(APITestCase):
    """
    The case of an address must neither lock anyone out nor create a second account (X4 finding 2).

    New addresses are stored lower-case. Older rows keep their spelling, and two of them may
    differ only by case: the exact spelling wins, then the oldest row.
    """

    password = "Secret123!"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        run_mail_jobs_inline(self)

    def _register(self, email):
        return self.client.post(
            "/api/register/",
            {"email": email, "password": self.password, "confirmed_password": self.password},
        )

    def _user(self, email, password=None, is_active=True):
        return CustomUser.objects.create_user(
            username=email, email=email, password=password or self.password, is_active=is_active
        )

    def _login(self, email, password=None):
        return self.client.post(
            "/api/login/", {"email": email, "password": password or self.password}, format="json"
        )

    def _me(self):
        return self.client.get("/api/me/").data["email"]

    def _expire_link(self, user):
        CustomUser.objects.filter(pk=user.pk).update(
            activation_code_expiry=timezone.now() - timedelta(hours=1)
        )

    # --- REGISTRATION ---
    def test_registration_stores_the_address_lower_case(self):
        self.assertEqual(self._register("Max.Muster@Example.COM").status_code, 201)
        self.assertEqual(CustomUser.objects.get().email, "max.muster@example.com")

    def test_second_registration_in_any_case_is_rejected(self):
        self._register("Max.Muster@Example.COM")
        for email in ["Max.Muster@Example.COM", "max.muster@example.com", "MAX.MUSTER@EXAMPLE.COM"]:
            with self.subTest(email=email):
                response = self._register(email)
                self.assertEqual(response.status_code, 400)
                self.assertIn("email", response.data)
        self.assertEqual(CustomUser.objects.count(), 1)

    def test_registration_is_rejected_when_an_older_row_differs_by_case(self):
        self._user("Old.Row@example.com")
        for email in ["old.row@example.com", "OLD.ROW@EXAMPLE.COM", "Old.Row@example.com"]:
            with self.subTest(email=email):
                self.assertEqual(self._register(email).status_code, 400)
        self.assertEqual(CustomUser.objects.count(), 1)

    # --- LOGIN ---
    def test_login_works_with_the_spelling_used_at_registration(self):
        self._register("Max.Muster@Example.COM")
        CustomUser.objects.update(is_active=True)
        response = self._login("Max.Muster@Example.COM")
        self.assertEqual(response.status_code, 200)
        self.assertIn("access_token", response.cookies)

    def test_login_finds_an_older_row_in_any_case(self):
        self._user("Old.Row@example.com")
        for email in ["old.row@example.com", "OLD.ROW@EXAMPLE.COM", "Old.Row@example.com"]:
            with self.subTest(email=email):
                cache.clear()
                self.assertEqual(self._login(email).status_code, 200)

    def test_login_with_the_wrong_password_stays_rejected(self):
        self._user("user@example.com")
        self.assertEqual(self._login("USER@example.com", password="wrong").status_code, 400)

    def test_login_with_two_rows_prefers_the_exact_spelling(self):
        self._user("Twin@example.com", password="First123!")
        self._user("twin@example.com", password="Second123!")
        self.assertEqual(self._login("twin@example.com", password="Second123!").status_code, 200)
        self.assertEqual(self._me(), "twin@example.com")

    def test_login_with_two_rows_and_another_spelling_takes_the_oldest(self):
        self._user("Twin@example.com", password="First123!")
        self._user("twin@example.com", password="Second123!")
        self.assertEqual(self._login("TWIN@example.com", password="First123!").status_code, 200)
        self.assertEqual(self._me(), "Twin@example.com")
        self.assertEqual(self._login("TWIN@example.com", password="Second123!").status_code, 400)

    # --- PASSWORD RESET ---
    def test_reset_finds_the_account_in_any_case_and_mails_the_stored_address(self):
        self._user("Old.Row@example.com")
        response = self.client.post("/api/password_reset/", {"email": "OLD.ROW@EXAMPLE.COM"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([m.to for m in mail.outbox], [["Old.Row@example.com"]])

    def test_reset_with_two_rows_sends_one_mail(self):
        self._user("Twin@example.com")
        self._user("twin@example.com")
        response = self.client.post("/api/password_reset/", {"email": "TWIN@example.com"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([m.to for m in mail.outbox], [["Twin@example.com"]])

    def test_reset_skips_an_inactive_row(self):
        self._user("Twin@example.com", is_active=False)
        self._user("twin@example.com")
        self.client.post("/api/password_reset/", {"email": "TWIN@example.com"})
        self.assertEqual([m.to for m in mail.outbox], [["twin@example.com"]])

    # --- NEW ACTIVATION LINK ---
    def test_new_link_finds_the_account_in_any_case(self):
        self._user("Old.Row@example.com", is_active=False)
        response = self.client.post("/api/request-new-activation-link/", {"email": "OLD.ROW@EXAMPLE.COM"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([m.to for m in mail.outbox], [["Old.Row@example.com"]])

    def test_new_link_with_two_rows_sends_one_mail(self):
        self._user("Twin@example.com", is_active=False)
        self._user("twin@example.com", is_active=False)
        response = self.client.post("/api/request-new-activation-link/", {"email": "twin@example.com"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([m.to for m in mail.outbox], [["twin@example.com"]])

    def test_new_link_keeps_a_link_that_is_still_valid(self):
        self._register("user@example.com")
        mail.outbox.clear()
        self.client.post("/api/request-new-activation-link/", {"email": "USER@example.com"})
        self.assertEqual(mail.outbox, [])
        self._expire_link(CustomUser.objects.get())
        self.client.post("/api/request-new-activation-link/", {"email": "USER@example.com"})
        self.assertEqual(len(mail.outbox), 1)

    def test_new_link_without_a_usable_address_stays_neutral(self):
        for data in [{}, {"email": ["user@example.com"]}, {"email": 5}]:
            with self.subTest(data=data):
                cache.clear()
                response = self.client.post("/api/request-new-activation-link/", data, format="json")
                self.assertEqual(response.status_code, 200)
        self.assertEqual(mail.outbox, [])

    def test_new_link_with_a_body_that_is_no_json_object_is_rejected(self):
        self._user("user@example.com", is_active=False)
        for body in [[], ["user@example.com"], [{"email": "user@example.com"}], "user@example.com", 5]:
            with self.subTest(body=body):
                cache.clear()
                response = self.client.post("/api/request-new-activation-link/", body, format="json")
                self.assertEqual(response.status_code, 400)
        self.assertEqual(mail.outbox, [])


class MailWorkerTests(APITestCase):
    """
    Mails leave through the worker, so an SMTP or Redis outage never fails the request (VFX-52).
    """

    REGISTRATION = {
        "email": "neu@example.com",
        "password": "NeuUser123!",
        "confirmed_password": "NeuUser123!",
    }

    def setUp(self):
        cache.clear()
        self.user = CustomUser.objects.create_user(
            username="user", email="user@test.de", password="User123!", is_active=True
        )

    @patch("accounts_app.api.tasks.django_rq.get_queue")
    def test_registration_queues_the_mail_with_the_user_id_only(self, get_queue):
        response = self.client.post("/api/register/", self.REGISTRATION)
        self.assertEqual(response.status_code, 201)
        user = CustomUser.objects.get(email="neu@example.com")
        get_queue.assert_called_once_with("mail", autocommit=True)
        get_queue.return_value.enqueue.assert_called_once_with(deliver_activation_email, user.pk)
        self.assertEqual(len(mail.outbox), 0)

    @patch("accounts_app.api.tasks.django_rq.get_queue")
    def test_password_reset_queues_the_mail_with_the_user_id_only(self, get_queue):
        response = self.client.post("/api/password_reset/", {"email": "user@test.de"})
        self.assertEqual(response.status_code, 200)
        get_queue.assert_called_once_with("mail", autocommit=True)
        get_queue.return_value.enqueue.assert_called_once_with(deliver_password_reset_email, self.user.pk)
        self.assertEqual(len(mail.outbox), 0)

    @patch("accounts_app.api.tasks.django_rq.get_queue", side_effect=ConnectionError("redis down"))
    def test_registration_survives_a_redis_outage(self, _):
        with self.assertLogs("accounts_app.api.tasks", level="ERROR"):
            response = self.client.post("/api/register/", self.REGISTRATION)
        self.assertEqual(response.status_code, 201)

    @patch("accounts_app.api.tasks.django_rq.get_queue", side_effect=ConnectionError("redis down"))
    def test_password_reset_survives_a_redis_outage(self, _):
        with self.assertLogs("accounts_app.api.tasks", level="ERROR"):
            response = self.client.post("/api/password_reset/", {"email": "user@test.de"})
        self.assertEqual(response.status_code, 200)

    def test_worker_sends_the_activation_mail(self):
        self.user.activation_code = "code"
        self.user.save()
        deliver_activation_email(self.user.pk)
        self.assertEqual(mail.outbox[0].to, ["user@test.de"])

    def test_worker_sends_the_reset_mail(self):
        self.user.activation_code = "code"
        self.user.save()
        deliver_password_reset_email(self.user.pk)
        self.assertEqual(mail.outbox[0].to, ["user@test.de"])

    @patch("django.core.mail.EmailMultiAlternatives.send", side_effect=OSError("smtp down user@test.de"))
    def test_smtp_outage_is_logged_without_the_address(self, _):
        with self.assertLogs("accounts_app.api.tasks", level="ERROR") as logs:
            deliver_activation_email(self.user.pk)
        self.assertNotIn("user@test.de", "".join(logs.output))

    def test_deleted_account_is_skipped(self):
        user_id = self.user.pk
        self.user.delete()
        deliver_password_reset_email(user_id)
        self.assertEqual(len(mail.outbox), 0)


class MeEndpointTests(APITestCase):
    """
    /api/me/ returns the logged-in account and its role (VFX-26).
    """

    def setUp(self):
        self.admin = CustomUser.objects.create_user(
            username="me_admin", email="me-admin@test.de", password="pw", is_active=True, is_staff=True
        )
        self.member = CustomUser.objects.create_user(
            username="me_member", email="me-member@test.de", password="pw", is_active=True
        )

    def test_me_requires_login(self):
        self.assertEqual(self.client.get("/api/me/").status_code, 401)

    def test_me_returns_member_role(self):
        self.client.force_authenticate(user=self.member)
        response = self.client.get("/api/me/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["email"], "me-member@test.de")
        self.assertEqual(response.data["role"], "member")

    def test_me_returns_admin_role(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get("/api/me/")
        self.assertEqual(response.data["role"], "admin")


class IsAdminHelperTests(TestCase):
    """
    is_admin(user) is the single place that decides the admin role (VFX-26).
    """

    def test_staff_account_is_admin(self):
        user = CustomUser(username="helper_admin", email="helper-admin@test.de", is_staff=True)
        self.assertTrue(is_admin(user))

    def test_member_is_not_admin(self):
        user = CustomUser(username="helper_member", email="helper-member@test.de")
        self.assertFalse(is_admin(user))

    def test_anonymous_user_is_not_admin(self):
        self.assertFalse(is_admin(AnonymousUser()))


class CookieAndCsrfTests(APITestCase):
    """
    JWT cookies and CSRF protection (VFX-07, masterplan E6).

    Cookies are SameSite=Strict. Requests authenticated by cookie must also send the
    CSRF token; requests with an Authorization header cannot be forged and need none.
    """

    def setUp(self):
        cache.clear()
        self.password = "Secret123!"
        self.user = CustomUser.objects.create_user(
            username="csrf_user", email="csrf@test.de", password=self.password, is_active=True
        )
        self.client = APIClient(enforce_csrf_checks=True)

    def _login(self):
        response = self.client.post(
            "/api/login/", {"email": self.user.email, "password": self.password}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        return response

    def _delete_own_account(self, **extra):
        return self.client.delete("/api/delete-account/", {"confirm": True}, format="json", **extra)

    # --- COOKIES ---
    def test_login_sets_strict_secure_httponly_cookies(self):
        response = self._login()
        for name in ["access_token", "refresh_token"]:
            with self.subTest(cookie=name):
                cookie = response.cookies[name]
                self.assertEqual(cookie["samesite"], "Strict")
                self.assertTrue(cookie["secure"])
                self.assertTrue(cookie["httponly"])

    def test_login_sets_csrf_cookie(self):
        response = self._login()
        self.assertTrue(response.cookies["csrftoken"].value)

    def test_refresh_sets_strict_access_cookie(self):
        self._login()
        response = self.client.post("/api/token/refresh/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies["access_token"]["samesite"], "Strict")

    def test_login_works_with_existing_cookie_and_without_csrf_token(self):
        self._login()
        self._login()

    def test_login_rejects_form_post(self):
        # Login CSRF: a foreign page can submit an HTML form but cannot send JSON cross-site.
        response = self.client.post(
            "/api/login/",
            {"email": self.user.email, "password": self.password},
            format="multipart",
        )
        self.assertEqual(response.status_code, 415)
        self.assertNotIn("access_token", response.cookies)

    def test_login_rejects_urlencoded_post(self):
        response = self.client.post(
            "/api/login/",
            f"email={self.user.email}&password={self.password}",
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(response.status_code, 415)
        self.assertNotIn("access_token", response.cookies)

    # --- CSRF ---
    def test_cookie_request_without_csrf_token_is_rejected(self):
        self._login()
        response = self._delete_own_account()
        self.assertEqual(response.status_code, 403)
        self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_cookie_request_with_csrf_token_is_accepted(self):
        token = self._login().cookies["csrftoken"].value
        response = self._delete_own_account(HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 204)

    def test_safe_cookie_request_needs_no_csrf_token(self):
        self._login()
        self.assertEqual(self.client.get("/api/me/").status_code, 200)

    def test_header_auth_needs_no_csrf_token(self):
        client = APIClient(enforce_csrf_checks=True)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.user)}")
        response = client.delete("/api/delete-account/", {"confirm": True}, format="json")
        self.assertEqual(response.status_code, 204)


class StaleCookieTests(APITestCase):
    """
    Public account endpoints do not read the access cookie: an expired or broken one
    must not block sign-up, activation, a password reset or the logout.
    """

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        run_mail_jobs_inline(self)
        self.user = CustomUser.objects.create_user(
            username="stale", email="stale@test.de", password="Stale123!", is_active=True
        )

    def _stale_clients(self):
        expired = AccessToken.for_user(self.user)
        expired.set_exp(lifetime=-timedelta(minutes=1))
        for name, cookie in [("expired", str(expired)), ("broken", "not-a-token")]:
            client = APIClient()
            client.cookies["access_token"] = cookie
            yield name, client

    def _give_code(self, user):
        user.activation_code = "stalecode"
        user.activation_code_expiry = timezone.now() + timedelta(hours=1)
        user.save()
        return base64.urlsafe_b64encode(str(user.pk).encode()).decode()

    def test_stale_cookie_is_still_rejected_where_login_is_required(self):
        for name, client in self._stale_clients():
            with self.subTest(cookie=name):
                self.assertEqual(client.get("/api/me/").status_code, 401)

    def test_registration_works(self):
        for name, client in self._stale_clients():
            with self.subTest(cookie=name):
                data = {
                    "email": f"{name}@example.com",
                    "password": "NeuUser123!",
                    "confirmed_password": "NeuUser123!",
                }
                self.assertEqual(client.post("/api/register/", data, format="json").status_code, 201)

    def test_activation_works(self):
        for name, client in self._stale_clients():
            with self.subTest(cookie=name):
                user = CustomUser.objects.create_user(
                    username=name, email=f"{name}@example.com", password="NeuUser123!", is_active=False
                )
                uid = self._give_code(user)
                self.assertEqual(client.get(f"/api/activate/{uid}/stalecode/").status_code, 200)

    def test_new_activation_link_works(self):
        for name, client in self._stale_clients():
            with self.subTest(cookie=name):
                response = client.post(
                    "/api/request-new-activation-link/", {"email": "nobody@test.de"}, format="json"
                )
                self.assertEqual(response.status_code, 200)

    def test_password_reset_request_works(self):
        for name, client in self._stale_clients():
            with self.subTest(cookie=name):
                response = client.post("/api/password_reset/", {"email": "nobody@test.de"}, format="json")
                self.assertEqual(response.status_code, 200)

    def test_password_reset_confirm_works(self):
        for name, client in self._stale_clients():
            with self.subTest(cookie=name):
                uid = self._give_code(self.user)
                response = client.post(
                    f"/api/password_confirm/{uid}/stalecode/",
                    {"new_password": "NewPw123!x", "confirm_password": "NewPw123!x"},
                    format="json",
                )
                self.assertEqual(response.status_code, 200)

    def test_logout_clears_the_cookies(self):
        for name, client in self._stale_clients():
            with self.subTest(cookie=name):
                response = client.post("/api/logout/")
                self.assertEqual(response.status_code, 200)
                for cookie in ["access_token", "refresh_token"]:
                    self.assertEqual(response.cookies[cookie].value, "")
                    self.assertEqual(response.cookies[cookie]["max-age"], 0)


class ThrottlingTests(APITestCase):
    """
    Rate limits for anonymous auth endpoints (VFX-29).

    Login: 5 per minute per IP. Endpoints that send mail share 5 per hour per IP.
    The client IP is only taken from X-Forwarded-For when a trusted proxy is configured.
    """

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _login(self, **extra):
        return self.client.post(
            "/api/login/", {"email": "nobody@test.de", "password": "wrong"}, format="json", **extra
        )

    def test_login_is_limited_per_ip(self):
        for _ in range(5):
            self.assertEqual(self._login().status_code, 400)
        self.assertEqual(self._login().status_code, 429)

    def test_login_limit_is_per_ip(self):
        for _ in range(5):
            self._login(REMOTE_ADDR="10.0.0.1")
        self.assertEqual(self._login(REMOTE_ADDR="10.0.0.2").status_code, 400)

    def test_spoofed_forwarded_for_does_not_bypass_limit(self):
        for i in range(5):
            self._login(HTTP_X_FORWARDED_FOR=f"203.0.113.{i}")
        self.assertEqual(self._login(HTTP_X_FORWARDED_FOR="203.0.113.99").status_code, 429)

    def test_behind_one_proxy_the_forwarded_client_ip_counts(self):
        with override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}):
            for _ in range(5):
                self._login(HTTP_X_FORWARDED_FOR="203.0.113.1")
            self.assertEqual(self._login(HTTP_X_FORWARDED_FOR="203.0.113.1").status_code, 429)
            self.assertEqual(self._login(HTTP_X_FORWARDED_FOR="203.0.113.2").status_code, 400)

    def test_mail_endpoints_share_an_hourly_limit(self):
        requests = [
            ("/api/password_reset/", {"email": "nobody@test.de"}),
            ("/api/request-new-activation-link/", {"email": "nobody@test.de"}),
            ("/api/password_reset/", {"email": "nobody@test.de"}),
            ("/api/request-new-activation-link/", {"email": "nobody@test.de"}),
            ("/api/register/", {"email": "invalid"}),
        ]
        for url, data in requests:
            self.assertNotEqual(self.client.post(url, data, format="json").status_code, 429)
        for url, data in requests:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, data, format="json").status_code, 429)

    def test_mail_limit_is_per_ip_even_with_a_login_cookie(self):
        # A logged-in account must not get a counter of its own: demo accounts are free to start.
        def reset_request_as(name):
            user = CustomUser.objects.create_user(
                username=name, email=f"{name}@test.de", password="pw", is_active=True
            )
            client = APIClient()
            client.cookies["access_token"] = str(AccessToken.for_user(user))
            return client.post("/api/password_reset/", {"email": "nobody@test.de"}, format="json")

        for number in range(5):
            self.assertEqual(reset_request_as(f"account{number}").status_code, 200)
        self.assertEqual(reset_request_as("account5").status_code, 429)


@override_settings(
    # Admin pages need static files; the manifest only exists after collectstatic (prod image).
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class AdminLoginThrottlingTests(APITestCase):
    """
    The Django admin login, also used by the RQ dashboard, has the same limit as the API login
    (X5 finding 3): 5 POST per minute per IP, with one counter for both.
    """

    url = "/admin/login/"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _login(self, password="wrong", **extra):
        return self.client.post(self.url, {"username": "root@test.de", "password": password}, **extra)

    def test_login_is_limited_per_ip(self):
        for _ in range(5):
            self.assertEqual(self._login().status_code, 200)
        response = self._login()
        self.assertEqual(response.status_code, 429)
        self.assertTrue(response["Retry-After"])

    def test_limit_is_per_ip(self):
        for _ in range(5):
            self._login(REMOTE_ADDR="10.0.0.1")
        self.assertEqual(self._login(REMOTE_ADDR="10.0.0.2").status_code, 200)

    def test_spoofed_forwarded_for_does_not_bypass_limit(self):
        for i in range(5):
            self._login(HTTP_X_FORWARDED_FOR=f"203.0.113.{i}")
        self.assertEqual(self._login(HTTP_X_FORWARDED_FOR="203.0.113.99").status_code, 429)

    def test_behind_one_proxy_the_forwarded_client_ip_counts(self):
        with override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}):
            for _ in range(5):
                self._login(HTTP_X_FORWARDED_FOR="203.0.113.1")
            self.assertEqual(self._login(HTTP_X_FORWARDED_FOR="203.0.113.1").status_code, 429)
            self.assertEqual(self._login(HTTP_X_FORWARDED_FOR="203.0.113.2").status_code, 200)

    def test_over_the_limit_no_password_is_checked(self):
        with patch("django.contrib.auth.forms.authenticate", return_value=None) as authenticate:
            for _ in range(5):
                self._login()
            self.assertEqual(authenticate.call_count, 5)
            self.assertEqual(self._login().status_code, 429)
            self.assertEqual(authenticate.call_count, 5)

    def test_more_history_than_the_rate_still_answers_429(self):
        # Right after lowering THROTTLE_RATE_LOGIN the counter can hold more entries than allowed;
        # then the throttle knows no wait time and returns None.
        key = AdminLoginThrottle.cache_format % {"scope": "login", "ident": "127.0.0.1"}
        cache.set(key, [time.time()] * 10, 60)
        response = self._login()
        self.assertEqual(response.status_code, 429)
        self.assertFalse(response.has_header("Retry-After"))

    def test_get_stays_free(self):
        for _ in range(6):
            self._login()
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_api_login_and_admin_login_share_one_counter(self):
        for _ in range(5):
            self.client.post(
                "/api/login/", {"email": "nobody@test.de", "password": "wrong"}, format="json"
            )
        self.assertEqual(self._login().status_code, 429)

    def test_staff_can_still_log_in(self):
        CustomUser.objects.create_superuser(username="root", email="root@test.de", password="Root123!")
        response = self._login(password="Root123!")
        self.assertEqual(response.status_code, 302)


class DemoAccountTests(APITestCase):
    """
    Demo accounts (VFX-28, masterplan E11, G2, G5, G6).

    One click, no mail, member rights, expires after 2 hours. At most 5 demos per hour
    per IP and 20 active at once; a cleanup command hard-deletes expired demos with
    their uploads.
    """

    url = "/api/demo/"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _start(self, client=None, **extra):
        return (client or self.client).post(self.url, {}, format="json", **extra)

    def _demo(self, age=timedelta(0)):
        email = f"demo-{CustomUser.objects.count()}@demo.invalid"
        user = CustomUser.objects.create_user(
            username=email, email=email, is_active=True, is_demo=True
        )
        CustomUser.objects.filter(pk=user.pk).update(date_joined=timezone.now() - age)
        user.refresh_from_db()
        return user

    # --- START ---
    def test_start_creates_demo_and_logs_in(self):
        response = self._start()
        self.assertEqual(response.status_code, 201)
        for name in ["access_token", "refresh_token", "csrftoken"]:
            self.assertTrue(response.cookies[name].value)
        me = self.client.get("/api/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data["role"], "demo")
        user = CustomUser.objects.get(pk=me.data["id"])
        self.assertTrue(user.is_demo)
        self.assertTrue(user.is_active)
        self.assertFalse(user.has_usable_password())

    def test_demo_cookies_expire_with_the_demo(self):
        response = self._start()
        self.assertLessEqual(int(response.cookies["refresh_token"]["max-age"]), 2 * 60 * 60)

    def test_start_sends_no_mail(self):
        self._start()
        self.assertEqual(len(mail.outbox), 0)

    def test_start_rejects_form_post(self):
        # Like login CSRF: a foreign page must not log visitors into a demo account.
        for content_type in ["application/x-www-form-urlencoded", "multipart/form-data", "text/plain"]:
            with self.subTest(content_type=content_type):
                response = self.client.post(self.url, "", content_type=content_type)
                self.assertEqual(response.status_code, 415)
        self.assertFalse(CustomUser.objects.filter(is_demo=True).exists())

    def test_demo_cannot_log_in_with_password(self):
        self._start()
        user = CustomUser.objects.get(is_demo=True)
        response = self.client.post(
            "/api/login/", {"email": user.email, "password": ""}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    # --- LIMITS ---
    def test_start_is_limited_per_ip(self):
        for _ in range(5):
            self.assertEqual(self._start(APIClient()).status_code, 201)
        self.assertEqual(self._start(APIClient()).status_code, 429)

    def test_at_most_20_active_demos(self):
        for _ in range(20):
            self._demo()
        response = self._start()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(CustomUser.objects.filter(is_demo=True).count(), 20)

    def test_expired_demos_do_not_count_as_active(self):
        for _ in range(20):
            self._demo(age=timedelta(hours=3))
        self.assertEqual(self._start().status_code, 201)

    # --- EXPIRY ---
    def test_expired_demo_is_rejected_before_cleanup(self):
        user = self._demo(age=timedelta(hours=2, minutes=1))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
        self.assertEqual(client.get("/api/me/").status_code, 401)

    def test_fresh_demo_is_accepted(self):
        user = self._demo(age=timedelta(hours=1, minutes=59))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
        self.assertEqual(client.get("/api/me/").status_code, 200)

    # --- CLEANUP ---
    def test_cleanup_deletes_only_expired_demos(self):
        expired = self._demo(age=timedelta(hours=3))
        fresh = self._demo(age=timedelta(hours=1))
        old_member = CustomUser.objects.create_user(
            username="member", email="member@test.de", is_active=True
        )
        CustomUser.objects.filter(pk=old_member.pk).update(
            date_joined=timezone.now() - timedelta(days=30)
        )
        out = StringIO()
        call_command("delete_expired_demos", stdout=out)
        self.assertFalse(CustomUser.objects.filter(pk=expired.pk).exists())
        self.assertTrue(CustomUser.objects.filter(pk=fresh.pk).exists())
        self.assertTrue(CustomUser.objects.filter(pk=old_member.pk).exists())
        self.assertIn("1", out.getvalue())


class RefreshInactiveAccountTests(APITestCase):
    """
    A refresh token must not outlive the account it belongs to (VFX-53).
    """

    def setUp(self):
        cache.clear()
        self.user = CustomUser.objects.create_user(
            username="user", email="user@test.de", password="User123!", is_active=True
        )
        self.client.cookies["refresh_token"] = str(RefreshToken.for_user(self.user))

    def refresh(self):
        return self.client.post("/api/token/refresh/")

    def test_active_account_gets_a_new_access_token(self):
        response = self.refresh()
        self.assertEqual(response.status_code, 200)
        self.assertIn("access_token", response.cookies)

    def test_deactivated_account_gets_no_new_access_token(self):
        CustomUser.objects.filter(pk=self.user.pk).update(is_active=False)
        response = self.refresh()
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("access_token", response.cookies)

    def test_deleted_account_gets_no_new_access_token(self):
        self.user.delete()
        response = self.refresh()
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("access_token", response.cookies)


class RefreshRotationTests(APITestCase):
    """
    Every refresh replaces the refresh token (VFX-45). The old one is revoked; only for a
    short time it still leads to the same successor, so parallel tabs stay logged in.
    """

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = CustomUser.objects.create_user(
            username="user", email="user@test.de", password="User123!", is_active=True
        )
        self.refresh_token = str(older_session(self.user))

    def refresh(self, token=None):
        client = APIClient()
        client.cookies["refresh_token"] = token or self.refresh_token
        return client.post("/api/token/refresh/")

    def logout(self, token):
        client = APIClient()
        client.cookies["refresh_token"] = token
        return client.post("/api/logout/")

    def test_refresh_sets_a_new_refresh_cookie(self):
        cookie = self.refresh().cookies["refresh_token"]
        self.assertNotEqual(cookie.value, self.refresh_token)
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])

    def test_new_tokens_are_accepted(self):
        cookies = self.refresh().cookies
        client = APIClient()
        client.cookies["access_token"] = cookies["access_token"].value
        self.assertEqual(client.get("/api/me/").status_code, 200)
        self.assertEqual(self.refresh(cookies["refresh_token"].value).status_code, 200)

    def test_rotation_does_not_extend_the_session(self):
        old = older_session(self.user, lifetime=timedelta(hours=1))
        cookie = self.refresh(str(old)).cookies["refresh_token"]
        self.assertEqual(RefreshToken(cookie.value)["exp"], old["exp"])
        self.assertAlmostEqual(cookie["max-age"], 3600, delta=5)

    def test_old_token_is_rejected_after_the_grace_period(self):
        self.refresh()
        # The cache entry expires after the grace period.
        cache.clear()
        response = self.refresh()
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("access_token", response.cookies)

    def test_second_tab_gets_the_same_successor(self):
        first = self.refresh()
        second = self.refresh()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.cookies["refresh_token"].value, second.cookies["refresh_token"].value
        )

    def test_fresh_token_is_kept(self):
        # Otherwise a script could add rows to the token list with every request.
        fresh = str(issue(self.user))
        rows = OutstandingToken.objects.count()
        response = self.refresh(fresh)
        self.assertEqual(response.cookies["refresh_token"].value, fresh)
        self.assertIn("access_token", response.cookies)
        self.assertEqual(OutstandingToken.objects.count(), rows)
        self.logout(fresh)
        self.assertEqual(self.refresh(fresh).status_code, 401)

    @override_settings(CACHES=UNREACHABLE_REDIS)
    def test_refresh_and_logout_work_without_redis(self):
        self.assertEqual(self.refresh().status_code, 200)
        # Already replaced, so the logout looks for the successor in the cache.
        response = self.logout(self.refresh_token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies["refresh_token"].value, "")

    def test_database_holds_no_usable_token(self):
        self.refresh()
        self.client.post(
            "/api/login/", {"email": "user@test.de", "password": "User123!"}, format="json"
        )
        active = OutstandingToken.objects.filter(blacklistedtoken=None)
        self.assertEqual(active.count(), 2)
        self.assertEqual(set(active.values_list("token", flat=True)), {""})

    def test_demo_session_ends_with_the_demo(self):
        start = self.client.post("/api/demo/", {}, format="json")
        token = RefreshToken(start.cookies["refresh_token"].value)
        lifetime = token["exp"] - timezone.now().timestamp()
        self.assertAlmostEqual(lifetime, 2 * 60 * 60, delta=5)
        token.set_iat(at_time=timezone.now() - timedelta(minutes=25))
        renewed = self.refresh(str(token)).cookies["refresh_token"]
        self.assertAlmostEqual(renewed["max-age"], 2 * 60 * 60, delta=5)

    def test_token_from_before_the_blacklist_still_works(self):
        # Sessions started before the deploy have no row in the token list.
        OutstandingToken.objects.all().delete()
        self.assertEqual(self.refresh().status_code, 200)

    def test_expired_and_forged_tokens_are_rejected(self):
        expired = RefreshToken.for_user(self.user)
        expired.set_exp(lifetime=-timedelta(minutes=1))
        header, payload, _ = self.refresh_token.split(".")
        forged = f"{header}.{payload}.{'A' * 43}"
        for name, token in [("expired", str(expired)), ("forged", forged), ("broken", "x")]:
            with self.subTest(token=name):
                self.assertEqual(self.refresh(token).status_code, 401)
        self.assertEqual(BlacklistedToken.objects.count(), 0)

    # --- LOGOUT ---
    def test_logout_revokes_the_refresh_token(self):
        self.assertEqual(self.logout(self.refresh_token).status_code, 200)
        self.assertEqual(self.refresh().status_code, 401)

    def test_logout_revokes_the_successor_of_a_parallel_refresh(self):
        successor = self.refresh().cookies["refresh_token"].value
        # The logout still carried the old cookie.
        self.logout(self.refresh_token)
        self.assertEqual(self.refresh(successor).status_code, 401)
        self.assertEqual(self.refresh(self.refresh_token).status_code, 401)

    def test_logout_after_a_refresh_closes_the_grace_period(self):
        successor = self.refresh().cookies["refresh_token"].value
        self.logout(successor)
        self.assertEqual(self.refresh(self.refresh_token).status_code, 401)

    def test_logout_without_a_valid_token_still_succeeds(self):
        expired = RefreshToken.for_user(self.user)
        expired.set_exp(lifetime=-timedelta(minutes=1))
        for name, token in [("expired", str(expired)), ("broken", "not-a-token")]:
            with self.subTest(token=name):
                response = self.logout(token)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.cookies["refresh_token"].value, "")
        with self.subTest(token="missing"):
            self.assertEqual(APIClient().post("/api/logout/").status_code, 200)
        with self.subTest(token="twice"):
            self.logout(self.refresh_token)
            self.assertEqual(self.logout(self.refresh_token).status_code, 200)

    def test_logout_leaves_other_sessions_alone(self):
        other = str(older_session(self.user))
        self.logout(self.refresh_token)
        self.assertEqual(self.refresh(other).status_code, 200)

    def test_logout_clears_the_cookies_without_the_database(self):
        for error in [OperationalError, InterfaceError]:
            with self.subTest(error=error.__name__), patch(
                "accounts_app.api.tokens._lock_account", side_effect=error
            ), self.assertLogs("accounts_app.api.views", "ERROR"):
                response = self.logout(self.refresh_token)
                self.assertEqual(response.status_code, 200)
                for name in ["access_token", "refresh_token"]:
                    self.assertEqual(response.cookies[name].value, "")

    def test_logout_after_account_deletion_stores_nothing(self):
        self.user.delete()
        self.assertEqual(self.logout(self.refresh_token).status_code, 200)
        self.assertEqual(OutstandingToken.objects.count(), 0)

    def test_revoking_a_token_from_before_the_deploy_stores_only_its_id(self):
        OutstandingToken.objects.all().delete()
        self.logout(self.refresh_token)
        self.assertEqual(OutstandingToken.objects.get().token, "")
        self.assertEqual(self.refresh().status_code, 401)

    # --- PASSWORD RESET ---
    def test_password_reset_ends_every_session(self):
        sessions = {
            "this device": self.refresh_token,
            "second device": str(older_session(self.user)),
            "just logged in": str(issue(self.user)),
        }
        give_reset_code(self.user)
        self.assertEqual(confirm_password_reset(self.user).status_code, 200)
        for name, token in sessions.items():
            with self.subTest(session=name):
                response = self.refresh(token)
                self.assertEqual(response.status_code, 401)
                self.assertNotIn("access_token", response.cookies)

    def test_password_reset_closes_the_grace_period(self):
        successor = self.refresh().cookies["refresh_token"].value
        give_reset_code(self.user)
        confirm_password_reset(self.user)
        self.assertEqual(self.refresh(self.refresh_token).status_code, 401)
        self.assertEqual(self.refresh(successor).status_code, 401)

    def test_password_reset_leaves_other_accounts_alone(self):
        other = CustomUser.objects.create_user(
            username="other", email="other@test.de", password="User123!", is_active=True
        )
        token = str(older_session(other))
        give_reset_code(self.user)
        self.assertEqual(confirm_password_reset(self.user).status_code, 200)
        self.assertEqual(self.refresh(token).status_code, 200)

    def test_login_after_a_password_reset_starts_a_new_session(self):
        give_reset_code(self.user)
        confirm_password_reset(self.user)
        login = self.client.post(
            "/api/login/", {"email": "user@test.de", "password": "NewPw123!"}, format="json"
        )
        self.assertEqual(self.refresh(login.cookies["refresh_token"].value).status_code, 200)

    def _login(self, password):
        return APIClient().post(
            "/api/login/", {"email": "user@test.de", "password": password}, format="json"
        )

    def test_login_overtaken_by_a_password_reset_is_rejected(self):
        # The old password was still right when it was checked.
        def check_then_reset(**kwargs):
            user = authenticate(**kwargs)
            give_reset_code(self.user)
            self.assertEqual(confirm_password_reset(self.user).status_code, 200)
            return user

        with patch("accounts_app.api.serializers.authenticate", check_then_reset):
            response = self._login("User123!")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), self._login("wrong").json())
        self.assertNotIn("refresh_token", response.cookies)
        self.assertFalse(OutstandingToken.objects.filter(blacklistedtoken=None).exists())

    def test_new_reset_mail_does_not_bring_back_the_old_password(self):
        # The request has read the account before the reset and saves it afterwards.
        def reset_then_code():
            give_reset_code(self.user)
            self.assertEqual(confirm_password_reset(self.user).status_code, 200)
            return generate_activation_code()

        run_mail_jobs_inline(self)
        with patch("accounts_app.api.views.generate_activation_code", reset_then_code):
            response = APIClient().post(
                "/api/password_reset/", {"email": "user@test.de"}, format="json"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._login("User123!").status_code, 400)
        self.assertEqual(self._login("NewPw123!").status_code, 200)

    def test_failed_password_reset_keeps_the_sessions(self):
        for name, password, expires_in in [
            ("weak password", "1", timedelta(hours=1)),
            ("expired link", "NewPw123!", -timedelta(minutes=1)),
        ]:
            with self.subTest(reason=name):
                token = str(older_session(self.user))
                give_reset_code(self.user, expires_in)
                self.assertEqual(confirm_password_reset(self.user, password).status_code, 400)
                self.assertEqual(self.refresh(token).status_code, 200)

    def test_password_stays_if_the_sessions_cannot_be_ended(self):
        give_reset_code(self.user)
        with patch(
            "accounts_app.api.views.revoke_all", side_effect=OperationalError
        ), self.assertLogs("accounts_app.api.views", "ERROR"):
            self.assertEqual(confirm_password_reset(self.user).status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("User123!"))

    # --- CLEANUP ---
    def test_deleting_an_account_deletes_its_tokens(self):
        # The privacy page promises immediate deletion, revoked tokens included.
        other = CustomUser.objects.create_user(
            username="other", email="other@test.de", password="User123!", is_active=True
        )
        issue(other)
        self.logout(self.refresh_token)
        issue(self.user)
        CustomUser.objects.filter(pk=self.user.pk).delete()
        self.assertEqual(OutstandingToken.objects.get().user_id, other.pk)
        self.assertEqual(BlacklistedToken.objects.count(), 0)

    def test_cleanup_deletes_expired_tokens_even_if_a_demo_fails(self):
        OutstandingToken.objects.update(expires_at=timezone.now() - timedelta(days=1))
        with patch(
            "accounts_app.management.commands.delete_expired_demos.CustomUser.objects.expired_demos"
        ) as demos:
            demos.return_value.delete.side_effect = OSError
            with self.assertRaises(OSError):
                call_command("delete_expired_demos", stdout=StringIO())
        self.assertEqual(OutstandingToken.objects.count(), 0)

    def test_cleanup_deletes_only_expired_tokens(self):
        self.logout(self.refresh_token)
        expired = OutstandingToken.objects.create(
            user=self.user, jti="old", token="x", expires_at=timezone.now() - timedelta(days=1)
        )
        BlacklistedToken.objects.create(token=expired)
        call_command("delete_expired_demos", stdout=StringIO())
        self.assertFalse(OutstandingToken.objects.filter(pk=expired.pk).exists())
        self.assertEqual(BlacklistedToken.objects.count(), 1)
        self.assertEqual(self.refresh().status_code, 401)


@skipUnless(connection.vendor == "postgresql", "needs real row locks and foreign keys")
class RefreshDatabaseTests(TransactionTestCase):
    """
    Behaviour of the database itself: requests at the same moment and the older image.
    """

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = CustomUser.objects.create_user(
            username="user", email="user@test.de", password="User123!", is_active=True
        )
        self.refresh_token = str(older_session(self.user))

    def test_parallel_refreshes_all_succeed_with_one_successor(self):
        tabs = 6
        barrier = Barrier(tabs)

        def refresh(_):
            try:
                client = APIClient()
                client.cookies["refresh_token"] = self.refresh_token
                barrier.wait()
                response = client.post("/api/token/refresh/")
                return response.status_code, response.cookies["refresh_token"].value
            finally:
                connection.close()

        with ThreadPoolExecutor(tabs) as pool:
            results = list(pool.map(refresh, range(tabs)))
        self.assertEqual([code for code, _ in results], [200] * tabs)
        self.assertEqual(len({token for _, token in results}), 1)

    def test_requests_during_account_deletion_wait_and_store_nothing(self):
        def send(path):
            try:
                client = APIClient()
                client.cookies["refresh_token"] = self.refresh_token
                return client.post(path).status_code
            finally:
                connection.close()

        with ThreadPoolExecutor(2) as pool:
            with transaction.atomic():
                self.user.delete()
                refresh = pool.submit(send, "/api/token/refresh/")
                logout = pool.submit(send, "/api/logout/")
                # Both still see the account and must wait for this transaction.
                time.sleep(1)
                self.assertFalse(refresh.done() or logout.done())
            self.assertEqual(refresh.result(), 401)
            self.assertEqual(logout.result(), 200)
        self.assertEqual(OutstandingToken.objects.count(), 0)

    def _run_during(self, target, request):
        """
        Patch a function so that another request arrives right before it runs. Return the
        future of that request, which must wait for the running transaction.
        """
        module, name = target.rsplit(".", 1)
        original = getattr(import_module(module), name)
        pool = ThreadPoolExecutor(1)
        self.addCleanup(pool.shutdown)
        waiting = []

        def send():
            try:
                return request()
            finally:
                connection.close()

        def pause(*args):
            if not waiting:
                waiting.append(pool.submit(send))
                time.sleep(1)
                self.assertFalse(waiting[0].done())
            return original(*args)

        patcher = patch(target, pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        return waiting

    def _refresh(self, token):
        client = APIClient()
        client.cookies["refresh_token"] = token
        return client.post("/api/token/refresh/")

    def test_refresh_during_a_password_reset_is_rejected(self):
        give_reset_code(self.user)
        waiting = self._run_during(
            "accounts_app.api.views.revoke_all", lambda: self._refresh(self.refresh_token)
        )
        self.assertEqual(confirm_password_reset(self.user).status_code, 200)
        self.assertEqual(waiting[0].result().status_code, 401)

    def test_login_with_the_old_password_during_a_reset_is_rejected(self):
        give_reset_code(self.user)
        waiting = self._run_during(
            "accounts_app.api.views.revoke_all",
            lambda: APIClient().post(
                "/api/login/", {"email": "user@test.de", "password": "User123!"}, format="json"
            ),
        )
        self.assertEqual(confirm_password_reset(self.user).status_code, 200)
        self.assertEqual(waiting[0].result().status_code, 400)
        self.assertFalse(OutstandingToken.objects.filter(blacklistedtoken=None).exists())

    def test_password_reset_during_a_refresh_revokes_the_successor(self):
        give_reset_code(self.user)
        waiting = self._run_during(
            "accounts_app.api.tokens._remember_successor",
            lambda: confirm_password_reset(self.user),
        )
        successor = self._refresh(self.refresh_token).cookies["refresh_token"].value
        self.assertEqual(waiting[0].result().status_code, 200)
        self.assertEqual(self._refresh(successor).status_code, 401)
        self.assertEqual(self._refresh(self.refresh_token).status_code, 401)

    def test_older_image_can_still_delete_accounts(self):
        # After a rollback Django does not know the token table, so only the database
        # itself can detach the rows.
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM accounts_app_customuser WHERE id = %s", [self.user.pk]
            )
        self.assertIsNone(OutstandingToken.objects.get().user_id)
