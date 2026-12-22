"""
Enhanced views demonstrating django-postgres-anonymizer features
"""

import logging
from typing import Any

from django.contrib import messages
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

logger = logging.getLogger(__name__)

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

    context = {
        "normal_data": [],
        "anonymized_data": [],
        "role_switched_data": [],
    }

    try:
        # Normal data access - direct query without role switching
        normal_users = list(User.objects.values("username", "email", "first_name", "last_name")[:5])
        context["normal_data"] = normal_users

        # Using anonymized_data context manager
        try:
            with anonymized_data():
                anonymized_users = list(User.objects.values("username", "email", "first_name", "last_name")[:5])
                context["anonymized_data"] = anonymized_users
        except Exception as e:
            logger.warning(f"Anonymized data context manager failed: {e}")
            context["anonymized_data"] = [{"error": f"Context manager failed: {e}"}]

        # Using anonymized_data with specific role
        try:
            with anonymized_data("masked_reader"):
                role_users = list(User.objects.values("username", "email", "first_name", "last_name")[:5])
                context["role_switched_data"] = role_users
        except Exception as e:
            logger.warning(f"Anonymized data with custom role failed: {e}")
            context["role_switched_data"] = [{"error": f"Custom role failed: {e}"}]

    except Exception as e:
        logger.error(f"Context manager demo error: {e}")
        messages.error(request, f"Demo error: {e}")

    return render(request, "sample_app/context_manager_demo.html", context)


@login_required
@use_anonymized_data
def decorated_user_list(request: HttpRequest) -> JsonResponse:
    """View using the @use_anonymized_data decorator"""
    try:
        users = User.objects.values("username", "email", "first_name", "last_name")[:10]
        return JsonResponse(
            {"message": "Data accessed with @use_anonymized_data decorator", "users": list(users), "anonymized": True}
        )
    except Exception as e:
        logger.error(f"Decorated user list error: {e}")
        return JsonResponse({"error": str(e)}, status=500)


@method_decorator(login_required, name="dispatch")
class AnonymizedCustomerView(AnonymizedDataMixin, TemplateView):
    """Class-based view using AnonymizedDataMixin to show only anonymized data"""

    template_name = "sample_app/anonymized_customer_view.html"

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)

        try:
            # Data will be automatically anonymized due to the mixin
            customers = Customer.objects.select_related("user").all()[:10]

            context.update(
                {
                    "customers": customers,
                    "mixin_used": "AnonymizedDataMixin",
                    "total_customers": customers.count(),
                }
            )
        except Exception as e:
            logger.error(f"AnonymizedCustomerView error: {e}")
            context["error"] = str(e)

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


@login_required
def masking_comparison_view(request: HttpRequest) -> HttpResponse:
    """Compare data before and after masking rules are applied"""

    context = {"comparison_data": [], "active_rules": []}

    try:
        # Get active masking rules (before switching to masked role)
        active_rules = MaskingRule.objects.filter(enabled=True)
        context["active_rules"] = active_rules

        # Get sample data for comparison (before switching to masked role)
        sample_customers = Customer.objects.select_related("user")[:3]

        for customer in sample_customers:
            # Normal access
            normal_data = {
                "username": customer.user.username,
                "email": customer.user.email,
                "first_name": customer.user.first_name,
                "last_name": customer.user.last_name,
                "phone": customer.phone,
                "ssn": customer.ssn,
                "annual_income": customer.annual_income,
            }

            # Try to get anonymized version
            try:
                with anonymized_data():
                    # Fetch the same customer with anonymized data
                    anon_customer = Customer.objects.select_related("user").get(pk=customer.pk)
                    anonymized_data_dict = {
                        "username": anon_customer.user.username,
                        "email": anon_customer.user.email,
                        "first_name": anon_customer.user.first_name,
                        "last_name": anon_customer.user.last_name,
                        "phone": anon_customer.phone,
                        "ssn": anon_customer.ssn,
                        "annual_income": anon_customer.annual_income,
                    }
            except Exception as e:
                logger.warning(f"Could not fetch anonymized data: {e}")
                anonymized_data_dict = {"error": f"Anonymization failed: {e}"}

            context["comparison_data"].append(
                {"customer_id": customer.pk, "normal": normal_data, "anonymized": anonymized_data_dict}
            )

    except Exception as e:
        logger.error(f"Masking comparison error: {e}")
        messages.error(request, f"Comparison demo error: {e}")

    return render(request, "sample_app/masking_comparison.html", context)
