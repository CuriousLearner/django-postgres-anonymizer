"""Context managers for dynamic anonymization role switching"""

import contextlib
from collections.abc import Generator

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.utils import restore_role, switch_to_role


@contextlib.contextmanager
def anonymized_data(role_name: str | None = None, auto_create: bool = True) -> Generator[None, None, None]:
    """
    Context manager for temporarily switching to an anonymized database role.

    Queries inside the block run as the masked role and see the values produced by the
    PostgreSQL Anonymizer masking rules instead of the real data.

    Args:
        role_name: Name of the masked role to use. Defaults to the ANONYMIZED_DATA_ROLE setting.
        auto_create: Whether to create and set up the role if it isn't ready for masking yet.

    Example:
        >>> with anonymized_data():
        ...     users = User.objects.all()  # Returns anonymized user data

        >>> with anonymized_data('custom_masked_role'):
        ...     sensitive_data = SensitiveModel.objects.all()

    Raises:
        AnonymizationError: If dynamic masking is not enabled, or the role is not set up for
            masking and cannot be created. The block never runs with real data in that case.
    """
    previous_role = switch_to_role(role_name or get_anon_setting("ANONYMIZED_DATA_ROLE"), auto_create=auto_create)
    try:
        yield
    finally:
        restore_role(previous_role)
