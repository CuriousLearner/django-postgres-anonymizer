"""Django REST framework views, which authenticate the user themselves after AnonRoleMiddleware has run"""

import contextlib
from types import SimpleNamespace

import pytest
from django.contrib.auth import login
from django.contrib.auth.models import AnonymousUser, Group, User
from django.contrib.auth.signals import user_logged_in
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.template import engines
from django.template.response import TemplateResponse
from django.test import Client
from django.urls import path
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from rest_framework.authentication import BaseAuthentication
from rest_framework.decorators import api_view
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSet

from django_postgres_anon.context_managers import anonymized_data, mask_lazy_response
from django_postgres_anon.decorators import use_anonymized_data
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.mixins import AnonymizedDataMixin, MaskedGroupsMixin
from django_postgres_anon.models import MaskingLog
from django_postgres_anon.utils import is_masked_user
from tests.test_masking import REAL_EMAIL, create_people_table, current_role, is_fake_email, read

pytestmark = pytest.mark.django_db


class HeaderAuthentication(BaseAuthentication):
    """Stands in for token, JWT or basic authentication"""

    def authenticate(self, request):
        username = request.headers.get("X-User")
        if username == "service account":
            return SimpleNamespace(is_authenticated=True), None  # not a Django user: no pk and no groups
        return (User.objects.get(username=username), None) if username else None


class RefreshingAuthentication(HeaderAuthentication):
    """Writes to the database, like token classes that extend a token's life when it is used"""

    def authenticate(self, request):
        User.objects.filter(username=request.headers.get("X-User")).update(last_login=timezone.now())
        return super().authenticate(request)


class PeopleView(APIView):
    authentication_classes = (HeaderAuthentication,)

    def get(self, request):
        return Response({"email": read(), "rendered": (read() for _ in range(1))})  # the generator runs in render()

    def delete(self, request):
        return Response(status=204)


class MaskedPeopleView(MaskedGroupsMixin, PeopleView):
    authentication_classes = (RefreshingAuthentication,)


class AdminOnlyView(MaskedPeopleView):
    permission_classes = (IsAdminUser,)


class StreamView(PeopleView):
    def get(self, request):
        return StreamingHttpResponse(read() for _ in range(1))


class MaskedStreamView(MaskedGroupsMixin, StreamView):
    pass


class AsyncView(PeopleView):
    async def dispatch(self, request):
        return super().dispatch(request)


class MaskedAsyncView(MaskedGroupsMixin, AsyncView):
    pass


class BrokenView(MaskedPeopleView):
    def get(self, request):
        raise ValueError("the view's own error")


class SessionView(MaskedPeopleView):
    """Stands in for a login or logout view of an API, which writes a session or a token"""

    def post(self, request):
        Session.objects.create(session_key="written", expire_date=timezone.now())
        return Response({"token": "abc"})


class UnmaskedSessionView(PeopleView):
    post = SessionView.post


class TokenLoginView(PeopleView):
    """Sends Django's signal without a session, as django-rest-knox does"""

    def get(self, request):
        user_logged_in.send(User, request=request, user=request.user)
        return super().get(request)


class HandlerSignsInView(MaskedGroupsMixin, PeopleView):
    """The mixin has checked the caller, but not the user that the handler signs in"""

    authentication_classes = ()

    def get(self, request):
        request.user = User.objects.get(username=request.headers["X-User"])
        return super().get(request)


class AlwaysMaskedView(AnonymizedDataMixin, PeopleView):
    pass


class AlwaysMaskedViewSet(AnonymizedDataMixin, ViewSet):
    def list(self, request):
        return Response({"email": read()})


class OwnBlockView(PeopleView):
    """The middleware can't tell whether such a view also reads data outside its block"""

    def get(self, request):
        with anonymized_data():
            return Response({"email": read()})


class DecoratedHandlerView(PeopleView):
    @method_decorator(use_anonymized_data)
    def get(self, request):
        return super().get(request)


class DecoratedDownloadView(PeopleView):
    """Such a view can also read data outside its handler, for example in initial()"""

    @method_decorator(use_anonymized_data)
    def get(self, request):
        return HttpResponse(read())


@api_view(["GET"])
@use_anonymized_data
def decorator_below_api_view(request):
    return Response({"email": read()})


def view_that_calls(helper):
    """A view that authenticates the user, calls a function with @use_anonymized_data and then reads data itself"""

    def view(request):
        request.user = User.objects.get(username=request.headers["X-User"])
        with contextlib.suppress(PermissionDenied):
            use_anonymized_data(helper)(request)
        return HttpResponse(read())

    return view


def refuse(request):
    request.user = User.objects.get(username=request.headers["X-User"])
    raise PermissionDenied


def view_that_passes_data_on(request):
    """The decorated function does not get the request, so what it does says nothing about the view"""

    @use_anonymized_data
    def refuse_name(name):
        raise PermissionDenied(name)

    request.user = User.objects.get(username=request.headers["X-User"])
    refuse_name(read())


def login_view(request):
    login(request, User.objects.get(username=request.headers["X-User"]))
    return HttpResponse("Welcome")


urlpatterns = [
    path("unmasked/", PeopleView.as_view()),
    path("masked/", MaskedPeopleView.as_view()),
    path("admin-only/", AdminOnlyView.as_view()),
    path("stream/", StreamView.as_view()),
    path("masked-stream/", MaskedStreamView.as_view()),
    path("masked-async/", MaskedAsyncView.as_view()),
    path("broken/", BrokenView.as_view()),
    path("cached/", cache_page(60)(OwnBlockView.as_view())),
    path("always-masked/", AlwaysMaskedView.as_view()),
    path("always-masked-viewset/", AlwaysMaskedViewSet.as_view({"get": "list"})),
    path("decorated/", use_anonymized_data(PeopleView.as_view())),
    path("own-block/", OwnBlockView.as_view()),
    path("decorated-handler/", DecoratedHandlerView.as_view()),
    path("decorated-download/", DecoratedDownloadView.as_view()),
    path("decorator-below/", decorator_below_api_view),
    path("helper-returns-data/", view_that_calls(lambda request: read())),
    path("helper-returns-response/", view_that_calls(lambda request: HttpResponse(read()))),
    path("helper-raises/", view_that_calls(refuse)),
    path("passes-data-on/", view_that_passes_data_on),
    path("handler-signs-in/", HandlerSignsInView.as_view()),
    path("token-login/", TokenLoginView.as_view()),
    path("decorated-stream/", use_anonymized_data(StreamView.as_view())),
    path("refusal/", refuse),
    path("decorated-refusal/", use_anonymized_data(refuse)),
    path("sign-in/", login_view),
    path("api/sign-in/", SessionView.as_view(), name="login"),
    path("api/sign-out/", SessionView.as_view(), name="knox_logout"),
    path("api/unmasked-sign-out/", UnmaskedSessionView.as_view(), name="rest_logout"),
]


@pytest.fixture
def api(settings):
    """Call a URL as a user that the view authenticates. `analyst` is in a masked group, `developer` is not"""
    create_people_table()
    settings.ROOT_URLCONF = __name__
    analyst = User.objects.create_user("analyst")
    analyst.groups.add(Group.objects.get_or_create(name="qa_team")[0])
    User.objects.create_user("developer")

    def call(url, username="analyst", method="get"):
        return getattr(Client(), method)(url, headers={"X-User": username} if username else {})

    return call


def test_mixin_masks_users_in_masked_groups(api):
    role = current_role()

    response = api("/masked/")

    assert is_fake_email(response.json()["email"])
    assert is_fake_email(response.json()["rendered"][0])  # rendering happens in the masked block too
    assert User.objects.get(username="analyst").last_login is not None  # authentication could still write
    assert current_role() == role


@pytest.mark.parametrize("username", ["developer", None])
def test_mixin_shows_real_data_to_everyone_else(api, username):
    assert api("/masked/", username).json() == {"email": REAL_EMAIL, "rendered": [REAL_EMAIL]}


def test_mixin_masks_nobody_while_masking_is_off(api, settings):
    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ENABLED": False}

    assert api("/masked/").json()["email"] == REAL_EMAIL
    assert api("/unmasked/").json()["email"] == REAL_EMAIL


def test_mixin_masks_streamed_responses(api):
    assert is_fake_email(b"".join(api("/masked-stream/").streaming_content).decode())


def test_mixin_refuses_async_views(api):
    with pytest.raises(AnonymizationError, match="Async"):
        api("/masked-async/", "developer")


def test_mixin_keeps_the_errors_of_the_view(api):
    assert api("/admin-only/").status_code == 403
    assert api("/masked/", method="post").status_code == 405
    with pytest.raises(ValueError, match="the view's own error"):
        api("/broken/")


def test_error_pages_can_read_the_database():
    """With ATOMIC_REQUESTS the framework marks the transaction for rollback, which blocks further queries"""
    page = TemplateResponse(None, engines["django"].from_string("{{ role }}"), {"role": current_role})

    with anonymized_data():
        transaction.set_rollback(True)
        mask_lazy_response(page)
        assert transaction.get_rollback()

    assert page.content == b"test_masked_reader"


@pytest.mark.parametrize("url", ["/api/sign-in/", "/api/sign-out/", "/api/unmasked-sign-out/"])
def test_masked_users_can_log_in_and_out(api, url):
    """Both write a session or a token, which the masked role can't do"""
    assert api(url, method="post").json() == {"token": "abc"}
    assert Session.objects.filter(session_key="written").exists()


@pytest.mark.parametrize(
    "url",
    [
        "/unmasked/",
        "/stream/",
        "/own-block/",
        "/helper-returns-data/",
        "/helper-returns-response/",
        "/helper-raises/",
        "/passes-data-on/",
        "/decorated-download/",
        "/handler-signs-in/",
        "/refusal/",  # an error page can show the message of the exception
        "/api/unmasked-sign-out/",
    ],
)
def test_response_with_real_data_is_refused_for_masked_users(api, url):
    with pytest.raises(AnonymizationError, match="MaskedGroupsMixin"):
        api(url)

    assert api(url, "developer").status_code in (200, 403)


def ignore_the_session(get_response):
    """A middleware that sets the user itself, as one for a JWT does"""

    def middleware(request):
        request.user = AnonymousUser()
        return get_response(request)

    return middleware


@pytest.mark.parametrize(
    ("username", "backend", "ignored"),
    [
        ("developer", "ModelBackend", False),
        ("analyst", "ModelBackend", True),
        ("analyst", "AllowAllUsersModelBackend", False),  # not in AUTHENTICATION_BACKENDS, so Django ignores it
    ],
)
def test_the_session_of_a_browser_is_no_login(api, settings, username, backend, ignored):
    """A browser sends its session cookie along with a token"""
    if ignored:
        *others, anon = settings.MIDDLEWARE
        settings.MIDDLEWARE = [*others, f"{__name__}.ignore_the_session", anon]
    client = Client()
    client.force_login(User.objects.get(username=username), f"django.contrib.auth.backends.{backend}")

    with pytest.raises(AnonymizationError, match="MaskedGroupsMixin"):
        client.get("/unmasked/", headers={"X-User": "analyst"})

    assert client.get("/sign-in/", headers={"X-User": "analyst"}).content == b"Welcome"


def test_a_token_login_is_refused(api, settings):
    """AnonRoleMiddleware does not know the user of the next request, because the view authenticates them again"""
    client = Client()
    client.force_login(User.objects.get(username="developer"))
    with pytest.raises(AnonymizationError, match="MaskedGroupsMixin"):
        client.get("/token-login/", headers={"X-User": "analyst"})

    settings.MIDDLEWARE = [f"{__name__}.ignore_the_session", settings.MIDDLEWARE[-1]]  # a project without sessions
    assert api("/token-login/", "developer").json()["email"] == REAL_EMAIL


def test_a_login_can_have_no_request():
    """django-channels sends the signal like this"""
    user_logged_in.send(User, request=None, user=User.objects.create_user("someone"))


@pytest.mark.parametrize(
    ("url", "method"),
    [
        ("/always-masked/", "get"),
        ("/decorated/", "get"),
        ("/decorated-stream/", "get"),
        ("/decorated-refusal/", "get"),
        ("/unmasked/", "delete"),  # no body, so nothing to refuse
        ("/sign-in/", "get"),  # logs the user in with a session, which masks the next request
    ],
)
def test_responses_without_real_data_are_not_refused(api, url, method):
    assert api(url, method=method).status_code in (200, 204, 403)


@pytest.mark.parametrize("url", ["/always-masked/", "/always-masked-viewset/"])
def test_anonymized_data_mixin_masks_every_user(api, url):
    assert is_fake_email(api(url, "developer").json()["email"])


def test_anonymized_data_mixin_refuses_to_come_after_a_viewset():
    """The as_view() of a viewset would never call the one of the mixin"""
    with pytest.raises(TypeError, match="List AnonymizedDataMixin"):
        type("ReportViewSet", (ViewSet, AlwaysMaskedView), {})


@pytest.mark.parametrize("url", ["/unmasked/", "/masked/"])
def test_callers_that_are_not_django_users_see_real_data(api, settings, url):
    """They can't be in a Django group"""
    assert api(url, "service account").json()["email"] == REAL_EMAIL

    settings.REST_FRAMEWORK = {"UNAUTHENTICATED_USER": None}
    assert api(url, None).json()["email"] == REAL_EMAIL


def test_callers_of_another_class_are_masked_through_django_groups_only(api):
    analyst = User.objects.get(username="analyst")

    assert is_masked_user(SimpleNamespace(is_authenticated=True, groups=analyst.groups))
    assert not is_masked_user(SimpleNamespace(is_authenticated=True, groups=MaskingLog.objects))


def test_user_model_without_groups_fails_instead_of_showing_real_data(monkeypatch):
    """Nobody could be masked in such a project, unlike with a single caller that is not a Django user"""
    monkeypatch.setattr("django_postgres_anon.utils.get_user_model", lambda: SimpleNamespace)

    with pytest.raises(AttributeError, match="groups"):
        is_masked_user(SimpleNamespace(is_authenticated=True))


def test_cached_pages_are_served_to_masked_users(api, settings):
    """A response from the page cache is already rendered and has lost its renderer"""
    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    client = Client()
    client.force_login(User.objects.get(username="analyst"))

    bodies = [client.get("/cached/").json()["email"] for _ in range(2)]
    cache.clear()

    assert is_fake_email(bodies[0])
    assert bodies[0] == bodies[1]


@pytest.mark.parametrize("url", ["/decorated-handler/", "/decorator-below/"])
def test_decorator_on_a_handler_says_where_to_put_it(api, url):
    """The framework renders a handler's response after the handler returns, outside the masked block"""
    with pytest.raises(AnonymizationError, match="above @api_view"):
        api(url, "developer")
