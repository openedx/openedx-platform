"""Tests for the v2 retirement records."""

from datetime import UTC, datetime, timedelta
from itertools import product

import ddt
import pytest
from django.conf import settings
from django.contrib.auth.models import Permission, User  # pylint: disable=imported-auth-user
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from edx_rest_framework_extensions.errors import error_type_uri
from rest_framework.fields import DateTimeField
from rest_framework.test import APITestCase
from rest_framework.views import APIView

from common.djangoapps.student.models import UserProfile
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.lang_pref import LANGUAGE_KEY
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.user_api.accounts.tests.retirement_helpers import create_retirement_status
from openedx.core.djangoapps.user_api.models import (
    RetirementState,
    UserPreference,
    UserRetirementRequest,
    UserRetirementStatus,
)
from openedx.core.djangolib.testing.utils import skip_unless_lms

from ..views import RetirementViewSet

PASSWORD = "password"
SCHEMES = ("session", "jwt")
ALLOWED_CALLERS = ("worker", "superuser", "permitted_staff")
REFUSED_CALLERS = ("subject", "learner", "staff", "permitted_learner")


class _RetirementTestCase(APITestCase):
    """The callers and the one retirement record every retirement test starts from."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.states = {
            name: RetirementState.objects.create(
                state_name=name, state_execution_order=order, required=required, is_dead_end_state=False,
            )
            for name, order, required in (("PENDING", 1, True), ("LOCKING_ACCOUNT", 20, False))
        }
        cls.worker, cls.learner = (UserFactory(username=name, password=PASSWORD) for name in ("worker", "learner"))
        cls.superuser = UserFactory(username="superuser", password=PASSWORD, is_superuser=True)
        cls.staff = UserFactory(username="staff", password=PASSWORD, is_staff=True)
        cls.permitted_staff = UserFactory(username="permitted_staff", password=PASSWORD, is_staff=True)
        cls.permitted_learner = UserFactory(username="permitted_learner", password=PASSWORD)
        permission = Permission.objects.get(
            content_type__app_label="user_api", codename="add_userretirementrequest",
        )
        for user in (cls.permitted_staff, cls.permitted_learner):
            user.user_permissions.add(permission)
        cls.subject = UserFactory(username="subject.a", password=PASSWORD)
        cls.record = create_retirement_status(cls.subject)
        cls.record.current_state = cls.states["LOCKING_ACCOUNT"]
        cls.record.save()

    def login(self, user):
        """Continue with a session of ``user``."""
        assert self.client.login(username=user.username, password=PASSWORD)

    def get_as(self, caller, scheme, url, params=None):
        """Request ``url`` as ``caller``, authenticated as ``scheme`` says."""
        user = getattr(self, caller)
        if scheme == "session":
            self.login(user)
            return self.client.get(url, params)
        return self.client.get(url, params, HTTP_AUTHORIZATION=f"JWT {create_jwt_for_user(user)}")

    def stored_record(self, record):
        """Return the body this record is expected to be answered with, from the stored rows."""
        record = UserRetirementStatus.objects.get(id=record.id)
        profile = UserProfile.objects.filter(user=record.user).values("id", "name").first()
        moment = DateTimeField().to_representation
        return {
            "id": record.id,
            "user": {
                "id": record.user.id,
                "username": record.user.username,
                "email": record.user.email,
                "profile": profile,
            },
            "original_username": record.original_username,
            "original_email": record.original_email,
            "original_name": record.original_name,
            "retired_username": record.retired_username,
            "retired_email": record.retired_email,
            "current_state": record.current_state.state_name,
            "last_state": record.last_state.state_name,
            "created": moment(record.created),
            "modified": moment(record.modified),
        }

    def hash_account_name(self, record):
        """Store the record's account under its hashed name, as the erasure of its data does."""
        User.objects.filter(id=record.user_id).update(username=record.retired_username)

    def give_the_freed_name_to_a_new_account(self):
        """
        Retire the subject's name and let a second account hold it, as older data can.

        Registration now refuses a retired name, so the name is written past that check.
        """
        self.hash_account_name(self.record)
        newcomer = UserFactory(username="newcomer")
        User.objects.filter(id=newcomer.id).update(username="subject.a")
        return User.objects.get(id=newcomer.id)

    def assert_problem(self, response, status, slug):
        """Assert an error envelope of this status and type."""
        assert response.status_code == status
        body = response.json()
        assert body["status"] == status
        assert body["type"] == error_type_uri(slug)



@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementReadTests(_RetirementTestCase):
    """Behaviour of GET /api/user/v2/retirements/{username}/."""

    def url(self, username="subject.a"):
        """Return the address of the retirement record under this name."""
        return f"/api/user/v2/retirements/{username}/"

    def v1_url(self, username="subject.a"):
        """Return the v1 address of the same record."""
        return f"/api/user/v1/accounts/{username}/retirement_status/"

    def read(self, username="subject.a", caller="worker", scheme="jwt"):
        """Read the record under ``username`` as ``caller``, authenticated as ``scheme`` says."""
        return self.get_as(caller, scheme, self.url(username))

    @ddt.data(*product(SCHEMES, ALLOWED_CALLERS))
    @ddt.unpack
    def test_callers_allowed_to_retire_accounts_read_the_record(self, scheme, caller):
        response = self.read(caller=caller, scheme=scheme)
        assert response.status_code == 200
        assert response.json() == self.stored_record(self.record)

    @ddt.data(*product(SCHEMES, REFUSED_CALLERS))
    @ddt.unpack
    def test_other_callers_are_refused_whether_or_not_the_record_exists(self, scheme, caller):
        for name in ("subject.a", "ghost"):
            self.assert_problem(self.read(name, caller=caller, scheme=scheme), 403, "authz")

    def test_requires_a_signed_in_caller(self):
        self.assert_problem(self.client.get(self.url()), 401, "authn")

    def test_a_token_that_cannot_be_verified_is_refused(self):
        response = self.client.get(self.url(), HTTP_AUTHORIZATION="JWT not-a-token")
        assert response.status_code == 401

    @ddt.data((False, 200), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        assert self.client.get(self.url(), HTTP_AUTHORIZATION=f"JWT {token}").status_code == expected

    def test_authentication_is_the_platform_default(self):
        # The one production caller, the retirement driver, sends a service user's JWT.
        # SessionAuthenticationAllowInactiveUser, which the account views declare, would
        # newly admit an inactive superuser's browser session to the pipeline that erases
        # data. That allowance is for account owners still confirming their email, which
        # has no counterpart on a surface only operators reach.
        assert RetirementViewSet.authentication_classes is APIView.authentication_classes

    def test_an_inactive_superusers_session_is_refused_as_on_v1(self):
        self.login(self.superuser)
        User.objects.filter(id=self.superuser.id).update(is_active=False)
        assert self.client.get(self.v1_url()).status_code == 401
        assert self.client.get(self.url()).status_code == 401

    def test_the_record_is_v1s_with_each_step_given_by_name(self):
        self.login(self.superuser)
        expected = self.client.get(self.v1_url()).json()
        for step in ("current_state", "last_state"):
            expected[step] = expected[step]["state_name"]
        assert self.client.get(self.url()).json() == expected
        assert (expected["current_state"], expected["last_state"]) == ("LOCKING_ACCOUNT", "PENDING")

    def test_an_account_without_a_profile_has_a_null_profile(self):
        UserProfile.objects.filter(user=self.subject).delete()
        body = self.read().json()
        assert body["user"]["profile"] is None
        assert body == self.stored_record(self.record)

    @ddt.data("original_username", "retired_username")
    def test_a_retired_account_is_addressed_by_either_name(self, name):
        self.hash_account_name(self.record)
        response = self.read(getattr(self.record, name))
        assert response.status_code == 200
        assert response.json() == self.stored_record(self.record)

    @ddt.data("ghost", "learner")
    def test_a_name_with_no_record_is_not_found(self, name):
        response = self.read(name)
        self.assert_problem(response, 404, "not-found")
        assert response.json()["detail"] == "No retirement was requested under this name."

    def test_a_name_two_records_share_is_refused(self):
        """v1 answers with the record of the account holding the name now."""
        newer = create_retirement_status(self.give_the_freed_name_to_a_new_account())
        response = self.read()
        self.assert_problem(response, 400, "user/ambiguous-account-name")
        assert set(response.json()["errors"]) == {"non_field_errors"}
        assert self.record.original_email not in response.content.decode()
        assert newer.original_email not in response.content.decode()
        self.login(self.superuser)
        assert self.client.get(self.v1_url()).json()["id"] == newer.id

    def test_a_shared_name_leaves_the_retired_account_readable_by_its_hashed_name(self):
        create_retirement_status(self.give_the_freed_name_to_a_new_account())
        assert self.read(self.record.retired_username).json()["id"] == self.record.id

    def test_the_record_outlives_a_new_account_taking_its_name(self):
        """v1 looks up the account holding the name now, which has no record."""
        self.give_the_freed_name_to_a_new_account()
        assert self.read().json()["id"] == self.record.id
        self.login(self.superuser)
        assert self.client.get(self.v1_url()).status_code == 404

    def test_a_read_changes_nothing(self):
        def stored():
            return [
                list(model.objects.order_by("id").values())
                for model in (UserRetirementStatus, UserRetirementRequest, UserProfile, User)
            ]

        self.hash_account_name(self.record)
        before = stored()
        assert self.read(self.record.original_username).status_code == 200
        assert self.read(self.record.retired_username).status_code == 200
        assert stored() == before


#: A day with a retirement requested before it, during it and after it.
BOUND = datetime(2020, 6, 10, tzinfo=UTC)
SEEDED = ["subject.a", "during", "after"]


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementListTests(_RetirementTestCase):
    """Behaviour of GET /api/user/v2/retirements/."""

    url = "/api/user/v2/retirements/"
    queue_url = "/api/user/v1/accounts/retirement_queue/"
    by_date_url = "/api/user/v1/accounts/retirements_by_status_and_date/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.states["COMPLETE"] = RetirementState.objects.create(
            state_name="COMPLETE", state_execution_order=220, required=True, is_dead_end_state=True,
        )
        cls.place(cls.record, BOUND - timedelta(days=1), modified=BOUND + timedelta(days=9))
        cls.during = cls.add("during", "COMPLETE", BOUND + timedelta(hours=12), modified=BOUND + timedelta(days=7))
        cls.after = cls.add("after", "PENDING", BOUND + timedelta(days=1, hours=1), modified=BOUND + timedelta(days=8))

    @staticmethod
    def place(record, created, modified=None):
        """Store when the record was requested and last changed."""
        UserRetirementStatus.objects.filter(id=record.id).update(created=created, modified=modified or created)

    @classmethod
    def add(cls, username, state, created, modified=None):
        """Return a new retirement standing at ``state``, requested at ``created``."""
        record = create_retirement_status(UserFactory(username=username), state=cls.states[state])
        cls.place(record, created, modified)
        return record

    def list(self, query="", caller="worker", scheme="jwt"):
        """List with this query, given as a mapping or a query string."""
        if isinstance(query, str):
            return self.get_as(caller, scheme, f"{self.url}?{query}")
        return self.get_as(caller, scheme, self.url, query)

    def names(self, query=""):
        """Return the registered names on the page this query answers, in order."""
        response = self.list(query)
        assert response.status_code == 200, response.content
        return [row["original_username"] for row in response.json()["results"]]

    def v1(self, url, query):
        """Ask v1 with a superuser's session, leaving the client signed out again."""
        self.login(self.superuser)
        try:
            return self.client.get(url, query)
        finally:
            self.client.logout()

    def v1_rows(self, url, query):
        """Return the rows v1 answers, each step given by name as v2 gives it."""
        response = self.v1(url, query)
        assert response.status_code == 200, response.content
        rows = response.json()
        for row in rows:
            for step in ("current_state", "last_state"):
                row[step] = row[step]["state_name"]
        return rows

    def refused_fields(self, query):
        """Return the fields this query is refused for."""
        response = self.list(query)
        self.assert_problem(response, 400, "validation")
        return set(response.json()["errors"])

    @ddt.data(*product(SCHEMES, ALLOWED_CALLERS))
    @ddt.unpack
    def test_callers_allowed_to_retire_accounts_list_the_records(self, scheme, caller):
        response = self.list(caller=caller, scheme=scheme)
        assert response.status_code == 200
        body = response.json()
        assert body["results"] == [self.stored_record(record) for record in (self.record, self.during, self.after)]
        assert (body["count"], body["num_pages"], body["next"], body["previous"]) == (3, 1, None, None)

    @ddt.data(*product(SCHEMES, REFUSED_CALLERS))
    @ddt.unpack
    def test_other_callers_are_refused_whatever_they_ask(self, scheme, caller):
        for query in ("", "state=NOPE", "unknown=1"):
            self.assert_problem(self.list(query, caller=caller, scheme=scheme), 403, "authz")

    def test_requires_a_signed_in_caller(self):
        self.assert_problem(self.client.get(self.url), 401, "authn")

    def test_a_token_that_cannot_be_verified_is_refused(self):
        response = self.client.get(self.url, HTTP_AUTHORIZATION="JWT not-a-token")
        assert response.status_code == 401

    @ddt.data((False, 200), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        assert self.client.get(self.url, HTTP_AUTHORIZATION=f"JWT {token}").status_code == expected

    def test_the_records_are_paged(self):
        body = self.list({"page_size": 2, "page": 2}).json()
        assert [row["original_username"] for row in body["results"]] == ["after"]
        assert (body["count"], body["num_pages"], body["current_page"], body["start"]) == (3, 2, 2, 2)

    def test_a_page_past_the_last_one_is_not_found(self):
        self.assert_problem(self.list({"page": 2}), 404, "not-found")

    @ddt.data(
        ("state=COMPLETE", ["during"]),
        ("state=COMPLETE,PENDING", ["during", "after"]),
        ("state=PENDING&state=COMPLETE", ["during", "after"]),
        ("state=PENDING,COMPLETE&state=LOCKING_ACCOUNT", SEEDED),
        ("state=%20COMPLETE%20,", ["during"]),
        ("state=", SEEDED),
        ("state=&state=", SEEDED),
    )
    @ddt.unpack
    def test_steps_are_named_in_a_list_or_by_repeating_the_parameter(self, query, expected):
        assert self.names(query) == expected

    @ddt.data("state=NOPE", "state=COMPLETE&state=NOPE", "state=COMPLETE,complete")
    def test_an_unknown_step_is_refused(self, query):
        assert self.refused_fields(query) == {"state"}

    def test_a_cooling_off_period_leaves_recent_requests_out(self):
        self.add("recent", "PENDING", datetime.now(UTC) - timedelta(days=1))
        assert self.names({"cool_off_days": 7}) == SEEDED
        assert self.names({"cool_off_days": 0}) == [*SEEDED, "recent"]

    @ddt.data("-1", "1.5", "week", "36501", "800000")
    def test_an_unusable_cooling_off_period_is_refused(self, value):
        assert self.refused_fields({"cool_off_days": value}) == {"cool_off_days"}

    def test_created_after_takes_in_the_moment_it_names_and_created_before_leaves_it_out(self):
        moment = (BOUND + timedelta(hours=12)).isoformat()
        assert self.names({"created_after": moment}) == ["during", "after"]
        assert self.names({"created_before": moment}) == ["subject.a"]

    @ddt.data(
        ("created_after", "yesterday"),
        ("created_before", "yesterday"),
        ("created_after", "9999-12-31T23:00-05:00"),
        ("created_before", "0001-01-01T00:00+05:00"),
    )
    @ddt.unpack
    def test_a_bound_that_is_not_a_usable_date_is_refused(self, name, value):
        assert self.refused_fields({name: value}) == {name}

    @ddt.data(
        ("", SEEDED),
        ("created", SEEDED),
        ("-created", SEEDED[::-1]),
        ("modified", ["during", "after", "subject.a"]),
        ("-modified", ["subject.a", "after", "during"]),
        ("original_username", ["after", "during", "subject.a"]),
        ("-original_username", ["subject.a", "during", "after"]),
        ("current_state", ["after", "subject.a", "during"]),
        ("-current_state", ["during", "subject.a", "after"]),
    )
    @ddt.unpack
    def test_the_records_are_sorted_as_asked(self, ordering, expected):
        assert self.names({"ordering": ordering}) == expected

    @ddt.data("id", "user", "created,responses")
    def test_a_sort_field_the_list_does_not_offer_is_refused(self, ordering):
        assert self.refused_fields({"ordering": ordering}) == {"ordering"}

    @ddt.data(("", ""), ("current_state", "state_execution_order"), ("-created", "created"))
    @ddt.unpack
    def test_records_that_sort_equal_are_settled_by_their_identifier(self, ordering, column):
        with CaptureQueriesContext(connection) as captured:
            self.names({"ordering": ordering})
        [clause] = [
            query["sql"].split("ORDER BY")[1].split("LIMIT")[0]
            for query in captured.captured_queries if "ORDER BY" in query["sql"]
            and UserRetirementStatus._meta.db_table in query["sql"]
        ]
        terms = [term.strip() for term in clause.split(",")]
        assert column in terms[0]
        assert terms[-1].endswith('."id" ASC') or terms[-1].endswith(".`id` ASC")
        assert len(terms) == (2 if ordering else 1)

    @ddt.data("states", "limit", "start_date", "end_date", "cool_off", "format")
    def test_an_unknown_query_parameter_is_refused(self, name):
        assert self.refused_fields({name: "1", "state": "COMPLETE"}) == {name}

    def test_the_number_of_queries_does_not_grow_with_the_page(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.names()
            return len(captured.captured_queries)

        UserProfile.objects.filter(user=self.during.user).delete()
        queries()
        before = queries()
        for number in range(3):
            self.add(f"extra{number}", "PENDING", BOUND)
        assert queries() == before

    def test_a_list_changes_nothing_but_the_language_the_platform_syncs(self):
        def stored():
            return [
                list(model.objects.order_by("id").values())
                for model in (UserRetirementStatus, UserRetirementRequest, UserProfile, User)
            ]

        def preferences():
            return list(UserPreference.objects.values_list("user__username", "key", "value"))

        self.login(self.worker)
        rows, kept = stored(), preferences()
        assert self.client.get(self.url, {"state": "COMPLETE"}).status_code == 200
        assert (stored(), preferences()) == (rows, kept)
        # The platform stores the language cookie of any signed-in request.
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "eo"
        assert self.client.get(self.url).status_code == 200
        assert (stored(), preferences()) == (rows, [*kept, ("worker", LANGUAGE_KEY, "eo")])

    @ddt.data(
        (0, ["PENDING", "COMPLETE"]),
        (7, ["COMPLETE"]),
        (7, ["PENDING", "LOCKING_ACCOUNT", "COMPLETE"]),
        (36500, ["PENDING", "COMPLETE"]),
    )
    @ddt.unpack
    def test_the_v1_queue_has_the_same_rows(self, days, states):
        self.add("recent", "PENDING", datetime.now(UTC) - timedelta(days=1))
        self.add("ancient", "COMPLETE", datetime(1900, 1, 1, tzinfo=UTC))
        expected = self.v1_rows(self.queue_url, {"cool_off_days": days, "states": states})
        assert expected
        assert self.list({"cool_off_days": days, "state": states}).json()["results"] == expected
        assert self.list({"cool_off_days": days, "state": ",".join(states)}).json()["results"] == expected

    def test_the_v1_queue_limit_is_the_first_page_of_that_size(self):
        query = {"cool_off_days": 0, "states": ["PENDING", "COMPLETE", "LOCKING_ACCOUNT"], "limit": 2}
        expected = self.v1_rows(self.queue_url, query)
        assert [row["original_username"] for row in expected] == ["subject.a", "during"]
        assert self.list({"cool_off_days": 0, "page_size": 2}).json()["results"] == expected

    @ddt.data(
        ("2020-06-09", "2020-06-09", "2020-06-10", "LOCKING_ACCOUNT"),
        ("2020-06-10", "2020-06-10", "2020-06-11", "COMPLETE"),
        ("2020-06-01", "2020-06-11", "2020-06-12", "PENDING"),
    )
    @ddt.unpack
    def test_the_v1_by_date_list_has_the_same_rows_up_to_the_following_day(self, start, end, following, state):
        expected = self.v1_rows(self.by_date_url, {"start_date": start, "end_date": end, "state": state})
        assert expected
        query = {"state": state, "created_after": start, "created_before": following}
        assert self.list(query).json()["results"] == expected

    def test_created_before_leaves_out_the_day_the_v1_end_date_took_in(self):
        v1 = self.v1_rows(
            self.by_date_url, {"start_date": "2020-06-01", "end_date": "2020-06-10", "state": "COMPLETE"},
        )
        assert [row["original_username"] for row in v1] == ["during"]
        assert self.names({"state": "COMPLETE", "created_after": "2020-06-01", "created_before": "2020-06-10"}) == []

    @override_settings(TIME_ZONE="America/New_York")
    def test_a_date_is_a_utc_day_as_on_v1_whatever_the_sites_time_zone(self):
        self.add("small.hours", "COMPLETE", BOUND + timedelta(hours=1))
        expected = self.v1_rows(
            self.by_date_url, {"start_date": "2020-06-10", "end_date": "2020-06-10", "state": "COMPLETE"},
        )
        assert [row["original_username"] for row in expected] == ["during", "small.hours"]
        query = {"state": "COMPLETE", "created_after": "2020-06-10", "created_before": "2020-06-11"}
        assert self.list(query).json()["results"] == expected

    def test_a_cooling_off_period_past_a_century_is_refused_where_v1_answered_nothing_or_failed(self):
        assert self.v1_rows(self.queue_url, {"cool_off_days": 36501, "states": "COMPLETE"}) == []
        with pytest.raises(OverflowError):
            self.v1(self.queue_url, {"cool_off_days": 800000, "states": "COMPLETE"})
        for days in (36501, 800000):
            assert self.refused_fields({"cool_off_days": days}) == {"cool_off_days"}

    def test_an_unknown_step_is_refused_on_both_versions(self):
        assert self.v1(self.queue_url, {"cool_off_days": 0, "states": "NOPE"}).status_code == 400
        dates = {"start_date": "2020-06-01", "end_date": "2020-06-10"}
        assert self.v1(self.by_date_url, {**dates, "state": "NOPE"}).status_code == 400
        assert self.refused_fields({"state": "NOPE"}) == {"state"}

    @ddt.data(
        ("queue_url", {}, {}, SEEDED),
        ("queue_url", {"cool_off_days": 0, "states": ["COMPLETE", "COMPLETE"]},
         {"state": ["COMPLETE", "COMPLETE"]}, ["during"]),
        ("by_date_url", {"start_date": "2020-06-11", "end_date": "2020-06-01", "state": "COMPLETE"},
         {"created_after": "2020-06-11", "created_before": "2020-06-01"}, []),
        ("by_date_url", {"start_date": "2020-06-01", "end_date": "9999-01-01", "state": "COMPLETE"},
         {"state": "COMPLETE", "created_after": "2020-06-01", "created_before": "9999-01-01"}, ["during"]),
    )
    @ddt.unpack
    def test_queries_v1_refused_are_answered(self, v1_url, v1_query, query, expected):
        assert self.v1(getattr(self, v1_url), v1_query).status_code == 400
        assert self.names(query) == expected
