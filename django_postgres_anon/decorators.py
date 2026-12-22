"""Decorators for dynamic anonymization role switching"""

import contextlib
import functools
from collections.abc import Callable

from django.http import HttpRequest, HttpResponseBase

from django_postgres_anon.context_managers import anonymized_data, mask_lazy_response


def use_anonymized_data(role_name: str | None = None, auto_create: bool = True):
    """
    Decorator for automatically using anonymized data in views/functions.

    This decorator wraps the function execution in the anonymized_data context manager,
    ensuring all database queries within the function see anonymized data.

    Args:
        role_name: Name of the masked role to use. Defaults to the DEFAULT_MASKED_ROLE setting.
        auto_create: Whether to automatically create the role if it doesn't exist.

    Example:
        >>> @use_anonymized_data
        >>> def sensitive_report(request):
        ...     users = User.objects.all()  # Returns anonymized user data
        ...     return render(request, 'report.html', {'users': users})

        >>> @use_anonymized_data('custom_masked_role')
        >>> def api_endpoint(request):
        ...     return JsonResponse({'users': list(User.objects.values())})

        >>> # Class-based view example
        >>> class SensitiveDataView(View):
        ...     @method_decorator(use_anonymized_data)
        ...     def get(self, request):
        ...         data = SensitiveModel.objects.all()
        ...         return JsonResponse({'data': list(data.values())})

    Note:
        - Works with function-based views, class-based views, and regular functions
        - Automatically handles role switching and cleanup
        - Preserves function signatures and return values
        - Can be used with Django's method_decorator for class-based views
        - Template and streaming responses are produced as the masked role
        - A function that returns a QuerySet raises an AnonymizationError, because its query
          can run after the role is restored. Other lazy values do read real data then, such as
          a dict with a QuerySet in it, or the related objects of a model instance
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            takes_request = args and isinstance(args[0], HttpRequest) and hasattr(args[0], "user")
            if takes_request:
                # Load the user as the real role: Django's session check compares the unmasked password hash
                _ = args[0].user.is_authenticated
                args[0]._acached_user = args[0].user  # request.auser() would load it again, as the masked role
            try:
                with anonymized_data(role_name=role_name, auto_create=auto_create):
                    result = mask_lazy_response(func(*args, **kwargs), role_name, auto_create)
            except Exception as error:
                if takes_request:
                    with contextlib.suppress(AttributeError):  # some exceptions take no attributes
                        error.is_masked = True  # for AnonRoleMiddleware
                raise
            # A function without the request is not the view, which can have read more data
            if takes_request and isinstance(result, HttpResponseBase):
                result.is_masked = True  # for AnonRoleMiddleware
            return result

        return wrapper

    # Support both @use_anonymized_data and @use_anonymized_data() syntax
    if callable(role_name):
        # Called as @use_anonymized_data (without parentheses)
        func = role_name
        role_name = None
        return decorator(func)
    else:
        # Called as @use_anonymized_data() or @use_anonymized_data('role')
        return decorator
