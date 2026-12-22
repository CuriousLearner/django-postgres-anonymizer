"""
Enhanced views demonstrating django-postgres-anonymizer features
"""

from typing import Any

from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_http_methods
from django.views.generic import TemplateView

from django_postgres_anon.context_managers import anonymized_data
from django_postgres_anon.decorators import use_anonymized_data
from django_postgres_anon.mixins import AnonymizedDataMixin
from django_postgres_anon.models import MaskingRule
from django_postgres_anon.utils import validate_function_syntax

from .models import Customer

# The masking functions to suggest for each kind of column in the validator demo
SUGGESTED_FUNCTIONS = {
    "email": ["anon.dummy_safe_email()"],
    "name": ["anon.dummy_name()"],
    "phone": ["anon.dummy_phone_number()"],
    "ssn": ["anon.random_number_with_format('###-##-####')"],
    "address": ["anon.dummy_street_name()"],
    "numeric": ["anon.random_in_numrange('[0,1000]')"],
    "text": ["anon.dummy_words('[4,9)')", "anon.partial({col}, 2, '***', 2)"],
}


@login_required
@require_http_methods(["GET"])
def context_manager_demo(request: HttpRequest) -> HttpResponse:
    """Demonstrate context manager usage for anonymized data access"""
    fields = ("username", "email", "first_name", "last_name")

    # Normal data access - direct query without role switching
    context = {"normal_data": list(User.objects.values(*fields)[:5])}

    # Using anonymized_data context manager
    with anonymized_data():
        context["anonymized_data"] = list(User.objects.values(*fields)[:5])

    # Using anonymized_data with specific role
    with anonymized_data("masked_reader"):
        context["role_switched_data"] = list(User.objects.values(*fields)[:5])

    return render(request, "sample_app/context_manager_demo.html", context)


@login_required
@use_anonymized_data
def decorated_user_list(request: HttpRequest) -> JsonResponse:
    """View using the @use_anonymized_data decorator"""
    users = User.objects.values("username", "email", "first_name", "last_name")[:10]
    return JsonResponse(
        {"message": "Data accessed with @use_anonymized_data decorator", "users": list(users), "anonymized": True}
    )


@method_decorator(login_required, name="dispatch")
class AnonymizedCustomerView(AnonymizedDataMixin, TemplateView):
    """Class-based view using AnonymizedDataMixin to show only anonymized data"""

    template_name = "sample_app/anonymized_customer_view.html"

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        # Data will be automatically anonymized due to the mixin
        context.update(
            {
                "customers": Customer.objects.select_related("user")[:10],
                "mixin_used": "AnonymizedDataMixin",
                "total_customers": Customer.objects.count(),
            }
        )
        return context


@login_required
@require_http_methods(["GET", "POST"])
def function_validator_demo(request: HttpRequest) -> HttpResponse:
    """Check the syntax of masking functions, and suggest functions for a kind of column"""
    functions = [
        "anon.dummy_safe_email()",
        "anon.hash({col})",
        "anon.partial({col}, 2, '***', 2)",
        "invalid_function()",
        "anon.unknown_function()",  # passes: only the syntax is checked, and masked reads fail once it is applied
    ]
    if submitted := request.POST.get("function_expr"):
        functions.insert(0, submitted)
    context = {
        "validation_results": [
            {"function": function, "is_valid": validate_function_syntax(function)} for function in functions
        ],
        "suggestions": SUGGESTED_FUNCTIONS.get(request.POST.get("column_type"), []),
    }
    return render(request, "sample_app/function_validator_demo.html", context)


def compared_fields(customer: Customer) -> dict[str, Any]:
    return {
        "username": customer.user.username,
        "email": customer.user.email,
        "first_name": customer.user.first_name,
        "last_name": customer.user.last_name,
        "phone": customer.phone,
        "ssn": customer.ssn,
        "annual_income": customer.annual_income,
    }


@login_required
def masking_comparison_view(request: HttpRequest) -> HttpResponse:
    """Compare data before and after masking rules are applied"""
    comparison_data = []
    for customer in Customer.objects.select_related("user")[:3]:
        with anonymized_data():
            # Fetch the same customer with anonymized data
            masked_customer = Customer.objects.select_related("user").get(pk=customer.pk)
        comparison_data.append(
            {
                "customer_id": customer.pk,
                "normal": compared_fields(customer),
                "anonymized": compared_fields(masked_customer),
            }
        )

    context = {"comparison_data": comparison_data, "active_rules": MaskingRule.objects.filter(enabled=True)}
    return render(request, "sample_app/masking_comparison.html", context)
