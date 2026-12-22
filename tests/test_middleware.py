"""AnonRoleMiddleware where no database role is involved, and what it costs. test_masking.py checks what users see"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.contrib.auth.models import AnonymousUser, Group, User
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import path

from django_postgres_anon.middleware import AnonRoleMiddleware

urlpatterns = [path("", lambda request: HttpResponse("A page without queries"))]


@pytest.fixture
def get_response():
    return Mock(return_value=HttpResponse("Test response"))


def request_from(user):
    request = RequestFactory().get("/")
    request.user = user
    return request


def test_middleware_accepts_an_anonymous_user_without_a_pk(get_response):
    """Another middleware can set such a user"""
    response = AnonRoleMiddleware(get_response)(request_from(SimpleNamespace(is_authenticated=False)))

    assert response.content == b"Test response"


def test_middleware_requires_authentication_middleware(get_response):
    """Without request.user nobody could be masked, so the misconfiguration is an error"""
    request = RequestFactory().get("/")  # as when AuthenticationMiddleware runs after this middleware

    with pytest.raises(ImproperlyConfigured, match="AuthenticationMiddleware"):
        AnonRoleMiddleware(get_response)(request)
    get_response.assert_not_called()


def test_middleware_drops_the_error_of_the_view_when_the_error_page_fails_too():
    """The request and the error would keep each other alive, and with them an open cursor of the view"""

    def get_response(request):
        middleware.process_exception(request, ValueError("the view"))
        raise RuntimeError("the error page")

    middleware, request = AnonRoleMiddleware(get_response), request_from(AnonymousUser())
    with pytest.raises(RuntimeError):
        middleware(request)

    assert request.view_error is None


@pytest.mark.django_db
def test_middleware_does_not_serve_request_when_group_lookup_fails(get_response):
    """If it can't tell whether the user should see masked data, the request fails instead of showing real data"""
    user = User.objects.create_user("deleted")
    user.delete()

    with pytest.raises(ValueError):
        AnonRoleMiddleware(get_response)(request_from(user))
    get_response.assert_not_called()


@pytest.mark.django_db
def test_middleware_runs_a_fixed_number_of_queries(get_response, django_assert_num_queries):
    """Every request pays for these queries, so the counts must not grow"""
    middleware = AnonRoleMiddleware(get_response)
    masked_user, other_user = User.objects.create_user("masked"), User.objects.create_user("other")
    masked_user.groups.add(Group.objects.create(name="qa_team"))
    middleware(request_from(masked_user))  # the first masked request may have to set the role up

    # The group lookup, a savepoint, the masking check, SET LOCAL ROLE, the role's reset and the savepoint's release
    with django_assert_num_queries(6):
        middleware(request_from(masked_user))

    with django_assert_num_queries(1):  # the group lookup
        middleware(request_from(other_user))


@pytest.mark.django_db
def test_middleware_looks_the_groups_up_once_and_loads_no_user_while_masking_is_off(
    client, settings, django_assert_num_queries
):
    settings.ROOT_URLCONF = __name__
    client.force_login(User.objects.create_user("someone"))

    with django_assert_num_queries(3):  # the session, the user and one group lookup
        client.get("/")

    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ENABLED": False}
    with django_assert_num_queries(0):
        client.get("/")
