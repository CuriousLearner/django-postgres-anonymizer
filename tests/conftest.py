"""Pytest configuration and fixtures for django-postgres-anonymizer tests"""

import os
from unittest.mock import MagicMock

import pytest


def pytest_configure(config):
    """Configure Django settings for pytest"""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")

    import django
    from django.conf import settings

    if not settings.configured or not hasattr(django.apps.apps, "ready") or not django.apps.apps.ready:
        django.setup()


# Django models will be imported in fixtures to avoid import-time issues


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    """Install the anon extension in the test database and enable dynamic masking"""
    from django.core.management import call_command

    with django_db_blocker.unblock():
        call_command("anon_init", verbosity=0)


@pytest.fixture
def user():
    """Create a regular test user"""
    from django.contrib.auth.models import User
    from model_bakery import baker

    return baker.make(User, email="user@example.com")


@pytest.fixture
def admin_user():
    """Create an admin user"""
    from django.contrib.auth.models import User
    from model_bakery import baker

    return baker.make(User, is_superuser=True, is_staff=True, email="admin@example.com")


@pytest.fixture
def masked_user():
    """Create a user in the masked data group"""
    from django.contrib.auth.models import Group, User
    from model_bakery import baker

    user = baker.make(User, email="masked@example.com")
    group, _ = Group.objects.get_or_create(name="view_masked_data")
    user.groups.add(group)
    return user


@pytest.fixture
def request_factory():
    """Django request factory"""
    from django.test import RequestFactory

    return RequestFactory()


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


# Essential autouse fixtures
@pytest.fixture(autouse=True)
def _clear_caches():
    """Clear all caches after each test"""
    yield
    try:
        from django.core.cache import cache

        cache.clear()

        # Clear function caches
        from django_postgres_anon.utils import get_table_columns

        if hasattr(get_table_columns, "cache_clear"):
            get_table_columns.cache_clear()
    except Exception:
        pass


# Enhanced cleanup fixture
@pytest.fixture(autouse=True)
def cleanup_test_data():
    """Auto-cleanup after each test with enhanced safety"""
    yield

    # Clean up test data after each test
    try:
        from django_postgres_anon.models import MaskedRole, MaskingLog, MaskingPreset, MaskingRule

        # Clean up in reverse dependency order
        MaskingRule.objects.filter(
            table_name__in=["test_table", "auth_user", "orders", "customers", "sample_table"]
        ).delete()

        MaskingLog.objects.filter(operation__in=["test", "init", "apply"]).delete()
        MaskedRole.objects.filter(role_name__startswith="test_").delete()
        MaskingPreset.objects.filter(name__startswith="test_").delete()

        # Clean up test users with more specific filters
        from django.contrib.auth.models import Group, User

        test_usernames = [
            "testuser",
            "masked_user",
            "staff",
            "test_user_1",
            "test_user_2",
            "admin_test",
            "regular_test",
        ]
        User.objects.filter(username__in=test_usernames).delete()
        User.objects.filter(email__contains="@example.com").exclude(is_superuser=True).delete()

        # Clean up test groups
        Group.objects.filter(name__in=["view_masked_data", "custom_masked_group", "test_group"]).delete()

    except Exception as e:
        # Log cleanup errors in development but don't fail tests
        import logging

        logging.getLogger("django_postgres_anon.tests").warning(f"Cleanup error: {e}")
        pass


# Collection hooks for automatic test categorization
def pytest_collection_modifyitems(config, items):
    """Enhanced collection hooks for automatic test categorization"""
    _ = config  # Unused but required by pytest
    for item in items:
        # Add markers based on file names
        filepath = str(item.fspath)

        # Integration test detection (keep markers but don't force skip)
        if (
            "test_integration" in filepath
            or "integration" in filepath
            or any("integration" in mark.name for mark in item.iter_markers())
        ):
            item.add_marker(pytest.mark.integration)
            item.add_marker(pytest.mark.slow)

        # API test detection
        elif "test_api" in filepath or "api" in filepath:
            item.add_marker(pytest.mark.api)
            item.add_marker(pytest.mark.functional)

        # Model test detection
        elif "test_models" in filepath:
            item.add_marker(pytest.mark.models)
            item.add_marker(pytest.mark.unit)

        # Command test detection
        elif "test_commands" in filepath:
            item.add_marker(pytest.mark.commands)
            item.add_marker(pytest.mark.functional)

        # Context manager and decorator tests
        elif "test_context_managers" in filepath or "test_decorators" in filepath:
            item.add_marker(pytest.mark.unit)
            item.add_marker(pytest.mark.functional)

        # Security test detection
        elif "security" in filepath or "test_security" in filepath:
            item.add_marker(pytest.mark.security)
            item.add_marker(pytest.mark.unit)

        # Performance test detection
        elif "performance" in filepath or "test_performance" in filepath:
            item.add_marker(pytest.mark.performance)
            item.add_marker(pytest.mark.slow)

        # Utils test detection
        elif "test_utils" in filepath:
            item.add_marker(pytest.mark.utils)
            item.add_marker(pytest.mark.unit)

        # Default to unit tests for unmatched patterns
        else:
            if not any(mark.name in ["integration", "functional", "slow"] for mark in item.iter_markers()):
                item.add_marker(pytest.mark.unit)


# Custom pytest markers are defined in pyproject.toml
