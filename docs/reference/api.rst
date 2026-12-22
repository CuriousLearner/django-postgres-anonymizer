API Reference
=============

This page documents the public API of Django PostgreSQL Anonymizer.

Context Managers
----------------

.. autofunction:: django_postgres_anon.context_managers.anonymized_data

Decorators
----------

.. autofunction:: django_postgres_anon.decorators.use_anonymized_data

Mixins
------

.. autoclass:: django_postgres_anon.mixins.AnonymizedDataMixin
   :members:

Models
------

MaskingRule
~~~~~~~~~~~

Defines anonymization rules for database columns.

**Fields:**

* ``table_name`` - Database table name
* ``column_name`` - Column to anonymize
* ``function_expr`` - PostgreSQL Anonymizer function (e.g., ``anon.fake_email()``)
* ``enabled`` - Whether rule is active

Disabling or deleting a rule removes its mask from the column, and ``MaskingLog`` records the removal as a
``drop`` operation. If another applied rule covers the column, such as a rule on the parent of a partition,
the column takes that rule's mask.

MaskingPreset
~~~~~~~~~~~~~

Pre-configured sets of anonymization rules.

**Fields:**

* ``name`` - Preset identifier
* ``description`` - Human-readable description
* ``preset_type`` - Category (healthcare, finance, etc.)

MaskedRole
~~~~~~~~~~

PostgreSQL roles with anonymized data access.

**Fields:**

* ``role_name`` - PostgreSQL role name
* ``created_at`` - Creation timestamp

MaskingLog
~~~~~~~~~~

Audit trail for anonymization operations.

**Fields:**

* ``operation`` - Operation type, one of ``MaskingLog.OPERATION_CHOICES``
* ``user`` - User who performed operation
* ``timestamp`` - When operation occurred
* ``success`` - Whether operation succeeded
* ``error_message`` - Error details if failed
* ``details`` - Additional metadata (JSON)

Configuration
-------------

get_anon_setting
~~~~~~~~~~~~~~~~

Get a configuration setting value with environment variable support.

.. code-block:: python

   from django_postgres_anon.config import get_anon_setting

   # Get individual settings
   enabled = get_anon_setting('ENABLED')
   masked_groups = get_anon_setting('MASKED_GROUPS')
   validate = get_anon_setting('VALIDATE_FUNCTIONS')

Available settings: ``ENABLED``, ``MASKED_GROUPS``, ``DEFAULT_MASKED_ROLE``,
``VALIDATE_FUNCTIONS``, ``ALLOW_CUSTOM_FUNCTIONS``, ``ENABLE_LOGGING``

See :doc:`settings` for details.

Utility Functions
-----------------

validate_anon_extension
~~~~~~~~~~~~~~~~~~~~~~~

Check if PostgreSQL Anonymizer extension is installed and available.

.. code-block:: python

   from django_postgres_anon.utils import validate_anon_extension

   if validate_anon_extension():
       print('Extension is installed')
   else:
       print('Extension not available')

Returns ``True`` if extension is installed, ``False`` otherwise.

Commonly used in health checks and validation scripts.

Management Commands
-------------------

anon_init
~~~~~~~~~

Initialize PostgreSQL anonymizer extension.

.. code-block:: bash

   python manage.py anon_init [--force]

Options:

* ``--force`` - Run the initialization again even if the extension is already initialized

Performs initial setup:

* Creates the ``anon`` extension in PostgreSQL
* Initializes anonymization system
* Sets up required database objects

Run this once after installation before using any other commands.

anon_apply
~~~~~~~~~~

Apply masking rules to the database.

.. code-block:: bash

   python manage.py anon_apply [--table TABLE] [--dry-run]

Options:

* ``--table`` - Apply only the rules for this table
* ``--dry-run`` - Preview changes without applying them

Creates masking labels based on your ``MaskingRule`` configurations.

A rule on a partitioned table, or on a table that other tables inherit from, also labels every partition
and child table. A child table with its own enabled rule for the column keeps that rule's label. A partition
added later is labeled the next time the command runs.

anon_status
~~~~~~~~~~~

Show anonymizer status and configuration.

.. code-block:: bash

   python manage.py anon_status

Displays:

* Extension installation status
* Active masking rules
* Database role configurations
* Current anonymization state

anon_validate
~~~~~~~~~~~~~

Validate anonymization rules and database setup.

.. code-block:: bash

   python manage.py anon_validate [--table TABLE] [--fix] [--strict]

Options:

* ``--table`` - Validate only the rules for this table
* ``--fix`` - Disable rules whose table or column doesn't exist
* ``--strict`` - Also fail on warnings, such as having no rules to validate

Checks:

* PostgreSQL Anonymizer extension is installed, in a release the package supports
* Each rule's table and column exist
* Each rule's function syntax is valid (when ``VALIDATE_FUNCTIONS`` is enabled)
* As a warning, without ``--table``: no view or materialized view can show a masked column unmasked. The
  extension does not mask a table through a view, so masked users read real values there until the view's own
  columns have rules
* No enabled rule uses a mask that needs the data ``anon.init()`` loads while it has not run. Without that
  data, masks such as ``anon.fake_email()``, ``anon.pseudo_email()`` and ``anon.lorem_ipsum()`` return NULL,
  and masks such as ``anon.seeded_email()`` fail
* Each applied rule's column still carries the rule's mask, in the rule's table and in its partitions and
  child tables. A migration that drops and recreates a column removes its mask, and a partition created
  since the rule was applied has none

The view check sees the masks that are applied, so run ``anon_apply`` first. It cannot tell what a computed
column such as ``count(*)`` holds. When every column that shows masked data has a rule and the warning stays,
label the view's other columns:

.. code-block:: sql

   SECURITY LABEL FOR anon ON COLUMN my_view.total IS 'NOT MASKED';

Put the statement in the migration that creates the view, because recreating a view drops its labels.

anon_dump
~~~~~~~~~

Create anonymized database dump.

.. code-block:: bash

   python manage.py anon_dump <output_file> [--tables TABLE ...] [--exclude-tables TABLE ...] [--masked-role ROLE] [--format=plain]

Options:

* ``output_file`` - Path to dump file (required)
* ``--tables`` - Dump only these tables
* ``--exclude-tables`` - Leave these tables out of the dump
* ``--masked-role`` - Role to dump as (default: the ``DEFAULT_MASKED_ROLE`` setting)
* ``--format`` - Dump format: only ``plain`` is supported for anonymized dumps (default: ``plain``)

Creates a PostgreSQL dump with anonymized data using ``pg_dump`` with anonymizer.

The dump keeps the ``django_session``, ``django_admin_log`` and ``MaskingLog`` tables but leaves out their rows: session keys are live logins on the source database, admin log entries name the real objects they changed, and the masking log holds staff usernames and server paths.

Rows of a partitioned table are written to load through the parent table, because a masked partition key may no longer fit the partition the row came from. A dump of a single partition therefore needs the parent table when it is restored.

anon_drop
~~~~~~~~~

Remove anonymization from database.

.. code-block:: bash

   python manage.py anon_drop [--table TABLE [--column COLUMN]] [--remove-data] [--remove-extension] [--dry-run] [--confirm]

Options:

* ``--table``, ``--column`` - Remove anonymization only for this table, or this column of it. This includes the
  labels that the table's rules put on its partitions and child tables
* ``--remove-data`` - Also delete masking rules, empty presets and masked roles from Django
* ``--remove-extension`` - Also drop the ``anon`` extension. When views or other objects of yours depend on
  the extension, the command fails, names them and changes nothing; drop those first
* ``--dry-run`` - Show what would be removed without removing it
* ``--confirm`` - Required for a database-wide run, ``--remove-data`` or ``--remove-extension``

**Warning:** This removes all masking labels and anonymization configuration.

anon_load_yaml
~~~~~~~~~~~~~~

Load anonymization rules from YAML presets.

.. code-block:: bash

   python manage.py anon_load_yaml <preset> [--preset-name=NAME] [--preset-type=TYPE] [--overwrite] [--disable-existing] [--dry-run]

Options:

* ``preset`` - Preset name or path to YAML file
* ``--preset-name`` - Name for the created preset
* ``--preset-type`` - Type of preset (default: ``custom``)
* ``--overwrite`` - Replace existing rules
* ``--disable-existing`` - Disable existing rules for same tables
* ``--dry-run`` - Preview what would be loaded

Built-in presets: ``django_auth``, ``ecommerce``, ``healthcare``, ``finance``, ``social_media``, ``education``

anon_fix_permissions
~~~~~~~~~~~~~~~~~~~~

Fix permissions for existing anonymized roles.

.. code-block:: bash

   python manage.py anon_fix_permissions --role <name>
   python manage.py anon_fix_permissions --all

Options:

* ``--role`` - Role to set up
* ``--all`` - Every role recorded in ``MaskedRole``

Repairs database role permissions if they become misconfigured. Run it as a database superuser; it exits
with an error if any role can't be set up.

See Also
--------

- :doc:`../getting-started/index` - Getting started
- :doc:`../guides/usage-patterns` - Usage patterns
- :doc:`settings` - Configuration reference
