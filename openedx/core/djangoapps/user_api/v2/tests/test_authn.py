"""Tests for the registration, sign-in and password reset addresses of version 2 of the User API."""

import itertools
import json
import re
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

import ddt
import jsonschema
import yaml
from django.conf import settings
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client, override_settings
from django.test.client import BOUNDARY, encode_multipart
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils.http import int_to_base36
from django.utils.timezone import now
from freezegun import freeze_time
from openedx_filters import PipelineStep
from openedx_filters.learning.filters import StudentLoginRequested, StudentRegistrationRequested
from rest_framework.test import APITestCase

from common.djangoapps.student.models import Registration
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.user_api.models import UserRetirementRequest
from openedx.core.djangoapps.user_authn.views import login, password_reset, register
from openedx.core.djangolib.testing.utils import skip_unless_cms, skip_unless_lms
from openedx.envs.common import REGISTRATION_EXTRA_FIELDS as STOCK_EXTRA_FIELDS

from .. import authn_views

REGISTRATIONS = "/api/user/v2/registrations/"
V1_REGISTRATION = "/api/user/v1/account/registration/"
V2_REGISTRATION = "/api/user/v2/account/registration/"
#: Every older address registering accounts. Only the first two are marked superseded.
OLDER_ADDRESSES = (
    V1_REGISTRATION,
    V2_REGISTRATION,
    "/user_api/v1/account/registration/",
    "/user_api/v2/account/registration/",
    "/create_account",
)
SIGNED_IN_COOKIES = {"csrftoken", "edx-user-info", "edxloggedin", "openedx-language-preference", "sessionid"}
MULTIPART = "multipart/form-data"
FORM = "application/x-www-form-urlencoded"
JSON = "application/json"

REGISTRATION_VALIDATIONS = "/api/user/v2/registration_validations/"
V1_REGISTRATION_VALIDATION = "/api/user/v1/validation/registration"


class RefuseRegistrationStep(PipelineStep):
    """A deployment's own step refusing every registration."""

    def run_filter(self, form_data):  # pylint: disable=arguments-differ
        raise StudentRegistrationRequested.PreventRegistration(
            "Registration is closed.", status_code=403, error_code="registration-closed",
        )


REFUSING_STEP = {
    "org.openedx.learning.student.registration.requested.v1": {
        "pipeline": [f"{__name__}.RefuseRegistrationStep"],
        "fail_silently": False,
    },
}


def registration_form(name):
    """Return a registration the test settings accept, for an account called ``name``."""
    return {
        "email": f"{name}@example.com",
        "name": name.replace("_", " ").title(),
        "username": name,
        "password": "Password1234!x",
        "honor_code": "true",
        "country": "PK",
    }


def with_confirm_email():
    """Return settings requiring the email address twice, in a mapping of their own."""
    return override_settings(
        REGISTRATION_EXTRA_FIELDS={**settings.REGISTRATION_EXTRA_FIELDS, "confirm_email": "required"},
    )


#: Each way a request is refused: its status, the settings it needs, the method and what is sent.
REFUSALS = {
    "nothing sent": (400, {}, "post", {"data": {}}),
    "a JSON body": (400, {}, "post", {"data": registration_form("as_json"), "content_type": "application/json"}),
    "an unknown country": (400, {}, "post", {"data": {**registration_form("nowhere"), "country": "ZZ"}}),
    "a body that cannot be parsed": (400, {}, "post", {"data": "x", "content_type": MULTIPART}),
    "another provider required": (
        403, {"ENABLE_REQUIRE_THIRD_PARTY_AUTH": True}, "post", {"data": registration_form("elsewhere")},
    ),
    "no accounts created here": (
        403, {"ALLOW_PUBLIC_ACCOUNT_CREATION": False}, "post", {"data": registration_form("closed")},
    ),
    "a step the site adds": (
        403, {"OPEN_EDX_FILTERS_CONFIG": REFUSING_STEP}, "post", {"data": registration_form("stepped")},
    ),
    "a method not served": (405, {}, "put", {}),
    "a form asked for as HTML": (406, {}, "get", {"HTTP_ACCEPT": "text/html"}),
    "a registration answered as HTML": (406, {}, "post", {"data": {}, "HTTP_ACCEPT": "text/html"}),
    "a name already taken": (409, {}, "post", {"data": registration_form("taken")}),
    "a media type not read": (415, {}, "post", {"data": "x", "content_type": "text/plain"}),
}


#: The refusals the framework raises itself, which mark the transaction they run in for rollback.
FRAMEWORK_REFUSALS = {
    "a body that cannot be parsed",
    "a method not served",
    "a form asked for as HTML",
    "a registration answered as HTML",
    "a media type not read",
}


def send(method, address, case=None, **kwargs):
    """
    Send one request from a new client.

    Registration runs outside the request's transaction, so a framework refusal
    is given one of its own; the handler refuses to run inside one.
    """
    with transaction.atomic() if case in FRAMEWORK_REFUSALS else nullcontext():
        return getattr(Client(), method)(address, **kwargs)


def published(document, address, method, status):
    """Return the JSON shape ``document`` publishes for one response."""
    return document["paths"][address][method]["responses"][str(status)]["content"]["application/json"]["schema"]


@skip_unless_lms
class RegistrationRouteTests(APITestCase):
    """Where the address is mounted."""

    def test_the_address_is_answered_by_a_view_extending_the_older_one(self):
        assert reverse("user_v2:registration_list") == REGISTRATIONS
        view = resolve(REGISTRATIONS).func.view_class
        assert view is authn_views.RegistrationView
        assert view.__bases__ == (register.RegistrationView,)
        assert view.__name__ == "RegistrationView"

    def test_the_older_names_stay_where_they_were(self):
        older = {"user_api_registration": V1_REGISTRATION, "user_api_registration_v2": V2_REGISTRATION}
        for name, address in older.items():
            assert reverse(name) == address
            assert resolve(address).func.view_class is register.RegistrationView

    def test_the_address_without_its_slash_is_redirected(self):
        response = Client().get(REGISTRATIONS.rstrip("/"))
        assert response.status_code == 301
        assert response["Location"] == REGISTRATIONS


class SameAnswerMixin:
    """Compare the answer of an older address with that of the one replacing it."""

    def assert_same_answer(self, legacy, conforming, status):
        assert (legacy.status_code, conforming.status_code) == (status, status), (legacy.content, conforming.content)
        assert conforming["Content-Type"] == legacy["Content-Type"]
        assert set(conforming.cookies) == set(legacy.cookies)
        assert conforming.content == legacy.content


@skip_unless_lms
@ddt.ddt
class RegistrationParityTests(SameAnswerMixin, APITestCase):
    """The address answers as the version 2 address it replaces does."""

    @ddt.data(True, False)
    def test_the_form_is_the_same_bytes_and_names_the_older_address(self, third_party_auth):
        with override_settings(ENABLE_THIRD_PARTY_AUTH=third_party_auth):
            legacy, conforming = Client().get(V2_REGISTRATION), Client().get(REGISTRATIONS)
        self.assert_same_answer(legacy, conforming, 200)
        assert "csrftoken" in conforming.cookies
        assert conforming.json()["submit_url"] == V2_REGISTRATION

    def test_head_is_answered_alike(self):
        self.assert_same_answer(Client().head(V2_REGISTRATION), Client().head(REGISTRATIONS), 200)

    def test_options_differ_only_in_the_description(self):
        legacy, conforming = Client().options(V2_REGISTRATION), Client().options(REGISTRATIONS)
        assert (legacy.status_code, conforming.status_code) == (200, 200)
        old, new = legacy.json(), conforming.json()
        assert old.pop("description") != new.pop("description")
        assert new == old

    def test_a_configured_confirmation_field_is_offered_and_required_as_by_version_two(self):
        with with_confirm_email():
            legacy, conforming = Client().get(V2_REGISTRATION), Client().get(REGISTRATIONS)
            self.assert_same_answer(legacy, conforming, 200)
            assert "confirm_email" in [field["name"] for field in conforming.json()["fields"]]

            legacy = Client().post(V2_REGISTRATION, registration_form("unconfirmed"))
            conforming = Client().post(REGISTRATIONS, registration_form("unconfirmed"))
            self.assert_same_answer(legacy, conforming, 400)
            assert conforming.json() == {
                "confirm_email": [{"user_message": "You are missing one or more required fields"}],
                "error_code": "validation-error",
            }

            assert "confirm_email" not in [field["name"] for field in Client().get(V1_REGISTRATION).json()["fields"]]
            assert Client().post(V1_REGISTRATION, registration_form("unconfirmed")).status_code == 200

    def test_a_query_string_naming_v1_is_answered_by_the_version_one_rules_at_both(self):
        query = "?next=/courses/course-v1:org+course+run/about"
        with with_confirm_email():
            legacy, conforming = Client().get(V2_REGISTRATION + query), Client().get(REGISTRATIONS + query)
            self.assert_same_answer(legacy, conforming, 200)
            assert conforming.json()["submit_url"] == V1_REGISTRATION
            for address, name in ((V2_REGISTRATION, "queried_old"), (REGISTRATIONS, "queried_new")):
                assert Client().post(address + query, registration_form(name)).status_code == 200, address

    def test_an_account_is_created_and_the_caller_signed_in_whatever_token_is_sent(self):
        """No credentials are read, so a restricted application's token changes nothing."""
        token = create_jwt_for_user(UserFactory(), additional_claims={"is_restricted": True})
        redirects = []
        for address, name in ((V2_REGISTRATION, "old_caller"), (REGISTRATIONS, "new_caller")):
            client = Client(enforce_csrf_checks=True)
            response = client.post(address, registration_form(name), HTTP_AUTHORIZATION=f"JWT {token}")
            assert response.status_code == 200, response.content
            assert response["Content-Type"] == "application/json"
            assert set(response.cookies) == SIGNED_IN_COOKIES
            user = User.objects.get(username=name)
            body = response.json()
            redirects.append(body.pop("redirect_url"))
            assert body == {
                "authenticated_user": {"username": name, "full_name": user.profile.name, "user_id": user.id},
                "success": True,
            }
            assert int(client.session["_auth_user_id"]) == user.id
        assert redirects[0] == redirects[1]
        assert redirects[0].endswith("/dashboard")

    @ddt.data(*REFUSALS)
    def test_a_refusal_is_the_same_at_both(self, case):
        status, overrides, method, kwargs = REFUSALS[case]
        UserFactory(username="taken", email="taken@example.com")
        accounts = User.objects.count()
        suggestions = mock.patch.object(register, "generate_username_suggestions", return_value=["taken_1"])
        with override_settings(**overrides), suggestions:
            legacy = send(method, V2_REGISTRATION, case, **kwargs)
            conforming = send(method, REGISTRATIONS, case, **kwargs)
        self.assert_same_answer(legacy, conforming, status)
        assert User.objects.count() == accounts

    @ddt.data((True, {"django_session"}), (False, set()))
    @ddt.unpack
    def test_reading_the_form_writes_only_the_callers_session(self, third_party_auth, tables):
        write = re.compile(r'^\s*(?:INSERT INTO|UPDATE|DELETE FROM)\s+["`]?(\w+)')
        with override_settings(ENABLE_THIRD_PARTY_AUTH=third_party_auth):
            for address in (V2_REGISTRATION, REGISTRATIONS):
                with CaptureQueriesContext(connection) as queries:
                    assert Client().get(address).status_code == 200
                matches = (write.match(query["sql"]) for query in queries.captured_queries)
                assert {match.group(1) for match in matches if match} == tables, address

    def assert_as_many_queries(self, legacy, conforming):
        """Assert ``conforming`` takes the queries ``legacy`` does, once both addresses have been warmed."""
        legacy("warm_old")
        conforming("warm_new")
        with CaptureQueriesContext(connection) as queries:
            assert legacy("count_old").status_code == 200
        expected = len(queries.captured_queries)
        with self.assertNumQueries(expected):
            assert conforming("count_new").status_code == 200

    def test_reading_the_form_takes_as_many_queries_at_either(self):
        self.assert_as_many_queries(
            lambda name: Client().get(V2_REGISTRATION),
            lambda name: Client().get(REGISTRATIONS),
        )

    def test_registering_takes_as_many_queries_at_either(self):
        self.assert_as_many_queries(
            lambda name: Client().post(V2_REGISTRATION, registration_form(name)),
            lambda name: Client().post(REGISTRATIONS, registration_form(name)),
        )


@skip_unless_lms
@ddt.ddt
@override_settings(CACHES={
    **settings.CACHES,
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "user_v2_registrations"},
})
class RegistrationLimitTests(APITestCase):
    """The registrations counted against a client are counted at every address registering accounts."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        # The limit is counted in fixed windows: hold the clock so that one cannot end part way through a test.
        frozen = freeze_time()
        frozen.start()
        self.addCleanup(frozen.stop)

    def spend(self, address):
        allowed = int(settings.REGISTRATION_RATELIMIT.split("/")[0])
        assert [send("post", address).status_code for _ in range(allowed)] == [400] * allowed

    def assert_limited(self, address):
        response = send("post", address)
        assert response.status_code == 403, address
        assert response.json() == {"error_code": "forbidden-request"}, address

    @ddt.data(*OLDER_ADDRESSES)
    def test_requests_sent_to_an_older_address_count_here(self, address):
        self.spend(address)
        self.assert_limited(REGISTRATIONS)
        assert send("post", REGISTRATIONS, REMOTE_ADDR="10.0.0.9").status_code == 400

    def test_requests_sent_here_count_at_every_older_address(self):
        self.spend(REGISTRATIONS)
        for address in OLDER_ADDRESSES:
            self.assert_limited(address)


TOO_SHORT = "This password is too short. It must contain at least 8 characters."
ACCEPTABLE_VALUES = {
    "name": "Free Person",
    "username": "free_person",
    "email": "free@example.com",
    "confirm_email": "free@example.com",
    "password": "Password1234!x",
    "country": "PK",
}
REFUSED_VALUES = {
    "name": "http://example.com",
    "username": "taken",
    "email": "taken@example.com",
    "confirm_email": "other@example.com",
    "password": "p",
    "country": "--",
}
SUGGESTIONS = ["suggested_1", "suggested_2"]

#: What is sent, and the body it is answered with where an account named ``taken`` exists.
CHECKS = {
    "nothing": ({}, {"validation_decisions": {}}),
    "values that are acceptable": (
        ACCEPTABLE_VALUES,
        {"validation_decisions": dict.fromkeys(ACCEPTABLE_VALUES, ""), "username_suggestions": SUGGESTIONS},
    ),
    "values that are refused": (
        REFUSED_VALUES,
        {
            "validation_decisions": {
                "name": "Enter a valid name",
                "username": "It looks like this username is already taken",
                "email": "This email is already associated with an existing account",
                "confirm_email": "The email addresses do not match",
                "password": TOO_SHORT,
                "country": "Select your country or region of residence",
            },
            "username_suggestions": SUGGESTIONS,
        },
    ),
    "one field named among those sent": (
        {**REFUSED_VALUES, "form_field_key": "password"},
        {"validation_decisions": {"password": TOO_SHORT}},
    ),
    "one field named and not sent": (
        {"form_field_key": "confirm_email", "email": "free@example.com"},
        {"validation_decisions": {"confirm_email": "The email addresses do not match"}},
    ),
    "a key naming no field": (
        {"form_field_key": "nickname", "email": "free@example.com"},
        {"validation_decisions": {"email": ""}},
    ),
}

#: Each way a check is refused by the framework: its status, the method and what is sent.
CHECK_REFUSALS = {
    "a body that is not JSON": (400, "post", {"data": "{", "content_type": JSON}),
    "a form that cannot be parsed": (400, "post", {"data": "x", "content_type": MULTIPART}),
    "a read": (405, "get", {}),
    "a head": (405, "head", {}),
    "a method not served": (405, "put", {}),
    "an answer asked for as HTML": (406, "post", {"data": {}, "HTTP_ACCEPT": "text/html"}),
    "a media type not read": (415, "post", {"data": "x", "content_type": "text/plain"}),
}


def check_values(address, sent, content_type=MULTIPART, client=None, **extra):
    """Send one set of values to be checked, encoded as ``content_type``."""
    if content_type == JSON:
        data = json.dumps(sent)
    elif content_type == FORM:
        data = urlencode(sent)
    else:
        data = encode_multipart(BOUNDARY, sent)
        content_type = f"{MULTIPART}; boundary={BOUNDARY}"
    return (client or Client()).post(address, data, content_type=content_type, **extra)


def fixed_suggestions():
    """Return a patch making the usernames suggested, otherwise drawn at random, the same every time."""
    return mock.patch.object(register, "generate_username_suggestions", return_value=SUGGESTIONS)


@skip_unless_lms
class RegistrationValidationRouteTests(APITestCase):
    """Where the validation address is mounted."""

    def test_the_address_is_answered_by_a_view_extending_the_older_one(self):
        assert reverse("user_v2:registration_validation_list") == REGISTRATION_VALIDATIONS
        view = resolve(REGISTRATION_VALIDATIONS).func.view_class
        assert view is authn_views.RegistrationValidationView
        assert view.__bases__ == (register.RegistrationValidationView,)
        assert view.__name__ == "RegistrationValidationView"

    def test_the_older_name_stays_where_it_was(self):
        assert reverse("registration_validation") == V1_REGISTRATION_VALIDATION
        assert resolve(V1_REGISTRATION_VALIDATION).func.view_class is register.RegistrationValidationView

    def test_only_the_new_address_takes_a_slash_and_redirects_without_one(self):
        response = Client().post(REGISTRATION_VALIDATIONS.rstrip("/"), {})
        assert response.status_code == 301
        assert response["Location"] == REGISTRATION_VALIDATIONS
        assert Client().post(f"{V1_REGISTRATION_VALIDATION}/", {}).status_code == 404


@skip_unless_lms
@ddt.ddt
class RegistrationValidationParityTests(SameAnswerMixin, APITestCase):
    """Values are judged here as they are at the older address."""

    def setUp(self):
        super().setUp()
        UserFactory(username="taken", email="taken@example.com")

    @ddt.data(*itertools.product(CHECKS, (JSON, FORM, MULTIPART)))
    @ddt.unpack
    def test_values_are_judged_alike(self, case, content_type):
        sent, expected = CHECKS[case]
        with fixed_suggestions():
            legacy = check_values(V1_REGISTRATION_VALIDATION, sent, content_type)
            conforming = check_values(REGISTRATION_VALIDATIONS, sent, content_type)
        self.assert_same_answer(legacy, conforming, 200)
        assert conforming.json() == expected

    @ddt.data(*CHECK_REFUSALS)
    def test_a_refusal_is_the_same_at_both(self, case):
        status, method, kwargs = CHECK_REFUSALS[case]
        legacy = getattr(Client(), method)(V1_REGISTRATION_VALIDATION, **kwargs)
        conforming = getattr(Client(), method)(REGISTRATION_VALIDATIONS, **kwargs)
        self.assert_same_answer(legacy, conforming, status)
        assert conforming["Allow"] == legacy["Allow"] == "POST, OPTIONS"

    def test_options_differ_only_in_the_description(self):
        legacy = Client().options(V1_REGISTRATION_VALIDATION)
        conforming = Client().options(REGISTRATION_VALIDATIONS)
        assert (legacy.status_code, conforming.status_code) == (200, 200)
        old, new = legacy.json(), conforming.json()
        assert old.pop("description") != new.pop("description")
        assert new == old

    def test_no_credentials_are_read_and_no_csrf_token_is_asked_for(self):
        """A restricted application's token, a broken one and a session all change nothing."""
        caller = UserFactory(password="Password1234!x")
        restricted = create_jwt_for_user(caller, additional_claims={"is_restricted": True})
        signed_in = Client(enforce_csrf_checks=True)
        assert signed_in.login(username=caller.username, password="Password1234!x")
        callers = (
            {"client": Client(enforce_csrf_checks=True), "HTTP_AUTHORIZATION": f"JWT {restricted}"},
            {"client": Client(enforce_csrf_checks=True), "HTTP_AUTHORIZATION": "JWT not-a-jwt"},
            {"client": signed_in},
        )
        for sent_by in callers:
            for address in (V1_REGISTRATION_VALIDATION, REGISTRATION_VALIDATIONS):
                response = check_values(address, {"email": "free@example.com"}, **sent_by)
                assert response.status_code == 200, response.content
                assert response.json() == {"validation_decisions": {"email": ""}}

    def test_a_check_writes_nothing_and_takes_as_many_queries_at_either(self):
        with fixed_suggestions():
            for address in (V1_REGISTRATION_VALIDATION, REGISTRATION_VALIDATIONS):
                check_values(address, REFUSED_VALUES)
            with CaptureQueriesContext(connection) as queries:
                assert check_values(V1_REGISTRATION_VALIDATION, REFUSED_VALUES).status_code == 200
            with self.assertNumQueries(len(queries.captured_queries)):
                assert check_values(REGISTRATION_VALIDATIONS, REFUSED_VALUES).status_code == 200
        written = re.compile(r"^\s*(?:INSERT|UPDATE|DELETE)\b")
        assert not [query["sql"] for query in queries.captured_queries if written.match(query["sql"])]


@skip_unless_lms
@override_settings(CACHES={
    **settings.CACHES,
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "user_v2_validations"},
})
class RegistrationValidationLimitTests(APITestCase):
    """The checks counted against a client are counted at both addresses."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        # The limit is counted in fixed windows: hold the clock so that one cannot end part way through a test.
        frozen = freeze_time()
        frozen.start()
        self.addCleanup(frozen.stop)

    def spend(self, address):
        allowed = int(settings.REGISTRATION_VALIDATION_RATELIMIT.split("/")[0])
        assert [check_values(address, {}).status_code for _ in range(allowed)] == [200] * allowed

    def assert_limited(self, address):
        response = check_values(address, {})
        assert response.status_code == 403, address
        assert response.json() == {"detail": "You do not have permission to perform this action."}, address

    def test_checks_sent_to_the_older_address_count_here(self):
        self.spend(V1_REGISTRATION_VALIDATION)
        self.assert_limited(REGISTRATION_VALIDATIONS)
        assert check_values(REGISTRATION_VALIDATIONS, {}, REMOTE_ADDR="10.0.0.9").status_code == 200

    def test_checks_sent_here_count_at_the_older_address(self):
        self.spend(REGISTRATION_VALIDATIONS)
        self.assert_limited(V1_REGISTRATION_VALIDATION)


@skip_unless_lms
class RegistrationDocumentTests(APITestCase):
    """What the published documents say about the address and the ones it replaces."""

    def document(self, url):
        response = self.client.get(url)
        assert response.status_code == 200
        return yaml.safe_load(response.content)

    def test_the_lms_document_publishes_both_operations(self):
        document = self.document("/lms-api/schema/")
        operations = document["paths"][REGISTRATIONS]
        assert {
            method: (operation["operationId"], operation["tags"], sorted(operation["responses"]))
            for method, operation in operations.items()
        } == {
            "get": ("v2_registrations_retrieve", ["user"], ["200", "406"]),
            "post": ("v2_registrations_create", ["user"], ["200", "400", "403", "406", "409", "415"]),
        }
        assert not any("deprecated" in operation for operation in operations.values())
        assert set(operations["post"]["requestBody"]["content"]) == {FORM, MULTIPART}
        assert V1_REGISTRATION not in document["paths"]
        assert V2_REGISTRATION not in document["paths"]

    def test_every_published_status_is_one_a_request_here_is_answered_with(self):
        """The refusals sent above, the success, and the limit, which also answers 403."""
        operations = self.document("/lms-api/schema/")["paths"][REGISTRATIONS]
        for method, operation in operations.items():
            refused = {status for status, _settings, sent_by, _kwargs in REFUSALS.values() if sent_by == method}
            assert set(operation["responses"]) == {str(status) for status in refused | {200}}

    def test_the_published_shapes_hold_the_bodies_sent(self):
        document = self.document("/lms-api/schema/")

        def check(response, method):
            shape = published(document, REGISTRATIONS, method, response.status_code)
            jsonschema.validate(response.json(), shape)

        check(send("get", REGISTRATIONS), "get")
        check(send("post", REGISTRATIONS), "post")
        check(send("post", REGISTRATIONS, "a body that cannot be parsed", data="x", content_type=MULTIPART), "post")
        check(send("post", REGISTRATIONS, data=registration_form("shaped")), "post")
        check(send("post", REGISTRATIONS, data=registration_form("shaped")), "post")

    def test_the_fields_published_as_required_are_the_stock_forms(self):
        content = self.document("/lms-api/schema/")["paths"][REGISTRATIONS]["post"]["requestBody"]["content"]
        shape = content[FORM]["schema"]
        with override_settings(REGISTRATION_EXTRA_FIELDS=dict(STOCK_EXTRA_FIELDS)):
            refused = set(send("post", REGISTRATIONS).json()) - {"error_code"}
        # The terms of service are taken from `honor_code` when absent.
        assert refused == set(shape["required"]) | {"password", "terms_of_service"}
        assert shape["anyOf"][0] == {"required": ["password"]}

    def test_only_the_superseded_operations_are_marked(self):
        paths = self.document("/api-docs/schema/")["paths"]
        for address in (V1_REGISTRATION, V2_REGISTRATION):
            assert {method: operation.get("deprecated") for method, operation in paths[address].items()} == {
                "get": True, "post": True,
            }, address
            # The new address describes its body without changing what the older ones publish.
            assert "requestBody" not in paths[address]["post"], address
        assert set(paths[REGISTRATIONS]) == {"get", "post"}
        assert not any("deprecated" in operation for operation in paths[REGISTRATIONS].values())
        for address in OLDER_ADDRESSES[2:]:
            assert not any("deprecated" in operation for operation in paths[address].values()), address

    def test_the_lms_document_publishes_the_validation(self):
        document = self.document("/lms-api/schema/")
        operations = document["paths"][REGISTRATION_VALIDATIONS]
        assert {
            method: (operation["operationId"], operation["tags"], sorted(operation["responses"]))
            for method, operation in operations.items()
        } == {
            "post": ("v2_registration_validations_create", ["user"], ["200", "400", "403", "406", "415"]),
        }
        assert "deprecated" not in operations["post"]
        body = operations["post"]["requestBody"]
        assert not body.get("required")
        assert set(body["content"]) == {JSON, FORM, MULTIPART}
        fields = set(body["content"][JSON]["schema"]["properties"])
        assert fields == set(register.RegistrationValidationView.validation_handlers) | {
            "form_field_key", "reset_password_page",
        }
        assert V1_REGISTRATION_VALIDATION not in document["paths"]

    def test_every_status_published_for_the_validation_is_one_it_answers_with(self):
        """The refusals sent above, the decisions, and the limit, which answers 403."""
        operation = self.document("/lms-api/schema/")["paths"][REGISTRATION_VALIDATIONS]["post"]
        refused = {status for status, method, _kwargs in CHECK_REFUSALS.values() if method == "post"}
        assert set(operation["responses"]) == {str(status) for status in refused | {200, 403}}

    def test_the_published_shapes_hold_the_validation_bodies_sent(self):
        document = self.document("/lms-api/schema/")

        def held(response):
            shape = published(document, REGISTRATION_VALIDATIONS, "post", response.status_code)
            jsonschema.validate(response.json(), shape)

        UserFactory(username="taken", email="taken@example.com")
        for sent, _expected in CHECKS.values():
            held(check_values(REGISTRATION_VALIDATIONS, sent))
        for _status, method, kwargs in CHECK_REFUSALS.values():
            if method == "post":
                held(Client().post(REGISTRATION_VALIDATIONS, **kwargs))

    def test_only_the_superseded_validation_is_marked(self):
        paths = self.document("/api-docs/schema/")["paths"]
        operations = paths[V1_REGISTRATION_VALIDATION]
        assert {method: operation.get("deprecated") for method, operation in operations.items()} == {"post": True}
        assert set(paths[REGISTRATION_VALIDATIONS]) == {"post"}
        assert "deprecated" not in paths[REGISTRATION_VALIDATIONS]["post"]


@skip_unless_cms
class StudioRegistrationDocumentTests(APITestCase):
    """Studio serves the older addresses and not this one."""

    def test_the_superseded_operations_are_marked(self):
        response = self.client.get("/api-docs/schema/")
        assert response.status_code == 200
        paths = yaml.safe_load(response.content)["paths"]
        for address in (V1_REGISTRATION, V2_REGISTRATION):
            assert {method: operation.get("deprecated") for method, operation in paths[address].items()} == {
                "get": True, "post": True,
            }, address
        assert REGISTRATIONS not in paths

    def test_the_superseded_validation_is_marked(self):
        response = self.client.get("/api-docs/schema/")
        assert response.status_code == 200
        paths = yaml.safe_load(response.content)["paths"]
        operations = paths[V1_REGISTRATION_VALIDATION]
        assert {method: operation.get("deprecated") for method, operation in operations.items()} == {"post": True}
        assert REGISTRATION_VALIDATIONS not in paths


LOGIN_SESSIONS = "/api/user/v2/login_sessions/"
V1_LOGIN_SESSION = "/api/user/v1/account/login_session/"
V2_LOGIN_SESSION = "/api/user/v2/account/login_session/"
#: How the documents spell the two addresses above, whose version is a part of the path.
SUPERSEDED_LOGIN_SESSION = "/api/user/{api_version}/account/login_session/"
#: The same view at its other mount, which is not marked superseded.
UNMARKED_LOGIN_SESSION = "/user_api/{api_version}/account/login_session/"
#: Each older address signing in, with the field it reads the account from.
OLDER_SIGN_INS = (
    (V1_LOGIN_SESSION, "email"),
    (V2_LOGIN_SESSION, "email_or_username"),
    ("/user_api/v1/account/login_session/", "email"),
    ("/user_api/v2/account/login_session/", "email_or_username"),
    ("/login_ajax", "email"),
)

PASSWORD = "Password1234"
MISSING_LOGIN_FIELDS = "There was an error receiving your login information. Please email us."
TOO_MANY_LOGINS = "Too many failed login attempts. Try again later."


class RefuseLoginStep(PipelineStep):
    """A deployment's own step refusing every sign-in."""

    def run_filter(self, user):  # pylint: disable=arguments-differ
        raise StudentLoginRequested.PreventLogin("Sign-in is closed.", error_code="sign-in-closed")


REFUSING_LOGIN_STEP = {
    "org.openedx.learning.student.login.requested.v1": {
        "pipeline": [f"{__name__}.RefuseLoginStep"],
        "fail_silently": False,
    },
}


def credentials(named="signing_in", password=PASSWORD):
    """Return a sign-in as version 2 reads it."""
    return {"email_or_username": named, "password": password}


#: Each way a sign-in is refused: its status, the settings it needs, the method and what is sent.
LOGIN_REFUSALS = {
    "a wrong password": (400, {}, "post", {"data": credentials(password="wrong")}),
    "an unknown account": (400, {}, "post", {"data": credentials("nobody")}),
    "nothing sent": (400, {}, "post", {"data": {}}),
    "a JSON body": (400, {}, "post", {"data": credentials(), "content_type": JSON}),
    "a body that cannot be parsed": (400, {}, "post", {"data": "x", "content_type": MULTIPART}),
    "an inactive account": (400, {}, "post", {"data": credentials("not_active")}),
    "a step the site adds": (400, {"OPEN_EDX_FILTERS_CONFIG": REFUSING_LOGIN_STEP}, "post", {"data": credentials()}),
    "another provider required": (403, {"ENABLE_REQUIRE_THIRD_PARTY_AUTH": True}, "post", {"data": credentials()}),
    "a method not served": (405, {}, "put", {}),
    "a form asked for as HTML": (406, {}, "get", {"HTTP_ACCEPT": "text/html"}),
    "a sign-in answered as HTML": (406, {}, "post", {"data": {}, "HTTP_ACCEPT": "text/html"}),
    "a media type not read": (415, {}, "post", {"data": "x", "content_type": "text/plain"}),
}


def make_accounts():
    """Make the accounts the sign-ins above name."""
    user = UserFactory(username="signing_in", email="signing_in@example.com", password=PASSWORD)
    Registration().register(UserFactory(username="not_active", password=PASSWORD, is_active=False))
    return user


def provider_sign_in_under_way(**authenticated):
    """Return a patch making a sign-in through another provider be under way in the caller's session."""
    running = {"backend": "oa2-provider", "kwargs": {"username": "elsewhere", "uid": "elsewhere"}}
    return mock.patch.multiple(
        login.pipeline,
        running=mock.Mock(return_value=True),
        get=mock.Mock(return_value=running),
        get_complete_url=mock.Mock(return_value="/auth/complete/oa2-provider/"),
        get_authenticated_user=mock.Mock(**authenticated),
    )


def known_provider():
    """Return a patch naming the provider of the sign-in under way."""
    return mock.patch.object(
        login.provider.Registry, "get_from_pipeline", return_value=SimpleNamespace(name="Provider"),
    )


def exposed_password(times):
    """Return a patch making the password sent be one found ``times`` over in lists of exposed passwords."""
    return mock.patch.object(login, "check_pwned_password_and_send_track_event", return_value={"frequency": times})


def as_json_schema(shape):
    """Spell OpenAPI's ``nullable`` the way ``jsonschema`` reads it."""
    if isinstance(shape, list):
        return [as_json_schema(item) for item in shape]
    if not isinstance(shape, dict):
        return shape
    spelled = {key: as_json_schema(value) for key, value in shape.items() if key != "nullable"}
    if shape.get("nullable") is True:
        spelled["type"] = [spelled["type"], "null"]
    return spelled


@skip_unless_lms
class LoginSessionRouteTests(APITestCase):
    """Where the sign-in address is mounted."""

    def test_the_address_is_answered_by_a_view_extending_the_older_one_as_version_two(self):
        assert reverse("user_v2:login_session_list") == LOGIN_SESSIONS
        match = resolve(LOGIN_SESSIONS)
        assert match.func.view_class is authn_views.LoginSessionView
        assert match.func.view_class.__bases__ == (login.LoginSessionView,)
        assert match.func.view_class.__name__ == "LoginSessionView"
        assert match.kwargs == {"api_version": "v2"}

    def test_the_older_names_stay_where_they_were(self):
        for version, address in (("v1", V1_LOGIN_SESSION), ("v2", V2_LOGIN_SESSION)):
            assert reverse("user_api_login_session", kwargs={"api_version": version}) == address
            assert resolve(address).func.view_class is login.LoginSessionView

    def test_the_address_without_its_slash_is_redirected(self):
        for method in ("get", "post"):
            response = getattr(Client(), method)(LOGIN_SESSIONS.rstrip("/"))
            assert response.status_code == 301
            assert response["Location"] == LOGIN_SESSIONS


@skip_unless_lms
@ddt.ddt
class LoginSessionParityTests(SameAnswerMixin, APITestCase):
    """The address answers as the version 2 address it replaces does."""

    def setUp(self):
        super().setUp()
        self.user = make_accounts()

    def both(self, data, client=Client, **extra):
        """Send one sign-in to the version 2 address and to this one, each from a new client."""
        return client().post(V2_LOGIN_SESSION, data, **extra), client().post(LOGIN_SESSIONS, data, **extra)

    @ddt.data(True, False)
    def test_the_form_is_the_same_bytes_and_describes_the_version_one_sign_in(self, third_party_auth):
        with override_settings(ENABLE_THIRD_PARTY_AUTH=third_party_auth):
            legacy, conforming = Client().get(V2_LOGIN_SESSION), Client().get(LOGIN_SESSIONS)
            self.assert_same_answer(legacy, conforming, 200)
            assert Client().get(V1_LOGIN_SESSION).content == conforming.content
        assert "csrftoken" in conforming.cookies
        assert conforming.json()["submit_url"] == V1_LOGIN_SESSION
        assert [field["name"] for field in conforming.json()["fields"]] == ["email", "password"]

    def test_reading_the_form_reads_no_credentials(self):
        expected = Client().get(LOGIN_SESSIONS).content
        signed_in = Client()
        assert signed_in.login(username="signing_in", password=PASSWORD)
        restricted = create_jwt_for_user(self.user, additional_claims={"is_restricted": True})
        for client, extra in (
            (signed_in, {}),
            (Client(), {"HTTP_AUTHORIZATION": f"JWT {restricted}"}),
            (Client(), {"HTTP_AUTHORIZATION": "JWT not-a-jwt"}),
        ):
            response = client.get(LOGIN_SESSIONS, **extra)
            assert response.status_code == 200
            assert response.content == expected

    @ddt.data((True, {"django_session"}), (False, set()))
    @ddt.unpack
    def test_reading_the_form_writes_only_the_callers_session(self, third_party_auth, tables):
        write = re.compile(r'^\s*(?:INSERT INTO|UPDATE|DELETE FROM)\s+["`]?(\w+)')
        with override_settings(ENABLE_THIRD_PARTY_AUTH=third_party_auth):
            for address in (V2_LOGIN_SESSION, LOGIN_SESSIONS):
                with CaptureQueriesContext(connection) as queries:
                    assert Client().get(address).status_code == 200
                matches = (write.match(query["sql"]) for query in queries.captured_queries)
                assert {match.group(1) for match in matches if match} == tables, address

    def test_head_is_answered_alike(self):
        self.assert_same_answer(Client().head(V2_LOGIN_SESSION), Client().head(LOGIN_SESSIONS), 200)

    def test_options_differ_only_in_the_description(self):
        legacy, conforming = Client().options(V2_LOGIN_SESSION), Client().options(LOGIN_SESSIONS)
        assert (legacy.status_code, conforming.status_code) == (200, 200)
        old, new = legacy.json(), conforming.json()
        assert old.pop("description") != new.pop("description")
        assert new == old

    @ddt.data("signing_in", "signing_in@example.com")
    def test_an_account_is_signed_in_to_by_its_username_or_its_email(self, named):
        clients = [Client(), Client()]
        legacy = clients[0].post(V2_LOGIN_SESSION, credentials(named))
        conforming = clients[1].post(LOGIN_SESSIONS, credentials(named))
        self.assert_same_answer(legacy, conforming, 200)
        assert set(conforming.cookies) == SIGNED_IN_COOKIES
        assert conforming.json() == {"success": True, "redirect_url": None}
        assert int(clients[1].session["_auth_user_id"]) == self.user.id

    def test_the_account_is_not_read_from_the_version_one_field(self):
        """The one difference from version 1: the name of the field the account is sent in."""
        version_one = {"email": "signing_in@example.com", "password": PASSWORD}
        legacy, conforming = self.both(version_one)
        self.assert_same_answer(legacy, conforming, 400)
        assert conforming.json() == {"success": False, "value": MISSING_LOGIN_FIELDS, "email": None}
        assert Client().post(V1_LOGIN_SESSION, version_one).status_code == 200

        assert Client().post(V1_LOGIN_SESSION, credentials()).json()["value"] == MISSING_LOGIN_FIELDS
        assert Client().post(LOGIN_SESSIONS, credentials()).status_code == 200

    def test_a_csrf_token_is_needed(self):
        legacy, conforming = self.both(credentials(), client=lambda: Client(enforce_csrf_checks=True))
        self.assert_same_answer(legacy, conforming, 403)
        assert conforming["Content-Type"].startswith("text/html")

    @ddt.data("header", "field")
    def test_the_token_the_form_sets_lets_the_caller_sign_in(self, sent_in):
        for address in (V2_LOGIN_SESSION, LOGIN_SESSIONS):
            client = Client(enforce_csrf_checks=True)
            client.get(address)
            token = client.cookies["csrftoken"].value
            data, extra = credentials(), {}
            if sent_in == "header":
                extra["HTTP_X_CSRFTOKEN"] = token
            else:
                data["csrfmiddlewaretoken"] = token
            response = client.post(address, data, **extra)
            assert response.status_code == 200, (address, response.content)
            assert response.json() == {"success": True, "redirect_url": None}

    def test_credentials_in_a_header_are_not_read(self):
        restricted = create_jwt_for_user(self.user, additional_claims={"is_restricted": True})
        for header in (f"JWT {restricted}", "JWT not-a-jwt"):
            legacy, conforming = self.both(credentials(), HTTP_AUTHORIZATION=header)
            self.assert_same_answer(legacy, conforming, 200)

    @ddt.data(*LOGIN_REFUSALS)
    def test_a_refusal_is_the_same_at_both(self, case):
        status, overrides, method, kwargs = LOGIN_REFUSALS[case]
        with override_settings(**overrides):
            legacy = getattr(Client(), method)(V2_LOGIN_SESSION, **kwargs)
            conforming = getattr(Client(), method)(LOGIN_SESSIONS, **kwargs)
        self.assert_same_answer(legacy, conforming, status)
        assert "_auth_user_id" not in self.client.session

    def test_a_provider_sign_in_under_way_completes_without_a_name_or_password(self):
        self.user.backend = "django.contrib.auth.backends.ModelBackend"
        with provider_sign_in_under_way(return_value=self.user), known_provider():
            legacy, conforming = self.both({})
        self.assert_same_answer(legacy, conforming, 200)
        assert conforming.json() == {"success": True, "redirect_url": "/auth/complete/oa2-provider/"}

    def test_a_provider_account_linked_to_no_account_here_is_refused(self):
        with provider_sign_in_under_way(side_effect=User.DoesNotExist), known_provider():
            legacy, conforming = self.both({})
        self.assert_same_answer(legacy, conforming, 403)
        assert conforming.json()["error_code"] == "third-party-auth-with-no-linked-account"

    @override_settings(ENABLE_AUTHN_LOGIN_BLOCK_HIBP_POLICY=True, ENABLE_AUTHN_LOGIN_NUDGE_HIBP_POLICY=True)
    def test_an_exposed_password_is_answered_alike(self):
        cases = ((10**9, "require-password-change", False), (0, "nudge-password-change", True))
        for times, error_code, signed_in in cases:
            clients = [Client(), Client()]
            with exposed_password(times):
                legacy = clients[0].post(V2_LOGIN_SESSION, credentials())
                conforming = clients[1].post(LOGIN_SESSIONS, credentials())
            self.assert_same_answer(legacy, conforming, 400)
            assert conforming.json()["error_code"] == error_code
            assert ("_auth_user_id" in clients[1].session) is signed_in
            assert "edxloggedin" not in conforming.cookies

    def test_signing_in_takes_as_many_queries_at_either(self):
        # Signing in records the time on the account, so each address is given an account that never has.
        for name in ("warm_old", "warm_new", "count_old", "count_new"):
            UserFactory(username=name, password=PASSWORD)
        assert Client().post(V2_LOGIN_SESSION, credentials("warm_old")).status_code == 200
        assert Client().post(LOGIN_SESSIONS, credentials("warm_new")).status_code == 200
        with CaptureQueriesContext(connection) as queries:
            assert Client().post(V2_LOGIN_SESSION, credentials("count_old")).status_code == 200
        with self.assertNumQueries(len(queries.captured_queries)):
            assert Client().post(LOGIN_SESSIONS, credentials("count_new")).status_code == 200


@skip_unless_lms
@ddt.ddt
@override_settings(CACHES={
    **settings.CACHES,
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "user_v2_login_sessions"},
})
class LoginSessionLimitTests(APITestCase):
    """The sign-ins counted against a client, or against a name, are counted at every address signing in."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        # The limit is counted in fixed windows: hold the clock so that one cannot end part way through a test.
        frozen = freeze_time()
        frozen.start()
        self.addCleanup(frozen.stop)
        UserFactory(username="counted", email="counted@example.com", password=PASSWORD)

    def sign_in(self, address, field, password=PASSWORD, **extra):
        named = "counted@example.com" if field == "email" else "counted"
        return Client().post(address, {field: named, "password": password}, **extra)

    def assert_limited(self, address, field, **extra):
        """The right password is refused, so only the count can be the reason."""
        response = self.sign_in(address, field, **extra)
        assert response.status_code == 400, address
        assert response.json()["value"] == TOO_MANY_LOGINS, address

    def spend_for_the_client(self, address):
        """Send as many sign-ins naming nobody as one client may send."""
        allowed = int(settings.LOGISTRATION_RATELIMIT_RATE.split("/")[0])
        assert {Client().post(address, {}).status_code for _ in range(allowed)} == {400}

    def spend_for_the_name(self, address, field, password, status):
        """Send as many sign-ins naming the account as may be sent, each from a client of its own."""
        allowed = int(settings.LOGISTRATION_PER_EMAIL_RATELIMIT_RATE.split("/")[0])
        sent = [self.sign_in(address, field, password, REMOTE_ADDR=f"10.0.1.{n}") for n in range(allowed)]
        assert [response.status_code for response in sent] == [status] * allowed

    @ddt.data(*[address for address, _field in OLDER_SIGN_INS])
    def test_requests_sent_to_an_older_address_count_here(self, address):
        self.spend_for_the_client(address)
        self.assert_limited(LOGIN_SESSIONS, "email_or_username")
        assert self.sign_in(LOGIN_SESSIONS, "email_or_username", REMOTE_ADDR="10.0.0.9").status_code == 200

    def test_requests_sent_here_count_at_every_older_address(self):
        self.spend_for_the_client(LOGIN_SESSIONS)
        for address, field in OLDER_SIGN_INS:
            self.assert_limited(address, field)

    @ddt.data((V2_LOGIN_SESSION, LOGIN_SESSIONS), (LOGIN_SESSIONS, V2_LOGIN_SESSION))
    @ddt.unpack
    def test_sign_ins_under_one_name_count_at_both_from_any_client(self, spent_at, refused_at):
        self.spend_for_the_name(spent_at, "email_or_username", "wrong", 400)
        self.assert_limited(refused_at, "email_or_username", REMOTE_ADDR="10.0.2.1")

    def test_sign_ins_that_succeed_are_counted_too(self):
        self.spend_for_the_name(LOGIN_SESSIONS, "email_or_username", PASSWORD, 200)
        self.assert_limited(LOGIN_SESSIONS, "email_or_username", REMOTE_ADDR="10.0.2.1")


@skip_unless_lms
class LoginSessionDocumentTests(APITestCase):
    """What the published documents say about the sign-in address and the ones it replaces."""

    def document(self, url):
        response = self.client.get(url)
        assert response.status_code == 200
        return yaml.safe_load(response.content)

    def test_the_lms_document_publishes_both_operations(self):
        document = self.document("/lms-api/schema/")
        operations = document["paths"][LOGIN_SESSIONS]
        assert {
            method: (
                operation["operationId"], operation["tags"], operation["security"], sorted(operation["responses"]),
            )
            for method, operation in operations.items()
        } == {
            "get": ("v2_login_sessions_retrieve", ["user"], [{}], ["200", "406"]),
            "post": ("v2_login_sessions_create", ["user"], [{"csrf": []}], ["200", "400", "403", "406", "415"]),
        }
        assert not any("deprecated" in operation or "parameters" in operation for operation in operations.values())
        content = operations["post"]["requestBody"]["content"]
        assert set(content) == {FORM, MULTIPART}
        assert set(content[FORM]["schema"]["properties"]) == {"email_or_username", "password"}
        assert content[FORM]["schema"]["required"] == ["email_or_username", "password"]
        assert SUPERSEDED_LOGIN_SESSION not in document["paths"]

    def test_every_published_status_is_one_a_request_here_is_answered_with(self):
        """The refusals above and the success. The CSRF refusal and the unlinked account answer 403 as well."""
        operations = self.document("/lms-api/schema/")["paths"][LOGIN_SESSIONS]
        for method, operation in operations.items():
            refused = {status for status, _settings, sent_by, _kwargs in LOGIN_REFUSALS.values() if sent_by == method}
            assert set(operation["responses"]) == {str(status) for status in (refused - {405}) | {200}}

    def test_the_published_shapes_hold_the_bodies_sent(self):
        document = self.document("/lms-api/schema/")
        make_accounts()

        def held(response, method="post"):
            shape = published(document, LOGIN_SESSIONS, method, response.status_code)
            jsonschema.validate(response.json(), as_json_schema(shape))

        held(Client().get(LOGIN_SESSIONS), "get")
        held(Client().post(LOGIN_SESSIONS, credentials()))
        # The HTML refusal and a method not served have no published body.
        for case in LOGIN_REFUSALS.keys() - {"another provider required", "a method not served"}:
            _status, overrides, method, kwargs = LOGIN_REFUSALS[case]
            with override_settings(**overrides):
                held(getattr(Client(), method)(LOGIN_SESSIONS, **kwargs), method)
        with provider_sign_in_under_way(side_effect=User.DoesNotExist), known_provider():
            held(Client().post(LOGIN_SESSIONS, {}))
        with override_settings(ENABLE_AUTHN_LOGIN_NUDGE_HIBP_POLICY=True), exposed_password(0):
            held(Client().post(LOGIN_SESSIONS, credentials()))

    def test_only_the_superseded_operations_are_marked(self):
        paths = self.document("/api-docs/schema/")["paths"]
        superseded = paths[SUPERSEDED_LOGIN_SESSION]
        assert {method: operation.get("deprecated") for method, operation in superseded.items()} == {
            "get": True, "post": True,
        }
        # The new address describes its body without changing what the older ones publish.
        assert superseded["post"]["requestBody"]["content"][JSON]["schema"] == {
            "$ref": "#/components/schemas/LoginUserRequest",
        }
        for address in (LOGIN_SESSIONS, UNMARKED_LOGIN_SESSION):
            assert set(paths[address]) == {"get", "post"}
            assert not any("deprecated" in operation for operation in paths[address].values()), address


class CredentialDescriptionMixin:
    """Every credential an operation of a document names is one the document describes."""

    def assert_credentials_described(self, url):
        """Return the credentials the document at ``url`` names, having found each one described."""
        response = self.client.get(url)
        assert response.status_code == 200
        document = yaml.safe_load(response.content)
        described = document.get("components", {}).get("securitySchemes", {})
        named = {
            name
            for item in document["paths"].values()
            for operation in item.values()
            if isinstance(operation, dict)
            for requirement in operation.get("security", [])
            for name in requirement
        }
        assert named <= set(described), (url, named - set(described))
        assert {key: described["csrf"][key] for key in ("type", "in", "name")} == {
            "type": "apiKey", "in": "header", "name": "X-CSRFToken",
        }
        return named


@skip_unless_lms
class CredentialDescriptionTests(CredentialDescriptionMixin, APITestCase):
    """The documents the LMS publishes."""

    def test_the_documents_describe_the_csrf_token_the_sign_in_names(self):
        for url in ("/lms-api/schema/", "/api-docs/schema/"):
            assert "csrf" in self.assert_credentials_described(url), url


@skip_unless_cms
class StudioCredentialDescriptionTests(CredentialDescriptionMixin, APITestCase):
    """The documents Studio publishes."""

    def test_the_service_wide_document_describes_the_csrf_token_the_sign_in_names(self):
        assert "csrf" in self.assert_credentials_described("/api-docs/schema/")

    def test_the_authoring_document_describes_every_credential_it_names(self):
        """The schemes are a setting of both documents, so this one carries the token without naming it."""
        assert "csrf" not in self.assert_credentials_described("/authoring-api/schema/")


@skip_unless_cms
class StudioLoginSessionDocumentTests(APITestCase):
    """Studio serves the older sign-in addresses and not this one."""

    def test_the_superseded_operations_are_marked(self):
        response = self.client.get("/api-docs/schema/")
        assert response.status_code == 200
        paths = yaml.safe_load(response.content)["paths"]
        superseded = paths[SUPERSEDED_LOGIN_SESSION]
        assert {method: operation.get("deprecated") for method, operation in superseded.items()} == {
            "get": True, "post": True,
        }
        assert not any("deprecated" in operation for operation in paths[UNMARKED_LOGIN_SESSION].values())
        assert LOGIN_SESSIONS not in paths


PASSWORD_RESETS = "/api/user/v2/password_resets/"
V1_PASSWORD_RESET = "/api/user/v1/account/password_reset/"
#: The same view at its other mount, which is not marked superseded.
UNMARKED_PASSWORD_RESET = "/user_api/v1/account/password_reset/"
#: Where the form says to submit it.
PASSWORD_CHANGE_REQUEST = "/account/password"


@skip_unless_lms
class PasswordResetFormRouteTests(APITestCase):
    """Where the password reset form is mounted."""

    def test_the_address_is_answered_by_a_view_extending_the_older_one(self):
        assert reverse("user_v2:password_reset_list") == PASSWORD_RESETS
        view = resolve(PASSWORD_RESETS).func.view_class
        assert view is authn_views.PasswordResetView
        assert view.__bases__ == (password_reset.PasswordResetView,)
        assert view.__name__ == "PasswordResetView"

    def test_the_older_names_stay_where_they_were(self):
        older = {
            "user_api_password_reset": V1_PASSWORD_RESET,
            "user_api_password_reset_legacy": UNMARKED_PASSWORD_RESET,
        }
        for name, address in older.items():
            assert reverse(name) == address
            assert resolve(address).func.view_class is password_reset.PasswordResetView

    def test_the_address_without_its_slash_is_redirected(self):
        response = Client().get(PASSWORD_RESETS.rstrip("/"))
        assert response.status_code == 301
        assert response["Location"] == PASSWORD_RESETS


@skip_unless_lms
@ddt.ddt
class PasswordResetFormParityTests(SameAnswerMixin, APITestCase):
    """The form is the one the older address describes."""

    def setUp(self):
        super().setUp()
        self.user = UserFactory(username="resetting", email="resetting@example.com", password=PASSWORD)

    def signed_in(self):
        client = Client()
        assert client.login(username="resetting", password=PASSWORD)
        return client

    def test_the_form_is_the_same_bytes_and_names_where_to_submit_it(self):
        legacy, conforming = Client().get(V1_PASSWORD_RESET), Client().get(PASSWORD_RESETS)
        self.assert_same_answer(legacy, conforming, 200)
        assert conforming["Content-Type"] == "application/json"
        assert set(conforming.cookies) == {"csrftoken"}
        form = conforming.json()
        assert (form["method"], form["submit_url"]) == ("post", PASSWORD_CHANGE_REQUEST)
        assert [field["name"] for field in form["fields"]] == ["email"]

    def test_the_token_the_form_sets_lets_the_caller_submit_it(self):
        client = Client(enforce_csrf_checks=True)
        submit_url = client.get(PASSWORD_RESETS).json()["submit_url"]
        sent = {"email": self.user.email}
        assert client.post(submit_url, sent).status_code == 403
        assert not mail.outbox
        response = client.post(submit_url, sent, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value)
        assert response.status_code == 200, response.content
        assert [message.to for message in mail.outbox] == [[self.user.email]]

    def test_no_credentials_are_read(self):
        """A session, a restricted application's token and a broken one all change nothing."""
        expected = Client().get(PASSWORD_RESETS).content
        restricted = create_jwt_for_user(self.user, additional_claims={"is_restricted": True})
        for client, extra in (
            (self.signed_in(), {}),
            (Client(), {"HTTP_AUTHORIZATION": f"JWT {restricted}"}),
            (Client(), {"HTTP_AUTHORIZATION": "JWT not-a-jwt"}),
        ):
            for address in (V1_PASSWORD_RESET, PASSWORD_RESETS):
                response = client.get(address, **extra)
                assert response.status_code == 200, address
                assert response.content == expected

    def test_head_is_answered_alike(self):
        self.assert_same_answer(Client().head(V1_PASSWORD_RESET), Client().head(PASSWORD_RESETS), 200)

    def test_options_differ_only_in_the_description(self):
        legacy, conforming = Client().options(V1_PASSWORD_RESET), Client().options(PASSWORD_RESETS)
        assert (legacy.status_code, conforming.status_code) == (200, 200)
        old, new = legacy.json(), conforming.json()
        assert old.pop("description") != new.pop("description")
        assert new == old

    @ddt.data("post", "put", "patch", "delete")
    def test_a_method_not_served_is_refused_alike(self, method):
        legacy = getattr(Client(), method)(V1_PASSWORD_RESET)
        conforming = getattr(Client(), method)(PASSWORD_RESETS)
        self.assert_same_answer(legacy, conforming, 405)
        assert conforming["Allow"] == legacy["Allow"]

    def test_a_form_asked_for_as_html_is_refused_alike(self):
        legacy = Client().get(V1_PASSWORD_RESET, HTTP_ACCEPT="text/html")
        conforming = Client().get(PASSWORD_RESETS, HTTP_ACCEPT="text/html")
        self.assert_same_answer(legacy, conforming, 406)

    @ddt.data(False, True)
    def test_reading_the_form_writes_and_queries_as_the_older_address_does(self, signed_in):
        write = re.compile(r'^\s*(?:INSERT INTO|UPDATE|DELETE FROM)\s+["`]?(\w+)')
        client = self.signed_in if signed_in else Client
        for address in (V1_PASSWORD_RESET, PASSWORD_RESETS):
            client().get(address)
        taken = []
        for address in (V1_PASSWORD_RESET, PASSWORD_RESETS):
            reader = client()
            with CaptureQueriesContext(connection) as queries:
                assert reader.get(address).status_code == 200
            matches = (write.match(query["sql"]) for query in queries.captured_queries)
            assert not {match.group(1) for match in matches if match}, address
            taken.append(len(queries.captured_queries))
        assert taken[0] == taken[1]


@skip_unless_lms
class PasswordResetFormDocumentTests(APITestCase):
    """What the published documents say about the form's address and the one it replaces."""

    def document(self, url):
        response = self.client.get(url)
        assert response.status_code == 200
        return yaml.safe_load(response.content)

    def test_the_lms_document_publishes_the_form(self):
        document = self.document("/lms-api/schema/")
        operations = document["paths"][PASSWORD_RESETS]
        assert {
            method: (
                operation["operationId"], operation["tags"], operation["security"], sorted(operation["responses"]),
            )
            for method, operation in operations.items()
        } == {
            "get": ("v2_password_resets_retrieve", ["user"], [{}], ["200", "406"]),
        }
        assert not {"deprecated", "parameters", "requestBody"} & set(operations["get"])
        assert V1_PASSWORD_RESET not in document["paths"]

    def test_the_published_shapes_hold_the_bodies_sent(self):
        document = self.document("/lms-api/schema/")
        for status, extra in ((200, {}), (406, {"HTTP_ACCEPT": "text/html"})):
            response = Client().get(PASSWORD_RESETS, **extra)
            assert response.status_code == status
            shape = published(document, PASSWORD_RESETS, "get", status)
            jsonschema.validate(response.json(), as_json_schema(shape))

    def test_only_the_superseded_form_is_marked(self):
        paths = self.document("/api-docs/schema/")["paths"]
        operations = paths[V1_PASSWORD_RESET]
        assert {method: operation.get("deprecated") for method, operation in operations.items()} == {"get": True}
        for address in (PASSWORD_RESETS, UNMARKED_PASSWORD_RESET):
            assert set(paths[address]) == {"get"}, address
            assert "deprecated" not in paths[address]["get"], address


@skip_unless_cms
class StudioPasswordResetFormDocumentTests(APITestCase):
    """Studio serves the older form addresses and not this one."""

    def test_the_superseded_form_is_marked(self):
        response = self.client.get("/api-docs/schema/")
        assert response.status_code == 200
        paths = yaml.safe_load(response.content)["paths"]
        operations = paths[V1_PASSWORD_RESET]
        assert {method: operation.get("deprecated") for method, operation in operations.items()} == {"get": True}
        assert "deprecated" not in paths[UNMARKED_PASSWORD_RESET]["get"]
        assert PASSWORD_RESETS not in paths


TOKEN_VALIDATIONS = "/api/user/v2/password_reset_token_validations/"
V1_TOKEN_VALIDATION = "/api/user/v1/account/password_reset/token/validate/"
#: The same view at its other mount, which is not marked superseded.
UNMARKED_TOKEN_VALIDATION = "/user_api/v1/account/password_reset/token/validate/"
#: How the callers of the token check are identified.
TOKEN_CALLERS = ("anonymous", "session", "jwt")
#: Each token sent, with whether it is valid to a caller not signed in and to one signed in as ``resetting``.
TOKEN_CASES = {
    "its own": (True, True),
    "another account's": (True, False),
    "expired": (False, False),
    "spent": (False, False),
    "tampered with": (False, False),
    "of an account asking to retire": (False, False),
    "of no account": (False, False),
    "without a signature": (False, False),
    "empty": (False, False),
    "absent": (False, False),
}
#: Each way the framework refuses a check: its status, the method and what is sent.
TOKEN_REFUSALS = {
    "a body that cannot be parsed": (400, "post", {"data": "{x", "content_type": JSON}),
    "a token that cannot be read": (401, "post", {"HTTP_AUTHORIZATION": "JWT not-a-jwt"}),
    "a method not read": (405, "get", {}),
    "a method not served": (405, "put", {}),
    "an answer asked for as HTML": (406, "post", {"data": {}, "HTTP_ACCEPT": "text/html"}),
    "a media type not read": (415, "post", {"data": "x", "content_type": "text/plain"}),
}
THROTTLE_CACHE = {
    **settings.CACHES,
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "user_v2_token_validations"},
}


def reset_token(user):
    """Return the token a password reset email carries for ``user``, as ``user`` is stored now."""
    user.refresh_from_db()
    return f"{int_to_base36(user.id)}-{default_token_generator.make_token(user)}"


def token_holder(username, **fields):
    """Make an account a password reset token can be made for."""
    return UserFactory(username=username, email=f"{username}@example.com", password=PASSWORD, **fields)


def session_client(user, **kwargs):
    """Return a client holding a session for ``user``."""
    client = Client(**kwargs)
    assert client.login(username=user.username, password=PASSWORD)
    return client


def jwt_header(user, **claims):
    """Return the header a caller presents a token of ``user`` in."""
    return {"HTTP_AUTHORIZATION": f"JWT {create_jwt_for_user(user, additional_claims=claims or None)}"}


@skip_unless_lms
class TokenValidationRouteTests(APITestCase):
    """Where the token check is mounted."""

    def test_the_address_is_answered_by_a_view_extending_the_older_one(self):
        assert reverse("user_v2:password_reset_token_validation_list") == TOKEN_VALIDATIONS
        view = resolve(TOKEN_VALIDATIONS).func.view_class
        assert view is authn_views.PasswordResetTokenValidation
        assert view.__bases__ == (password_reset.PasswordResetTokenValidation,)
        assert view.__name__ == "PasswordResetTokenValidation"

    def test_the_older_names_stay_where_they_were(self):
        older = {
            "user_api_password_reset_token_validate": V1_TOKEN_VALIDATION,
            "user_api_password_reset_token_validate_legacy": UNMARKED_TOKEN_VALIDATION,
        }
        for name, address in older.items():
            assert reverse(name) == address
            assert resolve(address).func.view_class is password_reset.PasswordResetTokenValidation

    def test_the_address_without_its_slash_is_redirected(self):
        response = Client().post(TOKEN_VALIDATIONS.rstrip("/"), {})
        assert response.status_code == 301
        assert response["Location"] == TOKEN_VALIDATIONS


@skip_unless_lms
@ddt.ddt
@override_settings(CACHES=THROTTLE_CACHE)
class TokenValidationParityTests(SameAnswerMixin, APITestCase):
    """A token is judged here as it is at the older address."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = token_holder("resetting")
        self.other = token_holder("somebody_else")

    def callers(self, caller):
        """Return, for each address, a client and the headers identifying it as ``caller``."""
        if caller == "session":
            return [(session_client(self.user), {}), (session_client(self.user), {})]
        headers = jwt_header(self.user) if caller == "jwt" else {}
        return [(Client(), headers), (Client(), headers)]

    def both(self, callers, **sent):
        """Send one check to the older address and to this one."""
        addresses = (V1_TOKEN_VALIDATION, TOKEN_VALIDATIONS)
        return [
            client.post(address, **headers, **sent)
            for address, (client, headers) in zip(addresses, callers, strict=True)
        ]

    def token(self, case):
        """Return the body naming the token of ``case``."""
        if case == "absent":
            return {}
        if case == "another account's":
            return {"token": reset_token(self.other)}
        if case == "of no account":
            return {"token": f"{int_to_base36(self.other.id + 1000)}-abc-def"}
        if case == "without a signature":
            return {"token": int_to_base36(self.user.id)}
        if case == "empty":
            return {"token": ""}
        if case == "expired":
            made = datetime.now() - timedelta(seconds=settings.PASSWORD_RESET_TIMEOUT + 60)
            with mock.patch.object(default_token_generator, "_now", return_value=made):
                return {"token": reset_token(self.user)}
        token = reset_token(self.user)
        if case == "spent":
            User.objects.filter(pk=self.user.pk).update(last_login=now() + timedelta(days=1))
        if case == "tampered with":
            token = token[:-1] + ("0" if token[-1] != "0" else "1")
        if case == "of an account asking to retire":
            UserRetirementRequest.objects.create(user=self.user)
        return {"token": token}

    @ddt.data(*itertools.product(TOKEN_CASES, TOKEN_CALLERS))
    @ddt.unpack
    def test_a_token_is_judged_alike(self, case, caller):
        callers = self.callers(caller)  # signing in changes what a token is made from, so it comes first
        legacy, conforming = self.both(callers, data=self.token(case))
        self.assert_same_answer(legacy, conforming, 200)
        assert conforming.json() == {"is_valid": TOKEN_CASES[case][caller != "anonymous"]}

    @ddt.data(JSON, FORM, MULTIPART)
    def test_a_token_is_read_from_a_body_of_each_kind(self, content_type):
        sent = {"token": reset_token(self.user)}
        for address in (V1_TOKEN_VALIDATION, TOKEN_VALIDATIONS):
            response = check_values(address, sent, content_type)
            assert response.status_code == 200, address
            assert response.json() == {"is_valid": True}, address

    @ddt.data("anonymous", "jwt")
    def test_a_valid_token_activates_an_inactive_account_at_either(self, caller):
        for address, name in ((V1_TOKEN_VALIDATION, "inactive_old"), (TOKEN_VALIDATIONS, "inactive_new")):
            inactive = token_holder(name, is_active=False)
            headers = jwt_header(inactive) if caller == "jwt" else {}
            response = Client().post(address, {"token": reset_token(inactive)}, **headers)
            assert response.json() == {"is_valid": True}, address
            inactive.refresh_from_db()
            assert inactive.is_active, address

    def test_a_token_that_is_not_valid_to_the_caller_activates_nothing(self):
        inactive = token_holder("inactive", is_active=False)
        token = reset_token(inactive)
        for address in (V1_TOKEN_VALIDATION, TOKEN_VALIDATIONS):
            assert Client().post(address, {"token": f"{token}0"}).json() == {"is_valid": False}
            assert session_client(self.user).post(address, {"token": token}).json() == {"is_valid": False}
            inactive.refresh_from_db()
            assert not inactive.is_active, address

    def test_activating_takes_the_queries_and_writes_of_the_older_address(self):
        write = re.compile(r'^\s*(?:INSERT INTO|UPDATE|DELETE FROM)\s+["`]?(\w+)')
        tokens = {
            name: {"token": reset_token(token_holder(name, is_active=False))}
            for name in ("warm_old", "warm_new", "count_old", "count_new")
        }
        Client().post(V1_TOKEN_VALIDATION, tokens["warm_old"])
        Client().post(TOKEN_VALIDATIONS, tokens["warm_new"])
        taken = []
        for address, name in ((V1_TOKEN_VALIDATION, "count_old"), (TOKEN_VALIDATIONS, "count_new")):
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                assert Client().post(address, tokens[name]).json() == {"is_valid": True}
            matches = [write.match(query["sql"]) for query in queries.captured_queries]
            taken.append((len(queries.captured_queries), [match.group(1) for match in matches if match]))
        assert taken[0] == taken[1]
        assert taken[1][1] == ["auth_user"]

    def test_a_session_is_refused_without_its_csrf_token_and_answered_with_it(self):
        callers = [(session_client(self.user, enforce_csrf_checks=True), {}) for _ in range(2)]
        sent = {"token": reset_token(self.user)}
        legacy, conforming = self.both(callers, data=sent)
        self.assert_same_answer(legacy, conforming, 403)
        assert conforming.json() == {"detail": "CSRF Failed: CSRF cookie not set."}
        with_token = []
        for client, _ in callers:
            client.get(PASSWORD_RESETS)
            with_token.append((client, {"HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value}))
        legacy, conforming = self.both(with_token, data=sent)
        self.assert_same_answer(legacy, conforming, 200)
        assert conforming.json() == {"is_valid": True}

    def test_a_token_of_the_callers_own_needs_no_csrf_token(self):
        callers = [(Client(enforce_csrf_checks=True), jwt_header(self.user)) for _ in range(2)]
        legacy, conforming = self.both(callers, data={"token": reset_token(self.user)})
        self.assert_same_answer(legacy, conforming, 200)
        assert conforming.json() == {"is_valid": True}

    def test_a_session_whose_account_was_made_inactive_is_answered_as_no_session(self):
        callers = [(session_client(self.user, enforce_csrf_checks=True), {}) for _ in range(2)]
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        legacy, conforming = self.both(callers, data={"token": reset_token(self.other)})
        self.assert_same_answer(legacy, conforming, 200)
        assert conforming.json() == {"is_valid": True}

    @ddt.data((False, 200), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        for address, name in ((V1_TOKEN_VALIDATION, "restricted_old"), (TOKEN_VALIDATIONS, "restricted_new")):
            inactive = token_holder(name, is_active=False)
            headers = jwt_header(inactive, is_restricted=is_restricted)
            response = Client().post(address, {"token": reset_token(inactive)}, **headers)
            assert response.status_code == expected, address
            assert response.json() == (
                {"detail": "You do not have permission to perform this action."}
                if is_restricted else {"is_valid": True}
            ), address
            inactive.refresh_from_db()
            assert inactive.is_active is not is_restricted, address

    @ddt.data(*TOKEN_REFUSALS)
    def test_a_refusal_is_the_same_at_both(self, case):
        status, method, kwargs = TOKEN_REFUSALS[case]
        legacy = getattr(Client(), method)(V1_TOKEN_VALIDATION, **kwargs)
        conforming = getattr(Client(), method)(TOKEN_VALIDATIONS, **kwargs)
        self.assert_same_answer(legacy, conforming, status)
        assert conforming["Allow"] == legacy["Allow"] == "POST, OPTIONS"
        assert conforming.headers.get("WWW-Authenticate") == legacy.headers.get("WWW-Authenticate")

    def test_options_differ_only_in_the_description(self):
        legacy, conforming = Client().options(V1_TOKEN_VALIDATION), Client().options(TOKEN_VALIDATIONS)
        assert (legacy.status_code, conforming.status_code) == (200, 200)
        old, new = legacy.json(), conforming.json()
        assert old.pop("description") != new.pop("description")
        assert new == old


@skip_unless_lms
@ddt.ddt
@override_settings(CACHES=THROTTLE_CACHE)
class TokenValidationLimitTests(SameAnswerMixin, APITestCase):
    """The checks counted against a client are counted at every address checking a token."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        # The throttle holds its own reference to the clock, so that is the one to stop: the time left to wait,
        # which the refusal states, is then the same at every address.
        frozen = mock.patch.object(password_reset.ResetTokenValidationThrottle, "timer", return_value=1_000_000.0)
        frozen.start()
        self.addCleanup(frozen.stop)
        throttle = password_reset.ResetTokenValidationThrottle()
        self.allowed, self.window = throttle.num_requests, throttle.duration

    def spend(self, address):
        assert [Client().post(address, {}).status_code for _ in range(self.allowed)] == [200] * self.allowed

    @ddt.data(
        (V1_TOKEN_VALIDATION, TOKEN_VALIDATIONS),
        (UNMARKED_TOKEN_VALIDATION, TOKEN_VALIDATIONS),
        (TOKEN_VALIDATIONS, V1_TOKEN_VALIDATION),
        (TOKEN_VALIDATIONS, UNMARKED_TOKEN_VALIDATION),
    )
    @ddt.unpack
    def test_checks_sent_to_one_address_count_at_the_other(self, spent_at, refused_at):
        inactive = token_holder("inactive", is_active=False)
        self.spend(spent_at)
        response = Client().post(refused_at, {"token": reset_token(inactive)})
        assert response.status_code == 429
        assert response.json() == {"detail": f"Request was throttled. Expected available in {self.window} seconds."}
        assert response["Retry-After"] == str(self.window)
        inactive.refresh_from_db()
        assert not inactive.is_active
        assert Client().post(refused_at, {}, REMOTE_ADDR="10.0.0.9").status_code == 200

    def test_the_refusal_is_the_same_at_both(self):
        self.spend(TOKEN_VALIDATIONS)
        legacy, conforming = Client().post(V1_TOKEN_VALIDATION, {}), Client().post(TOKEN_VALIDATIONS, {})
        self.assert_same_answer(legacy, conforming, 429)
        assert conforming["Retry-After"] == legacy["Retry-After"]

    def test_a_signed_in_caller_is_not_counted_with_the_others(self):
        user = token_holder("signed_in")
        session = session_client(user)
        headers = jwt_header(user)
        self.spend(TOKEN_VALIDATIONS)
        for address in (V1_TOKEN_VALIDATION, TOKEN_VALIDATIONS):
            assert session.post(address, {}).status_code == 200, address
            assert Client().post(address, {}, **headers).status_code == 200, address
            assert Client().post(address, {}).status_code == 429, address


@skip_unless_lms
@override_settings(CACHES=THROTTLE_CACHE)
class TokenValidationDocumentTests(APITestCase):
    """What the published documents say about the token check's address and the one it replaces."""

    def document(self, url):
        response = self.client.get(url)
        assert response.status_code == 200
        return yaml.safe_load(response.content)

    def test_the_lms_document_publishes_the_check(self):
        document = self.document("/lms-api/schema/")
        operations = document["paths"][TOKEN_VALIDATIONS]
        assert {
            method: (
                operation["operationId"], operation["tags"], operation["security"], sorted(operation["responses"]),
            )
            for method, operation in operations.items()
        } == {
            "post": (
                "v2_password_reset_token_validations_create",
                ["user"],
                [{}],
                ["200", "400", "401", "403", "406", "415", "429"],
            ),
        }
        operation = operations["post"]
        assert not {"deprecated", "parameters"} & set(operation)
        content = operation["requestBody"]["content"]
        assert set(content) == {JSON, FORM, MULTIPART}
        assert {tuple(body["schema"]["properties"]) for body in content.values()} == {("token",)}
        assert V1_TOKEN_VALIDATION not in document["paths"]

    def test_the_published_shapes_hold_the_bodies_sent(self):
        document = self.document("/lms-api/schema/")
        user = token_holder("shaped")
        session = session_client(user, enforce_csrf_checks=True)
        sent = [
            (200, Client(), {"data": {"token": reset_token(user)}}),
            (403, session, {"data": {}}),
            (403, Client(), {"data": {}, **jwt_header(user, is_restricted=True)}),
        ]
        sent += [(status, Client(), kwargs) for status, method, kwargs in TOKEN_REFUSALS.values() if method == "post"]
        for status, client, kwargs in sent:
            cache.clear()  # each is answered on its own, not as one more check from the same address
            response = client.post(TOKEN_VALIDATIONS, **kwargs)
            assert response.status_code == status, response.content
            jsonschema.validate(response.json(), published(document, TOKEN_VALIDATIONS, "post", status))
        with mock.patch.object(password_reset.ResetTokenValidationThrottle, "allow_request", return_value=False), \
                mock.patch.object(password_reset.ResetTokenValidationThrottle, "wait", return_value=60):
            response = Client().post(TOKEN_VALIDATIONS, {})
        assert response.status_code == 429
        jsonschema.validate(response.json(), published(document, TOKEN_VALIDATIONS, "post", 429))

    def test_only_the_superseded_check_is_marked(self):
        paths = self.document("/api-docs/schema/")["paths"]
        operations = paths[V1_TOKEN_VALIDATION]
        assert {method: operation.get("deprecated") for method, operation in operations.items()} == {"post": True}
        for address in (TOKEN_VALIDATIONS, UNMARKED_TOKEN_VALIDATION):
            assert set(paths[address]) == {"post"}, address
            assert "deprecated" not in paths[address]["post"], address


@skip_unless_cms
class StudioTokenValidationDocumentTests(APITestCase):
    """Studio serves the older token check addresses and not this one."""

    def test_the_superseded_check_is_marked(self):
        response = self.client.get("/api-docs/schema/")
        assert response.status_code == 200
        paths = yaml.safe_load(response.content)["paths"]
        operations = paths[V1_TOKEN_VALIDATION]
        assert {method: operation.get("deprecated") for method, operation in operations.items()} == {"post": True}
        assert "deprecated" not in paths[UNMARKED_TOKEN_VALIDATION]["post"]
        assert TOKEN_VALIDATIONS not in paths
