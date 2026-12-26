"""Tests for the v2 accounts, user directory, stored preferences and time zones."""

import json
from datetime import UTC, datetime
from unittest import mock

import ddt
import yaml
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from opaque_keys.edx.keys import CourseKey
from rest_framework.test import APITestCase

from common.djangoapps.student.tests.factories import UserFactory
from lms.djangoapps.verify_student.models import ManualVerification
from openedx.core.djangoapps.django_comment_common.models import Role
from openedx.core.djangoapps.profile_images.tests.helpers import make_image_file
from openedx.core.djangoapps.user_api.models import UserPreference
from openedx.core.djangolib.testing.utils import skip_unless_lms
from openedx.core.lib.api.test_utils import TEST_API_KEY

PAGE_KEYS = {"next", "previous", "count", "num_pages", "current_page", "start", "results"}
V1_URL = "/api/user/v1/preferences/time_zones/"
V1_ACCOUNTS = "/api/user/v1/accounts"
COURSE_KEY = "course-v1:edX+DemoX+Demo"
PASSWORD = "password"


@skip_unless_lms
class AccountReadTests(APITestCase):
    """Behaviour of GET /api/user/v2/accounts/ and its member address."""

    url = "/api/user/v2/accounts/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.reader, cls.other = (UserFactory(username=f"account_{letter}", password=PASSWORD) for letter in "ab")
        cls.staff = UserFactory(username="account_staff", password=PASSWORD, is_staff=True)

    def setUp(self):
        super().setUp()
        self.client.login(username=self.reader.username, password=PASSWORD)

    def login_staff(self):
        """Continue as the staff user."""
        self.client.login(username=self.staff.username, password=PASSWORD)

    def test_requires_a_signed_in_caller(self):
        self.client.logout()
        assert self.client.get(self.url).status_code == 401
        assert self.client.get(f"{self.url}me/").status_code == 401

    def test_me_is_the_callers_own_account(self):
        v1_body = self.client.get(f"{V1_ACCOUNTS}/{self.reader.username}").json()
        assert self.client.get(f"{self.url}me/").json() == v1_body
        assert v1_body["email"] == self.reader.email

    def test_the_default_page_is_the_callers_own_account(self):
        body = self.client.get(self.url).json()
        assert set(body) == PAGE_KEYS
        assert body["count"] == 1
        assert body["results"] == self.client.get(V1_ACCOUNTS, {"username": self.reader.username}).json()

    def test_selects_by_username_ordered_by_username(self):
        names = f"{self.other.username},{self.reader.username}"
        rows = self.client.get(self.url, {"username": names}).json()["results"]
        v1_rows = self.client.get(V1_ACCOUNTS, {"username": names}).json()
        assert [row["username"] for row in rows] == ["account_a", "account_b"]
        assert sorted(rows, key=lambda row: row["username"]) == sorted(v1_rows, key=lambda row: row["username"])

    def test_another_account_shows_what_its_owner_shares(self):
        v2_row = self.client.get(f"{self.url}{self.other.username}/").json()
        assert v2_row == self.client.get(f"{V1_ACCOUNTS}/{self.other.username}").json()

    def test_a_name_nobody_holds_is_left_out_of_the_page(self):
        """Where v1 answers 404, the page omits the name, so its count stays exact."""
        body = self.client.get(self.url, {"username": f"{self.reader.username},ghost"}).json()
        assert body["count"] == 1
        empty = self.client.get(self.url, {"username": "ghost"}).json()
        assert (empty["count"], empty["results"]) == (0, [])

    def test_an_unknown_username_is_not_found(self):
        response = self.client.get(f"{self.url}ghost/")
        assert response.status_code == 404
        assert response.json()["status"] == 404

    def test_contact_selectors_are_refused_to_non_staff(self):
        assert self.client.get(self.url, {"email": self.other.email}).status_code == 403
        assert self.client.get(self.url, {"lms_user_id": self.other.id}).status_code == 403

    def test_selects_by_email_as_staff(self):
        self.login_staff()
        rows = self.client.get(self.url, {"email": self.other.email}).json()["results"]
        assert rows == self.client.get(V1_ACCOUNTS, {"email": self.other.email}).json()

    def test_an_email_nobody_holds_gives_an_empty_page(self):
        """Where v1 answers 404, the page is empty."""
        self.login_staff()
        body = self.client.get(self.url, {"email": "nobody@example.com"}).json()
        assert (body["count"], body["results"]) == (0, [])

    def test_a_retired_email_is_refused(self):
        self.login_staff()
        with mock.patch("openedx.core.djangoapps.user_api.v2.views.is_email_retired", return_value=True):
            response = self.client.get(self.url, {"email": "gone@example.com"})
        assert response.status_code == 404
        assert "retired account" in response.content.decode()

    def test_selects_by_lms_user_id_as_staff(self):
        self.login_staff()
        rows = self.client.get(self.url, {"lms_user_id": self.other.id}).json()["results"]
        assert [row["username"] for row in rows] == [self.other.username]
        response = self.client.get(self.url, {"lms_user_id": "not-a-number"})
        assert response.status_code == 400
        assert "lms_user_id" in response.json()["errors"]

    def test_the_shared_view_matches_v1(self):
        v2_body = self.client.get(f"{self.url}me/", {"view": "shared"}).json()
        assert v2_body == self.client.get(f"{V1_ACCOUNTS}/{self.reader.username}", {"view": "shared"}).json()

    def test_an_unknown_view_is_refused(self):
        """v1 silently ignores an unknown view; v2 refuses it."""
        response = self.client.get(f"{self.url}me/", {"view": "everything"})
        assert response.status_code == 400
        assert "view" in response.json()["errors"]


@skip_unless_lms
class AccountUpdateTests(APITestCase):
    """Behaviour of PATCH /api/user/v2/accounts/{username}/."""

    url = "/api/user/v2/accounts/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.owner, cls.other = (UserFactory(username=f"patch_{letter}", password=PASSWORD) for letter in "ab")

    def setUp(self):
        super().setUp()
        self.client.login(username=self.owner.username, password=PASSWORD)

    def patch_json(self, url, body):
        """Issue a PATCH carrying ``body`` as a JSON merge patch."""
        return self.client.patch(url, data=json.dumps(body), content_type="application/merge-patch+json")

    def test_updates_the_callers_own_account_and_returns_it(self):
        response = self.patch_json(f"{self.url}me/", {"goals": "learn"})
        assert response.status_code == 200
        assert response.json()["goals"] == "learn"
        assert self.client.get(f"{self.url}me/").json()["goals"] == "learn"

    def test_requires_the_merge_patch_content_type(self):
        response = self.client.patch(f"{self.url}me/", data='{"goals": "x"}', content_type="application/json")
        assert response.status_code == 415

    def test_refuses_an_account_the_caller_does_not_own_as_v1_does(self):
        for name in (self.other.username, "ghost"):
            v1 = self.client.patch(
                f"{V1_ACCOUNTS}/{name}", data='{"goals": "x"}', content_type="application/merge-patch+json",
            )
            v2 = self.patch_json(f"{self.url}{name}/", {"goals": "x"})
            assert v2.status_code == v1.status_code == 403

    def test_a_property_that_cannot_be_changed_is_refused_per_field(self):
        response = self.patch_json(f"{self.url}me/", {"username": "someone_new"})
        assert response.status_code == 400
        assert "username" in response.json()["errors"]

    def test_an_invalid_value_is_refused_per_field(self):
        response = self.patch_json(f"{self.url}me/", {"gender": "unicorn"})
        assert response.status_code == 400
        assert "gender" in response.json()["errors"]

    def test_a_body_that_is_not_an_object_is_refused(self):
        response = self.patch_json(f"{self.url}me/", ["goals"])
        assert response.status_code == 400

    @override_settings(EMAIL_CHANGE_RATE_LIMIT="1/m")
    def test_the_email_change_is_rate_limited(self):
        with mock.patch("openedx.core.djangoapps.user_api.v2.views.is_ratelimited", return_value=True):
            response = self.patch_json(f"{self.url}me/", {"email": "new@example.com"})
        assert response.status_code == 429


@skip_unless_lms
class EmailSearchTests(APITestCase):
    """Behaviour of POST /api/user/v2/email_searches/."""

    url = "/api/user/v2/email_searches/"
    v1_url = "/api/user/v1/accounts/search_emails"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.users = [UserFactory(username=f"search_{letter}", password=PASSWORD) for letter in "ab"]
        cls.staff = UserFactory(username="search_staff", password=PASSWORD, is_staff=True)

    def search(self, body):
        """POST ``body`` as the search."""
        return self.client.post(self.url, body, format="json")

    def test_requires_a_signed_in_caller(self):
        assert self.search({"emails": []}).status_code == 401

    def test_is_reported_absent_to_non_staff_as_v1_is(self):
        self.client.login(username=self.users[0].username, password=PASSWORD)
        v1 = self.client.post(self.v1_url, {"emails": []}, format="json")
        assert self.search({"emails": []}).status_code == v1.status_code == 404

    def test_rows_match_v1_ordered_by_username(self):
        self.client.login(username=self.staff.username, password=PASSWORD)
        emails = [user.email for user in reversed(self.users)]
        v1_rows = self.client.post(self.v1_url, {"emails": emails}, format="json").json()
        rows = self.search({"emails": emails}).json()
        assert [row["username"] for row in rows] == ["search_a", "search_b"]
        assert sorted(rows, key=lambda row: row["username"]) == sorted(v1_rows, key=lambda row: row["username"])

    def test_an_address_nobody_holds_is_left_out(self):
        self.client.login(username=self.staff.username, password=PASSWORD)
        rows = self.search({"emails": [self.users[0].email, "nobody@example.com"]}).json()
        assert [row["username"] for row in rows] == ["search_a"]

    def test_a_body_without_emails_is_refused(self):
        self.client.login(username=self.staff.username, password=PASSWORD)
        response = self.search({})
        assert response.status_code == 400
        assert "emails" in response.json()["errors"]

    def test_a_search_naming_too_many_addresses_is_refused(self):
        self.client.login(username=self.staff.username, password=PASSWORD)
        assert self.search({"emails": [f"u{i}@example.com" for i in range(101)]}).status_code == 400


@skip_unless_lms
class AccountDeactivationTests(APITestCase):
    """Behaviour of POST /api/user/v2/accounts/{username}/deactivation/."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.target = UserFactory(username="deact_target", password=PASSWORD)
        cls.admin = UserFactory(username="deact_admin", password=PASSWORD, is_superuser=True)

    def url(self, username):
        """Address of the user's deactivation."""
        return f"/api/user/v2/accounts/{username}/deactivation/"

    def test_requires_the_deactivation_permission(self):
        assert self.client.post(self.url(self.target.username)).status_code == 401
        self.client.login(username=self.target.username, password=PASSWORD)
        assert self.client.post(self.url(self.admin.username)).status_code == 403

    def test_disables_the_account_and_returns_it(self):
        self.client.login(username=self.admin.username, password=PASSWORD)
        response = self.client.post(self.url(self.target.username))
        assert response.status_code == 200
        assert response.json()["username"] == self.target.username
        self.target.refresh_from_db()
        assert not self.target.has_usable_password()

    def test_a_name_nobody_holds_is_not_found(self):
        """v1 crashes with a 500 here; v2 answers 404."""
        self.client.login(username=self.admin.username, password=PASSWORD)
        assert self.client.post(self.url("ghost")).status_code == 404


@skip_unless_lms
class NameChangeTests(APITestCase):
    """Behaviour of POST /api/user/v2/name_changes/ and its confirmation."""

    url = "/api/user/v2/name_changes/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = UserFactory(username="rename_user", password=PASSWORD)
        cls.staff = UserFactory(username="rename_staff", password=PASSWORD, is_staff=True)

    def setUp(self):
        super().setUp()
        self.client.login(username=self.user.username, password=PASSWORD)

    def request_change(self, name):
        """Ask for ``name`` as the signed-in user."""
        return self.client.post(self.url, {"name": name}, format="json")

    def confirm(self, username):
        """Confirm the user's pending change."""
        return self.client.post(f"{self.url}{username}/confirmations/")

    def test_requires_a_signed_in_caller(self):
        self.client.logout()
        assert self.request_change("New Name").status_code == 401

    def test_records_the_requested_name_without_changing_the_profile(self):
        response = self.request_change("New Name")
        assert response.status_code == 201
        assert response.json() == {"name": "New Name"}
        account = self.client.get("/api/user/v2/accounts/me/").json()
        assert account["pending_name_change"] == "New Name"
        assert account["name"] != "New Name"

    def test_the_name_the_profile_already_carries_is_refused(self):
        response = self.request_change(self.user.profile.name)
        assert response.status_code == 400
        assert "name" in response.json()["errors"]

    def test_markup_and_addresses_are_refused_as_on_v1(self):
        for name in ("<b>Name</b>", "http://example.com"):
            v1 = self.client.post("/api/user/v1/accounts/name_change/", {"name": name}, format="json")
            assert self.request_change(name).status_code == v1.status_code == 400

    def test_confirmation_is_refused_to_non_staff(self):
        self.request_change("New Name")
        assert self.confirm(self.user.username).status_code == 403

    def test_confirmation_puts_the_name_on_the_profile(self):
        self.request_change("New Name")
        self.client.login(username=self.staff.username, password=PASSWORD)
        assert self.confirm(self.user.username).status_code == 204
        self.user.profile.refresh_from_db()
        assert self.user.profile.name == "New Name"

    def test_confirmation_without_a_pending_change_is_not_found(self):
        self.client.login(username=self.staff.username, password=PASSWORD)
        assert self.confirm(self.user.username).status_code == 404
        assert self.confirm("ghost").status_code == 404


@skip_unless_lms
class IDVerificationTests(APITestCase):
    """Behaviour of the v2 verification status and verification list."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.verified = UserFactory(username="verify_a", password=PASSWORD)
        cls.unverified = UserFactory(username="verify_b", password=PASSWORD)
        cls.staff = UserFactory(username="verify_staff", password=PASSWORD, is_staff=True)
        ManualVerification.objects.create(
            user=cls.verified, status="approved", name=cls.verified.profile.name, reason="testing",
        )

    def status_url(self, username):
        """Address of the user's verification summary."""
        return f"/api/user/v2/accounts/{username}/verification_status/"

    def list_url(self, username):
        """Address of the user's verification attempts."""
        return f"/api/user/v2/accounts/{username}/verifications/"

    def test_requires_a_signed_in_caller(self):
        assert self.client.get(self.status_url("me")).status_code == 401
        assert self.client.get(self.list_url("me")).status_code == 401

    def test_the_summary_matches_v1(self):
        self.client.login(username=self.verified.username, password=PASSWORD)
        v1 = self.client.get(f"/api/user/v1/accounts/{self.verified.username}/verification_status/").json()
        v2 = self.client.get(self.status_url("me")).json()
        assert v2 == v1
        assert v2["status"] == "approved"

    def test_a_user_never_checked_has_a_none_summary(self):
        """v1 answers 404 for a user never checked; v2 answers the summary."""
        self.client.login(username=self.unverified.username, password=PASSWORD)
        body = self.client.get(self.status_url("me")).json()
        assert (body["status"], body["is_verified"]) == ("none", False)

    def test_another_users_records_are_staff_only(self):
        self.client.login(username=self.unverified.username, password=PASSWORD)
        assert self.client.get(self.status_url(self.verified.username)).status_code == 403
        assert self.client.get(self.list_url(self.verified.username)).status_code == 403
        self.client.login(username=self.staff.username, password=PASSWORD)
        assert self.client.get(self.status_url(self.verified.username)).status_code == 200
        assert self.client.get(self.list_url(self.verified.username)).status_code == 200

    def test_a_name_nobody_holds_is_not_found(self):
        self.client.login(username=self.staff.username, password=PASSWORD)
        assert self.client.get(self.status_url("ghost")).status_code == 404
        assert self.client.get(self.list_url("ghost")).status_code == 404

    def test_rows_match_v1_in_the_page_envelope(self):
        self.client.login(username=self.verified.username, password=PASSWORD)
        v1_rows = self.client.get(f"/api/user/v1/accounts/{self.verified.username}/verifications/").json()
        body = self.client.get(self.list_url("me")).json()
        assert set(body) == PAGE_KEYS
        assert body["results"] == v1_rows
        assert body["results"][0]["type"] == "Manual"

    def test_a_user_never_checked_has_an_empty_page(self):
        """v1 answers 404 for a user never checked; v2 answers an empty page."""
        self.client.login(username=self.unverified.username, password=PASSWORD)
        body = self.client.get(self.list_url("me")).json()
        assert (body["count"], body["results"]) == (0, [])


@skip_unless_lms
class ProfileImageTests(APITestCase):
    """Behaviour of POST and DELETE /api/user/v2/accounts/{username}/profile_image/."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.owner = UserFactory(username="image_owner", password=PASSWORD)
        cls.other = UserFactory(username="image_other", password=PASSWORD)
        cls.staff = UserFactory(username="image_staff", password=PASSWORD, is_staff=True)

    def setUp(self):
        super().setUp()
        self.client.login(username=self.owner.username, password=PASSWORD)

    def url(self, username):
        """Address of the user's profile image."""
        return f"/api/user/v2/accounts/{username}/profile_image/"

    def test_requires_a_signed_in_caller(self):
        self.client.logout()
        assert self.client.post(self.url("me")).status_code == 401
        assert self.client.delete(self.url("me")).status_code == 401

    def test_stores_and_removes_the_callers_own_image(self):
        with make_image_file() as image:
            assert self.client.post(self.url("me"), {"file": image}, format="multipart").status_code == 204
        assert self.client.get("/api/user/v2/accounts/me/").json()["profile_image"]["has_image"] is True
        assert self.client.delete(self.url(self.owner.username)).status_code == 204
        assert self.client.get("/api/user/v2/accounts/me/").json()["profile_image"]["has_image"] is False

    def test_somebody_elses_image_cannot_be_changed(self):
        """Not even by staff, as on v1."""
        assert self.client.post(self.url(self.other.username)).status_code == 403
        assert self.client.delete(self.url(self.other.username)).status_code == 403
        self.client.login(username=self.staff.username, password=PASSWORD)
        assert self.client.delete(self.url(self.other.username)).status_code == 403

    def test_an_upload_without_a_file_is_refused(self):
        response = self.client.post(self.url("me"), {}, format="multipart")
        assert response.status_code == 400
        assert "file" in response.json()["errors"]

    def test_an_unreadable_image_is_refused(self):
        upload = SimpleUploadedFile("image.png", b"not an image" * 100, content_type="image/png")
        response = self.client.post(self.url("me"), {"file": upload}, format="multipart")
        assert response.status_code == 400
        assert "file" in response.json()["errors"]


@override_settings(EDX_API_KEY=TEST_API_KEY)
class DirectoryTestBase(APITestCase):
    """Three users with profiles, preferences and one forum role, read by API key."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.users = [
            UserFactory(
                username=f"user_{letter}",
                password=PASSWORD,
                date_joined=datetime(2020, 1, day, tzinfo=UTC),
            )
            for day, letter in enumerate("abc", start=1)
        ]
        UserPreference.objects.create(user=cls.users[0], key="dark_mode", value="on")
        UserPreference.objects.create(user=cls.users[0], key="time_zone", value="Asia/Karachi")
        UserPreference.objects.create(user=cls.users[1], key="dark_mode", value="off")
        role = Role.objects.create(course_id=CourseKey.from_string(COURSE_KEY), name="Moderator")
        role.users.add(cls.users[2])

    def get(self, url, **params):
        """Issue a GET carrying the site's API key."""
        return self.client.get(url, params, HTTP_X_EDX_API_KEY=TEST_API_KEY)


@skip_unless_lms
class UserDirectoryTests(DirectoryTestBase):
    """Behaviour of GET /api/user/v2/users/ and its member address."""

    url = "/api/user/v2/users/"

    def test_is_answered_only_to_the_api_key(self):
        assert self.client.get(self.url).status_code == 401
        self.client.login(username=self.users[0].username, password=PASSWORD)
        assert self.client.get(self.url).status_code == 403

    def test_rows_match_v1_except_the_address(self):
        v1_rows = self.get("/api/user/v1/users/").json()["results"]
        v2_rows = self.get(self.url).json()["results"]
        strip = lambda rows: sorted(  # noqa: E731
            ({name: value for name, value in row.items() if name != "url"} for row in rows),
            key=lambda row: row["username"],
        )
        assert strip(v2_rows) == strip(v1_rows)

    def test_the_address_is_keyed_by_username(self):
        row = self.get(self.url).json()["results"][0]
        assert row["url"].endswith(f"/api/user/v2/users/{row['username']}/")
        assert self.get(row["url"]).json() == row

    def test_a_name_nobody_holds_is_not_found(self):
        response = self.get(f"{self.url}nobody/")
        assert response.status_code == 404
        assert response.json()["status"] == 404

    def test_a_user_without_a_profile_has_a_null_name(self):
        bare = User.objects.create_user("user_bare")
        assert self.get(f"{self.url}{bare.username}/").json()["name"] is None

    def test_filters_by_preference_key(self):
        v1_rows = self.get("/api/user/v1/preferences/dark_mode/users/").json()["results"]
        rows = self.get(self.url, preference_key="dark_mode").json()["results"]
        assert {row["username"] for row in rows} == {row["username"] for row in v1_rows} == {
            "user_a", "user_b",
        }

    def test_filters_by_forum_role(self):
        v1_rows = self.get("/api/user/v1/forum_roles/Moderator/users/", course_id=COURSE_KEY).json()["results"]
        rows = self.get(self.url, forum_role="Moderator", course_key=COURSE_KEY).json()["results"]
        assert {row["username"] for row in rows} == {row["username"] for row in v1_rows} == {"user_c"}

    def test_a_forum_role_needs_its_course_and_the_course_its_role(self):
        assert "course_key" in self.get(self.url, forum_role="Moderator").json()["errors"]
        assert "forum_role" in self.get(self.url, course_key=COURSE_KEY).json()["errors"]
        assert "course_key" in self.get(self.url, forum_role="x", course_key="not a key").json()["errors"]

    def test_orders_by_date_joined(self):
        rows = self.get(self.url, ordering="-date_joined").json()["results"]
        assert [row["username"] for row in rows] == ["user_c", "user_b", "user_a"]


@skip_unless_lms
class UserPreferenceListTests(DirectoryTestBase):
    """Behaviour of GET /api/user/v2/user_preferences/."""

    url = "/api/user/v2/user_preferences/"

    def test_is_answered_only_to_the_api_key(self):
        assert self.client.get(self.url).status_code == 401
        self.client.login(username=self.users[0].username, password=PASSWORD)
        assert self.client.get(self.url).status_code == 403

    def test_rows_match_v1(self):
        v1_rows = self.get("/api/user/v1/user_prefs/").json()["results"]
        rows = self.get(self.url).json()["results"]
        assert sorted((row["username"], row["key"], row["value"]) for row in rows) == sorted(
            (row["user"]["username"], row["key"], row["value"]) for row in v1_rows
        )

    def test_the_owner_and_key_pair_names_one_preference(self):
        """The pair of filters replaces v1's read by database id."""
        stored = UserPreference.objects.get(user=self.users[0], key="dark_mode")
        v1_row = self.get(f"/api/user/v1/user_prefs/{stored.pk}/").json()
        body = self.get(self.url, username="user_a", key="dark_mode").json()
        assert body["count"] == 1
        assert body["results"][0] == {"username": "user_a", "key": "dark_mode", "value": v1_row["value"]}

    def test_filters_by_key(self):
        rows = self.get(self.url, key="time_zone").json()["results"]
        assert rows == [{"username": "user_a", "key": "time_zone", "value": "Asia/Karachi"}]


@ddt.ddt
@skip_unless_lms
class CountryTimeZoneListTests(APITestCase):
    """Behaviour of GET /api/user/v2/time_zones/."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.url = reverse("user_v2:time_zone_list")

    def get(self, **params):
        """Issue an anonymous GET with ``params`` as the query string."""
        return self.client.get(self.url, params)

    def test_pages_every_time_zone(self):
        response = self.get()
        assert response.status_code == 200
        body = response.json()
        assert set(body) == PAGE_KEYS
        assert len(body["results"]) == 10
        assert body["count"] == len(self.client.get(V1_URL).json())

    def test_rows_match_v1(self):
        rows = self.get(page_size=100).json()["results"]
        assert rows == self.client.get(V1_URL).json()[:100]

    @ddt.data("FR", "fr")
    def test_filters_by_country_in_either_case(self, code):
        body = self.get(country_code=code).json()
        v1_rows = self.client.get(V1_URL, {"country_code": "FR"}).json()
        assert body["count"] == len(v1_rows)
        assert body["results"] == v1_rows[:10]

    @ddt.data("", "BV")
    def test_a_code_narrowing_nothing_returns_every_zone(self, code):
        """An empty code narrows nothing; BV names a country with no time zones of its own."""
        body = self.get(country_code=code).json()
        assert body["count"] == len(self.client.get(V1_URL).json())

    def test_a_malformed_country_code_is_refused(self):
        response = self.get(country_code="FRA")
        assert response.status_code == 400
        body = response.json()
        assert body["status"] == 400
        assert body["errors"]["country_code"] == [
            "Enter a two-letter ISO 3166-1 alpha-2 country code, for example FR.",
        ]

    def test_page_size_is_capped(self):
        assert len(self.get(page_size=7).json()["results"]) == 7
        assert len(self.get(page_size=500).json()["results"]) == 100

    def test_a_page_past_the_end_is_not_found(self):
        assert self.get(page=99999).status_code == 404

    def test_the_lms_schema_documents_the_operations(self):
        document = yaml.safe_load(self.client.get("/lms-api/schema/").content)
        ids = {
            operation["operationId"]
            for path, item in document["paths"].items() if path.startswith("/api/user/v2/")
            for operation in item.values()
        }
        assert ids == {
            "v2_accounts_list",
            "v2_accounts_retrieve",
            "v2_accounts_partial_update",
            "v2_accounts_deactivation_create",
            "v2_accounts_preferences_partial_update",
            "v2_accounts_preferences_retrieve",
            "v2_email_searches_create",
            "v2_name_changes_create",
            "v2_name_changes_confirmations_create",
            "v2_accounts_verification_status_retrieve",
            "v2_accounts_verifications_list",
            "v2_accounts_profile_image_create",
            "v2_accounts_profile_image_destroy",
            "v2_time_zones_list",
            "v2_users_list",
            "v2_users_retrieve",
            "v2_user_preferences_list",
        }
        assert not any(path.startswith("/api/user/v1/") for path in document["paths"])
