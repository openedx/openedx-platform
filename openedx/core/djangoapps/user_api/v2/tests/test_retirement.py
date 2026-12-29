"""Tests for the v2 retirement records."""

from itertools import product

import ddt
from django.contrib.auth.models import Permission, User  # pylint: disable=imported-auth-user
from django.test import override_settings
from edx_rest_framework_extensions.errors import error_type_uri
from rest_framework.fields import DateTimeField
from rest_framework.test import APITestCase
from rest_framework.views import APIView

from common.djangoapps.student.models import UserProfile
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.oauth_dispatch.jwt import create_jwt_for_user
from openedx.core.djangoapps.user_api.accounts.tests.retirement_helpers import create_retirement_status
from openedx.core.djangoapps.user_api.models import RetirementState, UserRetirementRequest, UserRetirementStatus
from openedx.core.djangolib.testing.utils import skip_unless_lms

from ..views import RetirementViewSet

PASSWORD = "password"
SCHEMES = ("session", "jwt")
ALLOWED_CALLERS = ("worker", "superuser", "permitted_staff")
REFUSED_CALLERS = ("subject", "learner", "staff", "permitted_learner")


@skip_unless_lms
@ddt.ddt
@override_settings(RETIREMENT_SERVICE_WORKER_USERNAME="worker")
class RetirementReadTests(APITestCase):
    """Behaviour of GET /api/user/v2/retirements/{username}/."""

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

    def url(self, username="subject.a"):
        """Return the address of the retirement record under this name."""
        return f"/api/user/v2/retirements/{username}/"

    def v1_url(self, username="subject.a"):
        """Return the v1 address of the same record."""
        return f"/api/user/v1/accounts/{username}/retirement_status/"

    def login(self, user):
        """Continue with a session of ``user``."""
        assert self.client.login(username=user.username, password=PASSWORD)

    def read(self, username="subject.a", caller="worker", scheme="jwt"):
        """Read the record under ``username`` as ``caller``, authenticated as ``scheme`` says."""
        user = getattr(self, caller)
        if scheme == "session":
            self.login(user)
            return self.client.get(self.url(username))
        return self.client.get(self.url(username), HTTP_AUTHORIZATION=f"JWT {create_jwt_for_user(user)}")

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
