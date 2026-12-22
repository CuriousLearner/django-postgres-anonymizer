from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from django_postgres_anon.utils import anon_version_error, create_operation_log, installed_anon_version, quote_ident


class Command(BaseCommand):
    help = "Initialize PostgreSQL anonymizer extension and enable dynamic masking"

    def handle(self, *args, **options):
        try:
            with connection.cursor() as cursor:
                # The setting only exists while the anon library is loaded. Asked first, because CREATE EXTENSION loads
                # the library, but for this connection only. Without the extension's files it fails, and says so
                cursor.execute(
                    """
                    SELECT EXISTS (SELECT FROM pg_settings WHERE name = 'anon.transparent_dynamic_masking')
                        OR NOT EXISTS (SELECT FROM pg_available_extensions WHERE name = 'anon')
                    """
                )
                if not cursor.fetchone()[0]:
                    # ALTER DATABASE would store a value that nothing reads, and masked roles would see real data
                    raise CommandError(
                        "The anon library is not loaded. Add 'anon' to shared_preload_libraries (then restart "
                        "PostgreSQL) or session_preload_libraries. Open connections, also those of a connection "
                        "pooler, keep the old setting."
                    )

                if installed_anon_version() is None:
                    self.stdout.write("Installing anon extension...")
                    cursor.execute("CREATE EXTENSION IF NOT EXISTS anon CASCADE;")

                # The extension can exist without its fake data, e.g. in a database created from a template
                cursor.execute("SELECT anon.is_initialized();")
                message = "PostgreSQL Anonymizer extension already initialized"
                if not cursor.fetchone()[0]:
                    self.stdout.write("Initializing anonymizer...")
                    cursor.execute("SELECT anon.init();")
                    message = "Anonymizer initialized successfully!"

                self._enable_dynamic_masking(cursor)

                version = installed_anon_version()

                # Check configuration
                cursor.execute("SHOW anon.privacy_by_default;")
                privacy_default = cursor.fetchone()[0]

                self.stdout.write(self.style.SUCCESS(message))
                self.stdout.write(f"   Version: {version}")
                self.stdout.write(f"   Privacy by default: {privacy_default}")
                version_error = anon_version_error(version)
                if version_error:  # masked queries are refused on this release
                    self.stdout.write(self.style.WARNING(version_error))

                create_operation_log(
                    operation="init", details={"version": version, "privacy_by_default": privacy_default}
                )

        except Exception as e:
            create_operation_log(operation="init", success=False, error_message=str(e))
            raise CommandError(f"Failed to initialize anonymizer: {e}")

    @staticmethod
    def _enable_dynamic_masking(cursor):
        """Turn on transparent dynamic masking, without which masked roles see real data."""
        cursor.execute("SELECT current_database()")
        database = cursor.fetchone()[0]
        # ALTER DATABASE covers new connections, SET covers the current one
        cursor.execute(f"ALTER DATABASE {quote_ident(database)} SET anon.transparent_dynamic_masking = on")
        cursor.execute("SET anon.transparent_dynamic_masking = on")
