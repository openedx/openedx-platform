"""Views for version 2 of the User API."""

from drf_spectacular.utils import extend_schema
from edx_rest_framework_extensions.mixins import StandardizedErrorMixin
from edx_rest_framework_extensions.paginators import DefaultPagination
from rest_framework import generics, permissions

from openedx.core.djangoapps.user_api.preferences.api import get_country_time_zones

from .serializers import TimeZoneQuerySerializer, TimeZoneSerializer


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
