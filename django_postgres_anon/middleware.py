from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.context_managers import anonymized_data


class AnonRoleMiddleware:
    """
    Middleware for dynamic role switching based on user permissions.

    Requests from users in any of the MASKED_GROUPS run as the masked database role and see
    anonymized data. If masking cannot be set up, the request fails instead of serving real data.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not self._should_mask(request):
            return self.get_response(request)

        with anonymized_data(get_anon_setting("DEFAULT_MASKED_ROLE")):
            return self.get_response(request)

    @staticmethod
    def _should_mask(request: HttpRequest) -> bool:
        user = getattr(request, "user", None)
        return bool(
            get_anon_setting("ENABLED")
            and user is not None
            and user.is_authenticated
            and user.groups.filter(name__in=get_anon_setting("MASKED_GROUPS")).exists()
        )
