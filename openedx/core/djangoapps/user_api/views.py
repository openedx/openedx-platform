"""HTTP end-points for the User API. """

from django.contrib import messages as django_messages
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from edx_rest_framework_extensions.auth.session.authentication import SessionAuthenticationAllowInactiveUser
from opaque_keys import InvalidKeyError
from opaque_keys.edx import locator
from opaque_keys.edx.keys import CourseKey
from rest_framework import generics, serializers, status, viewsets
from rest_framework.exceptions import ParseError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from openedx.core.djangoapps.django_comment_common.models import Role
from openedx.core.djangoapps.user_api.models import UserPreference
from openedx.core.djangoapps.user_api.preferences.api import get_country_time_zones, update_email_opt_in
from openedx.core.djangoapps.user_api.serializers import (
    CountryTimeZoneSerializer,
    UserPreferenceSerializer,
    UserSerializer,
)
from openedx.core.lib.api.permissions import ApiKeyHeaderPermission
from openedx.core.lib.api.view_utils import require_post_params


class UserViewSet(viewsets.ReadOnlyModelViewSet):
    """
    DRF class for interacting with the User ORM object

    Deprecated: retired without replacement, with the rest of the user
    directory endpoints. Removal is tracked in the User API v1 entries on
    https://github.com/openedx/openedx-platform/issues/39128.
    """

    permission_classes = (ApiKeyHeaderPermission,)
    queryset = User.objects.all().prefetch_related("preferences").select_related("profile")
    serializer_class = UserSerializer
    paginate_by = 10
    paginate_by_param = "page_size"


class ForumRoleUsersListView(generics.ListAPIView):
    """
    Forum roles are represented by a list of user dicts

    Deprecated: retired without replacement, with the rest of the user
    directory endpoints. Removal is tracked in the User API v1 entries on
    https://github.com/openedx/openedx-platform/issues/39128.
    """

    permission_classes = (ApiKeyHeaderPermission,)
    serializer_class = UserSerializer
    paginate_by = 10
    paginate_by_param = "page_size"

    def get_queryset(self):
        """
        Return a list of users with the specified role/course pair
        """
        name = self.kwargs["name"]
        course_id_string = self.request.query_params.get("course_id")
        if not course_id_string:
            raise ParseError("course_id must be specified")
        course_id = CourseKey.from_string(course_id_string)
        role = Role.objects.get_or_create(course_id=course_id, name=name)[0]
        users = role.users.prefetch_related("preferences").select_related("profile").all()
        return users


class UserPreferenceViewSet(viewsets.ReadOnlyModelViewSet):
    """
    DRF class for interacting with the UserPreference ORM

    Deprecated: retired without replacement, with the rest of the user
    directory endpoints. Removal is tracked in the User API v1 entries on
    https://github.com/openedx/openedx-platform/issues/39128.
    """

    permission_classes = (ApiKeyHeaderPermission,)
    queryset = UserPreference.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_fields = ("key", "user")
    serializer_class = UserPreferenceSerializer
    paginate_by = 10
    paginate_by_param = "page_size"


class PreferenceUsersListView(generics.ListAPIView):
    """
    DRF class for listing a user's preferences

    Deprecated: retired without replacement, with the rest of the user
    directory endpoints. Removal is tracked in the User API v1 entries on
    https://github.com/openedx/openedx-platform/issues/39128.
    """

    permission_classes = (ApiKeyHeaderPermission,)
    serializer_class = UserSerializer
    paginate_by = 10
    paginate_by_param = "page_size"

    def get_queryset(self):
        return (
            User.objects.filter(preferences__key=self.kwargs["pref_key"])
            .prefetch_related("preferences")
            .select_related("profile")
        )


class UpdateEmailOptInPreference(APIView):
    """
    View for updating the email opt in preference.

    Superseded by POST /api/user/v2/email_opt_ins/. Its removal is tracked on
    https://github.com/openedx/openedx-platform/issues/39128#issuecomment-6560253430
    """

    authentication_classes = (SessionAuthenticationAllowInactiveUser,)
    permission_classes = (IsAuthenticated,)

    @method_decorator(require_post_params(["course_id", "email_opt_in"]))
    @method_decorator(ensure_csrf_cookie)
    def post(self, request):
        """Post function for updating the email opt in preference.

        Allows the modification or creation of the email opt in preference at an
        organizational level.

        Args:
            request (Request): The request should contain the following POST parameters:
                * course_id: The slash separated course ID. Used to determine the organization
                    for this preference setting.
                * email_opt_in: "True" or "False" to determine if the user is opting in for emails from
                    this organization. If the string does not match "True" (case insensitive) it will
                    assume False.

        """
        course_id = request.data["course_id"]
        try:
            org = locator.CourseLocator.from_string(course_id).org
        except InvalidKeyError:
            return HttpResponse(status=400, content=f"No course '{course_id}' found", content_type="text/plain")
        # Only check for true. All other values are False.
        email_opt_in = request.data["email_opt_in"].lower() == "true"
        update_email_opt_in(request.user, org, email_opt_in)
        return HttpResponse(status=status.HTTP_200_OK)


class CountryTimeZoneListView(generics.ListAPIView):
    """
    **Deprecation**

        Superseded by ``GET /api/user/v2/time_zones/``, at this address and at
        the legacy ``/user_api/v1/preferences/time_zones/``. Removal is
        tracked in the User API v1 entries on
        https://github.com/openedx/openedx-platform/issues/39128.

    **Use Cases**

        Retrieves a list of all time zones, by default, or common time zones for country, if given

        The country is passed in as its ISO 3166-1 Alpha-2 country code as an
        optional 'country_code' argument. The country code is also case-insensitive.

    **Example Requests**

        GET /api/user/v1/preferences/time_zones/

        GET /api/user/v1/preferences/time_zones/?country_code=FR

    **Example GET Response**

        If the request is successful, an HTTP 200 "OK" response is returned along with a
        list of time zone dictionaries for all time zones or just for time zones commonly
        used in a country, if given.

        Each time zone dictionary contains the following values.

            * time_zone: The name of the time zone.
            * description: The display version of the time zone
    """

    serializer_class = CountryTimeZoneSerializer
    paginator = None

    def get_queryset(self):
        country_code = self.request.GET.get("country_code", None)
        return get_country_time_zones(country_code)


third_party_auth_error_message_schema = inline_serializer(
    name="ThirdPartyAuthErrorMessage",
    fields={
        "user_message": serializers.CharField(
            allow_null=True,
            help_text=(
                "Human-readable, translated message describing the pending "
                "third-party-auth error, or null if there is none pending."
            ),
        ),
    },
)


class ThirdPartyAuthErrorMessageView(APIView):
    """
    Surfaces the pending third-party-auth error message, if any, that
    social_django's SocialAuthExceptionMiddleware (see
    common.djangoapps.third_party_auth.middleware.ExceptionMiddleware) left
    in the request's Django messages.

    The Account MFE is a separate single-page app and can't render Django's
    session-based messages framework directly, so it calls this endpoint
    once on mount instead of receiving the error via redirect query params.
    Messages are consumed on read, matching Django's messages flash
    semantics: a second call right after the first returns
    ``user_message: null``.
    """

    authentication_classes = (SessionAuthenticationAllowInactiveUser,)
    permission_classes = (IsAuthenticated,)

    @extend_schema(
        responses={
            status.HTTP_200_OK: third_party_auth_error_message_schema,
            status.HTTP_401_UNAUTHORIZED: OpenApiResponse(description=""),
            status.HTTP_403_FORBIDDEN: OpenApiResponse(description=""),
        },
    )
    def get(self, request):
        """
        GET /api/user/v1/accounts/third_party_auth_error/

        Returns the pending third-party-auth error message for the current
        user, consuming it (it will not be returned again on the next call).
        """
        user_message = None
        other_messages = []
        # Iterating the storage at all marks it fully read, so any messages
        # we don't claim here must be explicitly re-queued below -- otherwise
        # they'd be silently dropped for whichever view next tries to render
        # Django messages (e.g. an unrelated notice queued in the same
        # session).
        for message in django_messages.get_messages(request):
            if user_message is None and "social-auth" in (message.extra_tags or "").split():
                user_message = str(message)
            else:
                other_messages.append(message)
        for message in other_messages:
            django_messages.add_message(request, message.level, message.message, extra_tags=message.extra_tags)
        return Response({"user_message": user_message})
