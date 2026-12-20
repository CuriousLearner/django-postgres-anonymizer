"""Class-based view mixins for Django PostgreSQL Anonymizer"""

from django_postgres_anon.context_managers import anonymized_data, mask_lazy_response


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
        with anonymized_data(role_name=self.anonymized_role, auto_create=self.auto_create_role):
            response = super().dispatch(request, *args, **kwargs)
            return mask_lazy_response(response, self.anonymized_role, self.auto_create_role)
