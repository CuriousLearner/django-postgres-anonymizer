from collections.abc import Callable

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse
from django.urls import Resolver404, resolve

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.context_managers import anonymized_data, mask_lazy_response


class AnonRoleMiddleware:
    """
    Middleware for dynamic role switching based on user permissions.

    Requests from users in any of the MASKED_GROUPS, except logout, run as the masked database role
    and see anonymized data. If masking cannot be set up, the request fails instead of serving real data.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not self._should_mask(request):
            return self.get_response(request)

        role_name = get_anon_setting("DEFAULT_MASKED_ROLE")
        with anonymized_data(role_name):
            return mask_lazy_response(self.get_response(request), role_name)

    @staticmethod
    def _should_mask(request: HttpRequest) -> bool:
        if not get_anon_setting("ENABLED"):
            return False
        if not hasattr(request, "user"):
            # Without request.user nobody would be masked, so fail instead of serving real data
            raise ImproperlyConfigured(
                "AnonRoleMiddleware requires request.user. Add it after "
                "'django.contrib.auth.middleware.AuthenticationMiddleware' in MIDDLEWARE."
            )
        user = request.user
        if not (user.is_authenticated and user.groups.filter(name__in=get_anon_setting("MASKED_GROUPS")).exists()):
            return False
        try:
            match = resolve(request.path_info, getattr(request, "urlconf", None))
        except Resolver404:
            return True
        # Logging out deletes the session row, and the masked role can't write
        return match.url_name != "logout"
