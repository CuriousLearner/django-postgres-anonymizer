"""Pytest configuration and fixtures for django-postgres-anonymizer tests"""

import pytest

# Django models will be imported in fixtures to avoid import-time issues


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    """Install the anon extension in the test database and enable dynamic masking"""
    from django.core.management import call_command

    from django_postgres_anon.models import MaskingLog

    with django_db_blocker.unblock():
        call_command("anon_init", verbosity=0)
        # anon_init logs when it initializes a fresh database, and tests look up the log entries they create
        MaskingLog.objects.all().delete()


@pytest.fixture
def admin_user():
    """Create an admin user"""
    from django.contrib.auth.models import User
    from model_bakery import baker

    return baker.make(User, is_superuser=True, is_staff=True, email="admin@example.com")


# Model fixtures using Model Bakery
@pytest.fixture
def sample_masking_rule():
    """Create a sample masking rule"""
    from model_bakery import baker

    from django_postgres_anon.models import MaskingRule

    return baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.fake_email()")


@pytest.fixture
def multiple_masking_rules():
    """Create multiple masking rules"""
    from model_bakery import baker

    from django_postgres_anon.models import MaskingRule

    return [
        baker.make(MaskingRule, enabled=True),
        baker.make(MaskingRule, enabled=True),
        baker.make(MaskingRule, enabled=False),
        baker.make(MaskingRule, enabled=False),
    ]
