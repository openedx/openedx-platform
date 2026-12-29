"""Tests for the v2 account preferences."""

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
