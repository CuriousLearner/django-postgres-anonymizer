from collections.abc import Callable

from django.contrib.auth import SESSION_KEY
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.context_managers import anonymized_data, mask_lazy_response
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
            role_name = get_anon_setting("DEFAULT_MASKED_ROLE")
            with anonymized_data(role_name):
                return mask_lazy_response(self.get_response(request), role_name)

        checked_user_id = getattr(request.user, "pk", None)
        response = self.get_response(request)
        # The mixins and the decorator set view_masks_data. A masked block inside a view does not: the view can
        # read more data outside the block
        if not hasattr(request, "view_masks_data") and self._holds_real_data(request, response, checked_user_id):
            raise AnonymizationError(
                f"The view at {request.path} authenticated a user in MASKED_GROUPS after AnonRoleMiddleware had "
                "run, so its response can hold real data. Make MaskedGroupsMixin the first base class of the view, "
                "or authenticate the user in a middleware that runs before AnonRoleMiddleware."
            )
        return response

    @staticmethod
    def _holds_real_data(request: HttpRequest, response: HttpResponse, checked_user_id) -> bool:
        """Whether a view authenticated another user than the one this middleware checked, and showed them data"""
        user_id = getattr(request.user, "pk", None)  # REST framework can set request.user to None
        if user_id in (None, checked_user_id) or not getattr(response, "content", True):
            return False
        logged_in = getattr(request, "session", {}).get(SESSION_KEY) == str(user_id)  # the next request is masked
        return not logged_in and should_mask(request)
