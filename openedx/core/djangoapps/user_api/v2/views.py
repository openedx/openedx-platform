"""Views for version 2 of the User API."""

from django.conf import settings
from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from edx_rest_framework_extensions.mixins import StandardizedErrorMixin
from edx_rest_framework_extensions.paginators import DefaultPagination
from rest_framework import generics, mixins, permissions, viewsets
from rest_framework.filters import OrderingFilter

from openedx.core.djangoapps.user_api.models import UserPreference
from openedx.core.djangoapps.user_api.preferences.api import get_country_time_zones
from openedx.core.lib.api.permissions import ApiKeyHeaderPermission

from .filters import UserFilterSet, UserPreferenceFilterSet
from .serializers import (
    TimeZoneQuerySerializer,
    TimeZoneSerializer,
    UserDirectorySerializer,
    UserPreferenceRecordSerializer,
)

#: Sentence shared by the operations that only answer to the site's API key.
API_KEY_ADMISSION = "Answered only to a request carrying the site's API key in the `X-Edx-Api-Key` header."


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
        """Return the time zones the query names, refusing a malformed ``country_code``."""
        query = TimeZoneQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        return get_country_time_zones(query.validated_data.get("country_code") or None)


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    list=extend_schema(
        summary="List directory entries",
        description=f"Returns a page of directory entries. {API_KEY_ADMISSION}",
    ),
    retrieve=extend_schema(
        summary="Get one directory entry",
        description=f"Returns the entry of the user holding this username. {API_KEY_ADMISSION}",
    ),
)
class UserViewSet(StandardizedErrorMixin, viewsets.ReadOnlyModelViewSet):
    """
    Directory entries of the platform's users, each addressed by username.

    Read by server integrations holding the site's API key, as the v1
    directory is; every other request is refused.
    """

    permission_classes = (ApiKeyHeaderPermission,)
    serializer_class = UserDirectorySerializer
    pagination_class = DefaultPagination
    queryset = User.objects.select_related("profile").prefetch_related("preferences")
    lookup_field = "username"
    # The router's default lookup pattern excludes dots, which usernames allow.
    lookup_value_regex = settings.USERNAME_REGEX_PARTIAL
    filter_backends = (DjangoFilterBackend, OrderingFilter)
    filterset_class = UserFilterSet
    ordering_fields = ("username", "date_joined")
    ordering = ("username",)


@extend_schema(tags=["user", "openedx-platform-sdk"])
@extend_schema_view(
    list=extend_schema(
        summary="List stored preferences",
        description=(
            "Returns a page of stored preferences. Send `username` or `key` to narrow it; "
            f"the pair names one preference. {API_KEY_ADMISSION}"
        ),
    ),
)
class UserPreferenceViewSet(StandardizedErrorMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    Preferences stored for the platform's users.

    A preference is identified by its owner and its key together, so the pair
    of filters replaces v1's read by database id. Admission is by API key, as
    on the v1 collection.
    """

    permission_classes = (ApiKeyHeaderPermission,)
    serializer_class = UserPreferenceRecordSerializer
    pagination_class = DefaultPagination
    queryset = UserPreference.objects.select_related("user").order_by("user__username", "key")
    filter_backends = (DjangoFilterBackend,)
    filterset_class = UserPreferenceFilterSet
