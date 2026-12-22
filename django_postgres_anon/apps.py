from django.apps import AppConfig


class DjangoPostgresAnonConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "django_postgres_anon"
    verbose_name = "PostgreSQL Anonymizer"

    def ready(self):
        from django_postgres_anon import checks  # noqa: F401
