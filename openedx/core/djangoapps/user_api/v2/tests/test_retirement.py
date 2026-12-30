"""Tests for the v2 retirement records."""

from datetime import UTC, datetime, timedelta
from itertools import product
from types import SimpleNamespace
from unittest import mock

import ddt
import pytest
import yaml
from django.conf import settings
from django.contrib.auth.models import Permission, User  # pylint: disable=imported-auth-user
from django.contrib.sites.models import Site
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.db.models.query import QuerySet
from django.db.models.signals import pre_delete
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from edx_rest_framework_extensions.errors import error_type_uri
from freezegun import freeze_time
from opaque_keys.edx.keys import CourseKey
from rest_framework.fields import DateTimeField
from rest_framework.test import APIClient, APITestCase
from rest_framework.views import APIView
from social_django.models import UserSocialAuth
from wiki.models import Article, ArticleRevision
from wiki.models.pluginbase import RevisionPlugin, RevisionPluginRevision

from common.djangoapps.entitlements.models import CourseEntitlementSupportDetail
from common.djangoapps.entitlements.tests.factories import CourseEntitlementFactory
from common.djangoapps.student.models import (
    AccountRecovery,
    CourseEnrollment,
    CourseEnrollmentAllowed,
    LoginFailures,
    ManualEnrollmentAudit,
    PendingEmailChange,
    PendingNameChange,
    PendingSecondaryEmailChange,
    Registration,
    SocialLink,
    UserProfile,
    get_retired_email_by_email,
)
from common.djangoapps.student.tests.factories import (
    CourseEnrollmentAllowedFactory,
    PendingEmailChangeFactory,
    UserFactory,
)
from lms.djangoapps.bulk_email.models import Optout
from lms.djangoapps.certificates.models import GeneratedCertificate
from lms.djangoapps.certificates.tests.factories import GeneratedCertificateFactory
from lms.djangoapps.program_enrollments.models import ProgramEnrollment
from lms.djangoapps.survey.models import SurveyAnswer, SurveyForm
from lms.djangoapps.verify_student.models import SoftwareSecurePhotoVerification, VerificationAttempt
from openedx.core.djangoapps.api_admin.models import ApiAccessRequest
from openedx.core.djangoapps.content.course_overviews.tests.factories import CourseOverviewFactory
from openedx.core.djangoapps.course_groups.models import CourseUserGroup, UnregisteredLearnerCohortAssignments
from openedx.core.djangoapps.credit.models import (
    CreditCourse,
    CreditProvider,
    CreditRequest,
    CreditRequirement,
    CreditRequirementStatus,
)
from openedx.core.djangoapps.lang_pref import LANGUAGE_KEY
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.oauth_dispatch.tests.factories import AccessTokenFactory, ApplicationFactory
from openedx.core.djangoapps.site_configuration.tests.test_util import with_site_configuration_context
from openedx.core.djangoapps.user_api.accounts.signals import (
    USER_RETIRE_LMS_CRITICAL,
    USER_RETIRE_LMS_MISC,
    USER_RETIRE_MAILINGS,
)
from openedx.core.djangoapps.user_api.accounts.tests.retirement_helpers import (  # pylint: disable=unused-import
    create_retirement_status,
    setup_retirement_states,  # noqa: F401
)
from openedx.core.djangoapps.user_api.accounts.views import AccountRetirementPartnerReportView
from openedx.core.djangoapps.user_api.models import (
    RetirementState,
    UserOrgTag,
    UserPreference,
    UserRetirementPartnerReportingStatus,
    UserRetirementRequest,
    UserRetirementStatus,
)
from openedx.core.djangolib.testing.utils import skip_unless_lms

from .. import views
from ..permissions import HasRetirementCapability
from ..urls import router
from ..views import (
    RetirementCleanupViewSet,
    RetirementPartnerReportCleanupViewSet,
    RetirementPartnerReportViewSet,
    RetirementViewSet,
)

PASSWORD = "password"
SCHEMES = ("session", "jwt")
ALLOWED_CALLERS = ("worker", "superuser", "permitted_staff")
REFUSED_CALLERS = ("subject", "learner", "staff", "permitted_learner")
SCOPES = ("lms_core", "lms_misc")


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

    def change_as(self, caller, scheme, method, url, body=None):
        """Send a JSON ``method`` request to ``url`` as ``caller``, authenticated as ``scheme`` says."""
        user = getattr(self, caller)
        headers = {}
        if scheme == "session":
            self.login(user)
        else:
            headers["HTTP_AUTHORIZATION"] = f"JWT {create_jwt_for_user(user)}"
        return getattr(self.client, method)(url, body, format="json", **headers)

    def stored(self):
        """Return every row a retirement change could touch, leaving out when accounts last signed in."""
        return [
            list(model.objects.order_by("id").values())
            for model in (UserRetirementStatus, UserRetirementRequest, UserProfile)
        ] + [list(User.objects.order_by("id").values("id", "username", "email", "password", "is_active"))]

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
        for view in (RetirementViewSet, RetirementPartnerReportViewSet):
            assert view.authentication_classes is APIView.authentication_classes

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


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementMoveTests(_RetirementTestCase):
    """Behaviour of PATCH /api/user/v2/retirements/{username}/."""

    next_step = {"new_state": "LOCKING_COMPLETE", "response": "done"}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.states["LOCKING_COMPLETE"] = RetirementState.objects.create(
            state_name="LOCKING_COMPLETE", state_execution_order=30, required=False, is_dead_end_state=False,
        )

    def url(self, username="subject.a"):
        """Return the address of the retirement record under this name."""
        return f"/api/user/v2/retirements/{username}/"

    def move(self, body=None, username="subject.a", caller="worker", scheme="jwt"):
        """Ask for this move, by default to the next step."""
        body = self.next_step if body is None else body
        return self.change_as(caller, scheme, "patch", self.url(username), body)

    def standing(self, record=None):
        """Return the stored current step, last step and log of a record."""
        record = UserRetirementStatus.objects.get(id=(record or self.record).id)
        return record.current_state.state_name, record.last_state.state_name, record.responses

    def assert_moved(self, to, response="done"):
        """Assert the record moved there from where it started, and logged ``response``."""
        entry = f"Moved from {self.states['LOCKING_ACCOUNT']} to {self.states[to]}:\n{response}\n"
        log = f"{self.record.responses}\n {entry}"
        assert self.standing() == (to, "LOCKING_ACCOUNT", log)

    @ddt.data(*product(SCHEMES, ALLOWED_CALLERS))
    @ddt.unpack
    def test_callers_allowed_to_retire_accounts_move_a_retirement(self, scheme, caller):
        response = self.move(caller=caller, scheme=scheme)
        assert response.status_code == 204
        assert response.content == b""
        self.assert_moved("LOCKING_COMPLETE")

    @ddt.data(*product(SCHEMES, REFUSED_CALLERS))
    @ddt.unpack
    def test_other_callers_move_nothing(self, scheme, caller):
        before = self.stored()
        self.assert_problem(self.move(caller=caller, scheme=scheme), 403, "authz")
        assert self.stored() == before

    def test_requires_a_signed_in_caller(self):
        before = self.stored()
        response = self.client.patch(self.url(), self.next_step, format="json")
        self.assert_problem(response, 401, "authn")
        assert self.stored() == before

    @ddt.data((False, 204, "LOCKING_COMPLETE"), (True, 403, "LOCKING_ACCOUNT"))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected, step):
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        response = self.client.patch(self.url(), self.next_step, format="json", HTTP_AUTHORIZATION=f"JWT {token}")
        assert response.status_code == expected
        assert self.standing()[0] == step

    def test_the_step_and_the_log_entry_are_trimmed(self):
        body = {"new_state": " LOCKING_COMPLETE\n", "response": "  done \n"}
        assert self.move(body).status_code == 204
        self.assert_moved("LOCKING_COMPLETE")

    def test_the_log_entry_may_be_empty(self):
        assert self.move({"new_state": "LOCKING_COMPLETE", "response": ""}).status_code == 204
        self.assert_moved("LOCKING_COMPLETE", response="")

    @ddt.data("PENDING", "LOCKING_ACCOUNT")
    def test_a_step_that_does_not_come_later_is_refused_and_nothing_changes(self, step):
        before = self.stored()
        response = self.move({"new_state": step, "response": "done"})
        self.assert_problem(response, 409, "user/retirement-state-conflict")
        assert response.json()["title"] == "Retirement State Conflict"
        assert response.json()["detail"] == "The retirement cannot be moved to that step from the step it stands at."
        assert "errors" not in response.json()
        assert self.stored() == before

    def test_a_forced_move_goes_back(self):
        assert self.move({"new_state": "PENDING", "response": "again", "force": True}).status_code == 204
        self.assert_moved("PENDING", response="again")

    @ddt.data(
        ({}, {"new_state", "response"}),
        ({"new_state": "LOCKING_COMPLETE"}, {"response"}),
        ({"response": "done"}, {"new_state"}),
        ({"new_state": "  ", "response": "done"}, {"new_state"}),
        ({"new_state": "NOPE", "response": "done"}, {"new_state"}),
        ({"new_state": "NOPE", "response": "done", "force": True}, {"new_state"}),
        ({"new_state": "locking_complete", "response": "done", "force": True}, {"new_state"}),
        ({"new_state": "LOCKING_COMPLETE", "response": None}, {"response"}),
        ({"new_state": "LOCKING_COMPLETE", "response": "done", "force": "perhaps"}, {"force"}),
        # A misspelled name is refused rather than dropped with what it carried.
        ({"new_state": "LOCKING_COMPLETE", "respones": "done"}, {"response", "respones"}),
        ({"new_state": "LOCKING_COMPLETE", "response": "done", "forced": True}, {"forced"}),
        ({"new_state": "LOCKING_COMPLETE", "response": "done", "username": "subject.a"}, {"username"}),
        ({"new_state": "NOPE", "response": "done", "extra": 1, "more": 2}, {"new_state", "extra", "more"}),
    )
    @ddt.unpack
    def test_an_unusable_body_is_refused_and_nothing_changes(self, body, fields):
        before = self.stored()
        response = self.move(body)
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == fields
        assert self.stored() == before

    @ddt.data('[]', '"LOCKING_COMPLETE"', '{"\\ud800": 1}')
    def test_a_body_that_cannot_be_read_as_a_move_is_refused(self, body):
        self.login(self.worker)
        response = self.client.patch(self.url(), body, content_type="application/json")
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == {"non_field_errors"}
        assert self.standing()[0] == "LOCKING_ACCOUNT"

    def test_a_body_that_is_not_json_is_refused(self):
        self.login(self.worker)
        response = self.client.patch(self.url(), self.next_step, format="multipart")
        assert response.status_code == 415
        assert self.standing()[0] == "LOCKING_ACCOUNT"

    @ddt.data("ghost", "learner", "Subject.A")
    def test_a_name_with_no_record_is_not_found(self, name):
        before = self.stored()
        self.assert_problem(self.move(username=name), 404, "not-found")
        assert self.stored() == before

    def test_the_hashed_name_reads_a_record_but_does_not_move_it(self):
        self.hash_account_name(self.record)
        url = self.url(self.record.retired_username)
        before = self.stored()
        assert self.get_as("worker", "jwt", url).status_code == 200
        self.assert_problem(self.move(username=self.record.retired_username), 404, "not-found")
        assert self.stored() == before
        assert self.move().status_code == 204

    def test_a_name_two_records_share_moves_neither(self):
        create_retirement_status(self.give_the_freed_name_to_a_new_account())
        before = self.stored()
        self.assert_problem(self.move(), 400, "user/ambiguous-account-name")
        assert self.stored() == before

    def test_the_published_body_requires_the_step_and_the_log_entry(self):
        document = yaml.safe_load(self.client.get("/lms-api/schema/").content)
        operation = document["paths"]["/api/user/v2/retirements/{username}/"]["patch"]
        [schema] = [media["schema"] for media in operation["requestBody"]["content"].values()]
        component = document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
        assert sorted(component["required"]) == ["new_state", "response"]
        assert sorted(component["properties"]) == ["force", "new_state", "response"]


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementCancelTests(_RetirementTestCase):
    """Behaviour of DELETE /api/user/v2/retirements/{username}/."""

    #: Cancelling takes staff holding its own permission, or a superuser.
    ALLOWED = ("superuser", "canceller")
    REFUSED = ("subject", "learner", "staff", "worker", "permitted_staff", "permitted_learner", "cancelling_learner")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        permission = Permission.objects.get(
            content_type__app_label="user_api", codename="change_userretirementstatus",
        )
        cls.canceller = UserFactory(username="canceller", password=PASSWORD, is_staff=True)
        cls.cancelling_learner = UserFactory(username="cancelling_learner", password=PASSWORD)
        for user in (cls.canceller, cls.cancelling_learner):
            user.user_permissions.add(permission)
        cls.record.current_state = cls.states["PENDING"]
        cls.record.save()
        # As a retirement request leaves the account: stored under a replaced address.
        User.objects.filter(id=cls.subject.id).update(email=cls.record.retired_email)

    def url(self, username="subject.a"):
        """Return the address of the retirement record under this name."""
        return f"/api/user/v2/retirements/{username}/"

    def cancel(self, username="subject.a", caller="canceller", scheme="jwt"):
        """Cancel the retirement under ``username`` as ``caller``."""
        return self.change_as(caller, scheme, "delete", self.url(username))

    def assert_cancelled(self):
        """Assert the request is gone and the account is its owner's to recover."""
        assert not UserRetirementStatus.objects.filter(id=self.record.id).exists()
        assert not UserRetirementRequest.objects.filter(user=self.subject).exists()
        account = User.objects.get(id=self.subject.id)
        assert (account.username, account.email) == (self.record.original_username, self.record.original_email)
        assert account.has_usable_password()
        assert not account.check_password(PASSWORD)

    @ddt.data(*product(SCHEMES, ALLOWED))
    @ddt.unpack
    def test_callers_allowed_to_cancel_return_the_account_to_its_owner(self, scheme, caller):
        response = self.cancel(caller=caller, scheme=scheme)
        assert response.status_code == 204
        assert response.content == b""
        self.assert_cancelled()

    @ddt.data(*product(SCHEMES, REFUSED))
    @ddt.unpack
    def test_other_callers_cancel_nothing_including_those_who_run_the_pipeline(self, scheme, caller):
        before = self.stored()
        self.assert_problem(self.cancel(caller=caller, scheme=scheme), 403, "authz")
        assert self.stored() == before

    def test_the_capability_to_cancel_does_not_read_or_move_a_retirement(self):
        assert self.get_as("canceller", "jwt", self.url()).status_code == 403
        body = {"new_state": "LOCKING_ACCOUNT", "response": "done"}
        response = self.change_as("canceller", "jwt", "patch", self.url(), body)
        assert response.status_code == 403

    def test_requires_a_signed_in_caller(self):
        before = self.stored()
        self.assert_problem(self.client.delete(self.url()), 401, "authn")
        assert self.stored() == before

    @ddt.data((False, 204), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        response = self.client.delete(self.url(), HTTP_AUTHORIZATION=f"JWT {token}")
        assert response.status_code == expected
        assert UserRetirementStatus.objects.filter(id=self.record.id).exists() is is_restricted

    def test_a_retirement_the_pipeline_has_started_on_is_not_cancelled(self):
        UserRetirementStatus.objects.filter(id=self.record.id).update(current_state=self.states["LOCKING_ACCOUNT"])
        self.login(self.superuser)
        before = self.stored()
        response = self.client.delete(self.url())
        self.assert_problem(response, 409, "user/retirement-state-conflict")
        assert response.json()["detail"] == "Only a retirement still at PENDING can be cancelled."
        assert self.stored() == before

    @ddt.data("ghost", "learner", "Subject.A")
    def test_a_name_with_no_record_is_not_found(self, name):
        self.login(self.superuser)
        before = self.stored()
        self.assert_problem(self.client.delete(self.url(name)), 404, "not-found")
        assert self.stored() == before

    def test_the_hashed_name_reads_a_record_but_does_not_cancel_it(self):
        self.hash_account_name(self.record)
        url = self.url(self.record.retired_username)
        self.login(self.superuser)
        before = self.stored()
        assert self.client.get(url).status_code == 200
        self.assert_problem(self.client.delete(url), 404, "not-found")
        assert self.stored() == before

    def test_a_name_two_records_share_cancels_neither(self):
        create_retirement_status(self.give_the_freed_name_to_a_new_account())
        self.login(self.superuser)
        before = self.stored()
        self.assert_problem(self.client.delete(self.url()), 400, "user/ambiguous-account-name")
        assert self.stored() == before

    def test_a_cancellation_that_fails_part_way_leaves_the_account_as_it_was(self):
        self.login(self.superuser)
        before = self.stored()
        with mock.patch.object(UserRetirementStatus, "delete", side_effect=RuntimeError("failed")):
            # The error envelope answers this, so the request's own transaction would commit.
            assert self.client.delete(self.url()).status_code == 500
        assert self.stored() == before


@skip_unless_lms
@pytest.mark.usefixtures("setup_retirement_states")
class RetirementChangeParityTests(APITestCase):
    """v1 and v2 carry out and refuse the same moves and cancellations, from every step."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(UserFactory(is_superuser=True))

    def test_both_versions_carry_out_and_refuse_the_same_moves(self):
        states = list(RetirementState.objects.order_by("state_execution_order"))
        records = {version: create_retirement_status(UserFactory()) for version in ("v1", "v2")}
        moved = []
        for standing, asked, force in product(states, states, (False, True)):
            outcomes = {}
            for version, record in records.items():
                UserRetirementStatus.objects.filter(id=record.id).update(
                    current_state=standing, last_state=states[0], responses="",
                )
                body = {"new_state": asked.state_name, "response": "done", "force": force}
                if version == "v1":
                    response = self.client.patch(
                        reverse("accounts_retirement_update"),
                        {**body, "username": record.original_username},
                        format="json",
                    )
                else:
                    response = self.client.patch(
                        reverse("user_v2:retirement-detail", args=[record.original_username]), body, format="json",
                    )
                stored = UserRetirementStatus.objects.get(id=record.id)
                outcomes[version] = (
                    response.status_code,
                    stored.current_state.state_name,
                    stored.last_state.state_name,
                    stored.responses,
                )
            move = (standing.state_name, asked.state_name, force)
            refused = outcomes["v1"][0] == 400
            assert outcomes["v1"][0] == (400 if refused else 204), move
            assert outcomes["v2"][0] == (409 if refused else 204), move
            assert outcomes["v1"][1:] == outcomes["v2"][1:], move
            if not refused:
                moved.append(move)
        names = [state.state_name for state in states]
        later = {(standing, asked, False) for i, standing in enumerate(names) for asked in names[i + 1:]}
        forced = set(product(names, names, (True,)))
        assert len(names) == 22
        assert set(moved) == later | forced

    def test_both_versions_refuse_the_same_bodies(self):
        record = create_retirement_status(UserFactory())
        stored = UserRetirementStatus.objects.filter(id=record.id).values()
        before = list(stored)
        for body in (
            {"new_state": "LOCKING_ACCOUNT"},
            {"response": "done"},
            {"new_state": "LOCKING_ACCOUNT", "respones": "done"},
            {"new_state": "LOCKING_ACCOUNT", "response": "done", "forced": True},
        ):
            v1 = self.client.patch(
                reverse("accounts_retirement_update"),
                {**body, "username": record.original_username},
                format="json",
            )
            v2 = self.client.patch(
                reverse("user_v2:retirement-detail", args=[record.original_username]), body, format="json",
            )
            assert (v1.status_code, v2.status_code) == (400, 400), body
            assert list(stored) == before, body

    def test_both_versions_cancel_from_the_same_step_and_leave_the_same_account(self):
        cancelled = {"v1": [], "v2": []}
        for state in RetirementState.objects.all():
            for version in ("v1", "v2"):
                record = create_retirement_status(UserFactory(), state=state)
                User.objects.filter(id=record.user_id).update(email=record.retired_email, password="!unusable")
                if version == "v1":
                    response = self.client.post(reverse("cancel_account_retirement"), {"retirement_id": record.id})
                else:
                    response = self.client.delete(
                        reverse("user_v2:retirement-detail", args=[record.original_username]),
                    )
                done = state.state_name == "PENDING"
                assert response.status_code == ({"v1": 200, "v2": 204}[version] if done else
                                                {"v1": 400, "v2": 409}[version]), state.state_name
                account = User.objects.get(id=record.user_id)
                assert account.email == (record.original_email if done else record.retired_email)
                assert account.has_usable_password() is done
                assert UserRetirementStatus.objects.filter(id=record.id).exists() is not done
                assert UserRetirementRequest.objects.filter(user=account).exists() is not done
                if done:
                    cancelled[version].append(state.state_name)
        assert cancelled == {"v1": ["PENDING"], "v2": ["PENDING"]}


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementErasureTests(_RetirementTestCase):
    """Behaviour of POST /api/user/v2/retirements/{username}/erasures/."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # One row for each scope to erase.
        PendingEmailChangeFactory(user=cls.subject)
        PendingNameChange.objects.create(user=cls.subject, new_name="New Name", rationale="Because")

    def url(self, username="subject.a"):
        """Return the address of the erasures of the retirement under this name."""
        return f"/api/user/v2/retirements/{username}/erasures/"

    def erase(self, scope="lms_core", username="subject.a", caller="worker", scheme="jwt", body=None):
        """Ask for an erasure of the account retiring under ``username`` as ``caller``."""
        body = {"scope": scope} if body is None else body
        return self.change_as(caller, scheme, "post", self.url(username), body)

    def held(self):
        """Return what either erasure would change of the account and its record."""
        return self.stored() + [
            list(model.objects.order_by("id").values()) for model in (PendingEmailChange, PendingNameChange)
        ]

    def assert_erased(self, scope):
        """Assert that the erasure of this scope ran, and the other did not."""
        account = User.objects.get(id=self.subject.id)
        core = scope == "lms_core"
        assert (account.username == self.record.retired_username) is core
        assert (account.email == self.record.retired_email) is core
        assert account.is_active is not core
        assert PendingEmailChange.objects.filter(user=account).exists() is not core
        assert PendingNameChange.objects.filter(user=account).exists() is core

    @ddt.data(*product(SCOPES, SCHEMES, ALLOWED_CALLERS))
    @ddt.unpack
    def test_callers_allowed_to_retire_accounts_erase_a_retiring_accounts_data(self, scope, scheme, caller):
        response = self.erase(scope, caller=caller, scheme=scheme)
        assert response.status_code == 204
        assert response.content == b""
        self.assert_erased(scope)

    @ddt.data(*product(SCOPES, SCHEMES, REFUSED_CALLERS))
    @ddt.unpack
    def test_other_callers_erase_nothing(self, scope, scheme, caller):
        before = self.held()
        self.assert_problem(self.erase(scope, caller=caller, scheme=scheme), 403, "authz")
        assert self.held() == before

    @ddt.data(*SCOPES)
    def test_requires_a_signed_in_caller(self, scope):
        before = self.held()
        self.assert_problem(self.client.post(self.url(), {"scope": scope}, format="json"), 401, "authn")
        assert self.held() == before

    @ddt.data(*product(SCOPES, ((False, 204), (True, 403))))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, scope, case):
        is_restricted, expected = case
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        before = self.held()
        response = self.client.post(
            self.url(), {"scope": scope}, format="json", HTTP_AUTHORIZATION=f"JWT {token}",
        )
        assert response.status_code == expected
        assert (self.held() == before) is is_restricted

    @ddt.data(*SCOPES)
    def test_an_erasure_leaves_the_retirement_where_it_stands(self, scope):
        record = UserRetirementStatus.objects.filter(id=self.record.id).values()
        before = list(record)
        assert self.erase(scope).status_code == 204
        assert list(record) == before

    def test_a_record_without_a_hashed_address_has_one_made_from_the_account(self):
        UserRetirementStatus.objects.filter(id=self.record.id).update(retired_email="")
        User.objects.filter(id=self.subject.id).update(email="moved@example.com")
        assert self.erase().status_code == 204
        assert User.objects.get(id=self.subject.id).email == get_retired_email_by_email("moved@example.com")

    @ddt.data(*SCOPES)
    def test_an_erasure_can_be_sent_again(self, scope):
        assert self.erase(scope).status_code == 204
        erased = self.held()
        assert self.erase(scope).status_code == 204
        assert self.held() == erased

    @ddt.data(
        ({}, {"scope"}),
        ({"scope": ""}, {"scope"}),
        ({"scope": None}, {"scope"}),
        ({"scope": "lms"}, {"scope"}),
        ({"scope": ["lms_core", "lms_misc"]}, {"scope"}),
        ({"scope": "lms_core", "username": "subject.a"}, {"username"}),
        ({"scope": "lms_core", "force": True}, {"force"}),
        ({"scop": "lms_core"}, {"scope", "scop"}),
        (["lms_core"], {"non_field_errors"}),
    )
    @ddt.unpack
    def test_an_unusable_body_is_refused_and_nothing_is_erased(self, body, fields):
        before = self.held()
        response = self.erase(body=body)
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == fields
        assert self.held() == before

    def test_a_body_that_is_not_json_is_refused(self):
        self.login(self.superuser)
        before = self.held()
        response = self.client.post(self.url(), "scope=lms_core", content_type="application/x-www-form-urlencoded")
        assert response.status_code == 415
        assert self.held() == before

    @ddt.data("get", "put", "patch", "delete")
    def test_only_a_post_is_answered(self, method):
        self.login(self.superuser)
        before = self.held()
        assert getattr(self.client, method)(self.url()).status_code == 405
        assert self.held() == before

    @ddt.data("ghost", "learner", "Subject.A")
    def test_a_name_with_no_record_is_not_found(self, name):
        before = self.held()
        self.assert_problem(self.erase(username=name), 404, "not-found")
        assert self.held() == before

    def test_the_hashed_name_reads_a_record_but_does_not_erase(self):
        self.hash_account_name(self.record)
        before = self.held()
        self.assert_problem(self.erase(username=self.record.retired_username), 404, "not-found")
        assert self.held() == before
        assert self.erase().status_code == 204

    @ddt.data(*SCOPES)
    def test_a_name_two_records_share_erases_neither(self, scope):
        create_retirement_status(self.give_the_freed_name_to_a_new_account())
        before = self.held()
        self.assert_problem(self.erase(scope), 400, "user/ambiguous-account-name")
        assert self.held() == before

    @ddt.data(*SCOPES)
    def test_a_retirement_at_a_step_that_admits_no_erasure_is_refused(self, scope):
        UserRetirementStatus.objects.filter(id=self.record.id).update(current_state=self.states["PENDING"])
        before = self.held()
        response = self.erase(scope)
        self.assert_problem(response, 409, "user/retirement-state-conflict")
        assert response.json()["detail"] == "The retirement stands at a step that admits no erasure."
        assert self.held() == before

    def test_the_published_body_requires_one_of_the_two_scopes(self):
        document = yaml.safe_load(self.client.get("/lms-api/schema/").content)
        operation = document["paths"]["/api/user/v2/retirements/{username}/erasures/"]["post"]
        [schema] = [media["schema"] for media in operation["requestBody"]["content"].values()]
        component = document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
        assert component["required"] == ["scope"]
        [choices] = component["properties"]["scope"]["allOf"]
        components = document["components"]["schemas"]
        assert choices["$ref"] == "#/components/schemas/RetirementErasureScopeEnum"
        assert components["RetirementErasureScopeEnum"]["enum"] == list(SCOPES)
        assert "ScopeEnum" not in components


@skip_unless_lms
@pytest.mark.usefixtures("setup_retirement_states")
# The test settings cache nothing, which would hide whether the cached country is dropped.
@override_settings(CACHES={**settings.CACHES, "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class RetirementErasureParityTests(APITestCase):
    """v1 and v2 erase the same data, and refuse the same retirements."""

    ADDRESSES = {"lms_core": "accounts_retire", "lms_misc": "accounts_retire_misc"}

    #: What each erasure changes of everything ``holdings`` reports.
    CHANGES = {
        "lms_core": {
            "account", "profile", "social_links", "country_cache", "entitlement_notes", "email_change",
            "org_tags", "secondary_email_change", "recovery_email", "enrollment_allowed", "cohort_assignment",
            "certificate_name", "photo_verification",
        },
        "lms_misc": {
            "wiki_plugin_address", "wiki_article_address", "name_change", "enrollment_audit",
            "credit_request", "credit_requirement", "api_access_request", "social_auth_history",
            "verification_attempts", "survey_answers", "program_enrollment", "course_email_optouts",
        },
    }

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(UserFactory(is_superuser=True))
        self.course_key = CourseKey.from_string("course-v1:edX+DemoX+Demo_Course")
        CourseOverviewFactory(id=self.course_key)
        self.signals = []
        for signal in (USER_RETIRE_LMS_CRITICAL, USER_RETIRE_LMS_MISC, USER_RETIRE_MAILINGS):
            signal.connect(self.hear)
            self.addCleanup(signal.disconnect, self.hear)
        image_names = mock.patch(
            "openedx.core.djangoapps.user_api.accounts.views.get_profile_image_names",
        )
        removal = mock.patch("openedx.core.djangoapps.user_api.accounts.views.remove_profile_images")
        self.get_image_names, self.remove_images = image_names.start(), removal.start()
        self.addCleanup(mock.patch.stopall)

    def hear(self, sender, signal, **kwargs):
        """Keep each retirement signal as it was sent."""
        self.signals.append((signal, sender, kwargs))

    def retiring_account(self):
        """Return a record at RETIRING_LMS whose account holds something for each step to erase."""
        user = UserFactory(first_name="First", last_name="Last")
        record = create_retirement_status(user, state=RetirementState.objects.get(state_name="RETIRING_LMS"))
        email = record.original_email
        # As a retirement request leaves the account: stored under a replaced address.
        User.objects.filter(id=user.id).update(email=record.retired_email)

        UserProfile.objects.filter(user=user).update(
            name="Name", meta="{}", location="Here", year_of_birth=1990, gender="f", mailing_address="Road",
            city="City", bio="Bio", phone_number="123", profile_image_uploaded_at=BOUND,
        )
        SocialLink.objects.create(user_profile=user.profile, platform="facebook", social_link="www.facebook.com")
        CourseEntitlementSupportDetail.objects.create(
            entitlement=CourseEntitlementFactory(user=user), support_user=UserFactory(), comments="Comment",
        )
        PendingEmailChangeFactory(user=user, activation_key=f"key{user.id}")
        UserOrgTag.objects.create(user=user, org="org", key="key", value="value")
        PendingSecondaryEmailChange.objects.create(
            user=user, new_secondary_email=f"pending.{email}", activation_key=f"key{user.id}",
        )
        AccountRecovery.objects.create(user=user, secondary_email=f"recovery.{email}", is_active=True)
        CourseEnrollmentAllowedFactory(email=email)
        cohort = CourseUserGroup.objects.create(
            name=f"cohort{user.id}", course_id=self.course_key, group_type=CourseUserGroup.COHORT,
        )
        UnregisteredLearnerCohortAssignments.objects.create(
            course_user_group=cohort, course_id=self.course_key, email=email,
        )
        GeneratedCertificateFactory(course_id=self.course_key, user=user, name="Name")
        SoftwareSecurePhotoVerification.objects.create(user=user, name="Name", face_image_url="https://face")

        article = Article.objects.create()
        plugin = RevisionPlugin.objects.create(article_id=article.id)
        RevisionPluginRevision.objects.create(revision_number=1, ip_address="1.1.1.1", plugin=plugin, user=user)
        ArticleRevision.objects.create(ip_address="1.1.1.1", user=user, article=article)
        PendingNameChange.objects.create(user=user, new_name="New Name", rationale="Because")
        ManualEnrollmentAudit.objects.create(
            enrollment=CourseEnrollment.objects.create(user=user, course_id=self.course_key),
            reason="Reason", enrolled_email=email,
        )
        provider, _ = CreditProvider.objects.get_or_create(provider_id="provider")
        course, _ = CreditCourse.objects.get_or_create(course_key=self.course_key)
        CreditRequest.objects.create(
            uuid=f"request{user.id}", username=user.username, course=course, provider=provider,
            parameters={"name": "Name"},
        )
        requirement, _ = CreditRequirement.objects.get_or_create(course=course, namespace="grade", name="grade")
        CreditRequirementStatus.objects.create(
            username=user.username, requirement=requirement, reason={"name": "Name"},
        )
        ApiAccessRequest.objects.create(
            user=user, site=Site.objects.get_current(), website="https://site", company_address="Road",
            company_name="Company", reason="Reason",
        )
        UserSocialAuth.objects.create(user=user, provider="provider", uid=email)
        VerificationAttempt.objects.create(user=user, name="Name", status="created")
        form, _ = SurveyForm.objects.get_or_create(name="form", defaults={"form": "<input name='field'/>"})
        SurveyAnswer.objects.create(user=user, form=form, field_name="field", field_value="Answer")
        ProgramEnrollment.objects.create(
            user=user, external_user_key=f"key{user.id}", program_uuid="0" * 32, curriculum_uuid="0" * 32,
            status="enrolled",
        )
        # Set last, because saving the account clears it. The stored country is left blank,
        # so that erasing the profile does not clear it too.
        cache.set(UserProfile.country_cache_key_name(user.id), "TL")
        return record

    def holdings(self, record):
        """Return what is held about the record's account, in terms that two accounts can share."""
        user = User.objects.get(id=record.user_id)
        profile = UserProfile.objects.get(user=user)
        names = {record.original_username: "original", record.retired_username: "retired"}
        emails = {record.original_email: "original", record.retired_email: "retired"}
        credit_request = CreditRequest.objects.get(username__in=names)
        requirement = CreditRequirementStatus.objects.get(username__in=names)
        return {
            "account": (names[user.username], emails[user.email], user.first_name, user.last_name, user.is_active),
            "profile": [
                getattr(profile, field) for field in (
                    "name", "meta", "location", "year_of_birth", "gender", "mailing_address", "city",
                    "bio", "phone_number", "profile_image_uploaded_at",
                )
            ],
            "social_links": profile.social_links.count(),
            "country_cache": cache.get(UserProfile.country_cache_key_name(user.id)),
            "entitlement_notes": CourseEntitlementSupportDetail.objects.get(entitlement__user=user).comments,
            "email_change": PendingEmailChange.objects.filter(user=user).count(),
            "org_tags": UserOrgTag.objects.filter(user=user).count(),
            "secondary_email_change": PendingSecondaryEmailChange.objects.filter(user=user).count(),
            "recovery_email": AccountRecovery.objects.filter(user=user).count(),
            "enrollment_allowed": CourseEnrollmentAllowed.objects.filter(email=record.original_email).count(),
            "cohort_assignment": UnregisteredLearnerCohortAssignments.objects.filter(
                email=record.original_email,
            ).count(),
            "certificate_name": GeneratedCertificate.objects.get(user=user).name,
            "photo_verification": SoftwareSecurePhotoVerification.objects.get(user=user).name,
            "wiki_plugin_address": RevisionPluginRevision.objects.get(user=user).ip_address,
            "wiki_article_address": ArticleRevision.objects.get(user=user).ip_address,
            "name_change": PendingNameChange.objects.filter(user=user).count(),
            "enrollment_audit": [
                (emails.get(audit.enrolled_email, audit.enrolled_email), audit.reason)
                for audit in ManualEnrollmentAudit.objects.filter(enrollment__user=user)
            ],
            "credit_request": (names[credit_request.username], credit_request.parameters),
            "credit_requirement": (names[requirement.username], requirement.reason),
            "api_access_request": list(ApiAccessRequest.objects.filter(user=user).values_list(
                "website", "company_address", "company_name", "reason",
            )),
            "social_auth_history": UserSocialAuth.history.model.objects.filter(user_id=user.id).count(),
            "verification_attempts": VerificationAttempt.objects.filter(user=user).count(),
            "survey_answers": SurveyAnswer.objects.get(user=user).field_value,
            "program_enrollment": ProgramEnrollment.objects.get(user=user).external_user_key == f"key{user.id}",
            "course_email_optouts": Optout.objects.filter(user=user).count(),
        }

    def signals_about(self, record):
        """Return the signals sent for this record, in terms that two accounts can share."""
        terms = {
            record.original_email: "original email",
            record.retired_email: "retired email",
            record.retired_username: "retired username",
        }
        return [
            (signal, sender, {
                key: "the account" if key == "user" and value.id == record.user_id else terms[value]
                for key, value in kwargs.items()
            })
            for signal, sender, kwargs in self.signals
        ]

    def erase(self, version, scope, record):
        """Ask ``version`` to run the erasure of this scope on the record's account."""
        if version == "v1":
            return self.client.post(
                reverse(self.ADDRESSES[scope]), {"username": record.original_username}, format="json",
            )
        url = reverse("user_v2:retirement-erasure", args=[record.original_username])
        return self.client.post(url, {"scope": scope}, format="json")

    def test_both_versions_erase_the_same_data_and_send_the_same_signals(self):
        for scope in SCOPES:
            outcomes = {}
            for version in ("v1", "v2"):
                record = self.retiring_account()
                before = self.holdings(record)
                self.signals.clear()
                self.get_image_names.reset_mock()
                self.remove_images.reset_mock()
                assert self.erase(version, scope, record).status_code == 204
                after = self.holdings(record)
                changed = {key for key, value in after.items() if value != before[key]}
                assert changed == self.CHANGES[scope], (version, scope)
                images = [
                    ["original" if name == record.original_username else name for name in call.args]
                    for call in self.get_image_names.call_args_list
                ]
                assert self.remove_images.call_count == len(images)
                outcomes[version] = (after, self.signals_about(record), images)
            assert outcomes["v1"] == outcomes["v2"], scope
            assert outcomes["v2"][1], scope

    def test_both_versions_erase_at_the_same_nine_steps_and_refuse_the_other_thirteen(self):
        admitted = {(version, scope): set() for version, scope in product(("v1", "v2"), SCOPES)}
        states = list(RetirementState.objects.all())
        for state, (version, scope) in product(states, admitted):
            record = create_retirement_status(UserFactory(), state=state)
            witness = PendingEmailChange if scope == "lms_core" else PendingNameChange
            if scope == "lms_core":
                PendingEmailChangeFactory(user=record.user, activation_key=f"key{record.user_id}")
            else:
                PendingNameChange.objects.create(user=record.user, new_name="New Name", rationale="Because")
            status = self.erase(version, scope, record).status_code
            refusal = {"v1": 400, "v2": 409}[version]
            assert status in (204, refusal), (version, scope, state.state_name)
            assert witness.objects.filter(user=record.user).exists() is (status == refusal), state.state_name
            if status == 204:
                admitted[version, scope].add(state.state_name)
        working = {
            "LOCKING_ACCOUNT", "RETIRING_CREDENTIALS", "RETIRING_ECOM", "RETIRING_FORUMS",
            "RETIRING_EMAIL_LISTS", "RETIRING_ENROLLMENTS", "RETIRING_NOTES", "RETIRING_LMS",
            "ADDING_TO_PARTNER_QUEUE",
        }
        assert len(states) - len(working) == 13
        assert all(steps == working for steps in admitted.values()), admitted

    def test_an_erasure_that_fails_part_way_is_kept_by_v1_and_undone_by_v2(self):
        # Each scope fails at its last signal, after everything else has been erased.
        for scope, signal in (("lms_core", USER_RETIRE_LMS_CRITICAL), ("lms_misc", USER_RETIRE_MAILINGS)):
            responses, changed = {}, {}
            for version in ("v1", "v2"):
                record = self.retiring_account()
                before = self.holdings(record)
                with mock.patch.object(signal, "send", side_effect=RuntimeError("secret detail")):
                    responses[version] = self.erase(version, scope, record)
                after = self.holdings(record)
                changed[version] = {key for key, value in after.items() if value != before[key]}
            assert (responses["v1"].status_code, responses["v2"].status_code) == (500, 500), scope
            assert "secret detail" in responses["v1"].content.decode()
            assert "secret detail" not in responses["v2"].content.decode()
            assert responses["v2"].json()["type"] == error_type_uri("internal"), scope
            assert changed["v1"], scope
            assert changed["v2"] <= {"country_cache"}, scope


def enroll(user, *orgs):
    """Enroll the account in one course of each organization."""
    # In bulk, so no signal goes looking for the course itself.
    CourseEnrollment.objects.bulk_create(
        CourseEnrollment(user=user, course_id=CourseKey.from_string(f"course-v1:{org}+C1+R1")) for org in orgs
    )


def queue(user, **fields):
    """Return a partner report waiting for the account, as the pipeline leaves it."""
    return UserRetirementPartnerReportingStatus.objects.create(
        user=user,
        original_username=user.username,
        original_email=user.email,
        original_name=f"Name of {user.username}",
        **fields,
    )


def queued():
    """Return every partner report as it is stored."""
    return list(UserRetirementPartnerReportingStatus.objects.order_by("id").values())


def taken():
    """Return the usernames whose partner report is marked as being processed."""
    return set(UserRetirementPartnerReportingStatus.objects.filter(is_being_processed=True).values_list(
        "original_username", flat=True,
    ))


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementPartnerReportClaimTests(_RetirementTestCase):
    """Behaviour of POST /api/user/v2/retirement_partner_reports/."""

    URL = "/api/user/v2/retirement_partner_reports/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        enroll(cls.subject, "zebra", "outdated_entry", "acme")
        cls.entry = queue(cls.subject)
        cls.second, cls.claimed = UserFactory(username="second"), UserFactory(username="claimed")
        queue(cls.second)
        queue(cls.claimed, is_being_processed=True)

    def claim(self, body=None, query="", caller="worker", scheme="jwt"):
        """Ask for the waiting partner reports as ``caller``."""
        return self.change_as(caller, scheme, "post", f"{self.URL}{query}", body)

    def expected(self, username, orgs):
        """Return the report this account is expected to be answered with, from its stored entry."""
        entry = UserRetirementPartnerReportingStatus.objects.get(original_username=username)
        return {
            "user_id": entry.user_id,
            "original_username": entry.original_username,
            "original_email": entry.original_email,
            "original_name": entry.original_name,
            "orgs": orgs,
            "created": DateTimeField().to_representation(entry.created),
        }

    @ddt.data(*product(SCHEMES, ALLOWED_CALLERS))
    @ddt.unpack
    def test_callers_allowed_to_retire_accounts_take_the_waiting_reports(self, scheme, caller):
        response = self.claim(caller=caller, scheme=scheme)
        assert response.status_code == 200
        assert response.json() == [self.expected("subject.a", ["acme", "zebra"]), self.expected("second", [])]
        assert taken() == {"subject.a", "second", "claimed"}

    @ddt.data(*product(SCHEMES, REFUSED_CALLERS))
    @ddt.unpack
    def test_other_callers_take_nothing(self, scheme, caller):
        before = queued()
        self.assert_problem(self.claim(caller=caller, scheme=scheme), 403, "authz")
        assert queued() == before

    def test_requires_a_signed_in_caller(self):
        before = queued()
        self.assert_problem(self.client.post(self.URL), 401, "authn")
        assert queued() == before

    @ddt.data((False, 200), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        before = queued()
        response = self.client.post(self.URL, HTTP_AUTHORIZATION=f"JWT {token}")
        assert response.status_code == expected
        assert (queued() == before) is is_restricted

    @ddt.data(None, {})
    def test_no_body_and_an_empty_body_are_both_taken(self, body):
        assert len(self.claim(body).json()) == 2

    def test_a_report_is_handed_out_once(self):
        assert len(self.claim().json()) == 2
        response = self.claim()
        assert (response.status_code, response.json()) == (200, [])

    def test_a_claim_changes_only_the_mark_of_what_it_returns(self):
        records, entries = self.stored(), queued()
        assert self.claim(query="?limit=1").status_code == 200
        entries[0]["is_being_processed"] = True
        assert queued() == entries
        assert self.stored() == records

    def test_a_limit_takes_the_oldest_reports_and_leaves_the_rest_waiting(self):
        assert [report["original_username"] for report in self.claim(query="?limit=1").json()] == ["subject.a"]
        assert taken() == {"subject.a", "claimed"}
        assert [report["original_username"] for report in self.claim(query="?limit=1").json()] == ["second"]

    @ddt.data(("?limit=100", 100), ("", 101))
    @ddt.unpack
    def test_a_claim_takes_up_to_the_limit_and_everything_without_one(self, query, count):
        for number in range(99):
            queue(UserFactory(username=f"more{number}"))
        response = self.claim(query=query)
        assert len(response.json()) == count
        assert taken() == {report["original_username"] for report in response.json()} | {"claimed"}

    @ddt.data("0", "101", "-1", "1.5", "all", "")
    def test_an_unusable_limit_takes_nothing(self, limit):
        before = queued()
        response = self.claim(query=f"?limit={limit}")
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == {"limit"}
        assert queued() == before

    @ddt.data("limits", "page", "page_size")
    def test_an_unknown_query_parameter_takes_nothing(self, name):
        before = queued()
        response = self.claim(query=f"?{name}=1")
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == {name}
        assert queued() == before

    @ddt.data(({"limit": 1}, "limit"), ([], "non_field_errors"))
    @ddt.unpack
    def test_a_body_takes_nothing(self, body, field):
        before = queued()
        response = self.claim(body)
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == {field}
        assert queued() == before

    @ddt.data(*product(
        SCHEMES,
        (("limit=1", "application/x-www-form-urlencoded"), (None, "multipart")),
    ))
    @ddt.unpack
    def test_a_form_body_takes_nothing(self, scheme, form):
        body, content_type = form
        before = queued()
        headers = {}
        if scheme == "session":
            self.login(self.worker)
        else:
            headers["HTTP_AUTHORIZATION"] = f"JWT {create_jwt_for_user(self.worker)}"
        if body is None:
            response = self.client.post(self.URL, {"limit": 1}, format=content_type, **headers)
        else:
            response = self.client.post(self.URL, body, content_type=content_type, **headers)
        assert response.status_code == 415
        assert queued() == before

    def test_the_drivers_empty_json_request_is_taken(self):
        token = create_jwt_for_user(self.worker)
        response = self.client.post(
            self.URL, "", content_type="application/json", HTTP_AUTHORIZATION=f"JWT {token}",
        )
        assert len(response.json()) == 2

    def test_a_report_queued_while_the_answer_is_built_stays_waiting(self):
        build = views._partner_report  # pylint: disable=protected-access

        def queue_another(entry):
            if not User.objects.filter(username="late").exists():
                queue(UserFactory(username="late"))
            return build(entry)

        with mock.patch.object(views, "_partner_report", side_effect=queue_another):
            response = self.claim()
        assert [report["original_username"] for report in response.json()] == ["subject.a", "second"]
        assert taken() == {"subject.a", "second", "claimed"}

    def test_a_claim_that_fails_part_way_marks_nothing(self):
        before = queued()
        build = views._partner_report  # pylint: disable=protected-access

        def fail_on_the_second(entry):
            if entry.original_username == "second":
                raise RuntimeError("secret detail")
            return build(entry)

        with mock.patch.object(views, "_partner_report", side_effect=fail_on_the_second):
            response = self.claim()
        self.assert_problem(response, 500, "internal")
        assert "secret detail" not in response.content.decode()
        assert queued() == before

    def test_the_enrollments_are_read_once_however_many_reports_wait(self):
        self.login(self.worker)
        with CaptureQueriesContext(connection) as captured:
            assert len(self.client.post(self.URL).json()) == 2
        assert sum('FROM "student_courseenrollment"' in query["sql"].replace("`", '"') for query in captured) == 1

    def test_the_published_claim_takes_a_limit_and_no_body(self):
        document = yaml.safe_load(self.client.get("/lms-api/schema/").content)
        operation = document["paths"][self.URL]["post"]
        assert "requestBody" not in operation
        [limit] = operation["parameters"]
        assert (limit["name"], limit["in"], limit.get("required", False)) == ("limit", "query", False)
        assert (limit["schema"]["minimum"], limit["schema"]["maximum"]) == (1, 100)
        answer = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert answer == {"type": "array", "items": {"$ref": "#/components/schemas/RetirementPartnerReport"}}
        component = document["components"]["schemas"]["RetirementPartnerReport"]
        assert sorted(component["properties"]) == [
            "created", "orgs", "original_email", "original_name", "original_username", "user_id",
        ]


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementPartnerReportQueueTests(_RetirementTestCase):
    """Behaviour of PUT /api/user/v2/retirement_partner_reports/{username}/."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        enroll(cls.subject, "acme")

    def url(self, username="subject.a"):
        """Return the address of the partner report of the account under this name."""
        return f"/api/user/v2/retirement_partner_reports/{username}/"

    def put(self, username="subject.a", body=None, caller="worker", scheme="jwt"):
        """Ask for the account retiring under ``username`` to be queued, as ``caller``."""
        return self.change_as(caller, scheme, "put", self.url(username), body)

    def reports(self):
        """Return what each stored partner report says."""
        return list(UserRetirementPartnerReportingStatus.objects.values_list(
            "user_id", "original_username", "original_email", "original_name", "is_being_processed",
        ))

    def queued_subject(self):
        """Return what the report of the subject says once it is queued."""
        record = self.record
        return (self.subject.id, record.original_username, record.original_email, record.original_name, False)

    @ddt.data(*product(SCHEMES, ALLOWED_CALLERS))
    @ddt.unpack
    def test_callers_allowed_to_retire_accounts_queue_a_retiring_account(self, scheme, caller):
        response = self.put(caller=caller, scheme=scheme)
        assert response.status_code == 204
        assert response.content == b""
        assert self.reports() == [self.queued_subject()]

    @ddt.data(*product(SCHEMES, REFUSED_CALLERS))
    @ddt.unpack
    def test_other_callers_queue_nothing(self, scheme, caller):
        self.assert_problem(self.put(caller=caller, scheme=scheme), 403, "authz")
        assert not self.reports()

    def test_requires_a_signed_in_caller(self):
        self.assert_problem(self.client.put(self.url()), 401, "authn")
        assert not self.reports()

    @ddt.data((False, 204), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        response = self.client.put(self.url(), HTTP_AUTHORIZATION=f"JWT {token}")
        assert response.status_code == expected
        assert bool(self.reports()) is not is_restricted

    def test_queueing_leaves_the_account_and_its_retirement_as_they_are(self):
        before = self.stored()
        assert self.put().status_code == 204
        assert self.stored() == before

    @ddt.data((), ("outdated_entry",))
    def test_an_account_no_organization_has_to_hear_of_is_not_queued(self, orgs):
        CourseEnrollment.objects.filter(user=self.subject).delete()
        enroll(self.subject, *orgs)
        assert self.put().status_code == 204
        assert not self.reports()

    @ddt.data(False, True)
    def test_queueing_an_account_again_changes_nothing(self, is_being_processed):
        assert self.put().status_code == 204
        UserRetirementPartnerReportingStatus.objects.update(is_being_processed=is_being_processed)
        before = queued()
        assert self.put().status_code == 204
        assert queued() == before

    def test_a_retirement_at_a_step_that_admits_no_work_is_refused(self):
        UserRetirementStatus.objects.filter(id=self.record.id).update(current_state=self.states["PENDING"])
        response = self.put()
        self.assert_problem(response, 409, "user/retirement-state-conflict")
        assert response.json()["detail"] == "The retirement stands at a step that admits no partner report."
        assert not self.reports()

    @ddt.data("ghost", "learner", "Subject.A")
    def test_a_name_with_no_record_is_not_found(self, name):
        self.assert_problem(self.put(name), 404, "not-found")
        assert not self.reports()

    def test_the_hashed_name_does_not_queue(self):
        self.hash_account_name(self.record)
        self.assert_problem(self.put(self.record.retired_username), 404, "not-found")
        assert not self.reports()
        assert self.put().status_code == 204

    def test_a_name_two_records_share_queues_neither(self):
        newcomer = self.give_the_freed_name_to_a_new_account()
        enroll(newcomer, "acme")
        create_retirement_status(newcomer)
        self.assert_problem(self.put(), 400, "user/ambiguous-account-name")
        assert not self.reports()

    def test_a_body_field_is_refused(self):
        response = self.put(body={"username": "subject.a"})
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == {"username"}
        assert not self.reports()

    def test_the_published_operation_takes_no_body(self):
        document = yaml.safe_load(self.client.get("/lms-api/schema/").content)
        operation = document["paths"]["/api/user/v2/retirement_partner_reports/{username}/"]["put"]
        assert "requestBody" not in operation
        assert [(param["name"], param["in"]) for param in operation["parameters"]] == [("username", "path")]
        assert sorted(operation["responses"]) == ["204", "400", "401", "403", "404", "409", "415"]


@skip_unless_lms
@pytest.mark.usefixtures("setup_retirement_states")
class RetirementPartnerReportParityTests(APITestCase):
    """v1 and v2 queue and hand out the same partner reports."""

    URL = "/api/user/v2/retirement_partner_reports/"

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(UserFactory(is_superuser=True))
        # The statuses of v1's failures are compared too.
        self.client.raise_request_exception = False

    def queue_on(self, version, username):
        """Ask ``version`` to queue the account retiring under this name."""
        if version == "v1":
            return self.client.put(
                reverse("accounts_retirement_partner_report"), {"username": username}, format="json",
            )
        return self.client.put(reverse("user_v2:retirement-partner-report-detail", args=[username]))

    def claim_on(self, version):
        """Ask ``version`` for the waiting reports."""
        if version == "v1":
            return self.client.post(reverse("accounts_retirement_partner_report"))
        return self.client.post(reverse("user_v2:retirement-partner-report-list"))

    def test_the_address_is_the_published_one(self):
        assert reverse("user_v2:retirement-partner-report-list") == self.URL

    def test_both_versions_queue_at_the_same_nine_steps_and_refuse_the_other_thirteen(self):
        states = list(RetirementState.objects.all())
        admitted = {"v1": set(), "v2": set()}
        for state, version in product(states, admitted):
            record = create_retirement_status(UserFactory(), state=state)
            enroll(record.user, "acme")
            status = self.queue_on(version, record.original_username).status_code
            queued_now = UserRetirementPartnerReportingStatus.objects.filter(user=record.user).exists()
            # v1 does not catch the refusal of the step, so it answers 500.
            assert status in (204, {"v1": 500, "v2": 409}[version]), (version, state.state_name)
            assert queued_now is (status == 204), (version, state.state_name)
            if status == 204:
                admitted[version].add(state.state_name)
        assert len(states) - len(admitted["v1"]) == 13
        assert admitted["v1"] == admitted["v2"]

    def test_both_versions_queue_the_same_accounts_under_the_same_names(self):
        state = RetirementState.objects.get(state_name="ADDING_TO_PARTNER_QUEUE")
        outcomes = {}
        for orgs in ((), ("outdated_entry",), ("acme",), ("outdated_entry", "acme", "zebra")):
            for version in ("v1", "v2"):
                record = create_retirement_status(UserFactory(), state=state)
                enroll(record.user, *orgs)
                assert self.queue_on(version, record.original_username).status_code == 204
                stored = list(UserRetirementPartnerReportingStatus.objects.filter(user=record.user).values_list(
                    "original_username", "original_email", "original_name", "is_being_processed",
                ))
                expected = (record.original_username, record.original_email, record.original_name, False)
                assert stored == ([expected] if "acme" in orgs else []), (version, orgs)
                outcomes[version] = len(stored)
            assert outcomes["v1"] == outcomes["v2"], orgs

    def test_both_versions_report_no_record_under_an_unknown_name(self):
        assert [self.queue_on(version, "ghost").status_code for version in ("v1", "v2")] == [404, 404]

    def test_the_copied_organization_lookup_matches_v1(self):
        courses = ("acme", "acme", "outdated_entry", "", None, "zebra")
        enrollments = [SimpleNamespace(course_id=SimpleNamespace(org=org)) for org in courses]
        user = SimpleNamespace(courseenrollment_set=SimpleNamespace(all=lambda: enrollments))
        v1 = AccountRetirementPartnerReportView._get_orgs_for_user(user)  # pylint: disable=protected-access
        assert views._orgs_of(user) == v1 == {"acme", "zebra"}  # pylint: disable=protected-access

    def test_both_versions_hand_out_and_mark_the_same_reports(self):
        for number, orgs in enumerate((("zebra", "acme", "outdated_entry"), (), ("acme",), ("acme",))):
            user = UserFactory(username=f"learner{number}")
            enroll(user, *orgs)
            queue(user, is_being_processed=number == 3)
        before = taken()
        outcomes = {}
        for version in ("v1", "v2"):
            UserRetirementPartnerReportingStatus.objects.exclude(original_username__in=before).update(
                is_being_processed=False,
            )
            response = self.claim_on(version)
            assert response.status_code == 200
            reports = response.json()
            for report in reports:
                # v1 lists the organizations in no particular order.
                report["orgs"] = sorted(report["orgs"])
            outcomes[version] = (reports, taken())
        assert [report["original_username"] for report in outcomes["v2"][0]] == ["learner0", "learner1", "learner2"]
        assert outcomes["v1"] == outcomes["v2"]

    def test_a_report_queued_during_a_claim_is_marked_by_v1_and_left_waiting_by_v2(self):
        # v1 marks whatever waits when it is done, so the newcomer is never reported.
        builders = {
            "v1": (AccountRetirementPartnerReportView, "_get_orgs_for_user"),
            "v2": (views, "_orgs_of"),
        }
        marked = {}
        for version, (owner, name) in builders.items():
            UserRetirementPartnerReportingStatus.objects.all().delete()
            queue(UserFactory(username=f"{version}-first"))

            def queue_another(user, version=version):
                queue(UserFactory(username=f"{version}-late"))
                return set()

            with mock.patch.object(owner, name, side_effect=queue_another):
                reports = self.claim_on(version).json()
            assert [report["original_username"] for report in reports] == [f"{version}-first"]
            marked[version] = taken()
        assert marked == {"v1": {"v1-first", "v1-late"}, "v2": {"v2-first"}}


CLEANUP_URL = "/api/user/v2/retirement_cleanups/"
REPORT_CLEANUP_URL = "/api/user/v2/retirement_partner_report_cleanups/"
CLEANUP_URLS = (CLEANUP_URL, REPORT_CLEANUP_URL)


def complete_state():
    """Return the COMPLETE step, creating it where the fixture has not."""
    return RetirementState.objects.get_or_create(
        state_name="COMPLETE",
        defaults={"state_execution_order": 30, "required": True, "is_dead_end_state": True},
    )[0]


def retiring(name, state):
    """
    Return a retirement record requested under ``name``, standing at ``state``.

    The name is written by queryset update: registration refuses a retired name,
    so records that share one come only from older data.
    """
    record = create_retirement_status(UserFactory(), state=state)
    UserRetirementStatus.objects.filter(id=record.id).update(original_username=name)
    return UserRetirementStatus.objects.get(id=record.id)


def stored_report(name, **fields):
    """Return a partner report under ``name``, which may be one an older report already holds."""
    entry = queue(UserFactory(), **fields)
    UserRetirementPartnerReportingStatus.objects.filter(id=entry.id).update(original_username=name)
    return UserRetirementPartnerReportingStatus.objects.get(id=entry.id)


def records_left():
    """Return every retirement record as it is stored."""
    return list(UserRetirementStatus.objects.order_by("id").values())


def answered(response):
    """Return the name and outcome of each result, in the order answered."""
    assert response.status_code == 200, response.content
    assert set(response.json()) == {"results"}
    return [(result["username"], result["outcome"]) for result in response.json()["results"]]


class _CleanupTestCase(_RetirementTestCase):
    """One finished and one unfinished entry of each kind, on top of the shared callers."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.states["COMPLETE"] = complete_state()
        cls.done = retiring("done.a", cls.states["COMPLETE"])
        cls.other = retiring("other", cls.states["COMPLETE"])
        cls.taken_report = stored_report("done.a", is_being_processed=True)
        cls.waiting_report = stored_report("waiting")

    def clean(self, names, url=CLEANUP_URL, caller="worker", scheme="jwt"):
        """Ask for the entries under ``names`` to be cleaned up, as ``caller``."""
        return self.change_as(caller, scheme, "post", url, {"usernames": names})

    def everything(self):
        """Return every row a cleanup could touch."""
        return self.stored() + [queued()]


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementCleanupRequestTests(_CleanupTestCase):
    """Who may call the two cleanups, and what a request to them may hold."""

    @ddt.data(*product(CLEANUP_URLS, SCHEMES, ALLOWED_CALLERS))
    @ddt.unpack
    def test_callers_allowed_to_retire_accounts_clean_up(self, url, scheme, caller):
        response = self.clean(["done.a"], url, caller, scheme)
        assert answered(response) == [("done.a", "deleted")]

    @ddt.data(*product(CLEANUP_URLS, SCHEMES, REFUSED_CALLERS))
    @ddt.unpack
    def test_other_callers_delete_nothing(self, url, scheme, caller):
        before = self.everything()
        self.assert_problem(self.clean(["done.a"], url, caller, scheme), 403, "authz")
        assert self.everything() == before

    @ddt.data(*CLEANUP_URLS)
    def test_a_cleanup_requires_a_signed_in_caller(self, url):
        before = self.everything()
        self.assert_problem(self.client.post(url, {"usernames": ["done.a"]}, format="json"), 401, "authn")
        assert self.everything() == before

    @ddt.data(*product(CLEANUP_URLS, ((False, 200), (True, 403))))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, url, case):
        is_restricted, expected = case
        token = create_jwt_for_user(self.superuser, additional_claims={"is_restricted": is_restricted})
        before = self.everything()
        response = self.client.post(
            url, {"usernames": ["done.a"]}, format="json", HTTP_AUTHORIZATION=f"JWT {token}",
        )
        assert response.status_code == expected
        assert (self.everything() == before) is is_restricted

    @ddt.data(*product(CLEANUP_URLS, (
        ({}, {"usernames"}),
        ({"usernames": []}, {"usernames"}),
        ({"usernames": "done.a"}, {"usernames"}),
        ({"usernames": None}, {"usernames"}),
        ({"usernames": ["done.a", None, ""]}, {"usernames[1]", "usernames[2]"}),
        ({"usernames": ["done.a", {"original_username": "done.a"}]}, {"usernames[1]"}),
        ({"usernames": ["done.a"], "dry_run": True}, {"dry_run"}),
        ({"usernames": ["done.a", ""], "limit": 1}, {"usernames[1]", "limit"}),
        ([{"original_username": "done.a"}], {"non_field_errors"}),
    )))
    @ddt.unpack
    def test_an_unusable_body_deletes_nothing(self, url, case):
        body, fields = case
        before = self.everything()
        response = self.change_as("worker", "jwt", "post", url, body)
        self.assert_problem(response, 400, "validation")
        assert set(response.json()["errors"]) == fields
        assert self.everything() == before

    @ddt.data(*product(CLEANUP_URLS, ("dry_run", "usernames", "limit")))
    @ddt.unpack
    def test_a_query_parameter_deletes_nothing(self, url, name):
        before = self.everything()
        response = self.clean(["done.a"], f"{url}?{name}=1")
        self.assert_problem(response, 400, "validation")
        assert response.json()["errors"] == {name: ["This request takes no query parameter."]}
        assert self.everything() == before

    @ddt.data(*product(
        CLEANUP_URLS,
        SCHEMES,
        (("usernames=done.a", "application/x-www-form-urlencoded"), (None, "multipart")),
    ))
    @ddt.unpack
    def test_a_form_body_deletes_nothing(self, url, scheme, form):
        body, content_type = form
        before = self.everything()
        headers = {}
        if scheme == "session":
            self.login(self.worker)
        else:
            headers["HTTP_AUTHORIZATION"] = f"JWT {create_jwt_for_user(self.worker)}"
        if body is None:
            response = self.client.post(url, {"usernames": ["done.a"]}, format=content_type, **headers)
        else:
            response = self.client.post(url, body, content_type=content_type, **headers)
        assert response.status_code == 415
        assert self.everything() == before

    @ddt.data(*CLEANUP_URLS)
    def test_a_name_is_compared_as_it_is_sent(self, url):
        before = self.everything()
        names = [" done.a", "done.a ", "DONE.A"]
        assert answered(self.clean(names, url)) == [(name, "already_absent") for name in names]
        assert self.everything() == before

    @ddt.data(*CLEANUP_URLS)
    def test_each_name_is_answered_once_in_the_order_first_sent(self, url):
        response = self.clean(["ghost", "done.a", "ghost", "done.a"], url)
        assert answered(response) == [("ghost", "already_absent"), ("done.a", "deleted")]

    @ddt.data(*CLEANUP_URLS)
    def test_a_repeated_cleanup_finds_nothing_left(self, url):
        assert answered(self.clean(["done.a"], url)) == [("done.a", "deleted")]
        before = self.everything()
        assert answered(self.clean(["done.a"], url)) == [("done.a", "already_absent")]
        assert self.everything() == before

    @ddt.data(*CLEANUP_URLS)
    def test_a_failed_delete_changes_nothing_and_tells_nothing(self, url):
        before = self.everything()
        with mock.patch.object(QuerySet, "delete", side_effect=RuntimeError("secret detail")):
            response = self.clean(["done.a"], url)
        self.assert_problem(response, 500, "internal")
        assert "secret detail" not in response.content.decode()
        assert self.everything() == before

    @ddt.data(*CLEANUP_URLS)
    def test_the_published_cleanup(self, url):
        document = yaml.safe_load(self.client.get("/lms-api/schema/").content)
        operation = document["paths"][url]["post"]
        schemas = document["components"]["schemas"]
        assert "parameters" not in operation
        assert sorted(operation["responses"]) == ["200", "400", "401", "403", "415"]
        request = operation["requestBody"]["content"]["application/json"]["schema"]
        assert request == {"$ref": "#/components/schemas/RetirementCleanupRequest"}
        assert schemas["RetirementCleanupRequest"]["required"] == ["usernames"]
        answer = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert answer == {"$ref": "#/components/schemas/RetirementCleanup"}
        [outcome] = schemas["RetirementCleanupResult"]["properties"]["outcome"]["allOf"]
        assert outcome["$ref"] == "#/components/schemas/RetirementCleanupOutcomeEnum"
        assert schemas["RetirementCleanupOutcomeEnum"]["enum"] == ["deleted", "skipped", "already_absent"]
        assert "OutcomeEnum" not in schemas


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementCleanupTests(_CleanupTestCase):
    """Which records POST /api/user/v2/retirement_cleanups/ deletes."""

    def test_only_the_finished_records_named_are_redacted_and_deleted(self):
        expected = [row for row in records_left() if row["id"] != self.done.id]
        accounts, reports = self.stored()[1:], queued()
        response = self.clean(["done.a", "subject.a", "ghost"])
        assert answered(response) == [("done.a", "deleted"), ("subject.a", "skipped"), ("ghost", "already_absent")]
        assert records_left() == expected
        assert self.stored()[1:] == accounts
        assert queued() == reports

    def test_a_record_is_redacted_before_it_is_deleted(self):
        deleted = []

        def note(instance, **_):
            deleted.append((instance.id, instance.original_username, instance.original_email, instance.original_name))

        pre_delete.connect(note, sender=UserRetirementStatus)
        self.addCleanup(pre_delete.disconnect, note, sender=UserRetirementStatus)
        assert self.clean(["done.a"]).status_code == 200
        assert deleted == [(
            self.done.id, "redacted-before-delete", "redacted-before-delete@safe.com", "redacted-before-delete",
        )]

    def test_an_unfinished_record_under_a_finished_ones_name_is_left(self):
        twin = retiring("done.a", self.states["LOCKING_ACCOUNT"])
        expected = [row for row in records_left() if row["id"] != self.done.id]
        assert answered(self.clean(["done.a"])) == [("done.a", "deleted")]
        assert records_left() == expected
        assert answered(self.clean(["done.a"])) == [("done.a", "skipped")]
        assert UserRetirementStatus.objects.filter(id=twin.id).exists()

    def test_every_finished_record_under_a_name_is_deleted(self):
        twin = retiring("done.a", self.states["COMPLETE"])
        assert answered(self.clean(["done.a"])) == [("done.a", "deleted")]
        assert not UserRetirementStatus.objects.filter(id__in=[self.done.id, twin.id]).exists()

    def test_a_record_moved_off_complete_while_being_cleaned_up_is_not_deleted(self):
        def move_after_redaction(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.startswith("UPDATE") and "redacted-before-delete" in params:
                UserRetirementStatus.objects.filter(id=self.done.id).update(
                    current_state=self.states["LOCKING_ACCOUNT"],
                )
            return result

        with connection.execute_wrapper(move_after_redaction):
            assert self.clean(["done.a"]).status_code == 200
        assert UserRetirementStatus.objects.filter(id=self.done.id).exists()


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementPartnerReportCleanupTests(_CleanupTestCase):
    """Which entries POST /api/user/v2/retirement_partner_report_cleanups/ deletes."""

    def clean_reports(self, names):
        """Ask for the partner reports under ``names`` to be deleted."""
        return self.clean(names, REPORT_CLEANUP_URL)

    def test_only_the_taken_reports_named_are_deleted(self):
        stored_report("kept", is_being_processed=True)
        expected = [row for row in queued() if row["id"] != self.taken_report.id]
        records = self.stored()
        response = self.clean_reports(["done.a", "waiting", "ghost"])
        assert answered(response) == [("done.a", "deleted"), ("waiting", "skipped"), ("ghost", "already_absent")]
        assert queued() == expected
        assert self.stored() == records

    def test_a_waiting_report_under_a_taken_ones_name_is_left_to_be_claimed(self):
        twin = stored_report("done.a")
        assert answered(self.clean_reports(["done.a"])) == [("done.a", "deleted")]
        assert not UserRetirementPartnerReportingStatus.objects.filter(id=self.taken_report.id).exists()
        claimed = self.change_as("worker", "jwt", "post", "/api/user/v2/retirement_partner_reports/")
        assert twin.user_id in [entry["user_id"] for entry in claimed.json()]

    def test_every_taken_report_under_a_name_is_deleted(self):
        stored_report("done.a", is_being_processed=True)
        assert answered(self.clean_reports(["done.a"])) == [("done.a", "deleted")]
        assert not UserRetirementPartnerReportingStatus.objects.filter(original_username="done.a").exists()


class CleanupNameMatchingTests(APITestCase):
    """A database whose collation ignores case answers more entries than were named."""

    def test_an_entry_differing_only_in_case_is_left(self):
        entries = [SimpleNamespace(id=1, original_username="name"), SimpleNamespace(id=2, original_username="Name")]
        every_case = SimpleNamespace(filter=lambda **_: entries)
        finished, results = views._sort_for_cleanup(  # pylint: disable=protected-access
            every_case, ["Name"], lambda entry: True,
        )
        assert finished == [2]
        assert results == [{"username": "Name", "outcome": "deleted"}]


@pytest.mark.usefixtures("setup_retirement_states")
class _CleanupParityTestCase(APITestCase):
    """The same stored entries, cleaned up by each version in turn."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(UserFactory(is_superuser=True))
        # The statuses of v1's failures are compared too.
        self.client.raise_request_exception = False


@skip_unless_lms
class RetirementCleanupParityTests(_CleanupParityTestCase):
    """v1 and v2 redact and delete the same records, except where a batch holds an unfinished name."""

    def run_on(self, version, seed, names):
        """Store ``seed``, ask ``version`` to clean up ``names``, and return its answer and what is left."""
        UserRetirementStatus.objects.all().delete()
        for name, state in seed:
            retiring(name, RetirementState.objects.get(state_name=state))
        url = reverse(
            "accounts_retirement_cleanup" if version == "v1" else "user_v2:retirement-cleanup-list",
        )
        response = self.client.post(url, {"usernames": names}, format="json")
        left = sorted(UserRetirementStatus.objects.values_list("original_username", "current_state__state_name"))
        return response, left

    def both(self, seed, names):
        """Return each version's status, and what each leaves stored."""
        runs = {version: self.run_on(version, seed, names) for version in ("v1", "v2")}
        statuses = (runs["v1"][0].status_code, runs["v2"][0].status_code)
        return statuses, runs["v1"][1], runs["v2"][1], runs["v2"][0]

    def test_the_address_is_the_published_one(self):
        assert reverse("user_v2:retirement-cleanup-list") == CLEANUP_URL

    def test_both_versions_delete_the_same_finished_records(self):
        seed = [("one", "COMPLETE"), ("two", "COMPLETE"), ("kept", "COMPLETE"), ("busy", "PENDING")]
        statuses, v1, v2, _ = self.both(seed, ["one", "two"])
        assert statuses == (204, 200)
        assert v1 == v2 == [("busy", "PENDING"), ("kept", "COMPLETE")]

    def test_complete_is_the_only_step_either_version_deletes(self):
        for state in RetirementState.objects.values_list("state_name", flat=True):
            statuses, v1, v2, response = self.both([("one", state)], ["one"])
            finished = state == "COMPLETE"
            assert statuses == (204 if finished else 400, 200), state
            assert v1 == v2 == ([] if finished else [("one", state)]), state
            assert answered(response) == [("one", "deleted" if finished else "skipped")], state

    def test_both_versions_delete_a_finished_record_whose_name_one_in_progress_shares(self):
        seed = [("one", "COMPLETE"), ("one", "LOCKING_ACCOUNT"), ("two", "COMPLETE")]
        statuses, v1, v2, response = self.both(seed, ["one", "two"])
        assert statuses == (204, 200)
        assert v1 == v2 == [("one", "LOCKING_ACCOUNT")]
        assert answered(response) == [("one", "deleted"), ("two", "deleted")]

    def test_v1_refuses_a_batch_over_one_unfinished_or_unknown_name_and_v2_skips_it(self):
        seed = [("one", "COMPLETE"), ("busy", "LOCKING_ACCOUNT")]
        statuses, v1, v2, response = self.both(seed, ["one", "busy", "ghost"])
        assert statuses == (400, 200)
        assert v1 == [("busy", "LOCKING_ACCOUNT"), ("one", "COMPLETE")]
        assert v2 == [("busy", "LOCKING_ACCOUNT")]
        assert answered(response) == [("one", "deleted"), ("busy", "skipped"), ("ghost", "already_absent")]

    def test_v1_refuses_two_finished_records_under_a_name_sent_once_and_v2_deletes_both(self):
        statuses, v1, v2, _ = self.both([("one", "COMPLETE"), ("one", "COMPLETE")], ["one"])
        assert statuses == (400, 200)
        assert (v1, v2) == ([("one", "COMPLETE"), ("one", "COMPLETE")], [])

    def test_v1_refuses_a_name_sent_twice_and_v2_answers_it_once(self):
        statuses, v1, v2, response = self.both([("one", "COMPLETE")], ["one", "one"])
        assert statuses == (400, 200)
        assert (v1, v2) == ([("one", "COMPLETE")], [])
        assert answered(response) == [("one", "deleted")]

    def test_both_versions_redact_the_same_way_before_deleting(self):
        deleted = []

        def note(instance, **_):
            deleted.append((instance.original_username, instance.original_email, instance.original_name))

        pre_delete.connect(note, sender=UserRetirementStatus)
        self.addCleanup(pre_delete.disconnect, note, sender=UserRetirementStatus)
        for version in ("v1", "v2"):
            self.run_on(version, [("one", "COMPLETE")], ["one"])
        assert deleted[0] == deleted[1]
        assert deleted[0][0] == "redacted-before-delete"


@skip_unless_lms
class RetirementPartnerReportCleanupParityTests(_CleanupParityTestCase):
    """v1 and v2 delete the same partner reports, except where a batch holds a name not taken."""

    def run_on(self, version, seed, names):
        """Store ``seed``, ask ``version`` to delete ``names``, and return its answer and what is left."""
        UserRetirementPartnerReportingStatus.objects.all().delete()
        for name, is_taken in seed:
            stored_report(name, is_being_processed=is_taken)
        if version == "v1":
            body = [{"original_username": name} for name in names]
            response = self.client.post(
                reverse("accounts_retirement_partner_report_cleanup"), body, format="json",
            )
        else:
            response = self.client.post(
                reverse("user_v2:retirement-partner-report-cleanup-list"), {"usernames": names}, format="json",
            )
        left = sorted(UserRetirementPartnerReportingStatus.objects.values_list(
            "original_username", "is_being_processed",
        ))
        return response, left

    def both(self, seed, names):
        """Return each version's status, and what each leaves stored."""
        runs = {version: self.run_on(version, seed, names) for version in ("v1", "v2")}
        statuses = (runs["v1"][0].status_code, runs["v2"][0].status_code)
        return statuses, runs["v1"][1], runs["v2"][1], runs["v2"][0]

    def test_the_address_is_the_published_one(self):
        assert reverse("user_v2:retirement-partner-report-cleanup-list") == REPORT_CLEANUP_URL

    def test_both_versions_delete_the_same_taken_reports(self):
        seed = [("one", True), ("two", True), ("kept", True), ("waiting", False)]
        statuses, v1, v2, _ = self.both(seed, ["one", "two"])
        assert statuses == (204, 200)
        assert v1 == v2 == [("kept", True), ("waiting", False)]

    def test_both_versions_delete_a_taken_report_whose_name_a_waiting_one_shares(self):
        statuses, v1, v2, _ = self.both([("one", True), ("one", False)], ["one"])
        assert statuses == (204, 200)
        assert v1 == v2 == [("one", False)]

    def test_both_versions_delete_two_taken_reports_under_a_name_sent_twice(self):
        # What the driver sends when one claim hands out both.
        statuses, v1, v2, _ = self.both([("one", True), ("one", True)], ["one", "one"])
        assert statuses == (204, 200)
        assert v1 == v2 == []

    def test_v1_refuses_two_taken_reports_under_a_name_sent_once_and_v2_deletes_both(self):
        statuses, v1, v2, _ = self.both([("one", True), ("one", True)], ["one"])
        assert statuses == (400, 200)
        assert (v1, v2) == ([("one", True), ("one", True)], [])

    def test_v1_refuses_a_batch_over_one_name_not_taken_and_v2_skips_it(self):
        statuses, v1, v2, response = self.both([("one", True), ("waiting", False)], ["one", "waiting", "ghost"])
        assert statuses == (400, 200)
        assert v1 == [("one", True), ("waiting", False)]
        assert v2 == [("waiting", False)]
        assert answered(response) == [("one", "deleted"), ("waiting", "skipped"), ("ghost", "already_absent")]


REQUEST_URL = "/api/user/v2/retirements/"
WRONG_PASSWORD = "not-the-password"


def requested(user):
    """Return what a retirement request reads or writes about one account, save what names it."""
    account = User.objects.get(id=user.id)
    record = UserRetirementStatus.objects.filter(user=user).first()
    failures = LoginFailures.objects.filter(user=user).first()
    return {
        "record": record and (
            record.current_state.state_name,
            record.last_state.state_name,
            record.original_username == user.username,
            record.original_email == user.email,
            record.original_name,
            record.responses,
        ),
        "requests": UserRetirementRequest.objects.filter(user=user).count(),
        "email_retired": account.email == get_retired_email_by_email(user.email),
        "email_kept": account.email == user.email,
        "usable_password": account.has_usable_password(),
        "active": account.is_active,
        "registrations": Registration.objects.filter(user=user).count(),
        "recovery_addresses": AccountRecovery.objects.filter(user=user).count(),
        "social_logins": UserSocialAuth.objects.filter(user=user).count(),
        "access_tokens": user.oauth2_provider_accesstoken.count(),
        "failures": failures and (failures.failure_count, failures.lockout_until),
    }


class _RequestTestCase(APITestCase):
    """An account with everything a retirement request touches."""

    def make_owner(self, username="owner"):
        """Return an account holding a session-capable password and one of each row a request removes."""
        user = UserFactory(username=username, email=f"{username}@example.com", password=PASSWORD)
        UserProfile.objects.filter(user=user).update(name="Account Owner")
        Registration().register(user)
        AccountRecovery.objects.create(user=user, secondary_email=f"{username}.recovery@example.com", is_active=True)
        UserSocialAuth.objects.create(user=user, provider="provider", uid=username)
        AccessTokenFactory(user=user, application=ApplicationFactory(name=username, user=user))
        return User.objects.get(id=user.id)

    def signed_in(self, user, **options):
        """Return a client holding a session of ``user``."""
        client = APIClient(**options)
        assert client.login(username=user.username, password=PASSWORD)
        return client

    def token(self, user, **claims):
        """Return the header a caller holding a JWT of ``user`` sends."""
        return {"HTTP_AUTHORIZATION": f"JWT {create_jwt_for_user(user, additional_claims=claims or None)}"}

    def assert_problem(self, response, status, slug):
        """Assert an error envelope of this status and type."""
        body = response.json()
        assert (response.status_code, body["status"], body["type"]) == (status, status, error_type_uri(slug))


@skip_unless_lms
@ddt.ddt
@pytest.mark.usefixtures("setup_retirement_states")
class RetirementRequestTests(_RequestTestCase):
    """Behaviour of POST /api/user/v2/retirements/."""

    def setUp(self):
        super().setUp()
        self.owner = self.make_owner()

    def ask(self, password=PASSWORD, client=None, url=REQUEST_URL, **headers):
        """Ask for the owner's retirement, by default in the owner's session."""
        client = client or self.signed_in(self.owner)
        return client.post(url, {"password": password}, format="json", **headers)

    def assert_nothing_requested(self):
        """Assert the account is as it was, with no record and no message."""
        assert not UserRetirementStatus.objects.exists()
        assert not UserRetirementRequest.objects.exists()
        assert User.objects.get(id=self.owner.id).email == self.owner.email
        assert User.objects.get(id=self.owner.id).check_password(PASSWORD)
        assert not mail.outbox

    def failure_count(self):
        """Return the refused attempts counted against the owner."""
        return sum(LoginFailures.objects.filter(user=self.owner).values_list("failure_count", flat=True))

    def test_the_route_is_the_collection_of_retirements(self):
        assert reverse("user_v2:retirement-list") == REQUEST_URL

    @ddt.data(*product(SCHEMES, ("json", "multipart", "urlencoded")))
    @ddt.unpack
    def test_queues_the_callers_own_account_and_tells_its_owner(self, scheme, sent_as):
        bystander = self.make_owner("bystander")
        before = requested(bystander)
        if scheme == "session":
            client, headers = self.signed_in(self.owner), {}
        else:
            client, headers = self.client, self.token(self.owner)
        if sent_as == "urlencoded":
            response = client.post(
                REQUEST_URL, f"password={PASSWORD}", content_type="application/x-www-form-urlencoded", **headers,
            )
        else:
            response = client.post(REQUEST_URL, {"password": PASSWORD}, format=sent_as, **headers)

        assert (response.status_code, response.content) == (204, b"")
        assert requested(self.owner) == {
            "record": ("PENDING", "PENDING", True, True, "Account Owner", mock.ANY),
            "requests": 1,
            "email_retired": True,
            "email_kept": False,
            "usable_password": False,
            "active": True,
            "registrations": 0,
            "recovery_addresses": 0,
            "social_logins": 1,
            "access_tokens": 0,
            "failures": None,
        }
        assert [message.to for message in mail.outbox] == [[self.owner.email]]
        assert requested(bystander) == before

    def test_ends_the_session_it_was_asked_in(self):
        client = self.signed_in(self.owner)
        assert "_auth_user_id" in client.session
        assert self.ask(client=client).status_code == 204
        assert "_auth_user_id" not in client.session
        self.assert_problem(self.ask(client=client), 401, "authn")

    def test_a_password_is_compared_with_its_spaces(self):
        self.owner.set_password(f" {PASSWORD} ")
        self.owner.save()
        client = APIClient()
        client.force_authenticate(self.owner)
        self.assert_problem(self.ask(PASSWORD, client), 403, "user/password-not-confirmed")
        assert self.ask(f" {PASSWORD} ", client).status_code == 204

    def test_requires_a_signed_in_caller(self):
        self.assert_problem(self.ask(client=APIClient()), 401, "authn")
        self.assert_nothing_requested()

    def test_an_access_token_does_not_authenticate(self):
        token = self.owner.oauth2_provider_accesstoken.get().token
        response = self.ask(client=APIClient(), HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assert_problem(response, 401, "authn")
        self.assert_nothing_requested()

    @ddt.data((False, 204), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        response = self.ask(client=APIClient(), **self.token(self.owner, is_restricted=is_restricted))
        assert response.status_code == expected
        assert UserRetirementStatus.objects.exists() is not is_restricted

    def test_a_session_needs_its_csrf_token(self):
        response = self.ask(client=self.signed_in(self.owner, enforce_csrf_checks=True))
        self.assert_problem(response, 403, "authz")
        self.assert_nothing_requested()

    def test_an_inactive_accounts_session_is_not_admitted(self):
        client = self.signed_in(self.owner)
        User.objects.filter(id=self.owner.id).update(is_active=False)
        self.assert_problem(self.ask(client=client), 401, "authn")
        self.assert_nothing_requested()

    @override_settings(ENABLE_ACCOUNT_DELETION=False)
    def test_is_refused_while_the_deployment_does_not_offer_deletion(self):
        self.assert_problem(self.ask(), 403, "user/account-deletion-unavailable")
        self.assert_problem(self.ask(client=APIClient()), 401, "authn")
        self.assert_nothing_requested()

    def test_is_refused_while_the_site_does_not_offer_deletion(self):
        with with_site_configuration_context(configuration={"ENABLE_ACCOUNT_DELETION": False}):
            self.assert_problem(self.ask(), 403, "user/account-deletion-unavailable")
        self.assert_nothing_requested()

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    @ddt.data(*product(SCHEMES, (WRONG_PASSWORD, "")))
    @ddt.unpack
    def test_a_refused_password_stays_counted(self, scheme, password):
        if scheme == "session":
            client, headers = self.signed_in(self.owner), {}
        else:
            client, headers = self.client, self.token(self.owner)
        for attempt in (1, 2):
            response = self.ask(password, client, **headers)
            self.assert_problem(response, 403, "user/password-not-confirmed")
            assert self.failure_count() == attempt
        self.assert_nothing_requested()

    def test_attempts_are_not_counted_where_the_deployment_counts_none(self):
        self.assert_problem(self.ask(WRONG_PASSWORD), 403, "user/password-not-confirmed")
        assert not LoginFailures.objects.exists()

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_refused_attempts_lock_the_account(self):
        client = self.signed_in(self.owner)
        for _ in range(settings.MAX_FAILED_LOGIN_ATTEMPTS_ALLOWED):
            self.assert_problem(self.ask(WRONG_PASSWORD, client), 403, "user/password-not-confirmed")
        for password in (PASSWORD, WRONG_PASSWORD):
            self.assert_problem(self.ask(password, client), 403, "user/account-temporarily-locked")
        assert self.failure_count() == settings.MAX_FAILED_LOGIN_ATTEMPTS_ALLOWED
        self.assert_nothing_requested()

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_a_confirmed_password_clears_the_count(self):
        client = self.signed_in(self.owner)
        self.ask(WRONG_PASSWORD, client)
        assert self.failure_count() == 1
        assert self.ask(client=client).status_code == 204
        assert not LoginFailures.objects.exists()

    @ddt.data(
        ({}, "password"),
        ({"password": None}, "password"),
        ({"password": ["a"]}, "password"),
        ({"password": PASSWORD, "username": "bystander"}, "username"),
        ([PASSWORD], "non_field_errors"),
    )
    @ddt.unpack
    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_refuses_a_body_it_cannot_read_whole(self, body, field):
        response = self.signed_in(self.owner).post(REQUEST_URL, body, format="json")
        self.assert_problem(response, 400, "validation")
        assert list(response.json()["errors"]) == [field]
        assert not LoginFailures.objects.exists()
        self.assert_nothing_requested()

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_refuses_a_query_parameter_before_reading_the_password(self):
        response = self.ask(WRONG_PASSWORD, url=f"{REQUEST_URL}?force=true")
        self.assert_problem(response, 400, "validation")
        assert list(response.json()["errors"]) == ["force"]
        assert not LoginFailures.objects.exists()
        self.assert_nothing_requested()

    @ddt.data(*SCHEMES)
    def test_refuses_a_body_that_is_neither_json_nor_a_form(self, scheme):
        if scheme == "session":
            client, headers = self.signed_in(self.owner), {}
        else:
            client, headers = self.client, self.token(self.owner)
        response = client.post(REQUEST_URL, f"password={PASSWORD}", content_type="text/plain", **headers)
        assert response.status_code == 415
        self.assert_nothing_requested()

    @ddt.data("status", "request")
    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_an_account_already_holding_a_retirement_record_conflicts(self, held):
        if held == "status":
            create_retirement_status(self.owner)
            UserRetirementRequest.objects.filter(user=self.owner).delete()
        else:
            UserRetirementRequest.create_retirement_request(self.owner)
        before = requested(self.owner)
        client = self.signed_in(self.owner)
        self.ask(WRONG_PASSWORD, client)

        response = self.ask(client=client)

        self.assert_problem(response, 409, "user/retirement-state-conflict")
        assert response.json()["detail"] == "The account already has a retirement record."
        # The confirmed password cleared the count, and the conflict did not bring it back.
        assert requested(self.owner) == before
        assert "_auth_user_id" in client.session
        assert not mail.outbox

    def test_a_pipeline_with_no_steps_is_a_server_error(self):
        client = self.signed_in(self.owner)
        RetirementState.objects.all().delete()
        with self.assertLogs(views.log, "ERROR"):
            response = self.ask(client=client)
        self.assert_problem(response, 500, "internal")
        assert "_auth_user_id" in client.session
        self.assert_nothing_requested()

    @ddt.data(
        "openedx.core.djangoapps.user_api.accounts.utils.retire_dot_oauth2_models",
        "openedx.core.djangoapps.user_api.v2.views.ace.send",
    )
    def test_a_failure_part_way_queues_nothing_and_keeps_the_session(self, broken):
        client = self.signed_in(self.owner)
        before = requested(self.owner)
        with mock.patch(broken, side_effect=RuntimeError("failed")), self.assertLogs(views.log, "ERROR"):
            response = self.ask(client=client)
        self.assert_problem(response, 500, "internal")
        assert requested(self.owner) == before
        assert "_auth_user_id" in client.session

    def test_the_session_is_ended_only_once_the_request_is_recorded(self):
        recorded = []
        with mock.patch.object(
            views, "logout", side_effect=lambda request: recorded.append(UserRetirementStatus.objects.count()),
        ):
            assert self.ask().status_code == 204
        assert recorded == [1]

    def test_the_owner_of_an_account_still_reads_no_retirement_records(self):
        client = self.signed_in(self.owner)
        for method in ("get", "options"):
            self.assert_problem(getattr(client, method)(REQUEST_URL), 403, "authz")


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementCapabilityTests(APITestCase):
    """Which caller each action of every collection of retirements admits."""

    ADMITTED = {
        (RetirementViewSet, "create"): {"worker", "canceller", "learner"},
        (RetirementViewSet, "list"): {"worker"},
        (RetirementViewSet, "retrieve"): {"worker"},
        (RetirementViewSet, "partial_update"): {"worker"},
        (RetirementViewSet, "destroy"): {"canceller"},
        (RetirementViewSet, "erasures"): {"worker"},
        (RetirementPartnerReportViewSet, "create"): {"worker"},
        (RetirementPartnerReportViewSet, "update"): {"worker"},
        (RetirementCleanupViewSet, "create"): {"worker"},
        (RetirementPartnerReportCleanupViewSet, "create"): {"worker"},
    }
    #: What OPTIONS runs as, on any of them.
    METADATA = {
        (viewset, "metadata"): {"worker"}
        for viewset in (
            RetirementViewSet,
            RetirementPartnerReportViewSet,
            RetirementCleanupViewSet,
            RetirementPartnerReportCleanupViewSet,
        )
    }

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.callers = {
            "worker": UserFactory(username="worker"),
            "canceller": UserFactory(username="canceller", is_staff=True),
            "learner": UserFactory(username="learner"),
        }
        cls.callers["canceller"].user_permissions.add(
            Permission.objects.get(content_type__app_label="user_api", codename="change_userretirementstatus"),
        )

    @staticmethod
    def capability(viewset):
        """Return the one permission class of ``viewset`` that asks about retirements."""
        [capability] = [
            permission for permission in viewset.permission_classes
            if issubclass(permission, HasRetirementCapability)
        ]
        return capability

    @ddt.data(*ADMITTED.items(), *METADATA.items())
    @ddt.unpack
    def test_each_action_asks_for_its_own_capability(self, action_of_viewset, expected):
        viewset, action_name = action_of_viewset
        admitted = {
            name for name, user in self.callers.items()
            if self.capability(viewset)().has_permission(
                SimpleNamespace(user=User.objects.get(id=user.id)), SimpleNamespace(action=action_name),
            )
        }
        assert admitted == expected

    def test_every_routed_action_is_listed(self):
        routed = {
            (viewset, action_name)
            for _, viewset, _ in router.registry
            if any(issubclass(permission, HasRetirementCapability) for permission in viewset.permission_classes)
            for route in router.get_routes(viewset)
            for action_name in router.get_method_map(viewset, route.mapping).values()
        }
        assert routed == set(self.ADMITTED)


@skip_unless_lms
@ddt.ddt
@pytest.mark.usefixtures("setup_retirement_states")
class RetirementRequestParityTests(_RequestTestCase):
    """v1 and v2 carry out and refuse the same requests, apart from the differences pinned here."""

    VERSIONS = ("v1", "v2")

    def setUp(self):
        super().setUp()
        self.urls = {"v1": reverse("deactivate_logout"), "v2": reverse("user_v2:retirement-list")}
        self.owners = {version: self.make_owner(f"{version}-owner") for version in self.VERSIONS}

    def ask(self, version, password=PASSWORD, client=None, **headers):
        """Send the form both versions read, by default in the session of that version's owner."""
        client = client or self.signed_in(self.owners[version])
        return client.post(self.urls[version], {"password": password}, **headers)

    def test_both_versions_queue_the_account_alike(self):
        outcomes = {}
        for version, owner in self.owners.items():
            mail.outbox.clear()
            client = self.signed_in(owner)
            response = self.ask(version, client=client)
            [message] = mail.outbox
            assert message.to == [owner.email]
            outcomes[version] = (
                response.status_code,
                response.content,
                requested(owner),
                "_auth_user_id" in client.session,
                message.subject,
                message.body.replace(owner.username, "OWNER").replace(owner.email, "EMAIL"),
            )
        assert outcomes["v1"] == outcomes["v2"]
        assert outcomes["v1"][0] == 204
        assert outcomes["v1"][3] is False

    def assert_both_refuse(self, ask, v1_status, v2_status, v2_slug):
        """Refuse on both versions, leaving the two accounts alike and unqueued."""
        outcomes = {}
        for version, owner in self.owners.items():
            response = ask(version, owner)
            assert response.status_code == {"v1": v1_status, "v2": v2_status}[version], version
            if version == "v2":
                self.assert_problem(response, v2_status, v2_slug)
            outcomes[version] = (requested(owner), len(mail.outbox))
        assert outcomes["v1"] == outcomes["v2"]
        return outcomes["v1"][0]

    @ddt.data(WRONG_PASSWORD, "")
    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_a_password_that_is_not_the_accounts(self, password):
        left = self.assert_both_refuse(
            lambda version, owner: self.ask(version, password), 403, 403, "user/password-not-confirmed",
        )
        assert left["failures"] == (1, None)
        assert left["record"] is None

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_attempts_are_counted_and_the_account_locked_alike(self):
        allowed = settings.MAX_FAILED_LOGIN_ATTEMPTS_ALLOWED
        outcomes = {}
        for version, owner in self.owners.items():
            # A session opened outside the frozen time has expired inside it.
            with freeze_time("2030-01-01 00:00:00"):
                client = self.signed_in(owner)
                steps = [
                    (self.ask(version, password, client).status_code, requested(owner)["failures"])
                    for password in [WRONG_PASSWORD] * allowed + [WRONG_PASSWORD, PASSWORD]
                ]
            lockout = timedelta(seconds=settings.MAX_FAILED_LOGIN_ATTEMPTS_LOCKOUT_PERIOD_SECS + 1)
            with freeze_time(datetime(2030, 1, 1) + lockout):
                steps.append((self.ask(version).status_code, requested(owner)["failures"]))
            outcomes[version] = steps
        assert outcomes["v1"] == outcomes["v2"]
        assert [status for status, _ in outcomes["v2"]] == [403] * (allowed + 2) + [204]
        assert outcomes["v2"][allowed - 1][1][1] is not None
        assert outcomes["v2"][-1][1] is None

    @freeze_time()
    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True, MAX_FAILED_LOGIN_ATTEMPTS_ALLOWED=1)
    def test_a_locked_account(self):
        for owner in self.owners.values():
            LoginFailures.increment_lockout_counter(owner)
        self.assert_both_refuse(
            lambda version, owner: self.ask(version), 403, 403, "user/account-temporarily-locked",
        )

    @override_settings(ENABLE_ACCOUNT_DELETION=False)
    def test_a_deployment_that_does_not_offer_deletion(self):
        self.assert_both_refuse(
            lambda version, owner: self.ask(version), 403, 403, "user/account-deletion-unavailable",
        )

    def test_a_site_that_does_not_offer_deletion(self):
        with with_site_configuration_context(configuration={"ENABLE_ACCOUNT_DELETION": False}):
            self.assert_both_refuse(
                lambda version, owner: self.ask(version), 403, 403, "user/account-deletion-unavailable",
            )

    def test_a_body_with_no_password(self):
        self.assert_both_refuse(
            lambda version, owner: self.signed_in(owner).post(self.urls[version], {}), 400, 400, "validation",
        )

    def test_an_anonymous_caller(self):
        self.assert_both_refuse(lambda version, owner: self.ask(version, client=APIClient()), 401, 401, "authn")

    def test_an_inactive_accounts_session(self):
        def ask(version, owner):
            client = self.signed_in(owner)
            User.objects.filter(id=owner.id).update(is_active=False)
            return self.ask(version, client=client)

        self.assert_both_refuse(ask, 401, 401, "authn")

    def test_a_session_without_its_csrf_token(self):
        self.assert_both_refuse(
            lambda version, owner: self.ask(version, client=self.signed_in(owner, enforce_csrf_checks=True)),
            403, 403, "authz",
        )

    def test_a_restricted_applications_token(self):
        self.assert_both_refuse(
            lambda version, owner: self.ask(version, client=APIClient(), **self.token(owner, is_restricted=True)),
            403, 403, "authz",
        )

    def test_a_second_request(self):
        """The first leaves no password to confirm, so the second is refused before any record is looked for."""
        for version, owner in self.owners.items():
            assert self.ask(version, client=APIClient(), **self.token(owner)).status_code == 204
        self.assert_both_refuse(
            lambda version, owner: self.ask(version, client=APIClient(), **self.token(owner)),
            403, 403, "user/password-not-confirmed",
        )

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_an_account_already_holding_a_record_is_a_conflict_instead_of_a_server_error(self):
        for owner in self.owners.values():
            create_retirement_status(owner)
            LoginFailures.increment_lockout_counter(owner)
        left = self.assert_both_refuse(
            lambda version, owner: self.ask(version), 500, 409, "user/retirement-state-conflict",
        )
        assert left["failures"] is None
        assert left["usable_password"]

    def test_a_message_that_cannot_be_sent(self):
        with mock.patch("edx_ace.ace.send", side_effect=RuntimeError("failed")):
            left = self.assert_both_refuse(lambda version, owner: self.ask(version), 500, 500, "internal")
        assert left["record"] is None
        assert left["usable_password"]

    def answers(self, send):
        """Return what each version answers its own owner."""
        return {version: send(version, owner).status_code for version, owner in self.owners.items()}

    def test_a_json_body_is_read_by_v2_alone(self):
        assert self.answers(lambda version, owner: self.signed_in(owner).post(
            self.urls[version], {"password": PASSWORD}, format="json",
        )) == {"v1": 400, "v2": 204}

    def test_an_unknown_field_is_refused_by_v2_alone(self):
        assert self.answers(lambda version, owner: self.signed_in(owner).post(
            self.urls[version], {"password": PASSWORD, "extra": "1"},
        )) == {"v1": 204, "v2": 400}

    def test_a_query_parameter_is_refused_by_v2_alone(self):
        assert self.answers(lambda version, owner: self.signed_in(owner).post(
            f"{self.urls[version]}?extra=1", {"password": PASSWORD},
        )) == {"v1": 204, "v2": 400}

    def test_an_unreadable_media_type_is_named_by_v2(self):
        assert self.answers(lambda version, owner: self.signed_in(owner).post(
            self.urls[version], PASSWORD, content_type="text/plain",
        )) == {"v1": 400, "v2": 415}

    def test_an_access_token_authenticates_at_v1_alone(self):
        assert self.answers(lambda version, owner: self.ask(
            version, client=APIClient(),
            HTTP_AUTHORIZATION=f"Bearer {owner.oauth2_provider_accesstoken.get().token}",
        )) == {"v1": 204, "v2": 401}

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True)
    def test_a_null_character_is_refused_by_v2_before_it_is_tried(self):
        assert self.answers(lambda version, owner: self.ask(version, "\x00")) == {"v1": 403, "v2": 400}
        assert [requested(owner)["failures"] for owner in self.owners.values()] == [(1, None), None]

    @override_settings(ENABLE_MAX_FAILED_LOGIN_ATTEMPTS=True, MAX_FAILED_LOGIN_ATTEMPTS_ALLOWED=1)
    def test_a_locked_account_sending_no_password_is_told_of_the_body_first_by_v2(self):
        for owner in self.owners.values():
            LoginFailures.increment_lockout_counter(owner)
        assert self.answers(
            lambda version, owner: self.signed_in(owner).post(self.urls[version], {}),
        ) == {"v1": 403, "v2": 400}

    def test_options_asks_for_the_capability_the_records_are_read_with(self):
        assert self.answers(
            lambda version, owner: self.signed_in(owner).options(self.urls[version]),
        ) == {"v1": 200, "v2": 403}


@skip_unless_lms
class RetirementRequestSchemaTests(APITestCase):
    """What the published documents say of the request."""

    def document(self, url):
        """Return one of the published OpenAPI documents."""
        response = self.client.get(url, HTTP_ACCEPT="application/json")
        assert response.status_code == 200
        return yaml.safe_load(response.content)

    def test_the_request_is_published_with_its_body_and_answers(self):
        document = self.document("/lms-api/schema/")
        collection = document["paths"]["/api/user/v2/retirements/"]
        operation = collection["post"]
        assert operation["operationId"] == "v2_retirements_create"
        assert operation["tags"] == collection["get"]["tags"]
        assert sorted(operation["responses"]) == ["204", "400", "401", "403", "409", "415"]
        content = operation["requestBody"]["content"]
        assert sorted(content) == ["application/json", "application/x-www-form-urlencoded", "multipart/form-data"]
        assert content["application/json"]["schema"] == {"$ref": "#/components/schemas/RetirementRequest"}
        component = document["components"]["schemas"]["RetirementRequest"]
        assert component["required"] == ["password"]
        assert list(component["properties"]) == ["password"]

    def test_the_request_publishes_the_security_the_other_operations_do(self):
        document = self.document("/lms-api/schema/")
        collection = document["paths"]["/api/user/v2/retirements/"]
        assert collection["post"].get("security") == collection["get"].get("security")
        assert not {"bearer", "jwt", "Bearer"} & {
            name for requirement in collection["post"].get("security", []) for name in requirement
        }

    def test_the_form_is_read_by_the_request_alone(self):
        paths = self.document("/lms-api/schema/")["paths"]
        move = paths["/api/user/v2/retirements/{username}/"]["patch"]
        erasure = paths["/api/user/v2/retirements/{username}/erasures/"]["post"]
        for operation in (move, erasure):
            assert list(operation["requestBody"]["content"]) == ["application/json"]

    def test_the_v1_operation_is_marked_deprecated(self):
        paths = self.document("/api-docs/schema/")["paths"]
        assert paths["/api/user/v1/accounts/deactivate_logout/"]["post"]["deprecated"] is True
        assert "deprecated" not in paths["/api/user/v2/retirements/"]["post"]
