"""Pytest configuration and fixtures for django-postgres-anonymizer tests"""

import pytest
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

# Django models will be imported in fixtures to avoid import-time issues


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    """Install the anon extension in the test database and enable dynamic masking"""
    from django.core.management import call_command

    from django_postgres_anon.models import MaskingLog

    with django_db_blocker.unblock():
        call_command("anon_init", verbosity=0)
        # anon_init logs its run, and tests look up the log entries they create
        MaskingLog.objects.all().delete()


@pytest.fixture
def request_from_admin(admin_user):
    request = RequestFactory().post("/admin/")
    request.user = admin_user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request
