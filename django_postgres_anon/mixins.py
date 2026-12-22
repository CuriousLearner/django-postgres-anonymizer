"""Class-based view mixins for Django PostgreSQL Anonymizer"""

import contextlib
import inspect

from django_postgres_anon.context_managers import anonymized_data, mask_lazy_response
from django_postgres_anon.utils import should_mask


class AnonymizedDataMixin:
    """
    Mixin for class-based views to automatically use anonymized data.

    This mixin ensures all database operations within the view use anonymized data
    by wrapping the dispatch method.

    Example:
        >>> class SensitiveReportView(AnonymizedDataMixin, ListView):
        ...     model = User
        ...     template_name = 'sensitive_report.html'
        ...     anonymized_role = 'custom_masked_role'  # Optional, defaults to the DEFAULT_MASKED_ROLE setting

        >>> class APIView(AnonymizedDataMixin, View):
        ...     def get(self, request):
        ...         users = User.objects.all()  # Automatically anonymized
        ...         return JsonResponse({'users': list(users.values())})
    """

    anonymized_role: str | None = None
    auto_create_role: bool = True

    def dispatch(self, request, *args, **kwargs):
        """Override dispatch to use anonymized data context"""
        if hasattr(request, "user"):
            # Load the user as the real role: Django's session check compares the unmasked password hash
            _ = request.user.is_authenticated
        request.view_masks_data = True  # for AnonRoleMiddleware
        with anonymized_data(role_name=self.anonymized_role, auto_create=self.auto_create_role):
            response = super().dispatch(request, *args, **kwargs)
            return mask_lazy_response(response, self.anonymized_role, self.auto_create_role)


class MaskedGroupsMixin:
    """
    Mixin that masks a Django REST framework view for users in MASKED_GROUPS.

    A REST framework view authenticates the user itself, with a token for example. That happens after
    AnonRoleMiddleware has chosen the database role, so the view has to mask its own data.

    The masked block starts after authentication, which reads real data and may write, and covers
    permission checks, the handler and rendering. Load data after super().initial(): what a view reads
    before it, or in dispatch(), is real. Other users see real data, as with the middleware.

    Example:
        >>> class CustomerViewSet(MaskedGroupsMixin, viewsets.ReadOnlyModelViewSet):
        ...     queryset = Customer.objects.all()
        ...     serializer_class = CustomerSerializer
    """

    def dispatch(self, request, *args, **kwargs):
        with contextlib.ExitStack() as self._masked_block:
            self._is_masked = False
            response = super().dispatch(request, *args, **kwargs)
            # An async view would enter the block after it has closed, so mask_lazy_response() refuses it
            return mask_lazy_response(response) if self._is_masked or inspect.isawaitable(response) else response

    def perform_authentication(self, request):
        super().perform_authentication(request)
        request._request.view_masks_data = True  # for AnonRoleMiddleware
        if should_mask(request):
            self._masked_block.enter_context(anonymized_data())
            self._is_masked = True
