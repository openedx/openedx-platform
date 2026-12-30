"""Tests for the registration addresses of version 2 of the User API."""

import itertools
import json
import re
from contextlib import nullcontext
from unittest import mock
from urllib.parse import urlencode

import ddt
import jsonschema
import yaml
from django.conf import settings
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client, override_settings
from django.test.client import BOUNDARY, encode_multipart
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from freezegun import freeze_time
from openedx_filters import PipelineStep
from openedx_filters.learning.filters import StudentRegistrationRequested
from rest_framework.test import APITestCase

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.user_authn.views import register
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
