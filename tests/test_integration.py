"""
Function-based integration tests for django-postgres-anonymizer

These tests require a PostgreSQL database with the anon extension installed.
They test the full workflow from initialization to anonymization.
"""

import shutil
from io import StringIO

import pytest
import yaml
from django.contrib.auth.models import AnonymousUser, User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.http import HttpRequest

from django_postgres_anon.middleware import AnonRoleMiddleware
from django_postgres_anon.models import MaskingLog, MaskingPreset, MaskingRule
from django_postgres_anon.utils import (
    generate_remove_anonymization_sql,
    get_table_columns,
    validate_anon_extension,
    validate_function_syntax,
)


@pytest.fixture
def clean_database():
    """Ensure clean state for integration tests"""
    MaskingRule.objects.all().delete()
    MaskingLog.objects.all().delete()
    yield
    # Cleanup after test
    MaskingRule.objects.all().delete()
    MaskingLog.objects.all().delete()


@pytest.fixture
def test_user():
    """Create a test user for anonymization"""
    user = User.objects.create_user(username="testuser", email="test@example.com", first_name="John", last_name="Doe")
    yield user
    user.delete()


@pytest.mark.django_db
def test_full_anonymization_workflow(clean_database, test_user):
    """Test complete workflow: init -> create rules -> apply -> verify"""
    # Step 1: Initialize extension (force to ensure it runs even if already exists)
    call_command("anon_init", force=True, stdout=StringIO())

    init_log = MaskingLog.objects.filter(operation="init").order_by("-timestamp").first()
    assert init_log is not None
    assert init_log.success is True

    # Step 2: Create masking rules
    email_rule = MaskingRule.objects.create(
        table_name="auth_user", column_name="email", function_expr="anon.fake_email()"
    )
    name_rule = MaskingRule.objects.create(
        table_name="auth_user", column_name="first_name", function_expr="anon.fake_first_name()"
    )

    # Step 3: Apply anonymization
    call_command("anon_apply", stdout=StringIO())

    apply_log = MaskingLog.objects.filter(operation="apply").first()
    assert apply_log is not None
    assert apply_log.success is True

    # Step 4: Verify rules were marked as applied
    email_rule.refresh_from_db()
    name_rule.refresh_from_db()
    assert email_rule.applied_at is not None
    assert name_rule.applied_at is not None


@pytest.mark.django_db
def test_anon_status_command(clean_database):
    """anon_status reports the installed extension"""
    out = StringIO()

    call_command("anon_status", stdout=out)

    assert "Extension: ✅ Installed" in out.getvalue()


@pytest.mark.django_db
def test_preset_loading_integration(clean_database, tmp_path):
    """Test loading presets from YAML files"""
    yaml_file = tmp_path / "preset.yaml"
    yaml_file.write_text(
        yaml.dump(
            {
                "name": "test_preset",
                "preset_type": "custom",
                "description": "Test preset for integration",
                "rules": [{"table_name": "auth_user", "column_name": "email", "function_expr": "anon.fake_email()"}],
            }
        )
    )

    call_command("anon_load_yaml", str(yaml_file), stdout=StringIO())

    preset = MaskingPreset.objects.get(name="test_preset")
    assert preset.preset_type == "custom"
    assert preset.rules.count() == 1

    rule = preset.rules.first()
    assert rule.table_name == "auth_user"
    assert rule.column_name == "email"
    assert rule.function_expr == "anon.fake_email()"


@pytest.mark.django_db
def test_anon_extension_validation():
    """The test database has the anon extension installed"""
    assert validate_anon_extension() is True


@pytest.mark.django_db
def test_table_column_introspection():
    """Test table column introspection"""
    columns = get_table_columns("auth_user")

    column_names = [col["column_name"] for col in columns]
    assert "username" in column_names
    assert "email" in column_names
    assert "first_name" in column_names


@pytest.mark.django_db
def test_middleware_integration(clean_database, test_user):
    """Users outside the masked groups pass through the middleware unmasked"""
    middleware = AnonRoleMiddleware(lambda request: "response")
    request = HttpRequest()

    request.user = AnonymousUser()
    assert middleware(request) == "response"

    request.user = test_user
    assert middleware(request) == "response"


def test_masking_rule_validation():
    """Test masking rule validation"""
    assert validate_function_syntax("anon.fake_email()") is True


@pytest.mark.django_db(transaction=True)
def test_backup_and_restore_workflow(clean_database, test_user, tmp_path):
    """Test backup creation and data dump functionality"""
    if not shutil.which("pg_dump"):
        pytest.skip("pg_dump not available in test environment")

    MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    dump_file = tmp_path / "dump.sql"

    try:
        call_command("anon_dump", str(dump_file), stdout=StringIO())
    finally:
        # The dump applies the rule; remove its label so later tests see auth_user unmasked
        with connection.cursor() as cursor:
            cursor.execute(generate_remove_anonymization_sql("auth_user", "email"))

    content = dump_file.read_text()
    assert "CREATE TABLE" in content
    assert "test@example.com" not in content


@pytest.mark.django_db
def test_error_handling_integration():
    """Test error handling in integration scenarios"""
    # A rule for a missing table fails to apply
    MaskingRule.objects.create(
        table_name="nonexistent_table", column_name="nonexistent_column", function_expr="anon.fake_email()"
    )

    # anon_apply logs the error and exits non-zero so deploy scripts notice
    with pytest.raises(CommandError, match="failed to apply"):
        call_command("anon_apply", stdout=StringIO())

    # Verify error was logged - the apply operation should be marked as failed due to errors
    error_logs = MaskingLog.objects.filter(operation="apply", success=False)
    assert error_logs.exists()

    # Verify the specific error details
    latest_log = error_logs.order_by("-timestamp").first()
    assert "nonexistent_table" in str(latest_log.details)
