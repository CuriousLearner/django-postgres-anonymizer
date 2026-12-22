from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from django_postgres_anon.utils import anon_version_error, create_operation_log, installed_anon_version, quote_ident


class Command(BaseCommand):
    help = "Initialize PostgreSQL anonymizer extension and enable dynamic masking"

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Force re-initialization even if already setup")

    def handle(self, *args, **options):
        try:
            with connection.cursor() as cursor:
                # Check if extension exists
                cursor.execute("SELECT 1 FROM pg_extension WHERE extname='anon';")
                exists = cursor.fetchone() is not None

                if exists and not options["force"]:
                    # The extension can exist without its fake data, e.g. in a database created from a template
                    cursor.execute("SELECT anon.is_initialized();")
                    if cursor.fetchone()[0]:
                        self._enable_dynamic_masking(cursor)
                        self.stdout.write(self.style.SUCCESS("PostgreSQL Anonymizer extension already initialized"))
                        self._warn_about_old_release()
                        return

                if not exists:
                    self.stdout.write("Installing anon extension...")
                    cursor.execute("CREATE EXTENSION IF NOT EXISTS anon CASCADE;")

                # Initialize anon
                self.stdout.write("Initializing anonymizer...")
                cursor.execute("SELECT anon.init();")
                self._enable_dynamic_masking(cursor)

                # Get version info
                cursor.execute("SELECT anon.version();")
                version = cursor.fetchone()[0]

                # Check configuration
                cursor.execute("SHOW anon.privacy_by_default;")
                privacy_default = cursor.fetchone()[0]

                self.stdout.write(self.style.SUCCESS("✅ Anonymizer initialized successfully!"))
                self.stdout.write(f"   Version: {version}")
                self.stdout.write(f"   Privacy by default: {privacy_default}")
                self._warn_about_old_release()

                create_operation_log(
                    operation="init",
                    details={"version": version, "privacy_by_default": privacy_default, "forced": options["force"]},
                )

        except Exception as e:
            create_operation_log(operation="init", success=False, error_message=str(e))
            raise CommandError(f"Failed to initialize anonymizer: {e}")

    def _warn_about_old_release(self):
        # The extension is set up, but masked queries are refused on this release
        version_error = anon_version_error(installed_anon_version())
        if version_error:
            self.stdout.write(self.style.WARNING(f"⚠️ {version_error}"))

    @staticmethod
    def _enable_dynamic_masking(cursor):
        """Turn on transparent dynamic masking, without which masked roles see real data."""
        # The setting only exists while the anon library is loaded; otherwise ALTER DATABASE would
        # store a value that nothing reads and masked roles would still see real data
        cursor.execute("SELECT 1 FROM pg_settings WHERE name = 'anon.transparent_dynamic_masking'")
        if cursor.fetchone() is None:
            raise CommandError(
                "The anon library is not loaded. Add 'anon' to shared_preload_libraries (then restart PostgreSQL) "
                "or session_preload_libraries."
            )
        cursor.execute("SELECT current_database()")
        database = cursor.fetchone()[0]
        # ALTER DATABASE covers new connections, SET covers the current one
        cursor.execute(f"ALTER DATABASE {quote_ident(database)} SET anon.transparent_dynamic_masking = on")
        cursor.execute("SET anon.transparent_dynamic_masking = on")
