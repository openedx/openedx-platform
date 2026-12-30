"""Tests for the v2 username replacements."""

import json
from itertools import count
from unittest import mock

import ddt
import yaml
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django.contrib.sites.models import Site
from django.core.handlers.base import BaseHandler
from django.db import OperationalError, connections, transaction
from django.db.models.query import QuerySet
from django.test import override_settings
from django.urls import resolve, reverse
from edx_rest_framework_extensions.errors import error_type_uri
from rest_framework.test import APIClient, APITestCase

from common.djangoapps.student.models import get_retired_username_by_username
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.credit.models import (
    CreditCourse,
    CreditEligibility,
    CreditProvider,
    CreditRequest,
    CreditRequirement,
    CreditRequirementStatus,
)
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.oauth_dispatch.tests.factories import AccessTokenFactory, ApplicationFactory
from openedx.core.djangoapps.user_api.accounts.tests.retirement_helpers import create_retirement_status
from openedx.core.djangoapps.user_api.models import (
    RetirementState,
    UserRetirementPartnerReportingStatus,
    UserRetirementStatus,
)
from openedx.core.djangolib.testing.utils import skip_unless_lms

URL = "/api/user/v2/username_replacements/"
V1_URL = "/api/user/v1/accounts/replace_usernames/"
PASSWORD = "password"
WORKER = "replacement_worker"
SCHEMES = ("session", "jwt")

#: Every place a username is kept. Spelled out here so that a place dropped by the code is noticed.
PLACES = (
    ("auth.user", "username"),
    ("consent.DataSharingConsent", "username"),
    ("consent.HistoricalDataSharingConsent", "username"),
    ("credit.CreditEligibility", "username"),
    ("credit.CreditRequest", "username"),
    ("credit.CreditRequirementStatus", "username"),
    ("user_api.UserRetirementPartnerReportingStatus", "original_username"),
    ("user_api.UserRetirementStatus", "original_username"),
)
LABELS = tuple(label for label, _ in PLACES)


def stored():
    """Return the usernames held at every place, in the order the rows were made."""
    return {
        label: list(apps.get_model(label).objects.order_by("pk").values_list(column, flat=True))
        for label, column in PLACES
    }


def holding(name):
    """Return the places ``name`` is held at."""
    return tuple(label for label, column in PLACES if apps.get_model(label).objects.filter(**{column: name}).exists())


def result(username, outcome, new_username=None):
    """Return one row of an answer."""
    return {"username": username, "outcome": outcome, "new_username": new_username}


def failing_write(wanted, error):
    """Fail the write of ``wanted`` on retirement records, the last place a mapping reaches."""
    update = QuerySet.update

    def write(queryset, **values):
        if queryset.model is UserRetirementStatus and values.get("original_username") == wanted:
            raise error("secret detail")
        return update(queryset, **values)

    return mock.patch.object(QuerySet, "update", autospec=True, side_effect=write)


@override_settings(USERNAME_REPLACEMENT_WORKER=WORKER)
class _ReplacementTestCase(APITestCase):
    """The replacement job's account, and rows that keep a username."""

    def setUp(self):
        super().setUp()
        self.serial = count()
        self.worker = UserFactory(username=WORKER, password=PASSWORD)
        RetirementState.objects.create(
            state_name="PENDING", state_execution_order=1, required=True, is_dead_end_state=False,
        )
        self.customer = apps.get_model("enterprise.EnterpriseCustomer").objects.create(
            name="Customer", slug="customer", site=Site.objects.get_current(),
        )
        self.course = CreditCourse.objects.create(course_key="course-v1:org+credit+1", enabled=True)
        self.provider = CreditProvider.objects.create(provider_id="provider", display_name="Provider")
        self.requirement = CreditRequirement.objects.create(course=self.course, namespace="grade", name="grade")

    def consent(self, name):
        """Record a consent under ``name``; its history gets a row too."""
        return apps.get_model("consent.DataSharingConsent").objects.create(
            enterprise_customer=self.customer, username=name, course_id=f"course-v1:org+c+{next(self.serial)}",
        )

    def keep(self, label, name):
        """Make one row holding ``name`` at the place ``label``, and nowhere else."""
        other = f"other-{next(self.serial)}"
        if label == "auth.user":
            UserFactory(username=name)
        elif label == "consent.DataSharingConsent":
            self.consent(name)
            apps.get_model("consent.HistoricalDataSharingConsent").objects.filter(username=name).delete()
        elif label == "consent.HistoricalDataSharingConsent":
            consent = self.consent(name)
            type(consent).objects.filter(pk=consent.pk).update(username=other)
        elif label == "credit.CreditEligibility":
            CreditEligibility.objects.create(username=name, course=self.course)
        elif label == "credit.CreditRequest":
            CreditRequest.objects.create(
                uuid=other, username=name, course=self.course, provider=self.provider, parameters={},
            )
        elif label == "credit.CreditRequirementStatus":
            CreditRequirementStatus.objects.create(username=name, requirement=self.requirement, status="satisfied")
        elif label == "user_api.UserRetirementPartnerReportingStatus":
            UserRetirementPartnerReportingStatus.objects.create(
                user=UserFactory(username=other), original_username=name, original_email="a@example.com",
            )
        else:
            record = create_retirement_status(UserFactory(username=other))
            UserRetirementStatus.objects.filter(pk=record.pk).update(original_username=name)
        assert holding(name) == (label,)

    def keep_everywhere(self, name):
        """Keep ``name`` at every place, as for an account that has used every feature."""
        user = UserFactory(username=name)
        self.consent(name)
        CreditEligibility.objects.create(username=name, course=self.course)
        CreditRequest.objects.create(
            uuid=f"uuid-{next(self.serial)}", username=name, course=self.course, provider=self.provider, parameters={},
        )
        CreditRequirementStatus.objects.create(username=name, requirement=self.requirement, status="satisfied")
        UserRetirementPartnerReportingStatus.objects.create(
            user=user, original_username=name, original_email=user.email,
        )
        create_retirement_status(user)
        assert holding(name) == LABELS
        return user

    def retired(self, name):
        """Return an account retired from ``name``, which only its records still carry."""
        user = self.keep_everywhere(name)
        User.objects.filter(pk=user.pk).update(username=get_retired_username_by_username(name))
        return User.objects.get(pk=user.pk)

    def colliding(self, name, wanted):
        """Keep ``name`` so that the database refuses to rename it to ``wanted``, part way through."""
        user = self.keep_everywhere(name)
        CreditEligibility.objects.create(username=wanted, course=self.course)
        return user

    def client_for(self, user, scheme="session", **claims):
        """Return a client signed in as ``user`` and the headers it sends."""
        client = APIClient()
        client.raise_request_exception = False
        if scheme == "session":
            assert client.login(username=user.username, password=PASSWORD)
            return client, {}
        token = create_jwt_for_user(user, additional_claims=claims or None)
        return client, {"HTTP_AUTHORIZATION": f"JWT {token}"}

    def post(self, body, url=URL, scheme="jwt", content_type="application/json"):
        """Send ``body`` as the replacement job, encoding it as JSON unless it is text already."""
        client, headers = self.client_for(self.worker, scheme)
        if not isinstance(body, str):
            body = json.dumps(body)
        return client.post(url, body, content_type=content_type, **headers)

    def replace(self, *mappings, **options):
        """Ask for these mappings, each a pair of names."""
        return self.post({"username_mappings": [{name: wanted} for name, wanted in mappings]}, **options)

    def results(self, *mappings, **options):
        """Return the results of a replacement that was answered."""
        response = self.replace(*mappings, **options)
        assert response.status_code == 200, response.content
        assert list(response.json()) == ["results"]
        return response.json()["results"]

    def assert_problem(self, response, status, slug):
        """Assert an error envelope of this status and type, and return it."""
        body = response.json()
        assert (response.status_code, body["status"], body["type"]) == (status, status, error_type_uri(slug))
        return body


@skip_unless_lms
@ddt.ddt
class UsernameReplacementTests(_ReplacementTestCase):
    """Behaviour of POST /api/user/v2/username_replacements/."""

    def test_the_route(self):
        assert reverse("user_v2:username-replacement-list") == URL

    @ddt.data(*SCHEMES)
    def test_replaces_the_username_everywhere_it_is_kept(self, scheme):
        user = self.keep_everywhere("old")
        self.keep_everywhere("bystander")
        before = stored()

        assert self.results(("old", "new"), scheme=scheme) == [result("old", "replaced", "new")]

        assert holding("new") == LABELS
        assert not holding("old")
        assert holding("bystander") == LABELS
        assert User.objects.get(pk=user.pk).username == "new"
        assert stored() == {
            label: ["new" if name == "old" else name for name in names] for label, names in before.items()
        }

    @ddt.data(*LABELS)
    def test_a_username_kept_at_one_place_alone_is_replaced(self, label):
        self.keep(label, "old")

        assert self.results(("old", "new")) == [result("old", "replaced", "new")]

        assert holding("new") == (label,)
        assert not holding("old")

    def test_a_retired_accounts_former_username_is_replaced_on_its_records(self):
        user = self.retired("old")

        assert self.results(("old", "new")) == [result("old", "replaced", "new")]

        assert holding("new") == LABELS[1:]
        assert not holding("old")
        assert User.objects.get(pk=user.pk).username == user.username

    def test_a_username_kept_nowhere_changes_nothing(self):
        self.keep_everywhere("bystander")
        before = stored()

        assert self.results(("nobody", "new"), ("gone", "bystander")) == [
            result("nobody", "no_such_account"), result("gone", "no_such_account"),
        ]
        assert stored() == before

    @ddt.data("auth.user", "credit.CreditRequest")
    def test_a_username_an_account_holds_is_given_a_suffix(self, label):
        self.keep(label, "old")
        for name in ("taken", "taken-first"):
            UserFactory(username=name)

        with mock.patch(
            "openedx.core.djangoapps.user_api.v2.views.username_suffix_generator", side_effect=["first", "second"],
        ) as suffix:
            assert self.results(("old", "taken")) == [result("old", "replaced", "taken-second")]

        assert holding("taken-second") == (label,)
        assert suffix.call_args_list == [mock.call(settings.SOCIAL_AUTH_UUID_LENGTH)] * 2

    def test_a_username_only_records_hold_is_not_given_a_suffix(self):
        self.keep("credit.CreditEligibility", "recorded")
        UserFactory(username="old")

        assert self.results(("old", "recorded")) == [result("old", "replaced", "recorded")]

    def test_one_result_per_mapping_in_the_order_sent(self):
        for name in ("a", "b"):
            UserFactory(username=name)

        assert self.results(("b", "b2"), ("nobody", "x"), ("a", "a2"), ("b", "b3")) == [
            result("b", "replaced", "b2"),
            result("nobody", "no_such_account"),
            result("a", "replaced", "a2"),
            result("b", "no_such_account"),
        ]
        assert holding("b2") == ("auth.user",)
        assert not holding("b3")

    def test_an_empty_list_is_answered_with_no_results(self):
        before = stored()
        assert self.results() == []
        assert stored() == before

    def test_more_mappings_than_a_page_holds(self):
        names = [f"many-{number}" for number in range(101)]
        for name in names:
            CreditEligibility.objects.create(username=name, course=self.course)

        results = self.results(*((name, f"{name}-new") for name in names))

        assert results == [result(name, "replaced", f"{name}-new") for name in names]
        assert stored()["credit.CreditEligibility"] == [f"{name}-new" for name in names]

    @ddt.data(
        "", "  spaced  ", "   ", "slash/and\\back", "quote'\"; --", "dotted.name+@", "ünïcødé 名", "l" * 300,
    )
    def test_a_wanted_username_is_stored_as_sent(self, wanted):
        self.keep_everywhere("old")

        assert self.results(("old", wanted)) == [result("old", "replaced", wanted)]
        assert holding(wanted) == LABELS

    @ddt.data("", "  spaced  ", "slash/and\\back", "l" * 300)
    def test_a_current_username_is_matched_as_sent(self, name):
        self.keep("credit.CreditEligibility", name)

        assert self.results((name, "new")) == [result(name, "replaced", "new")]
        assert holding("new") == ("credit.CreditEligibility",)

    def test_a_number_is_stored_as_its_digits(self):
        UserFactory(username="old")

        assert self.results(("old", 1234)) == [result("old", "replaced", "1234")]
        assert holding("1234") == ("auth.user",)

    def test_a_null_is_refused_by_the_database_for_a_held_username_alone(self):
        self.keep_everywhere("old")
        UserFactory(username="next")
        before = stored()

        assert self.results(("old", None), ("nobody", None), ("next", "after")) == [
            result("old", "failed"), result("nobody", "no_such_account"), result("next", "replaced", "after"),
        ]
        assert stored() == {
            label: ["after" if name == "next" else name for name in names] for label, names in before.items()
        }

    def test_a_refused_mapping_keeps_nothing_and_does_not_stop_the_others(self):
        UserFactory(username="first")
        self.colliding("old", "clash")
        UserFactory(username="last")
        kept = holding("old")

        response = self.replace(("first", "first-new"), ("old", "clash"), ("last", "last-new"))

        assert response.json()["results"] == [
            result("first", "replaced", "first-new"),
            result("old", "failed"),
            result("last", "replaced", "last-new"),
        ]
        assert holding("old") == kept
        assert holding("clash") == ("credit.CreditEligibility",)
        assert holding("first-new") == holding("last-new") == ("auth.user",)
        assert "UNIQUE" not in response.content.decode()

    @ddt.data(True, False)
    def test_a_failure_that_is_not_the_databases_keeps_no_mapping(self, atomic_requests):
        UserFactory(username="a")
        self.keep_everywhere("b")
        UserFactory(username="c")
        before = stored()

        with mock.patch.dict(connections["default"].settings_dict, {"ATOMIC_REQUESTS": atomic_requests}):
            view = resolve(URL).func
            assert (BaseHandler().make_view_atomic(view) is not view) is atomic_requests
            with failing_write("b-new", RuntimeError):
                response = self.replace(("a", "a-new"), ("b", "b-new"), ("c", "c-new"))

        self.assert_problem(response, 500, "internal")
        assert "secret detail" not in response.content.decode()
        assert stored() == before

    def test_a_refusal_that_gives_up_the_whole_transaction_keeps_no_mapping(self):
        UserFactory(username="first")
        self.colliding("old", "clash")
        before = stored()
        backend = type(connections["default"])
        rollback = backend.savepoint_rollback
        calls = []

        def lost_savepoint(wrapper, savepoint):
            """Fail the first rollback, as when a deadlock has already discarded the transaction."""
            calls.append(savepoint)
            if len(calls) == 1:
                raise OperationalError("SAVEPOINT does not exist")
            return rollback(wrapper, savepoint)

        with mock.patch.object(backend, "savepoint_rollback", autospec=True, side_effect=lost_savepoint):
            # The refused mapping is the last, so no later query is left to fail the request.
            response = self.replace(("first", "first-new"), ("old", "clash"))

        self.assert_problem(response, 500, "internal")
        assert stored() == before


@skip_unless_lms
@ddt.ddt
class UsernameReplacementAccessTests(_ReplacementTestCase):
    """Only the replacement job's account may replace usernames."""

    def setUp(self):
        super().setUp()
        UserFactory(username="old")

    def ask(self, client, headers):
        """Ask ``client`` to rename the one account."""
        return client.post(URL, {"username_mappings": [{"old": "new"}]}, format="json", **headers)

    def test_requires_a_signed_in_caller(self):
        self.assert_problem(self.ask(APIClient(), {}), 401, "authn")
        assert holding("old") == ("auth.user",)

    def test_an_access_token_does_not_authenticate(self):
        token = AccessTokenFactory(user=self.worker, application=ApplicationFactory(user=self.worker))
        response = self.ask(APIClient(), {"HTTP_AUTHORIZATION": f"Bearer {token.token}"})
        self.assert_problem(response, 401, "authn")
        assert holding("old") == ("auth.user",)

    @ddt.data(
        *((scheme, flags) for scheme in SCHEMES for flags in ({}, {"is_staff": True}, {"is_superuser": True})),
    )
    @ddt.unpack
    def test_every_other_caller_is_refused(self, scheme, flags):
        caller = UserFactory(username="caller", password=PASSWORD, **flags)

        self.assert_problem(self.ask(*self.client_for(caller, scheme)), 403, "authz")
        assert holding("old") == ("auth.user",)

    @ddt.data(*SCHEMES)
    def test_the_job_is_admitted(self, scheme):
        assert self.ask(*self.client_for(self.worker, scheme)).status_code == 200
        assert holding("new") == ("auth.user",)

    def test_the_job_is_whoever_the_deployment_names(self):
        with override_settings(USERNAME_REPLACEMENT_WORKER="somebody_else"):
            self.assert_problem(self.ask(*self.client_for(self.worker, "jwt")), 403, "authz")
        assert holding("old") == ("auth.user",)

    @ddt.data((False, 200), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        response = self.ask(*self.client_for(self.worker, "jwt", is_restricted=is_restricted))

        assert response.status_code == expected
        assert holding("old" if is_restricted else "new") == ("auth.user",)

    def test_a_session_needs_its_csrf_token(self):
        client = APIClient(enforce_csrf_checks=True)
        assert client.login(username=WORKER, password=PASSWORD)

        self.assert_problem(self.ask(client, {}), 403, "authz")
        assert holding("old") == ("auth.user",)

    def test_describing_the_address_is_refused_to_others(self):
        client, headers = self.client_for(UserFactory(username="caller", password=PASSWORD), "jwt")
        self.assert_problem(client.options(URL, **headers), 403, "authz")

    def test_only_post_is_served(self):
        client, headers = self.client_for(self.worker, "jwt")
        response = client.get(URL, **headers)

        assert response.status_code == 405
        assert response["Allow"] == "POST, OPTIONS"


@skip_unless_lms
@ddt.ddt
class UsernameReplacementRefusalTests(_ReplacementTestCase):
    """What a request is refused for. A refused request changes nothing."""

    def setUp(self):
        super().setUp()
        UserFactory(username="old")
        self.before = stored()

    def assert_refused(self, response, *fields):
        """Assert a validation refusal naming exactly these fields, with nothing changed."""
        body = self.assert_problem(response, 400, "validation")
        assert sorted(body["errors"]) == sorted(fields)
        assert stored() == self.before

    @ddt.data(
        ({}, ["username_mappings"]),
        ({"username_mappings": None}, ["username_mappings"]),
        ({"username_mappings": {"old": "new"}}, ["username_mappings"]),
        ({"username_mappings": "old"}, ["username_mappings"]),
        ({"username_mappings": [{"old": "new"}, "old"]}, ["username_mappings[1]"]),
        ({"username_mappings": [{"old": "new"}, {}]}, ["username_mappings[1]"]),
        ({"username_mappings": [{"old": "new", "other": "x"}]}, ["username_mappings[0]"]),
        ({"username_mappings": [{"old": True}]}, ["username_mappings[0]"]),
        ({"username_mappings": [{"old": ["new"]}]}, ["username_mappings[0]"]),
        ({"username_mappings": [{"old": {"new": "x"}}]}, ["username_mappings[0]"]),
        ({"username_mappings": [{"old": "nul\x00"}]}, ["username_mappings[0]"]),
        ({"username_mappings": [{"old": "\ud800"}]}, ["username_mappings[0]"]),
        ({"username_mappings": [{"old": "new"}, {"\ud800": "new"}]}, ["username_mappings[1]"]),
        ({"username_mappings": [{"old": "new"}], "dry_run": True}, ["dry_run"]),
        ({"mappings": []}, ["mappings", "username_mappings"]),
        ([{"old": "new"}], ["non_field_errors"]),
    )
    @ddt.unpack
    def test_an_unusable_body(self, body, fields):
        self.assert_refused(self.post(body), *fields)

    def test_a_body_that_is_not_json(self):
        response = self.post("{")
        assert (response.status_code, response.json()["status"]) == (400, 400)
        assert stored() == self.before

    def test_a_query_parameter(self):
        self.assert_refused(self.replace(("old", "new"), url=f"{URL}?dry_run=1"), "dry_run")

    @ddt.data(
        *((scheme, content_type) for scheme in SCHEMES for content_type in (
            "application/x-www-form-urlencoded", "multipart/form-data; boundary=BoUnDaRy", "text/plain",
        ))
    )
    @ddt.unpack
    def test_a_body_of_another_type(self, scheme, content_type):
        response = self.post('username_mappings=[{"old": "new"}]', scheme=scheme, content_type=content_type)

        assert (response.status_code, response.json()["status"]) == (415, 415)
        assert stored() == self.before


@skip_unless_lms
class UsernameReplacementParityTests(_ReplacementTestCase):
    """v1 and v2 write the same rows, apart from the differences pinned here."""

    VERSIONS = (("v1", V1_URL), ("v2", URL))

    def both(self, mappings=(), body=None, **options):
        """Send the same request to each version over the same rows; return each answer and what it left."""
        before = stored()
        answers = {}
        for version, url in self.VERSIONS:
            payload = body if body is not None else {
                "username_mappings": [{name: wanted} for name, wanted in mappings],
            }
            with transaction.atomic(), mock.patch(
                f"openedx.core.djangoapps.user_api.{'accounts' if version == 'v1' else 'v2'}"
                ".views.username_suffix_generator",
                return_value="abcd",
            ):
                response = self.post(payload, url=url, **options)
                answers[version] = (response, stored())
                transaction.set_rollback(True)
            assert stored() == before
        return answers["v1"], answers["v2"], before

    def test_the_same_rows_are_written_for_every_held_username(self):
        self.keep_everywhere("account")
        self.retired("retired-from")
        self.keep("consent.HistoricalDataSharingConsent", "history-only")
        self.keep("credit.CreditRequest", "record-only")
        self.keep_everywhere("wants-taken")
        UserFactory(username="taken")
        mappings = [
            ("account", "  Account/New  "), ("retired-from", "retired-new"), ("history-only", "history-new"),
            ("record-only", ""), ("wants-taken", "taken"),
        ]

        (v1, v1_rows), (v2, v2_rows), before = self.both(mappings)

        assert v1_rows == v2_rows != before
        replaced = [*mappings[:4], ("wants-taken", "taken-abcd")]
        assert v1.json() == {
            "successful_replacements": [{name: new} for name, new in replaced], "failed_replacements": [],
        }
        assert v2.json() == {"results": [result(name, "replaced", new) for name, new in replaced]}

    def test_a_username_kept_nowhere_is_no_longer_reported_as_replaced(self):
        (v1, v1_rows), (v2, v2_rows), before = self.both([("nobody", "new")])

        assert v1_rows == v2_rows == before
        assert v1.json() == {"successful_replacements": [{"nobody": "new"}], "failed_replacements": []}
        assert v2.json() == {"results": [result("nobody", "no_such_account")]}

    def test_both_carry_out_the_others_around_a_mapping_the_database_refuses(self):
        UserFactory(username="first")
        self.colliding("old", "clash")
        UserFactory(username="last")

        (v1, v1_rows), (v2, v2_rows), before = self.both([("first", "f"), ("old", "clash"), ("last", "l")])

        assert v1_rows == v2_rows != before
        assert v1.json() == {
            "successful_replacements": [{"first": "f"}, {"last": "l"}],
            "failed_replacements": [{"old": "clash"}],
        }
        assert v2.json() == {
            "results": [result("first", "replaced", "f"), result("old", "failed"), result("last", "replaced", "l")],
        }

    def test_a_failure_that_is_not_the_databases_no_longer_fails_one_mapping_alone(self):
        UserFactory(username="first")
        self.keep_everywhere("old")

        with failing_write("new", RuntimeError):
            (v1, v1_rows), (v2, v2_rows), before = self.both([("first", "f"), ("old", "new")])

        assert v1.json() == {"successful_replacements": [{"first": "f"}], "failed_replacements": [{"old": "new"}]}
        assert v1_rows != before
        self.assert_problem(v2, 500, "internal")
        assert v2_rows == before

    def test_a_number_wanted_is_stored_alike(self):
        UserFactory(username="old")

        (v1, v1_rows), (v2, v2_rows), _ = self.both([("old", 1234)])

        assert v1_rows == v2_rows
        assert v1.json()["successful_replacements"] == [{"old": 1234}]
        assert v2.json()["results"] == [result("old", "replaced", "1234")]

    def test_a_number_already_taken_is_given_a_suffix_where_v1_fails_outright(self):
        UserFactory(username="old")
        UserFactory(username="1234")

        (v1, v1_rows), (v2, v2_rows), before = self.both([("old", 1234)])

        assert (v1.status_code, v1_rows) == (500, before)
        assert v2.json()["results"] == [result("old", "replaced", "1234-abcd")]
        assert v2_rows != before

    def test_values_that_are_not_usernames_are_refused(self):
        UserFactory(username="old")
        for wanted, written in ((True, "True"), (["new"], "['new']"), ("nul\x00", "nul\x00")):
            with self.subTest(wanted=wanted):
                (v1, v1_rows), (v2, v2_rows), before = self.both([("old", wanted)])

                assert v1.status_code == 200
                assert written in v1_rows["auth.user"]
                assert (v2.status_code, v2_rows) == (400, before)

    def test_unknown_fields_are_refused(self):
        UserFactory(username="old")

        (v1, v1_rows), (v2, v2_rows), before = self.both(
            body={"username_mappings": [{"old": "new"}], "dry_run": True},
        )

        assert (v1.status_code, v2.status_code) == (200, 400)
        assert v1_rows != before
        assert v2_rows == before

    def test_an_empty_list_is_answered_by_both(self):
        (v1, _), (v2, _), _ = self.both()

        assert v1.json() == {"successful_replacements": [], "failed_replacements": []}
        assert v2.json() == {"results": []}

    def test_both_refuse_a_mapping_of_two_names(self):
        (v1, _), (v2, _), _ = self.both(body={"username_mappings": [{"a": "b", "c": "d"}]})

        assert (v1.status_code, v2.status_code) == (400, 400)

    def test_a_body_that_is_a_list_is_refused_where_v1_fails(self):
        (v1, _), (v2, _), _ = self.both(body=[])

        assert (v1.status_code, v2.status_code) == (500, 400)

    def test_a_form_is_refused_with_another_status(self):
        (v1, _), (v2, _), _ = self.both(
            body="username_mappings=x", content_type="application/x-www-form-urlencoded",
        )

        assert (v1.status_code, v2.status_code) == (400, 415)


@skip_unless_lms
class UsernameReplacementSchemaTests(APITestCase):
    """What the published documents say of the replacement."""

    def document(self, url):
        """Return one of the published OpenAPI documents."""
        response = self.client.get(url, HTTP_ACCEPT="application/json")
        assert response.status_code == 200
        return yaml.safe_load(response.content)

    def test_the_operation_is_published_with_its_body_and_answers(self):
        document = self.document("/lms-api/schema/")
        schemas = document["components"]["schemas"]
        operation = document["paths"][URL]["post"]
        cleanup = document["paths"]["/api/user/v2/retirement_cleanups/"]["post"]

        assert list(document["paths"][URL]) == ["post"]
        assert operation["operationId"] == "v2_username_replacements_create"
        assert operation["tags"] == cleanup["tags"]
        assert operation.get("security") == cleanup.get("security")
        assert "parameters" not in operation
        assert sorted(operation["responses"]) == ["200", "400", "401", "403", "415"]
        assert list(operation["requestBody"]["content"]) == ["application/json"]
        request = operation["requestBody"]["content"]["application/json"]["schema"]
        assert request == {"$ref": "#/components/schemas/UsernameReplacementRequest"}
        assert schemas["UsernameReplacementRequest"]["required"] == ["username_mappings"]
        mappings = schemas["UsernameReplacementRequest"]["properties"]["username_mappings"]
        assert mappings["type"] == "array"
        assert mappings["items"] == {"type": "object", "additionalProperties": {"type": "string", "nullable": True}}
        answer = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert answer == {"$ref": "#/components/schemas/UsernameReplacement"}

    def test_the_result_names_its_outcomes(self):
        schemas = self.document("/lms-api/schema/")["components"]["schemas"]
        properties = schemas["UsernameReplacementResult"]["properties"]

        assert sorted(properties) == ["new_username", "outcome", "username"]
        assert properties["new_username"]["nullable"] is True
        [outcome] = properties["outcome"]["allOf"]
        assert outcome["$ref"] == "#/components/schemas/UsernameReplacementOutcomeEnum"
        assert schemas["UsernameReplacementOutcomeEnum"]["enum"] == ["replaced", "no_such_account", "failed"]
        assert "OutcomeEnum" not in schemas

    def test_the_v1_operation_is_marked_deprecated(self):
        paths = self.document("/api-docs/schema/")["paths"]
        assert paths[V1_URL]["post"]["deprecated"] is True
        assert "deprecated" not in paths[URL]["post"]
        discussion = paths.get("/api/discussion/v1/accounts/replace_username", {}).get("post", {})
        assert "deprecated" not in discussion
