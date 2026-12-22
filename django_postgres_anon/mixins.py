"""Class-based view mixins for Django PostgreSQL Anonymizer"""

import contextlib
import inspect

from django_postgres_anon.context_managers import anonymized_data, mask_lazy_response
from django_postgres_anon.decorators import use_anonymized_data
from django_postgres_anon.utils import should_mask


class AnonymizedDataMixin:
    """
    Mixin for class-based views to automatically use anonymized data.

    The whole view runs as the masked role, from setup() to the rendered response. List the mixin before
    the view class.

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

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for base in cls.__mro__[: cls.__mro__.index(AnonymizedDataMixin)]:
            # The as_view() of Django's View and of REST framework's viewsets does not call the one below
            if "as_view" in vars(base) and not issubclass(base, AnonymizedDataMixin):
                raise TypeError(
                    f"{cls.__name__} would show real data. List AnonymizedDataMixin, or your base class that has it, "
                    "before the view class"
                )

    @classmethod
    def as_view(cls, *args, **initkwargs):
        # Not only dispatch(): setup() runs before it, and so can the dispatch() of a subclass or another mixin
        view = super().as_view(*args, **initkwargs)
        role = initkwargs.get("anonymized_role", cls.anonymized_role)
        if not isinstance(role, str):  # None, or a property that only dispatch() can read
            role = None
        return use_anonymized_data(role, initkwargs.get("auto_create_role", cls.auto_create_role))(view)

    def dispatch(self, request, *args, **kwargs):
        # Again, for a role that the view chooses per request, and for code that calls dispatch() without as_view()
        masked = use_anonymized_data(self.anonymized_role, self.auto_create_role)(super().dispatch)
        return masked(request, *args, **kwargs)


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
        request._request.checked_user_id = getattr(request.user, "pk", None)  # for AnonRoleMiddleware
        if should_mask(request):
            self._masked_block.enter_context(anonymized_data())
            self._is_masked = True
