"""Context managers for dynamic anonymization role switching"""

import contextlib
import inspect
from collections.abc import Generator

from django.db import connection, connections, transaction
from django.http import StreamingHttpResponse
from django.template.response import SimpleTemplateResponse

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.utils import restore_role, switch_to_role


@contextlib.contextmanager
def anonymized_data(role_name: str | None = None, auto_create: bool = True) -> Generator[None, None, None]:
    """
    Context manager for temporarily switching to an anonymized database role.

    Queries inside the block run as the masked role and see the values produced by the
    PostgreSQL Anonymizer masking rules instead of the real data. The block runs in a
    transaction on the default database, and queries on other databases raise
    AnonymizationError, because only the default connection is switched.

    QuerySets are lazy: evaluate them inside the block, because a query that runs after the
    block exits returns real data.

    When auth_user.password is masked, read request.user before entering the block: Django
    checks the session against the password hash, so the check fails for a user first loaded
    inside it. Django loads request.auser() separately: if async code in the block calls it,
    await it before the block too.

    Args:
        role_name: Name of the masked role to use. Defaults to the DEFAULT_MASKED_ROLE setting.
        auto_create: Whether to create and set up the role if it isn't ready for masking yet.

    Example:
        >>> with anonymized_data():
        ...     emails = list(User.objects.values_list("email", flat=True))  # Anonymized emails

        >>> with anonymized_data('custom_masked_role'):
        ...     sensitive_data = list(SensitiveModel.objects.all())

    Raises:
        AnonymizationError: If dynamic masking is not active, or the role is not set up for
            masking and cannot be created. The block never runs with real data in that case.
    """
    with transaction.atomic():
        # Before the other databases are refused: a router can keep the log entry about a new role in one of them
        previous_role = switch_to_role(role_name or get_anon_setting("DEFAULT_MASKED_ROLE"), auto_create=auto_create)
        try:
            with _refuse_other_databases():
                yield
        finally:
            restore_role(previous_role)


@contextlib.contextmanager
def _refuse_other_databases():
    def refuse(execute, sql, params, many, context):
        raise AnonymizationError(
            f"Masked data is only available on the {connection.alias!r} database; "
            f"this query would read real data from {context['connection'].alias!r}"
        )

    with contextlib.ExitStack() as stack:
        for other in connections.all():
            if other.alias != connection.alias:
                stack.enter_context(other.execute_wrapper(refuse))
        yield


def mask_lazy_response(response, role_name: str | None = None, auto_create: bool = True):
    """Make sure a view's response body is produced as the masked role.

    Call it inside an anonymized_data() block. A TemplateResponse normally renders after the
    view returns and a streaming body is produced while the server sends it; both happen
    outside the block and would read real data.
    """
    if inspect.isawaitable(response) or inspect.isgenerator(response) or inspect.isasyncgen(response):
        # Their code would run after the masked block exits
        close = getattr(response, "close", None)
        if close:
            close()
        raise AnonymizationError("Async views and generators can't be used with masked data")
    if isinstance(response, SimpleTemplateResponse) and not response.is_rendered:
        if hasattr(response, "data") and not hasattr(response, "accepted_renderer"):
            # Django REST framework picks the renderer after the handler returns, outside the masked block
            raise AnonymizationError(
                "@use_anonymized_data can't wrap a REST framework handler. Put it above @api_view, or on the "
                "dispatch method of a class-based view."
            )
        # With ATOMIC_REQUESTS, Django REST framework marks the transaction for rollback before it renders an
        # error, and Django then blocks the queries of the page
        needs_rollback = transaction.get_rollback()
        transaction.set_rollback(False)
        response.render()
        transaction.set_rollback(needs_rollback)
    elif isinstance(response, StreamingHttpResponse):
        if response.is_async:
            raise AnonymizationError("Async streaming responses cannot be served with masked data")
        response.streaming_content = _masked_stream(response.streaming_content, role_name, auto_create)
    return response


def _masked_stream(content, role_name, auto_create):
    with anonymized_data(role_name, auto_create=auto_create):
        yield from content
