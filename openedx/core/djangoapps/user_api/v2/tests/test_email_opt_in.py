"""Tests for the v2 email opt-in."""

from datetime import UTC, datetime
from unittest import mock
from urllib.parse import urlencode

import ddt
from django.test import override_settings
from rest_framework.test import APITestCase

from common.djangoapps.student.models import UserProfile
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.user_api.models import UserOrgTag
from openedx.core.djangolib.testing.utils import skip_unless_lms

PASSWORD = "password"
COURSE_KEY = "course-v1:edX+DemoX+Demo"


@skip_unless_lms
@ddt.ddt
class EmailOptInTests(APITestCase):
    """Behaviour of POST /api/user/v2/email_opt_ins/."""

    url = "/api/user/v2/email_opt_ins/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = UserFactory(username="opt_in", password=PASSWORD)

    def setUp(self):
        super().setUp()
        assert self.client.login(username=self.user.username, password=PASSWORD)

    def choose(self, email_opt_in, course_key=COURSE_KEY, **headers):
        """Send one choice as JSON."""
        body = {"course_key": course_key, "email_opt_in": email_opt_in}
        return self.client.post(self.url, body, format="json", **headers)

    def recorded(self):
        """Return every choice recorded for the user, as organization to value."""
        return dict(UserOrgTag.objects.filter(user=self.user, key="email-optin").values_list("org", "value"))

    def test_requires_a_signed_in_caller(self):
        self.client.logout()
        assert self.choose(True).status_code == 401
        assert not self.recorded()

    @ddt.data(True, False)
    def test_records_the_choice_for_the_organization(self, choice):
        response = self.choose(choice)
        assert response.status_code == 204
        assert response.content == b""
        assert self.recorded() == {"edX": str(choice)}

    def test_a_later_choice_replaces_the_earlier_one(self):
        self.choose(True)
        self.choose(False, course_key="course-v1:edX+Other+Run")
        assert self.recorded() == {"edX": "False"}

    def test_reads_an_old_style_course_key(self):
        assert self.choose(True, course_key="MITx/6.002x/2012_Spring").status_code == 204
        assert self.recorded() == {"MITx": "True"}

    @ddt.data(
        "not a key",
        "",
        None,
        5,
        ["course-v1:edX+DemoX+Demo"],
        "library-v1:edX+lib",
        "course-v1:version@519665f6223ebd6980884f2b",
        "block-v1:edX+DemoX+Demo+type@html+block@a",
        "course-v1:" + "a" * 260 + "+DemoX+Demo",
    )
    def test_a_key_naming_no_course_is_refused(self, course_key):
        response = self.choose(True, course_key=course_key)
        assert response.status_code == 400
        assert set(response.json()["errors"]) == {"course_key"}
        assert not self.recorded()

    @ddt.data(None, "maybe", "", 2, [], {})
    def test_a_choice_that_is_not_a_boolean_is_refused(self, choice):
        response = self.choose(choice)
        assert response.status_code == 400
        assert set(response.json()["errors"]) == {"email_opt_in"}
        assert not self.recorded()

    def test_a_missing_choice_is_refused_rather_than_read_as_opting_out(self):
        response = self.client.post(self.url, {"course_key": COURSE_KEY}, format="json")
        assert response.status_code == 400
        assert set(response.json()["errors"]) == {"email_opt_in"}
        assert not self.recorded()

    def test_a_form_is_refused(self):
        """The status depends on whether middleware has already read the form."""
        body = {"course_key": COURSE_KEY, "email_opt_in": "true"}
        for sent in (
            self.client.post(self.url, body, format="multipart"),
            self.client.post(self.url, urlencode(body), content_type="application/x-www-form-urlencoded"),
        ):
            assert sent.status_code in (400, 415)
        assert not self.recorded()

    @override_settings(EMAIL_OPTIN_MINIMUM_AGE=13)
    def test_a_caller_needing_parental_consent_is_opted_out(self):
        UserProfile.objects.filter(user=self.user).update(year_of_birth=datetime.now(UTC).year - 10)
        assert self.choose(True).status_code == 204
        assert self.recorded() == {"edX": "False"}

    def test_an_account_without_a_profile_is_refused_and_nothing_is_recorded(self):
        UserProfile.objects.filter(user=self.user).delete()
        assert self.choose(True).status_code == 404
        assert not self.recorded()

    def test_an_unconfirmed_account_may_choose(self):
        self.user.is_active = False
        self.user.save()
        assert self.choose(True).status_code == 204

    def test_a_session_needs_its_csrf_token(self):
        client = self.client_class(enforce_csrf_checks=True)
        client.login(username=self.user.username, password=PASSWORD)
        body = {"course_key": COURSE_KEY, "email_opt_in": True}
        assert client.post(self.url, body, format="json").status_code == 403

    @ddt.data((False, 204), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        self.client.logout()
        token = create_jwt_for_user(self.user, additional_claims={"is_restricted": is_restricted})
        assert self.choose(True, HTTP_AUTHORIZATION=f"JWT {token}").status_code == expected
        assert bool(self.recorded()) is (expected == 204)

    @override_settings(LMS_SEGMENT_KEY="key")
    def test_the_choice_is_tracked(self):
        with mock.patch("openedx.core.djangoapps.user_api.preferences.api.segment.track") as track:
            self.choose(True)
        track.assert_called_once_with(
            self.user.id, "edx.bi.user.org_email.opted_in", {"category": "communication", "label": "edX"},
        )
