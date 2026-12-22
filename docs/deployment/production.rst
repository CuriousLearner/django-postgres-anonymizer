Production Deployment
=====================

This guide covers deploying Django PostgreSQL Anonymizer in production environments, focusing on package-specific configuration and best practices.

Production Configuration
------------------------

Security Settings
~~~~~~~~~~~~~~~~~

.. code-block:: python

   # settings/production.py
   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['analysts', 'external_auditors'],
       'VALIDATE_FUNCTIONS': True,        # ALWAYS enable
       'ALLOW_CUSTOM_FUNCTIONS': False,   # Restrict to anon namespace
       'ENABLE_LOGGING': True,            # Record operations in MaskingLog
   }

Environment Variables
~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

   # Production environment variables
   export POSTGRES_ANON_ENABLED=true
   export POSTGRES_ANON_MASKED_GROUPS=analysts,external_auditors
   export POSTGRES_ANON_VALIDATE_FUNCTIONS=true
   export POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS=false
   export POSTGRES_ANON_ENABLE_LOGGING=true

Prerequisites
~~~~~~~~~~~~~

1. **PostgreSQL Anonymizer Extension** installed and configured
2. **Database roles** properly set up (``masked_reader``, etc.)
3. **Anonymization rules** tested and validated
4. **Backup strategy** that includes rule data

Application Database User Without Superuser
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``anon_init`` and the automatic role setup need a superuser. If the application connects as a regular
user, run this once per database as a superuser instead:

.. code-block:: sql

   CREATE EXTENSION IF NOT EXISTS anon;
   -- Loads the data behind anon.fake_*(); without it those masks return NULL
   SELECT anon.init();
   ALTER DATABASE myapp SET anon.transparent_dynamic_masking = on;
   -- Roles belong to the whole server, so leave this line out for a second database
   CREATE ROLE masked_reader;
   SECURITY LABEL FOR anon ON ROLE masked_reader IS 'MASKED';
   GRANT pg_read_all_data TO masked_reader;
   -- Lets the application SET ROLE without inheriting read access to every table.
   -- PostgreSQL 14 and 15 reject WITH INHERIT FALSE: leave it out there, and the application
   -- user inherits that read access unless it is created with NOINHERIT
   GRANT masked_reader TO myapp_user WITH INHERIT FALSE;

Without the last grant, switching to the masked role fails with ``permission denied to set role``.

``pg_read_all_data`` also opens PostgreSQL's own catalogs to the application user, such as the password hashes of
all database users in ``pg_authid``. To open only your own tables, use these grants in place of that line:

.. code-block:: sql

   -- The anon schema holds the data behind anon.fake_*(). Repeat this line after upgrading the extension
   GRANT SELECT ON ALL TABLES IN SCHEMA public, anon TO masked_reader;
   -- anon_dump reads the sequences too
   GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO masked_reader;
   -- For the tables of later migrations, which run as myapp_user
   ALTER DEFAULT PRIVILEGES FOR ROLE myapp_user IN SCHEMA public GRANT SELECT ON TABLES TO masked_reader;
   ALTER DEFAULT PRIVILEGES FOR ROLE myapp_user IN SCHEMA public GRANT SELECT ON SEQUENCES TO masked_reader;

If your project has tables in other schemas, repeat these grants for each schema and add
``GRANT USAGE ON SCHEMA name TO masked_reader``. Masked users get an error for the tables of a schema without
these grants. Do not run ``anon_fix_permissions`` for such a role, because it grants ``pg_read_all_data``.

Then restart the application and any connection pooler such as PgBouncer. Masked requests fail on connections
that were open before ``ALTER DATABASE``.

Only the owner of a table can change its masks. If the application's user is not the owner, applying a rule in
the admin fails, and disabling or deleting one shows an error and leaves the mask in place. Run ``anon_apply``, or
``anon_drop --table TABLE --column COLUMN`` to remove a mask, as the owner instead.

A Schema for Each Tenant
~~~~~~~~~~~~~~~~~~~~~~~~

A rule for ``shop_customer`` masks the one table that this name finds on the ``search_path``. In a project with a schema
for each tenant, ``anon_apply`` masks one tenant. Masked users then read the real data of all others, and ``anon_dump``
writes it. Apply the rules for every tenant, and again for each new one:

.. code-block:: python

   # mask_tenants.py
   from django.core.management import call_command
   from django.db import connection

   for schema in ('tenant_a', 'tenant_b'):
       with connection.cursor() as cursor:
           cursor.execute("SELECT set_config('search_path', %s, false)", [f'{schema}, public'])
       call_command('anon_apply')

   call_command('anon_validate', strict=True)  # fails while a tenant has no masks
   call_command('anon_dump', 'anonymized.sql')

Run the file with ``python manage.py shell < mask_tenants.py``. It stops at the first error. Lines that you paste into
the shell do not, and the last one then writes real data. ``anon_dump`` is in the file because it applies the rules too,
and finds their tables on the ``search_path`` of a tenant. The dump holds all tenants.

With django-tenants, which sets the ``search_path`` itself, use its commands instead:

.. code-block:: bash

   python manage.py all_tenants_command --no-public anon_apply &&
   python manage.py tenant_command anon_validate --strict --schema=tenant_a &&
   python manage.py tenant_command anon_dump anonymized.sql --schema=tenant_a

Name the schemas in the ``search_path`` of your application. ``"$user"`` stands for the masked role in a masked block,
so a schema with the name of the application's database user is not found there.

Upgrading the Extension
~~~~~~~~~~~~~~~~~~~~~~~

The extension cannot be updated in place: ``ALTER EXTENSION anon UPDATE`` fails, because it ships no update
scripts. Install the new release on the database server and restart PostgreSQL, because the running server keeps the
old library. Then run this in each database as a superuser:

.. code-block:: bash

   psql -c "DROP EXTENSION anon"
   python manage.py anon_init

The masking rules on the columns and the masked roles survive the drop, and ``anon_init`` creates the
extension again and loads its data. Until this is done, the database still reports the old release, and masked
requests fail if it is older than the package supports.

``DROP EXTENSION`` is refused while views or other objects use ``anon`` functions. Drop those first and create
them again afterwards. If your rules mask columns of such a view, run ``anon_apply`` then: the new view has no
masks yet. ``DROP EXTENSION`` is also refused while the ``anon`` schema holds functions of your own. Move those
to a schema of your own, change your rules to the new name and run ``anon_apply``:

.. code-block:: sql

   CREATE SCHEMA masks;
   SECURITY LABEL FOR anon ON SCHEMA masks IS 'TRUSTED';
   ALTER FUNCTION anon.my_mask() SET SCHEMA masks;

Rules can use such a function when ``ALLOW_CUSTOM_FUNCTIONS`` is on.

Deployment Process
------------------

Safe Deployment Steps
~~~~~~~~~~~~~~~~~~~~~

1. **Validate Configuration**:

   .. code-block:: bash

      # Test configuration before deployment
      python manage.py check
      python manage.py anon_status
      python manage.py anon_validate

2. **Deploy Application Code**:

   Deploy your Django application using your preferred method, ensuring the anonymization package is included.

3. **Apply Database Changes** (if any):

   .. code-block:: bash

      # Run migrations first
      python manage.py migrate

      # Then apply the rules again: a column that a migration drops and recreates loses its mask
      python manage.py anon_apply

4. **Verify Anonymization**:

   .. code-block:: bash

      # Check that every rule is applied and in place, that masked users can read the tables, that no
      # view and no other schema shows real data and that the masked groups exist. Run it as the
      # database user your application connects with
      python manage.py anon_validate --strict

      # Test that anonymization is working
      python manage.py shell -c "
      from django_postgres_anon.context_managers import anonymized_data
      from django.contrib.auth.models import User

      # Get original data
      original_user = User.objects.first()
      original_email = original_user.email if original_user else None

      # Get anonymized data
      with anonymized_data():
          anon_user = User.objects.first()
          anon_email = anon_user.email if anon_user else None

      # Verify emails are different (anonymization is working)
      if original_email and anon_email and original_email != anon_email:
          print('Anonymization verified: email changed')
      else:
          print('Anonymization may not be working')
      "

Health Checks
-------------

Let your monitoring call a view that enters a masked block, as a masked request does. A load balancer should not call
it, because it answers 503 while a saved rule waits for ``anon_apply``:

.. code-block:: python

   # health/views.py
   from django.db import DatabaseError
   from django.http import JsonResponse
   from django_postgres_anon.config import get_anon_setting
   from django_postgres_anon.context_managers import anonymized_data
   from django_postgres_anon.exceptions import AnonymizationError
   from django_postgres_anon.models import MaskingRule

   def anonymization_health(request):
       try:
           with anonymized_data():  # fails when this connection cannot switch to the masked role
               pass
           # Leave ENABLED out if you use anonymized_data() or @use_anonymized_data without the middleware
           healthy = get_anon_setting('ENABLED') and not MaskingRule.objects.filter(
               enabled=True, applied_at=None
           ).exists()
       except (AnonymizationError, DatabaseError):
           healthy = False
       return JsonResponse({'status': 'healthy' if healthy else 'error'}, status=200 if healthy else 503)

The view does not look at the masked tables or the groups. Run ``anon_validate --strict`` after each deployment and
once a day. It also finds a table that masked users cannot read, a mask that a migration removed and a group that
somebody renamed.

Monitoring and Logging
----------------------

The ``django_postgres_anon`` logger warns when the package creates a masked role, when it cannot set one up, and when a
mask stays after its rule was disabled or deleted. It does not log masked requests:

.. code-block:: python

   # settings/production.py
   LOGGING = {
       'version': 1,
       'disable_existing_loggers': False,
       'handlers': {
           'file': {
               'level': 'INFO',
               'class': 'logging.handlers.RotatingFileHandler',
               'filename': '/var/log/django/anonymization.log',
               'maxBytes': 10485760,  # 10MB
               'backupCount': 5,
           },
       },
       'loggers': {
           'django_postgres_anon': {
               'handlers': ['file'],
               'level': 'INFO',
               'propagate': True,
           },
       },
   }

Security Best Practices
-----------------------

1. **Validate All Function Expressions**: Always keep ``VALIDATE_FUNCTIONS=True``
2. **Restrict Custom Functions**: Keep ``ALLOW_CUSTOM_FUNCTIONS=False`` in production
3. **Audit Group Membership**: Regularly review who has access to masked groups
4. **Alert on failed masked requests**: They raise ``AnonymizationError``, or a database error when the application may
   not switch to the masked role
5. **Backup Rule Data**: Include anonymization rules in your backup strategy. After ``loaddata``, run ``anon_apply``,
   because the masks are not in the backup

Troubleshooting
---------------

.. _common-issues:

Common Issues
~~~~~~~~~~~~~

1. **Role Switching Failures**:

   .. code-block:: bash

      # Check if masked_reader role exists
      python manage.py shell -c "
      from django.db import connection
      with connection.cursor() as cursor:
          cursor.execute('SELECT rolname FROM pg_roles WHERE rolname = %s', ['masked_reader'])
          print('Role exists:', bool(cursor.fetchone()))
      "

2. **Permission Errors**:

   ``permission denied to set role`` means that the application's database user cannot switch to the masked role. Run
   the ``GRANT masked_reader`` statement in `Application Database User Without Superuser`_.

   When masked users cannot read a table and you gave the role its own grants instead of ``pg_read_all_data``, repeat
   those grants. Otherwise run this as a database superuser:

   .. code-block:: bash

      python manage.py anon_fix_permissions --role masked_reader

3. **Configuration Issues**:

   .. code-block:: bash

      # Validate current configuration
      python manage.py shell -c "
      from django_postgres_anon.config import get_anon_setting
      print(f'Enabled: {get_anon_setting(\"ENABLED\")}')
      print(f'Groups: {get_anon_setting(\"MASKED_GROUPS\")}')
      "

Emergency Procedures
~~~~~~~~~~~~~~~~~~~~

These steps turn the masking of requests off, for example when masked pages fail. Masked users see the real data from
then on, so deactivate their accounts first if they must not see it. Views with ``@use_anonymized_data``,
``AnonymizedDataMixin`` or an ``anonymized_data()`` block stay masked, and keep failing:

.. code-block:: bash

   # Set environment variable and restart application
   export POSTGRES_ANON_ENABLED=false
   # Then restart your Django application

   # Or update settings.py and restart
   # POSTGRES_ANON = {'ENABLED': False}

Auditing
--------

Audit Logs
~~~~~~~~~~

Monitor anonymization operations through the built-in logging:

.. code-block:: python

   # Generate audit report
   from django.db.models import Count
   from django_postgres_anon.models import MaskingLog

   def audit_report(start_date, end_date):
       # No order_by() here: the counts below would then group by timestamp too
       logs = MaskingLog.objects.filter(timestamp__range=[start_date, end_date])

       return {
           'total_operations': logs.count(),
           'successful_operations': logs.filter(success=True).count(),
           'failed_operations': logs.filter(success=False).count(),
           'operations_by_type': logs.values('operation').annotate(
               count=Count('id')
           ),
           'operations_by_user': logs.values('user').annotate(
               count=Count('id')
           )
       }

See Also
--------

- :doc:`../getting-started/index` - Installation requirements
- :doc:`../reference/settings` - Configuration reference
- :doc:`../guides/usage-patterns` - Usage patterns and middleware
