"""Tests for the v2 account preferences."""

import json
from unittest import mock

import ddt
from rest_framework.test import APITestCase

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.user_api.models import UserPreference
from openedx.core.djangolib.testing.utils import skip_unless_lms

PASSWORD = "password"


class PreferencesTestBase(APITestCase):
    """An owner with stored preferences, another user, and staff."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.owner, cls.other = (UserFactory(username=f"prefs.{letter}", password=PASSWORD) for letter in "ab")
        cls.staff = UserFactory(username="prefs_staff", password=PASSWORD, is_staff=True)
        cls.stored = {"account_privacy": "private", "visibility.bio": "all_users"}
        for key, value in cls.stored.items():
            UserPreference.objects.create(user=cls.owner, key=key, value=value)

    def setUp(self):
        super().setUp()
        self.login(self.owner)

    def login(self, user):
        """Continue as ``user``."""
        assert self.client.login(username=user.username, password=PASSWORD)

    def url(self, username="me"):
        """Return the address of this account's preferences."""
        return f"/api/user/v2/accounts/{username}/preferences/"


@skip_unless_lms
@ddt.ddt
class AccountPreferencesReadTests(PreferencesTestBase):
    """Behaviour of GET /api/user/v2/accounts/{username}/preferences/."""

    def test_requires_a_signed_in_caller(self):
        self.client.logout()
        for name in ("me", self.owner.username):
            assert self.client.get(self.url(name)).status_code == 401

    @ddt.data("me", "prefs.a")
    def test_returns_every_preference_the_caller_stores(self, name):
        response = self.client.get(self.url(name))
        assert response.status_code == 200
        assert response.json() == self.stored

    def test_an_account_storing_nothing_has_an_empty_object(self):
        self.login(self.other)
        assert self.client.get(self.url()).json() == {}

    def test_staff_read_anyones(self):
        self.login(self.staff)
        assert self.client.get(self.url(self.owner.username)).json() == self.stored

    def test_other_users_are_refused_whether_or_not_the_account_exists(self):
        self.login(self.other)
        for name in (self.owner.username, "ghost"):
            response = self.client.get(self.url(name))
            assert response.status_code == 403
            assert response.json()["status"] == 403

    def test_the_username_is_read_from_the_address_alone(self):
        self.login(self.other)
        response = self.client.get(self.url(self.owner.username), {"username": self.other.username})
        assert response.status_code == 403

    def test_staff_naming_nobody_are_told_so(self):
        self.login(self.staff)
        response = self.client.get(self.url("ghost"))
        assert response.status_code == 404
        assert response.json()["detail"] == "No account holds this username."

    def test_an_unconfirmed_account_reads_its_own_only(self):
        """A session is admitted before the email is confirmed, but staff rights are not."""
        self.login(self.staff)
        self.staff.is_active = False
        self.staff.save()
        assert self.client.get(self.url()).status_code == 200
        assert self.client.get(self.url(self.owner.username)).status_code == 403

    @ddt.data((False, 200), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        self.client.logout()
        token = create_jwt_for_user(self.owner, additional_claims={"is_restricted": is_restricted})
        assert self.client.get(self.url(), HTTP_AUTHORIZATION=f"JWT {token}").status_code == expected

    def test_a_read_changes_nothing(self):
        before = list(UserPreference.objects.order_by("id").values())
        self.client.get(self.url())
        assert list(UserPreference.objects.order_by("id").values()) == before


@skip_unless_lms
@ddt.ddt
class AccountPreferencesUpdateTests(PreferencesTestBase):
    """Behaviour of PATCH /api/user/v2/accounts/{username}/preferences/."""

    def patch(self, body, username="me", **headers):
        """Send ``body`` as a JSON merge patch."""
        return self.client.patch(
            self.url(username), data=json.dumps(body), content_type="application/merge-patch+json", **headers,
        )

    def stored_now(self, user=None):
        """Return what the database holds for this user, the owner by default."""
        return dict(UserPreference.objects.filter(user=user or self.owner).values_list("key", "value"))

    def assert_refused(self, response, name):
        """Assert a 400 reported under ``name`` that stored nothing."""
        assert response.status_code == 400
        assert set(response.json()["errors"]) == {name}
        assert self.stored_now() == self.stored

    @ddt.data("me", "prefs.a")
    def test_changes_adds_and_removes_in_one_request(self, name):
        response = self.patch({"account_privacy": "all_users", "pref-lang": "eo", "visibility.bio": None}, name)
        assert response.status_code == 204
        assert response.content == b""
        assert self.stored_now() == {"account_privacy": "all_users", "pref-lang": "eo"}

    def test_removing_a_name_that_is_not_stored_succeeds(self):
        assert self.patch({"never_stored": None}).status_code == 204
        assert self.stored_now() == self.stored

    def test_requires_a_signed_in_caller(self):
        self.client.logout()
        assert self.patch({"pref-lang": "eo"}).status_code == 401
        assert self.stored_now() == self.stored

    def test_requires_the_merge_patch_content_type(self):
        response = self.client.patch(self.url(), data={"pref-lang": "eo"}, format="json")
        assert response.status_code == 415

    @ddt.data("other", "staff")
    def test_nobody_else_may_change_them(self, caller):
        self.login(getattr(self, caller))
        for name in (self.owner.username, "ghost"):
            assert self.patch({"account_privacy": "all_users"}, name).status_code == 403
        assert self.stored_now() == self.stored
        assert not self.stored_now(getattr(self, caller))

    @ddt.data([], {}, None, "text", ["pref-lang"])
    def test_a_body_naming_no_preference_is_refused(self, body):
        self.assert_refused(self.patch(body), "non_field_errors")

    @ddt.data(True, ["eo"], {"code": "eo"}, "", "  ", "\x00", "\ud800")
    def test_a_value_that_cannot_be_stored_is_refused_under_its_name(self, value):
        self.assert_refused(self.patch({"account_privacy": "all_users", "pref-lang": value}), "pref-lang")

    @ddt.data("Mars/Olympus", " Asia/Tokyo")
    def test_a_time_zone_is_checked_as_it_was_sent(self, value):
        self.assert_refused(self.patch({"time_zone": value}), "time_zone")

    @ddt.data("k" * 256, "...")
    def test_a_name_that_cannot_be_stored_is_refused_under_itself(self, name):
        self.assert_refused(self.patch({name: "x"}), name)

    @ddt.data("x", True)
    def test_a_name_that_cannot_be_answered_with_is_refused(self, value):
        self.assert_refused(self.patch({"\ud800": value}), "non_field_errors")

    def test_two_names_that_are_stored_as_one_are_refused(self):
        response = self.patch({"pref-lang": "eo", " pref-lang": "fr"})
        assert response.status_code == 400
        assert self.stored_now() == self.stored

    def test_a_failed_save_undoes_the_changes_before_it(self):
        saves = UserPreference.save

        def fail_on_privacy(preference, *args, **kwargs):
            if preference.key == "account_privacy":
                raise RuntimeError("secret")
            saves(preference, *args, **kwargs)

        with mock.patch.object(UserPreference, "save", fail_on_privacy):
            response = self.patch({"pref-lang": "eo", "account_privacy": "all_users"})
        assert response.status_code == 400
        assert "secret" not in response.content.decode()
        assert self.stored_now() == self.stored

    @ddt.data((False, 204), (True, 403))
    @ddt.unpack
    def test_a_restricted_applications_token_is_refused(self, is_restricted, expected):
        self.client.logout()
        token = create_jwt_for_user(self.owner, additional_claims={"is_restricted": is_restricted})
        assert self.patch({"pref-lang": "eo"}, HTTP_AUTHORIZATION=f"JWT {token}").status_code == expected
