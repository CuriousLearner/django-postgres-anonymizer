Getting Started
===============

This guide will get you up and running with Django PostgreSQL Anonymizer in 10 minutes.

Requirements
------------

* Python 3.11+
* Django 5.2+
* PostgreSQL 14+ (15+ with Django 6.1) with the Anonymizer extension
* A PostgreSQL driver for Django: psycopg 3 (recommended) or psycopg2

Step 1: Install PostgreSQL Anonymizer Extension
-----------------------------------------------

**Docker (Recommended for Development):**

.. code-block:: bash

   docker run -d \
     --name postgres-anon \
     -e POSTGRES_PASSWORD=postgres \
     -p 5432:5432 \
     registry.gitlab.com/dalibo/postgresql_anonymizer:stable

**Other platforms:** follow the `PostgreSQL Anonymizer installation guide
<https://postgresql-anonymizer.readthedocs.io/en/stable/INSTALL/>`_. Version 3.3.1 or later is required:
earlier releases return real data to masked roles in some queries, so masked requests fail on them. Use the
latest release, which fixes further bypasses.

**Verify Installation:**

.. code-block:: sql

   CREATE EXTENSION IF NOT EXISTS anon CASCADE;
   SELECT anon.init();

Step 2: Install Django Package
-------------------------------

.. code-block:: bash

   pip install django-postgres-anonymizer

Step 3: Configure Django
-------------------------

**Add to settings.py:**

.. code-block:: python

   INSTALLED_APPS = [
       # ... your apps
       'django_postgres_anon',
   ]

   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['analysts', 'qa_team'],
   }

   # Needed for group-based masking: without it, users in MASKED_GROUPS see real data
   MIDDLEWARE = [
       # ...
       'django.contrib.auth.middleware.AuthenticationMiddleware',
       'django_postgres_anon.middleware.AnonRoleMiddleware',  # directly after the last middleware that sets request.user
       # ...
   ]

**Environment Variables (12-Factor Apps):**

.. code-block:: bash

   export POSTGRES_ANON_ENABLED=true
   export POSTGRES_ANON_MASKED_GROUPS=analysts,qa_team

Step 4: Initialize
-------------------

.. code-block:: bash

   python manage.py migrate
   python manage.py anon_init

``anon_init`` must run as a database superuser, with the ``anon`` library loaded through
``shared_preload_libraries`` or ``session_preload_libraries``. It
installs the extension and turns on ``anon.transparent_dynamic_masking`` for the database, which the
masked role needs to see masked values. Masked access raises ``AnonymizationError`` instead of
returning real data until this is done.

Step 5: Create Anonymization Rules
-----------------------------------

**Option A: Use Built-in Presets**

.. code-block:: bash

   # Django auth tables
   python manage.py anon_load_yaml django_auth
   python manage.py anon_apply

The other presets need the names of your own tables first. See ``anon_load_yaml`` in :doc:`../reference/api`.

**Option B: Create Custom Rules**

.. code-block:: python

   from django_postgres_anon.models import MaskingRule

   MaskingRule.objects.create(
       table_name='auth_user',
       column_name='email',
       function_expr='anon.dummy_safe_email()',
       enabled=True
   )

.. code-block:: bash

   python manage.py anon_apply

Step 6: Use Anonymized Data
----------------------------

**Automatic (Middleware):**

Users in ``MASKED_GROUPS`` automatically see anonymized data:

.. code-block:: python

   # Any user in 'analysts' group sees anonymized data
   User.objects.all()  # Emails are anonymized

**Manual (Context Manager):**

.. code-block:: python

   from django_postgres_anon.context_managers import anonymized_data

   with anonymized_data():
       users = User.objects.all()  # Anonymized
       export_to_csv(users)

**Decorator:**

.. code-block:: python

   from django_postgres_anon.decorators import use_anonymized_data

   @use_anonymized_data
   def analytics_report(request):
       return JsonResponse({
           'users': list(User.objects.values('email'))
       })

Configuration Reference
-----------------------

**Common Settings:**

.. code-block:: python

   POSTGRES_ANON = {
       # Enable/disable anonymization
       'ENABLED': True,

       # User groups that see anonymized data
       'MASKED_GROUPS': ['analysts', 'qa_team'],

       # Security
       'VALIDATE_FUNCTIONS': True,
       'ALLOW_CUSTOM_FUNCTIONS': False,

       # Audit logging
       'ENABLE_LOGGING': True,
   }

**Environment-Specific:**

Development:

.. code-block:: python

   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['developers'],
   }

Production:

.. code-block:: python

   # The package reads POSTGRES_ANON_ENABLED and POSTGRES_ANON_MASKED_GROUPS from the
   # environment itself, and they override these values
   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['analysts', 'external_auditors'],
       'VALIDATE_FUNCTIONS': True,
       'ENABLE_LOGGING': True,
   }

Cloud Platform Notes
--------------------

A managed PostgreSQL service must offer the Anonymizer extension. The extension's
`install page <https://postgresql-anonymizer.readthedocs.io/en/latest/INSTALL/#install-in-the-cloud>`__ lists the services that do.
Check that yours has release 3.3.1 or later and that ``python manage.py anon_init`` and ``python manage.py anon_validate``
pass there. Otherwise run PostgreSQL yourself, for example on a virtual machine or in Docker.

Next Steps
----------

* :doc:`../guides/usage-patterns` - Learn different usage patterns
* :doc:`../reference/settings` - Complete configuration reference
* :doc:`../examples/django-auth` - Real-world example
* :doc:`../deployment/production` - Production deployment guide
