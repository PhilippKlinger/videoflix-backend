from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'accounts_app'

    def ready(self):
        from .api import signals  # noqa: F401
