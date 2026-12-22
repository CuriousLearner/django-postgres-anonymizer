Settings Reference
==================

This page documents all available configuration options for Django PostgreSQL Anonymizer.

Core Configuration
------------------

POSTGRES_ANON
~~~~~~~~~~~~~

The main configuration dictionary containing all anonymization settings.

.. code-block:: python

   # settings.py
   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['analysts', 'qa_team'],
       'VALIDATE_FUNCTIONS': True,
       'ALLOW_CUSTOM_FUNCTIONS': False,
       'ENABLE_LOGGING': True,
   }

Individual Settings
-------------------

ENABLED
~~~~~~~

**Type:** ``bool``
**Default:** ``False``
**Environment Variable:** ``POSTGRES_ANON_ENABLED``

Controls whether ``AnonRoleMiddleware`` and ``MaskedGroupsMixin`` mask requests from users in ``MASKED_GROUPS``.

.. code-block:: python

   # Disable anonymization (useful for development)
   POSTGRES_ANON = {
       'ENABLED': False,
   }

**Environment Variable Usage:**

.. code-block:: bash

   export POSTGRES_ANON_ENABLED=true
   # or
   export POSTGRES_ANON_ENABLED=false

**Notes:**

- When disabled, users in ``MASKED_GROUPS`` see real data
- ``anonymized_data()``, ``@use_anonymized_data``, ``AnonymizedDataMixin`` and the management commands work
  the same either way
- Useful for development environments where you need real data
- Can be toggled without code changes using environment variables

MASKED_GROUPS
~~~~~~~~~~~~~

**Type:** ``list[str]``
**Default:** ``['view_masked_data']``
**Environment Variable:** ``POSTGRES_ANON_MASKED_GROUPS``

List of Django user groups that should automatically see anonymized data.

.. code-block:: python

   POSTGRES_ANON = {
       'MASKED_GROUPS': ['analysts', 'qa_team', 'external_auditors'],
   }

**Environment Variable Usage:**

.. code-block:: bash

   # Comma-separated list
   export POSTGRES_ANON_MASKED_GROUPS=analysts,qa_team,external_auditors

**Notes:**

- Users in these groups see anonymized data automatically via middleware
- Django REST framework views need ``MaskedGroupsMixin``, see :doc:`../guides/usage-patterns`
- Group names must match Django auth groups exactly
- An empty list masks nobody. While ``ENABLED`` is on, ``manage.py check`` reports it as an error
- Case-sensitive group name matching. ``anon_validate`` warns about a name that no group has

DEFAULT_MASKED_ROLE
~~~~~~~~~~~~~~~~~~~

**Type:** ``str``
**Default:** ``'masked_reader'``
**Environment Variable:** ``POSTGRES_ANON_DEFAULT_MASKED_ROLE``

The database role that masked queries run as.

.. code-block:: python

   POSTGRES_ANON = {
       'DEFAULT_MASKED_ROLE': 'masked_reader',
   }

**Environment Variable Usage:**

.. code-block:: bash

   export POSTGRES_ANON_DEFAULT_MASKED_ROLE=masked_reader

**Notes:**

- The middleware switches users in ``MASKED_GROUPS`` to this role
- ``anonymized_data()``, ``use_anonymized_data``, ``AnonymizedDataMixin`` and ``anon_dump`` use it unless
  given another role
- Set up automatically on first use when the application connects as a superuser; otherwise see
  :doc:`../deployment/production`

VALIDATE_FUNCTIONS
~~~~~~~~~~~~~~~~~~

**Type:** ``bool``
**Default:** ``True``
**Environment Variable:** ``POSTGRES_ANON_VALIDATE_FUNCTIONS``

Whether to validate anonymization functions for security.

.. code-block:: python

   POSTGRES_ANON = {
       'VALIDATE_FUNCTIONS': True,  # Recommended
   }

**Environment Variable Usage:**

.. code-block:: bash

   export POSTGRES_ANON_VALIDATE_FUNCTIONS=true

**Security Impact:**

- Rejects malformed function expressions and ``--`` comments, which the
  extension accepts but which break masked reads of the table
- The extension validates each rule itself when it is applied; editing
  rules is still a privileged action
- **Strongly recommended** for all environments
- Disable only if you have custom validation logic

ALLOW_CUSTOM_FUNCTIONS
~~~~~~~~~~~~~~~~~~~~~~

**Type:** ``bool``
**Default:** ``False``
**Environment Variable:** ``POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS``

Whether to allow custom functions outside the ``anon`` namespace.

.. code-block:: python

   # Development - allow custom functions for testing
   POSTGRES_ANON = {
       'ALLOW_CUSTOM_FUNCTIONS': True,
   }

   # Production - restrict to anon namespace only
   POSTGRES_ANON = {
       'ALLOW_CUSTOM_FUNCTIONS': False,
   }

**Environment Variable Usage:**

.. code-block:: bash

   export POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS=false

**Security Considerations:**

- When ``False``: Only ``anon.*`` functions are allowed
- When ``True``: Functions outside the ``anon`` schema can be used. The extension accepts some that come with
  PostgreSQL, such as ``pg_catalog.md5()``. For your own functions, a superuser labels their schema as
  trusted: ``SECURITY LABEL FOR anon ON SCHEMA masks IS 'TRUSTED'``
- Keep your own functions out of the ``anon`` schema. They block ``DROP EXTENSION anon``, which upgrading the
  extension needs
- Production environments should keep this ``False``
- Enable only for development or when you have custom anonymization functions

ENABLE_LOGGING
~~~~~~~~~~~~~~

**Type:** ``bool``
**Default:** ``True``
**Environment Variable:** ``POSTGRES_ANON_ENABLE_LOGGING``

Whether to log anonymization operations for audit purposes.

.. code-block:: python

   POSTGRES_ANON = {
       'ENABLE_LOGGING': True,
   }

**Environment Variable Usage:**

.. code-block:: bash

   export POSTGRES_ANON_ENABLE_LOGGING=true

``SECURITY.md`` in the repository lists what the log records and what it leaves out, under *Audit Logging*.

Environment-Specific Configurations
-----------------------------------

Development
~~~~~~~~~~~

.. code-block:: python

   # settings/development.py
   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['developers'],
       'VALIDATE_FUNCTIONS': True,
       'ALLOW_CUSTOM_FUNCTIONS': True,    # OK for testing
       'ENABLE_LOGGING': True,
   }

Testing
~~~~~~~

.. code-block:: python

   # settings/testing.py
   POSTGRES_ANON = {
       'ENABLED': False,                  # No automatic masking in tests
       'VALIDATE_FUNCTIONS': True,
       'ALLOW_CUSTOM_FUNCTIONS': False,
       'ENABLE_LOGGING': False,           # Reduce test noise
   }

Staging
~~~~~~~

.. code-block:: python

   # settings/staging.py
   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['qa_team', 'stakeholders'],
       'VALIDATE_FUNCTIONS': True,
       'ALLOW_CUSTOM_FUNCTIONS': False,
       'ENABLE_LOGGING': True,
   }

Production
~~~~~~~~~~

.. code-block:: python

   # settings/production.py
   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['analysts', 'external_auditors'],
       'VALIDATE_FUNCTIONS': True,        # ALWAYS in production
       'ALLOW_CUSTOM_FUNCTIONS': False,   # NEVER in production
       'ENABLE_LOGGING': True,            # Keep the audit log
   }

12-Factor App Configuration
---------------------------

All settings support environment variables following 12-factor principles:

.. code-block:: bash

   # The environment of the process
   POSTGRES_ANON_ENABLED=true
   POSTGRES_ANON_MASKED_GROUPS=analysts,qa_team
   POSTGRES_ANON_DEFAULT_MASKED_ROLE=masked_reader
   POSTGRES_ANON_VALIDATE_FUNCTIONS=true
   POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS=false
   POSTGRES_ANON_ENABLE_LOGGING=true

Environment Variable Parsing
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The configuration system automatically parses environment variables:

.. code-block:: text

   # Automatic boolean conversion (case-insensitive)
   'true', 'True', '1', 'yes', 'on' → True
   'false', 'False', '0', 'no', 'off' → False
   any other value, including '' → raises ImproperlyConfigured

   # Automatic list conversion (comma-separated)
   'analysts,qa_team' → ['analysts', 'qa_team']
   no group names, such as '' or ', ,' → raises ImproperlyConfigured

Configuration Validation
------------------------

``python manage.py check`` reports these problems, and ``migrate``, ``runserver`` and the ``anon_*``
commands refuse to run until they are fixed:

- A key in ``POSTGRES_ANON`` that is not a setting, such as a misspelt name
- A value of the wrong type, such as a string for ``MASKED_GROUPS`` or ``None`` for any setting
- ``ENABLED`` with an empty ``MASKED_GROUPS``
- ``ENABLED`` without ``AnonRoleMiddleware`` in ``MIDDLEWARE``. Turn ``ENABLED`` off if the project masks with
  ``anonymized_data()``, ``@use_anonymized_data``, ``AnonymizedDataMixin`` or ``anon_dump`` alone, but not if
  it uses ``MaskedGroupsMixin``, which masks nobody then. If a function or another class wraps the middleware,
  add ``django_postgres_anon.E004`` to ``SILENCED_SYSTEM_CHECKS``
- An invalid value in a ``POSTGRES_ANON_*`` environment variable

A ``POSTGRES_ANON_*`` environment variable that is not a setting, such as a misspelt name, is reported as a
warning.

The checks run with ``manage.py`` commands, not when a WSGI or ASGI server loads the application. An
invalid environment value also raises ``ImproperlyConfigured`` when the setting is first read.

Common Configuration Issues
---------------------------

Issue: Anonymization Not Working
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

**Problem:** Users in masked groups still see real data.

**Solution:**

.. code-block:: python

   # Check configuration
   POSTGRES_ANON = {
       'ENABLED': True,  # Must be True
       'MASKED_GROUPS': ['exact_group_name'],  # Must match Django groups exactly
   }

   # Verify middleware is installed
   MIDDLEWARE = [
       # ...
       'django.contrib.auth.middleware.AuthenticationMiddleware',
       'django_postgres_anon.middleware.AnonRoleMiddleware',  # directly after the last middleware that sets request.user
       # ...
   ]

Then run ``python manage.py anon_validate``. It names the rules that are not applied and the groups that do not exist.

Issue: Permission Errors
~~~~~~~~~~~~~~~~~~~~~~~~

**Problem:** Database permission errors when switching roles.

**Solution:**

.. code-block:: bash

   # As a database superuser
   python manage.py anon_init
   python manage.py anon_fix_permissions --role masked_reader

If the error is ``permission denied to set role``, see :doc:`../deployment/production` for the missing ``GRANT``.

Issue: Environment Variables Not Working
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

**Problem:** Environment variables not being read.

**Solution:** The package reads ``POSTGRES_ANON_*`` variables from the environment of the process itself, and they
replace the values in ``POSTGRES_ANON``. It does not read a ``.env`` file. If you keep the variables in one next to
``manage.py``, load it in ``settings.py``, for example with ``environ.Env.read_env(BASE_DIR / '.env')`` from
django-environ. ``python manage.py check`` reports a misspelt variable.

Best Practices
--------------

1. **Use Environment Variables**: Never hard-code sensitive configuration
2. **Start with Safe Defaults**: Enable features gradually
3. **Test All Environments**: Verify configuration in dev, staging, and production
4. **Document Changes**: Track configuration changes in version control
5. **Monitor Settings**: Log configuration at startup for debugging
6. **Validate Early**: Catch configuration errors during deployment

Security Recommendations
------------------------

Production Security Checklist:

- ✅ ``ENABLED``: ``True`` (if using anonymization)
- ✅ ``VALIDATE_FUNCTIONS``: ``True`` (always)
- ✅ ``ALLOW_CUSTOM_FUNCTIONS``: ``False`` (unless required)
- ✅ ``ENABLE_LOGGING``: ``True`` (keeps the audit log)
- ✅ Use environment variables for all settings
- ✅ Regularly audit ``MASKED_GROUPS`` membership

See Also
--------

- :doc:`../getting-started/index` - Configuration setup guide
- :doc:`../guides/usage-patterns` - Usage patterns and middleware
- :doc:`../examples/django-auth` - Real-world configuration examples
- :doc:`../deployment/production` - Production deployment settings
