from collections.abc import Callable

from django.contrib.auth import SESSION_KEY
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.decorators import use_anonymized_data
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.utils import should_mask


class AnonRoleMiddleware:
    """
    Middleware for dynamic role switching based on user permissions.

    Requests from users in any of the MASKED_GROUPS, except login and logout, run as the masked database
    role and see anonymized data. If masking cannot be set up, the request fails instead of serving real data.

    A view can authenticate the user itself, as Django REST framework does. That happens after this
    middleware has chosen the role, so it refuses the response for a user in MASKED_GROUPS unless
    MaskedGroupsMixin, AnonymizedDataMixin or @use_anonymized_data masks the view.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not get_anon_setting("ENABLED"):
            return self.get_response(request)
        if not hasattr(request, "user"):
            # Without request.user nobody would be masked, so fail instead of serving real data
            raise ImproperlyConfigured(
                "AnonRoleMiddleware requires request.user. Add it after "
                "'django.contrib.auth.middleware.AuthenticationMiddleware' in MIDDLEWARE."
            )
        if should_mask(request):
            return use_anonymized_data(self.get_response)(request)

        request.checked_user_id = getattr(request.user, "pk", None)  # MaskedGroupsMixin checks the user again
        response = self.get_response(request)
        # @use_anonymized_data marks what leaves the masked block. A response that a view builds itself has no mark,
        # because the view can read more data than the decorated function that it calls
        is_masked = hasattr(response, "is_masked") or hasattr(request, "error_is_masked")
        if not is_masked and self._holds_real_data(request, response):
            raise AnonymizationError(
                f"The view at {request.path} authenticated a user in MASKED_GROUPS after AnonRoleMiddleware had "
                "run, so its response can hold real data. Make MaskedGroupsMixin the first base class of a REST "
                "framework view, put @use_anonymized_data on the view itself to mask it for everyone, or "
                "authenticate the user in a middleware that runs before AnonRoleMiddleware. If the view logs users "
                "in, name its URL 'login'."
            )
        return response

    def process_exception(self, request: HttpRequest, exception: Exception) -> None:
        # Django calls this when an error leaves the view, and then builds the error page
        if hasattr(exception, "is_masked"):
            request.error_is_masked = True

    @staticmethod
    def _holds_real_data(request: HttpRequest, response: HttpResponse) -> bool:
        """Whether a view authenticated another user than the one who was checked, and showed them data"""
        user_id = getattr(request.user, "pk", None)  # REST framework can set request.user to None
        if user_id in (None, request.checked_user_id) or not getattr(response, "content", True):
            return False
        logged_in = getattr(request, "session", {}).get(SESSION_KEY) == str(user_id)  # the next request is masked
        return not logged_in and should_mask(request)
