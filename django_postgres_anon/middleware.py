from collections.abc import Callable

from django.contrib.auth import SESSION_KEY
from django.contrib.auth.signals import user_logged_in
from django.core.exceptions import ImproperlyConfigured
from django.dispatch import receiver
from django.http import HttpRequest, HttpResponse

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.decorators import use_anonymized_data
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.utils import should_mask

LOGGED_IN = "django_postgres_anon.logged_in"


class AnonRoleMiddleware:
    """
    Middleware for dynamic role switching based on user permissions.

    Requests from users in any of the MASKED_GROUPS, except login and logout, run as the masked database
    role and see anonymized data. If masking cannot be set up, the request fails instead of serving real data.

    A view can authenticate the user itself, as Django REST framework does, and so can a middleware listed
    after this one. That happens after this middleware has chosen the role, so it refuses the response for a
    user in MASKED_GROUPS unless MaskedGroupsMixin, AnonymizedDataMixin or @use_anonymized_data masks the view.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        try:
            return self._get_checked_response(request)
        finally:
            request.view_error = None  # The last query has run, see process_exception()

    def _get_checked_response(self, request: HttpRequest) -> HttpResponse:
        if not get_anon_setting("ENABLED"):
            return self.get_response(request)
        if not hasattr(request, "user"):
            # Without request.user nobody would be masked, so fail instead of serving real data
            raise ImproperlyConfigured(
                "AnonRoleMiddleware requires request.user. Add it after "
                "'django.contrib.auth.middleware.AuthenticationMiddleware' in MIDDLEWARE."
            )
        if should_mask(request):
            request.view_error = None  # process_exception() may keep one
            return use_anonymized_data(self.get_response)(request)

        request.checked_user_id = getattr(request.user, "pk", None)  # MaskedGroupsMixin checks the user again
        response = self.get_response(request)
        # @use_anonymized_data marks what leaves the masked block. A response that a view builds itself has no mark,
        # because the view can read more data than the decorated function that it calls
        is_masked = hasattr(response, "is_masked") or hasattr(request, "error_is_masked")
        if not is_masked and self._holds_real_data(request, response):
            raise AnonymizationError(
                f"The request to {request.path} authenticated a user in MASKED_GROUPS after AnonRoleMiddleware had "
                "run, so its response can hold real data. List AnonRoleMiddleware after every middleware that sets "
                "request.user. If the view authenticates the user, make MaskedGroupsMixin the first base class of a REST "
                "framework view, put @use_anonymized_data on the view itself to mask it for everyone, or "
                "authenticate the user in a middleware that runs before AnonRoleMiddleware. If the view logs users "
                "in, name its URL 'login'."
            )
        return response

    def process_view(self, request: HttpRequest, *view) -> None:
        # A middleware listed after this one can have set another user. Looked up before the view, because the view can
        # replace that user, as REST framework does with one that the view's own classes do not know.
        # shortcut: a user set by the process_view() of such a middleware is not seen, change it if a package does that
        if hasattr(request, "checked_user_id"):
            user_id = getattr(request.user, "pk", None)
            request.unmasked_user_id = user_id if user_id != request.checked_user_id and should_mask(request) else None

    def process_exception(self, request: HttpRequest, exception: Exception) -> None:
        # Django calls this when an error leaves the view, and then builds the error page
        if hasattr(exception, "is_masked"):
            request.error_is_masked = True
        # The error can hold an open cursor, such as the one behind a select box whose label failed. If the garbage
        # collector closed it during a query, psycopg 3 would wait for itself forever (Django ticket 37000). So the error
        # stays until the last query of this middleware, which is usually the last one on the connection. Without such a
        # query it goes at once, because a transaction that the view left open would swallow what later middlewares write
        signed_in = hasattr(request, "checked_user_id") and request.checked_user_id != getattr(request.user, "pk", None)
        if signed_in or hasattr(request, "view_error"):
            request.view_error = exception

    @staticmethod
    def _holds_real_data(request: HttpRequest, response: HttpResponse) -> bool:
        """Whether the request authenticated another user than the one who was checked, and showed them data"""
        if not getattr(response, "content", True):
            return False
        if getattr(request, "unmasked_user_id", None) not in (None, request.checked_user_id):
            return True  # and MaskedGroupsMixin has not checked them again
        user_id = getattr(request.user, "pk", None)  # REST framework can set request.user to None
        if user_id in (None, request.checked_user_id):
            return False
        # A view can log a user in, because the next request is masked. Without a view, a middleware has done it.
        # The session alone does not tell: a browser can send an old one of the same user along with the token
        by_view = hasattr(request, "unmasked_user_id") and LOGGED_IN in request.META
        logged_in = by_view and getattr(request, "session", {}).get(SESSION_KEY) == str(user_id)
        return not logged_in and should_mask(request)


@receiver(user_logged_in)
def _remember_login(request, **kwargs) -> None:
    # In META, which the request object of REST framework shares with Django's. django-channels has no request
    getattr(request, "META", {})[LOGGED_IN] = True
