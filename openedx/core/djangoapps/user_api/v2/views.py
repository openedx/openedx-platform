"""Views for version 2 of the User API."""

import itertools
import logging
from contextlib import closing
from datetime import UTC, datetime

from django.apps import apps
from django.conf import settings
from django.contrib.auth import authenticate, logout
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django.contrib.sites.models import Site
from django.db import DatabaseError, connection, transaction
from django_filters.rest_framework import DjangoFilterBackend
from django_ratelimit.core import is_ratelimited
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_view
from edx_ace import ace
from edx_ace.recipient import Recipient
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from edx_rest_framework_extensions.auth.session.authentication import SessionAuthenticationAllowInactiveUser
from edx_rest_framework_extensions.errors import ErrorResponseSerializer, register_error_type
from edx_rest_framework_extensions.mixins import StandardizedErrorMixin
from edx_rest_framework_extensions.paginators import DefaultPagination
from rest_framework import generics, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    Throttled,
    UnsupportedMediaType,
    ValidationError,
)
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.request import is_form_media_type
from rest_framework.response import Response
from rest_framework.views import APIView
from wiki.models import ArticleRevision
from wiki.models.pluginbase import RevisionPluginRevision

from common.djangoapps.student.models import (
    AccountRecovery,
    CourseEnrollmentAllowed,
    LoginFailures,
    ManualEnrollmentAudit,
    PendingEmailChange,
    PendingNameChange,
    PendingSecondaryEmailChange,
    get_potentially_retired_user_by_username,
    get_retired_email_by_email,
    is_email_retired,
)
from common.djangoapps.student.models_api import confirm_name_change, do_name_change_request, get_pending_name_change
from common.djangoapps.track import segment
from lms.djangoapps.verify_student.services import IDVerificationService
from openedx.core.djangoapps.ace_common.template_context import get_base_template_context
from openedx.core.djangoapps.api_admin.models import ApiAccessRequest
from openedx.core.djangoapps.course_groups.models import UnregisteredLearnerCohortAssignments
from openedx.core.djangoapps.credit.models import CreditRequest, CreditRequirementStatus
from openedx.core.djangoapps.lang_pref import LANGUAGE_KEY
from openedx.core.djangoapps.profile_images.exceptions import ImageValidationError
from openedx.core.djangoapps.profile_images.images import (
    IMAGE_TYPES,
    create_profile_images,
    remove_profile_images,
    validate_uploaded_image,
)
from openedx.core.djangoapps.user_api.accounts import RETIRED_EMAIL_MSG
from openedx.core.djangoapps.user_api.accounts.api import get_account_settings, update_account_settings
from openedx.core.djangoapps.user_api.accounts.image_helpers import get_profile_image_names, set_has_profile_image
from openedx.core.djangoapps.user_api.accounts.permissions import (
    CanDeactivateUser,
    CanGetAccountInfo,
    CanReplaceUsername,
)
from openedx.core.djangoapps.user_api.accounts.signals import (
    USER_RETIRE_LMS_CRITICAL,
    USER_RETIRE_LMS_MISC,
    USER_RETIRE_MAILINGS,
)
from openedx.core.djangoapps.user_api.accounts.utils import (
    create_retirement_request_and_deactivate_account,
    handle_retirement_cancellation,
    redact_and_delete_historical_social_auth,
    username_suffix_generator,
)
from openedx.core.djangoapps.user_api.accounts.views import AccountRetirementView, LMSAccountRetirementView
from openedx.core.djangoapps.user_api.errors import (
    AccountUpdateError,
    AccountValidationError,
    PreferenceUpdateError,
    PreferenceValidationError,
    UserNotAuthorized,
    UserNotFound,
)
from openedx.core.djangoapps.user_api.message_types import DeletionNotificationMessage
from openedx.core.djangoapps.user_api.models import (
    RetirementStateError,
    UserOrgTag,
    UserPreference,
    UserRetirementPartnerReportingStatus,
    UserRetirementRequest,
    UserRetirementStatus,
)
from openedx.core.djangoapps.user_api.preferences.api import (
    get_country_time_zones,
    get_user_preferences,
    update_email_opt_in,
    update_user_preferences,
)
from openedx.core.djangolib.oauth2_retirement_utils import retire_dot_oauth2_models
from openedx.core.lib.api.parsers import MergePatchParser, TypedFileUploadParser

from .filters import RetirementFilterSet, StrictOrderingFilter
from .permissions import (
    OWN_ACCOUNT_NAME,
    HasRetirementCapability,
    HasRetirementRecordCapability,
    IsAccountOwnerOrStaffReader,
    IsStaffOrAbsent,
)
from .serializers import (
    AccountDetailQuerySerializer,
    AccountPreferencesSerializer,
    AccountPreferencesUpdateSerializer,
    AccountQuerySerializer,
    AccountSerializer,
    EmailOptInSerializer,
    EmailSearchResultSerializer,
    EmailSearchSerializer,
    NameChangeSerializer,
    NoBodySerializer,
    ProfileImageUploadSerializer,
    RetirementCleanupRequestSerializer,
    RetirementCleanupSerializer,
    RetirementErasureSerializer,
    RetirementMoveSerializer,
    RetirementPartnerReportClaimSerializer,
    RetirementPartnerReportSerializer,
    RetirementRequestSerializer,
    RetirementSerializer,
    TimeZoneQuerySerializer,
    TimeZoneSerializer,
    UsernameReplacementRequestSerializer,
    UsernameReplacementSerializer,
    VerificationSerializer,
    VerificationStatusSerializer,
)

log = logging.getLogger(__name__)


def _error(description):
    """Document a refusal answered in the standardized error envelope."""
    return OpenApiResponse(response=ErrorResponseSerializer, description=description)


class AmbiguousAccountName(ValidationError):
    """A name more than one retirement record was requested under, so no one of them is meant."""


register_error_type(AmbiguousAccountName, "user/ambiguous-account-name", "Ambiguous Account Name")


class RetirementStateConflict(APIException):
    """A retirement does not stand at a step from which the change asked for can be made."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "The retirement does not stand at a step that admits this change."
    default_code = "retirement_state_conflict"


register_error_type(RetirementStateConflict, "user/retirement-state-conflict", "Retirement State Conflict")


class PasswordNotConfirmed(PermissionDenied):
    """The password sent is not the password of the caller's account."""

    default_detail = "The password is incorrect."
    default_code = "password_not_confirmed"


register_error_type(PasswordNotConfirmed, "user/password-not-confirmed", "Password Not Confirmed")


class AccountTemporarilyLocked(PermissionDenied):
    """The account has had too many password attempts refused to be allowed another yet."""

    default_detail = "This account is temporarily locked after too many failed attempts. Try again later."
    default_code = "account_temporarily_locked"


register_error_type(AccountTemporarilyLocked, "user/account-temporarily-locked", "Account Temporarily Locked")


#: Properties whose change is rate limited, and the setting holding each limit.
#: The rate-limit groups are shared with v1, so the limits count across versions.
RATE_LIMITED_ACCOUNT_FIELDS = (
    ("email", "EMAIL_CHANGE_RATE_LIMIT"),
    ("secondary_email", "SECONDARY_EMAIL_RATE_LIMIT"),
)


@extend_schema(
    summary="List time zones",
    description=(
        "Returns a page of time zones, ordered by their display form. Send "
        "`country_code` for the time zones commonly used in one country."
    ),
    parameters=[TimeZoneQuerySerializer],
    tags=["user", "openedx-platform-sdk"],
)
class CountryTimeZoneListView(StandardizedErrorMixin, generics.ListAPIView):
    """
    Time zones commonly used in a country, or every time zone when no country is named.

    The list is reference data, open to any caller as on v1; v2 pages it.
    """

    permission_classes = (permissions.AllowAny,)
    serializer_class = TimeZoneSerializer
    pagination_class = DefaultPagination

    def get_queryset(self):
        """Return the time zones the query names, refusing an unknown ``country_code``."""
        query = TimeZoneQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        return get_country_time_zones(query.validated_data.get("country_code") or None)


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    list=extend_schema(
        summary="List accounts",
        description=(
            "Returns a page of accounts, ordered by username. Send `username` with one or more "
            "comma-separated names, or — as staff — `email` or `lms_user_id`; with no selector "
            "the page holds the caller's own account. A caller reading an account they do not "
            "own receives only the properties its owner shares."
        ),
        parameters=[AccountQuerySerializer],
    ),
    retrieve=extend_schema(
        summary="Get one account",
        description=(
            "Returns the account holding this username; `me` addresses the caller's own. "
            "A caller reading an account they do not own receives only the properties its "
            "owner shares."
        ),
        parameters=[AccountDetailQuerySerializer],
    ),
    partial_update=extend_schema(
        summary="Update an account",
        description=(
            "Applies a JSON merge patch (`Content-Type: application/merge-patch+json`) of account "
            "properties, which only the account's owner may send. A property the API computes or "
            "the site forbids changing is refused per field. Returns the updated account."
        ),
        request={"application/merge-patch+json": OpenApiTypes.OBJECT},
        responses=AccountSerializer,
    ),
)
class AccountViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    Accounts of the platform's users, addressed by username.

    Reads are admitted as on v1: any signed-in caller may read any account,
    and how much of it they see is decided per property by get_account_settings.
    Only an account's owner may change it. The session authentication admits an
    account whose email is not yet confirmed, as v1's does, so a new user can
    read their own account.
    """

    authentication_classes = (JwtAuthentication, SessionAuthenticationAllowInactiveUser)
    permission_classes = (permissions.IsAuthenticated, CanGetAccountInfo)
    parser_classes = (MergePatchParser,)
    serializer_class = AccountSerializer
    pagination_class = DefaultPagination
    lookup_field = "username"
    # The router's default lookup pattern excludes dots, which usernames allow.
    lookup_value_regex = settings.USERNAME_REGEX_PARTIAL

    def list(self, request):
        """Return a page of the accounts the query selects."""
        query = AccountQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        selection = query.validated_data
        page = self.paginate_queryset(self._selected_usernames(request, selection))
        accounts = get_account_settings(request, page, view=selection.get("view")) if page else []
        return self.get_paginated_response(accounts)

    def retrieve(self, request, username=None):
        """Return the account holding this username, ``me`` for the caller's own."""
        query = AccountDetailQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        if username == OWN_ACCOUNT_NAME:
            username = request.user.username
        try:
            accounts = get_account_settings(request, [username], view=query.validated_data.get("view"))
        except UserNotFound as error:
            raise NotFound("No account holds this username.") from error
        return Response(accounts[0])

    def partial_update(self, request, username=None):
        """Apply the request's merge patch to the account holding this username."""
        if username == OWN_ACCOUNT_NAME:
            username = request.user.username
        changes = request.data
        if not isinstance(changes, dict):
            raise ValidationError("Send a JSON object of the properties to change.")
        self._check_change_rate(request, changes)
        try:
            with transaction.atomic():
                update_account_settings(request.user, changes, username=username)
                accounts = get_account_settings(request, [username])
        except UserNotAuthorized as error:
            raise PermissionDenied("Only the account's owner may change it.") from error
        except UserNotFound as error:
            raise NotFound("No account holds this username.") from error
        except AccountValidationError as error:
            raise ValidationError(
                {
                    name: [detail.get("user_message") or "This value cannot be used here."]
                    for name, detail in error.field_errors.items()
                },
            ) from error
        except AccountUpdateError as error:
            raise ValidationError(error.user_message or "The account could not be updated.") from error
        return Response(accounts[0])

    @staticmethod
    def _check_change_rate(request, changes):
        """Refuse a change to a rate-limited property sent faster than its configured rate."""
        for name, setting_name in RATE_LIMITED_ACCOUNT_FIELDS:
            rate = getattr(settings, setting_name, None)
            if changes.get(name) and rate and is_ratelimited(
                request=request, group=f"{name}_change_rate_limit", key="user", rate=rate, increment=True,
            ):
                raise Throttled(detail=f"Wait before changing {name} again.")

    @staticmethod
    def _selected_usernames(request, selection):
        """Return the usernames of the existing accounts the query selects, ordered by username."""
        if "username" in selection:
            requested = [name for name in selection["username"].split(",") if name]
            found = User.objects.filter(username__in=requested)
        elif "email" in selection:
            if is_email_retired(selection["email"]):
                raise NotFound(RETIRED_EMAIL_MSG)
            found = User.objects.filter(email=selection["email"])
        elif "lms_user_id" in selection:
            found = User.objects.filter(id=selection["lms_user_id"])
        else:
            return [request.user.username]
        return list(found.order_by("username").values_list("username", flat=True))


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Search accounts by email address",
        description=(
            "Returns the accounts holding the email addresses in the body, one row per address "
            "found, ordered by username. The addresses travel in the body rather than the query "
            "string so they stay out of server logs, which is why this read is a POST. Answered "
            "to staff callers only; anyone else is told there is nothing at this address."
        ),
        request=EmailSearchSerializer,
        responses={200: EmailSearchResultSerializer(many=True)},
    ),
)
class EmailSearchViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    The accounts holding a given set of email addresses.

    A staff tool, as on v1: any other caller is answered 404 so the search
    does not confirm what an address is for.
    """

    authentication_classes = (JwtAuthentication, SessionAuthenticationAllowInactiveUser)
    permission_classes = (permissions.IsAuthenticated, IsStaffOrAbsent)
    serializer_class = EmailSearchResultSerializer

    def create(self, request):
        """Return the accounts holding the addresses the body carries."""
        search = EmailSearchSerializer(data=request.data)
        search.is_valid(raise_exception=True)
        found = User.objects.filter(email__in=search.validated_data["emails"]).order_by("username")
        return Response(self.get_serializer(found, many=True).data)


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Record an email opt-in choice",
        description=(
            "Records whether the caller wants email from the organization running a course. The "
            "choice covers every course of that organization, and a later one replaces it. A "
            "caller who needs parental consent is recorded as opted out whatever the body says."
        ),
        request=EmailOptInSerializer,
        responses={
            204: OpenApiResponse(description="The choice is recorded."),
            400: _error("The course key is not valid, or the choice is missing or not a boolean."),
            401: _error("The caller is not signed in."),
            403: _error("The session sent no CSRF token, or the token belongs to a restricted application."),
            404: _error("The caller's account has no profile."),
            415: _error("The body is not JSON."),
        },
    ),
)
class EmailOptInViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    Choices about receiving email from the organizations that run courses.

    A choice is always the caller's own, so no username is read.
    """

    # Differs from the platform default only in admitting a session whose email
    # is not yet confirmed, as v1 does: the choice is made while enrolling.
    authentication_classes = (JwtAuthentication, SessionAuthenticationAllowInactiveUser)
    permission_classes = (permissions.IsAuthenticated,)
    # JSON only: a form that leaves the choice out would be read as opting out.
    parser_classes = (JSONParser,)
    serializer_class = EmailOptInSerializer

    def create(self, request):
        """Record the caller's choice for the organization running the course."""
        choice = self.get_serializer(data=request.data)
        choice.is_valid(raise_exception=True)
        organization = choice.validated_data["course_key"].org
        try:
            with transaction.atomic():
                update_email_opt_in(request.user, organization, choice.validated_data["email_opt_in"])
        except UserNotFound as error:
            raise NotFound("The caller's account has no profile.") from error
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Request a profile name change",
        description=(
            "Records the full name the caller wants on their profile. The profile keeps its "
            "current name until a member of staff confirms the request, and a caller who "
            "already has a request outstanding replaces it with this one."
        ),
        request=NameChangeSerializer,
        responses={201: NameChangeSerializer},
    ),
    confirmations=extend_schema(
        summary="Confirm a requested profile name change",
        description=(
            "Puts the name this user asked for on their profile, keeping the name it carried "
            "until now in the profile's history. Admitted to staff callers only. Answers 404 "
            "when the user has no change pending."
        ),
        request=None,
        responses={204: None},
    ),
)
class NameChangeViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    Requests to put a different full name on a user's profile.

    A user asks for the name they want; the profile keeps its current name
    until a member of staff confirms the request, as on v1.
    """

    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = NameChangeSerializer
    lookup_field = "username"
    # The router's default lookup pattern excludes dots, which usernames allow.
    lookup_value_regex = settings.USERNAME_REGEX_PARTIAL

    def create(self, request):
        """Record the name the caller wants on their profile."""
        requested = self.get_serializer(data=request.data)
        requested.is_valid(raise_exception=True)
        name = requested.validated_data["name"]
        rationale = f"Name change requested through account API by {request.user.username}"
        pending = do_name_change_request(request.user, name, rationale)[0]
        if pending is None:
            raise ValidationError({"name": ["The profile already carries this name."]})
        return Response(self.get_serializer({"name": pending.new_name}).data, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=(permissions.IsAuthenticated, permissions.IsAdminUser),
    )
    def confirmations(self, request, username=None):
        """Put the name this user asked for on their profile."""
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist as error:
            raise NotFound("No account holds this username.") from error
        pending = get_pending_name_change(user)
        if pending is None:
            raise NotFound("The user has no name change pending.")
        confirm_name_change(user, pending)
        return Response(status=status.HTTP_204_NO_CONTENT)


class _AddressedUserMixin:
    """Resolves the username in an account sub-address: ``me`` for the caller, anyone for staff."""

    def addressed_user(self, request, username):
        """Return the user the address names, refusing a caller who is neither them nor staff."""
        if username == OWN_ACCOUNT_NAME:
            username = request.user.username
        if username != request.user.username and not request.user.is_staff:
            raise PermissionDenied("Only the user and staff may read this.")
        try:
            return User.objects.get(username=username)
        except User.DoesNotExist as error:
            raise NotFound("No account holds this username.") from error


@extend_schema(
    tags=["user", "openedx-platform-sdk"],
    summary="Get the identity verification status",
    description=(
        "Returns where this user stands on having proved their identity; `me` addresses the "
        "caller's own. A user may read their own status, and a staff caller anyone's. A user "
        "who has been through no check stands at `none`."
    ),
    responses=VerificationStatusSerializer,
)
class IDVerificationStatusView(StandardizedErrorMixin, _AddressedUserMixin, APIView):
    """
    Whether a user has proved their identity, as one summary.

    Every account has a summary; one belonging to a user who has been through
    no check says `none`, where v1 answered 404.
    """

    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request, username):
        """Return where this user stands on having proved their identity."""
        standing = IDVerificationService.user_status(self.addressed_user(request, username))
        return Response(VerificationStatusSerializer({
            "is_verified": standing.get("status") == "approved",
            "status": standing.get("status"),
            "expiration_datetime": standing.get("verification_expiry", ""),
        }).data)


@extend_schema(
    tags=["user", "openedx-platform-sdk"],
    summary="List identity verification attempts",
    description=(
        "Returns a page of the attempts this user has made at proving their identity, the most "
        "recently changed first; `me` addresses the caller's own. A user may read their own "
        "attempts, and a staff caller anyone's. A user who has been through no check has an "
        "empty page."
    ),
)
class IDVerificationListView(StandardizedErrorMixin, _AddressedUserMixin, generics.ListAPIView):
    """
    The attempts one user has made at proving their identity.

    A user never checked has an empty page, where v1 answered 404; the address
    is absent only when the user it names is.
    """

    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = VerificationSerializer
    pagination_class = DefaultPagination

    def get_queryset(self):
        """Return this user's attempts, the most recently changed first."""
        user = self.addressed_user(self.request, self.kwargs["username"])
        attempts = IDVerificationService.verifications_for_user(user)
        return sorted(attempts, key=lambda attempt: attempt.updated_at, reverse=True)


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    post=extend_schema(
        summary="Set the profile image",
        description=(
            "Stores the sent image as this account's profile image, in every size the site "
            "renders; `me` addresses the caller's own, and only the image's owner may change it. "
            "The image travels as a multipart form part named `file`, or as the whole body in "
            "its own media type, as on v1."
        ),
        request={"multipart/form-data": ProfileImageUploadSerializer},
        responses={204: None},
    ),
    delete=extend_schema(
        summary="Remove the profile image",
        description=(
            "Removes this account's profile image in every stored size; `me` addresses the "
            "caller's own, and only the image's owner may remove it."
        ),
        request=None,
        responses={204: None},
    ),
)
class ProfileImageView(StandardizedErrorMixin, APIView):
    """
    The profile image of one account, which only its owner may change.

    Staff may not change somebody else's image either, as on v1.
    """

    parser_classes = (MultiPartParser, FormParser, TypedFileUploadParser)
    authentication_classes = (JwtAuthentication, SessionAuthenticationAllowInactiveUser)
    permission_classes = (permissions.IsAuthenticated,)
    #: Media types an image may be uploaded in, read by TypedFileUploadParser.
    upload_media_types = set(itertools.chain(*(image_type.mimetypes for image_type in IMAGE_TYPES.values())))

    def post(self, request, username):
        """Store the sent image as this account's profile image."""
        username = self._owned_username(request, username)
        if "file" not in request.FILES:
            raise ValidationError({"file": ["No file provided for profile image"]})
        uploaded_file = request.FILES["file"]
        with closing(uploaded_file):
            try:
                validate_uploaded_image(uploaded_file)
            except ImageValidationError as error:
                raise ValidationError({"file": [error.user_message]}) from error
            names = get_profile_image_names(username)
            create_profile_images(uploaded_file, names)
            set_has_profile_image(username, True, datetime.now(UTC))
        log.info("Generated and uploaded images %s for user %s", list(names.values()), request.user.id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request, username):
        """Remove this account's profile image in every stored size."""
        username = self._owned_username(request, username)
        set_has_profile_image(username, False)
        names = get_profile_image_names(username)
        remove_profile_images(names)
        log.info("Deleted images %s for user %s", list(names.values()), request.user.id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _owned_username(request, username):
        """Resolve ``me`` and refuse an image that is not the caller's own."""
        if username == OWN_ACCOUNT_NAME:
            username = request.user.username
        if username.lower() != request.user.username.lower():
            raise PermissionDenied("Only the image's owner may change it.")
        return username


@extend_schema(
    tags=["user", "openedx-platform-sdk"],
    summary="Deactivate an account",
    description=(
        "Disables the account holding this username: its password is made unusable and its "
        "OAuth2 applications and tokens are revoked. The account and its data are kept. "
        "Admitted only to callers holding the deactivation permission, as on v1. Returns "
        "the deactivated account."
    ),
    request=None,
    responses=AccountSerializer,
)
class AccountDeactivationView(StandardizedErrorMixin, APIView):
    """
    Disables the account the address names, so its owner can no longer sign in with it.

    The account and everything belonging to it are kept; this is not retirement.
    """

    permission_classes = (permissions.IsAuthenticated, CanDeactivateUser)

    def post(self, request, username):
        """Disable the account holding this username and return it."""
        if username == OWN_ACCOUNT_NAME:
            username = request.user.username
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist as error:
            raise NotFound("No account holds this username.") from error
        segment.identify(user.id, {"is_disabled": "true"})
        user.set_unusable_password()
        user.save()
        # Matches the other deactivation paths, which also revoke API access.
        retire_dot_oauth2_models(user)
        return Response(get_account_settings(request, [username])[0])


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    get=extend_schema(
        summary="Get an account's preferences",
        description=(
            "Returns every preference the account stores, as an object of preference name to text; "
            "`me` addresses the caller's own. A user may read their own preferences, and a staff "
            "caller anyone's."
        ),
        responses={
            200: AccountPreferencesSerializer,
            401: _error("The caller is not signed in."),
            403: _error("The account is not the caller's own, and the caller is not staff."),
            404: _error("No account holds this username."),
        },
    ),
    patch=extend_schema(
        summary="Update an account's preferences",
        description=(
            "Applies a JSON merge patch (`Content-Type: application/merge-patch+json`), which only "
            "the account's owner may send: text is stored under its name, null removes the name, and "
            "names left out keep their value. Either every change is made or none is."
        ),
        request={"application/merge-patch+json": AccountPreferencesUpdateSerializer},
        responses={
            204: OpenApiResponse(description="The preferences are changed."),
            400: _error("The body names no preference, or a value cannot be stored under its name."),
            401: _error("The caller is not signed in."),
            403: _error("The account is not the caller's own."),
            415: _error("The body is not a JSON merge patch."),
        },
    ),
)
class AccountPreferencesView(StandardizedErrorMixin, APIView):
    """
    The preferences one account stores, read and changed as a single document.

    The names are free-form: each feature that remembers a choice of the user
    stores it under a name of its own.
    """

    # Differs from the platform default only in admitting a session whose email
    # is not yet confirmed, as v1 does: such a user can already choose a language.
    authentication_classes = (JwtAuthentication, SessionAuthenticationAllowInactiveUser)
    permission_classes = (permissions.IsAuthenticated, IsAccountOwnerOrStaffReader)
    parser_classes = (MergePatchParser,)

    def get(self, request, username):
        """Return every preference the account stores."""
        if username == OWN_ACCOUNT_NAME:
            username = request.user.username
        try:
            preferences = get_user_preferences(request.user, username=username)
        except UserNotFound as error:
            raise NotFound("No account holds this username.") from error
        return Response(AccountPreferencesSerializer(preferences).data)

    def patch(self, request, username):  # pylint: disable=unused-argument
        """Store or remove the preferences the body names; the permission admits only their owner."""
        update = AccountPreferencesUpdateSerializer(data=request.data)
        update.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                update_user_preferences(request.user, update.validated_data)
        except PreferenceValidationError as error:
            raise ValidationError(
                {name: [detail["user_message"]] for name, detail in error.preference_errors.items()},
            ) from error
        except PreferenceUpdateError as error:
            raise ValidationError(error.user_message) from error
        return Response(status=status.HTTP_204_NO_CONTENT)


# The two erasures run the steps of v1's retire and retire_misc handlers in their order. Signals
# keep the v1 view as sender, so a receiver connected to that sender still hears them.


def _erase_core_data(record):
    """Erase the account's own data and leave it deactivated under its hashed name and email."""
    user = record.user
    retired_email = record.retired_email or get_retired_email_by_email(user.email)

    AccountRetirementView.clear_pii_from_userprofile(user)
    AccountRetirementView.delete_users_profile_images(user)
    AccountRetirementView.delete_users_country_cache(user)
    AccountRetirementView.clear_pii_from_certificate_records(user)
    AccountRetirementView.retire_entitlement_support_detail(user)

    PendingEmailChange.delete_by_user_value(user, field="user")
    UserOrgTag.delete_by_user_value(user, field="user")
    PendingSecondaryEmailChange.redact_and_delete_pending_secondary_email(user.id)
    AccountRecovery.retire_recovery_email(user.id)

    CourseEnrollmentAllowed.delete_by_user_value(record.original_email, field="email")
    UnregisteredLearnerCohortAssignments.delete_by_user_value(record.original_email, field="email")

    USER_RETIRE_LMS_CRITICAL.send(
        sender=AccountRetirementView,
        user=user,
        retired_username=record.retired_username,
        retired_email=retired_email,
    )

    user.first_name = ""
    user.last_name = ""
    user.is_active = False
    user.username = record.retired_username
    user.email = retired_email
    user.save()


def _erase_misc_data(record):
    """Erase what the features around the account hold about it."""
    user = record.user
    RevisionPluginRevision.retire_user(user)
    ArticleRevision.retire_user(user)
    PendingNameChange.delete_by_user_value(user, field="user")
    ManualEnrollmentAudit.retire_manual_enrollments(user, record.retired_email)

    CreditRequest.retire_user(record)
    ApiAccessRequest.retire_user(user)
    CreditRequirementStatus.retire_user(record)
    redact_and_delete_historical_social_auth(user.id)

    USER_RETIRE_LMS_MISC.send(sender=LMSAccountRetirementView, user=user)
    USER_RETIRE_MAILINGS.send(
        sender=LMSAccountRetirementView,
        email=record.original_email,
        new_email=record.retired_email,
        user=user,
    )


def _refuse_unknown_parameters(request, accepted):
    """Refuse a query parameter the operation does not read, which would otherwise widen the request."""
    refusal = "This request takes no query parameter."
    if accepted:
        refusal = f"No such query parameter. Send any of: {', '.join(accepted)}."
    unknown = {name: [refusal] for name in request.query_params if name not in accepted}
    if unknown:
        raise ValidationError(unknown)


def _addressed_record(records, username, *, by_retired_name=False):
    """
    Return the one retirement record this name addresses, refusing a name several share.

    The name is the one retirement was requested under. ``by_retired_name``
    also takes the name the account is stored under now, as v1's read does.
    """
    # Compared again here because the database collation may ignore case.
    requested = [
        record for record in records.filter(original_username=username)
        if record.original_username == username
    ]
    if len(requested) > 1:
        log.warning("Refused a name shared by retirement records %s.", [record.id for record in requested])
        raise AmbiguousAccountName("More than one retirement record was requested under this name.")
    if requested:
        return requested[0]
    if by_retired_name:
        try:
            return records.get(user=get_potentially_retired_user_by_username(username))
        except (User.DoesNotExist, UserRetirementStatus.DoesNotExist):
            pass
    raise NotFound("No retirement was requested under this name.")


def _confirm_password(request, password):
    """Refuse a password that is not the caller's, counting the attempt as signing in does."""
    user = request.user
    counted = LoginFailures.is_feature_enabled()
    if counted and LoginFailures.is_user_locked_out(user):
        raise AccountTemporarilyLocked
    if authenticate(request=request, username=user.username, password=password) is None:
        log.info("User %s sent a wrong password to request retirement.", user.id)
        if counted:
            LoginFailures.increment_lockout_counter(user)
        raise PasswordNotConfirmed
    if counted:
        LoginFailures.clear_lockout_counter(user)


def _request_retirement(user):
    """Queue the account for retirement and tell its owner, at the address it held until now."""
    address = user.email
    create_retirement_request_and_deactivate_account(user)
    context = get_base_template_context(Site.objects.get_current())
    context.update({"full_name": user.profile.name})
    ace.send(DeletionNotificationMessage().personalize(
        recipient=Recipient(lms_user_id=0, email_address=address),
        language=UserPreference.get_value(user, LANGUAGE_KEY, default=settings.LANGUAGE_CODE),
        user_context=context,
    ))


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Request the deletion of your account",
        description=(
            "Queues the caller's own account for retirement, emails a notice to its address and "
            "ends the session. The account can no longer be signed in to with its password. The "
            "body, JSON or a form, holds the account's current password. Refused while the site "
            "does not offer account deletion."
        ),
        request=RetirementRequestSerializer,
        responses={
            204: OpenApiResponse(description="The retirement is requested and the session ended."),
            400: _error("The body lacks `password` or holds an unknown field, or a query parameter was sent."),
            401: _error("The caller is not signed in."),
            403: _error(
                "The password is wrong, the account is temporarily locked, the site does not offer "
                "account deletion, or the token belongs to a restricted application."
            ),
            409: _error("The account already has a retirement record."),
            415: _error("The body is neither JSON nor a form."),
        },
    ),
    list=extend_schema(
        summary="List retirement records",
        description=(
            "Returns a page of retirement records, in the order retirement was requested unless "
            "`ordering` names other fields: `created`, `modified`, `original_username` or "
            "`current_state` (the order of the pipeline steps), each optionally prefixed with `-`. "
            "A query parameter the list does not read is refused. Admitted only to callers allowed "
            "to retire accounts."
        ),
        responses={
            200: RetirementSerializer(many=True),
            400: _error("The query holds an unknown parameter or a value that cannot be used."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            404: _error("The page asked for does not exist."),
        },
    ),
    retrieve=extend_schema(
        summary="Get one retirement record",
        description=(
            "Returns the retirement record of the account requested for retirement under this "
            "username. The hashed name a retired account is stored under addresses it too. "
            "Admitted only to callers allowed to retire accounts."
        ),
        responses={
            200: RetirementSerializer,
            400: _error("More than one retirement record was requested under this name."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            404: _error("No retirement was requested under this name."),
        },
    ),
    partial_update=extend_schema(
        summary="Move a retirement to another pipeline step",
        description=(
            "Records the step the retirement now stands at and appends `response` to its log. A "
            "step that does not come later than the current one is refused unless `force` is sent. "
            "The username is the registered one, spelled exactly; the hashed name does not address "
            "a change. Admitted only to callers allowed to retire accounts."
        ),
        request=RetirementMoveSerializer,
        responses={
            204: OpenApiResponse(description="The retirement stands at the step named."),
            400: _error(
                "The body lacks a value, holds an unknown field or an unusable value, or more than "
                "one record was requested under this name."
            ),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            404: _error("No retirement was requested under this name."),
            409: _error("The step asked for cannot follow the step the retirement stands at."),
            415: _error("The body is not JSON."),
        },
    ),
    destroy=extend_schema(
        summary="Cancel a retirement",
        description=(
            "Deletes a retirement the pipeline has not started on, and returns the account to the "
            "email address it was registered under with a password nobody holds, so its owner asks "
            "for a new one. The username is the registered one, spelled exactly. Admitted only to "
            "callers allowed to cancel retirements."
        ),
        responses={
            204: OpenApiResponse(description="The retirement is cancelled."),
            400: _error("More than one retirement record was requested under this name."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not cancel retirements, or the token belongs to a restricted application."),
            404: _error("No retirement was requested under this name."),
            409: _error("The retirement has moved past PENDING."),
        },
    ),
    erasures=extend_schema(
        summary="Erase a retiring account's data",
        description=(
            "Runs the erasure `scope` names, which cannot be undone. The retirement stays at its "
            "step, which the caller records with a move. An erasure that fails keeps none of its "
            "database changes, though files already removed stay removed; send it again. The "
            "username is the registered one, spelled exactly. Admitted only to callers allowed to "
            "retire accounts."
        ),
        request=RetirementErasureSerializer,
        responses={
            204: OpenApiResponse(description="The data is erased."),
            400: _error(
                "The body lacks `scope`, holds an unknown field or scope, or more than one record "
                "was requested under this name."
            ),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            404: _error("No retirement was requested under this name."),
            409: _error("The retirement stands at PENDING, ERRORED, ABORTED, COMPLETE or a `_COMPLETE` step."),
            415: _error("The body is not JSON."),
        },
    ),
)
class RetirementViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    The accounts being retired, addressed by the name each was registered under.

    A read also answers to the hashed name a retired account is stored under. A
    change takes the registered name alone, so it reaches no other account.

    ``create`` is the one request an account's owner makes: it names no account
    and queues the caller's own. The rest is pipeline operators' work.

    Authentication is the platform default, so an inactive account's session is
    not admitted, as on v1.
    """

    permission_classes = (permissions.IsAuthenticated, HasRetirementRecordCapability)
    parser_classes = (JSONParser,)
    queryset = UserRetirementStatus.objects.select_related("user", "user__profile", "current_state", "last_state")
    serializer_class = RetirementSerializer
    pagination_class = DefaultPagination
    filter_backends = (DjangoFilterBackend, StrictOrderingFilter)
    filterset_class = RetirementFilterSet
    ordering_fields = ("created", "modified", "original_username", "current_state")
    ordering = ("id",)
    lookup_field = "username"
    # The router's default lookup pattern excludes dots, which usernames allow.
    lookup_value_regex = settings.USERNAME_REGEX_PARTIAL

    def get_parsers(self):
        """Read a form as well as JSON on a request to delete one's account, as web clients send one."""
        # DRF builds the parsers before it names the action of a request.
        action_name = getattr(self, "action", None) or self.action_map.get(self.request.method.lower())
        if action_name == "create":
            return [JSONParser(), FormParser(), MultiPartParser()]
        return super().get_parsers()

    def handle_exception(self, exc):
        """Answer a refusal, keeping what the password check of ``create`` wrote."""
        response = super().handle_exception(exc)
        # The error envelope marks the request's transaction for rollback, which would forget a refused
        # attempt and so never lock the account.
        kept = isinstance(exc, PasswordNotConfirmed) or (
            self.action == "create" and isinstance(exc, RetirementStateConflict)
        )
        if kept and connection.in_atomic_block:
            transaction.set_rollback(False)
        return response

    def create(self, request):
        """Queue the caller's own account for retirement and end the session."""
        _refuse_unknown_parameters(request, ())
        confirmation = RetirementRequestSerializer(data=request.data)
        confirmation.is_valid(raise_exception=True)
        user = request.user
        _confirm_password(request, confirmation.validated_data["password"])
        try:
            # The session ends last, so a failure leaves the caller signed in to an account that was not queued.
            with transaction.atomic():
                _request_retirement(user)
                logout(request)
        except Exception as error:
            if isinstance(error, RetirementStateError) and (
                UserRetirementRequest.has_user_requested_retirement(user)
                or UserRetirementStatus.objects.filter(user=user).exists()
            ):
                raise RetirementStateConflict("The account already has a retirement record.") from error
            # The error envelope answers this, so nothing else records the traceback.
            log.exception("No retirement was requested for user %s.", user.id)
            raise
        return Response(status=status.HTTP_204_NO_CONTENT)

    def list(self, request):
        """Return a page of the retirement records the query selects."""
        accepted = (
            *self.filterset_class.base_filters,
            StrictOrderingFilter.ordering_param,
            self.paginator.page_query_param,
            self.paginator.page_size_query_param,
        )
        _refuse_unknown_parameters(request, accepted)
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    def retrieve(self, request, username):
        """Return the retirement record this name addresses."""
        record = _addressed_record(self.get_queryset(), username, by_retired_name=True)
        return Response(self.get_serializer(record).data)

    def partial_update(self, request, username):
        """Move the retirement to the step the body names and log what happened."""
        move = RetirementMoveSerializer(data=request.data)
        move.is_valid(raise_exception=True)
        record = _addressed_record(self.get_queryset(), username)
        try:
            record.update_state({"username": record.original_username, **move.validated_data})
        except RetirementStateError as error:
            log.info("Retirement %s was not moved: %s", record.id, error)
            raise RetirementStateConflict(
                "The retirement cannot be moved to that step from the step it stands at.",
            ) from error
        return Response(status=status.HTTP_204_NO_CONTENT)

    def destroy(self, request, username):  # pylint: disable=unused-argument
        """Cancel a retirement the pipeline has not started on."""
        record = _addressed_record(self.get_queryset(), username)
        if record.current_state.state_name != "PENDING":
            log.info("Retirement %s stands at %s, so it was not cancelled.", record.id, record.current_state)
            raise RetirementStateConflict("Only a retirement still at PENDING can be cancelled.")
        with transaction.atomic():
            handle_retirement_cancellation(record)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_name="erasure")
    def erasures(self, request, username):
        """Run one erasure of the retiring account's data."""
        erasure = RetirementErasureSerializer(data=request.data)
        erasure.is_valid(raise_exception=True)
        _addressed_record(self.get_queryset(), username)
        try:
            record = UserRetirementStatus.get_retirement_for_retirement_action(username)
        except RetirementStateError as error:
            log.info("Nothing was erased: %s", error)
            raise RetirementStateConflict(
                "The retirement stands at a step that admits no erasure.",
            ) from error
        erase = _erase_core_data if erasure.validated_data["scope"] == "lms_core" else _erase_misc_data
        # The error envelope answers a failure, so the request's own transaction would commit.
        with transaction.atomic():
            erase(record)
        return Response(status=status.HTTP_204_NO_CONTENT)


def _orgs_of(user):
    """Return the organizations of the courses the account is or was enrolled in."""
    orgs = {enrollment.course_id.org for enrollment in user.courseenrollment_set.all()}
    # A course can carry a blank organization or the placeholder ``outdated_entry``.
    return {org for org in orgs if org and org != "outdated_entry"}


def _partner_report(entry):
    """Return what the organizations of this queued account are told about it."""
    return {
        "user_id": entry.user_id,
        "original_username": entry.original_username,
        "original_email": entry.original_email,
        "original_name": entry.original_name,
        "orgs": sorted(_orgs_of(entry.user)),
        "created": entry.created,
    }


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Take partner reports for processing",
        description=(
            "Returns the queued partner reports nobody has taken yet, in the order they were "
            "queued, and marks exactly those as taken, so a later request does not return them. "
            "No operation of this API releases one. Admitted only to callers allowed to retire "
            "accounts."
        ),
        parameters=[RetirementPartnerReportClaimSerializer],
        request=None,
        responses={
            200: RetirementPartnerReportSerializer(many=True),
            400: _error("`limit` is out of range, or the request holds an unknown parameter or a body field."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            415: _error("The body is not JSON."),
        },
    ),
    update=extend_schema(
        summary="Queue an account for partner reporting",
        description=(
            "Queues the retiring account for reporting to the organizations whose courses it was "
            "enrolled in. An account with no such organization needs no report and is not queued, "
            "and queueing an account again changes nothing. The username is the registered one, "
            "spelled exactly. Admitted only to callers allowed to retire accounts."
        ),
        request=None,
        responses={
            204: OpenApiResponse(description="Every report the account needs is queued."),
            400: _error("The body holds a field, or more than one record was requested under this name."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            404: _error("No retirement was requested under this name."),
            409: _error("The retirement stands at PENDING, ERRORED, ABORTED, COMPLETE or a `_COMPLETE` step."),
            415: _error("The body is not JSON."),
        },
    ),
)
class RetirementPartnerReportViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    The retired accounts still to be reported to the organizations they took courses from.

    An entry holds the username, email and name the account had before
    retirement. Authentication is the platform default, as for the retirement
    records.
    """

    permission_classes = (permissions.IsAuthenticated, HasRetirementCapability)
    parser_classes = (JSONParser,)
    queryset = (
        UserRetirementPartnerReportingStatus.objects.filter(is_being_processed=False)
        .select_related("user")
        .prefetch_related("user__courseenrollment_set")
        .order_by("id")
    )
    serializer_class = RetirementPartnerReportSerializer
    # A claim answers everything it marks, so its answer is never cut into pages.
    pagination_class = None
    lookup_field = "username"
    # The router's default lookup pattern excludes dots, which usernames allow.
    lookup_value_regex = settings.USERNAME_REGEX_PARTIAL

    def create(self, request):
        """Return the waiting reports and mark exactly those as taken."""
        _refuse_unknown_parameters(request, tuple(RetirementPartnerReportClaimSerializer().fields))
        # A plain dict, so that an empty `limit` is refused rather than read as absent.
        query = RetirementPartnerReportClaimSerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        # A session's CSRF check reads a multipart body first, which then parses as empty here.
        if is_form_media_type(request.content_type):
            raise UnsupportedMediaType(request.content_type)
        NoBodySerializer(data=request.data).is_valid(raise_exception=True)
        entries = list(self.get_queryset()[:query.validated_data.get("limit")])
        # Built before the marking, so a failure here leaves every report waiting.
        reports = self.get_serializer([_partner_report(entry) for entry in entries], many=True).data
        UserRetirementPartnerReportingStatus.objects.filter(
            id__in=[entry.id for entry in entries],
        ).update(is_being_processed=True)
        return Response(reports)

    def update(self, request, username):
        """Queue the retiring account under this name, if any organization needs a report."""
        NoBodySerializer(data=request.data).is_valid(raise_exception=True)
        _addressed_record(UserRetirementStatus.objects.all(), username)
        try:
            record = UserRetirementStatus.get_retirement_for_retirement_action(username)
        except RetirementStateError as error:
            log.info("Nothing was queued: %s", error)
            raise RetirementStateConflict(
                "The retirement stands at a step that admits no partner report.",
            ) from error
        if _orgs_of(record.user):
            UserRetirementPartnerReportingStatus.objects.get_or_create(
                user=record.user,
                defaults={
                    "original_username": record.original_username,
                    "original_email": record.original_email,
                    "original_name": record.original_name,
                },
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


def _names_to_clean_up(request):
    """Return the usernames a cleanup request names, refusing anything else it holds."""
    _refuse_unknown_parameters(request, ())
    # A session's CSRF check reads a multipart body first, which then parses as empty here.
    if is_form_media_type(request.content_type):
        raise UnsupportedMediaType(request.content_type)
    batch = RetirementCleanupRequestSerializer(data=request.data)
    batch.is_valid(raise_exception=True)
    return batch.validated_data["usernames"]


def _sort_for_cleanup(entries, usernames, is_finished):
    """
    Return the identifiers of the finished entries under these names, and a result for each name.

    Only finished entries are selected, so one still in progress neither is
    deleted nor holds up the rest of the batch.
    """
    names = set(usernames)
    # Compared again here because the database collation may ignore case.
    held = [entry for entry in entries.filter(original_username__in=names) if entry.original_username in names]
    finished = [entry for entry in held if is_finished(entry)]
    deleted_names = {entry.original_username for entry in finished}
    held_names = {entry.original_username for entry in held}
    results = []
    for name in usernames:
        if name in deleted_names:
            outcome = "deleted"
        elif name in held_names:
            outcome = "skipped"
        else:
            outcome = "already_absent"
        results.append({"username": name, "outcome": outcome})
    return [entry.id for entry in finished], results


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Delete finished retirement records",
        description=(
            "Overwrites the username, email and name on the retirement records that stand at "
            "COMPLETE under the names sent, then deletes those records. A record at any other "
            "step is left as it is and does not hold up the others; `results` says what happened "
            "for each name. Admitted only to callers allowed to retire accounts."
        ),
        request=RetirementCleanupRequestSerializer,
        responses={
            200: RetirementCleanupSerializer,
            400: _error("`usernames` is missing or unusable, or the request holds an unknown field or parameter."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            415: _error("The body is not JSON."),
        },
    ),
)
class RetirementCleanupViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    Disposal of the retirement records the pipeline has finished with.

    Cancelling a retirement the pipeline has not started on is a different
    operation. Authentication is the platform default, as for the retirement
    records.
    """

    permission_classes = (permissions.IsAuthenticated, HasRetirementCapability)
    parser_classes = (JSONParser,)
    queryset = UserRetirementStatus.objects.select_related("current_state")
    serializer_class = RetirementCleanupSerializer

    def create(self, request):
        """Redact and delete the COMPLETE records under the names sent."""
        usernames = _names_to_clean_up(request)
        # The error envelope answers a failure, so the request's own transaction would commit.
        with transaction.atomic():
            finished, results = _sort_for_cleanup(
                self.get_queryset(), usernames, lambda record: record.current_state.state_name == "COMPLETE",
            )
            # Redacted before the delete, for a data warehouse that keeps deleted rows.
            UserRetirementStatus.objects.filter(id__in=finished).update(
                original_username="redacted-before-delete",
                original_email="redacted-before-delete@safe.com",
                original_name="redacted-before-delete",
            )
            UserRetirementStatus.objects.filter(id__in=finished, current_state__state_name="COMPLETE").delete()
        return Response(self.get_serializer({"results": results}).data)


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Delete processed partner reports",
        description=(
            "Deletes the partner report entries under the names sent that have been taken for "
            "processing. An entry nobody has taken has not been reported, so it is left waiting "
            "and does not hold up the others; `results` says what happened for each name. "
            "Admitted only to callers allowed to retire accounts."
        ),
        request=RetirementCleanupRequestSerializer,
        responses={
            200: RetirementCleanupSerializer,
            400: _error("`usernames` is missing or unusable, or the request holds an unknown field or parameter."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not retire accounts, or the token belongs to a restricted application."),
            415: _error("The body is not JSON."),
        },
    ),
)
class RetirementPartnerReportCleanupViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    Disposal of the partner report entries that have been reported on.

    Authentication is the platform default, as for the retirement records.
    """

    permission_classes = (permissions.IsAuthenticated, HasRetirementCapability)
    parser_classes = (JSONParser,)
    queryset = UserRetirementPartnerReportingStatus.objects.all()
    serializer_class = RetirementCleanupSerializer

    def create(self, request):
        """Delete the taken partner report entries under the names sent."""
        usernames = _names_to_clean_up(request)
        finished, results = _sort_for_cleanup(
            self.get_queryset(), usernames, lambda entry: entry.is_being_processed,
        )
        self.get_queryset().filter(id__in=finished).delete()
        return Response(self.get_serializer({"results": results}).data)


#: Each place an account's username is kept, as a model and its column.
USERNAME_COLUMNS = (
    ("auth.user", "username"),
    ("consent.DataSharingConsent", "username"),
    ("consent.HistoricalDataSharingConsent", "username"),
    ("credit.CreditEligibility", "username"),
    ("credit.CreditRequest", "username"),
    ("credit.CreditRequirementStatus", "username"),
    ("user_api.UserRetirementPartnerReportingStatus", "original_username"),
    ("user_api.UserRetirementStatus", "original_username"),
)


def _unheld_username(wanted):
    """Return the username wanted, with a suffix added for as long as an account holds it."""
    suffix_length = getattr(settings, "SOCIAL_AUTH_UUID_LENGTH", 4)
    username = wanted
    while User.objects.filter(username=username).exists():
        username = f"{wanted}-{username_suffix_generator(suffix_length)}"
    return username


def _replace_username(username, wanted):
    """Replace one username everywhere it is kept, and return the result to report for it."""
    new_username = _unheld_username(wanted)
    result = {"username": username, "outcome": "failed", "new_username": None}
    try:
        with transaction.atomic():
            # A retired account keeps the name it had only on its records, so no one place is asked first.
            rows = sum(
                apps.get_model(model).objects.filter(**{column: username}).update(**{column: new_username})
                for model, column in USERNAME_COLUMNS
            )
    except DatabaseError:
        # A database that gave up the whole transaction, as on a deadlock, has undone the earlier mappings too.
        if transaction.get_rollback():
            raise
        log.exception("The database refused a username replacement.")
        return result
    if rows:
        return {**result, "outcome": "replaced", "new_username": new_username}
    return {**result, "outcome": "no_such_account"}


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    create=extend_schema(
        summary="Replace usernames",
        description=(
            "Replaces each username sent, wherever this service keeps it. This is one step of a "
            "job that replaces usernames in every service of a deployment: run alone it leaves the "
            "services disagreeing. A wanted username that an account already holds is given a "
            "suffix, so carry each `new_username` reported as `replaced` to the other services. A "
            "mapping the database refuses is reported as `failed` and the others are still carried "
            "out; a server error changes nothing. Admitted only to the service account the "
            "deployment names for this work."
        ),
        request=UsernameReplacementRequestSerializer,
        responses={
            200: UsernameReplacementSerializer,
            400: _error("`username_mappings` is missing or unusable, or the request holds an unknown field or "
                        "parameter."),
            401: _error("The caller is not signed in."),
            403: _error("The caller may not replace usernames, or the token belongs to a restricted application."),
            415: _error("The body is not JSON."),
        },
    ),
)
class UsernameReplacementViewSet(StandardizedErrorMixin, viewsets.GenericViewSet):
    """
    Replacement of the usernames of a batch of accounts.

    A mapping is answered ``replaced`` whenever anything was kept under the
    current username, so that the caller carries the new one to the other
    services. Authentication is the platform default, as on v1.
    """

    permission_classes = (permissions.IsAuthenticated, CanReplaceUsername)
    parser_classes = (JSONParser,)
    serializer_class = UsernameReplacementSerializer

    def create(self, request):
        """Replace each username in turn and report what became of each."""
        _refuse_unknown_parameters(request, ())
        # A session's CSRF check reads a multipart body first, which then parses as empty here.
        if is_form_media_type(request.content_type):
            raise UnsupportedMediaType(request.content_type)
        batch = UsernameReplacementRequestSerializer(data=request.data)
        batch.is_valid(raise_exception=True)
        # The error envelope answers a failure, so the request's own transaction would commit.
        with transaction.atomic():
            results = [_replace_username(*mapping) for mapping in batch.validated_data["username_mappings"]]
        return Response(self.get_serializer({"results": results}).data)
