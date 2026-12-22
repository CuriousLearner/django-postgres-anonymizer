Changelog
=========

All notable changes to this project will be documented in this file.

The format is based on `Keep a Changelog <https://keepachangelog.com/en/1.0.0/>`_,
and this project adheres to `Semantic Versioning <https://semver.org/spec/v2.0.0.html>`_.

Unreleased
----------

**Upgrade notes**

* Upgrade the PostgreSQL Anonymizer extension to 3.3.1 or newer before this release. After upgrading it on
  the database server, run ``DROP EXTENSION anon`` and ``python manage.py anon_init`` in each database as a
  superuser: the extension has no ``ALTER EXTENSION ... UPDATE`` path, and the masking rules and masked
  roles survive the drop. Masked requests, ``anonymized_data()`` blocks and ``anon_dump`` fail on an older
  extension
* If you stay on a 3.3 release of the extension, run the same two commands in each database where
  ``anon_drop --confirm`` ran. It also removed the extension's own labels. Without them masked users can read
  real values in ``pg_stats`` and the secret ``anon.salt`` in ``pg_db_role_setting``
* Run ``python manage.py migrate``, and again with ``--database`` for each other database that has this
  package's tables. Migration ``0005`` drops ``MaskingPreset.preset_type``, and ``0006`` adds an operation type
  to ``MaskingLog``
* Remove ``--force`` from ``anon_init`` and ``--preset-type`` from ``anon_load_yaml`` in your scripts
* Change scripts that look for an emoji in the output of a command. The commands print none now, so a check for the red
  cross of ``anon_status`` stays silent when dynamic masking is off. ``anon_validate`` exits with an error then
* Make ``MaskedGroupsMixin`` the first base class of the Django REST framework views that users in
  ``MASKED_GROUPS`` call with a token, a JWT or basic authentication. ``AnonRoleMiddleware`` now raises an
  error instead of sending them the view's response, which held real data. A view that hands out or deletes
  their tokens needs a URL named ``login`` or ``logout`` instead
* List ``AnonRoleMiddleware`` after every middleware that sets ``request.user``, such as ``RemoteUserMiddleware``. If a
  middleware listed after it sets a user in ``MASKED_GROUPS``, the request fails now. Under ASGI with Django 5.2 or 6.0,
  use a subclass of ``RemoteUserMiddleware`` that has ``header = "HTTP_REMOTE_USER"``. Otherwise it finds no user in
  this order
* ``AnonymizedDataMixin`` masks the whole view now, including ``setup()``, ``dispatch()`` with its decorators, and the
  mixins listed before it. Check what these do in your views:

  * They can no longer write to the database. Move a write, for example to an access log, into a middleware that
    comes before ``AnonRoleMiddleware``. With a database cache, put ``cache_page`` around ``as_view()`` in the URLconf
  * They can no longer read another database
  * Their lookups see masked values. A check for a blocked email address no longer finds it when the column is masked

* List ``AnonymizedDataMixin`` before the view class or viewset. ``class ReportView(ListView, AnonymizedDataMixin)``
  never masked anything, and raises ``TypeError`` now
* ``MaskingLog`` entries no longer have a ``dry_run`` key in their details, so a query that filters or excludes
  by ``details__dry_run`` misses every new entry. To leave out the dry runs that earlier releases recorded,
  use ``exclude(details__contains={"dry_run": True})``
* ``anon_validate --strict`` fails when a view can show a masked column unmasked, when a column is masked in only some
  of the schemas that have the table, when an enabled rule is not applied, and when a name in ``MASKED_GROUPS``
  belongs to no group. The warnings say what to do. In a deployment, run it after ``anon_apply``, and with a schema for
  each tenant after ``anon_apply`` has run for all of them
* These commands exit with an error where they only printed a message, so a script that went on after such a run stops:

  * ``anon_drop`` when it cannot remove a mask, and with ``--table`` when neither a table nor a rule has the name
  * ``anon_apply --table`` when no enabled rule has the table name. In a migration, leave out ``--table``, because a new
    database has no rules yet
  * ``anon_validate --table`` when no rule has the table name
  * ``anon_fix_permissions --all`` when Django has no record of a masked role, for example in a new database, or
    because you created the role in SQL. Use ``--role`` for such a role
  * ``anon_dump -``, which never wrote the dump to standard output. Name a file
  * ``anon_init`` when the database does not load the ``anon`` library. That can be the database of your test run, if
    ``session_preload_libraries`` is set for your own database only
  * ``anon_status`` when it cannot read the database

* ``anon_validate`` switches to the ``DEFAULT_MASKED_ROLE`` to read each table that has an enabled rule, and
  fails when it cannot. Run it as the database user your application connects with, so that it finds what your
  masked users would run into
* Rules loaded from a preset by an earlier release keep their functions. Replace these two in ``manage.py shell``,
  and then run ``python manage.py anon_apply``:

  * ``anon.lorem_ipsum()``, by far the slowest:
    ``MaskingRule.objects.filter(function_expr="anon.lorem_ipsum()").update(function_expr="anon.dummy_words('[4,9)')")``
  * ``anon.dummy_username()``, when its rule is on. It repeats names, so a dump with a unique column fails to restore:
    ``MaskingRule.objects.filter(function_expr="anon.dummy_username()").update(function_expr="anon.random_string(20)")``

  Do not load the preset again with ``--overwrite`` for this. It also disables the rules that are off in the preset,
  such as the one for ``auth_user.username``, and that unmasks their columns
* Run ``python manage.py check`` after upgrading. The new system checks stop ``migrate``, ``runserver``, ``test``
  and the ``anon_*`` commands for settings that passed before: an unknown key in ``POSTGRES_ANON`` such as a leftover
  ``ANONYMIZED_DATA_ROLE``, a value of the wrong type such as ``None`` or ``1``, and ``ENABLED`` with an empty
  ``MASKED_GROUPS`` or without ``AnonRoleMiddleware``. A project that masks with ``anonymized_data()``,
  ``@use_anonymized_data``, ``AnonymizedDataMixin`` or ``anon_dump`` alone turns ``ENABLED`` off
* Look for functions with ``@use_anonymized_data`` that return a queryset, such as a decorated ``get_queryset()``.
  They raise an ``AnonymizationError`` now, also for ``.none()``, for a queryset that has already run, and when the
  caller is masked too. Mask the view that uses the queryset instead, or return ``list(queryset.values())``
* Run ``python manage.py anon_apply`` after upgrading. Rules applied by an earlier release labeled only their
  own table, so partitions and child tables stay unmasked until the rules are applied again
* Deleting a rule unmasks its column now, so a script that deletes the rules and loads them again shows masked users
  the real values until it has run ``anon_apply``. Load them with ``anon_load_yaml --overwrite`` instead, which keeps
  the masks, and then run ``anon_apply``
* ``anon_dump`` needs ``psql`` as well as ``pg_dump``. Run it with the ``HOST`` and ``PORT`` of the database
  server, never through a connection pooler. It stops with an error behind PgBouncer, but it cannot recognize
  every pooler
* Change scripts that pass a quoted name such as ``'"Secrets"'`` or a pattern such as ``'[a-s]*'`` to
  ``anon_dump --tables`` or ``--exclude-tables``. Names have no quotes now, and only ``*`` and ``?`` are wildcards.
  The command stops at the others, because no table matches them
* Check or delete the dumps that an earlier release made. They can hold real data when

  * a rule is on a table that has partitions or child tables, because only the parent was masked
  * Django connected through a pooler in transaction mode
  * dynamic masking is on only in Django's ``OPTIONS``
  * the command ran in an open transaction, for example with ``AUTOCOMMIT: False``
  * the masked role can read large objects
  * ``--exclude-tables`` was given more than once, because only the last one counted
  * ``--exclude-tables`` named a table that has partitions, child tables or capital letters in its name, or had a
    name that matched no table, for example a misspelt one
  * ``--tables`` got a pattern that also matches PostgreSQL's own tables, such as ``p*``
  * an earlier ``anon_dump`` had failed on a row, because ``MaskingLog`` kept the real value from the error and its rows
    are in the later dumps

* Those dumps also hold live logins when the project uses ``rest_framework.authtoken``, ``allauth.usersessions``,
  django-oauth-toolkit or the token blacklist of simplejwt, or has a ``django_session`` table outside the default
  ``search_path``, for example in a schema for each tenant. Revoke them if somebody else had the dump. Tokens of
  Django REST framework never expire: ``Token.objects.all().delete()`` revokes them, and clients log in again
* Those dumps hold the masking rules too. If a rule contains a salt, change it, run ``anon_apply``, and treat that
  column as not masked in the old dumps
* Clear the errors of failed dumps in ``MaskingLog``. When a mask failed on a row, the error quotes the real value, and
  masked staff who may view the log can read it:
  ``MaskingLog.objects.filter(operation="dump", success=False).update(error_message="")``
* A database restored from a new dump has no masking rules. If you need them there, load them with
  ``anon_load_yaml`` and use another salt. With the old one, people can guess the values behind the hashes there
* ``anon_dump`` writes the rows of a partition to load through its parent table. A dump of a single partition
  therefore restores only into a database that has the parent table

**Added**

* ``MaskedGroupsMixin`` masks a Django REST framework view for users in ``MASKED_GROUPS``. The framework
  authenticates inside the view, after ``AnonRoleMiddleware`` has chosen the database role, so those users got
  real data. The middleware now refuses such a response when the view did not mask its data. An
  ``anonymized_data()`` block in the view, or a function with ``@use_anonymized_data`` that returns data to it, does
  not count
* System checks for the ``POSTGRES_ANON`` settings. ``manage.py check`` reports a misspelt key, a value of the
  wrong type (such as a string for ``MASKED_GROUPS``), ``ENABLED`` with an empty ``MASKED_GROUPS`` or without
  ``AnonRoleMiddleware`` in ``MIDDLEWARE``, and an invalid value in a ``POSTGRES_ANON_*`` environment variable,
  and warns about a ``POSTGRES_ANON_*`` variable that is not a setting. These passed without an error, and
  several left masking off
* ``anon_validate`` warns about enabled rules that are not applied, for example after ``anon_drop --table`` or when
  a rule is enabled again, and about names in ``MASKED_GROUPS`` that belong to no group. It passed in both cases,
  while users saw real data
* ``anon_validate`` warns about views and materialized views that can show a masked column unmasked. The
  extension does not mask a table through a view, so masked users read real values there until the view's own
  columns have rules. Rules on materialized views now pass validation
* ``anon_validate`` and ``anon_dump`` warn about a column that is masked in only some of the schemas that have the
  table. A rule without a schema masks the table that the ``search_path`` finds. In a project with a schema for each
  tenant, ``anon_apply`` therefore masks one tenant. Masked users see, and dumps contain, the real data of all others

**Changed**

* The presets use faster masking functions. ``anon.dummy_*()`` functions replace ``anon.fake_*()``, and a few
  random words from ``anon.dummy_words()`` replace ``anon.lorem_ipsum()``, which took over 100 times longer
  per row. Address columns now hold a street name only, not a full address
* PostgreSQL Anonymizer 3.3.1 or newer is required. On an earlier release, masked requests,
  ``anonymized_data()`` blocks and ``anon_dump`` raise an error, and ``anon_validate``, ``anon_status`` and
  ``anon_init`` report it. Before 3.3, a query plan cached for an unmasked user is reused for a masked user
  on the same connection, so with a PL/pgSQL function or server-side prepared statements the masked user
  reads real data. The 3.3 releases also stop real data from leaking through inherited tables and
  ``security_invoker`` views
* The commands print plain text without emojis. When their output is not in UTF-8, for example in a file on Windows,
  they stopped with a ``UnicodeEncodeError``, and ``anon_apply`` had already set the masks then
* The admin lists show whether a rule is enabled, and the operation and result of a log entry, in Django's own
  columns, so they can be sorted
* ``scripts/sync-docs.sh`` runs on Linux too, and the test suite shows deprecation warnings instead of hiding
  them. The ``production`` stage of the Dockerfile, ``make ci-install``, ``make ci-test`` and tool settings that
  nothing used are gone
* CI builds the wheel, installs it alone and runs ``migrate``, ``makemigrations --check`` and the commands
  from it, so a wheel without its commands, migrations or presets, or a model change without a migration,
  fails the build. The test suite also runs masked queries as a database user that is not a superuser, and
  covers ``anon_validate --fix``. One CI job runs on a 3.3 release of the extension. A stuck job stops after 15
  minutes instead of six hours

**Removed**

* ``MaskingPreset.preset_type`` and ``anon_load_yaml --preset-type``. Nothing used the type, and the shipped
  presets all loaded as ``custom``. A ``preset_type`` key in a YAML file is ignored
* ``anon_init --force``, which did nothing once the extension was initialized
* ``get_setting()`` and ``ENV_VAR_MAPPING`` from ``django_postgres_anon.config``. Use ``get_anon_setting()``
* ``make test-integration``. ``make test`` runs those tests
* ``make example-setup``. ``make dev`` sets up the example project

**Fixed**

* ``anon_load_yaml`` refuses a name that YAML does not read as text, such as ``2024`` or ``no``, until it has quotes.
  ``--disable-existing`` disabled the rule of such a column, and masked users then saw the real values. The command also
  refuses the same key twice in one rule. After a forgotten dash, YAML silently drops the rule before it
* ``anon_load_yaml --dry-run`` lists only the rules that the command would load. It also listed those that exist
  already, which the command skips without ``--overwrite``
* ``anon_load_yaml`` loads a preset next to a folder with the same name, and a file with an empty ``notes:`` key. Both
  failed. The reference describes the format of rule files
* ``anon_apply``, ``anon_drop`` and ``anon_validate`` fail when the name in ``--table`` is misspelt, and
  ``anon_fix_permissions --all`` when it knows no role. They did nothing and exited with 0
* ``anon_drop`` refuses an empty ``--table`` or ``--column``, as from a variable that a script did not set. It removed
  the masks of every table or column. ``anon_validate`` refuses an empty ``--table``. It checked every rule, and with
  ``--fix`` it could disable some
* ``anon_drop`` keeps ``NOT MASKED`` labels unless it also drops the extension. No rule could put them back, so
  ``anon_validate --strict`` failed after ``anon_drop`` and ``anon_apply``
* Labels that are written in lower case count, as they do for the extension: ``anon_status`` counts such masks, a role
  with the label ``masked`` is accepted as a masked role, and ``not masked`` does not count as a mask
* ``anon_validate`` goes on after a rule whose table name has another database in it. It stopped with
  ``cross-database references are not implemented`` and named no other problem
* ``anon_fix_permissions --role`` says when it creates the role. A misspelt name printed "Fixed permissions", and the
  new role can read every table through the masks
* ``anon_load_yaml`` lists the presets when it does not find the one you name
* ``anon_init`` fails on a server that does not load the ``anon`` library, also in a new database. The first run there
  said that it was successful, but masking stayed off, and masked requests failed
* The log warns when the package creates a masked role, for example because the name in ``--masked-role`` is misspelt.
  The new role can read every table through the masks, and ``anon_dump`` said nothing
* ``anon_dump -`` fails. It reported a success, but the dump was lost
* ``anon_dump`` looks for ``pg_dump`` before it applies the masks. It applied them first, and then failed
* ``anon_apply`` and ``anon_dump`` show the real error when they cannot connect to the database, for example because
  of a wrong password. They said that the extension is not installed
* ``anon_status`` shows whether dynamic masking is on. When the server does not load the ``anon`` library, it stopped
  with ``unrecognized configuration parameter``
* The ``django_auth`` and ``social_media`` presets mask the column ``username`` with ``anon.random_string(20)``. The
  column is unique, and ``anon.dummy_username()`` repeats its values, so with the rule on, a dump with 1,000 users
  could rarely be restored. The reference says how to restore a dump and how to dump tables with row-level security
* ``make dev`` sets up the example project in the virtual environment that it creates. It used the Python outside it,
  where ``pip install`` fails with Homebrew and Debian. The README and the contributing guides create the example
  project's database first, and the Docker targets call ``docker compose`` instead of the retired ``docker-compose``
* ``AnonRoleMiddleware`` refuses the response when a middleware listed after it sets a user in ``MASKED_GROUPS``, as
  ``RemoteUserMiddleware`` does. The first request of each session showed real data
* The usage guide says where masked users can still see real values and how to prevent it, for example on error pages,
  in the log of Django's admin, in uploaded files, in WebSocket consumers and through ``SECURITY DEFINER`` functions. It
  warns that saving an object that was read in a masked block overwrites the real row, and that ``anon.noise()`` does
  not hide a value from masked users, who can average many reads. The notes of the preset rules with ``anon.noise()``,
  all disabled, say so too. The production guide covers projects with a schema for each tenant
* The README and the docs link to the extension's own list of managed platforms. They said that no such platform offers
  it. The guides say now that masked users cannot log out through a link with django-allauth and dj-rest-auth, that
  turning ``ENABLED`` off shows them the real data, and that ``anon_validate`` names the rules that are not applied
* The docs and the system check say to list ``AnonRoleMiddleware`` directly after the last middleware that sets
  ``request.user``. What an earlier middleware reads is real. The export and the tiered access examples no longer lead to real data
* ``AnonymizedDataMixin`` masks everything that a view reads. What ``setup()``, the view's own ``dispatch()`` or a
  mixin listed before it read was real data
* A masked request or ``anonymized_data()`` block fails when it loses the masked role on the way. A raw ``COMMIT``
  or ``ROLLBACK`` ends the role, also when a library such as SQLAlchemy sends it on Django's connection, and what
  the block read after that was real data
* Two generators that each have an ``anonymized_data()`` block with the same role can be read in turns. When the
  one that started first also ended first, the other one went on with real data
* An ``anonymized_data()`` block inside another one, or inside a transaction, no longer ends in an error after a
  failed query that the code in it has handled
* The queries that end a masked request no longer hang when the view fails in the middle of an ``iterator()``, such as the
  one behind a select box. With psycopg 3, the error left a cursor open. When Python's garbage collector closed it during
  one of these queries, both waited forever. The same is fixed for users who sign in with a token. The cause is Django's
  ticket 37000. It can still happen elsewhere, above all with ``CONN_MAX_AGE``. The usage guide names the setting that
  prevents it
* ``anon_dump`` no longer writes real data when Django connects through a pooler in transaction mode, such as
  PgBouncer. ``pg_dump`` could switch to the masked role on one server connection and read the tables on
  another, and the role stayed on a connection that other clients then used. The role is now also one of the
  connection's startup options, and the command stops unless a new connection has it and sees the masks
* ``anon_dump`` passes the ``options`` from the database's ``OPTIONS`` to ``pg_dump``. When dynamic masking was
  switched on only there, the dump held real data
* ``anon_dump`` leaves out the rows of ``django_session`` and ``django_admin_log`` in every schema, and those of
  their partitions and child tables. It dumped the rows of a table outside the default ``search_path``
* ``anon_dump`` leaves out the tokens of Django REST framework, simplejwt and django-oauth-toolkit, and the session
  keys that django-allauth stores. They are live logins on the source database
* ``anon_dump`` stops in a transaction that has not committed its masks. ``pg_dump`` does not see such masks and
  wrote real data
* ``anon_dump --exclude-tables`` leaves out every table that it names. A table with capital letters in its name,
  the partitions and child tables of a table, and a table whose name was misspelt stayed in the dump without an
  error. When the option was given twice, only the last one counted. ``--tables`` had the same limits, and a
  pattern such as ``p*`` also dumped the password hashes in ``pg_authid``. The command now stops when a name
  matches no table
* ``anon_dump`` leaves out large objects, which the extension cannot mask. The dump failed on them with
  ``permission denied for large object``, or held their real contents if the masked role can read them, as it
  always can from PostgreSQL 19 on
* ``anon_dump`` no longer prints and logs the real value that a mask fails on. PostgreSQL quotes it in its error, for
  example when ``anon.noise({col}::bigint, 0.2)`` reads the phone number ``555-0100``. The command names the table
* ``anon_dump`` shows the error of ``pg_dump`` for a database that is not in UTF-8. It could stop with a
  ``UnicodeDecodeError`` instead
* ``MaskingLog`` records when a masked role gets its read access to every table, every run of ``anon_init``,
  which switches dynamic masking on, and a dump that stops because of the extension, the masked role or the rules. The
  entry of a failed ``anon_dump`` or ``anon_drop`` has the options of that run. ``MaskingLog`` no longer records
  ``anon_drop --dry-run``, which looked like a real removal, or a failed ``anon_load_yaml --dry-run``
* ``anon_validate`` reads one row of each table that has an enabled rule as the masked role, and fails when it
  cannot. It used to pass while dynamic masking was off, and for a rule whose function does not exist or does
  not fit its column. The extension accepts such a rule, and then every masked read of the table fails
* ``anon_validate`` only warns about a disabled rule whose table or column is gone, whose function is invalid or
  whose mask is lost. It failed, so a rule that ``anon_validate --fix`` had disabled made every later run fail
* ``anon_drop`` fails when it cannot remove a mask. It printed the error and exited with 0. It also removes the
  masks that are left after ``DROP EXTENSION anon``, and the dry run of ``--remove-data`` lists every preset that
  the real run deletes, not only those that are empty already
* ``anon_drop`` keeps the labels that the 3.3 releases of the extension put on ``pg_stats`` and similar views.
  It removed them, and masked users could then read the real values that PostgreSQL samples from each column.
  Run as a database user that is not a superuser, it failed on them. ``anon_status`` no longer counts them
* ``anon_load_yaml`` keeps the ``description`` of a YAML file that has no ``name``
* In masked requests and views, ``request.auser()`` returns the user of ``request.user``, which is loaded before
  the masking starts. It loaded the user again, for example for ``@login_required`` on an async view. While
  ``auth_user.password`` is masked, which the ``django_auth`` preset does, the request then failed or the user
  was logged out
* ``@use_anonymized_data`` below ``@api_view``, or on a REST framework handler, says where to put it instead of
  failing with ``.accepted_renderer not set on Response``
* Users in ``MASKED_GROUPS`` who have a session can sign in as another user, can log out through django-allauth and its
  API, dj-rest-auth, django-rest-knox and mozilla-django-oidc, and stay logged in when mozilla-django-oidc renews their
  login. The middleware masked those requests, so writing the session or token failed
* The example project's README and the docs say to put your own masking functions in a schema of your own that
  is labeled ``TRUSTED``. The README created one in the ``anon`` schema, which blocks ``DROP EXTENSION anon`` and
  so upgrading the extension. Its production settings now turn ``ENABLED`` on
* The example project's validator page no longer suggests ``anon.hash()``, which fails on number columns and
  can be guessed for phone and social security numbers when no salt is set. The suggestion helper, the
  ``api/apply-rule/``, ``api/status/`` and ``test-masking/`` pages and the invented preview are removed
* ``anon_status`` counts and names the roles that are labeled ``MASKED`` on the database server. It counted
  ``MaskedRole`` records, so a role set up in SQL as the production guide describes showed as
  "Masked roles: 0"
* The demo pages of the example project no longer show the text of a database error, which quotes the real value when a
  mask fails on a row. Django's debug page still does, and ``DEBUG`` is on there by default. ``SECURITY.md`` explains
  the case
* The example project takes its masking settings from the ``POSTGRES_ANON_*`` environment variables, as every project
  does. Its own ``ANON_*`` variables are ignored now, so rename them if you set any. ``ANON_ENABLED=on`` turned masking
  off, and a space in ``ANON_MASKED_GROUPS`` left the groups after it unmasked, both without an error. ``settings.py``
  no longer loads a ``.env`` file, which only worked with python-dotenv, and ``.env.example`` is removed
* The example project asks for a login on its customer, order and decorated user pages, lets only superusers
  create rules from the demo page, and no longer loads a preset from a path sent in the request. Its logout
  link works again, and the code to copy from the context manager demo evaluates its querysets inside the
  masked block
* The Makefile targets run in the active environment. They sourced a ``venv`` directory that ``make install``
  never created, so ``make install && make test`` failed. ``make dev-install`` installs into the virtual
  environment it creates, ``make docker-clean`` no longer prunes every unused Docker resource on the machine,
  and ``make docker-example`` starts: its compose service named a settings module and a database variable
  that the example project does not have. ``make example-demo-data`` is removed: it called the demo data view
  without a user and failed, as did the same snippet in the example project's README
* The README and ``SECURITY.md`` no longer claim zero performance overhead, complete audit logging,
  whitelist-based function validation, encryption, immutable logs or GDPR, HIPAA and SOX compliance, and
  their examples no longer query log operations and a ``duration`` field that do not exist. The usage guide
  says which masked queries slow down with table size and that a view over a masked table needs rules of
  its own
* ``SECURITY.md`` says that masked users who can send SQL of their own can leave the masked role, and which
  database user to give them instead. The production guide shows grants for the masked role that open less than
  ``pg_read_all_data``, which includes the password hashes of all database users
* The audit report example in the production guide counts operations per type. It ordered by timestamp
  first, which put every log entry in its own group
* The error for a role that is not set up for masking suggests a ``GRANT`` that the server accepts.
  PostgreSQL 14 and 15 reject ``WITH INHERIT FALSE``. There the error and the production guide say that the
  plain grant also gives the application user the role's read access to every table unless that user is
  ``NOINHERIT``
* A masking function with ``--`` inside a single-quoted string argument, such as
  ``anon.partial({col}, 2, '--', 2)``, is accepted. Validation rejected it as a comment
* The admin exports a preset only for staff who may view rules. The file shows the function of each rule, which can
  contain a salt. The error of a rule that cannot be applied no longer quotes the function, because ``MaskingLog`` keeps
  it and has readers of its own
* The preset export in the admin escapes the preset name in the download's file name. A quote or a
  non-ASCII letter in the name produced a malformed ``Content-Disposition`` header
* The admin shows in local time when a rule was applied, and staff can no longer tick that a masked role is applied. The
  package sets this when it has set the role up
* ``anon_drop --remove-extension`` no longer drops the extension with ``CASCADE``, which silently dropped
  views and materialized views built on ``anon`` functions. It now fails, names the objects that depend on
  the extension and changes nothing: the command runs in one transaction, so the labels and rules it
  removed before the drop come back
* ``@use_anonymized_data`` refuses a function that returns a queryset. The query ran after the masked block, with
  real data
* Masked blocks refuse ``callproc()``, ``copy()`` and ``stream()`` on other databases, as they refuse other
  queries there. These read real data, for example in an export from a read replica
* Django can connect to another database inside a masked block. With ``ATOMIC_REQUESTS`` on a second PostgreSQL
  database and ``django.contrib.postgres`` installed, masked requests failed. After a query that the block refused,
  later requests could use a connection that Django had not finished setting up
* Deleting a rule removes its mask, as disabling it does. The column stayed masked with no rule left to
  show why. When another applied rule covers the column, such as a rule on the parent of a partition, the
  column takes that rule's mask instead of losing its mask
* Disabling or deleting a rule keeps a mask with another function. Disabling removed a mask that was set in SQL, even if
  the rule was never applied, and masked users then saw the real values. The old mask of a rule whose function was
  edited and not applied again stays too. The admin and the log say when a mask stays, and which command removes it
* A save with ``update_fields`` clears ``applied_at`` when it changes the function, the table or the column of a rule.
  A health check that looks for rules without ``applied_at`` missed such a change
* ``MaskingLog`` records every mask that is removed by disabling or deleting a rule, with the staff user when
  that happens in the admin. The admin's disable action removed masks without leaving any record
* The admin shows an error when the database refuses to remove the mask of a rule that is disabled or deleted,
  for example because the application's database user does not own the table. The disable action said that the
  mask was removed, and the other pages said nothing
* The mask of an enabled rule stays when an older copy of the rule saves other fields with ``update_fields``, or
  when a copy of it is saved in another database. These removed the mask, and masked users read real data
* The commands and the admin read rules from the database they are written to, also when a router sends reads to a
  replica. A replica can be behind, so ``anon_apply`` and ``anon_dump`` could miss a rule that was just saved
* Saving a rule that was read earlier does not overwrite when it was last applied. A rule that was disabled and
  enabled again showed as applied, although its mask was gone
* A rule that ``loaddata`` copies from another database or restores from a backup counts as not applied until
  ``anon_apply`` has run. It kept its ``applied_at``, so a health check that looks for rules without one passed while
  masked users read real data
* ``anon_dump`` leaves out the rows of this package's tables. ``MaskingLog`` holds staff usernames and server
  paths, and a rule can contain a salt, as in ``anon.digest({col}, 'salt', 'sha256')``. Whoever has the salt can
  find the value behind a hash by hashing guesses
* ``anon_load_yaml`` stores the name of the file it loaded in the preset's description, not its path
* ``anon_validate`` fails, ``anon_dump`` refuses to run, and ``anon_apply`` and the admin's apply action warn
  when a rule uses a mask that needs the data ``anon.init()`` loads, in a database where it has not run.
  Masks such as ``anon.fake_email()``, ``anon.pseudo_email()`` and ``anon.lorem_ipsum()`` return NULL until
  it has, and masks such as ``anon.seeded_email()`` fail, while every command reported success and the dump
  could not be restored into ``NOT NULL`` columns
* A rule whose column is no longer masked is not reported as applied. ``anon_validate`` fails for it, the
  admin shows it as not masked, and ``anon_drop`` clears the applied status of the rules it unmasks. That includes the
  rule of a parent table, which covers a partition again when ``--remove-data`` deletes the partition's own rule. After
  ``anon_drop --table``, or a migration that recreated the column, the admin showed the rule as applied
  and ``anon_validate`` passed while masked users read real values. A partition or child table without the
  rule's label, such as one created after the rule was applied, counts as not masked
* A rule on a partitioned table, or on a table that other tables inherit from, masks every partition and
  child table. Only the parent was labeled, so ``anon_dump`` and queries on a partition returned real data.
  Disabling the rule and ``anon_drop --table`` remove those labels again, and the dry runs of ``anon_apply``
  and ``anon_drop`` list them. A child table with its own enabled rule keeps that rule's mask
* ``anon_dump`` writes the rows of a partitioned table to load through the parent table. With a rule on the
  partition key, a masked row no longer fits the partition it was dumped from, and restoring it failed
* ``anon_status`` lists each table once. A table with several enabled rules was listed once per rule
* ``anon_drop`` no longer ends its summary with "Nothing to remove" after a dry run that listed the labels
  it would remove, or after removing the extension
* ``anon_validate`` records the error, warning and fix counts in ``MaskingLog`` when validation fails, and
  its error no longer repeats "Validation failed". A failed run was logged without those counts
* The quick starts in the README, the docs index and the Django auth example add ``AnonRoleMiddleware`` to
  ``MIDDLEWARE``. Without it, users in ``MASKED_GROUPS`` see real data
* The production guide's setup for an application that doesn't connect as a superuser creates and
  initializes the ``anon`` extension. Without those statements ``anon_apply`` reported a missing
  extension, or ``anon.fake_*()`` masks returned NULL
* The settings reference says what works without ``ENABLED``, and the getting started guide no
  longer builds ``MASKED_GROUPS`` from an environment variable in a way that masks nobody when it is unset
* The usage guide lists caches, threads and background tasks among the things a masked block doesn't
  cover, and the production guide says to run ``anon_apply`` after every ``migrate``
* The error "Dynamic masking is not active" and the docs say to restart the application and any connection
  pooler after ``anon_init``. Connections that are already open keep the old setting, and masked requests on
  them fail

0.1.0b3 - 2026-12-20
--------------------

⚠️ **Beta Release** - Anonymized dumps included live session keys and password hashes, and a mistyped
environment variable, a failed ``anon_load_yaml`` or ``anon_validate --fix`` could turn masking off. Upgrade
before sharing dumps or relying on masking.

**Upgrade notes**

* Run ``python manage.py migrate``: migration ``0003`` drops ``MaskingPreset.is_active``,
  ``MaskingRule.depends_on_unique`` and ``MaskingRule.performance_heavy``
* Run ``python manage.py anon_init`` again if the ``anon`` extension existed before ``anon_init`` first ran,
  for example in a database created from the official Docker image's ``template1``. It now loads the fake
  data that ``anon.fake_*()`` masks return; until then those columns read as NULL
* Move ``ANONYMIZED_DATA_ROLE`` (``POSTGRES_ANON_ANONYMIZED_DATA_ROLE``) to ``DEFAULT_MASKED_ROLE``. The old
  setting is no longer read, and every masked entry point uses ``DEFAULT_MASKED_ROLE``
* Replace ``anon_drop --force`` with ``--confirm``
* Boolean ``POSTGRES_ANON_*`` environment variables accept only ``true``/``1``/``yes``/``on`` and
  ``false``/``0``/``no``/``off``, and ``POSTGRES_ANON_MASKED_GROUPS`` must name at least one group. Any other
  value, including an empty one, raises ``ImproperlyConfigured``
* Run ``python manage.py anon_load_yaml django_auth`` and ``python manage.py anon_apply`` again to mask
  ``auth_user.password`` with the updated preset
* A group role that 0.1.0b2 set up as a masked role keeps its ``MASKED`` label and its ``pg_read_all_data``
  grant. Remove them with ``SECURITY LABEL FOR anon ON ROLE <role> IS NULL`` and
  ``REVOKE pg_read_all_data FROM <role>``
* ``anon_fix_permissions`` now exits non-zero when a role can't be set up or neither ``--role`` nor ``--all``
  is given
* ``suggest_anonymization_functions`` is no longer importable from ``django_postgres_anon.utils``

**Fixed**

* ``anon_dump`` leaves out the rows of ``django_session`` and ``django_admin_log``: session keys are live
  logins on the source database, and admin log entries name real objects. The ``django_auth`` preset masks
  ``auth_user.password``, and ``@use_anonymized_data`` and ``AnonymizedDataMixin`` load ``request.user``
  before switching roles, so Django's session check still passes
* ``create_masked_role()`` refuses an existing role unless it is already labeled ``MASKED``. A group role set
  up as a masked role passed ``pg_read_all_data`` to its members, who read every table unmasked
* ``anon_load_yaml`` loads in one transaction. With ``--disable-existing``, a load that failed part way left
  the existing rules disabled and their columns unmasked, along with part of the file's rules
* ``anon_validate`` looks up columns the same way it looks up tables. With a tenant schema ahead of
  ``public`` in the ``search_path``, ``--fix`` disabled valid rules and removed their masking, and database
  errors were reported as missing tables or columns
* Unrecognised boolean ``POSTGRES_ANON_*`` environment values and an empty ``POSTGRES_ANON_MASKED_GROUPS``
  raise ``ImproperlyConfigured``. A typo or an empty value from an unset variable turned masking off
* Masked users can log out. Logging out deletes the session row, which the masked role can't do, so the
  middleware leaves URLs named ``logout`` unmasked
* ``anon_init`` runs ``anon.init()`` when the extension exists but isn't initialized, as in databases created
  from the official Docker image's ``template1``. Columns masked with ``anon.fake_*()`` read as NULL there
* Editing an applied rule's table, column or function clears its applied status, since the database keeps
  the old label until the rule is applied again
* The "not set up for masking" error gives the ``anon_fix_permissions`` command and the ``GRANT`` an
  application that doesn't connect as a superuser needs to switch to the role
* ``anon_dump`` connects with Django's database settings: ``OPTIONS`` such as ``sslmode``, client
  certificates, ``service`` and ``passfile`` reach ``pg_dump``, and an empty ``HOST`` uses the Unix socket
* Masking rules may contain SQL keywords, ``;`` and block comments, for example
  ``anon.random_in(ARRAY['CREATED', 'UPDATED'])``. The extension validates each label itself
* ``anon_load_yaml --dry-run --disable-existing`` reports the rules the real run disables, and
  ``anon_drop --table <table> --remove-data`` no longer deletes masked roles and presets unrelated to the
  table
* The example project's apply-rule endpoint applies the rule instead of only marking it applied, and
  refuses disabled rules
* The settings reference names ``AnonRoleMiddleware`` and lists it after ``AuthenticationMiddleware``, the
  README and docs index links point at pages that exist, and the ``anon_dump`` reference shows ``plain``
  as the only format
* The command reference lists every option the commands accept. It left out ``anon_init --force``,
  ``anon_apply --table``, ``anon_load_yaml --preset-name``, ``--preset-type`` and ``--disable-existing``,
  ``anon_validate --table``, ``--fix`` and ``--strict``, and ``anon_dump --tables``, ``--exclude-tables`` and
  ``--masked-role``, and listed an ``anon_drop --keep-extension`` option that doesn't exist

**Changed**

* ``anonymized_data()``, ``@use_anonymized_data`` and ``AnonymizedDataMixin`` use ``DEFAULT_MASKED_ROLE``,
  the setting the middleware and ``anon_dump`` already used
* The docs no longer present the function validator as SQL injection protection: the extension validates
  each label, and editing rules is a privileged action

**Removed**

* The ``ANONYMIZED_DATA_ROLE`` setting and ``POSTGRES_ANON_ANONYMIZED_DATA_ROLE``
* ``anon_drop --force``, which did the same as ``--confirm``
* The "Activate preset" and "Check rules ready for database application" admin actions, and the
  ``MaskingPreset.is_active``, ``MaskingRule.depends_on_unique`` and ``MaskingRule.performance_heavy``
  fields, which nothing read
* ``suggest_anonymization_functions`` and its helpers from ``django_postgres_anon.utils``. The example
  project keeps them

0.1.0b2 - 2026-12-18
--------------------

⚠️ **Beta Release** - Dynamic masking did not mask data in 0.1.0b1 and the published wheel was missing
the ``anon_*`` commands and migrations. Upgrade before relying on either.

**Upgrade notes**

* Load the ``anon`` library through ``shared_preload_libraries`` or ``session_preload_libraries``, then
  run ``python manage.py migrate`` and ``python manage.py anon_init`` as a database superuser
* Run ``ALTER ROLE masked_reader NOLOGIN`` for masked roles created by 0.1.0b1. Roles that can log in are
  no longer set up automatically
* Masked access now raises ``AnonymizationError`` (a 500 from the middleware) when masking can't be
  guaranteed, instead of returning real data
* ``psycopg2-binary`` is no longer a dependency: install the PostgreSQL driver your project uses
  (psycopg 3 is recommended)
* If the application connects as a regular user, see the production guide for the one-time setup a
  superuser runs

**Fixed**

* Built wheels include the ``management`` and ``migrations`` packages. The 0.1.0b1 wheel shipped without
  them, so the ``anon_*`` commands and the app's tables were missing after ``pip install``
* Masked access masks data with PostgreSQL Anonymizer 2.0+. The middleware, ``anonymized_data()``,
  ``@use_anonymized_data`` and ``AnonymizedDataMixin`` returned real data the first time a role was used
  (the role was created but never switched to) and failed with permission errors afterwards. Masked
  roles are now labeled ``MASKED`` and granted ``pg_read_all_data``, and ``anon_init`` turns on
  ``anon.transparent_dynamic_masking`` for the database
* Masked access raises ``AnonymizationError`` whenever masking can't be guaranteed: masking inactive, a
  role that isn't set up, a query on another database alias, async views, generators and async
  streaming responses. The middleware no longer runs a view twice after a database error, and raises
  ``ImproperlyConfigured`` when it runs before ``AuthenticationMiddleware``
* Masked blocks run in a transaction and switch roles with ``SET LOCAL ROLE``, so the role never outlives
  the block, including behind transaction-mode connection poolers and with psycopg server-side binding.
  Nested blocks restore the previous role, so the outer block stays masked
* Template responses and streaming bodies from masked views are produced as the masked role. With
  ``AnonymizedDataMixin`` on a ``ListView``, Django rendered the template after ``dispatch()`` returned,
  so the page showed real data; a ``StreamingHttpResponse`` streamed real data the same way
* The masking check reads ``pg_settings``, so a server that doesn't load the ``anon`` library is reported
  instead of passing with an inactive setting, and ``anon_init`` refuses to run there
* ``create_masked_role()`` refuses roles that can log in, superusers and the connected user, and
  serializes concurrent creation of the same role
* Rule SQL quotes identifiers and escapes the masking expression. Expressions with string arguments such
  as ``anon.random_date_between('1985-01-01', '2010-12-31')`` failed to apply, and quotes in rule fields
  could inject SQL
* Presets used 26 functions the extension does not provide (for example ``anon.fake_phone()`` and
  ``anon.fake_ssn()``), so masked queries on those columns failed. They now use existing functions
* The admin applies each rule in its own savepoint, so one failing rule no longer rolls back the others
  while they are reported as applied. Actions that change rules or the database require the change
  permission, and the rule form validates the function expression
* Disabling a rule removes its security label in every environment, including when pytest is installed
* ``anon_dump`` connects as the configured database user and reads through the masked role with
  ``pg_dump --role``; it used to fail authenticating as the masked role. It uses ``DEFAULT_MASKED_ROLE``
  from ``POSTGRES_ANON``, renders ``{col}`` in rules, and refuses to run without enabled rules instead of
  writing a dump of real data
* ``anon_apply`` exits non-zero when a rule fails
* ``anon_validate --fix`` resolves schema-qualified table names, so it no longer disables valid rules and
  removes their masking
* ``anon_status`` reports masked columns instead of counting the extension's own labels on its schemas
  and functions (about 90) as applied rules
* ``anon_drop`` removes exactly the masked columns. It used to target every column of a labeled table,
  once per label, fail when another schema had a table with the same name, and miss tables outside
  ``public``
* ``anon_load_yaml --disable-existing`` no longer disables the rules being loaded and removes the labels
  of the rules it disables, and ``--preset-name`` takes precedence over the name in the file
* ``ENABLE_LOGGING`` applies to every command, and ``VALIDATE_FUNCTIONS`` is honoured by ``anon_load_yaml``,
  ``anon_apply``, ``anon_dump`` and the admin
* ``from django_postgres_anon import *`` no longer raises ``AttributeError``
* The example project starts on a fresh clone, and the Docker development setup works with PostgreSQL 18
  images and ships a matching ``pg_dump``

**Changed**

* Require Python 3.11+ and Django 5.2+ (dropped end-of-life Python 3.8 to 3.10 and Django 3.2 to 5.1)
* Tested against Python 3.11 to 3.15, Django 5.2, 6.0 and 6.1, and PostgreSQL Anonymizer 2.0 and 3.4
* Masked roles are created without ``LOGIN``
* ``MaskingLog`` records ``validate`` and ``load_yaml`` operations, the unused ``static_mask`` and
  ``role_create`` types are gone, and presets can be typed ``education`` or ``social_media``
  (migration ``0002``)
* ``pip-audit`` replaces the deprecated ``safety check`` for dependency audits
* Upgraded pre-commit hooks, GitHub Actions and documentation dependencies

**Removed**

* ``MaskedRole.inherits_from``, which was never used and defaulted to the ``postgres`` superuser
* ``MaskingPreset.load_from_yaml()``. Use ``anon_load_yaml``, which also validates functions
* ``anon_apply --force`` and ``anon_load_yaml --validate``, which had no effect, and ``anon_drop``'s
  interactive prompt, which could not be reached
* The undocumented ``ANON_AUTO_INIT`` setting, which ran ``anon_init`` from ``AppConfig.ready()``
* ``check_dependencies()``, ``get_version()``, ``get_version_info()``, ``version_info`` and
  ``PACKAGE_CONFIG``. Package metadata already enforces the Python and Django versions
* ``utils.reset_role()``, ``utils.get_database_connection_params()``, ``utils.get_anon_extension_info()``,
  the ``inherit_from`` argument of ``create_masked_role()``, and the never-raised
  ``AnonymizationValidationError`` and ``AnonymizationDatabaseError``
* Unused black, isort, flake8 and mypy configuration (Ruff covers linting and formatting) and
  ``requirements.txt``. Install development dependencies with ``pip install -e ".[dev]"``

0.1.0b1 - 2025-10-05
--------------------

⚠️ **Beta Release** - Feature complete, ready for testing. API may still change before 1.0.

**Added**

* Multiple user groups support via ``MASKED_GROUPS`` configuration
* Environment variable configuration following 12-factor principles
* Comprehensive documentation with examples and deployment guides

**Changed**

* Improved documentation structure and clarity
* Contributing and changelog docs use RST include directives for single source of truth
* Migrated from flake8/black/isort to Ruff for faster, unified linting and formatting

**Fixed**

* ``ALLOW_CUSTOM_FUNCTIONS`` setting now properly controls validation
* ``ENABLE_LOGGING`` setting now properly controls operation logging
* ``VALIDATE_FUNCTIONS`` setting now properly controls function validation in management commands
* API reference now documents only public-facing functions (``get_anon_setting``, ``validate_anon_extension``)

**Removed**

* ``database_role()`` context manager - unsafe arbitrary role switching
* ``@database_role_required()`` decorator - potential security risk
* Direct role manipulation utilities - use ``anonymized_data()`` instead
* ``AUTO_APPLY_RULES`` setting - feature was never implemented, removed to avoid confusion

0.1.0-alpha.1 - 2025-09-20
--------------------------

⚠️ **Alpha Release** - Initial preview release.

**Core Features**

* Django models: ``MaskingRule``, ``MaskingPreset``, ``MaskedRole``, ``MaskingLog``
* Management commands: ``anon_init``, ``anon_apply``, ``anon_status``, ``anon_dump``, ``anon_validate``, ``anon_load_yaml``, ``anon_drop``, ``anon_fix_permissions``
* Middleware (``AnonRoleMiddleware``) for automatic role switching based on user groups
* Context managers (``anonymized_data``) for manual control
* Decorators (``@use_anonymized_data``) for view-level anonymization
* Class-based view mixins (``AnonymizedDataMixin``)
* Django admin integration with bulk actions

**Pre-built Presets**

* Django Auth, E-commerce, Healthcare, Finance, Social Media, Education

**Security**

* SQL injection prevention with function validation
* Role-based access control
* Audit logging
* Parameterized queries

**Requirements**

* Python 3.8+
* Django 3.2+
* PostgreSQL 12+ with Anonymizer extension
