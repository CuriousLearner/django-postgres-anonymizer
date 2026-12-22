"""Context managers for dynamic anonymization role switching"""

import contextlib
import inspect
from collections.abc import Generator

from django.db import connection, connections, transaction
from django.db.models.query import QuerySet, RawQuerySet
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
            Also at the end of a block that lost the role, for example through a raw COMMIT.
    """
    masked_role = role_name or get_anon_setting("DEFAULT_MASKED_ROLE")
    with transaction.atomic():
        # Before real data is refused: a router can keep the log entry about a new role in another database
        previous_role = switch_to_role(masked_role, auto_create=auto_create)
        # On the connection, as Django keeps its savepoints: generators that are read in turns each have a block, and
        # the block that started first can end first. The role must stay until the last one ends
        connection.roles_to_restore = [*getattr(connection, "roles_to_restore", []), previous_role]
        try:
            with _refuse_real_data():
                yield
        finally:
            if not restore_role(connection.roles_to_restore.pop(), masked_role):
                raise AnonymizationError(
                    f"The masked block lost the role {masked_role!r}, so it can have read real data. Don't commit, "
                    "roll back or change the role with SQL inside it, and don't let a library do so on Django's "
                    "connection."
                )


@contextlib.contextmanager
def _refuse_real_data():
    def refuse_without_transaction(execute, sql, params, many, context):
        # 0 is idle. The check at the end of the block can't run after a query that failed, so it is not enough
        if context["cursor"].connection.info.transaction_status == 0:
            raise AnonymizationError(
                "The transaction of the masked block has ended, and the masked role with it. This query would read "
                "real data."
            )
        return execute(sql, params, many, context)

    with connection.execute_wrapper(refuse_without_transaction), contextlib.ExitStack() as stack:
        for other in connections.all():
            if other.alias != connection.alias:
                stack.enter_context(_refuse_queries(other))
        yield


@contextlib.contextmanager
def _refuse_queries(other):
    """Refuse every query on another database, except the ones that run while Django connects to it"""

    def refuse(*args, **kwargs):
        raise AnonymizationError(
            f"Masked data is only available on the {connection.alias!r} database; "
            f"this query would read real data from {other.alias!r}"
        )

    def ensure_connection():
        # With ATOMIC_REQUESTS, Django connects in every request. It runs queries to set the connection up, and so do
        # the apps that use its connection_created signal
        refusals = {name: vars(other).pop(name) for name in ("create_cursor", "ensure_connection")}
        wrappers, other.execute_wrappers = other.execute_wrappers, []
        try:
            other.ensure_connection()
        finally:
            # Such an app can add a wrapper that stays, for example to block writes. It goes to the front, because
            # the masked block takes the last wrapper off when it ends
            wrappers[:0] = [wrapper for wrapper in other.execute_wrappers if wrapper not in wrappers]
            vars(other).update(refusals, execute_wrappers=wrappers)

    with other.execute_wrapper(refuse):
        # For callproc(), copy() and stream(), which execute_wrapper() does not see
        other.create_cursor, other.ensure_connection = refuse, ensure_connection
        try:
            yield
        finally:
            if len(getattr(connection, "roles_to_restore", [])) < 2:  # the last open block, as for the role
                vars(other).pop("create_cursor", None)
                vars(other).pop("ensure_connection", None)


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
    if isinstance(response, (QuerySet, RawQuerySet)):
        raise AnonymizationError(
            "A queryset can run its query after the masked block and read real data. Mask the view that uses it "
            "instead of this function, or return list(queryset.values())."
        )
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
