"""End-to-end masking tests against a real PostgreSQL Anonymizer database.

The session fixture in conftest.py installs the anon extension in the test database and
enables transparent dynamic masking, so these tests check what users actually see.
"""

import gc
import re
import subprocess
from contextlib import nullcontext, suppress
from io import StringIO
from itertools import zip_longest

import pytest
import yaml
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib import admin, messages
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth import SESSION_KEY, logout
from django.contrib.auth.models import AnonymousUser, Group, User
from django.contrib.auth.views import LogoutView
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection, connections, transaction
from django.db.backends.signals import connection_created
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.template import engines
from django.template.response import TemplateResponse
from django.test import AsyncClient, Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View
from django.views.generic import ListView
from rest_framework.views import APIView

from django_postgres_anon import get_available_presets, get_preset_path
from django_postgres_anon.admin import MaskingRuleAdmin
from django_postgres_anon.context_managers import anonymized_data
from django_postgres_anon.decorators import use_anonymized_data
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.management.commands.anon_dump import matching_tables
from django_postgres_anon.middleware import AnonRoleMiddleware
from django_postgres_anon.mixins import AnonymizedDataMixin, MaskedGroupsMixin
from django_postgres_anon.models import MaskedRole, MaskingLog, MaskingPreset, MaskingRule
from django_postgres_anon.utils import (
    anon_version_error,
    apply_rules,
    create_masked_role,
    should_mask,
    validate_function_syntax,
)

REAL_EMAIL = "alice@real.example"
REAL_CARD = "4111111111111111"
ROLE = "test_masked_reader"  # DEFAULT_MASKED_ROLE in tests/settings.py


def create_people_table():
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE people (id serial PRIMARY KEY, email text, dob date, card text)")
        cursor.execute("INSERT INTO people (email, dob, card) VALUES (%s, '1990-05-05', %s)", [REAL_EMAIL, REAL_CARD])
    rule = MaskingRule.objects.create(table_name="people", column_name="email", function_expr="anon.fake_email()")
    _applied, errors = apply_rules([rule])
    assert errors == []
    return rule


@pytest.fixture
def email_rule(db):
    """A `people` table whose email column is masked with anon.fake_email()"""
    return create_people_table()


def read(column="email"):
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {column} FROM people")
        return cursor.fetchone()[0]


def is_fake_email(value):
    # anon.fake_email() returns NULL until anon.init() has loaded its data, so `!= REAL_EMAIL` alone is not enough
    return value is not None and value != REAL_EMAIL and "@" in value


def current_role():
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_user")
        return cursor.fetchone()[0]


def column_label(table, column):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT l.label FROM pg_seclabel l
            JOIN pg_attribute a ON a.attrelid = l.objoid AND a.attnum = l.objsubid
            WHERE l.provider = 'anon' AND l.objoid = %s::regclass AND a.attname = %s
            """,
            [table, column],
        )
        row = cursor.fetchone()
        return row[0] if row else None


def disable_dynamic_masking():
    # Session-level SET inside the test transaction: undone when the test rolls back
    with connection.cursor() as cursor:
        cursor.execute("SET anon.transparent_dynamic_masking = off")


# Context manager


def test_first_use_creates_role_and_masks_data(email_rule):
    role = "test_masked_first_use"
    original_role = current_role()

    with anonymized_data(role):
        assert current_role() == role
        assert is_fake_email(read())

    assert current_role() == original_role
    assert read() == REAL_EMAIL
    assert MaskedRole.objects.get(role_name=role).is_applied


def test_uses_default_masked_role_when_no_role_is_given(db, settings):
    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "DEFAULT_MASKED_ROLE": "test_masked_default"}

    with anonymized_data():
        assert current_role() == "test_masked_default"


def test_restores_original_role_when_block_raises(email_rule):
    original_role = current_role()

    with pytest.raises(ValueError), anonymized_data(ROLE):
        raise ValueError

    assert current_role() == original_role


def test_nested_blocks_keep_outer_block_masked(email_rule):
    with anonymized_data(ROLE):
        with anonymized_data(ROLE):
            pass
        assert is_fake_email(read())


def test_refuses_to_run_when_dynamic_masking_is_off(email_rule):
    disable_dynamic_masking()

    with pytest.raises(AnonymizationError, match="anon_init"), anonymized_data(ROLE):
        pytest.fail("The block must not run with real data")


def test_refuses_extension_releases_that_leak_real_data(email_rule, monkeypatch):
    """Before 3.3, a plan cached for another role on the same connection returns real data to the masked role"""
    monkeypatch.setattr("django_postgres_anon.utils.MIN_ANON_VERSION", (99, 0))  # the test server is supported

    with pytest.raises(AnonymizationError, match="99.0 or newer is required"), anonymized_data(ROLE):
        pytest.fail("The block must not run with real data")


@pytest.mark.parametrize(
    ("extversion", "supported"),
    [
        ("3.3.1", True),
        ("3.10.1", True),
        ("4.0", True),
        ("3.3.0-dev", False),  # what 3.3.0 and the builds from before its fixes report
        ("3.2.3", False),
        ("2.0.0-rc.3", False),
        ("", False),
        (None, False),
    ],
)
def test_anon_version_error_names_unsupported_releases(extversion, supported):
    assert (anon_version_error(extversion) is None) is supported


def test_commands_report_an_unsupported_extension_release(email_rule, monkeypatch):
    monkeypatch.setattr("django_postgres_anon.utils.MIN_ANON_VERSION", (99, 0))
    out = StringIO()

    with pytest.raises(CommandError, match="Validation failed with errors"):
        call_command("anon_validate", stdout=out)
    call_command("anon_status", stdout=out)
    call_command("anon_init", stdout=out)

    # The steps that work: the extension has no ALTER EXTENSION ... UPDATE path
    assert out.getvalue().count("99.0 or newer is required") == 3
    assert out.getvalue().count("run `DROP EXTENSION anon` and `python manage.py anon_init`") == 3


def test_a_missing_extension_is_not_reported_as_an_old_release():
    assert "not installed" in anon_version_error(None)
    assert "DROP EXTENSION" not in anon_version_error(None)


@pytest.mark.parametrize(
    ("pg_version", "grant_option", "user_inherits"),
    # 16 is the first version with WITH INHERIT FALSE, which keeps the role's read access from the user
    [(160000, " WITH INHERIT FALSE", False), (150020, "", True)],
)
def test_refuses_role_not_set_up_for_masking(email_rule, monkeypatch, pg_version, grant_option, user_inherits):
    with connection.cursor() as cursor:
        cursor.execute('CREATE ROLE "test_plain_role"')
        cursor.execute("SELECT session_user")
        session_user = cursor.fetchone()[0]
    # The message depends on the server version, whatever version the tests run on
    monkeypatch.setattr(connection, "pg_version", pg_version)

    with (
        pytest.raises(AnonymizationError) as excinfo,
        anonymized_data("test_plain_role", auto_create=False),
    ):
        pytest.fail("The block must not run with real data")

    # A non-superuser application also needs the grant before it can switch to the role
    message = str(excinfo.value)
    assert "anon_fix_permissions --role test_plain_role" in message
    assert f'GRANT "test_plain_role" TO "{session_user}"{grant_option}` so it can switch' in message
    assert (f"also gives {session_user} the role's read access to every table" in message) == user_inherits


def become_application_user(*grants):
    """Run the rest of the test as a database user that is not a superuser, like an application in production"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE ROLE test_app_user")
        cursor.execute("GRANT SELECT ON people TO test_app_user")
        for grant in grants:
            cursor.execute(grant)
        # LOCAL: undone with the test's transaction
        cursor.execute("SET LOCAL SESSION AUTHORIZATION test_app_user")


def test_application_user_without_superuser_reads_masked_data(email_rule):
    """The setup from the production guide: a superuser prepares the role and grants it to the application"""
    assert create_masked_role(ROLE)
    become_application_user(f'GRANT "{ROLE}" TO test_app_user')

    assert read() == REAL_EMAIL
    with anonymized_data(ROLE):
        assert is_fake_email(read())
    assert read() == REAL_EMAIL


def test_application_user_without_superuser_cannot_set_the_role_up(email_rule):
    become_application_user()

    with pytest.raises(AnonymizationError) as excinfo, anonymized_data("test_unprepared_role"):
        pytest.fail("The block must not run with real data")

    assert 'GRANT "test_unprepared_role" TO "test_app_user"' in str(excinfo.value)
    assert read() == REAL_EMAIL  # the failed setup left the transaction usable


@pytest.mark.parametrize(
    ("role", "error"), [("test_unprepared_role", "is not set up for masking"), (ROLE, "permission denied to set role")]
)
def test_anon_dump_logs_a_run_that_cannot_use_the_role(role, error, email_rule, tmp_path):
    assert create_masked_role(ROLE)
    become_application_user(
        "GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA public TO test_app_user",
        "GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO test_app_user",
    )
    dump = str(tmp_path / "dump.sql")

    with pytest.raises(CommandError, match=error):
        call_command("anon_dump", dump, "--masked-role", role, stdout=StringIO())

    log = MaskingLog.objects.get(operation="dump")
    assert not log.success
    assert (log.details["masked_role"], log.details["output_file"]) == (role, dump)


def test_decorator_and_mixin_return_masked_data(email_rule):
    @use_anonymized_data
    def report():
        return read()

    class ReportView(AnonymizedDataMixin, View):
        def get(self, request):
            return HttpResponse(read())

    assert is_fake_email(report())
    assert is_fake_email(ReportView.as_view()(RequestFactory().get("/")).content.decode())


def test_decorator_and_mixin_use_the_role_they_name(db):
    @use_anonymized_data("test_masked_report")
    def report():
        return current_role()

    class ReportView(AnonymizedDataMixin, View):
        anonymized_role = "test_masked_view"

        def setup(self, request):
            super().setup(request)
            self.first_role = current_role()

        def get(self, request):
            return HttpResponse(f"{self.first_role} {current_role()}")

    with pytest.raises(AnonymizationError, match="not set up for masking"):
        use_anonymized_data("test_masked_report", auto_create=False)(report)()
    assert report() == "test_masked_report"
    assert report.__name__ == "report"
    with pytest.raises(AnonymizationError, match="not set up for masking"):
        ReportView.as_view(auto_create_role=False)(RequestFactory().get("/"))
    assert ReportView.as_view()(RequestFactory().get("/")).content.decode() == "test_masked_view test_masked_view"
    view = ReportView.as_view(anonymized_role="test_masked_report")
    assert view(RequestFactory().get("/")).content.decode() == "test_masked_report test_masked_report"


def test_mixin_masks_what_a_view_reads_before_its_handler(email_rule):
    class EarlyReads:
        def setup(self, request):
            super().setup(request)
            self.from_setup = read()

        def dispatch(self, request):
            self.from_dispatch = read()
            return super().dispatch(request)

    class ReportView(EarlyReads, AnonymizedDataMixin, View):
        @classmethod
        def as_view(cls):
            return super().as_view()

        def get(self, request):
            return HttpResponse(f"{self.from_setup} {self.from_dispatch}")

    emails = ReportView.as_view()(RequestFactory().get("/")).content.decode().split()
    assert len(emails) == 2
    assert all(is_fake_email(email) for email in emails)


def test_mixin_refuses_to_come_after_the_view_class():
    """Python would then take as_view() from View, and nothing would be masked"""
    with pytest.raises(TypeError, match="List AnonymizedDataMixin, or your base class that has it, before"):
        type("ReportView", (ListView, AnonymizedDataMixin), {})


def test_mixin_follows_a_role_per_request_and_masks_a_direct_call_of_dispatch(db):
    class ReportView(AnonymizedDataMixin, View):
        @property
        def anonymized_role(self):
            return self.request.GET["role"]

        def get(self, request):
            return HttpResponse(current_role())

    assert create_masked_role("test_masked_view")  # the default masked role, which runs setup(), cannot create it
    request = RequestFactory().get("/", {"role": "test_masked_view"})
    assert ReportView.as_view()(request).content.decode() == "test_masked_view"
    view = ReportView()
    view.setup(request)
    assert view.dispatch(request).content.decode() == "test_masked_view"


@pytest.mark.django_db(databases=["default", "other"])
def test_refuses_queries_on_other_databases(email_rule):
    """Only the default connection is switched, so other databases would return real data"""
    other = connections["other"]
    with other.cursor() as cursor:
        with anonymized_data(ROLE):
            with anonymized_data(ROLE):
                pass
            with pytest.raises(AnonymizationError, match="other"):
                cursor.execute("SELECT 1")
            with pytest.raises(AnonymizationError, match="other"):
                other.cursor()  # for callproc(), copy() or stream()

    with other.cursor() as cursor:
        cursor.execute("SELECT 1")


@pytest.mark.django_db(databases=["default", "other"], transaction=True)
def test_django_can_connect_to_another_database_inside_a_block():
    """ATOMIC_REQUESTS connects in every request, and django.contrib.postgres runs queries when that happens"""
    other, connected = connections["other"], []
    other.close()

    def query(connection, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        connected.append(connection.alias)

    connection_created.connect(query)
    try:
        with anonymized_data(ROLE), transaction.atomic(using="other"):
            assert "other" in connected
            with pytest.raises(AnonymizationError, match="other"):
                query(other)
    finally:
        connection_created.disconnect(query)


@pytest.mark.django_db(databases=["default", "other"], transaction=True)
def test_other_databases_stay_refused_after_a_failed_connect(monkeypatch):
    other = connections["other"]
    other.close()
    with anonymized_data(ROLE):
        with monkeypatch.context() as patch, pytest.raises(DatabaseError):
            patch.setitem(other.settings_dict, "PORT", "1")
            other.cursor()
        with pytest.raises(AnonymizationError, match="other"):
            other.cursor()


@pytest.mark.django_db(databases=["default", "other"], transaction=True)
def test_wrapper_that_an_app_adds_when_django_connects_is_kept():
    """django-read-only blocks writes this way"""
    other = connections["other"]
    other.close()

    def blocker(execute, *args):
        return execute(*args)

    def install(connection, **kwargs):
        connection.execute_wrappers.append(blocker)

    connection_created.connect(install)
    try:
        with anonymized_data(ROLE), transaction.atomic(using="other"):
            pass
        assert other.execute_wrappers == [blocker]
    finally:
        connection_created.disconnect(install)
        other.execute_wrappers.clear()
        connection.execute_wrappers.clear()


@pytest.mark.django_db(databases=["default", "other"])
def test_generators_read_in_turns_refuse_other_databases():
    def rows(count):
        with anonymized_data(ROLE):
            for _ in range(count):
                with pytest.raises(AnonymizationError, match="other"):
                    connections["other"].cursor()
                yield

    list(zip_longest(rows(1), rows(3)))
    connections["other"].cursor()


@pytest.mark.django_db(transaction=True)
def test_masked_block_leaves_no_session_state():
    """The role is set per transaction, so pooled connections never keep the masked role"""
    with anonymized_data(ROLE):
        pass

    with connection.cursor() as cursor:
        cursor.execute("SHOW role")
        assert cursor.fetchone()[0] == "none"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("statement", ["ROLLBACK", "RESET ROLE"])
def test_fails_when_the_block_loses_the_masked_role(statement):
    """An error that leaves the block can hold real data, as the message of a 404 page does, so it must not hide this"""
    with pytest.raises(AnonymizationError, match=f"lost the role '{ROLE}'"), anonymized_data(ROLE):
        with connection.cursor() as cursor:
            cursor.execute(statement)
        raise ValueError


@pytest.mark.django_db(transaction=True)
def test_refuses_queries_after_the_transaction_has_ended():
    """A view that handles the error of a failed query would hide from the end of the block that the role was lost"""
    with pytest.raises(AnonymizationError), anonymized_data(ROLE), connection.cursor() as cursor:
        cursor.execute("COMMIT")
        with pytest.raises(AnonymizationError, match="transaction of the masked block has ended"):
            cursor.execute("SELECT no_such_column")


def test_code_in_a_nested_block_can_handle_a_failed_query(email_rule):
    with anonymized_data(ROLE):
        with anonymized_data(ROLE), connection.cursor() as cursor, pytest.raises(DatabaseError):
            cursor.execute("SELECT no_such_column")
        assert is_fake_email(read())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("around", [nullcontext, transaction.atomic])
def test_a_handled_query_error_keeps_the_callbacks_of_the_block(around):
    callbacks = []
    with around(), anonymized_data(ROLE), connection.cursor() as cursor:
        transaction.on_commit(lambda: callbacks.append("called"))
        with pytest.raises(DatabaseError):
            cursor.execute("SELECT no_such_column")
    assert callbacks == ["called"]


def test_generators_that_are_read_in_turns_stay_masked(db):
    """The block that started first ends first, while the other one still reads"""

    def roles(count):
        with anonymized_data(ROLE):
            for _ in range(count):
                yield current_role()

    before = current_role()
    assert list(zip_longest(roles(1), roles(3))) == [(ROLE, ROLE), (None, ROLE), (None, ROLE)]
    assert current_role() == before


def test_create_masked_role_refuses_real_accounts(db):
    with connection.cursor() as cursor:
        cursor.execute('CREATE ROLE "test_login_role" LOGIN')
        cursor.execute("SECURITY LABEL FOR anon ON ROLE test_login_role IS 'MASKED'")
        cursor.execute("SELECT session_user")
        session_user = cursor.fetchone()[0]

    assert not create_masked_role("test_login_role")
    assert not create_masked_role(session_user)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_has_role('test_login_role', 'pg_read_all_data', 'MEMBER'), count(*)"
            " FROM pg_shseclabel l JOIN pg_roles r ON r.oid = l.objoid WHERE l.provider = 'anon' AND r.rolname = %s",
            [session_user],
        )
        assert cursor.fetchone() == (False, 0)


def test_create_masked_role_refuses_existing_roles_not_labeled_masked(db):
    """Granting read access to a group role would also give it to the group's members"""
    with connection.cursor() as cursor:
        cursor.execute('CREATE ROLE "test_group_role" NOLOGIN')
        cursor.execute('CREATE ROLE "test_group_member" LOGIN IN ROLE "test_group_role"')

    assert not create_masked_role("test_group_role")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_has_role('test_group_role', 'pg_read_all_data', 'MEMBER'),"
            " pg_has_role('test_group_member', 'pg_read_all_data', 'MEMBER')"
        )
        assert cursor.fetchone() == (False, False)


def test_create_masked_role_sets_up_existing_masked_roles_again(db):
    with connection.cursor() as cursor:
        cursor.execute('CREATE ROLE "test_labeled_role" NOLOGIN')
        cursor.execute("SECURITY LABEL FOR anon ON ROLE test_labeled_role IS ' Masked '")  # the extension masks for it
    with anonymized_data("test_labeled_role", auto_create=False):
        pass

    assert create_masked_role("test_labeled_role")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_has_role('test_labeled_role', 'pg_read_all_data', 'MEMBER')")
        assert cursor.fetchone()[0]


def test_giving_a_masked_role_its_read_access_is_logged(db, caplog, django_capture_on_commit_callbacks):
    """The role can read every table from then on, so it belongs in the audit log"""
    role = "test_logged_role"
    with django_capture_on_commit_callbacks(execute=True):
        assert create_masked_role(role)
        assert create_masked_role(role)  # changes nothing
    assert caplog.text.count(f"Created the masked role {role}") == 1
    assert not create_masked_role(connection.settings_dict["USER"])  # refused
    with connection.cursor() as cursor:
        cursor.execute(f"REVOKE pg_read_all_data FROM {role}")
    assert create_masked_role(role)  # gives the access back

    logs = MaskingLog.objects.filter(operation="role").order_by("pk")
    assert [log.details for log in logs] == [{"role": role, "created": True}, {"role": role, "created": False}]


def test_a_role_is_not_set_up_without_its_log_entry(db, monkeypatch):
    def refuse(**kwargs):
        raise DatabaseError("the log table refuses the entry")

    monkeypatch.setattr(MaskingLog.objects, "create", refuse)

    assert not create_masked_role("test_unlogged_role")

    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'test_unlogged_role'")
        assert cursor.fetchone() is None


@pytest.mark.django_db(databases=["default", "other"])
def test_first_use_sets_the_role_up_when_the_log_is_in_another_database(settings):
    class LogRouter:
        def db_for_write(self, model, **hints):
            return "other" if model is MaskingLog else None

    settings.DATABASE_ROUTERS = [LogRouter()]
    role = "test_routed_log_role"

    with anonymized_data(role):
        assert current_role() == role

    assert MaskingLog.objects.using("other").get(operation="role").details["role"] == role


def test_refuses_async_views_and_generators(email_rule):
    @use_anonymized_data
    def rows():
        yield read()

    @use_anonymized_data
    async def async_view(request):
        return HttpResponse(read())

    @use_anonymized_data
    async def async_rows():
        yield await sync_to_async(read)()

    with pytest.raises(AnonymizationError):
        rows()
    with pytest.raises(AnonymizationError):
        async_rows()
    with pytest.raises(AnonymizationError):
        async_view(RequestFactory().get("/"))


def users_that_have_been_read():
    queryset = User.objects.all()
    bool(queryset)
    return queryset


@pytest.mark.parametrize(
    "queryset",
    [User.objects.all, lambda: User.objects.raw("SELECT * FROM auth_user"), users_that_have_been_read],
)
def test_decorator_refuses_querysets(db, queryset):
    """The caller can still filter one that has run, and that runs a new query"""
    with pytest.raises(AnonymizationError, match="queryset"):
        use_anonymized_data(queryset)()


def test_decorator_keeps_an_exception_that_takes_no_attributes(db):
    """Such as a frozen class of attrs. The caller can handle that exception, but not another one instead"""

    class FrozenError(Exception):
        def __setattr__(self, name, value):
            if not name.startswith("__"):  # Python sets __traceback__
                raise AttributeError(name)
            super().__setattr__(name, value)

    @use_anonymized_data
    def view(request):
        raise FrozenError

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    with pytest.raises(FrozenError):
        view(request)


# Middleware


@pytest.fixture
def masked_request(db):
    user = User.objects.create_user("masked_user")
    user.groups.add(Group.objects.create(name="qa_team"))
    request = RequestFactory().get("/")
    request.user = user
    return request


def email_view(request):
    return HttpResponse(read())


def test_middleware_masks_data_for_masked_groups(email_rule, masked_request):
    response = AnonRoleMiddleware(email_view)(masked_request)

    assert is_fake_email(response.content.decode())
    assert read() == REAL_EMAIL


def test_middleware_shows_real_data_to_other_users(email_rule):
    request = RequestFactory().get("/")
    request.user = User.objects.create_user("regular_user")

    assert AnonRoleMiddleware(email_view)(request).content.decode() == REAL_EMAIL


def test_middleware_fails_instead_of_serving_real_data(email_rule, masked_request):
    disable_dynamic_masking()

    with pytest.raises(AnonymizationError):
        AnonRoleMiddleware(email_view)(masked_request)


def test_middleware_runs_view_once_when_it_raises_a_database_error(email_rule, masked_request):
    calls = []

    def failing_view(request):
        calls.append(request)
        raise DatabaseError("boom")

    with pytest.raises(DatabaseError):
        AnonRoleMiddleware(failing_view)(masked_request)

    assert len(calls) == 1


# Requests through Django's WSGI and ASGI handlers


async def async_email_view(request):
    return HttpResponse(await sync_to_async(read)())


async def async_username_view(request):
    # As @login_required does. Django loads this user apart from request.user
    user = await request.auser()
    return HttpResponse(user.get_username())


@use_anonymized_data
def decorated_username_view(request):
    return async_to_sync(async_username_view)(request)


class MixinUsernameView(AnonymizedDataMixin, View):
    def get(self, request):
        return async_to_sync(async_username_view)(request)


class MaskedGroupsView(MaskedGroupsMixin, APIView):
    def get(self, request):
        return HttpResponse(read())


def sign_out_view(request):
    logout(request)
    return HttpResponse()


urlpatterns = [
    path("sync/", lambda request: HttpResponse(read())),
    path("api/", MaskedGroupsView.as_view()),
    path("api/no-authentication/", MaskedGroupsView.as_view(authentication_classes=[])),
    path("async/", async_email_view),
    path("async-user/", async_username_view),
    path("decorated/", decorated_username_view),
    path("mixin/", MixinUsernameView.as_view()),
    path("accounts/", include("django.contrib.auth.urls")),
    path("allauth/login/", lambda request: HttpResponse(read()), name="account_login"),
    path("allauth/logout/", LogoutView.as_view(), name="account_logout"),
    path("allauth/", include(([path("session/", sign_out_view, name="current_session")], "account"))),
    path("lesson/", lambda request: HttpResponse(read()), name="current_session"),
    path("oidc/logout/", sign_out_view, name="oidc_logout"),
    path("oidc/callback/", sign_out_view, name="oidc_authentication_callback"),
    path("admin/", admin.site.urls),
]


@pytest.mark.django_db(transaction=True)
def test_requests_through_django_handlers_are_masked(settings):
    """The full middleware stack masks sync and async views under both WSGI and ASGI"""
    settings.ROOT_URLCONF = __name__
    create_people_table()
    user = User.objects.create_user("handler_user")
    user.groups.add(Group.objects.create(name="qa_team"))
    wsgi, asgi = Client(), AsyncClient()
    wsgi.force_login(user)
    async_to_sync(asgi.aforce_login)(user)

    try:
        bodies = [wsgi.get(url).content for url in ("/sync/", "/async/")]
        bodies += [async_to_sync(asgi.get)(url).content for url in ("/sync/", "/async/")]
        bodies += [wsgi.post(url).content for url in ("/sync/", "/lesson/")]  # only signing in and out is not masked
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE people")

    assert all(is_fake_email(body.decode()) for body in bodies), bodies


@pytest.mark.parametrize("group", ["qa_team", "other"])
def test_cursor_of_a_failed_page_is_not_closed_during_a_query(db, settings, group):
    """The garbage collector would do it, and psycopg 3 would then wait for itself forever (Django ticket 37000)"""
    user = User.objects.create_user("user")
    user.groups.add(Group.objects.create(name=group))
    events = []

    def rows():  # as iterator() reads them from a cursor
        try:
            yield "a row"
        finally:
            events.append("closed")

    def failing_view(request):
        request.user = user  # as REST framework does for a token
        half_read = rows()
        next(half_read)
        error = Http404()  # part of its own traceback, as Django's database errors are
        raise error

    def collect_garbage(execute, *args):
        gc.collect()
        events.append("query")
        return execute(*args)

    settings.ROOT_URLCONF = (path("", failing_view),)
    client = Client()
    if group == "qa_team":
        client.force_login(user)
    with connection.execute_wrapper(collect_garbage):
        response = client.get("/")
    gc.collect()

    assert response.status_code == 404
    assert events[-1] == "closed"  # after the last query


@pytest.mark.parametrize(
    "method, url",
    [
        ("POST", "/accounts/logout/"),
        ("POST", "/admin/logout/"),
        ("POST", "/allauth/logout/"),
        ("DELETE", "/allauth/session/"),
        ("POST", "/oidc/logout/"),
        ("GET", "/oidc/callback/"),  # after a failed renewal of the login
    ],
)
def test_masked_users_can_log_out(email_rule, settings, method, url):
    """Logging out deletes the session row, which the masked role cannot do"""
    settings.ROOT_URLCONF = __name__
    user = User.objects.create_user("logout_user", is_staff=True)
    user.groups.add(Group.objects.create(name="qa_team"))
    client = Client()
    client.force_login(user)
    session_row = Session.objects.filter(session_key=client.session.session_key)
    assert session_row.exists()

    assert is_fake_email(client.get("/sync/").content.decode())
    assert client.generic(method, url).status_code == 200
    assert not session_row.exists()


@pytest.mark.parametrize(
    "url, masked", [("/accounts/logout/", False), ("/oidc/logout/", False), ("/allauth/session/", True)]
)
def test_a_get_to_a_logout_url_with_the_urlconf_of_a_host(masked_request, url, masked):
    """As django-hosts and django-subdomains set it for each request"""
    masked_request.path_info, masked_request.urlconf = url, __name__

    assert should_mask(masked_request) == masked


def test_masked_users_can_sign_in_as_another_user(email_rule, settings):
    """Signing in replaces the session row, which the masked role cannot do"""
    settings.ROOT_URLCONF = __name__
    settings.LOGIN_REDIRECT_URL = "/sync/"
    user = User.objects.create_user("first_user")
    user.groups.add(Group.objects.create(name="qa_team"))
    second_user = User.objects.create_user("second_user", password="pw")
    client = Client()
    client.force_login(user)

    assert is_fake_email(client.get("/allauth/login/").content.decode())  # only signing in needs to write
    client.post("/accounts/login/", {"username": "second_user", "password": "pw"})

    assert client.session[SESSION_KEY] == str(second_user.pk)


def test_middleware_refuses_a_masked_user_that_a_later_middleware_sets(email_rule, settings):
    """The role is already chosen, so this user's first request would show real data"""
    settings.ROOT_URLCONF = __name__
    settings.AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.RemoteUserBackend"]
    *others, anon = settings.MIDDLEWARE
    remote = "django.contrib.auth.middleware.RemoteUserMiddleware"
    user = User.objects.create_user("remote_user")
    user.groups.add(Group.objects.create(name="qa_team"))

    settings.MIDDLEWARE = [*others, anon, remote]
    # A 404 page can show data too, and REST framework replaces a user that the view's own classes do not know
    for url in ("/sync/", "/missing/", "/api/no-authentication/"):
        with pytest.raises(AnonymizationError, match="List AnonRoleMiddleware after every middleware"):
            Client().get(url, REMOTE_USER="remote_user")
    assert Client().get("/decorated/", REMOTE_USER="remote_user").content == b"remote_user"
    assert is_fake_email(Client().get("/api/", REMOTE_USER="remote_user").content.decode())
    assert Client().get("/sync/", REMOTE_USER="regular_user").content.decode() == REAL_EMAIL

    settings.MIDDLEWARE = [*others, remote, anon]
    assert is_fake_email(Client().get("/sync/", REMOTE_USER="remote_user").content.decode())


@pytest.mark.parametrize(
    ("url", "middleware_masks"),
    [
        ("/async-user/", True),
        ("/decorated/", False),  # AnonRoleMiddleware does not read request.user, so the view loads it first
        ("/mixin/", False),
    ],
)
def test_masked_views_keep_sessions_when_passwords_are_masked(db, settings, url, middleware_masks):
    """Django checks the session against the password hash, which is masked inside the block"""
    settings.ROOT_URLCONF = __name__
    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ENABLED": middleware_masks}
    call_command("anon_load_yaml", "django_auth", stdout=StringIO())
    _applied, errors = apply_rules(MaskingRule.objects.filter(enabled=True))
    assert errors == []
    user = User.objects.create_user("session_user", password="correct horse battery staple")
    user.groups.add(Group.objects.create(name="qa_team"))
    client = Client()
    client.force_login(user)

    response = client.get(url)

    assert response.status_code == 200
    assert response.content == b"session_user"
    assert client.session[SESSION_KEY] == str(user.pk)


# Response bodies produced after the view returns


def test_middleware_streams_bodies_as_the_masked_role(email_rule, masked_request):
    def streaming_view(request):
        return StreamingHttpResponse(read() for _ in range(1))  # read() runs while the body is sent

    response = AnonRoleMiddleware(streaming_view)(masked_request)

    assert is_fake_email(b"".join(response.streaming_content).decode())
    assert read() == REAL_EMAIL


def test_mixin_renders_template_responses_as_the_masked_role(email_rule):
    class ReportView(AnonymizedDataMixin, View):
        def get(self, request):
            # Templates call `email` (and so query the table) only when they render
            return TemplateResponse(request, engines["django"].from_string("{{ email }}"), {"email": read})

    response = ReportView.as_view()(RequestFactory().get("/"))
    response.render()  # what Django does after the view returns

    assert is_fake_email(response.content.decode())


def test_decorator_streams_bodies_as_the_role_that_it_names(db):
    @use_anonymized_data("test_masked_export")
    def export(request):
        return StreamingHttpResponse(current_role() for _ in range(1))

    assert b"".join(export(RequestFactory().get("/")).streaming_content) == b"test_masked_export"


def test_refuses_async_streaming_responses_for_masked_users(email_rule, masked_request):
    async def body():
        yield b"data"

    with pytest.raises(AnonymizationError, match="streaming"):
        AnonRoleMiddleware(lambda request: StreamingHttpResponse(body()))(masked_request)


# Rule SQL


def test_rules_with_string_arguments_apply(email_rule):
    rules = [
        MaskingRule.objects.create(
            table_name="people",
            column_name="dob",
            function_expr="anon.random_date_between('1985-01-01', '2010-12-31')",
        ),
        MaskingRule.objects.create(
            table_name="people", column_name="card", function_expr="anon.partial({col}, 0, 'XXXX-XXXX-XXXX-', 4)"
        ),
    ]

    applied, errors = apply_rules(rules)

    assert errors == []
    assert applied == rules
    with anonymized_data(ROLE):
        assert read("card") == "XXXX-XXXX-XXXX-1111"


def test_rules_with_dashes_in_string_arguments_apply(email_rule):
    """Only a -- outside a string starts a comment"""
    rule = MaskingRule(table_name="people", column_name="card", function_expr="anon.partial({col}, 2, '--', 2)")
    rule.full_clean()  # the admin form runs the same validation
    rule.save()

    _applied, errors = apply_rules([rule])

    assert errors == []
    with anonymized_data(ROLE):
        assert read("card") == "41--11"


def test_rules_with_sql_keywords_in_string_arguments_apply(email_rule):
    rule = MaskingRule.objects.create(
        table_name="people", column_name="card", function_expr="anon.random_in(ARRAY['CREATED', 'UPDATED'])"
    )

    _applied, errors = apply_rules([rule])

    assert errors == []
    with anonymized_data(ROLE):
        assert read("card") in ("CREATED", "UPDATED")


def test_extension_refuses_chained_statements(email_rule):
    rule = MaskingRule.objects.create(
        table_name="people",
        column_name="card",
        function_expr="anon.fake_email(); DROP TABLE people; SELECT anon.fake_email()",
    )

    applied, errors = apply_rules([rule])

    assert applied == []
    assert "is not a valid label for a column" in errors[0]
    assert "anon.fake_email" not in errors[0]  # the error is in MaskingLog too, and a function can contain a salt
    assert column_label("people", "card") is None


def test_rule_fields_cannot_inject_sql(email_rule, settings):
    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "VALIDATE_FUNCTIONS": False}
    rules = [
        MaskingRule(table_name="people", column_name="dob", function_expr="anon.fake_email()'; DROP TABLE people; --"),
        MaskingRule(
            table_name='people"; DROP TABLE people; --', column_name="email", function_expr="anon.fake_email()"
        ),
    ]

    apply_rules(rules)

    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('people') IS NOT NULL")
        assert cursor.fetchone()[0]


def test_failed_rule_does_not_undo_other_rules_in_admin(email_rule, request_from_admin):
    for column in "abcd":
        MaskingRule.objects.create(table_name="missing_table", column_name=column, function_expr="anon.fake_email()")
    card = MaskingRule.objects.create(
        table_name="people", column_name="card", function_expr="anon.partial({col}, 0, 'XXXX-XXXX-XXXX-', 4)"
    )
    rules = MaskingRule.objects.exclude(pk=email_rule.pk)
    MaskingRuleAdmin(MaskingRule, None).apply_rules_to_database(request_from_admin, rules)

    card.refresh_from_db()
    assert card.applied_at is not None
    assert column_label("people", "card") == "MASKED WITH FUNCTION anon.partial(\"card\", 0, 'XXXX-XXXX-XXXX-', 4)"
    error = str(list(request_from_admin._messages)[-1])
    assert "Failed to apply 4 rule(s): missing_table.a: " in error
    assert error.count("missing_table.") == 3
    assert not MaskingLog.objects.get(operation="apply").success
    assert error.endswith("; and 1 more")


@pytest.mark.parametrize("edited", [False, True])
def test_disabling_an_applied_rule_removes_its_label(email_rule, edited):
    assert column_label("people", "email") is not None

    if edited:  # in the same save, as the admin form allows
        email_rule.function_expr = "anon.fake_iban()"
        email_rule.column_name = "card"
    email_rule.enabled = False
    email_rule.save()

    assert column_label("people", "email") is None
    assert MaskingRule.objects.get().applied_at is None
    log = MaskingLog.objects.get(operation="drop")
    assert log.details == {"table": "people", "column": "email", "source": "rule_disabled"}


def test_disabling_a_rule_whose_column_was_renamed_removes_its_label(email_rule):
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE people RENAME COLUMN email TO mail")
    email_rule.column_name = "mail"
    email_rule.enabled = False
    email_rule.save()

    assert column_label("people", "mail") is None


def test_saving_a_disabled_rule_again_removes_no_mask(email_rule):
    MaskingRule.objects.update(enabled=False)  # sends no signal, so the mask is still there
    MaskingRule.objects.get().save()

    assert column_label("people", "email") is not None


def test_enabling_a_disabled_rule_again_does_not_mark_it_applied(email_rule):
    older_copy = MaskingRule.objects.get()
    email_rule.enabled = False
    email_rule.save()

    for copy in (email_rule, older_copy):
        copy.enabled = True
        copy.save()
        assert MaskingRule.objects.get().applied_at is None


def test_saving_an_older_copy_keeps_the_mask_of_an_enabled_rule(email_rule):
    """A copy that was read while the rule was disabled, and that only saves its notes"""
    email_rule.enabled = False
    email_rule.save(update_fields=["notes"])

    assert column_label("people", "email") is not None
    assert MaskingRule.objects.get().applied_at is not None


@pytest.mark.django_db(databases=["default", "other"])
def test_a_copy_in_another_database_leaves_the_mask(email_rule):
    """Sends the signals by hand: in the tests, the other database is a second connection to the same one"""
    email_rule._before_save = MaskingRule.objects.get()  # the copy was enabled there
    MaskingRule.objects.update(enabled=False)  # sends no signal, so the mask stays

    post_save.send(MaskingRule, instance=email_rule, using="other")
    post_delete.send(MaskingRule, instance=email_rule, using="other")

    assert column_label("people", "email") is not None
    assert not MaskingLog.objects.filter(operation="drop").exists()


@pytest.mark.django_db(databases=["default", "other"])
def test_a_rule_in_another_database_has_its_own_state(email_rule):
    pre_save.send(MaskingRule, instance=email_rule, using="other")
    assert email_rule.applied_at is None  # a new copy

    applied = MaskingRule(table_name="public.people", column_name="email", applied_at=timezone.now())
    MaskingRule.objects.using("other").bulk_create([applied])
    applied.save()
    assert applied.applied_at is not None

    applied.function_expr = "anon.fake_iban()"
    applied.save(update_fields=["function_expr"])
    applied.refresh_from_db()
    assert applied.applied_at is None


def test_rules_of_a_preset_come_from_the_database_of_the_preset():
    assert MaskingPreset.from_db("other", ["id"], [1]).rules.all().db == "other"


@pytest.mark.django_db(databases=["default", "other"])
def test_deleting_a_rule_that_is_kept_in_another_database_removes_its_mask(email_rule, settings):
    class RulesRouter:
        def db_for_write(self, model, **hints):
            return "other" if model is MaskingRule else None

    settings.DATABASE_ROUTERS = [RulesRouter()]
    assert MaskingRule.objects.all().db == "other"
    post_delete.send(MaskingRule, instance=email_rule, using="other")

    assert column_label("people", "email") is None


def test_deleting_an_applied_rule_removes_its_label(email_rule):
    email_rule.delete()

    assert column_label("people", "email") is None
    log = MaskingLog.objects.get(operation="drop")
    assert log.details == {"table": "people", "column": "email", "source": "rule_deleted"}


@pytest.mark.parametrize("action", ["disable_selected_rules", "delete_selected"])
def test_removing_a_rule_keeps_a_mask_that_it_did_not_set(email_rule, admin_client, caplog, action):
    """Masked users would see real data because of a rule that never masked anything"""
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.card IS 'masked with value null'")
    rule = MaskingRule.objects.create(table_name="people", column_name="card", function_expr="anon.fake_iban()")

    data = {"action": action, "_selected_action": rule.pk, "post": "yes"}
    response = admin_client.post("/admin/django_postgres_anon/maskingrule/", data, follow=True)

    assert column_label("people", "card") == "masked with value null"
    assert not MaskingLog.objects.filter(operation="drop").exists()
    for message in (response.content.decode(), caplog.text):
        assert "people.card: the mask with another function stays" in message
        assert "anon_drop --table people --column card" in message  # without the names it would unmask everything


def test_removing_a_rule_does_not_report_a_not_masked_label_as_a_mask(email_rule, caplog):
    label = "not  masked "  # the extension accepts any case and extra spaces
    with connection.cursor() as cursor:
        cursor.execute(f"SECURITY LABEL FOR anon ON COLUMN people.card IS '{label}'")
    MaskingRule.objects.create(table_name="people", column_name="card", function_expr="anon.fake_iban()").delete()

    assert column_label("people", "card") == label
    assert "stays" not in caplog.text


@pytest.mark.parametrize(
    ("field", "value", "applied"),
    [
        ("function_expr", "anon.random_string(9)", False),
        ("notes", "Reviewed", True),
        ("applied_at", timezone.now(), False),  # anon_apply read the rule before somebody edited it
    ],
)
def test_saving_some_fields_of_a_rule_clears_applied_at_when_its_mask_changes(email_rule, field, value, applied):
    """Monitoring looks for rules without applied_at"""
    MaskingRule.objects.update(function_expr="anon.fake_iban()")  # the rule here is an older copy
    setattr(email_rule, field, value)
    email_rule.save(update_fields=[field])

    assert (MaskingRule.objects.get().applied_at is not None) == applied


def test_a_copied_rule_is_not_applied(email_rule, tmp_path):
    """dumpdata and loaddata bring a rule into another database, but not its mask"""
    call_command("dumpdata", "django_postgres_anon.maskingrule", output=tmp_path / "rules.json")
    email_rule.delete()

    call_command("loaddata", tmp_path / "rules.json", verbosity=0)

    assert MaskingRule.objects.get().applied_at is None


class ReplicaRouter:
    """Sends reads of rules to a database that the tests may not use"""

    def db_for_read(self, model, **hints):
        return "other" if model is MaskingRule else None


@pytest.mark.parametrize("routers", [[], [ReplicaRouter()]], ids=["one database", "read replica"])
@pytest.mark.parametrize("remove", ["disable", "delete"])
def test_removing_a_child_table_rule_leaves_the_parent_rule_mask(child_table_rule, remove, routers, settings):
    """The parent's rule covers the child table again, so its column must not end up without a mask"""
    settings.DATABASE_ROUTERS = routers
    leaf = child_table_rule.leaf
    own_rule = MaskingRule.objects.create(table_name=leaf, column_name="ssn", function_expr="anon.random_string(5)")
    MaskingRule.objects.create(table_name="visits", column_name="zip", function_expr="anon.fake_iban()")
    assert apply_rules([own_rule]) == ([own_rule], [])

    if remove == "disable":
        own_rule.column_name = "region"  # in the same save, as the admin form allows
        own_rule.enabled = False
        own_rule.save()
    else:
        own_rule.delete()

    assert column_label(leaf, "ssn") == "MASKED WITH FUNCTION anon.random_string(8)"
    assert MaskingLog.objects.get(operation="drop").details["covered_by"] == ["visits.ssn"]


def test_removing_a_rule_brings_back_the_mask_of_a_rule_that_spells_the_table_differently(child_table_rule):
    other = MaskingRule.objects.create(
        table_name="public.visits", column_name="ssn", function_expr="anon.random_string(5)"
    )
    assert apply_rules([other]) == ([other], [])

    other.delete()

    for table in ("visits", child_table_rule.leaf):
        assert column_label(table, "ssn") == "MASKED WITH FUNCTION anon.random_string(8)"


def test_removing_a_child_table_rule_leaves_the_mask_of_an_edited_parent_rule(child_table_rule):
    """An edited rule has to be applied again, but until then its old mask is still in place"""
    leaf = child_table_rule.leaf
    own_rule = MaskingRule.objects.create(table_name=leaf, column_name="ssn", function_expr="anon.random_string(5)")
    assert apply_rules([own_rule]) == ([own_rule], [])
    child_table_rule.function_expr = "anon.random_string(9)"
    child_table_rule.save()

    own_rule.delete()

    assert column_label(leaf, "ssn") == "MASKED WITH FUNCTION anon.random_string(9)"


def test_removing_a_child_table_rule_does_not_apply_a_parent_rule_that_was_never_applied(child_table_rule):
    leaf = child_table_rule.leaf
    own_rule = MaskingRule.objects.create(table_name=leaf, column_name="ssn", function_expr="anon.random_string(5)")
    assert apply_rules([own_rule]) == ([own_rule], [])
    call_command("anon_drop", "--table", "visits", stdout=StringIO())  # the parent's rule is no longer applied

    own_rule.delete()

    assert column_label(leaf, "ssn") is None
    child_table_rule.refresh_from_db()
    assert child_table_rule.applied_at is None


def test_child_table_keeps_its_mask_when_the_parent_rule_cannot_take_over(child_table_rule, monkeypatch):
    leaf = child_table_rule.leaf
    own_rule = MaskingRule.objects.create(table_name=leaf, column_name="ssn", function_expr="anon.random_string(5)")
    assert apply_rules([own_rule]) == ([own_rule], [])
    monkeypatch.setattr("django_postgres_anon.models.generate_anonymization_sql", lambda *args: "SELECT 1/0")

    own_rule.delete()

    # The removal is undone with the failed takeover, so the column is never left without a mask
    assert column_label(leaf, "ssn") == "MASKED WITH FUNCTION anon.random_string(5)"
    assert MaskingLog.objects.get(operation="drop").success is False


def test_table_with_two_parents_keeps_the_mask_of_the_other_parent_rule(db):
    with connection.cursor() as cursor:
        cursor.execute('CREATE TABLE "Staff" (ssn text)')
        cursor.execute("CREATE TABLE members (ssn text)")
        cursor.execute('CREATE TABLE staff_members () INHERITS ("Staff", members)')
    rules = [
        MaskingRule.objects.create(table_name=table, column_name="ssn", function_expr=function)
        for table, function in (("Staff", "anon.random_string(5)"), ("members", "anon.random_string(8)"))
    ]
    assert apply_rules(rules) == (rules, [])

    rules[1].delete()

    assert column_label("staff_members", "ssn") == "MASKED WITH FUNCTION anon.random_string(5)"


def test_child_table_with_a_rule_that_is_not_applied_yet_keeps_the_parent_rule_mask(child_table_rule):
    leaf = child_table_rule.leaf
    MaskingRule.objects.create(table_name=leaf, column_name="ssn", function_expr="anon.random_string(5)")

    child_table_rule.delete()

    assert column_label(leaf, "ssn") == "MASKED WITH FUNCTION anon.random_string(8)"


def test_deleting_a_disabled_child_table_rule_keeps_the_parent_rule_mask(child_table_rule):
    """A disabled rule has no label of its own: the one on its column belongs to the parent's rule"""
    disabled = MaskingRule.objects.create(
        table_name=child_table_rule.leaf, column_name="ssn", function_expr="anon.random_string(8)", enabled=False
    )

    disabled.delete()

    assert column_label(child_table_rule.leaf, "ssn") == "MASKED WITH FUNCTION anon.random_string(8)"
    assert not MaskingLog.objects.filter(operation="drop").exists()


def test_rule_is_deleted_and_the_failure_logged_when_its_label_cannot_be_removed(email_rule, monkeypatch):
    monkeypatch.setattr("django_postgres_anon.models.generate_remove_anonymization_sql", lambda *args: "SELECT 1/0")

    email_rule.delete()

    assert not MaskingRule.objects.exists()  # the failed statement did not abort the delete
    log = MaskingLog.objects.get(operation="drop")
    assert not log.success
    assert "division by zero" in log.error_message
    assert column_label("people", "email") is not None


@pytest.mark.parametrize("owns_the_table", [True, False])
@pytest.mark.parametrize(
    ("url", "data"),
    [
        ("", {"action": "disable_selected_rules", "_selected_action": "{pk}"}),
        ("", {"action": "delete_selected", "_selected_action": "{pk}", "post": "yes"}),
        ("{pk}/change/", {"table_name": "people", "column_name": "email", "function_expr": "anon.fake_email()"}),
        ("{pk}/delete/", {"post": "yes"}),
    ],
    ids=["disable action", "delete action", "change form", "delete page"],
)
def test_admin_logs_who_removes_a_mask_and_says_when_it_stays(email_rule, admin_client, url, data, owns_the_table):
    """Only the owner of a table can remove its masks, and the application's database user may not be the owner"""
    if not owns_the_table:
        become_application_user(
            "GRANT ALL ON ALL TABLES IN SCHEMA public TO test_app_user",
            "GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO test_app_user",
        )
    pk = email_rule.pk

    response = admin_client.post(
        f"/admin/django_postgres_anon/maskingrule/{url.format(pk=pk)}",
        {name: value.format(pk=pk) for name, value in data.items()},
        follow=True,
    )

    assert not MaskingRule.objects.filter(pk=pk, enabled=True).exists()
    log = MaskingLog.objects.get(operation="drop")
    assert (log.user, log.success) == (response.context["user"].username, owns_the_table)
    assert (column_label("people", "email") is None) == owns_the_table
    errors = [str(message) for message in response.context["messages"] if message.level == messages.ERROR]
    refused = "❌ Failed to remove the mask of 1 rule(s): people.email: must be owner of relation people"
    assert [error.strip() for error in errors] == ([] if owns_the_table else [refused])


@pytest.mark.parametrize(("action", "signal"), [("disable_selected_rules", pre_save), ("delete_selected", pre_delete)])
def test_admin_action_changes_every_selected_rule_or_none(email_rule, admin_client, action, signal):
    card = MaskingRule.objects.create(table_name="people", column_name="card", function_expr="anon.fake_iban()")
    assert apply_rules([card]) == ([card], [])

    def fail_on_the_second(sender, instance, **kwargs):
        if instance == email_rule:
            raise DatabaseError

    def send():
        data = {"action": action, "_selected_action": [card.pk, email_rule.pk], "post": "yes"}
        admin_client.post("/admin/django_postgres_anon/maskingrule/", data)

    signal.connect(fail_on_the_second, sender=MaskingRule)
    try:
        with pytest.raises(DatabaseError):
            send()
    finally:
        signal.disconnect(fail_on_the_second, sender=MaskingRule)
    assert MaskingRule.objects.filter(enabled=True).count() == 2
    assert None not in (column_label("people", "card"), column_label("people", "email"))

    send()
    assert not MaskingRule.objects.filter(enabled=True).exists()
    assert column_label("people", "card") is column_label("people", "email") is None


def test_disabling_or_deleting_a_rule_that_masks_nothing_logs_nothing(db):
    rule = MaskingRule.objects.create(table_name="missing_table", column_name="x", function_expr="anon.fake_email()")
    rule.mark_applied()

    rule.enabled = False
    rule.save()
    assert MaskingRule.objects.get().applied_at is None
    rule.delete()

    assert not MaskingLog.objects.exists()


CHILD_TABLES = {
    # Two levels of partitions. The leaf is in another schema, so its bare name would not find it
    "partitions": (
        "archive.visits_eu_1",
        "CREATE SCHEMA archive",
        "CREATE TABLE visits (id int, region text, ssn text) PARTITION BY LIST (region)",
        "CREATE TABLE visits_eu PARTITION OF visits FOR VALUES IN ('eu') PARTITION BY RANGE (id)",
        "CREATE TABLE archive.visits_eu_1 PARTITION OF visits_eu FOR VALUES FROM (0) TO (100)",
    ),
    "inheritance": (
        "public.visits_eu_1",
        "CREATE TABLE visits (id int, region text, ssn text)",
        "CREATE TABLE visits_eu_1 (notes text) INHERITS (visits)",
    ),
}


@pytest.fixture(params=CHILD_TABLES)
def child_table_rule(request, db):
    """An applied rule on `visits.ssn`. The only row is stored in a child table, named by the rule's `leaf`"""
    leaf, *statements = CHILD_TABLES[request.param]
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
        cursor.execute(f"INSERT INTO {leaf} (id, region, ssn) VALUES (1, 'eu', 'REAL-SSN')")
    rule = MaskingRule.objects.create(table_name="visits", column_name="ssn", function_expr="anon.random_string(8)")
    _applied, errors = apply_rules([rule])
    assert errors == []
    rule.leaf = leaf
    return rule


def test_rule_on_a_parent_table_masks_its_child_tables(child_table_rule):
    """pg_dump and queries on a partition read the partition's own label, not its parent's"""
    with anonymized_data(), connection.cursor() as cursor:
        cursor.execute(f"SELECT ssn FROM {child_table_rule.leaf}")
        masked = cursor.fetchone()[0]

    assert masked is not None
    assert masked != "REAL-SSN"


def test_rule_that_names_the_database_masks_child_tables(child_table_rule):
    child_table_rule.delete()
    rule = MaskingRule.objects.create(
        table_name=f"{connection.settings_dict['NAME']}.public.visits",
        column_name="ssn",
        function_expr="anon.fake_iban()",
    )

    assert apply_rules([rule]) == ([rule], [])

    assert column_label(child_table_rule.leaf, "ssn") is not None


def test_disabling_a_rule_removes_the_labels_of_child_tables(child_table_rule):
    child_table_rule.enabled = False
    child_table_rule.save()

    assert column_label("visits", "ssn") is None
    assert column_label(child_table_rule.leaf, "ssn") is None


def test_deleting_a_rule_keeps_another_mask_of_a_child_table(child_table_rule):
    leaf = child_table_rule.leaf
    with connection.cursor() as cursor:
        cursor.execute(f"SECURITY LABEL FOR anon ON COLUMN {leaf}.ssn IS 'MASKED WITH VALUE NULL'")

    child_table_rule.delete()

    assert column_label("visits", "ssn") is None
    assert column_label(leaf, "ssn") == "MASKED WITH VALUE NULL"


@pytest.mark.parametrize("column_option", [[], ["--column", "ssn"]])
def test_anon_drop_table_removes_and_reports_the_labels_of_child_tables(child_table_rule, column_option):
    labels = 3 if child_table_rule.leaf.startswith("archive") else 2  # the tables in the tree
    dry_run, real_run = StringIO(), StringIO()

    call_command("anon_drop", "--table", "visits", *column_option, "--dry-run", stdout=dry_run)

    assert dry_run.getvalue().count("Would remove:") == labels
    assert f"Would remove: {child_table_rule.leaf}.ssn" in dry_run.getvalue()
    assert column_label(child_table_rule.leaf, "ssn") is not None

    call_command("anon_drop", "--table", "visits", *column_option, stdout=real_run)

    assert f"Removed {labels} labels, 0 rules" in real_run.getvalue()
    assert column_label("visits", "ssn") is None
    assert column_label(child_table_rule.leaf, "ssn") is None


def test_anon_apply_dry_run_lists_the_labels_of_child_tables(child_table_rule):
    out = StringIO()

    call_command("anon_apply", "--dry-run", stdout=out)

    assert f'Would apply: SECURITY LABEL FOR anon ON COLUMN {child_table_rule.leaf}."ssn"' in out.getvalue()


def test_anon_drop_column_leaves_the_other_columns_of_child_tables(child_table_rule):
    region_rule = MaskingRule.objects.create(
        table_name="visits", column_name="region", function_expr="anon.random_string(2)"
    )
    assert apply_rules([region_rule]) == ([region_rule], [])

    call_command("anon_drop", "--table", "visits", "--column", "ssn", stdout=StringIO())

    assert column_label(child_table_rule.leaf, "ssn") is None
    assert column_label(child_table_rule.leaf, "region") is not None


def test_rule_on_a_parent_table_masks_a_child_table_with_a_dot_in_its_name(db):
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE visits (id int, region text, ssn text) PARTITION BY LIST (region)")
        cursor.execute("""CREATE TABLE "visits_2025.01" PARTITION OF visits FOR VALUES IN ('eu')""")
    rule = MaskingRule.objects.create(table_name="visits", column_name="ssn", function_expr="anon.random_string(8)")

    assert apply_rules([rule]) == ([rule], [])
    assert column_label('"visits_2025.01"', "ssn") is not None

    call_command("anon_drop", "--table", "visits", stdout=StringIO())
    assert column_label('"visits_2025.01"', "ssn") is None


def test_rule_with_an_unusable_table_name_does_not_block_other_rules(email_rule):
    """Applying a rule looks up the table of every rule for the column, which must not fail on one bad name"""
    bad_rule = MaskingRule.objects.create(
        table_name="other_database.public.users", column_name="email", function_expr="anon.fake_email()"
    )
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.email IS NULL")
        # With any child table in the database, PostgreSQL looks the names up even for a table without children
        cursor.execute("CREATE TABLE logs (id int) PARTITION BY RANGE (id)")
        cursor.execute("CREATE TABLE logs_1 PARTITION OF logs FOR VALUES FROM (0) TO (10)")

    applied, errors = apply_rules([bad_rule, email_rule])

    assert applied == [email_rule]
    assert column_label("people", "email") is not None
    assert len(errors) == 1
    assert errors[0].startswith("other_database.public.users.email: ")
    assert not bad_rule.is_masked()
    bad_rule.delete()  # finds no mask to remove


@pytest.mark.parametrize(
    ("table", "column", "enabled"), [("leaf", "ssn", False), ("leaf", "region", True), ("missing_table", "ssn", True)]
)
def test_only_an_enabled_rule_for_the_same_column_keeps_the_parent_rule_out(child_table_rule, table, column, enabled):
    leaf = child_table_rule.leaf
    MaskingRule.objects.create(
        table_name=leaf if table == "leaf" else table,
        column_name=column,
        function_expr="anon.random_string(5)",
        enabled=enabled,
    )
    with connection.cursor() as cursor:
        cursor.execute(f"SECURITY LABEL FOR anon ON COLUMN {leaf}.ssn IS NULL")

    assert apply_rules([child_table_rule]) == ([child_table_rule], [])

    assert column_label(leaf, "ssn") == "MASKED WITH FUNCTION anon.random_string(8)"


@pytest.mark.parametrize("unmask_parent", ["disable", "anon_drop", "apply"])
def test_child_table_with_its_own_rule_keeps_that_rule(child_table_rule, unmask_parent):
    """Before a rule covered child tables, a rule for each partition was the only way to mask them"""
    leaf = child_table_rule.leaf
    own_rule = MaskingRule.objects.create(table_name=leaf, column_name="ssn", function_expr="anon.random_string(5)")
    assert apply_rules([own_rule]) == ([own_rule], [])

    if unmask_parent == "disable":
        child_table_rule.enabled = False
        child_table_rule.save()
    elif unmask_parent == "anon_drop":
        call_command("anon_drop", "--table", "visits", "--remove-data", "--confirm", stdout=StringIO())
    else:
        # The parent's rule is applied after the child's and must not replace its label
        assert apply_rules([child_table_rule]) == ([child_table_rule], [])

    assert column_label(leaf, "ssn") == "MASKED WITH FUNCTION anon.random_string(5)"
    assert (column_label("visits", "ssn") is None) == (unmask_parent != "apply")


@pytest.mark.parametrize(
    ("field", "value"),
    [("function_expr", "anon.partial({col}, 1, '***', 1)"), ("column_name", "card"), ("table_name", "auth_user")],
)
def test_editing_an_applied_rule_makes_it_ready_to_apply_again(email_rule, field, value):
    """Saving a rule doesn't relabel the column, so a new target or function is not applied yet"""
    setattr(email_rule, field, value)
    email_rule.save()

    email_rule.refresh_from_db()
    assert email_rule.applied_at is None
    assert "Ready to Apply" in MaskingRuleAdmin(MaskingRule, None).applied_status(email_rule)

    _applied, errors = apply_rules([email_rule])
    assert errors == []
    email_rule.refresh_from_db()
    assert email_rule.applied_at is not None


def test_editing_notes_keeps_a_rule_applied(email_rule):
    email_rule.notes = "Reviewed"
    email_rule.save()

    email_rule.refresh_from_db()
    assert email_rule.applied_at is not None


def recreate_email_column():
    """Like a migration that drops a column and adds it back: the new column has no label"""
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE people DROP COLUMN email")
        cursor.execute("ALTER TABLE people ADD COLUMN email text")


def test_admin_shows_an_applied_rule_as_not_masked_once_its_label_is_gone(email_rule):
    rule_admin = MaskingRuleAdmin(MaskingRule, None)
    email_rule.applied_at = parse_datetime("2026-01-01T20:00Z")
    with timezone.override("Asia/Kolkata"):
        assert "✅ Applied 2026-01-02 01:30" in rule_admin.applied_status(email_rule)

    recreate_email_column()

    assert "Not masked" in rule_admin.applied_status(email_rule)


def test_admin_shows_the_error_when_it_cannot_check_a_rule(db):
    """The admin's database user may not be allowed into a rule's schema"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA billing")
        cursor.execute("CREATE TABLE billing.customers (ssn text)")
    rule = MaskingRule.objects.create(
        table_name="billing.customers", column_name="ssn", function_expr="anon.random_string(9)"
    )
    assert apply_rules([rule]) == ([rule], [])
    with connection.cursor() as cursor:
        cursor.execute("CREATE ROLE test_web_user")
        cursor.execute(f"GRANT SELECT ON {MaskingRule._meta.db_table} TO test_web_user")
        cursor.execute("SET LOCAL SESSION AUTHORIZATION test_web_user")  # LOCAL: undone with the test's transaction

    status = MaskingRuleAdmin(MaskingRule, None).applied_status(rule)

    assert "permission denied for schema billing" in status
    assert MaskingRule.objects.count() == 1  # the failed check left the transaction usable


def test_column_masked_with_another_function_is_not_masked_by_the_rule(email_rule):
    assert email_rule.is_masked()
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.email IS 'MASKED WITH FUNCTION anon.random_string(5)'")

    assert not email_rule.is_masked()
    assert "Not masked with this rule" in MaskingRuleAdmin(MaskingRule, None).applied_status(email_rule)


@pytest.mark.parametrize("options", [[], ["--remove-data", "--confirm"]])
def test_anon_drop_on_a_child_table_marks_the_parent_rule_as_not_applied(child_table_rule, options):
    """A masked role reads real values from a partition that has no label, whatever its parent's label says"""
    leaf = child_table_rule.leaf
    if options:  # the parent's rule covers the child table again when this one is gone
        MaskingRule.objects.create(table_name=leaf, column_name="ssn", function_expr="anon.random_string(5)")
    assert child_table_rule.is_masked()

    call_command("anon_drop", "--table", leaf, *options, stdout=StringIO())

    assert not child_table_rule.is_masked()
    child_table_rule.refresh_from_db()
    assert child_table_rule.applied_at is None


def test_anon_drop_notices_a_rule_with_a_partition_that_had_no_mask(child_table_rule):
    """As one that was added after the last anon_apply"""
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN visits.ssn IS NULL")

    for options, applied in ((["--dry-run"], True), ([], False)):
        call_command("anon_drop", "--table", child_table_rule.leaf, *options, stdout=StringIO())
        child_table_rule.refresh_from_db()
        assert (child_table_rule.applied_at is not None) == applied


def test_rule_is_not_masked_while_a_new_child_table_has_no_label(child_table_rule):
    partitioned = child_table_rule.leaf.startswith("archive")
    new_child = "PARTITION OF visits FOR VALUES IN ('us')" if partitioned else "() INHERITS (visits)"
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE TABLE visits_new {new_child}")

    assert not child_table_rule.is_masked()
    with pytest.raises(CommandError, match="Validation failed with errors"):
        call_command("anon_validate", stdout=StringIO())

    assert apply_rules([child_table_rule]) == ([child_table_rule], [])
    assert child_table_rule.is_masked()


def test_anon_validate_fails_for_an_applied_rule_whose_label_is_gone(email_rule):
    call_command("anon_validate", stdout=StringIO())  # passes while the column is masked
    recreate_email_column()
    out = StringIO()

    with pytest.raises(CommandError, match="Validation failed with errors"):
        call_command("anon_validate", stdout=out)

    assert "people.email is marked as applied but is not masked" in out.getvalue()


def validation_errors():
    out = StringIO()
    with pytest.raises(CommandError, match="Validation failed with errors"):
        call_command("anon_validate", stdout=out)
    return out.getvalue()


@pytest.mark.parametrize(
    ("column", "function_expr", "error"),
    [
        ("card", "anon.no_such_function()", "function anon.no_such_function() does not exist"),
        ("dob", "anon.hash({col})", "function anon.hash(date) does not exist"),
        # These fail only when a row is read
        ("dob", "anon.partial({col}::text, 1, 'x', 1)", "InvalidDatetimeFormat in a rule's function"),
        ("card", "anon.noise({col}::int, 0.1)", "NumericValueOutOfRange in a rule's function"),
        ("card", "anon.dummy_last_name_locale({col})", "InternalError_ in a rule's function"),
        ("card", "anon.partial(('a' || {col})::regclass::text, 1, 'x', 1)", "UndefinedTable in a rule's function"),
    ],
)
def test_anon_validate_fails_for_a_rule_that_breaks_masked_reads(email_rule, column, function_expr, error):
    """The extension accepts these rules, and then masked users can't read the table"""
    rule = MaskingRule.objects.create(table_name="people", column_name=column, function_expr=function_expr)
    assert apply_rules([rule]) == ([rule], [])

    errors = validation_errors()

    assert f"Masked users cannot read people: {error}" in errors
    assert REAL_CARD not in errors  # the database quotes the value that is not an integer or a locale
    assert ("The log of the database server has the message" in errors) == ("in a rule's function" in error)


def test_anon_validate_warns_about_an_enabled_rule_that_is_not_applied(email_rule):
    """Enabling a rule again does not bring its mask back"""
    for enabled in (False, True):
        email_rule.enabled = enabled
        email_rule.save()
        out = StringIO()
        call_command("anon_validate", stdout=out)  # only warns, because rules are validated before they are applied
        warning = "Not applied, so masked users see real values or the previous mask: people.email. Run anon_apply"
        assert (warning in out.getvalue()) == enabled

    with pytest.raises(CommandError, match="strict mode"):
        call_command("anon_validate", "--strict", stdout=StringIO())


def test_anon_validate_warns_about_masked_groups_that_do_not_exist(email_rule):
    Group.objects.create(name="qa_team")
    out = StringIO()

    call_command("anon_validate", stdout=out)

    assert "MASKED_GROUPS has names that no group has, so they mask nobody: 'analysts'. Create" in out.getvalue()


def test_anon_validate_runs_when_the_user_model_has_no_field_for_groups(email_rule, monkeypatch):
    """Such as a user model with a groups property, which the middleware can use"""
    monkeypatch.setattr("django_postgres_anon.management.commands.anon_validate.get_user_model", lambda: MaskingRule)

    call_command("anon_validate", "--strict", stdout=StringIO())


def test_anon_validate_checks_every_table_and_releases_each_lock(email_rule):
    """A lock kept while the command waits for the next table can deadlock with a migration"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE pets (name text)")
    broken = [
        MaskingRule.objects.create(table_name=table, column_name=column, function_expr="anon.no_such_function()")
        for table, column in (("people", "card"), ("pets", "name"))
    ]
    assert apply_rules(broken) == (broken, [])
    errors = validation_errors()
    assert "Masked users cannot read people" in errors
    assert "Masked users cannot read pets" in errors

    broken[0].delete()
    broken[1].delete()
    with CaptureQueriesContext(connection) as queries:
        call_command("anon_validate", stdout=StringIO())
    statements = [query["sql"] for query in queries]
    read = statements.index('SELECT * FROM "people" LIMIT 1')
    assert statements[read + 1].startswith("ROLLBACK TO SAVEPOINT")


def test_anon_validate_fails_when_masked_users_cannot_find_the_table(email_rule):
    """The search path "$user", public names another schema for the masked role"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA AUTHORIZATION CURRENT_USER")
        cursor.execute("SELECT quote_ident(current_user)")
        cursor.execute(f"ALTER TABLE people SET SCHEMA {cursor.fetchone()[0]}")

    assert 'Masked users cannot read people: relation "people" does not exist' in validation_errors()


def test_anon_validate_fails_for_a_user_that_may_not_switch_to_the_masked_role(email_rule):
    assert create_masked_role(ROLE)
    become_application_user(
        f"GRANT SELECT ON {MaskingRule._meta.db_table}, auth_group TO test_app_user",
        f"GRANT INSERT, SELECT ON {MaskingLog._meta.db_table} TO test_app_user",
        "GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO test_app_user",
    )

    assert "permission denied to set role" in validation_errors()


def test_anon_validate_checks_a_mask_that_outlived_its_rule(email_rule):
    """A user who does not own the table can disable the rule, but the database keeps the mask"""
    rule = MaskingRule.objects.create(table_name="people", column_name="card", function_expr="anon.no_such_function()")
    assert apply_rules([rule]) == ([rule], [])
    MaskingRule.objects.update(enabled=False)  # leaves the masks

    assert "Masked users cannot read people" in validation_errors()


def test_anon_validate_reads_no_table_for_a_disabled_rule(email_rule):
    with connection.cursor() as cursor:
        cursor.execute("CREATE VIEW unreadable AS SELECT id / 0 AS broken FROM people")
    MaskingRule.objects.create(
        table_name="unreadable", column_name="broken", function_expr="anon.fake_email()", enabled=False
    )

    call_command("anon_validate", stdout=StringIO())


def test_anon_validate_fails_while_dynamic_masking_is_off(email_rule):
    disable_dynamic_masking()

    assert "Dynamic masking is not active" in validation_errors()


def test_anon_validate_leaves_no_masked_role_behind(email_rule, settings, caplog, django_capture_on_commit_callbacks):
    role = "test_masked_validate"
    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "DEFAULT_MASKED_ROLE": role}

    with django_capture_on_commit_callbacks(execute=True):
        call_command("anon_validate", stdout=StringIO())
    assert role not in caplog.text

    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
        assert cursor.fetchone() is None


@pytest.mark.parametrize("column_option", [[], ["--column", "email"]])
def test_anon_drop_marks_only_the_rules_it_unmasks_as_not_applied(email_rule, column_option):
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE pets (name text)")
    pet_rule = MaskingRule.objects.create(table_name="pets", column_name="name", function_expr="anon.random_string(4)")
    assert apply_rules([pet_rule]) == ([pet_rule], [])

    call_command("anon_drop", "--table", "people", *column_option, stdout=StringIO())

    email_rule.refresh_from_db()
    pet_rule.refresh_from_db()
    assert email_rule.applied_at is None
    assert pet_rule.applied_at is not None


def test_anon_drop_keeps_reporting_a_mask_that_was_lost_earlier(email_rule):
    """Resetting the rule would make anon_validate pass for a column that is still unmasked"""
    recreate_email_column()
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE pets (name text)")

    call_command("anon_drop", "--table", "pets", stdout=StringIO())

    email_rule.refresh_from_db()
    assert email_rule.applied_at is not None
    with pytest.raises(CommandError, match="Validation failed with errors"):
        call_command("anon_validate", stdout=StringIO())


def test_validate_fix_disables_only_rules_whose_table_or_column_is_gone(email_rule):
    no_table = MaskingRule.objects.create(table_name="missing", column_name="x", function_expr="anon.fake_email()")
    no_column = MaskingRule.objects.create(table_name="people", column_name="gone", function_expr="anon.fake_email()")

    with pytest.raises(CommandError, match="Validation failed with errors"):
        call_command("anon_validate", "--fix", stdout=StringIO())
    call_command("anon_validate", "--fix", stdout=StringIO())  # nothing is left to fix, and disabled rules only warn
    with pytest.raises(CommandError, match="strict mode due to warnings"):
        call_command("anon_validate", "--strict", stdout=StringIO())

    no_table.refresh_from_db()
    no_column.refresh_from_db()
    email_rule.refresh_from_db()
    assert (no_table.enabled, no_column.enabled, email_rule.enabled) == (False, False, True)
    assert column_label("people", "email") is not None
    fixes = [log.details["fixes_applied"] for log in MaskingLog.objects.filter(operation="validate").order_by("pk")]
    assert fixes == [2, 0, 0]


def test_validate_disables_no_rule_without_fix_and_none_whose_column_exists(email_rule):
    gone = MaskingRule.objects.create(table_name="missing", column_name="x", function_expr="anon.fake_email()")
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.email IS NULL")  # email_rule lost its mask

    for options, disabled in (([], []), (["--fix"], [gone])):
        with pytest.raises(CommandError, match="Validation failed with errors"):
            call_command("anon_validate", *options, stdout=StringIO())
        assert list(MaskingRule.objects.filter(enabled=False)) == disabled


def view_warnings(*args):
    out = StringIO()
    call_command("anon_validate", *args, stdout=out)  # warnings fail only with --strict
    return re.findall(r"The view (\S+) can show the masked column (\S+) unmasked", out.getvalue())


def test_anon_validate_warns_about_views_that_show_masked_columns(email_rule):
    """The extension masks a role's reads of tables, not what a view reads on its behalf"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE VIEW people_emails AS SELECT id, email FROM people")
        cursor.execute("CREATE MATERIALIZED VIEW people_emails_copy AS SELECT id, email FROM people")
        cursor.execute("CREATE VIEW emails_report AS SELECT email FROM people_emails")
        cursor.execute("CREATE VIEW people_ids AS SELECT id FROM people")
        # A view's other rules can use the masked column, but show nothing
        cursor.execute("CREATE RULE ids AS ON UPDATE TO people_ids DO INSTEAD UPDATE people SET email = NULL")
    with anonymized_data(ROLE), connection.cursor() as cursor:
        cursor.execute("SELECT email FROM people_emails")
        assert cursor.fetchone()[0] == REAL_EMAIL  # the leak the warning is about

    assert view_warnings() == [
        ("public.people_emails", "public.people.email"),
        ("public.people_emails_copy", "public.people.email"),
    ]
    call_command("anon_validate", "--table", "people", "--strict", stdout=StringIO())  # checks that table's rules alone
    with pytest.raises(CommandError, match="strict mode"):
        call_command("anon_validate", "--strict", stdout=StringIO())

    # A rule for the view's own column masks it. The name in the warning is the rule's table
    view_rules = [
        MaskingRule.objects.create(table_name=view, column_name="email", function_expr="anon.fake_email()")
        for view in ("public.people_emails", "public.people_emails_copy")
    ]
    assert apply_rules(view_rules) == (view_rules, [])
    with anonymized_data(ROLE), connection.cursor() as cursor:
        cursor.execute("SELECT email FROM people_emails")
        assert is_fake_email(cursor.fetchone()[0])

    # A view built on a masked view needs a rule of its own
    assert view_warnings() == [("public.emails_report", "public.people_emails.email")]


@pytest.mark.parametrize(
    ("query", "columns"),
    [
        # The columns that can show the masked email, each of which needs a label
        ("SELECT id, email AS contact, dob AS email FROM people", ["contact"]),
        ("SELECT email, lower(email) AS lowered FROM people", ["email", "lowered"]),
        ("SELECT id, to_jsonb(p) AS doc FROM people p", ["doc"]),
        ("SELECT p AS whole_row FROM people p", ["whole_row"]),
        ("SELECT card AS c FROM people UNION SELECT email FROM people", ["c"]),
        ("WITH p AS (SELECT email AS c FROM people) SELECT c FROM p", ["c"]),
        # Computed, so PostgreSQL does not say that it shows no email
        ("SELECT count(*) AS total FROM people WHERE email IS NOT NULL", ["total"]),
        # These use the email without showing it
        ("SELECT id, card FROM people WHERE email IS NOT NULL ORDER BY email", []),
    ],
)
def test_view_is_listed_until_each_column_that_can_show_a_masked_one_has_a_label(email_rule, query, columns):
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE VIEW report AS {query}")
        for column in columns:
            assert view_warnings() == [("public.report", "public.people.email")]
            cursor.execute(f"SECURITY LABEL FOR anon ON COLUMN report.{column} IS 'NOT MASKED'")

    assert view_warnings() == []


def test_view_warning_tells_masks_from_other_labels(email_rule):
    with connection.cursor() as cursor:
        cursor.execute("CREATE VIEW report AS SELECT dob, card FROM people")
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.dob IS 'NOT MASKED'")
        assert view_warnings() == []

        # A label set by hand can be in lower case
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.card IS 'masked with value NULL'")
        assert view_warnings() == [("public.report", "public.people.card")]


def schema_warnings(command="anon_validate", *args):
    out = StringIO()
    with suppress(CommandError):  # anon_dump warns, but then stops because the test does not commit its masks
        call_command(command, *args, stdout=out)
    return re.findall(r"schema that has the table: (.+?)\. Masked .* values in: (.+?)\. Run", out.getvalue())


def test_warns_about_the_same_column_in_other_schemas(email_rule, tmp_path):
    """A rule without a schema masks the table that the search_path finds, for example that of one tenant"""
    card_rule = MaskingRule.objects.create(
        table_name="people", column_name="card", function_expr="anon.partial({col}, 1, '*', 1)"
    )
    assert apply_rules([card_rule]) == ([card_rule], [])
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.dob IS 'NOT MASKED'")  # masked in no schema
        cursor.execute("CREATE SCHEMA tenant1")
        cursor.execute("CREATE TABLE tenant1.people (LIKE people) PARTITION BY LIST (email)")
        cursor.execute("CREATE SCHEMA tenant2")
        cursor.execute("CREATE MATERIALIZED VIEW tenant2.people AS SELECT * FROM public.people")
        assert schema_warnings() == [("people.card, people.email", "tenant1, tenant2")]
        assert schema_warnings("anon_dump", str(tmp_path / "dump.sql")) == schema_warnings()
        assert schema_warnings("anon_validate", "--table", "people") == []

        cursor.execute("SECURITY LABEL FOR anon ON COLUMN tenant2.people.email IS 'NOT MASKED'")
        assert schema_warnings() == [("people.email", "tenant1"), ("people.card", "tenant1, tenant2")]

        cursor.execute("SET LOCAL search_path = tenant1, public")
        assert apply_rules([email_rule, card_rule]) == ([email_rule, card_rule], [])
        assert schema_warnings() == [("people.card", "tenant2")]


def test_does_not_warn_about_schemas_that_the_masked_role_cannot_use(email_rule):
    assert create_masked_role(ROLE)
    with connection.cursor() as cursor:
        for schema in ("audit", "tenant1"):
            cursor.execute(f"CREATE SCHEMA {schema}")
            cursor.execute(f"CREATE TABLE {schema}.people (LIKE people)")
        cursor.execute(f"REVOKE pg_read_all_data FROM {ROLE}")
        cursor.execute(f"GRANT USAGE ON SCHEMA tenant1 TO {ROLE}")

    assert schema_warnings() == [("people.email", "tenant1")]

    # Masked only in the closed schema: the masked role skips that one and reads public.people
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.email IS NULL")
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN audit.people.email IS 'MASKED WITH VALUE NULL'")
    assert schema_warnings() == [("people.email", "public, tenant1")]


def test_counts_a_partition_in_another_schema_as_its_table(db):
    """Each tenant can have other partitions"""
    rule = MaskingRule.objects.create(table_name="events", column_name="email", function_expr="anon.fake_email()")
    with connection.cursor() as cursor:
        for schema in ("public", "tenant1"):
            cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            cursor.execute(f"CREATE TABLE {schema}.events (email text) PARTITION BY LIST (email)")
            cursor.execute(f"CREATE TABLE {schema}.events_{schema} PARTITION OF {schema}.events DEFAULT")
        assert apply_rules([rule]) == ([rule], [])
        assert schema_warnings() == [("events.email", "tenant1")]

        mask = "MASKED WITH FUNCTION anon.fake_email()"
        cursor.execute(f"SECURITY LABEL FOR anon ON COLUMN tenant1.events.email IS '{mask}'")
        assert schema_warnings() == [("events.email", "tenant1")]

        # With one schema, the check of the rule itself reports the partition that has no mask
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN events_public.email IS NULL")
        cursor.execute("DROP SCHEMA tenant1 CASCADE")
        assert schema_warnings() == []


def test_rule_on_a_materialized_view_passes_validation(email_rule, settings):
    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ENABLED": False}  # MASKED_GROUPS then needs no groups
    with connection.cursor() as cursor:
        cursor.execute("CREATE MATERIALIZED VIEW people_copy AS SELECT id, email FROM people")
    rule = MaskingRule.objects.create(table_name="people_copy", column_name="email", function_expr="anon.fake_email()")
    assert apply_rules([rule]) == ([rule], [])

    call_command("anon_validate", "--strict", stdout=StringIO())


def test_validate_fix_keeps_valid_schema_qualified_rules(db):
    """--fix must not disable (and so unmask) a rule whose table lives in another schema"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA billing")
        cursor.execute("CREATE TABLE billing.customers (ssn text)")
    rule = MaskingRule.objects.create(
        table_name="billing.customers", column_name="ssn", function_expr="anon.fake_email()"
    )
    apply_rules([rule])

    call_command("anon_validate", "--fix", stdout=StringIO())

    rule.refresh_from_db()
    assert rule.enabled
    assert column_label("billing.customers", "ssn") is not None


def test_validate_fix_keeps_rules_for_tables_later_in_the_search_path(email_rule):
    """--fix must find columns wherever the search_path finds the table, as django-tenants sets it"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA tenant1")
        cursor.execute("SET LOCAL search_path = tenant1, public")

    call_command("anon_validate", "--table", "people", "--fix", stdout=StringIO())

    email_rule.refresh_from_db()
    assert email_rule.enabled
    assert column_label("people", "email") is not None


# Presets


@pytest.mark.parametrize("preset", get_available_presets())
def test_preset_functions_exist_in_the_extension(db, preset):
    with open(get_preset_path(preset)) as f:
        rules = yaml.safe_load(f)

    with connection.cursor() as cursor:
        for rule in rules:
            assert validate_function_syntax(rule["function"]), rule
            # noise() takes a number; every other {col} argument is text
            column = "NULL::numeric" if rule["function"].startswith("anon.noise") else "NULL::text"
            cursor.execute(f"SELECT {rule['function'].replace('{col}', column)}")
            # These take far longer per row than their anon.dummy_*() versions, and fake_iban() has none
            assert not re.search(r"anon\.(lorem_ipsum|fake_(?!iban))", rule["function"]), rule


@pytest.mark.parametrize("preset", ["django_auth", "social_media"])
def test_presets_do_not_repeat_usernames(db, preset):
    """The column is unique, so a dump with the same name twice cannot be restored"""
    with open(get_preset_path(preset)) as f:
        function = next(rule["function"] for rule in yaml.safe_load(f) if rule["column"] == "username")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT count(DISTINCT {function}) FROM generate_series(1, 10000)")
        assert cursor.fetchone()[0] == 10000


# Commands


def test_anon_init_enables_dynamic_masking_for_new_connections(db):
    with connection.cursor() as cursor:
        database = connection.settings_dict["NAME"]
        cursor.execute(f'ALTER DATABASE "{database}" RESET anon.transparent_dynamic_masking')  # undone with the test

        call_command("anon_init", verbosity=0)

        cursor.execute(
            """
            SELECT setconfig FROM pg_db_role_setting
            WHERE setrole = 0 AND setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())
            """
        )
        assert "anon.transparent_dynamic_masking=on" in cursor.fetchone()[0]


def test_nothing_runs_masked_on_a_server_without_the_anon_library(db):
    """ALTER DATABASE would store the setting there, but nothing reads it and masked roles see real data"""
    with connection.cursor() as cursor:
        # A temporary view comes before the system view of the same name
        cursor.execute(
            "CREATE TEMP VIEW pg_settings AS SELECT * FROM pg_catalog.pg_settings WHERE name NOT LIKE 'anon.%'"
        )

    with pytest.raises(CommandError, match="The anon library is not loaded"):
        call_command("anon_init", stdout=StringIO())
    assert MaskingLog.objects.get(operation="init").success is False
    with pytest.raises(AnonymizationError, match="Dynamic masking is not active"), anonymized_data(ROLE):
        pass
    out = StringIO()
    call_command("anon_status", stdout=out)
    assert "Dynamic masking: Off. Run anon_init\nPrivacy by default: unknown\n" in out.getvalue()


def test_anon_init_fails_when_only_its_own_connection_has_the_library(db):
    """CREATE EXTENSION loads the library, but not for other connections, and masking stays off for them"""
    with connection.cursor() as cursor:
        cursor.execute("DROP EXTENSION anon CASCADE")
        cursor.execute(
            """
            CREATE TEMP VIEW pg_settings AS SELECT * FROM pg_catalog.pg_settings
            WHERE name NOT LIKE 'anon.%' OR EXISTS (SELECT FROM pg_extension WHERE extname = 'anon')
            """
        )

    with pytest.raises(CommandError, match="The anon library is not loaded"):
        call_command("anon_init", stdout=StringIO())


def test_anon_init_initializes_an_installed_extension(email_rule):
    """A database created from a template with the extension (like template1 in the official image) has no fake data"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT anon.reset()")  # TRUNCATEs the fake data, which the test's rollback restores
    out = StringIO()

    call_command("anon_init", stdout=out)

    assert "initialized successfully" in out.getvalue()
    with anonymized_data(ROLE):
        assert is_fake_email(read())


def test_commands_report_masks_that_return_null_until_the_extension_is_initialized(email_rule, tmp_path):
    """Without anon.init(), anon.fake_email() masks every value with NULL, which a NOT NULL column can't restore"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT anon.reset()")  # as above
    message = "people.email: anon.fake_email() needs the data that anon.init() loads"

    out = StringIO()
    with pytest.raises(CommandError, match="Validation failed with errors"):
        call_command("anon_validate", stdout=out)
    assert message in out.getvalue()

    with pytest.raises(CommandError, match=re.escape(message)):
        call_command("anon_dump", str(tmp_path / "dump.sql"), stdout=StringIO())
    assert not (tmp_path / "dump.sql").exists()

    out = StringIO()
    call_command("anon_apply", stdout=out)
    assert message in out.getvalue()


@pytest.mark.parametrize(
    ("function_expr", "enabled", "reported"),
    [
        ("anon.pseudo_email({col})", True, True),  # returns NULL without the data
        ("anon.seeded_email({col})", True, True),  # fails without the data
        ("anon.lorem_ipsum()", True, True),
        ("anon.pseudo_xor({col})", True, False),  # needs no data
        ("anon.seeded_street_name({col})", True, False),
        ("anon.fake_email_for_staff()", True, False),  # a function of the project's own
        ("anon.fake_email()", False, False),  # a disabled rule masks nothing
    ],
)
def test_only_enabled_rules_whose_mask_needs_the_fake_data_are_reported(email_rule, function_expr, enabled, reported):
    email_rule.function_expr = function_expr
    email_rule.enabled = enabled
    email_rule.save()
    with connection.cursor() as cursor:
        cursor.execute("SELECT anon.reset()")
    out = StringIO()

    if reported:
        with pytest.raises(CommandError, match="Validation failed with errors"):
            call_command("anon_validate", stdout=out)
    else:
        call_command("anon_validate", stdout=out)

    assert ("needs the data that anon.init() loads" in out.getvalue()) == reported


def test_admin_apply_action_warns_about_masks_that_need_the_fake_data(email_rule, request_from_admin):
    with connection.cursor() as cursor:
        cursor.execute("SELECT anon.reset()")
    MaskingRuleAdmin(MaskingRule, None).apply_rules_to_database(request_from_admin, MaskingRule.objects.all())

    assert any("needs the data that anon.init() loads" in str(message) for message in request_from_admin._messages)


def test_masks_that_need_no_fake_data_pass_validation_before_initialization(email_rule):
    email_rule.function_expr = "anon.random_string(8)"
    email_rule.save()
    with connection.cursor() as cursor:
        cursor.execute("SELECT anon.reset()")
    out = StringIO()

    call_command("anon_validate", stdout=out)
    call_command("anon_apply", stdout=out)

    assert "anon.init()" not in out.getvalue()


def test_labels_of_the_extension_do_not_count_as_masked_columns(email_rule):
    """Releases 3.3 label columns of pg_stats, which hides the real values it samples. Removing those labels shows them"""
    with connection.cursor() as cursor:
        # Written as a row, because release 3.4 refuses such a label in SECURITY LABEL
        cursor.execute(
            """
            INSERT INTO pg_seclabel (objoid, classoid, objsubid, provider, label)
            SELECT attrelid, 'pg_class'::regclass, attnum, 'anon', 'MASKED WITH VALUE NULL'
            FROM pg_attribute WHERE attrelid = 'pg_stats'::regclass AND attname = 'most_common_vals'
            AND NOT EXISTS (SELECT FROM pg_seclabel WHERE objoid = attrelid AND objsubid = attnum AND provider = 'anon')
            """
        )
    status = StringIO()
    call_command("anon_status", stdout=status)

    call_command("anon_drop", "--confirm", stdout=StringIO())

    assert "Masked columns: 1\n" in status.getvalue()
    assert column_label("people", "email") is None
    assert column_label("pg_stats", "most_common_vals") is not None


def test_anon_status_counts_masked_roles_set_up_outside_django(db):
    """The production guide sets the role up in SQL, which leaves no MaskedRole record"""

    def masked_role_count():
        out = StringIO()
        call_command("anon_status", stdout=out)
        return int(re.search(r"Masked roles: (\d+)", out.getvalue()).group(1))

    before = masked_role_count()
    with connection.cursor() as cursor:
        cursor.execute("CREATE ROLE test_role_made_in_sql")
        cursor.execute("SECURITY LABEL FOR anon ON ROLE test_role_made_in_sql IS ' masked '")

    assert masked_role_count() == before + 1
    out = StringIO()
    call_command("anon_status", stdout=out)
    # Roles belong to the whole server, so the names tell this application's role from others
    assert re.search(r"Masked roles: \d+ \(.*test_role_made_in_sql.*\)", out.getvalue())


def test_anon_drop_removes_exactly_the_masked_columns(email_rule):
    with connection.cursor() as cursor:
        # A same-named table in another schema used to make the label query fail
        cursor.execute("CREATE SCHEMA other_schema")
        cursor.execute("CREATE TABLE other_schema.people (email text)")
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.card IS 'masked with value NULL'")
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN people.dob IS 'NOT MASKED'")  # no rule could put it back
    out = StringIO()
    call_command("anon_status", stdout=out)
    assert "Masked columns: 2\n" in out.getvalue()

    call_command("anon_drop", "--table", "people", "--confirm", stdout=out)

    assert "Removed 2 labels, 0 rules" in out.getvalue()
    assert [column_label("people", column) for column in ("email", "card", "dob")] == [None, None, "NOT MASKED"]


def test_anon_drop_changes_nothing_when_the_extension_cannot_be_dropped(email_rule):
    """The labels and rules go first, so a refused drop would leave every column unmasked behind an error"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE VIEW masked_emails AS SELECT anon.partial_email(email) AS email FROM people")

    with pytest.raises(CommandError) as excinfo:
        call_command("anon_drop", "--remove-extension", "--remove-data", "--confirm", stdout=StringIO())

    assert "nothing was changed" in str(excinfo.value)
    assert "view masked_emails depends on" in str(excinfo.value)
    assert column_label("people", "email") is not None
    assert MaskingRule.objects.filter(pk=email_rule.pk, applied_at__isnull=False).exists()
    assert MaskingLog.objects.get(operation="drop").success is False


def test_anon_drop_finds_labels_outside_the_public_schema(db):
    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA billing")
        cursor.execute("CREATE TABLE billing.customers (ssn text)")
    apply_rules(
        [
            MaskingRule.objects.create(
                table_name="billing.customers", column_name="ssn", function_expr="anon.random_string(9)"
            )
        ]
    )

    call_command("anon_drop", "--confirm", stdout=StringIO())

    assert column_label("billing.customers", "ssn") is None


def without_the_role(args):
    """The arguments of psql or pg_dump, with a connection string that has no role in its startup options"""
    return [*args[:-1], re.sub(r" -c role=\w+", "", args[-1])]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", [list, without_the_role], ids=["as is", "role lost after the check"])
def test_anon_dump_writes_masked_data(tmp_path, monkeypatch, change):
    """Also when pg_dump's connection starts with another role than the one checked, as a login trigger can set it"""
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: run(change(args) if args[0] == "pg_dump" else args, **kw))
    # The options in a libpq service file replace those in PGOPTIONS, and must not replace the masked role
    (tmp_path / "services").write_text("[dump]\noptions=-c statement_timeout=60000\n")
    monkeypatch.setenv("PGSERVICEFILE", str(tmp_path / "services"))
    monkeypatch.setenv("PGSERVICE", "dump")
    create_people_table()
    output = tmp_path / "dump.sql"

    try:
        call_command("anon_dump", str(output), "--tables", "auth_group", "people", verbosity=0)
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE people")

    dump = output.read_text()
    assert MaskingLog.objects.get(operation="dump").success is True
    assert "COPY public.people" in dump
    assert REAL_EMAIL not in dump
    assert REAL_CARD in dump  # unmasked columns are dumped as-is
    email = dump.split("COPY public.people (id, email, dob, card) FROM stdin;\n")[1].split("\t")[1]
    assert is_fake_email(email)


@pytest.mark.django_db(transaction=True)
def test_anon_dump_connects_as_django_does(tmp_path, monkeypatch):
    """With its startup options and SSL settings, and as a role whose name needs escaping"""
    run, calls = subprocess.run, []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append((args, kw)) or run(args, **kw))
    monkeypatch.setitem(connection.settings_dict, "OPTIONS", {"sslmode": "prefer", "options": "-c app.tenant_id=7"})
    connection.close()  # to connect again with these options
    create_people_table()

    try:
        call_command(
            "anon_dump", str(tmp_path / "dump.sql"), "--tables=people", "--masked-role=test masked role", verbosity=0
        )
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE people")
        connection.close()

    assert REAL_EMAIL not in (tmp_path / "dump.sql").read_text()
    psql, pg_dump = [call for call in calls if call[0][-1].startswith("host=")]
    assert psql[0][-1] == pg_dump[0][-1]
    assert r"-c app.tenant_id=7 -c client_min_messages=error -c role=test\\ masked\\ role'" in pg_dump[0][-1]
    assert pg_dump[1]["env"]["PGSSLMODE"] == "prefer"
    assert pg_dump[1]["env"]["LC_ALL"] == "C"  # otherwise its errors can be in another language
    assert psql[1]["errors"] == pg_dump[1]["errors"] == "replace"  # the database can have another encoding


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("change", "error"),
    [
        # PgBouncer refuses the connection. A server does that for a role that does not exist
        (lambda args: [*args[:-1], args[-1].replace(ROLE, "no_such_role")], 'role "no_such_role" does not exist'),
        # PgBouncer with ignore_startup_parameters = options
        (without_the_role, "read real data. If HOST and PORT are those of a connection pooler"),
        (
            # The same, on a pooled connection that still has the role from another client
            lambda args: [*args[:-3], "--command", f"SET ROLE {ROLE}", *without_the_role(args)[-3:]],
            "read real data. If HOST and PORT are those of a connection pooler",
        ),
        (
            # Dynamic masking is on in Django's connection only, for example through a connection_created receiver
            lambda args: [
                *args[:-1],
                args[-1].replace(" -c role=", " -c anon.transparent_dynamic_masking=off -c role="),
            ],
            "dynamic masking is off in new connections. Run `python manage.py anon_init`",
        ),
    ],
    ids=["refused", "options ignored", "leftover role", "masking off"],
)
def test_anon_dump_refuses_when_its_own_connection_is_not_masked(tmp_path, monkeypatch, change, error):
    """pg_dump opens a new connection. Behind a pooler, its queries can run as the real user"""
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: run(change(args) if args[0] == "psql" else args, **kw))
    create_people_table()
    output = tmp_path / "dump.sql"

    try:
        with pytest.raises(CommandError, match=re.escape(error)):
            call_command("anon_dump", str(output), stdout=StringIO())
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE people")

    assert not output.exists()
    log = MaskingLog.objects.get(operation="dump")
    assert not log.success
    assert error in log.error_message


@pytest.mark.django_db(transaction=True)
def test_anon_dump_hides_the_real_value_that_a_mask_fails_on(tmp_path):
    """Also when the value has more than one line, and the words of the error about a lost connection"""
    rule = create_people_table()
    rule.function_expr = "anon.noise({col}::bigint, 0.2)"
    rule.save()
    with connection.cursor() as cursor:
        cursor.execute(r"UPDATE people SET email = E'PQgetCopyData() failed\n' || email")

    try:
        with pytest.raises(CommandError) as excinfo:
            call_command("anon_dump", str(tmp_path / "dump.sql"), stdout=StringIO())
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE people")

    for message in (str(excinfo.value), MaskingLog.objects.get(operation="dump").error_message):
        assert "Error message from server: not shown, because it can quote a real value" in message
        assert "ommand was: COPY public.people " in message
        assert "alice" not in message


def test_anon_dump_fails_without_pg_dump(email_rule, monkeypatch):
    monkeypatch.setenv("PATH", "")
    out = StringIO()

    with pytest.raises(CommandError, match="No such file or directory: 'pg_dump'"):
        call_command("anon_dump", "dump.sql", stdout=out)

    assert "Applying" not in out.getvalue()
    assert not MaskingLog.objects.get(operation="dump").success


def test_anon_dump_says_when_it_loses_the_connection(email_rule, monkeypatch):
    """pg_dump prints this error with the same words as one that can quote a real value"""
    error = "PQgetCopyData() failed.\npg_dump: detail: Error message from server: server closed the connection"
    monkeypatch.setattr(
        "django_postgres_anon.management.commands.anon_dump.Command._masked_connection", lambda *args: ([], {})
    )
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", error))

    with pytest.raises(CommandError, match="server closed the connection"):
        call_command("anon_dump", "dump.sql", stdout=StringIO())


@pytest.mark.django_db(transaction=True)
def test_anon_dump_refuses_while_the_masks_are_not_committed(tmp_path):
    assert create_masked_role(ROLE)

    with pytest.raises(CommandError, match="Run anon_dump outside of a transaction"), transaction.atomic():
        create_people_table()
        call_command("anon_dump", str(tmp_path / "dump.sql"), stdout=StringIO())
        transaction.set_rollback(True)  # the command did not stop: leave no table behind for the next run

    assert not (tmp_path / "dump.sql").exists()


def test_anon_dump_refuses_while_dynamic_masking_is_off(email_rule, tmp_path):
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL anon.transparent_dynamic_masking TO off")

    with pytest.raises(CommandError, match="Dynamic masking is not active"):
        call_command("anon_dump", str(tmp_path / "dump.sql"), stdout=StringIO())


@pytest.mark.django_db(transaction=True)
def test_anon_dump_loads_partitions_through_their_parent(tmp_path):
    """A masked partition key no longer fits the partition its row came from, so restoring into it fails"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE events (id int, happened date) PARTITION BY RANGE (happened)")
        cursor.execute("CREATE TABLE events_2025 PARTITION OF events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01')")
        cursor.execute("CREATE TABLE events_2026 PARTITION OF events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')")
        cursor.execute("INSERT INTO events VALUES (1, '2025-06-01')")
    MaskingRule.objects.create(
        table_name="events",
        column_name="happened",
        function_expr="anon.random_date_between('2026-03-01', '2026-03-31')",
    )
    output = tmp_path / "dump.sql"

    try:
        call_command("anon_dump", str(output), "--tables", "events", verbosity=0)
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE events")

    dump = output.read_text()
    assert "2025-06-01" not in dump
    assert "\n1\t2026-03-" in dump
    assert "COPY public.events (id, happened) FROM stdin;" in dump
    assert "COPY public.events_2025" not in dump


@pytest.mark.parametrize(
    ("name", "tables"),
    [
        ("Secrets", ['public."Secrets"']),
        ("Tenant.Secrets", ['"Tenant"."Secrets"']),
        ("*.Secre?s", ['"Tenant"."Secrets"', 'public."Secrets"']),
        ("people", ['"Tenant".guests', "public.people"]),  # with its child table
        ("p*", ['"Tenant".guests', "public.people", "public.people_id_seq"]),  # without pg_class and the like
    ],
)
def test_anon_dump_finds_tables_by_name_and_pattern(email_rule, name, tables):
    with connection.cursor() as cursor:
        cursor.execute('CREATE SCHEMA "Tenant"')
        cursor.execute('CREATE TABLE "Tenant".guests () INHERITS (people)')
        cursor.execute('CREATE TABLE "Tenant"."Secrets" (value text)')
        cursor.execute('CREATE TABLE "Secrets" (value text)')

    assert sorted(matching_tables(name)) == tables


@pytest.mark.parametrize(
    ("option", "name"),
    [
        ("--exclude-tables", "poeple"),  # pg_dump ignores it, and writes the rows that were to stay out
        ("--exclude-tables", "peopl_"),  # only * and ? are wildcards
        ("--tables", "pg_catalog.pg_auth*"),  # pg_dump writes the password hashes of the database users
    ],
)
def test_anon_dump_refuses_names_that_match_no_table_of_the_project(email_rule, tmp_path, option, name):
    # The second option adds to the first, as in pg_dump
    names = [option, "people", name, option, "people"]

    with pytest.raises(CommandError, match=re.escape(f"No table matches '{name}'")):
        call_command("anon_dump", str(tmp_path / "dump.sql"), *names, stdout=StringIO())

    assert name in MaskingLog.objects.get(operation="dump").error_message


@pytest.mark.django_db(transaction=True)
def test_anon_load_yaml_is_all_or_nothing(tmp_path):
    """A load that fails part way must not leave existing rules disabled and their columns unmasked"""
    email_rule = create_people_table()
    yaml_file = tmp_path / "rules.yaml"
    yaml_file.write_text(
        yaml.dump(
            [
                {"table": "people", "column": "card", "function": "anon.random_string(4)"},
                # Longer than MaskingRule.column_name allows, so saving this rule fails
                {"table": "people", "column": "x" * 200, "function": "anon.random_string(4)"},
            ]
        )
    )

    try:
        with pytest.raises(CommandError, match="value too long"):
            call_command("anon_load_yaml", str(yaml_file), "--disable-existing", stdout=StringIO())

        email_rule.refresh_from_db()
        assert email_rule.enabled
        assert column_label("people", "email") is not None
        assert list(MaskingRule.objects.all()) == [email_rule]
        assert not MaskingPreset.objects.exists()
        assert MaskingLog.objects.get(operation="load_yaml").success is False
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE people")


@pytest.mark.django_db(transaction=True)
def test_anon_dump_leaves_out_logins_logs_rules_and_large_objects(tmp_path, monkeypatch):
    call_command("anon_load_yaml", "django_auth", stdout=StringIO())
    # Whoever knows the salt can find the value behind a hash by hashing guesses
    salted = "anon.digest({col}, 'salt_of_the_rule', 'sha256')"
    assert MaskingRule.objects.filter(column_name="last_name", enabled=True).update(function_expr=salted)
    user = User.objects.create_user("dump_user", password="correct horse battery staple")
    client = Client()
    client.force_login(user)
    LogEntry.objects.create(user=user, object_repr=REAL_EMAIL, action_flag=ADDITION)
    login_tables = [
        "django_session",
        "usersessions_usersession",
        "authtoken_token",
        "token_blacklist_outstandingtoken",
        "token_blacklist_blacklistedtoken",
        "oauth2_provider_accesstoken",
        "oauth2_provider_refreshtoken",
    ]
    with connection.cursor() as cursor:
        # A schema that is not on the search_path, as django-tenants has one for each tenant
        cursor.execute("CREATE SCHEMA tenant")
        for table in login_tables:
            cursor.execute(f"CREATE TABLE tenant.{table} AS SELECT 'live_login' AS token")
        cursor.execute("CREATE TABLE tenant.logins_2026 () INHERITS (tenant.django_session)")
        cursor.execute("INSERT INTO tenant.logins_2026 VALUES ('live_login')")
        cursor.execute("CREATE TABLE tenant.\"Schlüssel\" AS SELECT 'excluded_key' AS key")
        # The extension cannot mask it. The masked role may read it from PostgreSQL 19 on, and before that the dump failed
        cursor.execute("SELECT lo_from_bytea(0, 'uploaded file')")
        large_object = cursor.fetchone()[0]
    output = tmp_path / "dump.sql"
    monkeypatch.setenv("PGCLIENTENCODING", "LATIN1")  # pg_dump would read the name of the excluded table as Latin 1

    try:
        call_command("anon_dump", str(output), "--exclude-tables", "tenant.Schlüssel", verbosity=0)
    finally:
        call_command("anon_drop", "--table", "auth_user", stdout=StringIO())
        with connection.cursor() as cursor:
            cursor.execute("DROP SCHEMA tenant CASCADE")
            cursor.execute("SELECT lo_unlink(%s)", [large_object])

    dump = output.read_text()
    assert "COPY public.auth_user" in dump
    assert "CREATE TABLE public.django_session" in dump
    assert "CREATE EXTENSION" not in dump
    assert user.password not in dump
    assert client.session.session_key not in dump
    for table in login_tables:
        assert f"CREATE TABLE tenant.{table}" in dump
    assert "live_login" not in dump
    assert "excluded_key" not in dump
    assert REAL_EMAIL not in dump
    assert "CREATE TABLE public.django_postgres_anon_maskinglog" in dump
    assert "COPY public.django_postgres_anon_" not in dump
    assert "salt_of_the_rule" not in dump
    assert b"uploaded file".hex() not in dump
